"""S3 acceptance, offline: GitHub mode on a git copy of the sample repo.

GitHub is `FakeGitHub` (in-memory REST API) and pushes go to a local bare repo.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from github_fake import API_URL, FakeGitHub
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.base import ModelSpec
from apimend.config import ApimendConfig, Conventions, ModelRole
from apimend.errors import GitHubError
from apimend.memory.branch_store import BranchStore
from apimend.memory.store import MemoryStore, Snapshot, parse_memory
from apimend.memory.sync import with_item
from apimend.models import Autonomy, Outcome, PRMeta, RepoMemory
from apimend.models.memory import ItemRecord
from apimend.orchestrator.github_run import GitHubTarget, RunResult, run_github
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.tools.github import GitHubClient, parse_meta, render_meta
from apimend.tools.memory_text import WORD_JOINER, clean_text
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"
WEBHOOK_CHANGE = "acmepay/2026-11-01/webhook-charge-source-renamed"
BRANCH = "apimend/acmepay-2026-11-01"
TOKEN = "ghs_FAKEtoken0123456789"


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    root = tmp_path / "remote"
    (root / "acme").mkdir(parents=True)
    _git(root / "acme", "init", "-q", "--bare", "shop.git")
    return root


def _run(
    repo: Path,
    python: Path,
    fake: FakeGitHub,
    remote: Path,
    *,
    autonomy: Autonomy = "draft_pr",
    manifest: Manifest | None = None,
    providers: list[str] | None = None,
    models: Mapping[ModelRole, ModelSpec] | None = None,
    learn: bool = True,
    store: Callable[[GitHubClient], MemoryStore] | None = None,
) -> RunResult:
    """One `apimend run`. `store` builds the memory store on its own client (default:
    the run's `BranchStore`)."""
    target = GitHubTarget(
        repo=fake.repo,
        token=TOKEN,
        api_url=API_URL,
        server_url=remote.as_uri(),
        transport=fake.transport,
    )
    config = ApimendConfig(
        autonomy=autonomy, providers=providers or [], conventions=Conventions(learn=learn)
    )

    async def go() -> RunResult:
        async with GitHubClient(fake.repo, TOKEN, api_url=API_URL, transport=fake.transport) as gh:
            return await run_github(
                repo,
                manifest or load_manifest(MANIFEST),
                load_spec(OLD_SPEC),
                load_spec_document(NEW_SPEC),
                config=config,
                target=target,
                python=python,
                models=models,
                use_llm=models is not None,
                memory_store=store(gh) if store is not None else None,
            )

    return asyncio.run(go())


def _learner(args: dict[str, object], calls: list[str] | None = None) -> FunctionModel:
    """A Liaison model that returns `args` as the learned outcome."""

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if calls is not None:
            calls.append("called")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return FunctionModel(respond)


def _stored(fake: FakeGitHub) -> RepoMemory:
    text = fake.memory_json()
    assert text is not None
    return parse_memory(text)


def _old_pr(
    fake: FakeGitHub,
    *,
    state: str = "closed",
    merged: bool = False,
    outcome: Outcome | None = None,
    release: str = "acmepay-2026-05-01",
    change_ids: tuple[str, ...] = ("acmepay/2026-05-01/older-change",),
) -> int:
    meta = PRMeta(
        release=release,
        run_id="old",
        action="draft_pr",
        change_ids=list(change_ids),
        outcome=outcome,
    )
    body = f"Human text.\n\n{render_meta(meta)}\n"
    return int(fake.add_item(body=body, state=state, merged=merged)["number"])


def _wrong_manifest(tmp_path: Path) -> Manifest:
    path = tmp_path / "wrong.yaml"
    path.write_text(  # only the HTTP change's rename is wrong
        MANIFEST.read_text().replace(
            "rename_field: { from: /source, to: /payment_method }",
            "rename_field: { from: /source, to: /payment_methods }",
        )
    )
    return load_manifest(path)


def test_first_run_opens_exactly_one_draft_pr_and_pushes_the_branch(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote)

    pulls = [c for c in fake.writes if c.path.endswith("/pulls")]
    assert len(pulls) == 1
    assert pulls[0].json["draft"] is True
    assert pulls[0].json["head"] == BRANCH
    assert pulls[0].json["base"] == "main"
    assert not [c for c in fake.writes if c.path == f"/repos/{fake.repo}/issues"]
    meta = parse_meta(pulls[0].json["body"])
    assert meta is not None
    assert meta.change_ids == [CHANGE, WEBHOOK_CHANGE]
    assert result.branch == BRANCH
    assert [(d.kind, item.number) for d, item in result.opened] == [("pull_request", 1)]
    pushed = _git(remote / "acme" / "shop.git", "rev-parse", f"refs/heads/{BRANCH}")
    assert pushed == _git(sample_git_repo, "rev-parse", BRANCH)


def test_second_run_opens_nothing(sample_git_repo: Path, sample_python: Path, remote: Path) -> None:
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    writes = len(fake.writes)

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert len(fake.writes) == writes
    assert result.opened == []
    pull = f"https://github.test/{fake.repo}/pull/1"
    assert result.duplicates == {CHANGE: pull, WEBHOOK_CHANGE: pull}
    assert [(d.change_id, d.action) for d in result.state.decisions] == [
        (CHANGE, "skip"),
        (WEBHOOK_CHANGE, "skip"),
    ]


@pytest.mark.parametrize(
    ("kind", "state", "merged"),
    [("pull_request", "closed", False), ("pull_request", "closed", True), ("issue", "open", False)],
)
def test_closed_unmerged_pr_and_issues_also_dedup(
    sample_git_repo: Path, sample_python: Path, remote: Path, kind: str, state: str, merged: bool
) -> None:
    fake = FakeGitHub()
    meta = PRMeta(
        release="acmepay-2026-11-01",
        run_id="old",
        action="draft_pr",
        change_ids=[CHANGE, WEBHOOK_CHANGE],
    )
    fake.add_item(body=render_meta(meta), kind=kind, state=state, merged=merged)

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert fake.delivery_writes == []
    assert result.opened == []
    assert CHANGE in result.duplicates


def test_autonomy_issue_opens_an_issue_and_pushes_nothing(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, autonomy="issue")

    assert [c.path for c in fake.delivery_writes] == [f"/repos/{fake.repo}/issues"]
    assert [d.kind for d, _ in result.opened] == ["issue"]
    assert result.branch is None
    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""


def test_autonomy_report_writes_nothing_to_github(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, autonomy="report")

    assert fake.writes == []
    assert result.opened == []
    assert [(d.change_id, d.action) for d in result.state.decisions] == [
        (CHANGE, "report"),
        (WEBHOOK_CHANGE, "report"),
    ]
    assert result.state.verification is not None
    assert result.state.verification.passed


def test_failed_verification_opens_an_issue_and_pushes_nothing(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    fake = FakeGitHub()

    result = _run(
        sample_git_repo,
        sample_python,
        fake,
        remote,
        autonomy="pr",
        manifest=_wrong_manifest(tmp_path),
    )

    assert [d.kind for d, _ in result.opened] == ["issue"]
    assert not [c for c in fake.writes if c.path.endswith("/pulls")]
    assert result.branch is None
    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""
    body = fake.delivery_writes[0].json["body"]
    assert "| contract | failed |" in body
    assert "| webhooks | passed |" in body


def test_existing_remote_branch_fails_without_opening_anything(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    bare = remote / "acme" / "shop.git"
    _git(sample_git_repo, "push", "-q", str(bare), f"main:refs/heads/{BRANCH}")
    fake = FakeGitHub()

    with pytest.raises(GitHubError, match=f"push of {BRANCH} failed"):
        _run(sample_git_repo, sample_python, fake, remote)

    assert fake.writes == []


def test_provider_not_in_config_does_nothing(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, providers=["stripe"])

    assert fake.calls == []
    assert result.opened == []
    assert result.state.decisions == []


def test_target_repr_hides_the_token() -> None:
    target = GitHubTarget(repo="acme/shop", token=TOKEN)

    assert TOKEN not in repr(target)


def test_failed_pr_creation_deletes_the_pushed_branch(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    fake.fail_next(403, "GitHub Actions is not permitted to create pull requests", on="/pulls")

    with pytest.raises(GitHubError, match="not permitted to create pull requests"):
        _run(sample_git_repo, sample_python, fake, remote)

    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""
    assert not [c for c in fake.writes if c.path == f"/repos/{fake.repo}/issues"]


# --- repo memory (S8) ------------------------------------------------------------

REASON = "Team is moving off AcmePay"
RULES = ["Prefer keyword arguments"]
REJECTION: dict[str, object] = {"reason": REASON, "rules": RULES}


def test_deleting_the_state_branch_rebuilds_equivalent_memory(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:  # done-when 1
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)  # opens PR #1
    _old_pr(fake, merged=True)  # #2, merged
    fake.close(1, merged=False)
    fake.add_comment(1, "We're moving off AcmePay, please don't migrate.")
    _run(sample_git_repo, sample_python, fake, remote, models={"liaison": _learner(REJECTION)})
    before = fake.memory_json()
    assert before is not None
    outcomes = {n: r.outcome for n, r in parse_memory(before).items.items()}
    assert outcomes == {
        "1": Outcome(status="closed", reason=REASON, rules=RULES, learned=True),
        "2": Outcome(status="merged", learned=True),  # no comments: no model call
    }

    fake.delete_branch_ref("apimend/state")
    result = _run(sample_git_repo, sample_python, fake, remote)

    assert parse_memory(fake.memory_json() or "") == parse_memory(before)
    assert any("built from PR metadata" in n for n in result.notes)
    assert all(n in result.state.notes for n in result.notes)


def test_memory_holds_no_code_payloads_or_secrets(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:  # done-when 3
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    fake.close(1, merged=False)
    fake.add_comment(
        1, "Please don't:\n```python\nsession.post('/v1/charges', json={\"amount\": 100})\n```"
    )
    fake.add_comment(1, "Use `session.post` via our wrapper", kind="inline", path="a.py", line=3)
    fake.add_comment(1, "The live key sk_live_51Habcdefghijklmn is in the vault.")
    fake.add_comment(1, 'Payload was {"amount": 100, "currency": "usd"}', kind="review")
    echo: dict[str, object] = {
        "reason": 'Rejected payload {"amount": 100} sent by session.post',
        "rules": [
            "```python session.post(...) ```",
            "Call `session.post` directly",
            'Send {"amount": 100, "currency": "usd"}',
            "Rotate sk_live_51Habcdefghijklmn yearly",
            "Prefer keyword arguments in client calls",
        ],
    }

    result = _run(sample_git_repo, sample_python, fake, remote, models={"liaison": _learner(echo)})

    memory = _stored(fake)
    dumped = memory.model_dump_json()
    for needle in ("session.post", "sk_live_", '"amount"', "amount", "```", "`"):
        assert needle not in dumped
    outcome = memory.items["1"].outcome
    assert outcome == Outcome(
        status="closed", rules=["Prefer keyword arguments in client calls"], learned=True
    )
    for record in memory.items.values():
        if record.outcome is not None:
            for text in [record.outcome.reason or "", *record.outcome.rules]:
                assert text == "" or clean_text(text, limit=200) == text
    for item in fake.items:  # the meta blocks, the recovery layer
        meta = parse_meta(item["body"])
        assert meta is not None
        assert meta.outcome == memory.items[str(item["number"])].outcome
        block = re.findall(r"<!-- apimend:meta .*? -->", item["body"], re.DOTALL)[-1]
        for needle in ("session.post", "sk_live_", "amount", "```", "`"):
            assert needle not in block
    stored = (fake.memory_json() or "") + "".join(str(i["body"]) for i in fake.items)
    assert "sk_live_" not in stored
    assert "session.post" not in stored
    assert any("dropped 5 learned item(s) from #1" in n for n in result.notes)


def test_rejected_change_is_not_reproposed_and_reason_is_shown(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    fake.close(1, merged=False)
    fake.add_comment(1, "We're moving off AcmePay, please don't migrate.")
    deliveries = len(fake.delivery_writes)

    result = _run(
        sample_git_repo, sample_python, fake, remote, models={"liaison": _learner(REJECTION)}
    )

    assert result.opened == []
    assert len(fake.delivery_writes) == deliveries
    pull = f"https://github.test/{fake.repo}/pull/1"
    assert result.duplicates == {CHANGE: pull, WEBHOOK_CHANGE: pull}
    reason = f"closed without merging in {pull}: Team is moving off AcmePay"
    assert [(d.change_id, d.action, d.reasons) for d in result.state.decisions] == [
        (CHANGE, "skip", [reason]),
        (WEBHOOK_CHANGE, "skip", [reason]),
    ]


def _edited_manifest(tmp_path: Path) -> Manifest:
    path = tmp_path / "edited.yaml"
    path.write_text(  # only the HTTP change's text differs
        MANIFEST.read_text().replace("on charge creation.", "on charge creation (clarified).")
    )
    return load_manifest(path)


def test_changed_manifest_reproposes_on_r2_branch_with_note(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    fake.close(1, merged=False)

    result = _run(sample_git_repo, sample_python, fake, remote, manifest=_edited_manifest(tmp_path))

    pulls = [c for c in fake.delivery_writes if c.path.endswith("/pulls")]
    assert len(pulls) == 2
    assert pulls[1].json["head"] == f"{BRANCH}-r2"
    assert result.branch == f"{BRANCH}-r2"
    note = f"{CHANGE}: re-proposed: the manifest changed since #{WORD_JOINER}1 was closed"
    assert note in pulls[1].json["body"]
    meta = parse_meta(pulls[1].json["body"])
    assert meta is not None
    assert meta.change_ids == [CHANGE]
    assert meta.branch == f"{BRANCH}-r2"
    assert dict(result.duplicates) == {WEBHOOK_CHANGE: f"https://github.test/{fake.repo}/pull/1"}
    assert _stored(fake).items["2"].branch == f"{BRANCH}-r2"
    assert _git(remote / "acme" / "shop.git", "rev-parse", f"refs/heads/{BRANCH}") != ""


@pytest.mark.parametrize(
    ("branch_kept", "head"), [(True, f"{BRANCH}-r2"), (False, BRANCH)], ids=["kept", "deleted"]
)
def test_change_added_after_the_release_pr_merged_gets_a_free_branch(
    sample_git_repo: Path, sample_python: Path, remote: Path, branch_kept: bool, head: str
) -> None:
    """A manifest gained a change after its release's PR merged. GitHub keeps a merged PR's
    branch unless someone deletes it, so the plain name may still be taken."""
    fake = FakeGitHub()
    _old_pr(fake, merged=True, release="acmepay-2026-11-01", change_ids=(WEBHOOK_CHANGE,))
    bare = remote / "acme" / "shop.git"
    if branch_kept:
        _git(sample_git_repo, "push", "-q", str(bare), f"main:refs/heads/{BRANCH}")
        fake.refs[BRANCH] = _git(bare, "rev-parse", f"refs/heads/{BRANCH}").strip()

    result = _run(sample_git_repo, sample_python, fake, remote)

    [pull] = [c for c in fake.delivery_writes if c.path.endswith("/pulls")]
    assert pull.json["head"] == head
    assert result.branch == head
    meta = parse_meta(pull.json["body"])
    assert meta is not None
    assert meta.change_ids == [CHANGE]
    assert meta.branch == head


def test_reopened_pr_outcome_is_removed_from_body_and_memory(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    _old_pr(
        fake,
        state="open",
        outcome=Outcome(status="closed", reason="Not now", learned=True),
        release="acmepay-2026-11-01",
        change_ids=(CHANGE, WEBHOOK_CHANGE),
    )

    result = _run(sample_git_repo, sample_python, fake, remote)

    meta = parse_meta(fake.items[0]["body"])
    assert meta is not None
    assert meta.outcome is None
    assert fake.items[0]["body"].startswith("Human text.\n\n")
    assert _stored(fake).items["1"].outcome is None
    assert result.opened == []  # open again: handled, not re-proposed
    assert fake.delivery_writes == []


def test_at_most_ten_outcomes_per_run(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    for number in range(1, 13):
        _old_pr(fake, release="acmepay-2026-11-01", change_ids=(CHANGE, WEBHOOK_CHANGE))
        fake.add_comment(number, "Not now.")
    calls: list[str] = []
    models: dict[ModelRole, ModelSpec] = {"liaison": _learner({"rules": []}, calls)}

    _run(sample_git_repo, sample_python, fake, remote, models=models)

    assert len(calls) == 10
    learned = sorted(int(n) for n, r in _stored(fake).items.items() if r.outcome is not None)
    assert learned == list(range(1, 11))
    patched = [c.path for c in fake.writes if c.method == "PATCH" and "/issues/" in c.path]
    assert len(patched) == 10

    _run(sample_git_repo, sample_python, fake, remote, models=models)

    assert len(calls) == 12
    assert all(r.outcome is not None for r in _stored(fake).items.values())


def test_report_autonomy_writes_nothing_to_github_including_memory(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    _old_pr(fake)  # closed, no outcome yet
    fake.add_comment(1, "Not now.")
    _old_pr(fake, state="open", outcome=Outcome(status="closed", learned=False))  # reopened
    calls: list[str] = []

    result = _run(
        sample_git_repo,
        sample_python,
        fake,
        remote,
        autonomy="report",
        models={"liaison": _learner({"rules": []}, calls)},
    )

    assert fake.writes == []
    assert calls == []
    assert fake.memory_json() is None
    assert [d.action for d in result.state.decisions] == ["report", "report"]


class _RacingStore:
    """Another run saves memory (adding `other`) between this run's load and save."""

    def __init__(self, gh: GitHubClient, other: ItemRecord | None = None) -> None:
        self._ours = BranchStore(gh, run_id="ours")
        self._theirs = BranchStore(gh, run_id="theirs")
        self._other = other or _OTHER
        self._raced = False

    async def load(self) -> Snapshot | None:
        return await self._ours.load()

    async def save(self, memory: RepoMemory, *, base: Snapshot | None) -> Snapshot:
        if not self._raced:
            self._raced = True
            current = await self._theirs.load()
            theirs = with_item(current.memory if current else RepoMemory(), self._other)
            await self._theirs.save(theirs, base=current)
        return await self._ours.save(memory, base=base)


_OTHER = ItemRecord(
    number=99,
    kind="issue",
    state="open",
    merged=False,
    url="https://github.test/acme/shop/issues/99",
    release="acmepay-2026-05-01",
    action="issue",
    change_ids=["acmepay/2026-05-01/older-change"],
)


def test_concurrent_memory_write_retries_and_keeps_both(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, store=_RacingStore)

    assert sorted(_stored(fake).items) == ["1", "99"]
    assert result.notes == []
    head = fake.refs["apimend/state"]
    assert len(fake.commit_parents(head)) == 1  # on top of the other run's commit


def test_concurrent_write_keeps_an_outcome_this_run_did_not_record(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """Spec §5.2: a retry re-applies only what this run changed, so another run's outcome
    on a record this run merely synced survives."""
    fake = FakeGitHub()
    for _ in range(2):
        _old_pr(fake, release="acmepay-2026-11-01", change_ids=(CHANGE, WEBHOOK_CHANGE))
    fake.fail_next(502, "Bad gateway", on=f"PATCH /repos/{fake.repo}/issues/1")
    theirs = Outcome(status="closed", reason="Recorded by another run", learned=True)
    pr1 = ItemRecord(
        number=1,
        kind="pull_request",
        state="closed",
        merged=False,
        url=f"https://github.test/{fake.repo}/pull/1",
        release="acmepay-2026-11-01",
        action="draft_pr",
        change_ids=[CHANGE, WEBHOOK_CHANGE],
        outcome=theirs,
    )

    _run(sample_git_repo, sample_python, fake, remote, store=lambda gh: _RacingStore(gh, pr1))

    stored = _stored(fake)
    assert stored.items["1"].outcome == theirs
    assert stored.items["2"].outcome == Outcome(status="closed", learned=False)


@pytest.fixture
def unaffected_git_repo(tmp_path: Path) -> Path:
    """A repo with no AcmePay code: every change is skipped and nothing is opened."""
    repo = tmp_path / "unaffected"
    repo.mkdir()
    (repo / "README.md").write_text("nothing here\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    return repo


def test_unreadable_state_is_replaced_even_with_nothing_tracked(
    unaffected_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    async def garbage() -> None:
        async with GitHubClient(fake.repo, TOKEN, api_url=API_URL, transport=fake.transport) as gh:
            sha = await gh.commit_file(
                path="memory.json", content="not json", message="m", parent=None
            )
            await gh.create_ref("apimend/state", sha)

    asyncio.run(garbage())

    first = _run(unaffected_git_repo, sample_python, fake, remote)

    assert first.opened == []
    assert any("state unreadable" in n for n in first.notes)
    assert _stored(fake) == RepoMemory()

    second = _run(unaffected_git_repo, sample_python, fake, remote)

    assert second.notes == []


def test_learned_rules_reach_the_pr_body(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    rules = ["Prefer keyword arguments in client calls"]
    _old_pr(fake, outcome=Outcome(status="closed", rules=rules, learned=True))

    result = _run(sample_git_repo, sample_python, fake, remote)

    body = next(c for c in fake.delivery_writes if c.path.endswith("/pulls")).json["body"]
    assert "## Learned from past reviews" in body
    assert "- Prefer keyword arguments in client calls (from #1)" in body
    assert [r.text for r in result.state.learned_rules] == rules


def test_learning_off_keeps_learned_rules_out_of_the_pr(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    rules = ["Prefer keyword arguments in client calls"]
    _old_pr(fake, outcome=Outcome(status="closed", rules=rules, learned=True))

    _run(sample_git_repo, sample_python, fake, remote, learn=False)

    body = next(c for c in fake.delivery_writes if c.path.endswith("/pulls")).json["body"]
    assert "Learned from past reviews" not in body


def test_failed_body_patch_skips_that_outcome_with_a_note(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    _old_pr(fake, release="acmepay-2026-11-01", change_ids=(CHANGE, WEBHOOK_CHANGE))
    fake.fail_next(502, "Bad gateway", on=f"PATCH /repos/{fake.repo}/issues/1")

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert any(n.startswith("memory: outcome of #1 not recorded (") for n in result.notes)
    assert _stored(fake).items["1"].outcome is None

    _run(sample_git_repo, sample_python, fake, remote)

    assert _stored(fake).items["1"].outcome == Outcome(status="closed", learned=False)
