from __future__ import annotations

from importlib.metadata import version
from pathlib import Path

import pytest
from typer.testing import CliRunner

from apimend.cli import app

runner = CliRunner()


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
def test_stub_commands_reject_a_missing_repo_path(command: str, tmp_path: Path) -> None:
    result = runner.invoke(app, [command, str(tmp_path / "nope")])

    assert result.exit_code == 2
    assert "does not exist" in result.stderr


def test_unknown_log_level_is_a_user_error_not_a_traceback(tmp_path: Path) -> None:
    result = runner.invoke(app, ["--log-level", "verbose", "scan", str(tmp_path)])

    assert result.exit_code == 1
    assert "unknown log level 'verbose'" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)
