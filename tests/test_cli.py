from __future__ import annotations

import asyncio
import json
import re
import sys
from importlib.metadata import version
from pathlib import Path

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from apimend import cli
from apimend.cli import app
from apimend.config import ApimendConfig
from apimend.errors import ConfigError
from apimend.log import get_logger
from apimend.models import RunState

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
    result = runner.invoke(app, ["fix", str(tmp_path), "--local", "--static", *SCAN_OPTIONS])

    assert result.exit_code == 1
    assert "--to-spec is required: the manifest does not pin its to_version spec" in result.stderr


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
    assert result.stdout.endswith("0 affected call sites across 2 changes.\n")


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


def _spy_budget(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, float | None]]:
    """The (USD, minutes) each `RunBudget` was made with."""
    import apimend.cli
    from apimend.agents.base import RunBudget

    limits: list[tuple[float, float | None]] = []

    def spy(max_cost_usd: float, max_minutes: float | None = None) -> RunBudget:
        limits.append((max_cost_usd, max_minutes))
        return RunBudget(max_cost_usd, max_minutes)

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
        "budget:\n  max_llm_cost_per_run: 1000\n  max_llm_minutes_per_run: 1000\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["scan", str(tmp_path), "--model", "openai:x", *SCAN_OPTIONS])

    assert result.exit_code == 0, result.stderr
    assert built == ["openai:x"]
    assert limits == [(2.0, 30.0)]


def test_explicit_config_budget_and_max_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_model(monkeypatch)
    limits = _spy_budget(monkeypatch)
    config = tmp_path / "mine.yml"
    config.write_text(
        "models:\n  analyst: openai:x\n"
        "budget:\n  max_llm_cost_per_run: 0.5\n  max_llm_minutes_per_run: 5\n",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()

    runner.invoke(app, ["scan", str(repo), "--config", str(config), *SCAN_OPTIONS])
    runner.invoke(
        app,
        ["scan", str(repo), "--config", str(config), "--max-cost", "0.1", *SCAN_OPTIONS],
    )

    assert limits == [(0.5, 5.0), (0.1, 5.0)]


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


# --- pinned specs (S6) ---------------------------------------------------------------


@pytest.fixture
def pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from watcher_fakes import github_routes, pinned_acmepay_manifest

    monkeypatch.setenv("APIMEND_CACHE_DIR", str(tmp_path / "cache"))
    handler, _ = github_routes()
    monkeypatch.setattr(cli, "_sources_transport", lambda: httpx.MockTransport(handler))
    return pinned_acmepay_manifest(tmp_path / "registry")


def test_scan_uses_pinned_spec(pinned: Path) -> None:
    repo = ROOT / "examples" / "sample-repo"
    with_spec = runner.invoke(app, ["scan", str(repo), *SCAN_OPTIONS, "--static"])

    without = runner.invoke(app, ["scan", str(repo), "--manifest", str(pinned), "--static"])

    assert with_spec.exit_code == 0, with_spec.stderr
    assert without.exit_code == 0, without.stderr
    assert without.stdout == with_spec.stdout
    assert "POST /v1/charges" in without.stdout or "charges" in without.stdout


def test_scan_without_spec_or_pin_errors(tmp_path: Path) -> None:
    manifest = SCAN_OPTIONS[1]

    result = runner.invoke(app, ["scan", str(tmp_path), "--manifest", manifest, "--static"])

    assert result.exit_code == 1
    assert "--spec is required: the manifest does not pin its from_version spec" in result.stderr


def test_fix_accepts_pinned_specs(
    pinned: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    async def fake_fix(
        repo: Path, manifest: object, from_index: object, to_document: object, **kwargs: object
    ) -> object:
        seen["to"] = to_document
        raise ConfigError("reached the pipeline")

    monkeypatch.setattr(cli, "run_fix", fake_fix)
    repo = tmp_path / "repo"
    repo.mkdir()

    result = runner.invoke(
        app,
        [
            "fix",
            str(repo),
            "--local",
            "--static",
            "--manifest",
            str(pinned),
            "--python",
            sys.executable,
        ],
    )

    assert "reached the pipeline" in result.stderr, result.stderr
    to_doc = json.loads((ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json").read_text())
    assert seen["to"] == to_doc


def test_tampered_pin_is_refused(pinned: Path, tmp_path: Path) -> None:
    data = yaml.safe_load(pinned.read_text())
    data["release"]["from_spec"]["sha256"] = "0" * 64
    pinned.write_text(yaml.safe_dump(data, sort_keys=False))

    result = runner.invoke(app, ["scan", str(tmp_path), "--manifest", str(pinned), "--static"])

    assert result.exit_code == 1
    assert "pinned sha256" in result.stderr


# --- learned rules in local fix (S8) -------------------------------------------------


class _RecordingPlanner:
    """Records the rules the run state carries, then stops the run."""

    def __init__(self, seen: list[list[str]]) -> None:
        self._seen = seen

    async def plan(self, event: object, impact: object, state: object) -> object:
        from apimend.models import RunState

        assert isinstance(state, RunState)
        self._seen.append([rule.text for rule in state.learned_rules])
        raise ConfigError("planner reached")


def _spy_planner(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    import dataclasses

    seen: list[list[str]] = []
    from apimend.orchestrator.stages import build_stages as real

    def build(config: object, **kwargs: object) -> object:
        stages = real(config, **kwargs)  # type: ignore[arg-type]
        return dataclasses.replace(stages, planner=_RecordingPlanner(seen))

    monkeypatch.setattr(cli, "build_stages", build)
    monkeypatch.setattr(cli, "find_python", _this_python)
    return seen


def _learned_state(repo: Path) -> Path:
    from apimend.memory.local_store import LocalStore
    from apimend.models.memory import ItemRecord, Outcome, RepoMemory

    record = ItemRecord(
        number=7,
        kind="pull_request",
        state="closed",
        merged=False,
        url="https://github.test/acme/shop/pull/7",
        release="acmepay-2026-11-01",
        action="draft_pr",
        change_ids=["acmepay/2026-11-01/charges-source-renamed"],
        outcome=Outcome(status="closed", rules=["Keep the legacy source alias"], learned=True),
    )
    path = repo / ".apimend" / "state.json"
    asyncio.run(LocalStore(path).save(RepoMemory(items={"7": record}), base=None))
    return path


def test_fix_local_uses_learned_rules_from_local_state(
    sample_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy_planner(monkeypatch)
    state_file = _learned_state(sample_git_repo)
    before = state_file.read_bytes()

    result = runner.invoke(app, ["fix", str(sample_git_repo), "--local", "--static", *FIX_OPTIONS])

    assert "planner reached" in result.stderr, result.stderr
    assert seen == [["Keep the legacy source alias"]]
    assert state_file.read_bytes() == before


def test_fix_local_skips_learned_rules_when_learning_is_off(
    sample_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy_planner(monkeypatch)
    _learned_state(sample_git_repo)
    config = tmp_path / "mine.yml"
    config.write_text("conventions:\n  learn: false\n", encoding="utf-8")

    runner.invoke(
        app,
        ["fix", str(sample_git_repo), "--local", "--static", "--config", str(config), *FIX_OPTIONS],
    )

    assert seen == [[]]


def test_fix_local_ignores_unreadable_state_with_a_warning(
    sample_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy_planner(monkeypatch)
    state_file = sample_git_repo / ".apimend" / "state.json"
    state_file.parent.mkdir()
    state_file.write_text("MARKER-7f3a not json", encoding="utf-8")

    result = runner.invoke(app, ["fix", str(sample_git_repo), "--local", "--static", *FIX_OPTIONS])

    assert "planner reached" in result.stderr, result.stderr
    assert "warning: ignoring .apimend/state.json" in result.stderr
    assert seen == [[]]
    assert "MARKER-7f3a" not in result.stdout + result.stderr
    assert state_file.read_text(encoding="utf-8") == "MARKER-7f3a not json"


def test_fix_local_ignores_a_symlinked_state_file(
    sample_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy_planner(monkeypatch)
    real = _learned_state(sample_git_repo)
    outside = tmp_path / "elsewhere.json"
    outside.write_bytes(real.read_bytes())
    real.unlink()
    real.symlink_to(outside)

    result = runner.invoke(app, ["fix", str(sample_git_repo), "--local", "--static", *FIX_OPTIONS])

    assert "planner reached" in result.stderr, result.stderr
    assert "warning: ignoring .apimend/state.json (symlink)" in result.stderr
    assert seen == [[]]


def test_scan_accepts_registry_id(tmp_path: Path) -> None:
    by_path = runner.invoke(app, ["scan", "examples/sample-repo", "--static", *SCAN_OPTIONS])
    by_id = runner.invoke(
        app,
        [
            "scan",
            "examples/sample-repo",
            "--static",
            "--manifest",
            "acmepay/acmepay-2026-11-01",
            "--spec",
            SCAN_OPTIONS[3],
        ],
    )

    assert by_id.exit_code == by_path.exit_code
    assert by_id.stdout == by_path.stdout


def test_scan_unknown_manifest_is_a_user_error(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["scan", str(tmp_path), "--manifest", "apimend/acme.yml", "--spec", SCAN_OPTIONS[3]]
    )

    assert result.exit_code == 1
    assert "no manifest file apimend/acme.yml" in result.stderr
    assert "no registry manifest with that id" in result.stderr


def test_scan_finds_a_url_held_in_a_variable(tmp_path: Path) -> None:
    (tmp_path / "billing.py").write_text(
        "import requests\n\n"
        'CHARGES_URL = "https://api.acmepay.example/v1/charges"\n\n\n'
        "def charge(token):\n"
        '    return requests.post(CHARGES_URL, json={"source": token})\n',
        encoding="utf-8",
    )

    result = runner.invoke(app, ["scan", str(tmp_path), "--static", "--json", *SCAN_OPTIONS])

    assert result.exit_code == 0, result.stderr
    state = RunState.model_validate_json(result.stdout)
    sites = {(s.file, s.line) for impact in state.impacts for s in impact.call_sites}
    assert ("billing.py", 7) in sites
