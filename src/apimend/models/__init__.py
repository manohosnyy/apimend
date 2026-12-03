"""Shared typed state passed between pipeline stages. Imports nothing from apimend."""

from apimend.models.change import (
    DETERMINISTIC_TRANSFORMS,
    AddRequiredFieldSpec,
    BumpVersionSpec,
    Category,
    ChangeEvent,
    Fixability,
    Location,
    ManualSpec,
    OperationRef,
    Provenance,
    RenameFieldSpec,
    ReplaceOperationSpec,
    Severity,
    TransformSpec,
)
from apimend.models.delivery import Action, Autonomy, Decision, Delivery
from apimend.models.fix import EditedBy, Patch, RepairFeedback, SiteOutcome, SiteStatus
from apimend.models.impact import CallSite, ImpactReport
from apimend.models.memory import PRMeta, TrackedItem
from apimend.models.plan import FixStrategy, MigrationPlan
from apimend.models.run import RepairRound, RunState, Stage
from apimend.models.verification import (
    CheckName,
    CheckResult,
    CheckStatus,
    ContractViolation,
    CriticObjection,
    VerificationReport,
)

__all__ = [
    "DETERMINISTIC_TRANSFORMS",
    "Action",
    "AddRequiredFieldSpec",
    "Autonomy",
    "BumpVersionSpec",
    "CallSite",
    "Category",
    "ChangeEvent",
    "CheckName",
    "CheckResult",
    "CheckStatus",
    "ContractViolation",
    "CriticObjection",
    "Decision",
    "Delivery",
    "EditedBy",
    "FixStrategy",
    "Fixability",
    "ImpactReport",
    "Location",
    "ManualSpec",
    "MigrationPlan",
    "OperationRef",
    "PRMeta",
    "Patch",
    "Provenance",
    "RenameFieldSpec",
    "RepairFeedback",
    "RepairRound",
    "ReplaceOperationSpec",
    "RunState",
    "Severity",
    "SiteOutcome",
    "SiteStatus",
    "Stage",
    "TrackedItem",
    "TransformSpec",
    "VerificationReport",
]
