"""`VerificationReport`: whether a fix is correct, not just green."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.models.change import OperationRef

CheckName = Literal[
    "secret_guard",
    "tests",
    "contract",
    "lint",
    "types",
    "critic",
    "webhooks",
    "scope",
    "stale_symbols",
]
CheckStatus = Literal["passed", "failed", "skipped", "error"]


class CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: CheckName
    status: CheckStatus
    summary: str
    details: list[str] = Field(default_factory=list[str])


class ContractViolation(BaseModel):
    """One recorded request that does not match the `to_version` spec."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str
    path: str
    operation: OperationRef | None  # None when no spec operation matches the path
    message: str


class CriticObjection(BaseModel):
    """One blocking problem the Critic found in an LLM diff."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    problem: str


class VerificationReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    REQUIRED_CHECKS: ClassVar[tuple[CheckName, ...]] = ("secret_guard", "tests", "contract")

    checks: list[CheckResult]
    contract_violations: list[ContractViolation] = Field(default_factory=list[ContractViolation])
    requests_checked: int = 0
    # Change ids of version bumps no test request sent: only the source shows the new version.
    bumps_from_source: list[str] = Field(default_factory=list[str])
    objections: list[CriticObjection] = Field(default_factory=list[CriticObjection])

    def check(self, name: CheckName) -> CheckResult | None:
        return next((c for c in self.checks if c.name == name), None)

    @property
    def passed(self) -> bool:
        """Every required check passed and no optional check failed or errored."""
        required_ok = all(
            (c := self.check(name)) is not None and c.status == "passed"
            for name in self.REQUIRED_CHECKS
        )
        return required_ok and all(c.status in ("passed", "skipped") for c in self.checks)
