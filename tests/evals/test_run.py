from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any

import evals.run
import pytest
from evals.cases import load_cases
from evals.classify_cases import load_classify_cases
from evals.fix_cases import FixCase, load_fix_cases
from evals.outcome_cases import load_outcome_cases
from evals.run import (
    FixModelResult,
    FixRun,
    evaluate,
    evaluate_classify,
    evaluate_fix,
    evaluate_outcome,
    main,
    render_classify_table,
    render_fix_ranges,
    render_fix_table,
    render_outcome_table,
    render_table,
)
from evals.scoring import FixScore
from pydantic_ai import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage

from apimend.config import ApimendConfig
from apimend.errors import ApimendError
from apimend.orchestrator.stages import Stages

LLM_SITES = {
    "acme_ops/": [
        "acme_ops/payments.py:13",
        "acme_ops/payments.py:21",
        "acme_ops/subscriptions.py:23",
    ],
    "shop/": ["shop/payments.py:17", "shop/payments.py:25"],
}


def _oracle(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Returns the expected LLM sites of whichever case the prompt is about."""
    first = messages[0]
    assert isinstance(first, ModelRequest)
    prompt = " ".join(str(p.content) for p in first.parts if isinstance(p, UserPromptPart))
    sites = [
        {
            "file": s.split(":")[0],
            "line": int(s.split(":")[1]),
            "client": "c",
            "confidence": 0.9,
            "reasoning": "r",
        }
        for marker, found in LLM_SITES.items()
        if marker in prompt
        for s in found
    ]
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": sites})])


def test_evaluate_with_function_model() -> None:
    result = asyncio.run(evaluate(FunctionModel(_oracle), "oracle", load_cases(), max_cost_usd=1.0))

    assert result.score.recall == 1.0
    assert result.score.precision == 1.0
    assert result.notes == []
    table = render_table([result])
    assert table.splitlines()[0] == (
        "| model | expected | found | TP | precision | recall | not measured | cost | pass |"
    )
    assert "| oracle | 12 | 12 | 12 | 100.0% | 100.0% |" in table
    assert table.splitlines()[-1].endswith("| yes |")


def test_main_with_test_model_runs_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "results.md"

    code = main(["--model", "test", "--out", str(out)])

    assert code == 1  # TestModel finds no wrapper sites: recall is below target
    printed = capsys.readouterr().out
    assert "| test |" in printed
    assert "| no |" in printed
    assert "| test |" in out.read_text(encoding="utf-8")


def test_main_filters_cases(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--model", "test", "--case", "sample-repo"])

    assert code == 0  # static analysis alone finds all of sample-repo's sites
    assert "| test | 4 | 4 | 4 |" in capsys.readouterr().out


def test_main_unknown_model_is_a_one_line_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--model", "nope:x"]) == 2
    assert capsys.readouterr().err.startswith("error: model nope:x")


def test_main_unknown_case_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--model", "test", "--case", "missing"]) == 2
    assert "unknown case" in capsys.readouterr().err


def test_fix_suite_runs_offline_with_test_model(
    sample_python: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["--suite", "fix", "--model", "test", "--case", "refund-desk"])

    printed = capsys.readouterr().out
    assert code == 1  # TestModel's edits never verify
    assert printed.splitlines()[0] == (
        "| model | cases | verified | issues | bad PRs | not measured "
        "| repair rounds | cost | pass |"
    )
    assert "| test | 1 | 0/1 |" in printed
    row = next(line for line in printed.splitlines() if line.startswith("| test |"))
    assert row.split("|")[5].strip() == "0"  # no bad PRs
    assert row.endswith("| no |")


def test_fix_suite_unknown_case_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--suite", "fix", "--model", "test", "--case", "sample-repo"]) == 2
    assert "unknown case" in capsys.readouterr().err


def test_fix_suite_writes_reports_and_case_outcomes(
    sample_python: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reports = tmp_path / "reports"

    main(["--suite", "fix", "--model", "test", "--case", "refund-desk", "--reports", str(reports)])

    report = (reports / "refund-desk.md").read_text(encoding="utf-8")
    assert report.startswith("# apimend report")
    printed = capsys.readouterr().out
    assert (
        "note: test: refund-desk: acmepay/2027-03-01/refunds-reason-required -> issue (" in printed
    )


# --- provider errors: not measured -------------------------------------------------------


def _down(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    raise ModelHTTPError(status_code=503, model_name="m", body="sk-live-secret")


def _fix_case(name: str) -> FixCase:
    return next(c for c in load_fix_cases() if c.name == name)


def test_a_case_a_provider_error_stops_is_not_measured(sample_python: Path) -> None:
    result = asyncio.run(
        evaluate_fix(FunctionModel(_down), "m", [_fix_case("refund-desk")], max_cost_usd=1.0)
    )

    (run,) = result.runs
    assert run.score == FixScore(0, 0, 0, 0, 0, unmeasured=1)
    assert not result.passes
    assert run.notes[0] == (
        "refund-desk: not measured: apimend-analyst: model request failed: HTTP 503"
    )
    assert not any("sk-live-secret" in note for note in run.notes)


def test_an_outage_that_only_the_fixer_meets_is_seen_too(sample_python: Path) -> None:
    def fixer_down(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        fixer = "edit_file" in [tool.name for tool in info.function_tools]
        return _down(messages, info) if fixer else _oracle(messages, info)

    case = _fix_case("ledger-refund-amount-string")
    result = asyncio.run(evaluate_fix(FunctionModel(fixer_down), "m", [case], max_cost_usd=1.0))

    (run,) = result.runs
    assert run.score == FixScore(0, 0, 0, 0, 0, unmeasured=1)
    assert [note for note in run.notes if "not measured" in note] == [
        f"{case.name}: not measured: apimend-fixer: model request failed: HTTP 503"
    ]


def test_a_case_that_ends_verified_although_the_model_was_down_is_not_measured(
    sample_python: Path,
) -> None:
    """The codemod fixes this one without a model, so its result says nothing about it."""
    case = _fix_case("ledger-currency-renamed")

    result = asyncio.run(evaluate_fix(FunctionModel(_down), "m", [case], max_cost_usd=1.0))

    (run,) = result.runs
    assert any("ledger-currency-renamed -> pr" in note for note in run.notes)
    assert run.score == FixScore(0, 0, 0, 0, 0, unmeasured=1)


def test_a_case_the_spend_cap_stops_is_not_measured(sample_python: Path) -> None:
    result = asyncio.run(
        evaluate_fix(TestModel(), "m", [_fix_case("refund-desk")], max_cost_usd=0.0)
    )

    (run,) = result.runs
    assert run.score == FixScore(0, 0, 0, 0, 0, unmeasured=1)
    assert run.notes[0].startswith("refund-desk: not measured: LLM budget of $0.0 for this run")


def test_a_provider_error_never_counts_as_a_right_answer() -> None:
    """These cases expect "nothing to learn" and "not a request", which is also what a call
    that failed leaves behind."""
    silent = next(c for c in load_outcome_cases() if c.name == "rejected-silently")
    question = next(c for c in load_classify_cases() if c.name == "question")
    model = FunctionModel(_down)

    outcome = asyncio.run(evaluate_outcome(model, "m", [silent], max_cost_usd=1.0))
    classify = asyncio.run(evaluate_classify(model, "m", [question], max_cost_usd=1.0))

    assert (outcome.score.cases, outcome.score.unmeasured, outcome.score.passes) == (0, 1, False)
    assert (classify.score.cases, classify.score.unmeasured, classify.score.passes) == (0, 1, False)
    assert outcome.notes == [
        "rejected-silently: not measured: apimend-liaison: model request failed: HTTP 503"
    ]
    assert classify.notes == [
        "question: not measured: apimend-liaison: model request failed: HTTP 503"
    ]
    assert "| m | 1 | 100.0% | 100.0% | 100.0% | 0 | 1 |" in render_outcome_table([outcome])
    assert "| m | 1 | 100.0% | 100.0% | 0 | 1 |" in render_classify_table([classify])


def test_the_analyst_suite_leaves_unmeasured_repos_out_of_its_score() -> None:
    def down_for_the_shop(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return _down(messages, info) if "shop/" in str(messages[0]) else _oracle(messages, info)

    cases = load_cases()
    whole = asyncio.run(evaluate(FunctionModel(_oracle), "m", cases, max_cost_usd=1.0))
    result = asyncio.run(evaluate(FunctionModel(down_for_the_shop), "m", cases, max_cost_usd=1.0))

    assert 0 < result.score.unmeasured < len(cases)
    assert result.score.expected < whole.score.expected
    assert result.score.recall == 1.0  # over the repos that were measured
    assert not result.score.passes
    assert any("not measured: apimend-analyst: model request" in note for note in result.notes)


# --- --repeat ----------------------------------------------------------------------------


def _run(verified: int, *, expected: int = 10, unmeasured: int = 0) -> FixRun:
    return FixRun(
        score=FixScore(expected, verified, 0, 0, 0, unmeasured=unmeasured),
        repair_rounds=1,
        cost=Decimal("0.5"),
        unpriced_runs=0,
        notes=[],
    )


def test_repeated_runs_get_a_row_each_and_a_range() -> None:
    result = FixModelResult("m", cases=10, repeat=3, runs=[_run(9), _run(7), _run(10)])

    rows = render_fix_table([result]).splitlines()[2:]
    assert rows == [
        "| m, run 1 of 3 | 10 | 9/10 | 0/0 | 0 | 0 | 1 | $0.5000 | yes |",
        "| m, run 2 of 3 | 10 | 7/10 | 0/0 | 0 | 0 | 1 | $0.5000 | no |",
        "| m, run 3 of 3 | 10 | 10/10 | 0/0 | 0 | 0 | 1 | $0.5000 | yes |",
    ]
    assert render_fix_ranges([result]) == "m: 3 runs, verified lowest 7/10, highest 10/10"
    assert not result.passes  # one run missed the target


def test_a_run_with_unmeasured_cases_is_left_out_of_the_range() -> None:
    """An outage must not look like the model's worst result."""
    some = FixModelResult("m", 10, 3, [_run(9), _run(2, expected=3, unmeasured=7), _run(10)])
    none = FixModelResult("m", 10, 2, [_run(2, expected=3, unmeasured=7)] * 2)

    assert render_fix_ranges([some]) == (
        "m: 3 runs, verified lowest 9/10, highest 10/10 "
        "(without 1 run that didn't measure every case)"
    )
    assert render_fix_ranges([none]) == "m: 2 runs, none measured every case"
    assert not some.passes


def test_a_single_run_has_no_range() -> None:
    result = FixModelResult("m", 10, 1, [_run(9)])

    assert render_fix_ranges([result]) == ""
    assert "| m | 10 | 9/10 |" in render_fix_table([result])
    assert result.passes


def test_max_cost_covers_every_run_of_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    caps: list[float] = []
    build_stages = evals.run.build_stages

    def spending(*args: Any, **kwargs: Any) -> Stages:
        caps.append(kwargs["max_cost"])
        stages = build_stages(*args, **kwargs)
        assert stages.budget is not None
        usage = RunUsage(requests=1)
        usage.cost = Decimal("0.4")
        stages.budget.record(usage)
        return stages

    async def stop(*args: object, **kwargs: object) -> None:
        raise ApimendError("stopped by the test")

    monkeypatch.setattr(evals.run, "build_stages", spending)
    monkeypatch.setattr(evals.run, "fix", stop)

    result = asyncio.run(
        evaluate_fix(TestModel(), "m", [_fix_case("refund-desk")], max_cost_usd=1.0, repeat=3)
    )

    assert caps == pytest.approx([1.0, 0.6, 0.2])
    assert [run.cost for run in result.runs] == [Decimal("0.4")] * 3


def test_the_fix_suite_waits_a_day_for_a_slow_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """It measures whether a model is right, not how fast it is."""
    minutes: list[float] = []

    def spy(config: ApimendConfig, **kwargs: object) -> Stages:
        minutes.append(config.budget.max_llm_minutes_per_run)
        raise ApimendError("stopped by the test")

    monkeypatch.setattr(evals.run, "build_stages", spy)

    with pytest.raises(ApimendError):
        asyncio.run(evaluate_fix(TestModel(), "m", [_fix_case("refund-desk")], max_cost_usd=1.0))

    assert minutes == [1440]


def test_main_repeats_the_fix_suite(
    sample_python: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, reports = tmp_path / "results.md", tmp_path / "reports"
    argv = ["--suite", "fix", "--model", "test", "--case", "refund-desk", "--repeat", "2"]

    code = main([*argv, "--out", str(out), "--reports", str(reports)])

    printed = capsys.readouterr().out
    assert code == 1
    for text in (printed, out.read_text(encoding="utf-8")):
        assert "| test, run 1 of 2 | 1 | 0/1 |" in text
        assert "| test, run 2 of 2 | 1 | 0/1 |" in text
        assert "\n\ntest: 2 runs, verified lowest 0/1, highest 0/1\n" in text
    assert "note: test, run 2 of 2: refund-desk: " in printed
    for run in ("run-1", "run-2"):  # one run's reports don't replace another's
        assert (reports / run / "refund-desk.md").is_file()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--suite", "classify", "--repeat", "2"], "--repeat needs --suite fix"),
        (["--repeat", "2"], "--repeat needs --suite fix"),
        (["--suite", "fix", "--repeat", "0"], "must be 1 or more"),
        (["--suite", "fix", "--repeat", "two"], "must be 1 or more"),
    ],
)
def test_repeat_is_checked_before_anything_runs(
    args: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        main(["--model", "test", *args])

    assert info.value.code == 2
    assert message in capsys.readouterr().err


# --- a long, paid run that stops ---------------------------------------------------------


@pytest.mark.parametrize("suite", ["analyst", "fix", "outcome", "classify"])
def test_every_model_is_built_before_the_first_one_runs(
    suite: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing key for the second model must not cost the first model's results."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def ran(*args: object, **kwargs: object) -> None:
        raise AssertionError("a model ran before every model was built")

    for name in ("evaluate", "evaluate_fix", "evaluate_outcome", "evaluate_classify"):
        monkeypatch.setattr(evals.run, name, ran)

    assert main(["--suite", suite, "--model", "test", "--model", "openai:gpt-x"]) == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), ApimendError("git init timed out")])
def test_a_stopped_run_keeps_what_it_finished(
    stop: BaseException,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Run 1 finishes both cases, run 2 only the first."""
    copies = 0

    async def copy(source: Path, target: Path) -> Path:
        nonlocal copies
        copies += 1
        if copies == 4:
            raise stop
        return target

    async def fail(*args: object, **kwargs: object) -> None:
        raise ApimendError("not fixed")

    monkeypatch.setattr(evals.run, "_git_copy", copy)
    monkeypatch.setattr(evals.run, "fix", fail)
    out = tmp_path / "results.md"
    argv = ["--suite", "fix", "--model", "test", "--repeat", "3", "--out", str(out)]
    argv += ["--case", "refund-desk", "--case", "refund-wrapper"]

    if isinstance(stop, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            main(argv)
    else:
        assert main(argv) == 2

    printed = capsys.readouterr().out
    for text in (printed, out.read_text(encoding="utf-8")):
        assert "| test, run 1 of 3 | 2 | 0/2 | 0/0 | 0 | 0 |" in text
        assert "| test, run 2 of 3 | 2 | 0/1 | 0/0 | 0 | 1 |" in text
        assert "run 3 of 3" not in text
        assert "stopped early: a case that didn't finish counts as not measured" in text
    assert "note: test, run 2 of 3: refund-desk: run failed: not fixed" in printed


def test_a_model_that_stopped_before_its_last_run_does_not_pass() -> None:
    assert not FixModelResult("m", 10, 3, [_run(10), _run(10)]).passes
