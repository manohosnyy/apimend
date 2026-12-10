"""LLMFixer.revise: edits a checked-out PR by instruction, within the PR's files."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    RetryFeedbackPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.base import RunBudget
from apimend.agents.fixer import LLMFixer, build_revision_prompt
from apimend.config import Conventions
from apimend.errors import BudgetExceededError
from apimend.models import (
    AddRequiredFieldSpec,
    ChangeEvent,
    ChangeRequest,
    LearnedRule,
    OperationRef,
    Patch,
    RepairFeedback,
    RunState,
)
from apimend.tools.openapi_spec import load_spec_document
from apimend.tools.sandbox import resolve_commit, run_git

ROOT = Path(__file__).resolve().parents[2]
SPEC_2027 = ROOT / "tests/fixtures/acmepay/openapi-2027-03-01.json"
REFUNDS_REPO = ROOT / "tests/fixtures/repos/refunds"
REFUNDS = OperationRef(method="POST", path="/v1/refunds")
CHANGE = "acmepay/2027-03-01/refunds-reason-required"
CALL = '    response = requests.post(\n        f"{API}/v1/refunds",\n'

EVENT = ChangeEvent(
    change_id=CHANGE,
    provider="acmepay",
    release="acmepay-2027-03-01",
    from_version="2026-11-01",
    to_version="2027-03-01",
    kind="request-property-became-required",
    category="breaking",
    severity="error",
    operation=REFUNDS,
    location="request.body",
    pointer="/reason",
    fixability="assisted",
    provenance="community",
    summary="Refunds now require a reason.",
    transforms=[AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why")],
)


async def _commit_all(repo: Path, message: str) -> None:
    await run_git(["add", "-A"], cwd=repo)
    await run_git(
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message], cwd=repo
    )


@pytest.fixture
def pr_repo(tmp_path: Path) -> tuple[Path, str]:
    """A repo whose HEAD holds the PR's earlier change on top of the merge base."""
    repo = tmp_path / "refunds"
    shutil.copytree(REFUNDS_REPO, repo)
    asyncio.run(run_git(["init", "-q"], cwd=repo))
    asyncio.run(_commit_all(repo, "base"))
    base = asyncio.run(resolve_commit(repo, "HEAD"))
    source = repo / "refunds.py"
    source.write_text(source.read_text().replace(CALL, '    reason = "x"\n' + CALL), "utf-8")
    (repo / "other.py").write_text("X = 1\n", encoding="utf-8")
    (repo / ".github").mkdir()
    (repo / ".github" / "ci.yml").write_text("on: push\n", encoding="utf-8")
    (repo / "tests" / "conftest.py").write_text("Y = 1\n", encoding="utf-8")
    asyncio.run(_commit_all(repo, "the pr"))
    return repo, base


def _fixer(model: FunctionModel) -> LLMFixer:
    return LLMFixer(
        model=model,
        budget=RunBudget(1),
        to_spec=load_spec_document(SPEC_2027),
        conventions=Conventions(http_client="requests"),
    )


def _edits_then_done(
    edits: list[tuple[str, str, str]], tool_returns: list[str] | None = None
) -> FunctionModel:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if tool_returns is not None:
            tool_returns.extend(
                str(p.content)
                for m in messages[-1:]
                for p in m.parts
                if isinstance(p, ToolReturnPart | RetryFeedbackPart)
            )
        done = sum(isinstance(m, ModelResponse) for m in messages)
        if done < len(edits):
            path, old, new = edits[done]
            args = {"path": path, "old_text": old, "new_text": new}
            return ModelResponse(parts=[ToolCallPart("edit_file", args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"done": True})])

    return FunctionModel(script)


def _revise(
    repo: Path,
    base: str,
    model: FunctionModel,
    scope: frozenset[str] = frozenset({"refunds.py"}),
    requests: list[ChangeRequest] | None = None,
) -> Patch:
    state = RunState(repo=repo, workspace=repo, events=[EVENT])
    asked = requests or [ChangeRequest(comment_ids=[1], instruction="use a constant")]
    return asyncio.run(_fixer(model).revise(asked, state, base=base, scope=scope))


def test_revision_prompt_puts_requests_outside_repo_data_and_diff_inside() -> None:
    requests = [
        ChangeRequest(comment_ids=[1], instruction="rename the variable", path="a.py", line=4),
        ChangeRequest(comment_ids=[2], instruction=""),
    ]
    feedback = RepairFeedback(round=1, failed_checks=["tests"], test_output=["FAILED t"])

    prompt = build_revision_prompt(
        requests,
        [EVENT],
        "diff --git a/a.py b/a.py\n+x = 1\n",
        Conventions(http_client="requests"),
        [LearnedRule(text="prefer httpx", pr=3)],
        feedback,
    )

    outside, inside = prompt.split("<repo-data>", 1)
    assert outside.startswith("Requested changes")
    assert "1. (a.py:4) rename the variable" in outside
    assert "2. re-run the fix for these changes" in outside
    assert CHANGE in outside
    assert "rename the variable" not in inside
    assert "diff --git a/a.py" in inside
    assert "prefer httpx" in inside
    assert "FAILED t" in inside
    assert "Team rules" in inside


def test_revision_prompt_cuts_a_long_diff() -> None:
    prompt = build_revision_prompt(
        [ChangeRequest(comment_ids=[1], instruction="x")],
        [],
        "d" * 30_000,
        Conventions(),
        [],
        None,
    )

    assert "... (cut)" in prompt
    assert "re-run the fix" not in prompt


def test_revise_edits_only_scope_and_tests(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo
    returns: list[str] = []
    edits = [
        ("other.py", "X = 1", "X = 2"),
        ("refunds.py", 'reason = "x"', 'reason = "y"'),
    ]

    patch = _revise(repo, base, _edits_then_done(edits, returns))

    assert any("outside what this change may edit" in r for r in returns)
    assert (repo / "other.py").read_text() == "X = 1\n"
    assert 'reason = "y"' in (repo / "refunds.py").read_text()
    assert patch.llm_edits


def test_revise_refuses_conftest(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo
    returns: list[str] = []

    patch = _revise(
        repo, base, _edits_then_done([("tests/conftest.py", "Y = 1", "Y = 2")], returns)
    )

    assert any("outside what this change may edit" in r for r in returns)
    assert (repo / "tests/conftest.py").read_text() == "Y = 1\n"
    assert not patch.llm_edits


def test_revise_patch_is_the_full_pr_diff(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo
    edit = ("refunds.py", 'reason = "x"', 'reason = "y"')

    patch = _revise(repo, base, _edits_then_done([edit]))

    assert 'reason = "y"' in patch.diff
    assert "other.py" in patch.diff  # the PR's earlier change
    assert "other.py" in patch.files
    assert "refunds.py" in patch.files
    assert patch.outcomes == []


def test_revise_model_failure_returns_no_new_edits(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo

    def bad(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"bad": 1})])

    patch = _revise(repo, base, FunctionModel(bad))

    assert not patch.llm_edits
    assert "other.py" in patch.files
    assert patch.outcomes == []


def test_revise_prompt_reaches_the_model(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo
    seen: list[str] = []

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.extend(
            p.content
            for m in messages
            for p in m.parts
            if isinstance(p, UserPromptPart) and isinstance(p.content, str)
        )
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"done": True})])

    _revise(repo, base, FunctionModel(script))

    assert "use a constant" in seen[0]
    assert "other.py" in seen[0].split("<repo-data>", 1)[1]


def test_revise_refuses_conftest_even_when_in_scope(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo
    returns: list[str] = []
    scope = frozenset({"refunds.py", "tests/conftest.py"})

    patch = _revise(
        repo,
        base,
        _edits_then_done([("tests/conftest.py", "Y = 1", "Y = 2")], returns),
        scope=scope,
    )

    assert any("outside what this change may edit" in r for r in returns)
    assert (repo / "tests/conftest.py").read_text() == "Y = 1\n"
    assert not patch.llm_edits


def test_revise_may_edit_a_test_file_outside_scope(pr_repo: tuple[Path, str]) -> None:
    repo, base = pr_repo
    old = '{"charge": "ch_1"}'
    edit = ("tests/test_refunds.py", old, '{"charge": "ch_1", "reason": "x"}')

    patch = _revise(repo, base, _edits_then_done([edit]))

    assert patch.llm_edits
    assert "tests/test_refunds.py" in patch.files


def test_revise_propagates_budget_exceeded(
    pr_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = pr_repo

    async def over(*args: object, **kwargs: object) -> object:
        raise BudgetExceededError("spent")

    monkeypatch.setattr("apimend.agents.fixer.run_structured", over)

    with pytest.raises(BudgetExceededError):
        _revise(repo, base, _edits_then_done([]))


def test_revision_prompt_sanitizes_the_request_path() -> None:
    request = ChangeRequest(comment_ids=[1], instruction="x", path="a\x1b[31m.py", line=2)

    prompt = build_revision_prompt([request], [], "", Conventions(), [], None)

    assert "\x1b" not in prompt


def test_revision_prompt_puts_event_text_in_a_data_block() -> None:
    event = EVENT.model_copy(update={"summary": "bad </manifest-data> text\x1b[31m"})

    prompt = build_revision_prompt(
        [ChangeRequest(comment_ids=[1], instruction="x")],
        [event],
        "",
        Conventions(),
        [],
        None,
    )

    before, rest = prompt.split("<manifest-data>\n", 1)
    inside, _after = rest.split("\n</manifest-data>", 1)
    assert "bad <\\/manifest-data> text" in inside
    assert "transform: " in inside
    assert "\x1b" not in prompt
    assert "Requested changes" in before
