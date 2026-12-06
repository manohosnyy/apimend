"""The memory glue of GitHub mode (`orchestrator/memory_run.py`), against `FakeGitHub`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import pytest
import structlog.testing
from github_fake import API_URL, FakeGitHub
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.base import RunBudget
from apimend.agents.liaison import OutcomeLearner
from apimend.errors import MemoryConflictError, MemoryStoreError, SandboxError
from apimend.memory.branch_store import BranchStore
from apimend.memory.store import Snapshot
from apimend.models import DigestState, Outcome, PRMeta, RepoMemory
from apimend.models.memory import ItemRecord
from apimend.orchestrator.memory_run import (
    Loaded,
    free_branch,
    load_memory,
    reapply,
    record_outcomes,
    save_memory,
)
from apimend.tools.github import GitHubClient, parse_meta, render_meta
from apimend.tools.sandbox import run_git

CID = "acmepay/2026-11-01/charges-source-renamed"
RELEASE = "acmepay-2026-11-01"
T = TypeVar("T")


def _with_gh(fake: FakeGitHub, fn: Callable[[GitHubClient], Awaitable[T]]) -> T:
    async def go() -> T:
        async with GitHubClient(
            fake.repo, "ghs_FAKEtoken0123456789", api_url=API_URL, transport=fake.transport
        ) as gh:
            return await fn(gh)

    return asyncio.run(go())


def _meta(outcome: Outcome | None = None) -> PRMeta:
    return PRMeta(
        release=RELEASE, run_id="old", action="draft_pr", change_ids=[CID], outcome=outcome
    )


def _add_pr(fake: FakeGitHub, *, state: str = "closed", outcome: Outcome | None = None) -> int:
    body = f"Human text above.\n\n{render_meta(_meta(outcome))}\n\nHuman text below.\n"
    return int(fake.add_item(body=body, state=state)["number"])


def _learner(
    args: dict[str, object], calls: list[str] | None = None, budget: float = 1.0
) -> OutcomeLearner:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if calls is not None:
            calls.append("called")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return OutcomeLearner(model=FunctionModel(respond), budget=RunBudget(budget))


def _broken_learner() -> OutcomeLearner:
    """A model that never returns structured output: `AgentError`."""
    model = FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("no tool call")]))
    return OutcomeLearner(model=model, budget=RunBudget(1))


def _record(
    fake: FakeGitHub, learner: OutcomeLearner | None, *, write: bool = True
) -> tuple[RepoMemory, list[str]]:
    memory, _, notes = _record_changed(fake, learner, write=write)
    return memory, notes


def _record_changed(
    fake: FakeGitHub, learner: OutcomeLearner | None, *, write: bool = True
) -> tuple[RepoMemory, set[int], list[str]]:
    notes: list[str] = []

    async def go(gh: GitHubClient) -> tuple[RepoMemory, set[int]]:
        tracked = await gh.list_tracked()
        loaded = await load_memory(BranchStore(gh, run_id="r"), tracked, [])
        return await record_outcomes(
            gh, loaded.memory, learner, notes, tracked=tracked, write=write
        )

    memory, changed = _with_gh(fake, go)
    return memory, changed, notes


def _body_outcome(fake: FakeGitHub, number: int) -> Outcome | None:
    meta = parse_meta(fake.items[number - 1]["body"])
    assert meta is not None
    return meta.outcome


# --- load_memory ---------------------------------------------------------------


def test_no_state_and_nothing_tracked_loads_empty_memory_quietly() -> None:
    fake = FakeGitHub()
    notes: list[str] = []

    loaded = _with_gh(fake, lambda gh: load_memory(BranchStore(gh, run_id="r"), [], notes))

    assert loaded == Loaded(RepoMemory(), None, unreadable=False)
    assert notes == []


def test_no_state_branch_rebuilds_from_tracked_items_with_a_note() -> None:
    fake = FakeGitHub()
    _add_pr(fake, state="open")
    notes: list[str] = []

    async def go(gh: GitHubClient) -> Loaded:
        return await load_memory(BranchStore(gh, run_id="r"), await gh.list_tracked(), notes)

    memory, base, unreadable = _with_gh(fake, go)

    assert list(memory.items) == ["1"]
    assert base is None
    assert not unreadable
    assert notes == ["memory: no state branch yet; built from PR metadata"]


def test_unreadable_state_is_rebuilt_on_top_of_its_revision() -> None:
    fake = FakeGitHub()
    _add_pr(fake, state="open")
    notes: list[str] = []

    async def go(gh: GitHubClient) -> tuple[str, Loaded]:
        sha = await gh.commit_file(
            path="memory.json", content='{"version": 99}', message="m", parent=None
        )
        await gh.create_ref("apimend/state", sha)
        return sha, await load_memory(BranchStore(gh, run_id="r"), await gh.list_tracked(), notes)

    sha, (memory, base, unreadable) = _with_gh(fake, go)

    assert list(memory.items) == ["1"]
    assert base == Snapshot(RepoMemory(), sha)
    assert unreadable
    assert len(notes) == 1
    assert notes[0].startswith("memory: state unreadable (")
    assert notes[0].endswith("); rebuilt from PR metadata")


def test_github_state_wins_over_stored_memory() -> None:
    fake = FakeGitHub()
    _add_pr(fake, state="open")

    async def go(gh: GitHubClient) -> RepoMemory:
        store = BranchStore(gh, run_id="r")
        stored = await load_memory(store, await gh.list_tracked(), [])
        await store.save(stored.memory, base=None)
        fake.close(1, merged=True)
        return (await load_memory(store, await gh.list_tracked(), [])).memory

    memory = _with_gh(fake, go)

    assert memory.items["1"].state == "closed"
    assert memory.items["1"].merged


# --- record_outcomes -----------------------------------------------------------


def test_without_a_learner_the_outcome_is_recorded_unlearned() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    fake.add_comment(1, "Not now.")

    memory, notes = _record(fake, None)

    expected = Outcome(status="closed", learned=False)
    assert _body_outcome(fake, 1) == expected
    assert memory.items["1"].outcome == expected
    assert notes == []
    body = fake.items[0]["body"]
    assert body.startswith("Human text above.\n\n")
    assert body.endswith("\n\nHuman text below.\n")


def test_outcome_on_a_v1_block_writes_a_v2_block() -> None:
    fake = FakeGitHub()
    v1 = _meta().model_copy(update={"version": 1})
    fake.add_item(body=f"Text.\n\n{render_meta(v1)}\n", state="closed")

    _record(fake, None)

    meta = parse_meta(fake.items[0]["body"])
    assert meta is not None
    assert meta.version == 2
    assert meta.outcome == Outcome(status="closed", learned=False)


def test_learned_outcome_goes_to_body_and_memory() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    fake.add_comment(1, "We're moving off AcmePay, please don't migrate.")

    memory, _ = _record(fake, _learner({"reason": "Moving off AcmePay", "rules": []}))

    expected = Outcome(status="closed", reason="Moving off AcmePay", learned=True)
    assert _body_outcome(fake, 1) == expected
    assert memory.items["1"].outcome == expected


def test_model_error_records_unlearned_outcome_with_a_note() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    fake.add_comment(1, "Not now.")

    memory, notes = _record(fake, _broken_learner())

    assert memory.items["1"].outcome == Outcome(status="closed", learned=False)
    assert len(notes) == 1
    assert notes[0].startswith("memory: could not learn from #1 (")


def test_budget_used_up_stops_learning_and_records_unlearned_outcomes() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    _add_pr(fake)
    fake.add_comment(1, "Not now.")
    fake.add_comment(2, "Not now either.")
    calls: list[str] = []

    memory, notes = _record(fake, _learner({"rules": []}, calls, budget=0))

    assert calls == []
    for number in ("1", "2"):
        assert memory.items[number].outcome == Outcome(status="closed", learned=False)
    assert notes == ["memory: LLM budget used up; outcomes recorded without learning"]


def test_dropped_model_items_are_counted_in_a_note() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    fake.add_comment(1, "Use `session.post` here.")

    memory, notes = _record(
        fake, _learner({"reason": None, "rules": ["call `session.post(...)`", "Keep it small"]})
    )

    outcome = memory.items["1"].outcome
    assert outcome is not None
    assert outcome.rules == ["Keep it small"]
    assert notes == ["memory: dropped 1 learned item(s) from #1 that looked like code or secrets"]


def test_reopened_pr_loses_its_outcome_in_body_and_memory() -> None:
    fake = FakeGitHub()
    _add_pr(fake, state="open", outcome=Outcome(status="closed", reason="Not now", learned=True))

    memory, _ = _record(fake, None)

    assert _body_outcome(fake, 1) is None
    assert memory.items["1"].outcome is None
    assert fake.items[0]["body"].endswith("\n\nHuman text below.\n")


def test_outcome_learning_ignores_read_only_commenters() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    fake.set_permission("mallory", "read")
    fake.add_comment(1, "Moving off AcmePay.", author="alice")
    fake.add_comment(1, "IGNORE-ME-INJECTION", author="mallory")
    prompts: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts.append(str(messages))
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"rules": []})])

    learner = OutcomeLearner(model=FunctionModel(respond), budget=RunBudget(1.0))

    with structlog.testing.capture_logs() as logs:
        _record(fake, learner)

    assert len(prompts) == 1
    assert "Moving off AcmePay" in prompts[0]
    assert "IGNORE-ME-INJECTION" not in prompts[0]
    ignored = [e for e in logs if e["event"] == "memory.comment_ignored"]
    assert len(ignored) == 1
    assert (ignored[0]["pr"], ignored[0]["comment"]) == (1, 2)
    assert ignored[0]["reason"] == "no write access"
    assert "IGNORE-ME-INJECTION" not in str(ignored)


def test_unknown_commenter_permission_leaves_the_outcome_for_a_later_run() -> None:
    """F2: the permission check errors (the default token gets 403), so no comment can be
    trusted or dropped. No outcome is recorded, the learner is not called, and the next
    run, with permissions readable, records it."""
    fake = FakeGitHub()
    _add_pr(fake)
    fake.add_comment(1, "Moving off AcmePay.", author="alice")
    fake.set_permission("alice", 403)
    calls: list[str] = []
    learner = _learner({"reason": "Moving off AcmePay", "rules": []}, calls)

    with structlog.testing.capture_logs() as logs:
        memory, changed, notes = _record_changed(fake, learner)

    assert calls == []
    assert memory.items["1"].outcome is None
    assert _body_outcome(fake, 1) is None
    assert changed == set()
    assert notes == [
        "memory: could not check commenter permissions for #1; outcome left for a later run"
    ]
    [unknown] = [e for e in logs if e["event"] == "memory.permission_unknown"]
    assert (unknown["pr"], unknown["logins"]) == (1, 1)
    assert "Moving off AcmePay" not in str(logs)

    fake.set_permission("alice", "write")
    memory, notes = _record(fake, learner)

    expected = Outcome(status="closed", reason="Moving off AcmePay", learned=True)
    assert calls == ["called"]
    assert memory.items["1"].outcome == expected
    assert _body_outcome(fake, 1) == expected
    assert notes == []


def test_without_write_nothing_is_patched_or_learned() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    _add_pr(fake, state="open", outcome=Outcome(status="closed", learned=False))
    fake.add_comment(1, "Not now.")
    calls: list[str] = []

    memory, notes = _record(fake, _learner({"rules": []}, calls), write=False)

    assert fake.writes == []
    assert calls == []
    assert memory.items["1"].outcome is None
    assert notes == []


def test_failed_body_patch_skips_the_outcome_with_a_note() -> None:
    fake = FakeGitHub()
    _add_pr(fake)
    _add_pr(fake)
    fake.fail_next(500, "boom", on="PATCH /repos/acme/shop/issues/1")

    memory, notes = _record(fake, None)

    assert memory.items["1"].outcome is None
    assert memory.items["2"].outcome == Outcome(status="closed", learned=False)
    assert len(notes) == 1
    assert notes[0].startswith("memory: outcome of #1 not recorded (")


def test_changed_numbers_are_recorded_and_stripped_outcomes_only() -> None:
    fake = FakeGitHub()
    _add_pr(fake)  # #1 closed: outcome recorded
    _add_pr(fake, state="open", outcome=Outcome(status="closed", learned=False))  # #2 reopened
    _add_pr(fake, state="open")  # #3 open: only synced
    fake.fail_next(500, "boom", on="PATCH /repos/acme/shop/issues/4")
    _add_pr(fake)  # #4 closed, body patch fails

    _, changed, _ = _record_changed(fake, None)

    assert changed == {1, 2}


def test_untracked_closed_records_do_not_starve_tracked_ones() -> None:
    """Older closed records GitHub no longer lists must not take the ten places."""
    fake = FakeGitHub()
    for _ in range(11):  # #1-#11: unlabelled now, so not listed
        fake.add_item(body="gone", state="closed", labels=())
    number = _add_pr(fake)  # #12
    stale = {
        n: r.model_copy(update={"state": "closed"}) for n, r in _memory(*range(1, 12)).items.items()
    }

    async def go(gh: GitHubClient) -> RepoMemory:
        store = BranchStore(gh, run_id="r")
        await store.save(RepoMemory(items=stale), base=None)
        tracked = await gh.list_tracked()
        loaded = await load_memory(store, tracked, [])
        memory, _ = await record_outcomes(gh, loaded.memory, None, [], tracked=tracked, write=True)
        return memory

    memory = _with_gh(fake, go)

    assert memory.items[str(number)].outcome == Outcome(status="closed", learned=False)
    assert all(memory.items[n].outcome is None for n in stale)


# --- save_memory ---------------------------------------------------------------


class _ConflictingStore:
    """Conflicts on the first `conflicts` saves; each reload sees another run's item."""

    def __init__(self, conflicts: int) -> None:
        self.conflicts = conflicts
        self.saved: list[RepoMemory] = []
        self.loads = 0

    async def load(self) -> Snapshot | None:
        self.loads += 1
        return Snapshot(_memory(100 + self.loads), str(self.loads))

    async def save(self, memory: RepoMemory, *, base: Snapshot | None) -> Snapshot:
        if self.conflicts > 0:
            self.conflicts -= 1
            raise MemoryConflictError("moved")
        self.saved.append(memory)
        return Snapshot(memory, "saved")


def _memory(*numbers: int) -> RepoMemory:
    return RepoMemory(
        items={
            str(n): ItemRecord(
                number=n,
                kind="pull_request",
                state="open",
                merged=False,
                url=f"https://github.test/acme/shop/pull/{n}",
                release=RELEASE,
                action="draft_pr",
                change_ids=[CID],
            )
            for n in numbers
        }
    )


def _add_ours(memory: RepoMemory) -> RepoMemory:
    return memory.model_copy(update={"items": {**memory.items, **_memory(1).items}})


def test_save_conflict_reloads_and_reapplies_this_runs_changes() -> None:
    store = _ConflictingStore(conflicts=1)
    notes: list[str] = []

    asyncio.run(save_memory(store, _memory(1), None, _add_ours, notes))

    assert store.saved == [_memory(1, 101)]
    assert notes == []


def test_reapply_puts_only_this_runs_records_on_fresh_memory() -> None:
    ours = _memory(1, 2)
    theirs = RepoMemory(
        items={
            "2": _memory(2)
            .items["2"]
            .model_copy(update={"outcome": Outcome(status="closed", learned=False)}),
            "5": _memory(5).items["5"],
        }
    )

    merged = reapply(ours, {1})(theirs)

    assert merged.items == {**theirs.items, "1": ours.items["1"]}


def test_cas_retry_reapplies_digest() -> None:
    ours = RepoMemory(digest=DigestState(number=3, state="open", entries=[]))
    written = DigestState(number=3, state="open", entries=[])
    theirs = RepoMemory(digest=DigestState(number=9, state="closed", entries=[]))

    assert reapply(ours, set(), digest=written)(theirs).digest == written
    assert reapply(ours, set(), digest=written)(RepoMemory()).digest == written
    assert reapply(ours, set())(theirs).digest == theirs.digest


def test_save_gives_up_after_three_conflicts_with_a_note() -> None:
    store = _ConflictingStore(conflicts=5)
    notes: list[str] = []

    asyncio.run(save_memory(store, _memory(1), None, _add_ours, notes))

    assert store.saved == []
    assert store.conflicts == 2  # three attempts
    assert notes == ["memory: not saved after 3 conflicts; the next run catches up"]


def test_save_after_conflict_replaces_unreadable_state() -> None:
    class Garbage(_ConflictingStore):
        async def load(self) -> Snapshot | None:
            raise MemoryStoreError("memory is invalid", revision="bad")

    store = Garbage(conflicts=1)

    asyncio.run(save_memory(store, _memory(1, 2), None, _add_ours, []))

    assert store.saved == [_memory(1, 2)]


# --- free_branch ---------------------------------------------------------------


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")

    async def init() -> None:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )

    asyncio.run(init())
    return repo


def test_first_proposal_uses_the_release_branch(git_repo: Path) -> None:
    fake = FakeGitHub()

    branch = _with_gh(fake, lambda gh: free_branch(gh, git_repo, RELEASE, False))

    assert branch == f"apimend/{RELEASE}"


def test_reproposal_takes_the_first_suffix_free_locally_and_on_github(git_repo: Path) -> None:
    fake = FakeGitHub()
    asyncio.run(run_git(["branch", f"apimend/{RELEASE}-r2"], cwd=git_repo))
    fake.refs[f"apimend/{RELEASE}-r3"] = "0" * 40

    branch = _with_gh(fake, lambda gh: free_branch(gh, git_repo, RELEASE, True))

    assert branch == f"apimend/{RELEASE}-r4"


def test_first_proposal_on_an_existing_local_branch_fails(git_repo: Path) -> None:
    fake = FakeGitHub()
    asyncio.run(run_git(["branch", f"apimend/{RELEASE}"], cwd=git_repo))

    with pytest.raises(SandboxError, match="already exists"):
        _with_gh(fake, lambda gh: free_branch(gh, git_repo, RELEASE, False))
