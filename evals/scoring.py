"""Precision and recall of an Analyst's call sites against a case's ground truth."""

from __future__ import annotations

from dataclasses import dataclass

from apimend.models import RunState
from evals.cases import EvalCase

RECALL_TARGET = 0.95
PRECISION_TARGET = 0.90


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
