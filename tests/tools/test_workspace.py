"""The agents' only write path into a consumer repo."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.errors import ToolError
from apimend.tools import workspace
from apimend.tools.workspace import Workspace, map_line

SOURCE = "import httpx\n\n\ndef pay():\n    return httpx.post('u', json={'a': 1})\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "app.py").write_text(SOURCE, encoding="utf-8")
    (tmp_path / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    return tmp_path


def test_replace_edits_unique_text_and_refreshes_reads(repo: Path) -> None:
    ws = Workspace(repo)
    assert "'a': 1" in ws.files.source("app.py")

    result = ws.replace("app.py", "json={'a': 1})", "json={'a': 1, 'reason': 'x'},\n    )")

    assert (result.path, result.first_line, result.last_line) == ("app.py", 5, 6)
    assert "'reason': 'x'" in (repo / "app.py").read_text(encoding="utf-8")
    assert "'reason': 'x'" in ws.files.source("app.py")
    assert ws.edits == 1


def test_replace_keeps_crlf_newlines(tmp_path: Path) -> None:
    (tmp_path / "w.py").write_bytes(b"a = 1\r\nb = 2\r\n")

    Workspace(tmp_path).replace("w.py", "b = 2", "b = 3\nc = 4")

    assert (tmp_path / "w.py").read_bytes() == b"a = 1\r\nb = 3\r\nc = 4\r\n"


def test_replace_refuses_ambiguous_old_text(repo: Path) -> None:
    with pytest.raises(ToolError, match="found 2 times; include more surrounding lines"):
        Workspace(repo).replace("dup.py", "x = 1", "x = 2")


def test_replace_refuses_missing_or_empty_old_text(repo: Path) -> None:
    ws = Workspace(repo)
    with pytest.raises(ToolError, match="found 0 times"):
        ws.replace("app.py", "nope", "x")
    with pytest.raises(ToolError, match="empty"):
        ws.replace("app.py", "", "x")


def test_replace_refuses_unparseable_result(repo: Path) -> None:
    with pytest.raises(ToolError, match="unparseable"):
        Workspace(repo).replace("app.py", "def pay():", "def pay(:")

    assert (repo / "app.py").read_text(encoding="utf-8") == SOURCE


@pytest.mark.parametrize("path", ["../x.py", "/etc/passwd", ".venv/lib/x.py", "notes.txt"])
def test_replace_refuses_unknown_or_traversal_path(repo: Path, path: str) -> None:
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "notes.txt").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(ToolError, match="unknown file"):
        Workspace(repo).replace(path, "x = 1", "x = 2")


def test_replace_refuses_secret_named_file(repo: Path) -> None:
    (repo / "settings_secret.py").write_text("KEY = 'k'\n", encoding="utf-8")

    with pytest.raises(ToolError, match="secret"):
        Workspace(repo).replace("settings_secret.py", "KEY = 'k'", "KEY = 'j'")


def test_replace_refuses_oversized_new_text(repo: Path) -> None:
    with pytest.raises(ToolError, match="too long"):
        Workspace(repo).replace("app.py", "import httpx", "#" * 20_001)


def test_edit_budget_is_enforced(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "MAX_EDITS", 2)
    ws = Workspace(repo)
    ws.replace("app.py", "import httpx", "import httpx  # 1")
    ws.replace("app.py", "import httpx  # 1", "import httpx  # 2")

    with pytest.raises(ToolError, match="edit limit"):
        ws.replace("app.py", "import httpx  # 2", "import httpx  # 3")


def test_map_line_follows_inserted_lines() -> None:
    before = "a\nb\nc\n"
    after = "a\nnew1\nnew2\nb\nc\n"

    assert [map_line(before, after, n) for n in (1, 2, 3)] == [1, 4, 5]


def test_map_line_inside_replaced_block_maps_to_block_start() -> None:
    before = "a\nb\nc\nd\n"
    after = "a\nB1\nB2\nB3\nd\n"

    assert map_line(before, after, 3) == 2
    assert map_line(before, after, 4) == 5


def test_map_line_deleted_line_maps_to_next_surviving_line() -> None:
    assert map_line("a\nb\nc\n", "a\nc\n", 2) == 2
