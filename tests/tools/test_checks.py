from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.tools.checks import (
    find_python,
    pythonpath_for,
    run_lint,
    run_tests,
    run_typecheck,
)

PY = Path(sys.executable)


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text), encoding="utf-8")
    return root


def test_find_python_prefers_explicit_then_venv(tmp_path: Path) -> None:
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")

    assert find_python(tmp_path) == venv_python
    assert find_python(tmp_path, PY) == PY


def test_find_python_without_venv_raises(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="pass --python"):
        find_python(tmp_path)


def test_find_python_rejects_missing_explicit_interpreter(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="not found"):
        find_python(tmp_path, tmp_path / "nope" / "python")


def test_pythonpath_puts_extra_then_repo_then_src_first(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    extra = tmp_path / "plugin"

    assert pythonpath_for(tmp_path, [extra]) == os.pathsep.join(
        [str(extra), str(tmp_path), str(tmp_path / "src")]
    )
    assert pythonpath_for(tmp_path / "src") == str(tmp_path / "src")


def test_run_tests_passing_suite(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"test_ok.py": "def test_a(): pass\ndef test_b(): pass\n"})

    result = asyncio.run(run_tests(PY, repo))

    assert (result.name, result.status, result.summary) == ("tests", "passed", "2 passed")


def test_run_tests_failing_suite(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"test_x.py": "def test_good(): pass\ndef test_bad(): assert 1 == 2\n"})

    result = asyncio.run(run_tests(PY, repo))

    assert result.status == "failed"
    assert result.summary == "1 failed, 1 passed"
    assert any(d.startswith("FAILED test_x.py::test_bad") for d in result.details)


def test_run_tests_no_tests_collected_fails(tmp_path: Path) -> None:
    result = asyncio.run(run_tests(PY, tmp_path))

    assert (result.status, result.summary) == ("failed", "no tests collected")


def test_run_tests_timeout_is_an_error_result(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"test_slow.py": "import time\ndef test_s(): time.sleep(30)\n"})

    result = asyncio.run(run_tests(PY, repo, timeout=2))

    assert result.status == "error"
    assert "timed out" in result.summary


def test_run_tests_imports_code_from_repo_dir_first(tmp_path: Path) -> None:
    repo = _write(
        tmp_path / "repo",
        {
            "src/pkg/__init__.py": 'MARK = "repo"\n',
            "tests/test_mark.py": 'import pkg\ndef test_m(): assert pkg.MARK == "repo"\n',
        },
    )
    decoy = _write(tmp_path / "decoy", {"pkg/__init__.py": 'MARK = "decoy"\n'})

    result = asyncio.run(run_tests(PY, repo, env={"PYTHONPATH": str(decoy)}))

    assert result.status == "passed", result.details


def test_run_tests_passes_extra_args_and_env(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "test_env.py": "import os\ndef test_e(): assert os.environ['FLAG'] == '1'\n"
            "def test_other(): pass\n"
        },
    )

    result = asyncio.run(run_tests(PY, repo, extra_args=["-k", "not other"], env={"FLAG": "1"}))

    assert (result.status, result.summary) == ("passed", "1 passed, 1 deselected")


def test_run_tests_leaves_no_cache_or_bytecode(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"mod.py": "X = 1\n", "test_m.py": "import mod\ndef test(): pass\n"})

    asyncio.run(run_tests(PY, repo))

    assert not (repo / ".pytest_cache").exists()
    assert not (repo / "__pycache__").exists()


def test_lint_skipped_when_not_configured(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"app.py": "import os\n"})

    result = asyncio.run(run_lint(PY, repo, ["app.py"]))

    assert (result.name, result.status, result.summary) == (
        "lint",
        "skipped",
        "ruff not configured",
    )


def test_lint_fails_on_unused_import_when_configured(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"pyproject.toml": "[tool.ruff]\n", "app.py": "import os\n"})

    result = asyncio.run(run_lint(PY, repo, ["app.py"]))

    assert result.status == "failed"
    assert any("F401" in d for d in result.details)


def test_lint_passes_clean_files(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"ruff.toml": "", "app.py": "X = 1\n"})

    result = asyncio.run(run_lint(PY, repo, ["app.py"]))

    assert result.status == "passed"


def test_lint_with_no_python_files_is_skipped(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"ruff.toml": ""})

    result = asyncio.run(run_lint(PY, repo, []))

    assert result.status == "skipped"


def test_typecheck_skipped_when_not_configured(tmp_path: Path) -> None:
    result = asyncio.run(run_typecheck(PY, tmp_path, ["app.py"]))

    assert (result.name, result.status, result.summary) == (
        "types",
        "skipped",
        "no type checker configured",
    )


def test_typecheck_skipped_when_checker_not_installed(tmp_path: Path) -> None:
    repo = _write(tmp_path, {"mypy.ini": "[mypy]\n", "app.py": "X = 1\n"})

    result = asyncio.run(run_typecheck(PY, repo, ["app.py"]))

    assert (result.status, result.summary) == (
        "skipped",
        "mypy not installed in the repo's environment",
    )


def test_find_python_makes_a_relative_interpreter_absolute_without_resolving_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(PY)
    monkeypatch.chdir(tmp_path)

    found = find_python(tmp_path / "repo", Path("venv/bin/python"))

    assert found == venv_bin / "python"
    assert found.is_absolute()
