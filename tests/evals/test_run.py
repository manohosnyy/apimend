from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from evals.cases import load_cases
from evals.run import evaluate, main, render_table
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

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
        "| model | expected | found | TP | precision | recall | cost | pass |"
    )
    assert "| oracle | 11 | 11 | 11 | 100.0% | 100.0% |" in table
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
    assert "| test | 3 | 3 | 3 |" in capsys.readouterr().out


def test_main_unknown_model_is_a_one_line_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--model", "nope:x"]) == 2
    assert capsys.readouterr().err.startswith("error: model nope:x")


def test_main_unknown_case_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--model", "test", "--case", "missing"]) == 2
    assert "unknown case" in capsys.readouterr().err
