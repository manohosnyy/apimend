"""Verifier: decides whether a fix is correct, not just green.

`StaticVerifier` is the deterministic part (design doc §4): secret guard first (a
blocked diff is never executed), then the repo's own tests with every outgoing
request recorded, the recordings validated against the `to_version` spec, then the
repo's linter and type checker on the changed files. It sees only the `Patch`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from apimend.agents.base import ModelSpec, RunBudget, load_prompt, make_agent, run_structured
from apimend.agents.repo_tools import READ_TOOLS, repo_data, sanitize
from apimend.errors import AgentError
from apimend.log import get_logger
from apimend.models import (
    AddRequiredFieldSpec,
    BumpVersionSpec,
    ChangeEvent,
    CheckName,
    CheckResult,
    ContractViolation,
    CriticObjection,
    MigrationPlan,
    OperationRef,
    Patch,
    RenameFieldSpec,
    ReplaceOperationSpec,
    RunState,
    VerificationReport,
)
from apimend.tools import sandbox
from apimend.tools.checks import TEST_TIMEOUT, run_lint, run_typecheck
from apimend.tools.contract_check import (
    RecordedRequest,
    find_missing_fields,
    find_stale_fields,
    find_stale_header,
    find_stale_operations,
    record_test_run,
    site_reached,
    validate_requests,
)
from apimend.tools.openapi_spec import operation_excerpt
from apimend.tools.repo_files import RepoFiles
from apimend.tools.secret_guard import (
    SecretViolation,
    find_python_violations,
    find_violations,
)
from apimend.tools.transforms import site_call_span

_log = get_logger("apimend.agents.verifier")
_MAX_DETAILS = 20


async def _python_violations(root: Path, files: list[str]) -> list[SecretViolation]:
    """The AST comparison of every changed Python file against its committed version."""
    violations: list[SecretViolation] = []
    for file in files:
        if not file.endswith(".py"):
            continue
        before = await sandbox.file_at_head(root, file)
        path = root / file
        try:
            after = path.read_bytes().decode("utf-8") if path.is_file() else None
        except (OSError, UnicodeDecodeError):
            violations.append(
                SecretViolation(
                    file=file, rule="uninspectable_change", detail="cannot read the file as UTF-8"
                )
            )
            continue
        violations += find_python_violations(file, before, after)
    return violations


_EDITED = ("codemod", "llm_edit")


def required_operations(plans: Sequence[MigrationPlan], patch: Patch) -> set[OperationRef]:
    """Operations some test request must reach: those of codemod plans, and of LLM plans
    with an applied site; a `replace_operation` plan requires its new operation."""
    applied = {o.change_id for o in patch.outcomes if o.status == "applied"}
    required: set[OperationRef] = set()
    for plan in plans:
        if plan.strategy == "codemod" or (
            plan.strategy == "llm_edit" and plan.change_id in applied
        ):
            moved = [t for t in plan.transforms if isinstance(t, ReplaceOperationSpec)]
            required |= {t.to_operation for t in moved} or {plan.operation}
    return required


def transform_violations(
    recordings: Sequence[RecordedRequest],
    plans: Sequence[MigrationPlan],
    *,
    to_spec: Mapping[str, Any],
    from_spec: Mapping[str, Any] | None,
) -> list[ContractViolation]:
    """What the spec alone can't catch, per transform of every edited plan: a renamed
    field still sent, a required field missing, the replaced operation still called,
    the old version header still sent."""
    found: list[ContractViolation] = []
    for plan in plans:
        if plan.strategy not in _EDITED:
            continue
        for t in plan.transforms:
            if isinstance(t, RenameFieldSpec):
                found += find_stale_fields(
                    recordings,
                    to_spec,
                    operation=plan.operation,
                    location=plan.location,
                    pointer=t.from_pointer,
                    replacement=t.to_pointer,
                )
            elif isinstance(t, AddRequiredFieldSpec):
                found += find_missing_fields(
                    recordings,
                    to_spec,
                    operation=plan.operation,
                    location=plan.location,
                    pointer=t.pointer,
                )
            elif isinstance(t, ReplaceOperationSpec) and from_spec is not None:
                found += find_stale_operations(
                    recordings,
                    from_spec,
                    from_operation=t.from_operation,
                    to_operation=t.to_operation,
                )
            elif isinstance(t, BumpVersionSpec) and t.header is not None:
                found += find_stale_header(
                    recordings,
                    to_spec,
                    operation=plan.operation,
                    header=t.header,
                    from_value=t.from_version,
                )
    return found


class StaticVerifier:
    def __init__(
        self,
        to_spec: Mapping[str, Any],
        *,
        python: Path,
        test_timeout: float = TEST_TIMEOUT,
        env: Mapping[str, str] | None = None,
        from_spec: Mapping[str, Any] | None = None,
    ) -> None:
        self._spec = to_spec
        self._from_spec = from_spec
        self._env = dict(env or {})
        self._python = python
        self._timeout = test_timeout
        info: object = to_spec.get("info")
        version = (
            cast(Mapping[str, object], info).get("version") if isinstance(info, Mapping) else None
        )
        self._spec_version = version if isinstance(version, str) else "new"

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        root = state.source_dir
        violations = [*find_violations(patch.diff), *await _python_violations(root, patch.files)]
        if violations:
            _log.warning("verifier.secret_guard_blocked", violations=len(violations))
            return self._blocked([f"{v.file}: {v.rule}: {v.detail}" for v in violations])
        guard = CheckResult(name="secret_guard", status="passed", summary="no secrets touched")
        tests, recordings, record_errors = await record_test_run(
            self._python, root, timeout=self._timeout, env=self._env
        )
        result = validate_requests(recordings, self._spec)
        violations = [
            *result.violations,
            *transform_violations(
                recordings, state.plans, to_spec=self._spec, from_spec=self._from_spec
            ),
        ]
        required = required_operations(state.plans, patch)
        unreached = self._unreached(recordings, patch, root)
        contract = self._contract(
            tests,
            violations,
            result.operations_seen,
            required,
            unreached,
            result.requests_checked,
            record_errors,
        )
        lint = await run_lint(self._python, root, patch.files)
        types = await run_typecheck(self._python, root, patch.files)
        report = VerificationReport(
            checks=[guard, tests, contract, lint, types],
            contract_violations=violations,
            requests_checked=result.requests_checked,
        )
        _log.info("verifier.done", passed=report.passed, requests=result.requests_checked)
        return report

    @staticmethod
    def _unreached(recordings: list[RecordedRequest], patch: Patch, root: Path) -> list[str]:
        """Rewritten call sites no recorded request was sent from (`file:line:column`).

        A request reaching the same operation from elsewhere proves nothing about
        these sites, and frames outside the worktree (e.g. an editable install of
        the original checkout) never count."""
        unreached: list[str] = []
        for outcome in patch.outcomes:
            if outcome.status != "applied":
                continue
            # An LLM edit may have moved the call: check it where it is now.
            line = outcome.after_line or outcome.line
            column = outcome.after_column or outcome.column
            span = site_call_span(root, outcome.file, line=line, column=column)
            first, last = span or (line, line)
            if not site_reached(recordings, outcome.file, first, last):
                unreached.append(f"{outcome.file}:{outcome.line}:{outcome.column}")
        return unreached

    def _contract(
        self,
        tests: CheckResult,
        violations: list[ContractViolation],
        seen: frozenset[OperationRef],
        required: set[OperationRef],
        unreached: list[str],
        checked: int,
        record_errors: int,
    ) -> CheckResult:
        if tests.status == "error":
            return CheckResult(
                name="contract", status="error", summary="tests did not run to completion"
            )
        missing = [
            f"no test request reached {op}" for op in sorted(str(o) for o in required - seen)
        ]
        missing += [f"no test request came from {site} (rewritten call site)" for site in unreached]
        details = [f"{v.method} {v.path}: {v.message}" for v in violations[:_MAX_DETAILS]] + missing
        if record_errors:
            details.append(f"{record_errors} requests could not be recorded")
        if violations:
            noun = "request" if len(violations) == 1 else "requests"
            summary = f"{len(violations)} {noun} violate the {self._spec_version} spec"
            return CheckResult(name="contract", status="failed", summary=summary, details=details)
        if missing or record_errors:
            summary = missing[0] if missing else "some requests could not be recorded"
            return CheckResult(name="contract", status="failed", summary=summary, details=details)
        return CheckResult(
            name="contract",
            status="passed",
            summary=f"{checked} requests matched the {self._spec_version} spec",
        )

    @staticmethod
    def _blocked(details: list[str]) -> VerificationReport:
        skipped: list[CheckName] = ["tests", "contract", "lint", "types"]
        return VerificationReport(
            checks=[
                CheckResult(
                    name="secret_guard",
                    status="failed",
                    summary="the diff touches secrets",
                    details=details,
                )
            ]
            + [
                CheckResult(name=name, status="skipped", summary="blocked by secret guard")
                for name in skipped
            ]
        )


# --- Critic ---------------------------------------------------------------------------

PROBLEM_CHARS = 300
MAX_OBJECTIONS = 20
MAX_CRITIC_DIFF_CHARS = 40_000


class CriticReview(BaseModel):
    """Whether the diff does what the changes require."""

    model_config = ConfigDict(extra="forbid")

    accept: bool = Field(description="true only when there is no blocking problem")
    objections: list[CriticObjection] = Field(
        default_factory=list[CriticObjection], description="Each blocking problem"
    )


@dataclass(frozen=True)
class CriticDeps:
    files: RepoFiles


def build_critic_prompt(
    diff: str, events: Sequence[ChangeEvent], excerpts: Mapping[str, str]
) -> str:
    """The Critic's whole input: the diff, the changes and the new contract. It is
    built from nothing else, so the Fixer's reasoning can't reach the Critic."""
    lines: list[str] = []
    for event in events:
        lines += [
            f"Change: {event.change_id}",
            f"Operation: {event.operation}",
            f"Changed part: {event.location} {event.pointer}",
            f"Summary: {event.summary}",
            "Transforms:",
            *(f"- {t.model_dump_json()}" for t in event.transforms),
            f"Manifest guidance: {event.guidance or 'none'}",
            "New API contract for this operation (JSON):",
            excerpts.get(event.change_id) or "not available",
            "",
        ]
    lines += [
        "<repo-data>",
        "The diff to review:",
        repo_data(diff),
        "</repo-data>",
        "",
        "Review the diff against these changes. Accept only if nothing blocks it.",
    ]
    return "\n".join(lines)


class LLMCritic:
    """An independent model review of an LLM diff."""

    def __init__(self, *, model: ModelSpec, budget: RunBudget, to_spec: Mapping[str, Any]) -> None:
        self._budget = budget
        self._to_spec = to_spec
        self._agent = make_agent(
            role="critic",
            model=model,
            output_type=CriticReview,
            deps_type=CriticDeps,
            instructions=load_prompt("critic"),
            tools=READ_TOOLS,
        )

    async def review(
        self, diff: str, events: Sequence[ChangeEvent], root: Path
    ) -> tuple[CheckResult, list[CriticObjection]]:
        if len(diff) > MAX_CRITIC_DIFF_CHARS:
            # Never pass a diff the Critic saw only part of.
            summary = "diff too large for review"
            return CheckResult(name="critic", status="failed", summary=summary), []
        excerpts = {e.change_id: operation_excerpt(self._to_spec, e.operation) for e in events}
        prompt = build_critic_prompt(diff, events, excerpts)
        try:
            review = await run_structured(
                self._agent, prompt, deps=CriticDeps(RepoFiles(root)), budget=self._budget
            )
        except AgentError as exc:
            _log.warning("critic.llm_failed", error=str(exc))
            return CheckResult(name="critic", status="error", summary=str(exc)), []
        known = {e.change_id for e in events}
        fallback = events[0].change_id if events else ""
        objections = [
            CriticObjection(
                change_id=o.change_id if o.change_id in known else fallback,
                file=sanitize(o.file, PROBLEM_CHARS) if o.file else None,
                line=o.line,
                problem=sanitize(o.problem, PROBLEM_CHARS) or "no reason given",
            )
            for o in review.objections[:MAX_OBJECTIONS]
        ]
        if not review.accept and not objections:
            objections = [CriticObjection(change_id=fallback, problem="rejected without a reason")]
        if review.accept and not objections:
            return CheckResult(name="critic", status="passed", summary="critic accepted"), []
        details = [f"{o.file or '?'}:{o.line or '?'}: {o.problem}" for o in objections]
        summary = f"critic objected ({len(objections)})"
        return CheckResult(name="critic", status="failed", summary=summary, details=details), (
            objections
        )


class _Verifies(Protocol):
    async def verify(self, patch: Patch, state: RunState) -> VerificationReport: ...


class CriticVerifier:
    """The static checks, then the Critic on any LLM-edited diff. Satisfies `Verifier`."""

    def __init__(self, static: _Verifies, critic: LLMCritic | None) -> None:
        self._static = static
        self._critic = critic

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        report = await self._static.verify(patch, state)
        llm_changes = {
            o.change_id for o in patch.outcomes if o.by == "llm" and o.status != "unresolved"
        }
        if patch.llm_edits:
            # Edits the model didn't claim are reviewed too, against every change it had.
            llm_changes |= {o.change_id for o in patch.outcomes if o.by == "llm"}
        if not llm_changes:
            return report
        objections: list[CriticObjection] = []
        if self._critic is None:
            check = CheckResult(
                name="critic", status="failed", summary="no critic model configured"
            )
        elif not report.passed:
            check = CheckResult(name="critic", status="skipped", summary="static checks failed")
        else:
            events = [e for e in state.events if e.change_id in llm_changes]
            check, objections = await self._critic.review(patch.diff, events, state.source_dir)
        return report.model_copy(
            update={"checks": [*report.checks, check], "objections": objections}
        )
