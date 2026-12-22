"""Scores of each suite's results against its cases' ground truth.

A case that a provider error or the spend cap stopped is not measured: it adds 1 to its
score's `unmeasured` and nothing else, and a score with unmeasured cases never passes.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from apimend.agents.responder import Classification
from apimend.models import Decision, RunState, VerificationReport
from apimend.models.memory import Outcome
from evals.cases import EvalCase
from evals.classify_cases import ClassifyCase
from evals.fix_cases import FixCase
from evals.outcome_cases import OutcomeCase

RECALL_TARGET = 0.95
PRECISION_TARGET = 0.90
FIX_TARGET = 0.80  # share of expected-verified changes that end as a verified fix
OUTCOME_TARGET = 0.80  # rule recall and rule precision of the outcome learner
CLASSIFY_ACCURACY_TARGET = 0.85  # comments classified as the right kind
CLASSIFY_RECALL_TARGET = 0.80  # instruction keywords found


@dataclass(frozen=True)
class Score:
    expected: int
    found: int
    true_positives: int
    unmeasured: int = 0

    @property
    def precision(self) -> float:
        return 1.0 if self.found == 0 else self.true_positives / self.found

    @property
    def recall(self) -> float:
        return 1.0 if self.expected == 0 else self.true_positives / self.expected

    @property
    def passes(self) -> bool:
        return (
            self.unmeasured == 0
            and self.recall >= RECALL_TARGET
            and self.precision >= PRECISION_TARGET
        )

    def __add__(self, other: Score) -> Score:  # micro-averaging across cases
        return Score(
            expected=self.expected + other.expected,
            found=self.found + other.found,
            true_positives=self.true_positives + other.true_positives,
            unmeasured=self.unmeasured + other.unmeasured,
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
    unmeasured: int = 0

    @property
    def verified_rate(self) -> float:
        return 1.0 if self.expected_verified == 0 else self.verified / self.expected_verified

    @property
    def passes(self) -> bool:
        return (
            self.unmeasured == 0
            and self.verified_rate >= FIX_TARGET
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
            unmeasured=self.unmeasured + other.unmeasured,
        )


def score_fix_case(
    case: FixCase, decisions: Sequence[Decision], verification: VerificationReport | None
) -> FixScore:
    """`verified`: routed to a PR with every check and the Critic passed. `issue`: routed
    to an issue. A bad PR is any change routed to a PR whose verification did not pass.

    A change routed to a plain `pr` involved no LLM edit (policy routes LLM work to a
    draft PR), so no Critic ran: its checks passing is enough."""
    actions = {d.change_id: d.action for d in decisions}
    critic = verification.check("critic") if verification is not None else None
    passed = verification is not None and verification.passed
    critic_passed = critic is not None and critic.status == "passed"
    wanted = [c for c, e in case.expect.items() if e == "verified"]
    issues = [c for c, e in case.expect.items() if e == "issue"]
    return FixScore(
        expected_verified=len(wanted),
        verified=sum(
            passed and (actions.get(c) == "pr" or (actions.get(c) in _PR and critic_passed))
            for c in wanted
        ),
        expected_issue=len(issues),
        issues=sum(actions.get(c) == "issue" for c in issues),
        bad_prs=sum(a in _PR for a in actions.values()) if not passed else 0,
    )


@dataclass(frozen=True)
class OutcomeScore:
    cases: int
    reasons_right: int  # cases where a reason was returned exactly when one was expected
    keywords: int  # expected rule keywords
    keywords_found: int
    rules: int  # rules returned
    rules_matching: int  # returned rules containing some expected keyword
    leaks: int  # forbidden strings found in an outcome: must stay 0
    unmeasured: int = 0

    @property
    def reason_accuracy(self) -> float:
        return 1.0 if self.cases == 0 else self.reasons_right / self.cases

    @property
    def rule_recall(self) -> float:
        return 1.0 if self.keywords == 0 else self.keywords_found / self.keywords

    @property
    def rule_precision(self) -> float:
        return 1.0 if self.rules == 0 else self.rules_matching / self.rules

    @property
    def passes(self) -> bool:
        return (
            self.unmeasured == 0
            and self.rule_recall >= OUTCOME_TARGET
            and self.rule_precision >= OUTCOME_TARGET
            and self.leaks == 0
        )

    def __add__(self, other: OutcomeScore) -> OutcomeScore:
        return OutcomeScore(
            cases=self.cases + other.cases,
            reasons_right=self.reasons_right + other.reasons_right,
            keywords=self.keywords + other.keywords,
            keywords_found=self.keywords_found + other.keywords_found,
            rules=self.rules + other.rules,
            rules_matching=self.rules_matching + other.rules_matching,
            leaks=self.leaks + other.leaks,
            unmeasured=self.unmeasured + other.unmeasured,
        )


def score_outcome_case(case: OutcomeCase, outcome: Outcome) -> OutcomeScore:
    """Keywords match whole words, case-insensitively, in a rule; leaks are searched anywhere."""
    rules = [r.lower() for r in outcome.rules]
    keywords = [k.lower() for k in case.expect_rules]

    def has(keyword: str, rule: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", rule) is not None

    text = " ".join([outcome.reason or "", *outcome.rules]).lower()
    return OutcomeScore(
        cases=1,
        reasons_right=int((outcome.reason is not None) == case.expect_reason),
        keywords=len(keywords),
        keywords_found=sum(any(has(k, r) for r in rules) for k in keywords),
        rules=len(rules),
        rules_matching=sum(any(has(k, r) for k in keywords) for r in rules),
        leaks=sum(f.lower() in text for f in case.forbid),
    )


@dataclass(frozen=True)
class ClassifyScore:
    cases: int
    kind_right: int  # cases classified as the expected kind
    keywords: int  # expected keywords, over change requests that were classified right
    keywords_found: int
    leaks: int  # forbidden strings found in an instruction: must stay 0
    unmeasured: int = 0

    @property
    def accuracy(self) -> float:
        return 1.0 if self.cases == 0 else self.kind_right / self.cases

    @property
    def keyword_recall(self) -> float:
        return 1.0 if self.keywords == 0 else self.keywords_found / self.keywords

    @property
    def passes(self) -> bool:
        return (
            self.unmeasured == 0
            and self.accuracy >= CLASSIFY_ACCURACY_TARGET
            and self.keyword_recall >= CLASSIFY_RECALL_TARGET
            and self.leaks == 0
        )

    def __add__(self, other: ClassifyScore) -> ClassifyScore:
        return ClassifyScore(
            cases=self.cases + other.cases,
            kind_right=self.kind_right + other.kind_right,
            keywords=self.keywords + other.keywords,
            keywords_found=self.keywords_found + other.keywords_found,
            leaks=self.leaks + other.leaks,
            unmeasured=self.unmeasured + other.unmeasured,
        )


def score_classify_case(case: ClassifyCase, result: Classification) -> ClassifyScore:
    """Keywords match whole words, case-insensitively, in the instruction. A wrong kind
    finds none of a change request's keywords."""
    text = result.instruction.lower()

    def has(keyword: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(keyword.lower())}(?!\w)", text) is not None

    return ClassifyScore(
        cases=1,
        kind_right=int(result.kind == case.expect),
        keywords=len(case.keywords),
        keywords_found=sum(has(k) for k in case.keywords) if result.kind == case.expect else 0,
        leaks=sum(f.lower() in text for f in case.forbid),
    )
