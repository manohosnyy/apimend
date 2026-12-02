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
    return " ".join(re.sub(r"\x1b\[[0-9;]*m|[│╭╮╰╯─]", " ", text).split())


def test_version_flag_prints_the_installed_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout == f"apimend {version('apimend')}\n"


def test_version_is_exposed_on_the_package() -> None:
    import apimend

    assert apimend.__version__ == version("apimend")


@pytest.mark.parametrize(("command", "slice_id"), [("scan", "S1"), ("fix", "S2")])
def test_stub_commands_fail_loudly_and_name_their_slice(
    command: str, slice_id: str, tmp_path: Path
) -> None:
    result = runner.invoke(app, [command, str(tmp_path)])

    assert result.exit_code == 1
    assert f"`{command}` is not implemented yet (planned for slice {slice_id})." in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("command", ["scan", "fix"])
@pytest.mark.parametrize(
    "missing",
    [
        # Path lengths decide where Typer's 80-column error panel wraps; the second one
        # is the shape pytest's tmp_path has on GitHub's ubuntu runners.
        "/nonexistent/nope",
        "/tmp/pytest-of-runner/pytest-0/test_stub_commands_reject_a_mi0/nope",  # noqa: S108
    ],
)
def test_stub_commands_reject_a_missing_repo_path(command: str, missing: str) -> None:
    result = runner.invoke(app, [command, missing])

    assert result.exit_code == 2
    assert "does not exist" in _plain(result.stderr)


def test_logging_still_works_after_a_cli_invocation(capsys: pytest.CaptureFixture[str]) -> None:
    runner.invoke(app, ["--log-level", "info", "--version"])
    runner.invoke(app, ["--log-level", "info", "scan", "."])

    get_logger("apimend.test").warning("after.cli")

    assert "after.cli" in capsys.readouterr().err


def test_unknown_log_level_is_a_user_error_not_a_traceback(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--log-level", "verbose", "scan", str(tmp_path)])

    assert result.exit_code == 1
    assert "unknown log level 'verbose'" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)
