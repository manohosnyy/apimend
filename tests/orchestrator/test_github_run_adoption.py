"""S8 PR 3, offline: feature changes in GitHub mode (spec §7). Features go to the digest
issue, never into the migration PR; a migration PR that edits a feature's call site
gets a related-opportunity note.

GitHub is `FakeGitHub` (in-memory REST API) and pushes go to a local bare repo.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import pytest
from github_fake import API_URL, FakeGitHub
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.base import ModelSpec
from apimend.config import ApimendConfig, ModelRole
from apimend.errors import SandboxError
from apimend.memory.store import parse_memory
from apimend.models import (
    Autonomy,
    ChangeEvent,
    ImpactReport,
    MigrationPlan,
    Patch,
    PRMeta,
    RepoMemory,
    RunState,
)
from apimend.orchestrator.github_run import GitHubTarget, RunResult, run_github
from apimend.orchestrator.interface import Analyst, Fixer
from apimend.orchestrator.stages import Stages, build_stages
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.report import render_summary
from apimend.tools import sandbox
from apimend.tools.github import (
    DIGEST_TITLE,
    parse_digest_meta,
    parse_meta,
    render_meta,
)
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
FEATURES = ROOT / "tests/fixtures/manifests/acmepay-features.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"
FEATURE = "acmepay/2026-11-01/version-header"
UNUSED = "acmepay/2026-11-01/payment-methods-version-header"
BENEFIT = "Charges get the newest validation and error codes."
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
    adoption: Literal["off", "digest", "pr"] = "digest",
    manifest: Manifest | None = None,
    models: dict[ModelRole, ModelSpec] | None = None,
    stages: Stages | None = None,
) -> RunResult:
    target = GitHubTarget(
        repo=fake.repo,
        token=TOKEN,
        api_url=API_URL,
        server_url=remote.as_uri(),
        transport=fake.transport,
    )
    config = ApimendConfig(autonomy=autonomy, adoption=adoption)

    async def go() -> RunResult:
        return await run_github(
            repo,
            manifest or load_manifest(FEATURES),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=config,
            target=target,
            python=python,
            models=models,
            use_llm=models is not None,
            stages=stages,
        )

    return asyncio.run(go())


def _digest_posts(fake: FakeGitHub) -> list[Any]:
    return [
        c
        for c in fake.writes
        if c.method == "POST" and c.path == f"/repos/{fake.repo}/issues" and c.json
        if c.json["title"] == DIGEST_TITLE
    ]


def _digest_issues(fake: FakeGitHub) -> list[dict[str, Any]]:
    return [i for i in fake.items if i.get("title") == DIGEST_TITLE]


def _patches(fake: FakeGitHub, number: int) -> list[Any]:
    return [c for c in fake.writes if c.method == "PATCH" and c.path.endswith(f"/issues/{number}")]


def _stored(fake: FakeGitHub) -> RepoMemory:
    text = fake.memory_json()
    assert text is not None
    return parse_memory(text)


def _pr_body(fake: FakeGitHub) -> str:
    [pull] = [c for c in fake.writes if c.path.endswith("/pulls")]
    return str(pull.json["body"])


def _edited(tmp_path: Path, old: str, new: str) -> Manifest:
    path = tmp_path / "edited.yaml"
    path.write_text(FEATURES.read_text().replace(old, new))
    return load_manifest(path)


def _open_pr(fake: FakeGitHub, change_ids: tuple[str, ...]) -> int:
    meta = PRMeta(release="acmepay-2026-11-01", run_id="old", action="pr", change_ids=[*change_ids])
    return int(fake.add_item(body=f"Human text.\n\n{render_meta(meta)}\n")["number"])


def test_feature_goes_to_digest_not_into_the_migration_pr(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote)

    meta = parse_meta(_pr_body(fake))
    assert meta is not None
    assert meta.change_ids == [CHANGE]
    assert result.state.patch is not None
    assert "Acme-Version" not in result.state.patch.diff
    branch_diff = _git(sample_git_repo, "diff", "main", "apimend/acmepay-2026-11-01")
    assert "Acme-Version" not in branch_diff
    [post] = _digest_posts(fake)
    assert post.json["labels"] == ["apimend"]
    [issue] = _digest_issues(fake)
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [e.change_id for e in state.entries] == [FEATURE]
    [entry] = state.entries
    assert entry.benefit == BENEFIT
    assert entry.published == "2026-10-15"
    assert entry.sites == [
        "acme_shop/billing.py:15",
        "acme_shop/checkout.py:19",
        "acme_shop/checkout.py:33",
    ]
    assert entry.first_seen_run == result.state.run_id
    stored = _stored(fake)
    assert stored.digest is not None
    assert stored.digest.number == issue["number"]
    assert stored.digest.entries == state.entries
    assert [(d.change_id, d.action) for d in result.feature_decisions] == [
        (FEATURE, "digest"),
        (UNUSED, "skip"),
    ]
    assert [(d.change_id, d.action) for d in result.state.decisions] == [(CHANGE, "draft_pr")]
    assert result.digest is not None
    assert result.digest.number == issue["number"]
    summary = render_summary(result)
    assert f"`{FEATURE}` | digest" in summary
    assert issue["html_url"] in summary


def test_migration_pr_gets_related_opportunity_note(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote)

    body = _pr_body(fake)
    assert "## Related API opportunities" in body
    assert BENEFIT in body
    assert "payment methods" not in body
    assert body.rstrip("\n").endswith("-->")
    assert parse_meta(body) is not None
    [(delivery, _item)] = result.opened
    assert delivery.body == body
    assert _stored(fake).items["1"].change_ids == [CHANGE]


def test_unused_feature_is_skipped_not_listed(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote)

    unused = next(d for d in result.feature_decisions if d.change_id == UNUSED)
    assert (unused.action, unused.reasons) == ("skip", ["feature not used here"])
    [issue] = _digest_issues(fake)
    assert UNUSED not in issue["body"]
    assert UNUSED not in _pr_body(fake)
    assert f"`{UNUSED}` | skip | feature not used here" in render_summary(result)


def test_second_run_patches_digest_in_place(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    fake = FakeGitHub()
    first = _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    writes = len(fake.writes)

    second = _run(sample_git_repo, sample_python, fake, remote)

    assert len(fake.writes) == writes  # nothing changed: no PATCH, no memory save
    assert second.digest is not None
    assert second.digest.number == number

    third = _run(
        sample_git_repo,
        sample_python,
        fake,
        remote,
        manifest=_edited(tmp_path, BENEFIT, "Charges get clearer errors."),
    )

    assert len(_digest_issues(fake)) == 1
    assert len(_digest_posts(fake)) == 1
    [patch] = _patches(fake, number)
    assert "Charges get clearer errors." in patch.json["body"]
    state = parse_digest_meta(fake.items[number - 1]["body"])
    assert state is not None
    [entry] = state.entries
    assert entry.first_seen_run == first.state.run_id
    assert entry.first_seen_run != third.state.run_id
    stored = _stored(fake).digest
    assert stored is not None
    assert stored.entries == state.entries


def test_closed_digest_is_left_closed_and_not_replaced(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    fake.close(number, merged=False)
    edited = _edited(tmp_path, BENEFIT, "Charges get clearer errors.")

    result = _run(sample_git_repo, sample_python, fake, remote, manifest=edited)

    note = f"digest issue #{number} is closed; not updated"
    assert note in result.notes
    assert _patches(fake, number) == []
    assert len(_digest_posts(fake)) == 1
    assert fake.items[number - 1]["state"] == "closed"
    stored = _stored(fake).digest
    assert stored is not None
    assert (stored.number, stored.state) == (number, "closed")
    assert "is closed; not updated" in render_summary(result)

    fake.delete_branch_ref("apimend/state")  # a later run that rebuilds memory
    later = _run(sample_git_repo, sample_python, fake, remote, manifest=edited)

    assert note in later.notes
    assert _patches(fake, number) == []
    assert len(_digest_posts(fake)) == 1


def test_missing_digest_issue_is_not_replaced(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """The issue memory knows is truly gone (deleted, transferred or unlabelled: GitHub
    no longer lists it). No second digest issue is opened while memory knows a number."""
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    issue["labels"] = []  # no longer listed

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert f"digest issue #{number} not found; not updated" in result.notes
    assert len(_digest_posts(fake)) == 1
    assert _patches(fake, number) == []
    assert result.digest is None


def test_removed_digest_block_is_rewritten_with_memory(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """F1: a person replaced the body with plain text; memory still knows the number."""
    fake = FakeGitHub()
    first = _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    issue["body"] = "A human removed the block."

    result = _run(sample_git_repo, sample_python, fake, remote)

    note = f"digest issue #{number}: data block unreadable; rewritten from memory and this run"
    assert note in result.notes
    assert not any("not found" in n for n in result.notes)
    [patch] = _patches(fake, number)
    state = parse_digest_meta(patch.json["body"])
    assert state is not None
    assert [(e.change_id, e.first_seen_run) for e in state.entries] == [
        (FEATURE, first.state.run_id)
    ]
    assert len(_digest_posts(fake)) == 1
    assert result.digest is not None
    assert result.digest.number == number


def test_removed_digest_block_and_lost_memory_keep_one_digest_issue(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """F1, the reviewer's probe: run, replace the body with plain text, delete the state
    branch, run again. Still one digest issue, PATCHed with a fresh block."""
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    issue["body"] = "A human removed the block."
    fake.delete_branch_ref("apimend/state")

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert len(_digest_issues(fake)) == 1
    assert len(_digest_posts(fake)) == 1
    [patch] = _patches(fake, number)
    state = parse_digest_meta(patch.json["body"])
    assert state is not None
    assert [(e.change_id, e.first_seen_run) for e in state.entries] == [
        (FEATURE, result.state.run_id)
    ]
    stored = _stored(fake).digest
    assert stored is not None
    assert stored.number == number


def test_garbage_digest_block_is_rebuilt_with_note(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    first = _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    issue["body"] = re.sub(
        r"<!-- apimend:digest .*? -->",
        '<!-- apimend:digest {"entries": [{"oops": true}]} -->',
        issue["body"],
        flags=re.DOTALL,
    )

    result = _run(sample_git_repo, sample_python, fake, remote)

    note = f"digest issue #{number}: data block unreadable; rewritten from memory and this run"
    assert note in result.notes
    [patch] = _patches(fake, number)
    state = parse_digest_meta(patch.json["body"])
    assert state is not None
    assert [(e.change_id, e.first_seen_run) for e in state.entries] == [
        (FEATURE, first.state.run_id)
    ]
    assert len(_digest_posts(fake)) == 1

    # No memory to fall back on: this run's entries alone.
    issue["body"] = "<!-- apimend:digest {garbage} -->"
    fake.delete_branch_ref("apimend/state")
    rebuilt = _run(sample_git_repo, sample_python, fake, remote)

    assert note in rebuilt.notes
    state = parse_digest_meta(fake.items[number - 1]["body"])
    assert state is not None
    assert [(e.change_id, e.first_seen_run) for e in state.entries] == [
        (FEATURE, rebuilt.state.run_id)
    ]
    assert len(_digest_posts(fake)) == 1


def test_report_autonomy_writes_no_digest(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    """Review Focus 4. A digest issue and memory already exist and the manifest changed,
    so a write would happen here if `autonomy: report` did not gate it."""
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)  # PR #1, digest issue #2, memory
    [issue] = _digest_issues(fake)
    body = issue["body"]
    memory_head = fake.refs["apimend/state"]
    writes = len(fake.writes)
    edited = _edited(tmp_path, BENEFIT, "Charges get clearer errors.")

    result = _run(sample_git_repo, sample_python, fake, remote, autonomy="report", manifest=edited)

    assert len(fake.writes) == writes  # no PATCH, no POST, no memory commit
    assert issue["body"] == body
    assert fake.refs["apimend/state"] == memory_head
    assert result.digest is None
    assert [(d.change_id, d.action) for d in result.feature_decisions] == [
        (FEATURE, "report"),
        (UNUSED, "skip"),
    ]
    assert f"`{FEATURE}` | report" in render_summary(result)


def test_failed_digest_open_or_patch_keeps_the_run(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    """A digest write that fails becomes a note: the run's PR stays recorded in memory,
    and `memory.digest` is left as it was (none, or the last state that reached GitHub)."""
    fake = FakeGitHub()
    fake.fail_next(502, "Bad gateway", on=f"POST /repos/{fake.repo}/issues")

    first = _run(sample_git_repo, sample_python, fake, remote)

    assert any(n.startswith("digest issue not updated (") for n in first.notes)
    assert [(d.kind, item.number) for d, item in first.opened] == [("pull_request", 1)]
    assert _digest_issues(fake) == []
    stored = _stored(fake)
    assert stored.items["1"].change_ids == [CHANGE]
    assert stored.digest is None

    _run(sample_git_repo, sample_python, fake, remote)  # opens the digest issue now
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    before = _stored(fake).digest
    assert before is not None
    fake.fail_next(502, "Bad gateway", on=f"PATCH /repos/{fake.repo}/issues/{number}")
    edited = _edited(tmp_path, BENEFIT, "Charges get clearer errors.")

    failed = _run(sample_git_repo, sample_python, fake, remote, manifest=edited)

    assert any(n.startswith("digest issue not updated (") for n in failed.notes)
    assert _stored(fake).digest == before
    assert len(_digest_issues(fake)) == 1
    assert len(_digest_posts(fake)) == 2  # the failed one, then the one that opened


class _StoppedAnalyst:
    """The run's analyst, except that the analysis of FEATURE stops early with a note."""

    def __init__(self, inner: Analyst) -> None:
        self._inner = inner

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        if event.change_id == FEATURE:
            return ImpactReport(change_id=FEATURE, notes=["LLM pass stopped: budget used up"])
        return await self._inner.analyze(event, state)


def test_feature_analysis_notes_reach_the_run_notes(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    config = ApimendConfig()
    stages = build_stages(
        config,
        from_spec=load_spec(OLD_SPEC),
        to_spec=load_spec_document(NEW_SPEC),
        python=sample_python,
        test_env=None,
        use_llm=False,
    )
    stopped = replace(stages, analyst=_StoppedAnalyst(stages.analyst))

    result = _run(sample_git_repo, sample_python, fake, remote, stages=stopped)

    note = f"{FEATURE}: LLM pass stopped: budget used up"
    assert note in result.notes
    assert note in result.state.notes
    feature = next(d for d in result.feature_decisions if d.change_id == FEATURE)
    assert feature.reasons == ["feature not used here"]


def test_adoption_off_skips_features_and_adds_no_note(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, adoption="off")

    assert "Related API opportunities" not in _pr_body(fake)
    assert _digest_posts(fake) == []
    assert [(d.change_id, d.action, d.reasons) for d in result.feature_decisions] == [
        (FEATURE, "skip", ["adoption `off`"]),
        (UNUSED, "skip", ["adoption `off`"]),
    ]
    assert _stored(fake).digest is None


def test_adoption_off_leaves_an_existing_digest_alone(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """F3: `adoption: off` maintains no digest. A PR now adopts the feature, which would
    mark its entry "Adopted in #N" and PATCH the issue if the digest were maintained."""
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    number = int(issue["number"])
    body = issue["body"]
    before = _stored(fake).digest
    _open_pr(fake, (FEATURE,))

    result = _run(sample_git_repo, sample_python, fake, remote, adoption="off")

    assert _patches(fake, number) == []
    assert len(_digest_posts(fake)) == 1
    assert issue["body"] == body
    assert result.digest is None
    assert _stored(fake).digest == before


def test_deleting_state_branch_rebuilds_digest_equal(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    before = _stored(fake)
    assert before.digest is not None
    [issue] = _digest_issues(fake)

    fake.delete_branch_ref("apimend/state")
    _run(sample_git_repo, sample_python, fake, remote)

    assert _stored(fake) == before
    assert _patches(fake, int(issue["number"])) == []


def test_features_still_digested_when_all_migrations_are_handled(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    _open_pr(fake, (CHANGE,))

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert not [c for c in fake.writes if c.path.endswith("/pulls")]
    assert result.opened == []
    assert [(d.change_id, d.action) for d in result.state.decisions] == [(CHANGE, "skip")]
    assert [(d.change_id, d.action) for d in result.feature_decisions] == [
        (FEATURE, "digest"),
        (UNUSED, "skip"),
    ]
    [issue] = _digest_issues(fake)
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [e.change_id for e in state.entries] == [FEATURE]
    stored = _stored(fake).digest
    assert stored is not None
    assert stored.number == issue["number"]


def test_feature_only_manifest_opens_no_migration_pr(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    full = load_manifest(FEATURES)
    only = full.model_copy(update={"changes": [c for c in full.changes if c.category == "feature"]})

    result = _run(sample_git_repo, sample_python, fake, remote, manifest=only)

    assert not [c for c in fake.writes if c.path.endswith("/pulls")]
    assert result.branch is None
    assert result.state.decisions == []
    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""
    [issue] = _digest_issues(fake)
    assert FEATURE in issue["body"]
    assert [(d.change_id, d.action) for d in result.feature_decisions] == [
        (FEATURE, "digest"),
        (UNUSED, "skip"),
    ]


def test_adopted_feature_keeps_its_entry_marked_adopted(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """Decision 3: a feature an open apimend PR lists is skipped as handled, and its
    digest entry stays, marked "Adopted in #N"."""
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    [issue] = _digest_issues(fake)
    adopted = _open_pr(fake, (FEATURE,))

    result = _run(sample_git_repo, sample_python, fake, remote)

    decision = next(d for d in result.feature_decisions if d.change_id == FEATURE)
    assert decision.action == "skip"
    assert decision.reasons[0].startswith("already handled in ")
    state = parse_digest_meta(fake.items[int(issue["number"]) - 1]["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, adopted)]
    assert f"Adopted in #{adopted}" in fake.items[int(issue["number"]) - 1]["body"]


def _learner(args: dict[str, object]) -> FunctionModel:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return FunctionModel(respond)


def test_memory_scan_still_finds_no_code_or_secrets(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:  # done-when 3, extended to the digest block
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    fake.close(1, merged=False)
    fake.add_comment(
        1, "Please don't:\n```python\nsession.post('/v1/charges', json={\"amount\": 100})\n```"
    )
    fake.add_comment(1, "The live key sk_live_51Habcdefghijklmn is in the vault.")
    fake.add_comment(1, 'Payload was {"amount": 100, "currency": "usd"}', kind="review")
    echo: dict[str, object] = {
        "reason": 'Rejected payload {"amount": 100} sent by session.post',
        "rules": ["Rotate sk_live_51Habcdefghijklmn yearly", "Prefer keyword arguments"],
    }

    _run(sample_git_repo, sample_python, fake, remote, models={"liaison": _learner(echo)})

    memory = _stored(fake)
    assert memory.digest is not None
    assert memory.digest.entries
    [issue] = _digest_issues(fake)
    block = re.findall(r"<!-- apimend:digest .*? -->", issue["body"], re.DOTALL)[-1]
    # Manifest text is metadata (spec §7.2), so backticks are allowed here.
    for text in (memory.model_dump_json(), memory.digest.model_dump_json(), block):
        for needle in ("session.post", "sk_live_", '"amount"', "```"):
            assert needle not in text


# --- adoption: pr, the standalone feature PR (Task 7) -------------------------------
#
# The feature pass starts from HEAD, without the migration edits, and its fix is
# verified against the whole to_version contract. The sample repo still sends `source`
# at HEAD, which 2026-11-01 rejects, so a feature PR there waits for the HTTP migration
# (test_feature_pass_waits_for_a_pending_migration). The other tests use a repo that
# already sends `payment_method`, with the webhook migration as the migration PR.

REGISTRY = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
WEBHOOK_CHANGE = "acmepay/2026-11-01/webhook-charge-source-renamed"
MIGRATION_BRANCH = "apimend/acmepay-2026-11-01"
FEATURE_BRANCH = "apimend/acmepay-2026-11-01-features"
FAILED_PASS = "no feature PR: listed in the digest"
NOT_VERIFIED = "fix not verified against the new spec"


def _commit(repo: Path, message: str) -> None:
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", message)


def _http_migrated(repo: Path, *, pin_version: bool = False) -> None:
    """The sample repo with its HTTP calls already sending `payment_method`. With
    `pin_version`, a test pins `Acme-Version: 2026-05-01` in a form the bump's
    test-expectation update doesn't read (set membership), so a version bump fails it."""
    for name in ("acme_shop/billing.py", "acme_shop/checkout.py"):
        path = repo / name
        text = path.read_text()
        assert '"source": ' in text
        path.write_text(text.replace('"source": ', '"payment_method": '))
    test = repo / "tests/test_billing.py"
    pinned = 'assert sent.headers["Acme-Version"] == "2026-05-01"'
    assert pinned in test.read_text()
    accepted = '{"2026-05-01"}' if pin_version else '("2026-05-01", "2026-11-01")'
    test.write_text(
        test.read_text().replace(pinned, f'assert sent.headers["Acme-Version"] in {accepted}')
    )
    _commit(repo, "use payment_method")


def _webhook_manifest() -> Manifest:
    """The webhook migration (from the registry manifest) plus the two features."""
    features = load_manifest(FEATURES)
    [webhook] = [c for c in load_manifest(REGISTRY).changes if c.id == WEBHOOK_CHANGE]
    feature_changes = [c for c in features.changes if c.category == "feature"]
    return features.model_copy(update={"changes": [webhook, *feature_changes]})


def _adopt(
    repo: Path,
    python: Path,
    fake: FakeGitHub,
    remote: Path,
    *,
    manifest: Manifest | None = None,
    stages: Stages | None = None,
) -> RunResult:
    """A run with `adoption: pr`, by default over the webhook migration and features."""
    return _run(
        repo,
        python,
        fake,
        remote,
        adoption="pr",
        manifest=manifest or _webhook_manifest(),
        stages=stages,
    )


def _pulls(fake: FakeGitHub) -> list[Any]:
    return [c for c in fake.writes if c.method == "POST" and c.path.endswith("/pulls")]


def _issue_posts(fake: FakeGitHub) -> list[Any]:
    """Issues opened, other than the digest issue."""
    return [
        c
        for c in fake.writes
        if c.method == "POST" and c.path == f"/repos/{fake.repo}/issues" and c.json
        if c.json["title"] != DIGEST_TITLE
    ]


def _remote_branches(remote: Path) -> list[str]:
    refs = _git(remote / "acme" / "shop.git", "for-each-ref", "--format=%(refname:short)")
    return refs.split()


def _features(
    repo: Path, python: Path, fake: FakeGitHub, remote: Path, *, stages: Stages | None = None
) -> RunResult:
    """`adoption: pr` over the manifest's feature changes alone: no migration is pending,
    so the feature pass runs (after `_http_migrated`, the fix verifies)."""
    full = load_manifest(FEATURES)
    only = full.model_copy(update={"changes": [c for c in full.changes if c.category == "feature"]})
    return _adopt(repo, python, fake, remote, manifest=only, stages=stages)


def _waits(url: str) -> str:
    return f"feature PR waits until {url} is merged or closed"


def test_adoption_pr_opens_a_standalone_feature_pr_on_features_branch(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()

    result = _features(sample_git_repo, sample_python, fake, remote)

    [feature] = _pulls(fake)
    assert feature.json["head"] == FEATURE_BRANCH
    assert feature.json["title"].startswith("feat(acmepay)")
    assert feature.json["draft"] is True  # autonomy draft_pr caps the feature PR too
    feature_meta = parse_meta(feature.json["body"])
    assert feature_meta is not None
    assert (feature_meta.change_ids, feature_meta.branch) == ([FEATURE], FEATURE_BRANCH)
    # The feature branch starts from HEAD and holds only the feature's change.
    feature_diff = _git(sample_git_repo, "diff", "main", FEATURE_BRANCH)
    assert '+ACME_VERSION = "2026-11-01"' in feature_diff
    assert "webhooks.py" not in feature_diff
    subject = _git(sample_git_repo, "log", "-1", "--format=%s", FEATURE_BRANCH)
    assert subject.startswith("feat(acmepay)")
    assert _remote_branches(remote) == [FEATURE_BRANCH]
    assert _issue_posts(fake) == []
    assert (result.branch, result.feature_branch) == (None, FEATURE_BRANCH)
    assert [(d.kind, item.number) for d, item in result.opened] == [("pull_request", 1)]
    assert [(d.change_id, d.action) for d in result.feature_decisions] == [
        (FEATURE, "draft_pr"),
        (UNUSED, "skip"),
    ]
    stored = _stored(fake)
    assert (stored.items["1"].kind, stored.items["1"].change_ids) == ("pull_request", [FEATURE])
    # The digest lists the adopted feature, marked with its PR.
    [issue] = _digest_issues(fake)
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, 1)]
    summary = render_summary(result)
    assert f"`{FEATURE}` | draft_pr" in summary
    assert result.opened[0][1].url in summary
    assert FEATURE_BRANCH in summary


def test_feature_pass_waits_while_the_migration_pr_is_open(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """The feature fix is verified against the whole new contract from HEAD, without the
    migration's edits, so it is not tried while a migration PR of the manifest is open:
    no LLM budget is spent on it, and the feature waits in the digest."""
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()

    first = _adopt(sample_git_repo, sample_python, fake, remote)

    [migration] = _pulls(fake)
    assert migration.json["head"] == MIGRATION_BRANCH
    url = first.opened[0][1].url
    assert _remote_branches(remote) == [MIGRATION_BRANCH]
    assert not [b for b in _git(sample_git_repo, "branch").split() if "features" in b]
    assert _issue_posts(fake) == []
    assert first.feature_branch is None
    feature = next(d for d in first.feature_decisions if d.change_id == FEATURE)
    # Prepare decides before publish opens the PR, so it has no URL yet.
    planned = "the migration PR this run opens"
    assert (feature.action, feature.reasons[-1]) == ("digest", _waits(planned))
    assert _waits(planned) in first.notes
    assert f"`{FEATURE}` | digest" in render_summary(first)
    [issue] = _digest_issues(fake)
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, None)]

    # Still open on the next run (known from memory): the feature keeps waiting.
    second = _adopt(sample_git_repo, sample_python, fake, remote)

    assert len(_pulls(fake)) == 1
    assert second.opened == []
    assert _waits(url) in second.notes
    feature = next(d for d in second.feature_decisions if d.change_id == FEATURE)
    assert (feature.action, feature.reasons[-1]) == ("digest", _waits(url))


def test_feature_pr_opens_once_the_migration_pr_is_merged(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()
    first = _adopt(sample_git_repo, sample_python, fake, remote)
    migration = first.opened[0][1].number
    fake.close(migration, merged=True)
    _git(sample_git_repo, "merge", "-q", "--no-edit", MIGRATION_BRANCH)

    second = _adopt(sample_git_repo, sample_python, fake, remote)

    _migration, feature = _pulls(fake)
    assert feature.json["head"] == FEATURE_BRANCH
    meta = parse_meta(feature.json["body"])
    assert meta is not None
    assert meta.change_ids == [FEATURE]
    assert second.feature_branch == FEATURE_BRANCH
    assert not any("feature PR waits" in n for n in second.notes)
    decision = next(d for d in second.feature_decisions if d.change_id == FEATURE)
    assert decision.action == "draft_pr"


def test_closed_migration_pr_does_not_hold_the_feature_pr(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """A migration PR closed without merging is a decision, not pending work."""
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()
    first = _adopt(sample_git_repo, sample_python, fake, remote)
    fake.close(first.opened[0][1].number, merged=False)

    second = _adopt(sample_git_repo, sample_python, fake, remote)

    _migration, feature = _pulls(fake)
    assert feature.json["head"] == FEATURE_BRANCH
    assert second.feature_branch == FEATURE_BRANCH
    assert not any("feature PR waits" in n for n in second.notes)


def test_feature_pr_branch_takes_r2_when_features_branch_exists(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()
    fake.refs[FEATURE_BRANCH] = "0" * 40  # an old feature branch, kept on GitHub

    result = _features(sample_git_repo, sample_python, fake, remote)

    [feature] = _pulls(fake)
    assert feature.json["head"] == f"{FEATURE_BRANCH}-r2"
    assert result.feature_branch == f"{FEATURE_BRANCH}-r2"
    assert f"{FEATURE_BRANCH}-r2" in _remote_branches(remote)
    meta = parse_meta(feature.json["body"])
    assert meta is not None
    assert meta.branch == f"{FEATURE_BRANCH}-r2"


def test_failed_feature_verification_goes_to_digest_not_issue(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """Review Focus 5. The repo's own tests pin the old `Acme-Version` (in a form the
    test-expectation update leaves alone), so the feature fix fails verification: no
    feature PR, no issue, no feature branch."""
    _http_migrated(sample_git_repo, pin_version=True)
    fake = FakeGitHub()

    result = _features(sample_git_repo, sample_python, fake, remote)

    assert _pulls(fake) == []
    assert _issue_posts(fake) == []
    assert _remote_branches(remote) == []
    assert not [b for b in _git(sample_git_repo, "branch").split() if "features" in b]
    assert result.feature_branch is None
    assert result.opened == []
    feature = next(d for d in result.feature_decisions if d.change_id == FEATURE)
    assert feature.action == "digest"
    assert feature.reasons == [NOT_VERIFIED, FAILED_PASS]
    [issue] = _digest_issues(fake)
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, None)]
    assert list(_stored(fake).items) == []
    assert f"`{FEATURE}` | digest | {NOT_VERIFIED}; {FAILED_PASS}" in render_summary(result)


def test_feature_pr_dedups_next_run(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()
    first = _features(sample_git_repo, sample_python, fake, remote)
    feature_pr = first.opened[0][1].number

    second = _features(sample_git_repo, sample_python, fake, remote)

    assert len(_pulls(fake)) == 1  # nothing new
    assert second.opened == []
    assert second.feature_branch is None
    decision = next(d for d in second.feature_decisions if d.change_id == FEATURE)
    assert decision.action == "skip"
    assert decision.reasons[0].startswith("already handled in ")
    [issue] = _digest_issues(fake)
    assert f"Adopted in #{feature_pr}" in issue["body"]
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, feature_pr)]


class _FeatureFixerFails:
    """The run's fixer, except that fixing FEATURE fails with a sandbox error."""

    def __init__(self, inner: Fixer) -> None:
        self._inner = inner

    async def fix(self, plans: list[MigrationPlan], state: RunState) -> Patch:
        if any(p.change_id == FEATURE for p in plans):
            raise SandboxError("worktree vanished")
        return await self._inner.fix(plans, state)


def test_feature_pass_error_keeps_the_run_and_memory(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()
    stages = build_stages(
        ApimendConfig(),
        from_spec=load_spec(OLD_SPEC),
        to_spec=load_spec_document(NEW_SPEC),
        python=sample_python,
        test_env=None,
        use_llm=False,
    )
    failing = replace(stages, fixer=_FeatureFixerFails(stages.fixer))

    result = _features(sample_git_repo, sample_python, fake, remote, stages=failing)

    assert _pulls(fake) == []
    assert result.opened == []
    assert _remote_branches(remote) == []
    assert _issue_posts(fake) == []
    note = "feature pass failed (worktree vanished); features listed in the digest"
    assert note in result.notes
    feature = next(d for d in result.feature_decisions if d.change_id == FEATURE)
    assert (feature.action, feature.reasons[-1]) == ("digest", FAILED_PASS)
    [issue] = _digest_issues(fake)
    assert FEATURE in issue["body"]
    stored = _stored(fake).digest
    assert stored is not None
    assert [e.change_id for e in stored.entries] == [FEATURE]


def test_feature_pr_is_recorded_when_worktree_cleanup_fails(
    sample_git_repo: Path, sample_python: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The feature PR is open on GitHub before its worktree is removed: a cleanup error
    must not lose it from the run or from memory, or the next run would open another."""
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()
    remove = sandbox.remove_worktree
    removed: list[Path] = []

    async def fails_second(wt: sandbox.Worktree) -> None:
        await remove(wt)
        removed.append(wt.git_root)
        if len(removed) == 2:  # the feature pass's (the first is the feature analysis')
            raise SandboxError("worktree removal failed")

    monkeypatch.setattr(sandbox, "remove_worktree", fails_second)

    result = _features(sample_git_repo, sample_python, fake, remote)

    [feature] = _pulls(fake)
    assert feature.json["head"] == FEATURE_BRANCH
    assert [(d.kind, item.number) for d, item in result.opened] == [("pull_request", 1)]
    assert result.feature_branch == FEATURE_BRANCH
    assert _stored(fake).items["1"].change_ids == [FEATURE]
    decision = next(d for d in result.feature_decisions if d.change_id == FEATURE)
    assert decision.action == "draft_pr"
    assert any("worktree removal failed" in n for n in result.notes)
    assert not any("listed in the digest" in n for n in result.notes)
    monkeypatch.undo()
    second = _features(sample_git_repo, sample_python, fake, remote)
    assert second.opened == []
    assert len(_pulls(fake)) == 1


def test_adoption_pr_with_autonomy_issue_skips_the_feature_pass(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    fake = FakeGitHub()

    result = _run(
        sample_git_repo,
        sample_python,
        fake,
        remote,
        autonomy="issue",
        adoption="pr",
        manifest=_webhook_manifest(),
    )

    assert _pulls(fake) == []
    assert not [b for b in _remote_branches(remote) if "features" in b]
    assert not [b for b in _git(sample_git_repo, "branch").split() if "features" in b]
    assert result.feature_branch is None
    feature = next(d for d in result.feature_decisions if d.change_id == FEATURE)
    assert feature.action == "digest"
    assert feature.reasons[-1] == FAILED_PASS
    [issue] = _digest_issues(fake)
    assert FEATURE in issue["body"]
