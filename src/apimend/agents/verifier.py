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
    RunState,
    VerificationReport,
)
from apimend.tools.checks import TEST_TIMEOUT, run_lint, run_typecheck
from apimend.tools.contract_check import record_test_run, validate_requests
from apimend.tools.secret_guard import find_violations

_log = get_logger("apimend.agents.verifier")
_MAX_DETAILS = 20


class StaticVerifier:
    def __init__(
        self, to_spec: Mapping[str, Any], *, python: Path, test_timeout: float = TEST_TIMEOUT
    ) -> None:
        self._spec = to_spec
        self._python = python
        self._timeout = test_timeout
        info: object = to_spec.get("info")
        version = (
            cast(Mapping[str, object], info).get("version") if isinstance(info, Mapping) else None
        )
        self._spec_version = version if isinstance(version, str) else "new"

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        violations = find_violations(patch.diff)
        if violations:
            _log.warning("verifier.secret_guard_blocked", violations=len(violations))
            return self._blocked([f"{v.file}: {v.rule}: {v.detail}" for v in violations])
        guard = CheckResult(name="secret_guard", status="passed", summary="no secrets touched")
        root = state.source_dir
        tests, recordings, record_errors = await record_test_run(
            self._python, root, timeout=self._timeout
        )
        result = validate_requests(recordings, self._spec)
        required = {p.operation for p in state.plans if p.strategy == "codemod"}
        contract = self._contract(
            tests,
            result.violations,
            result.operations_seen,
            required,
            result.requests_checked,
            record_errors,
        )
        lint = await run_lint(self._python, root, patch.files)
        types = await run_typecheck(self._python, root, patch.files)
        report = VerificationReport(
            checks=[guard, tests, contract, lint, types],
            contract_violations=result.violations,
            requests_checked=result.requests_checked,
        )
        _log.info("verifier.done", passed=report.passed, requests=result.requests_checked)
        return report

    def _contract(
        self,
        tests: CheckResult,
        violations: list[ContractViolation],
        seen: frozenset[OperationRef],
        required: set[OperationRef],
        checked: int,
        record_errors: int,
    ) -> CheckResult:
        if tests.status == "error":
            return CheckResult(
                name="contract", status="error", summary="tests did not run to completion"
            )
        missing = sorted(str(op) for op in required - seen)
        details = [f"{v.method} {v.path}: {v.message}" for v in violations[:_MAX_DETAILS]] + [
            f"no test request reached {op}" for op in missing
        ]
        if record_errors:
            details.append(f"{record_errors} requests could not be recorded")
        if violations:
            noun = "request" if len(violations) == 1 else "requests"
            summary = f"{len(violations)} {noun} violate the {self._spec_version} spec"
            return CheckResult(name="contract", status="failed", summary=summary, details=details)
        if missing or record_errors:
            summary = (
                f"no test request reached {missing[0]}"
                if missing
                else "some requests could not be recorded"
            )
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
