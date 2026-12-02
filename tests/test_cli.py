from __future__ import annotations

import re
from importlib.metadata import version
from pathlib import Path

import pytest
from typer.testing import CliRunner

from apimend.cli import app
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
