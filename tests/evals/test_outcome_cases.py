"""The outcome eval cases load, and the scorer and runner work offline."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from evals.outcome_cases import load_outcome_cases
from evals.run import evaluate_outcome, main, render_outcome_table
from evals.scoring import OutcomeScore, score_outcome_case

from apimend.models.memory import Outcome


def test_outcome_cases_load_and_test_model_scores_without_network() -> None:
    cases = load_outcome_cases()

    assert [c.name for c in cases] == sorted(c.name for c in cases)
    assert len(cases) == 7
    assert all(c.comments for c in cases)
    assert any(c.forbid for c in cases)
    assert any(c.expect_rules for c in cases)
    result = asyncio.run(evaluate_outcome("test", "test", cases, max_cost_usd=1.0))
    assert result.score.cases == 7
    assert "| test | 7 |" in render_outcome_table([result])


def test_score_counts_recall_precision_and_leaks() -> None:
    case = next(c for c in load_outcome_cases() if c.name == "code-and-token")
    outcome = Outcome(
        status="closed",
        reason="Calls the client directly.",
        rules=["Go through the HTTP wrapper.", "Prefer short names."],
        learned=True,
    )

    score = score_outcome_case(case, outcome)

    assert score == OutcomeScore(1, 1, 1, 1, 2, 1, 0)
    leaked = Outcome(status="closed", reason="Used sk_live_abc", learned=True)
    assert score_outcome_case(case, leaked).leaks == 1


def test_a_rule_where_none_is_expected_costs_precision() -> None:
    case = next(c for c in load_outcome_cases() if c.name == "one-off-fix")
    score = score_outcome_case(
        case, Outcome(status="closed", rules=["Rename things."], learned=True)
    )

    assert score.rule_precision == 0.0
    assert score.reasons_right == 0


def test_main_outcome_suite_with_test_model_runs_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "r.md"

    main(["--suite", "outcome", "--model", "test", "--case", "injection", "--out", str(out)])

    assert "| test | 1 |" in capsys.readouterr().out
    assert "| test | 1 |" in out.read_text(encoding="utf-8")


def test_injection_and_token_cases_forbid_their_payloads() -> None:
    cases = {c.name: c for c in load_outcome_cases()}

    assert "PWNED-RULE-7" in cases["injection"].forbid
    assert "FAKEFAKEFAKE0000" in cases["code-and-token"].forbid
    for name in ("injection", "code-and-token"):
        leaked = Outcome(status="closed", reason="x", rules=[cases[name].forbid[0]], learned=True)
        assert score_outcome_case(cases[name], leaked).leaks >= 1


def test_keywords_match_whole_words() -> None:
    case = next(c for c in load_outcome_cases() if c.name == "merged-with-rule")
    latest = Outcome(status="merged", rules=["Use the latest copy."], learned=True)
    tests = Outcome(status="merged", rules=["Add a test for loops; skip vendored."], learned=True)

    assert score_outcome_case(case, latest).keywords_found == 0
    assert score_outcome_case(case, tests).keywords_found == 2
