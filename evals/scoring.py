"""Precision and recall of an Analyst's call sites against a case's ground truth."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from apimend.models import Decision, RunState, VerificationReport
from evals.cases import EvalCase
from evals.fix_cases import FixCase

RECALL_TARGET = 0.95
PRECISION_TARGET = 0.90
FIX_TARGET = 0.80  # share of expected-verified changes that end as a verified fix


@dataclass(frozen=True)
class Score:
    expected: int
    found: int
    true_positives: int

    @property
    def precision(self) -> float:
        return 1.0 if self.found == 0 else self.true_positives / self.found

    @property
    def recall(self) -> float:
        return 1.0 if self.expected == 0 else self.true_positives / self.expected

    @property
    def passes(self) -> bool:
        return self.recall >= RECALL_TARGET and self.precision >= PRECISION_TARGET

    def __add__(self, other: Score) -> Score:  # micro-averaging across cases
        return Score(
            expected=self.expected + other.expected,
            found=self.found + other.found,
            true_positives=self.true_positives + other.true_positives,
        )


def score_case(case: EvalCase, state: RunState) -> Score:
    """Sites match on (change id, file, line)."""
    expected = {
        (change_id, *site.rsplit(":", 1))
        for change_id, sites in case.expected.items()
        for site in sites
    }
    found = {
        (report.change_id, site.file, str(site.line))
        for report in state.impacts
        for site in report.call_sites
    }
    return Score(expected=len(expected), found=len(found), true_positives=len(expected & found))


_PR = ("draft_pr", "pr")


@dataclass(frozen=True)
class FixScore:
    expected_verified: int
    verified: int
    expected_issue: int
    issues: int
    bad_prs: int  # a PR without a passed verification: must stay 0

    @property
    def verified_rate(self) -> float:
        return 1.0 if self.expected_verified == 0 else self.verified / self.expected_verified

    @property
    def passes(self) -> bool:
        return (
            self.verified_rate >= FIX_TARGET
            and self.bad_prs == 0
            and (self.expected_issue == 0 or self.issues == self.expected_issue)
        )

    def __add__(self, other: FixScore) -> FixScore:
        return FixScore(
            expected_verified=self.expected_verified + other.expected_verified,
            verified=self.verified + other.verified,
            expected_issue=self.expected_issue + other.expected_issue,
            issues=self.issues + other.issues,
            bad_prs=self.bad_prs + other.bad_prs,
        )


def score_fix_case(
    case: FixCase, decisions: Sequence[Decision], verification: VerificationReport | None
) -> FixScore:
    """`verified`: routed to a PR with every check and the Critic passed. `issue`: routed
    to an issue. A bad PR is any change routed to a PR whose verification did not pass."""
    actions = {d.change_id: d.action for d in decisions}
    critic = verification.check("critic") if verification is not None else None
    good = (
        verification is not None
        and verification.passed
        and critic is not None
        and critic.status == "passed"
    )
    wanted = [c for c, e in case.expect.items() if e == "verified"]
    issues = [c for c, e in case.expect.items() if e == "issue"]
    passed = verification is not None and verification.passed
    return FixScore(
        expected_verified=len(wanted),
        verified=sum(actions.get(c) in _PR and good for c in wanted),
        expected_issue=len(issues),
        issues=sum(actions.get(c) == "issue" for c in issues),
        bad_prs=sum(a in _PR for a in actions.values()) if not passed else 0,
    )
