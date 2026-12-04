"""Turning a failed `VerificationReport` into feedback for the Fixer's next round.

Feedback is built from the report alone: what the checks, the contract and the Critic
found. It never carries the Fixer's own outcome notes back to it.
"""

from __future__ import annotations

from apimend.models import RepairFeedback, VerificationReport

MAX_LINES = 20


def feedback_from(report: VerificationReport, round: int) -> RepairFeedback | None:
    """Feedback for repair round `round`; None when a repair can't help: the secret
    guard blocked the diff (fixing it is never the model's call) or no check failed
    (an error is a tool problem, not a wrong fix)."""
    guard = report.check("secret_guard")
    if guard is not None and guard.status != "passed":
        return None
    failed = [c for c in report.checks if c.status == "failed"]
    if not failed:
        return None
    tests = report.check("tests")
    violations = [f"{v.method} {v.path}: {v.message}" for v in report.contract_violations]
    webhooks = report.check("webhooks")
    if webhooks is not None and webhooks.status == "failed":
        violations += [f"webhook {detail}" for detail in webhooks.details]
    return RepairFeedback(
        round=round,
        failed_checks=[f"{c.name}: {c.summary}" for c in failed],
        contract_violations=violations[:MAX_LINES],
        objections=[f"{o.file or '?'}:{o.line or '?'}: {o.problem}" for o in report.objections],
        test_output=list(tests.details[:MAX_LINES]) if tests is not None else [],
    )
