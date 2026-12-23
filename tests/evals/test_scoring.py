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


# --- fix suite ---------------------------------------------------------------------------

from evals.fix_cases import FixCase  # noqa: E402
from evals.scoring import (  # noqa: E402
    FIX_TARGET,
    ClassifyScore,
    FixScore,
    OutcomeScore,
    score_fix_case,
)

from apimend.models import CheckResult, Decision, VerificationReport  # noqa: E402

A, B = "x/1/a", "x/1/b"


def _fix_case(expect: dict[str, str]) -> FixCase:
    p = Path(".")
    return FixCase.model_validate(
        {"name": "f", "repo": p, "manifest": p, "spec": p, "to_spec": p, "expect": expect}
    )


def _report(*, passed: bool, critic: str | None = "passed") -> VerificationReport:
    names = ("secret_guard", "tests", "contract")
    checks = [
        CheckResult(name=n, status="passed" if passed else "failed", summary="") for n in names
    ]
    if critic is not None:
        checks.append(CheckResult(name="critic", status=critic, summary=""))  # type: ignore[arg-type]
    return VerificationReport(checks=checks)


def _decide(**actions: str) -> list[Decision]:
    ids = {"a": A, "b": B}
    return [Decision(change_id=ids[k], action=v, reasons=["r"]) for k, v in actions.items()]  # type: ignore[arg-type]


def test_fix_scoring_counts_a_verified_pr() -> None:
    score = score_fix_case(_fix_case({A: "verified"}), _decide(a="draft_pr"), _report(passed=True))

    assert score == FixScore(expected_verified=1, verified=1, expected_issue=0, issues=0, bad_prs=0)
    assert score.passes


def test_fix_scoring_needs_a_passed_critic() -> None:
    report = _report(passed=True, critic=None)

    score = score_fix_case(_fix_case({A: "verified"}), _decide(a="draft_pr"), report)

    assert score.verified == 0
    assert not score.passes


def test_fix_scoring_a_codemod_pr_needs_no_critic() -> None:
    report = _report(passed=True, critic=None)

    score = score_fix_case(_fix_case({A: "verified"}), _decide(a="pr"), report)

    assert score.verified == 1
    assert score.passes


def test_fix_scoring_counts_bad_prs() -> None:
    score = score_fix_case(
        _fix_case({A: "verified"}), _decide(a="pr", b="draft_pr"), _report(passed=False)
    )

    assert (score.verified, score.bad_prs) == (0, 2)
    assert not score.passes


def test_fix_scoring_expected_issue() -> None:
    case = _fix_case({A: "verified", B: "issue"})

    good = score_fix_case(case, _decide(a="pr", b="issue"), _report(passed=True))
    missed = score_fix_case(case, _decide(a="pr", b="skip"), _report(passed=True))

    assert good.passes
    assert (missed.issues, missed.passes) == (0, False)


def test_fix_scores_add_up_against_the_target() -> None:
    hit = FixScore(expected_verified=4, verified=4, expected_issue=0, issues=0, bad_prs=0)
    miss = FixScore(expected_verified=1, verified=0, expected_issue=0, issues=0, bad_prs=0)

    total = hit + miss

    assert total.verified_rate == 0.8 >= FIX_TARGET
    assert total.passes


def test_a_score_with_an_unmeasured_case_never_passes() -> None:
    hit = FixScore(expected_verified=4, verified=4, expected_issue=0, issues=0, bad_prs=0)
    stopped = FixScore(0, 0, 0, 0, 0, unmeasured=1)

    total = hit + stopped

    assert (total.verified, total.expected_verified, total.unmeasured) == (4, 4, 1)
    assert total.verified_rate == 1.0
    assert not total.passes
    assert (total + stopped).unmeasured == 2


def test_no_suite_passes_with_an_unmeasured_case() -> None:
    perfect = (Score(1, 1, 1), OutcomeScore(1, 1, 1, 1, 1, 1, 0), ClassifyScore(1, 1, 1, 1, 0))
    stopped = (
        Score(0, 0, 0, unmeasured=1),
        OutcomeScore(0, 0, 0, 0, 0, 0, 0, unmeasured=1),
        ClassifyScore(0, 0, 0, 0, 0, unmeasured=1),
    )

    assert all(s.passes for s in perfect)
    assert not (perfect[0] + stopped[0]).passes
    assert not (perfect[1] + stopped[1]).passes
    assert not (perfect[2] + stopped[2]).passes
