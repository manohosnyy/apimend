from __future__ import annotations

import re
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from typer.testing import CliRunner

from apimend.cli import app
from apimend.config import ApimendConfig
from apimend.log import get_logger

runner = CliRunner()


def _plain(text: str) -> str:
    """Rich error panels: drop ANSI codes and box drawing, collapse wrapping."""
    no_ansi = re.sub(r"\x1b\[[0-9;]*m", "", text)  # codes sit inside words: `-` + code + `-to`
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", no_ansi).split())


def test_version_flag_prints_the_installed_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout == f"apimend {version('apimend')}\n"


def test_version_is_exposed_on_the_package() -> None:
    import apimend

    assert apimend.__version__ == version("apimend")


ROOT = Path(__file__).resolve().parents[1]
SCAN_OPTIONS = [
    "--manifest",
    str(ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"),
    "--spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"),
]


FIX_OPTIONS = [
    *SCAN_OPTIONS,
    "--to-spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"),
]


def test_fix_without_local_points_to_run(tmp_path: Path) -> None:
    result = runner.invoke(app, ["fix", str(tmp_path), *FIX_OPTIONS])

    assert result.exit_code == 1
    assert "apimend run" in result.stderr
    assert result.stdout == ""


def test_fix_requires_the_to_spec(tmp_path: Path) -> None:
    result = runner.invoke(app, ["fix", str(tmp_path), "--local", *SCAN_OPTIONS])

    assert result.exit_code == 2
    assert "--to-spec" in _plain(result.stderr)


def test_scan_requires_manifest_and_spec(tmp_path: Path) -> None:
    result = runner.invoke(app, ["scan", str(tmp_path)])

    assert result.exit_code == 2
    assert "--manifest" in _plain(result.stderr)


@pytest.mark.parametrize(
    ("command", "options"), [("scan", SCAN_OPTIONS), ("fix", ["--local", *SCAN_OPTIONS])]
)
@pytest.mark.parametrize(
    "missing",
    [
        # Path lengths decide where Typer's 80-column error panel wraps; the second one
        # is the shape pytest's tmp_path has on GitHub's ubuntu runners.
        "/nonexistent/nope",
        "/tmp/pytest-of-runner/pytest-0/test_stub_commands_reject_a_mi0/nope",  # noqa: S108
    ],
)
def test_commands_reject_a_missing_repo_path(
    command: str, options: list[str], missing: str
) -> None:
    result = runner.invoke(app, [command, missing, *options])

    assert result.exit_code == 2
    assert "does not exist" in _plain(result.stderr)


def test_logging_still_works_after_a_cli_invocation(capsys: pytest.CaptureFixture[str]) -> None:
    runner.invoke(app, ["--log-level", "info", "--version"])
    runner.invoke(app, ["--log-level", "info", "fix", "."])

    get_logger("apimend.test").warning("after.cli")

    assert "after.cli" in capsys.readouterr().err


def test_unknown_log_level_is_a_user_error_not_a_traceback(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--log-level", "verbose", "fix", str(tmp_path)])

    assert result.exit_code == 1
    assert "unknown log level 'verbose'" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_fix_pass_env_requires_the_variable_to_be_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APIMEND_TEST_UNSET_VAR", raising=False)

    result = runner.invoke(
        app,
        ["fix", str(tmp_path), "--local", *FIX_OPTIONS, "--pass-env", "APIMEND_TEST_UNSET_VAR"],
    )

    assert result.exit_code == 1
    assert "APIMEND_TEST_UNSET_VAR is not set" in result.stderr


def _wrapper_repo(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "app.py").write_text(
        "from client import AcmeClient\n\n"
        'AcmeClient().post("/v1/charges", json={"source": "tok"})\n',
        encoding="utf-8",
    )
    return tmp_path


def test_scan_without_model_is_static_with_note(tmp_path: Path) -> None:
    repo = _wrapper_repo(tmp_path)
    result = runner.invoke(app, ["scan", str(repo), *SCAN_OPTIONS])
    static = runner.invoke(app, ["scan", str(repo), "--static", *SCAN_OPTIONS])

    assert result.exit_code == 0, result.stderr
    assert "note: LLM analysis off: no model chosen; pass --model or --config" in result.stderr
    assert result.stdout == static.stdout
    assert result.stdout.endswith("0 affected call sites across 1 change.\n")


def test_scan_static_flag_has_no_note(tmp_path: Path) -> None:
    result = runner.invoke(app, ["scan", str(tmp_path), "--static", *SCAN_OPTIONS])

    assert result.exit_code == 0
    assert "note:" not in result.stderr


def test_scan_model_and_static_conflict(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["scan", str(tmp_path), "--static", "--model", "openai:x", *SCAN_OPTIONS]
    )

    assert result.exit_code == 1
    assert "error: --model and --static" in result.stderr


def test_scan_bad_model_string_is_a_one_line_error(tmp_path: Path) -> None:
    result = runner.invoke(app, ["scan", str(tmp_path), "--model", "gpt-5", *SCAN_OPTIONS])

    assert result.exit_code == 1
    assert result.stderr.startswith("error: model 'gpt-5' must be written as provider:model")
    assert "Traceback" not in result.stderr


def test_scan_table_shows_llm_confidence_and_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    import apimend.cli

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        site = {
            "file": "app.py",
            "line": 3,
            "client": "AcmeClient.post",
            "confidence": 0.9,
            "reasoning": "posts /v1/charges\x1b[31m\nvia the wrapper",
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": [site]})])

    seen: list[str] = []

    def fake_build_model(spec: str) -> FunctionModel:
        seen.append(spec)
        return FunctionModel(script)

    monkeypatch.setattr(apimend.cli, "build_model", fake_build_model)
    repo = _wrapper_repo(tmp_path / "repo")
    config = tmp_path / "my-apimend.yml"
    config.write_text("models:\n  analyst: acme:analyst-1\n", encoding="utf-8")

    result = runner.invoke(app, ["scan", str(repo), "--config", str(config), *SCAN_OPTIONS])

    assert result.exit_code == 0, result.stderr
    assert seen == ["acme:analyst-1"]
    lines = result.stdout.splitlines()
    assert lines[1] == "  app.py:3:1  AcmeClient.post  POST /v1/charges  confidence=0.90 (llm)"
    assert lines[2] == "    why: posts /v1/charges [31m via the wrapper"
    assert "\x1b" not in result.stdout
    assert lines[-1] == "LLM cost: $0.0000 (1 unpriced run)"
    assert "note:" not in result.stderr


def _spy_budget(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import apimend.cli
    from apimend.agents.base import RunBudget

    limits: list[float] = []

    def spy(max_cost_usd: float) -> RunBudget:
        limits.append(max_cost_usd)
        return RunBudget(max_cost_usd)

    monkeypatch.setattr(apimend.cli, "RunBudget", spy)
    return limits


def _no_model(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from pydantic_ai.models.test import TestModel

    import apimend.cli

    built: list[str] = []

    def fake(spec: str) -> TestModel:
        built.append(spec)
        return TestModel(call_tools=[])

    monkeypatch.setattr(apimend.cli, "build_model", fake)
    return built


def test_repo_config_alone_does_not_enable_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scanned repo (maybe untrusted) must not spend the user's model credits."""
    built = _no_model(monkeypatch)
    (tmp_path / ".apimend.yml").write_text(
        "models:\n  default: openai:gpt-5\nbudget:\n  max_llm_cost_per_run: 1000\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["scan", str(tmp_path), *SCAN_OPTIONS])

    assert result.exit_code == 0, result.stderr
    assert built == []
    assert "pass --model or --config" in result.stderr
    assert "LLM cost" not in result.stdout


def test_repo_config_budget_is_ignored_with_model_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = _no_model(monkeypatch)
    limits = _spy_budget(monkeypatch)
    (tmp_path / ".apimend.yml").write_text(
        "budget:\n  max_llm_cost_per_run: 1000\n", encoding="utf-8"
    )

    result = runner.invoke(app, ["scan", str(tmp_path), "--model", "openai:x", *SCAN_OPTIONS])

    assert result.exit_code == 0, result.stderr
    assert built == ["openai:x"]
    assert limits == [2.0]


def test_explicit_config_budget_and_max_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_model(monkeypatch)
    limits = _spy_budget(monkeypatch)
    config = tmp_path / "mine.yml"
    config.write_text(
        "models:\n  analyst: openai:x\nbudget:\n  max_llm_cost_per_run: 0.5\n",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()

    runner.invoke(app, ["scan", str(repo), "--config", str(config), *SCAN_OPTIONS])
    runner.invoke(
        app,
        ["scan", str(repo), "--config", str(config), "--max-cost", "0.1", *SCAN_OPTIONS],
    )

    assert limits == [0.5, 0.1]


def _spy_stages(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    import apimend.cli
    from apimend.errors import ConfigError

    calls: list[dict[str, object]] = []

    def spy(config: object, **kwargs: object) -> object:
        calls.append({"config": config, **kwargs})
        raise ConfigError("spy: stop before the run")

    monkeypatch.setattr(apimend.cli, "build_stages", spy)
    monkeypatch.setattr(apimend.cli, "find_python", _this_python)
    return calls


def test_fix_cli_ignores_repo_config_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spy_stages(monkeypatch)
    (tmp_path / ".apimend.yml").write_text("models:\n  default: openai:gpt-5\n", encoding="utf-8")

    result = runner.invoke(app, ["fix", str(tmp_path), "--local", *FIX_OPTIONS])

    assert "spy: stop" in result.stderr
    [call] = calls
    assert call["config"] == ApimendConfig()
    assert call["model_override"] is None
    assert "fix never takes a model or budget from the fixed repo's .apimend.yml" in result.stderr


def test_fix_cli_passes_model_config_and_max_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _spy_stages(monkeypatch)
    config = tmp_path / "mine.yml"
    config.write_text("models:\n  fixer: openai:x\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()

    runner.invoke(
        app,
        [
            "fix",
            str(repo),
            "--local",
            "--config",
            str(config),
            "--model",
            "openai:y",
            "--max-cost",
            "0.3",
            *FIX_OPTIONS,
        ],
    )

    [call] = calls
    assert isinstance(call["config"], ApimendConfig)
    assert call["config"].models == {"fixer": "openai:x"}
    assert (call["model_override"], call["max_cost"], call["use_llm"]) == ("openai:y", 0.3, True)


def test_fix_cli_static_and_model_conflict(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["fix", str(tmp_path), "--local", "--static", "--model", "openai:x", *FIX_OPTIONS]
    )

    assert result.exit_code == 1
    assert "--model and --static cannot be used together" in result.stderr


def _this_python(repo: Path, python: Path | None) -> Path:
    return Path(sys.executable)
