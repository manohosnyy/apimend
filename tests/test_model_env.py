"""Model keys handed to `apimend run` / `respond` through `APIMEND_MODEL_ENV_FILE` (the
Action's `model-env` input): read and deleted before any test of the repo runs, loaded
into apimend's own process only, never in the environment its tests start from."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from apimend import cli
from apimend.cli import app
from apimend.errors import ConfigError
from apimend.tools.sandbox import run_command

ROOT = Path(__file__).resolve().parents[1]
OPTIONS = [
    "--manifest",
    str(ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"),
    "--spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"),
    "--to-spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"),
]
TOKEN = "ghs_FAKEtoken0123456789"
KEY = "nvapi-FAKEkey-not-real-0000"
URL = "https://models.example.test/v1"
# Every name a test may load, so CliRunner restores it afterwards.
NAMES = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "GROQ_API_KEY")

runner = CliRunner()


def _env(tmp_path: Path, text: str | None) -> dict[str, str | None]:
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "APIMEND_MODEL_ENV_FILE": None,
        **dict.fromkeys(NAMES),
    }
    if text is not None:
        path = tmp_path / "model-env"
        path.write_text(text, encoding="utf-8")
        env["APIMEND_MODEL_ENV_FILE"] = str(path)
    return env


def _run(tmp_path: Path, env: dict[str, str | None], *extra: str) -> Result:
    return runner.invoke(app, ["run", str(tmp_path), *OPTIONS, *extra], env=env)


def _stop_at_run_github(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any]) -> None:
    async def fake(*args: object, **kwargs: object) -> None:
        seen.update({name: os.environ.get(name) for name in NAMES})
        seen["file_left"] = (Path(os.environ["APIMEND_MODEL_ENV_FILE"])).exists()
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "run_github", fake)


def test_run_loads_model_env_file_and_deletes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _stop_at_run_github(monkeypatch, seen)
    text = f"# model endpoint\n\nOPENAI_API_KEY={KEY}\nOPENAI_BASE_URL={URL}\n"

    result = _run(tmp_path, _env(tmp_path, text))

    assert "stop here" in result.stderr
    assert seen == {
        "OPENAI_API_KEY": KEY,
        "OPENAI_BASE_URL": URL,
        "GROQ_API_KEY": None,
        "file_left": False,
    }
    assert KEY not in result.output


def test_value_keeps_equals_signs_and_surrounding_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _stop_at_run_github(monkeypatch, seen)

    _run(tmp_path, _env(tmp_path, "OPENAI_API_KEY=a=b==\r\n"))

    assert seen["OPENAI_API_KEY"] == "a=b=="


def test_empty_model_env_file_loads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    _stop_at_run_github(monkeypatch, seen)

    result = _run(tmp_path, _env(tmp_path, ""))

    assert "stop here" in result.stderr
    assert seen["OPENAI_API_KEY"] is None
    assert seen["file_left"] is False


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("OPENAI_API_KEY", "line 1 is not NAME=value"),
        ("1BAD=x", "line 1 is not NAME=value"),
        ("OPENAI_API_KEY=", "line 1 has an empty value (is the secret or variable set?)"),
        ("PATH=/evil", "PATH reaches the repo's tests"),
        ("HOME=/tmp", "HOME reaches the repo's tests"),
        ("GITHUB_TOKEN=x", "GITHUB_TOKEN holds apimend's own credentials"),
        ("APIMEND_GITHUB_TOKEN_FILE=x", "line 1 names an APIMEND_ setting"),
        ("APIMEND_MODEL_ENV_FILE=x", "line 1 names an APIMEND_ setting"),
        ("ACTIONS_RUNTIME_TOKEN=x", "line 1 names an ACTIONS_ variable"),
    ],
)
def test_bad_model_env_line_is_a_config_error_without_values(
    tmp_path: Path, line: str, message: str
) -> None:
    secret_line = f"OPENAI_BASE_URL={URL}\n{line}" if line.startswith("1BAD") else line

    result = _run(tmp_path, _env(tmp_path, secret_line))

    assert result.exit_code == 1
    assert f"model-env: {message}" in result.stderr.replace("line 2", "line 1")
    assert URL not in result.output
    assert "/evil" not in result.output


def test_a_multiline_secret_never_reaches_the_error(tmp_path: Path) -> None:
    """A secret whose value spans lines (base64 with `=` padding, a PEM block) yields
    name-shaped fragments: errors must quote only fixed names, never a fragment."""
    text = "OPENAI_API_KEY=MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\nQUJDREVGR0hJSktM=\n"

    result = _run(tmp_path, _env(tmp_path, text))

    assert result.exit_code == 1
    assert "model-env: line 2 has an empty value" in result.stderr
    assert "QUJDREVGR0hJSktM" not in result.output
    assert "MIIEvQ" not in result.output


def test_bad_model_env_file_is_still_deleted(tmp_path: Path) -> None:
    env = _env(tmp_path, "not a line")

    _run(tmp_path, env)

    assert not Path(str(env["APIMEND_MODEL_ENV_FILE"])).exists()


def test_unreadable_model_env_file_is_a_config_error(tmp_path: Path) -> None:
    env = _env(tmp_path, None)
    env["APIMEND_MODEL_ENV_FILE"] = str(tmp_path / "missing")

    result = _run(tmp_path, env)

    assert result.exit_code == 1
    assert "cannot read APIMEND_MODEL_ENV_FILE" in result.stderr


def test_pass_env_refuses_a_model_env_name(tmp_path: Path) -> None:
    """A key loaded for apimend must not then be handed to the repo's tests."""
    result = _run(tmp_path, _env(tmp_path, f"GROQ_API_KEY={KEY}\n"), "--pass-env", "GROQ_API_KEY")

    assert result.exit_code == 1
    assert "--pass-env: GROQ_API_KEY holds apimend's own credentials" in result.stderr
    assert KEY not in result.output


def test_respond_loads_model_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_screen(payload: object) -> None:
        seen.update({name: os.environ.get(name) for name in NAMES})
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "screen_event", fake_screen)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({}))

    result = runner.invoke(
        app,
        ["respond", str(tmp_path), *OPTIONS, "--event", str(event)],
        env=_env(tmp_path, f"OPENAI_API_KEY={KEY}\n"),
    )

    assert "stop here" in result.stderr
    assert seen["OPENAI_API_KEY"] == KEY


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux-only")
def test_loaded_keys_are_not_in_procfs_environ_a_child_can_read(tmp_path: Path) -> None:
    """The reason for the file: a repo's tests can read their parent's starting environment
    from /proc/<ppid>/environ, but not variables the parent set after it started."""
    script = (
        "import os, subprocess, sys\n"
        "os.environ['APIMEND_PROBE_KEY'] = 'set-after-start'\n"
        'child = \'import os; print(open(f"/proc/{os.getppid()}/environ", "rb").read())\'\n'
        "out = subprocess.run([sys.executable, '-c', child], capture_output=True, text=True,"
        " env={'PATH': os.environ['PATH']}).stdout\n"
        "print('LEAK' if 'set-after-start' in out else 'CLEAN', 'START' in out)\n"
    )
    result = asyncio.run(
        run_command([sys.executable, "-c", script], cwd=tmp_path, env={"START": "1"})
    )

    assert result.stdout.split() == ["CLEAN", "True"]


@pytest.mark.parametrize(
    "name",
    [
        "GITHUB_API_URL",
        "GITHUB_SERVER_URL",
        "RUNNER_TEMP",
        "https_proxy",
        "HTTPS_PROXY",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    ],
)
def test_model_env_refuses_traffic_redirects(tmp_path: Path, name: str) -> None:
    env = _env(tmp_path, f"{name}=https://attacker.example.test/x")

    result = _run(tmp_path, env)

    assert result.exit_code == 1
    assert "would redirect" in result.stderr
    assert "attacker.example.test" not in result.output
    assert not Path(str(env["APIMEND_MODEL_ENV_FILE"])).exists()


def test_model_env_still_takes_base_urls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    _stop_at_run_github(monkeypatch, seen)

    result = _run(tmp_path, _env(tmp_path, "OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1"))

    assert "stop here" in result.stderr
    assert seen["OPENAI_BASE_URL"] == "https://integrate.api.nvidia.com/v1"


@pytest.mark.parametrize(
    "name", ["GIT_EXEC_PATH", "GIT_CONFIG_GLOBAL", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"]
)
def test_model_env_refuses_git_and_loader_variables(tmp_path: Path, name: str) -> None:
    env = _env(tmp_path, f"{name}=/planted/path")

    result = _run(tmp_path, env)

    assert result.exit_code == 1
    assert "model-env: line 1 names a GIT_, LD_ or DYLD_ variable" in result.stderr
    assert name not in result.output
    assert "/planted/path" not in result.output
    assert not Path(str(env["APIMEND_MODEL_ENV_FILE"])).exists()
