"""Shared typed state passed between pipeline stages. Imports nothing from apimend."""

from apimend.models.change import (
    Category,
    ChangeEvent,
    Fixability,
    Location,
    OperationRef,
    Provenance,
    RenameFieldSpec,
    Severity,
    TransformSpec,
)
from apimend.models.delivery import Action, Autonomy, Decision, Delivery
from apimend.models.fix import Patch, SiteOutcome, SiteStatus
from apimend.models.impact import CallSite, ImpactReport
from apimend.models.memory import PRMeta, TrackedItem
from apimend.models.plan import FixStrategy, MigrationPlan
from apimend.models.run import RunState, Stage
from apimend.models.verification import (
    CheckName,
    CheckResult,
    CheckStatus,
    ContractViolation,
    VerificationReport,
)

__all__ = [
    "Action",
    "Autonomy",
    "CallSite",
    "Category",
    "ChangeEvent",
    "CheckName",
    "CheckResult",
    "CheckStatus",
    "ContractViolation",
    "Decision",
    "Delivery",
    "FixStrategy",
    "Fixability",
    "ImpactReport",
    "Location",
    "MigrationPlan",
    "OperationRef",
    "PRMeta",
    "Patch",
    "Provenance",
    "RenameFieldSpec",
    "RunState",
    "Severity",
    "SiteOutcome",
    "SiteStatus",
    "Stage",
    "TrackedItem",
    "TransformSpec",
    "VerificationReport",
]
