from __future__ import annotations

from pathlib import Path

from evals.cases import EvalCase
from evals.scoring import Score, score_case

from apimend.models import CallSite, ImpactReport, OperationRef, RunState

OP = OperationRef(method="POST", path="/v1/charges")


def _case(expected: list[str]) -> EvalCase:
    p = Path(".")
    return EvalCase(name="c", repo=p, manifest=p, spec=p, expected={"x/1/a": expected})


def _state(found: list[str], change_id: str = "x/1/a") -> RunState:
    sites = [
        CallSite(
            file=f.split(":")[0], line=int(f.split(":")[1]), column=1, client="c", operation=OP
        )
        for f in found
    ]
    return RunState(repo=Path("."), impacts=[ImpactReport(change_id=change_id, call_sites=sites)])


def test_perfect_result() -> None:
    score = score_case(_case(["a.py:1", "b.py:2"]), _state(["a.py:1", "b.py:2"]))
    assert score == Score(expected=2, found=2, true_positives=2)
    assert (score.precision, score.recall) == (1.0, 1.0)


def test_empty_result_and_empty_truth() -> None:
    assert Score(expected=0, found=0, true_positives=0).precision == 1.0
    assert Score(expected=0, found=0, true_positives=0).recall == 1.0
    nothing = score_case(_case(["a.py:1"]), _state([]))
    assert (nothing.precision, nothing.recall) == (1.0, 0.0)


def test_partial_and_extra_sites() -> None:
    score = score_case(_case(["a.py:1", "b.py:2"]), _state(["a.py:1", "c.py:3", "d.py:4"]))
    assert score == Score(expected=2, found=3, true_positives=1)
    assert score.precision == 1 / 3
    assert score.recall == 0.5


def test_sites_of_another_change_do_not_count() -> None:
    score = score_case(_case(["a.py:1"]), _state(["a.py:1"], change_id="x/1/other"))
    assert score == Score(expected=1, found=1, true_positives=0)


def test_scores_are_micro_averaged() -> None:
    total = Score(expected=2, found=2, true_positives=2) + Score(
        expected=8, found=1, true_positives=1
    )
    assert total == Score(expected=10, found=3, true_positives=3)
    assert total.recall == 0.3
