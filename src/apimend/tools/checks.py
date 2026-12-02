"""Run the consumer repo's own checks: pytest, ruff and its type checker.

Checks run with the repo's own interpreter (its `.venv`, or `--python`), never
apimend's, so the repo's dependencies and plugins are the ones it was written for.
The worktree's code is put first on `PYTHONPATH`, ahead of any editable install of
the original checkout, so the fixed code is what gets tested.
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from apimend.errors import SandboxError, ToolError
from apimend.models import CheckName, CheckResult
from apimend.tools.sandbox import CommandResult, run_command

TEST_TIMEOUT = 600.0
TOOL_TIMEOUT = 300.0
_MAX_DETAILS = 20
_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|deselected|xfailed|xpassed)")


def find_python(repo: Path, explicit: Path | None = None) -> Path:
    """The interpreter to run `repo`'s checks with: `explicit`, else `repo/.venv`."""
    if explicit is not None:
        if not explicit.exists():
            raise ToolError(f"python interpreter not found: {explicit}")
        # Absolute (checks run with the worktree as cwd) but not resolved: a venv's
        # `python` is a symlink, and resolving it would escape the virtualenv.
        return explicit.absolute()
    for candidate in (repo / ".venv" / "bin" / "python", repo / ".venv" / "Scripts" / "python.exe"):
        if candidate.exists():
            return candidate.absolute()
    raise ToolError(f"no virtualenv found at {repo / '.venv'}; pass --python")


def pythonpath_for(repo_dir: Path, extra: Sequence[Path] = ()) -> str:
    entries = [*extra, repo_dir]
    if (repo_dir / "src").is_dir():
        entries.append(repo_dir / "src")
    return os.pathsep.join(str(p) for p in entries)


def _summary(stdout: str) -> str:
    for line in reversed(stdout.splitlines()):
        counts = _COUNT.findall(line)
        if counts:
            return ", ".join(f"{n} {word}" for n, word in counts)
    return ""


def _failure_lines(stdout: str) -> list[str]:
    lines = [ln for ln in stdout.splitlines() if ln.startswith(("FAILED ", "ERROR "))]
    return lines[:_MAX_DETAILS]


async def run_tests(
    python: Path,
    repo_dir: Path,
    *,
    extra_pythonpath: Sequence[Path] = (),
    extra_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    timeout: float = TEST_TIMEOUT,
) -> CheckResult:
    """Run the repo's pytest suite and summarize it as the `tests` check."""
    child_env = dict(env or {})
    path = pythonpath_for(repo_dir, extra_pythonpath)
    if caller_path := child_env.get("PYTHONPATH"):
        path = os.pathsep.join([path, caller_path])
    child_env.update(PYTHONPATH=path, PYTHONDONTWRITEBYTECODE="1")
    argv = [str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", *extra_args]
    try:
        result = await run_command(argv, cwd=repo_dir, timeout=timeout, env=child_env)
    except SandboxError as exc:
        summary = f"timed out after {timeout:.0f}s" if "timed out" in str(exc) else str(exc)
        return CheckResult(name="tests", status="error", summary=summary)
    summary = _summary(result.stdout)
    details = _failure_lines(result.stdout)
    if result.returncode == 0:
        return CheckResult(name="tests", status="passed", summary=summary)
    if result.returncode == 1:
        return CheckResult(name="tests", status="failed", summary=summary, details=details)
    if result.returncode == 5:
        return CheckResult(name="tests", status="failed", summary="no tests collected")
    tail = (result.stderr or result.stdout).strip().splitlines()[-_MAX_DETAILS:]
    return CheckResult(
        name="tests",
        status="error",
        summary=f"pytest exited with code {result.returncode}",
        details=details or tail,
    )


def _pyproject(repo_dir: Path) -> dict[str, Any]:
    path = repo_dir / "pyproject.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ToolError(f"cannot read {path}: {exc}") from exc


def _tool_configured(repo_dir: Path, tool: str, files: Sequence[str]) -> bool:
    tools: object = _pyproject(repo_dir).get("tool", {})
    if isinstance(tools, dict) and tool in tools:
        return True
    return any((repo_dir / name).is_file() for name in files)


def _mypy_in_setup_cfg(repo_dir: Path) -> bool:
    path = repo_dir / "setup.cfg"
    return path.is_file() and "[mypy]" in path.read_text(encoding="utf-8", errors="replace")


async def _run_module(
    name: CheckName, python: Path, repo_dir: Path, module: str, args: Sequence[str]
) -> CheckResult:
    try:
        result: CommandResult = await run_command(
            [str(python), "-m", module, *args],
            cwd=repo_dir,
            timeout=TOOL_TIMEOUT,
            env={"PYTHONDONTWRITEBYTECODE": "1"},
        )
    except SandboxError as exc:
        return CheckResult(name=name, status="error", summary=str(exc))
    if result.returncode != 0 and f"No module named {module}" in result.stderr:
        return CheckResult(
            name=name, status="skipped", summary=f"{module} not installed in the repo's environment"
        )
    output = (result.stdout + result.stderr).strip().splitlines()
    if result.returncode == 0:
        return CheckResult(name=name, status="passed", summary=f"{module} passed")
    return CheckResult(
        name=name,
        status="failed",
        summary=f"{module} reported problems",
        details=output[:_MAX_DETAILS],
    )


def _python_files(files: Sequence[str]) -> list[str]:
    return [f for f in files if f.endswith(".py")]


async def run_lint(python: Path, repo_dir: Path, files: Sequence[str]) -> CheckResult:
    """`ruff check` on the changed files, if the repo configures ruff."""
    if not _tool_configured(repo_dir, "ruff", ("ruff.toml", ".ruff.toml")):
        return CheckResult(name="lint", status="skipped", summary="ruff not configured")
    targets = _python_files(files)
    if not targets:
        return CheckResult(name="lint", status="skipped", summary="no Python files changed")
    return await _run_module(
        "lint", python, repo_dir, "ruff", ["check", "--no-cache", "--", *targets]
    )


async def run_typecheck(python: Path, repo_dir: Path, files: Sequence[str]) -> CheckResult:
    """mypy or pyright on the changed files, whichever the repo configures."""
    targets = _python_files(files)
    if _tool_configured(repo_dir, "mypy", ("mypy.ini", ".mypy.ini")) or _mypy_in_setup_cfg(
        repo_dir
    ):
        module, args = "mypy", ["--", *targets]
    elif _tool_configured(repo_dir, "pyright", ("pyrightconfig.json",)):
        module, args = "pyright", targets
    else:
        return CheckResult(name="types", status="skipped", summary="no type checker configured")
    if not targets:
        return CheckResult(name="types", status="skipped", summary="no Python files changed")
    return await _run_module("types", python, repo_dir, module, args)
