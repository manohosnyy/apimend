"""The repair loop, the budget stop and the codemod-only fallback (no models)."""

from __future__ import annotations

import asyncio
import inspect
import shutil
from collections.abc import Sequence
from pathlib import Path

import pytest

from apimend.agents.fixer import StaticFixer
from apimend.agents.planner import StaticPlanner
from apimend.errors import BudgetExceededError, TimeLimitExceededError
from apimend.models import (
    AddRequiredFieldSpec,
    CallSite,
    ChangeEvent,
    CheckResult,
    ContractViolation,
    CriticObjection,
    Fixability,
    ImpactReport,
    MigrationPlan,
    OperationRef,
    Patch,
    RenameFieldSpec,
    RepairFeedback,
    RunState,
    SiteOutcome,
    Stage,
    TransformSpec,
    VerificationReport,
)
from apimend.orchestrator.pipeline import Pipeline
from apimend.orchestrator.policy import route_all
from apimend.orchestrator.repair import feedback_from
from apimend.tools import sandbox

ROOT = Path(__file__).resolve().parents[2]
REFUNDS_REPO = ROOT / "tests/fixtures/repos/refunds"
OP = OperationRef(method="POST", path="/v1/refunds")
SITE = CallSite(file="refunds.py", line=7, column=16, client="requests", operation=OP)
ADD = AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why")
RENAME = RenameFieldSpec(from_pointer="/charge", to_pointer="/charge_id")
MARKER = "OUTCOME-DETAIL-3f9a"


def _event(slug: str, fixability: Fixability, transform: TransformSpec) -> ChangeEvent:
    return ChangeEvent(
        change_id=f"acmepay/2027-03-01/{slug}",
        provider="acmepay",
        release="acmepay-2027-03-01",
        from_version="2026-11-01",
        to_version="2027-03-01",
        kind="k",
        category="breaking",
        severity="error",
        operation=OP,
        location="request.body",
        pointer="/reason",
        fixability=fixability,
        provenance="community",
        summary="s",
        transforms=[transform],
    )


ASSISTED = _event("refunds-reason-required", "assisted", ADD)
AUTO = _event("refunds-charge-renamed", "auto", RENAME)


def _check(
    name: str, status: str, summary: str = "", details: list[str] | None = None
) -> CheckResult:
    return CheckResult.model_validate(
        {"name": name, "status": status, "summary": summary or status, "details": details or []}
    )


def _report(passed: bool, **extra: object) -> VerificationReport:
    tests = _check("tests", "passed" if passed else "failed", details=["FAILED t::x"])
    checks = [_check("secret_guard", "passed"), tests, _check("contract", "passed")]
    return VerificationReport.model_validate({"checks": checks, **extra})


class Events:
    def __init__(self, *events: ChangeEvent) -> None:
        self.events = list(events)

    async def watch(self, state: RunState) -> list[ChangeEvent]:
        return self.events


class OneSite:
    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        return ImpactReport(change_id=event.change_id, call_sites=[SITE])


class LLMPlans:
    """Routes like an LLM Planner with a fixer configured."""

    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan:
        plan = await StaticPlanner().plan(event, impact, state)
        if plan.strategy == "escalate":
            return plan.model_copy(
                update={"strategy": "llm_edit", "sites": plan.escalated, "escalated": []}
            )
        return plan


def _llm_outcome(change_id: str) -> SiteOutcome:
    return SiteOutcome(
        change_id=change_id,
        file="refunds.py",
        line=7,
        column=16,
        status="applied",
        detail=MARKER,
        by="llm",
    )


class FakeFixer:
    """Codemods for real, then an 'LLM edit' (a comment) on the LLM plans."""

    def __init__(self, *, fail_fix: bool = False, claim: bool = True) -> None:
        self.repairs: list[RepairFeedback] = []
        self.fail_fix = fail_fix
        self.claim = claim  # False: edits, but reports the site unresolved

    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        if self.fail_fix:
            raise BudgetExceededError("LLM budget used up during apimend-fixer")
        return await self._edit(plans, state)

    async def repair(
        self, plans: Sequence[MigrationPlan], feedback: RepairFeedback, state: RunState
    ) -> Patch:
        self.repairs.append(feedback)
        return await self._edit(plans, state)

    async def _edit(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        root = state.source_dir
        outcomes = [
            o for p in plans if p.strategy == "codemod" for o in StaticFixer().apply(p, state)
        ]
        for plan in plans:
            if plan.strategy == "llm_edit":
                path = root / "refunds.py"
                path.write_text(path.read_text(encoding="utf-8") + "# llm\n", encoding="utf-8")
                outcome = _llm_outcome(plan.change_id)
                if not self.claim:
                    outcome = outcome.model_copy(update={"status": "unresolved"})
                outcomes.append(outcome)
        files = await sandbox.changed_files(root)
        llm = any(p.strategy == "llm_edit" for p in plans)
        return Patch(diff=await sandbox.diff(root), files=files, outcomes=outcomes, llm_edits=llm)


class ScriptedVerifier:
    def __init__(self, *passes: bool, llm_fails: bool = False) -> None:
        self.passes = list(passes)
        self.llm_fails = llm_fails
        self.seen: list[Patch] = []

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        self.seen.append(patch)
        if self.llm_fails:
            return _report(not patch.llm_edits)
        return _report(self.passes.pop(0))


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "refunds"
    shutil.copytree(REFUNDS_REPO, repo)

    async def init() -> None:
        await sandbox.run_git(["init", "-q"], cwd=repo)
        await sandbox.run_git(["add", "-A"], cwd=repo)
        await sandbox.run_git(
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )

    asyncio.run(init())
    return repo


def _run(
    repo: Path,
    fixer: FakeFixer,
    verifier: ScriptedVerifier,
    *events: ChangeEvent,
    rounds: int = 2,
    planner: object | None = None,
) -> RunState:
    pipeline = Pipeline(
        watcher=Events(*(events or (ASSISTED,))),
        analyst=OneSite(),
        planner=planner or LLMPlans(),  # type: ignore[arg-type]
        fixer=fixer,
        verifier=verifier,
        max_repair_rounds=rounds,
    )
    state = RunState(repo=repo, workspace=repo)
    return asyncio.run(pipeline.run(state, stop_after=Stage.VERIFIED))


def test_repair_loop_runs_until_verified(tmp_path: Path) -> None:
    fixer = FakeFixer()
    state = _run(_repo(tmp_path), fixer, ScriptedVerifier(False, True))

    assert state.verification is not None
    assert state.verification.passed
    assert [(r.round, r.passed) for r in state.repair_rounds] == [(1, True)]
    assert [f.round for f in fixer.repairs] == [1]


def test_repair_loop_stops_at_max_rounds(tmp_path: Path) -> None:
    fixer = FakeFixer()
    state = _run(_repo(tmp_path), fixer, ScriptedVerifier(False, False, False, True), rounds=2)

    assert state.verification is not None
    assert not state.verification.passed
    assert [(r.round, r.passed) for r in state.repair_rounds] == [(1, False), (2, False)]


def test_secret_guard_failure_is_not_repaired(tmp_path: Path) -> None:
    blocked = VerificationReport(checks=[_check("secret_guard", "failed", "secret touched")])

    assert feedback_from(blocked, 1) is None
    assert feedback_from(_report(True), 1) is None


def test_feedback_contains_violations_and_objections_but_no_outcome_details() -> None:
    violation = ContractViolation(
        method="POST", path="/v1/refunds", operation=OP, message="does not send /reason"
    )
    objection = CriticObjection(
        change_id=ASSISTED.change_id, file="refunds.py", line=9, problem="reason is never sent"
    )
    report = _report(False, contract_violations=[violation], objections=[objection])

    feedback = feedback_from(report, 2)

    assert feedback is not None
    assert feedback.round == 2
    assert feedback.failed_checks == ["tests: failed"]
    assert feedback.contract_violations == ["POST /v1/refunds: does not send /reason"]
    assert feedback.objections == ["refunds.py:9: reason is never sent"]
    assert feedback.test_output == ["FAILED t::x"]
    assert list(inspect.signature(feedback_from).parameters) == ["report", "round"]
    assert MARKER not in feedback.model_dump_json()


def test_fallback_reverts_llm_edits_and_keeps_codemods(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    verifier = ScriptedVerifier(llm_fails=True)

    state = _run(repo, FakeFixer(), verifier, AUTO, ASSISTED, rounds=1)

    assert state.verification is not None
    assert state.verification.passed
    assert state.patch is not None
    by_change = {o.change_id: o for o in state.patch.outcomes}
    assert (by_change[AUTO.change_id].status, by_change[AUTO.change_id].by) == (
        "applied",
        "codemod",
    )
    llm = by_change[ASSISTED.change_id]
    assert llm.status == "unresolved"
    assert llm.detail == "LLM fix not verified after 1 repair rounds"
    source = (repo / "refunds.py").read_text(encoding="utf-8")
    assert "# llm" not in source
    assert '"charge_id"' in source
    assert "LLM edits dropped; codemod changes verified on their own" in state.notes


def test_budget_exhaustion_during_fix_stops_cleanly_with_note(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    state = _run(repo, FakeFixer(fail_fix=True), ScriptedVerifier(llm_fails=True), AUTO, ASSISTED)

    assert "LLM budget used up during fixing; LLM work stopped" in state.notes
    assert state.patch is not None
    statuses = {o.change_id: o.status for o in state.patch.outcomes}
    assert statuses == {AUTO.change_id: "applied", ASSISTED.change_id: "unresolved"}
    assert state.verification is not None
    assert state.verification.passed


class LateFixer(FakeFixer):
    """Its time is up in `stage`, after its edits are already in the files."""

    def __init__(self, stage: str) -> None:
        super().__init__()
        self.stage = stage

    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        patch = await super().fix(plans, state)
        if self.stage == "fixing":
            raise TimeLimitExceededError("time")
        return patch

    async def repair(
        self, plans: Sequence[MigrationPlan], feedback: RepairFeedback, state: RunState
    ) -> Patch:
        await super().repair(plans, feedback, state)
        raise TimeLimitExceededError("time")


class LateVerifier(ScriptedVerifier):
    """The Critic's time is up in `verification`; otherwise LLM edits fail."""

    def __init__(self, stage: str) -> None:
        super().__init__(llm_fails=True)
        self.stage = stage

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        if self.stage == "verification" and patch.llm_edits:
            raise TimeLimitExceededError("time")
        return await super().verify(patch, state)


@pytest.mark.parametrize("stage", ["fixing", "verification", "repair"])
def test_when_time_is_up_half_made_edits_go_and_the_codemods_ship(
    tmp_path: Path, stage: str
) -> None:
    repo = _repo(tmp_path)

    state = _run(repo, LateFixer(stage), LateVerifier(stage), AUTO, ASSISTED)

    assert f"LLM time limit used up during {stage}; LLM work stopped" in state.notes
    assert state.patch is not None
    llm = next(o for o in state.patch.outcomes if o.change_id == ASSISTED.change_id)
    assert (llm.status, llm.detail) == (
        "unresolved",
        "LLM work stopped: LLM time limit used up",
    )
    source = (repo / "refunds.py").read_text(encoding="utf-8")
    assert "# llm" not in source
    assert '"charge_id"' in source
    assert state.verification is not None
    assert state.verification.passed


@pytest.mark.parametrize("stage", ["fixing", "verification", "repair"])
def test_when_time_is_up_without_codemods_no_edit_is_reported_as_made(
    tmp_path: Path, stage: str
) -> None:
    """The Critic never answered, so the issue must not say that it refused the edit."""
    repo = _repo(tmp_path)

    state = _run(repo, LateFixer(stage), LateVerifier(stage), ASSISTED)

    assert state.patch is not None
    [outcome] = state.patch.outcomes
    assert (outcome.status, outcome.detail) == (
        "unresolved",
        "LLM work stopped: LLM time limit used up",
    )
    assert (state.patch.diff, state.patch.llm_edits, state.verification) == ("", False, None)
    assert "# llm" not in (repo / "refunds.py").read_text(encoding="utf-8")
    assert not any("codemod" in note for note in state.notes)
    assert ("LLM edits dropped" in state.notes) == (stage != "fixing")
    [decision] = route_all(state, "draft_pr")
    assert (decision.action, decision.reasons) == (
        "issue",
        ["no call site could be rewritten automatically"],
    )


def test_codemods_that_fail_keep_their_report_when_no_time_is_left_to_repair(
    tmp_path: Path,
) -> None:
    """The issue shows the check that failed, not that nothing was verified."""
    state = _run(
        _repo(tmp_path), LateFixer("fixing"), ScriptedVerifier(False, False), AUTO, ASSISTED
    )

    assert "LLM time limit used up during repair; LLM work stopped" in state.notes
    assert state.verification is not None
    assert [c.name for c in state.verification.checks if c.status == "failed"] == ["tests"]
    [auto] = [d for d in route_all(state, "draft_pr") if d.change_id == AUTO.change_id]
    assert (auto.action, auto.reasons) == ("issue", ["fix not verified against the new spec"])


class BrokeBudgetPlanner:
    def __init__(self, error: BudgetExceededError) -> None:
        self.calls = 0
        self.error = error

    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan:
        self.calls += 1
        raise self.error


@pytest.mark.parametrize("error", [BudgetExceededError("money"), TimeLimitExceededError("time")])
def test_budget_exhaustion_during_planning_escalates_remaining_assisted_changes(
    tmp_path: Path, error: BudgetExceededError
) -> None:
    other = _event("other", "assisted", ADD)
    planner = BrokeBudgetPlanner(error)
    pipeline = Pipeline(watcher=Events(ASSISTED, other), analyst=OneSite(), planner=planner)

    state = asyncio.run(pipeline.run(RunState(repo=tmp_path), stop_after=Stage.PLANNED))

    assert planner.calls == 1
    assert [p.strategy for p in state.plans] == ["escalate", "escalate"]
    assert f"{error.what} used up during planning; LLM work stopped" in state.notes


def test_fallback_also_drops_llm_edits_the_fixer_did_not_claim(tmp_path: Path) -> None:
    """Review I2: the model edited but reported its site unresolved; verification
    fails, so the codemod-only fallback must still run."""
    repo = _repo(tmp_path)

    state = _run(repo, FakeFixer(claim=False), ScriptedVerifier(llm_fails=True), AUTO, ASSISTED)

    assert state.verification is not None
    assert state.verification.passed
    assert state.patch is not None
    assert not state.patch.llm_edits
    assert "# llm" not in (repo / "refunds.py").read_text(encoding="utf-8")
    assert "LLM edits dropped; codemod changes verified on their own" in state.notes


WEBHOOK_DETAIL = "shop/hooks.py:1 charge.succeeded: still reads /data/object/source"
WEBHOOKS_FAILED = _check(
    "webhooks",
    "failed",
    "1 webhook handler does not match the 2026-11-01 payload",
    [WEBHOOK_DETAIL],
)


def test_feedback_excludes_webhook_details() -> None:
    """Decision 8: a mixed run's feedback carries the operation findings only."""
    violation = ContractViolation(
        method="POST", path="/v1/refunds", operation=OP, message="does not send /reason"
    )
    report = _report(False, contract_violations=[violation])
    report = report.model_copy(update={"checks": [*report.checks, WEBHOOKS_FAILED]})

    feedback = feedback_from(report, 1)

    assert feedback is not None
    assert feedback.failed_checks == ["tests: failed"]
    assert feedback.contract_violations == ["POST /v1/refunds: does not send /reason"]
    assert "webhook" not in feedback.model_dump_json()


def test_no_feedback_when_only_webhooks_failed() -> None:
    report = _report(True)
    report = report.model_copy(update={"checks": [*report.checks, WEBHOOKS_FAILED]})

    assert not report.passed
    assert feedback_from(report, 1) is None


def test_a_failed_stale_symbols_check_starts_a_repair_round(tmp_path: Path) -> None:
    stale = VerificationReport(
        checks=[
            _check("secret_guard", "passed"),
            _check("tests", "passed"),
            _check("stale_symbols", "failed", "1 call to a renamed SDK symbol remain"),
        ]
    )
    feedback = feedback_from(stale, 1)

    assert feedback is not None
    assert feedback.failed_checks == ["stale_symbols: 1 call to a renamed SDK symbol remain"]

    class StaleThenPass(ScriptedVerifier):
        async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
            self.seen.append(patch)
            return stale if len(self.seen) == 1 else _report(True)

    fixer = FakeFixer()
    state = _run(_repo(tmp_path), fixer, StaleThenPass())

    assert state.verification is not None
    assert state.verification.passed
    assert [f.failed_checks for f in fixer.repairs] == [feedback.failed_checks]
