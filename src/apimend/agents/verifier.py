"""Verifier: decides whether a fix is correct, not just green.

`StaticVerifier` is the deterministic part (design doc §4): secret guard first (a
blocked diff is never executed), then the repo's own tests with every outgoing
request recorded, the recordings validated against the `to_version` spec, then the
repo's linter and type checker on the changed files. It sees only the `Patch`.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from apimend.log import get_logger
from apimend.models import (
    CheckName,
    CheckResult,
    ContractViolation,
    OperationRef,
    Patch,
    RenameFieldSpec,
    RunState,
    VerificationReport,
)
from apimend.tools import sandbox
from apimend.tools.checks import TEST_TIMEOUT, run_lint, run_typecheck
from apimend.tools.contract_check import (
    RecordedRequest,
    find_stale_fields,
    record_test_run,
    site_reached,
    validate_requests,
)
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


class StaticVerifier:
    def __init__(
        self,
        to_spec: Mapping[str, Any],
        *,
        python: Path,
        test_timeout: float = TEST_TIMEOUT,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._spec = to_spec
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
        violations = [*result.violations, *self._stale(recordings, state)]
        required = {p.operation for p in state.plans if p.strategy == "codemod"}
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
            span = site_call_span(root, outcome.file, line=outcome.line, column=outcome.column)
            first, last = span or (outcome.line, outcome.line)
            if not site_reached(recordings, outcome.file, first, last):
                unreached.append(f"{outcome.file}:{outcome.line}:{outcome.column}")
        return unreached

    def _stale(self, recordings: list[RecordedRequest], state: RunState) -> list[ContractViolation]:
        """Requests that still send a field one of the codemod plans renamed."""
        stale: list[ContractViolation] = []
        for plan in state.plans:
            if plan.strategy != "codemod":
                continue
            for transform in plan.transforms:
                if not isinstance(transform, RenameFieldSpec):
                    continue
                stale += find_stale_fields(
                    recordings,
                    self._spec,
                    operation=plan.operation,
                    location=plan.location,
                    pointer=transform.from_pointer,
                    replacement=transform.to_pointer,
                )
        return stale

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
