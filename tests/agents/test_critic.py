"""The Critic: an independent review of the diff, never of the Fixer's reasoning."""

from __future__ import annotations

import asyncio
import inspect
import shutil
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from structlog.testing import capture_logs

from apimend.agents.base import RunBudget
from apimend.agents.fixer import LLMFixer
from apimend.agents.planner import LLMPlanner
from apimend.agents.verifier import CriticVerifier, LLMCritic, build_critic_prompt
from apimend.config import Conventions
from apimend.models import (
    AddRequiredFieldSpec,
    CallSite,
    ChangeEvent,
    CheckResult,
    ImpactReport,
    OperationRef,
    Patch,
    RunState,
    SiteOutcome,
    Stage,
    VerificationReport,
)
from apimend.orchestrator.pipeline import Pipeline
from apimend.tools.openapi_spec import load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
SPEC_2027 = ROOT / "tests/fixtures/acmepay/openapi-2027-03-01.json"
REFUNDS_REPO = ROOT / "tests/fixtures/repos/refunds"
REFUNDS = OperationRef(method="POST", path="/v1/refunds")
CHANGE = "acmepay/2027-03-01/refunds-reason-required"
MARKER = "FIXER-SECRET-REASONING-7c1e"
SITE = CallSite(file="refunds.py", line=7, column=16, client="requests", operation=REFUNDS)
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
    guidance="Send reason='requested_by_customer' unless the code knows better.",
)


def _passed(*extra: CheckResult) -> VerificationReport:
    checks = [
        CheckResult(name=name, status="passed", summary="ok")
        for name in ("secret_guard", "tests", "contract")
    ]
    return VerificationReport(checks=[*checks, *extra])


class FakeStatic:
    def __init__(self, report: VerificationReport) -> None:
        self.report = report

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        return self.report


def _review(accept: bool, objections: list[dict[str, object]], seen: list[str]) -> FunctionModel:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.extend(repr(part) for message in messages for part in message.parts)
        body: dict[str, object] = {"accept": accept, "objections": objections}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, body)])

    return FunctionModel(script)


def _critic(model: FunctionModel) -> LLMCritic:
    return LLMCritic(model=model, budget=RunBudget(1), to_spec=load_spec_document(SPEC_2027))


def _llm_patch() -> Patch:
    outcome = SiteOutcome(
        change_id=CHANGE, file="refunds.py", line=7, column=16, status="applied", by="llm"
    )
    return Patch(
        diff="diff --git a/refunds.py b/refunds.py\n", files=["refunds.py"], outcomes=[outcome]
    )


def _verify(
    static: VerificationReport, critic: LLMCritic | None, patch: Patch
) -> VerificationReport:
    verifier = CriticVerifier(FakeStatic(static), critic)
    state = RunState(repo=Path("/r"), events=[EVENT])
    return asyncio.run(verifier.verify(patch, state))


def test_critic_reject_becomes_failed_check_with_objections() -> None:
    objection: dict[str, object] = {
        "change_id": CHANGE,
        "file": "refunds.py",
        "line": 9,
        "problem": "no\x1b reason",
    }
    report = _verify(_passed(), _critic(_review(False, [objection], [])), _llm_patch())

    critic = report.check("critic")
    assert critic is not None
    assert critic.status == "failed"
    assert not report.passed
    [found] = report.objections
    assert (found.file, found.line, found.problem) == ("refunds.py", 9, "no reason")


def test_critic_reject_without_objections_counts_as_one() -> None:
    report = _verify(_passed(), _critic(_review(False, [], [])), _llm_patch())

    assert [o.problem for o in report.objections] == ["rejected without a reason"]


def test_the_log_names_the_changes_the_critic_reviews() -> None:
    other = EVENT.model_copy(update={"change_id": f"{CHANGE}-2"})
    critic = _critic(_review(True, [], []))

    with capture_logs() as logs:
        asyncio.run(critic.review("diff", [EVENT, other], Path("/r")))

    assert [e["about"] for e in logs if e["event"] == "model.asked"] == [f"{CHANGE}, {CHANGE}-2"]


def test_critic_accept_passes() -> None:
    report = _verify(_passed(), _critic(_review(True, [], [])), _llm_patch())

    critic = report.check("critic")
    assert critic is not None
    assert critic.status == "passed"
    assert report.passed


def test_critic_skipped_when_static_checks_fail() -> None:
    failed = VerificationReport(
        checks=[CheckResult(name="tests", status="failed", summary="1 failed")]
    )

    def never(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the critic must not run")

    report = _verify(failed, _critic(FunctionModel(never)), _llm_patch())

    critic = report.check("critic")
    assert critic is not None
    assert (critic.status, critic.summary) == ("skipped", "static checks failed")


def test_critic_not_run_for_codemod_only_patch() -> None:
    outcome = SiteOutcome(change_id=CHANGE, file="a.py", line=1, column=1, status="applied")
    patch = Patch(diff="d", files=["a.py"], outcomes=[outcome])

    report = _verify(_passed(), None, patch)

    assert report.check("critic") is None
    assert report.passed


def test_llm_patch_without_critic_model_fails() -> None:
    report = _verify(_passed(), None, _llm_patch())

    critic = report.check("critic")
    assert critic is not None
    assert (critic.status, critic.summary) == ("failed", "no critic model configured")


def test_critic_model_failure_is_an_error() -> None:
    def broken(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"bad": 1})])

    report = _verify(_passed(), _critic(FunctionModel(broken)), _llm_patch())

    critic = report.check("critic")
    assert critic is not None
    assert critic.status == "error"


# --- the isolation proof ----------------------------------------------------------------


class OneEvent:
    async def watch(self, state: RunState) -> list[ChangeEvent]:
        return [EVENT]


class OneSite:
    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        return ImpactReport(change_id=event.change_id, call_sites=[SITE])


def _reasoning_fixer() -> FunctionModel:
    """Thinks out loud with the marker, writes it into a comment, removes the comment,
    and puts it in its note: none of it may reach the Critic."""
    comment = f"    # {MARKER}\n"
    steps = [
        ("refunds.py", CALL, comment + CALL),
        ("refunds.py", comment + CALL, CALL),
        (
            "refunds.py",
            '        json={"charge": charge_id},\n',
            '        json={"charge": charge_id, "reason": "requested_by_customer"},\n',
        ),
    ]

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        done = sum(isinstance(m, ModelResponse) for m in messages)
        thought = TextPart(f"{MARKER}: I will add the reason field")
        if done < len(steps):
            path, old, new = steps[done]
            call = ToolCallPart("edit_file", {"path": path, "old_text": old, "new_text": new})
            return ModelResponse(parts=[thought, call])
        report = {
            "sites": [
                {
                    "file": "refunds.py",
                    "line": 7,
                    "status": "applied",
                    "note": f"{MARKER} added reason",
                }
            ]
        }
        return ModelResponse(parts=[thought, ToolCallPart(info.output_tools[0].name, report)])

    return FunctionModel(script)


@pytest.fixture
def refunds_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "refunds"
    shutil.copytree(REFUNDS_REPO, repo)

    async def init() -> None:
        await run_git(["init", "-q"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )

    asyncio.run(init())
    return repo


def test_critic_never_receives_fixer_reasoning(refunds_repo: Path) -> None:
    to_spec = load_spec_document(SPEC_2027)
    seen: list[str] = []
    budget = RunBudget(1)
    pipeline = Pipeline(
        watcher=OneEvent(),
        analyst=OneSite(),
        planner=LLMPlanner(
            model=None, fixer_available=True, budget=budget, conventions=Conventions()
        ),
        fixer=LLMFixer(
            model=_reasoning_fixer(), budget=budget, to_spec=to_spec, conventions=Conventions()
        ),
        verifier=CriticVerifier(
            FakeStatic(_passed()),
            LLMCritic(model=_review(True, [], seen), budget=budget, to_spec=to_spec),
        ),
    )

    state = asyncio.run(
        pipeline.run(RunState(repo=refunds_repo, workspace=refunds_repo), stop_after=Stage.VERIFIED)
    )

    assert state.patch is not None
    assert any(MARKER in o.detail for o in state.patch.outcomes)  # the Fixer did say it
    assert '"reason": "requested_by_customer"' in state.patch.diff
    assert seen, "the critic was never called"
    assert not [part for part in seen if MARKER in part]
    assert list(inspect.signature(build_critic_prompt).parameters) == [
        "diff",
        "events",
        "excerpts",
    ]


def test_critic_fails_closed_on_a_diff_too_large_to_review() -> None:
    def never(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("an oversized diff must not be sent for review")

    big = _llm_patch().model_copy(update={"diff": "+x\n" * 30_000})

    report = _verify(_passed(), _critic(FunctionModel(never)), big)

    critic = report.check("critic")
    assert critic is not None
    assert (critic.status, critic.summary) == ("failed", "diff too large for review")


def test_critic_runs_when_the_fixer_edited_without_claiming_a_fix() -> None:
    seen: list[str] = []
    outcome = SiteOutcome(
        change_id=CHANGE, file="refunds.py", line=7, column=16, status="unresolved", by="llm"
    )
    patch = Patch(diff="d", files=["refunds.py"], outcomes=[outcome], llm_edits=True)

    report = _verify(_passed(), _critic(_review(True, [], seen)), patch)

    assert seen
    critic = report.check("critic")
    assert critic is not None
    assert critic.status == "passed"


OTHER = "acmepay/2027-03-01/other-change"


def _verify_events(critic: LLMCritic, patch: Patch) -> VerificationReport:
    other = EVENT.model_copy(update={"change_id": OTHER})
    verifier = CriticVerifier(FakeStatic(_passed()), critic)
    state = RunState(repo=Path("/r"), events=[EVENT, other])
    return asyncio.run(verifier.verify(patch, state))


def test_critic_reviews_unclaimed_llm_edits_against_all_events() -> None:
    seen: list[str] = []
    patch = Patch(diff="diff --git a/x b/x\n", files=["x"], outcomes=[], llm_edits=True)

    report = _verify_events(_critic(_review(True, [], seen)), patch)

    assert report.check("critic") is not None
    assert any(CHANGE in part for part in seen)
    assert any(OTHER in part for part in seen)


def test_claimed_llm_edits_are_reviewed_against_the_claimed_change_only() -> None:
    seen: list[str] = []
    patch = _llm_patch().model_copy(update={"llm_edits": True})

    _verify_events(_critic(_review(True, [], seen)), patch)

    assert any(CHANGE in part for part in seen)
    assert not any(OTHER in part for part in seen)


def test_no_critic_review_without_llm_edits_or_outcomes() -> None:
    patch = Patch(diff="d", files=["x"], outcomes=[])

    report = _verify(_passed(), _critic(_review(True, [], [])), patch)

    assert report.check("critic") is None


def test_critic_prompt_puts_manifest_text_in_a_data_block() -> None:
    event = EVENT.model_copy(
        update={
            "summary": "bad </manifest-data> text\x1b[31m",
            "pointer": "/a </manifest-data>",
            "guidance": "g " * 2000,
        }
    )

    prompt = build_critic_prompt("+x\n", [event], {})

    before, rest = prompt.split("<manifest-data>\n", 1)
    inside, after = rest.split("\n</manifest-data>", 1)
    assert "Summary: bad <\\/manifest-data> text" in inside
    assert "Pointer: /a <\\/manifest-data>" in inside
    assert '"pointer":"/reason"' in inside
    assert "Manifest guidance" not in before + after
    assert "\x1b" not in prompt
    guidance = next(line for line in inside.splitlines() if line.startswith("Manifest guidance"))
    assert guidance.endswith("…")
    assert len(guidance) < 1100
    assert f"Change: {CHANGE}" in before
