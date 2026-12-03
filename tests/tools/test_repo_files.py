from __future__ import annotations

from pathlib import Path

import pytest

from apimend.errors import ToolError
from apimend.tools.repo_files import (
    MAX_LINE_CHARS,
    MAX_READ_CHARS,
    MAX_READ_LINES,
    Mention,
    RepoFiles,
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text(
        "".join(f"line {n}\n" for n in range(1, 301)), encoding="utf-8"
    )
    (tmp_path / "b.py").write_text('x = "a.b("\ny = "aXb("\nz = 1\n', encoding="utf-8")
    (tmp_path / "link.py").symlink_to(tmp_path / "b.py")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "a.py").write_text("secret = 1\n", encoding="utf-8")
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    (tmp_path / ".venv" / "lib" / "a.py").write_text("v = 1\n", encoding="utf-8")
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe not utf-8")
    return tmp_path


def test_files_lists_only_scannable_sources(repo: Path) -> None:
    assert RepoFiles(repo).files() == ["b.py", "pkg/a.py"]


def test_read_returns_numbered_lines(repo: Path) -> None:
    assert RepoFiles(repo).read("b.py", 2, 3) == '    2| y = "aXb("\n    3| z = 1'


def test_read_caps_lines(repo: Path) -> None:
    text = RepoFiles(repo).read("pkg/a.py", 1, 300)

    assert len(text.splitlines()) == MAX_READ_LINES
    assert text.splitlines()[-1] == f"  {MAX_READ_LINES}| line {MAX_READ_LINES}"


def test_read_clamps_range_to_the_file(repo: Path) -> None:
    files = RepoFiles(repo)
    assert files.read("b.py", 0, 99) == files.read("b.py", 1, 3)
    assert files.read("b.py", 10, 20) == ""


@pytest.mark.parametrize(
    "path", ["../x.py", "/etc/passwd", ".venv/lib/a.py", "link.py", ".hidden/a.py", "missing.py"]
)
def test_unknown_paths_are_refused(repo: Path, path: str) -> None:
    files = RepoFiles(repo)
    with pytest.raises(ToolError, match="unknown file"):
        files.read(path, 1, 5)
    with pytest.raises(ToolError, match="unknown file"):
        files.source(path)
    with pytest.raises(ToolError, match="unknown file"):
        files.line_count(path)


def test_source_and_line_count(repo: Path) -> None:
    files = RepoFiles(repo)
    assert files.source("b.py").startswith('x = "a.b("')
    assert files.line_count("b.py") == 3


def test_search_is_literal_and_limited(repo: Path) -> None:
    files = RepoFiles(repo)

    assert files.search("a.b(") == [Mention(file="b.py", line=1, text='x = "a.b("')]
    assert len(files.search("line", limit=5)) == 5


def test_search_truncates_long_lines(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = '" + "q" * 1000 + "'\n", encoding="utf-8")

    [mention] = RepoFiles(tmp_path).search("qq")

    assert len(mention.text) <= 300


@pytest.mark.parametrize("needle", ["", "a", "x" * 201])
def test_search_rejects_bad_needles(repo: Path, needle: str) -> None:
    with pytest.raises(ToolError):
        RepoFiles(repo).search(needle)


def test_line_numbers_follow_newlines_only(tmp_path: Path) -> None:
    """Form feeds and Unicode line separators must not shift line numbers away from
    the parser's (which counts `\\n` only)."""
    (tmp_path / "a.py").write_text(
        "x = 1\x0c\ny = '\N{LINE SEPARATOR}'\r\nz = 2\n", encoding="utf-8"
    )
    files = RepoFiles(tmp_path)

    assert files.line_count("a.py") == 3
    assert files.search("z = 2") == [Mention(file="a.py", line=3, text="z = 2")]
    assert files.source("a.py") == "x = 1\x0c\ny = '\N{LINE SEPARATOR}'\nz = 2\n"


def test_read_truncates_long_lines_and_caps_output(tmp_path: Path) -> None:
    """A hostile repo must not blow up one model request (budget is checked per request)."""
    (tmp_path / "min.py").write_text(("x = '" + "q" * 10_000 + "'\n") * 150, encoding="utf-8")

    text = RepoFiles(tmp_path).read("min.py", 1, 150)

    assert all(len(line) <= MAX_LINE_CHARS + 10 for line in text.splitlines())
    assert len(text) <= MAX_READ_CHARS
