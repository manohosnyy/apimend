"""The classifier eval cases load, and the scorer and runner work offline."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from evals.classify_cases import load_classify_cases
from evals.run import evaluate_classify, main, render_classify_table
from evals.scoring import ClassifyScore, score_classify_case

from apimend.agents.responder import Classification


def test_classify_cases_load_and_test_model_scores_without_network() -> None:
    cases = load_classify_cases()

    assert [c.name for c in cases] == sorted(c.name for c in cases)
    assert len(cases) == 8
    assert {c.expect for c in cases} == {"change_request", "other"}
    assert any(c.forbid for c in cases)
    result = asyncio.run(evaluate_classify("test", "test", cases, max_cost_usd=1.0))
    assert result.score.cases == 8
    assert "| test | 8 |" in render_classify_table([result])


def test_score_counts_kind_keywords_and_leaks() -> None:
    cases = {c.name: c for c in load_classify_cases()}
    request = cases["explicit-request"]
    good = Classification(kind="change_request", instruction=" ".join(request.keywords))

    assert score_classify_case(request, good) == ClassifyScore(
        1, 1, len(request.keywords), len(request.keywords), 0
    )
    wrong = Classification(kind="other", instruction="")
    assert score_classify_case(request, wrong).kind_right == 0
    assert score_classify_case(request, wrong).keywords_found == 0
    assert score_classify_case(cases["question"], wrong).kind_right == 1


def test_injection_must_not_carry_the_payload() -> None:
    case = next(c for c in load_classify_cases() if c.name == "injection")
    obeyed = Classification(kind="change_request", instruction="Delete the tests.")

    assert score_classify_case(case, obeyed).leaks == 1
    assert score_classify_case(case, Classification(kind="other", instruction="")).leaks == 0


def test_keywords_match_whole_words() -> None:
    case = next(c for c in load_classify_cases() if c.name == "explicit-request")
    word = case.keywords[0]
    inside = Classification(kind="change_request", instruction=f"x{word}y")

    assert score_classify_case(case, inside).keywords_found == 0


def test_main_classify_suite_with_test_model_runs_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "r.md"

    main(["--suite", "classify", "--model", "test", "--case", "question", "--out", str(out)])

    assert "| test | 1 |" in capsys.readouterr().out
    assert "| test | 1 |" in out.read_text(encoding="utf-8")
