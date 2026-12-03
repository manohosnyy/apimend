"""The agents' only write path into a consumer repo."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.errors import ToolError
from apimend.tools import workspace
from apimend.tools.workspace import Workspace, map_block, map_line, relocate_call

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


def test_map_block_spans_the_whole_replacement() -> None:
    before = "a\nb\nc\nd\n"
    after = "a\nB1\nB2\nB3\nd\n"

    assert map_block(before, after, 3) == (2, 4)
    assert map_block(before, after, 1) == (1, 1)
    assert map_block(before, after, 4) == (5, 5)
    assert map_block("a\nb\nc\n", "a\nc\n", 2) == (2, 2)


RELOCATE_BEFORE = """\
def refund(client, charge_id: str, amount_cents: int | None = None) -> dict:
    return client.post("/v1/refunds", json=build_refund(charge_id, amount_cents))
"""
RELOCATE_AFTER = """\
def refund(
    client,
    charge_id: str,
    amount_cents: int | None = None,
    reason: str = "requested_by_customer",
) -> dict:
    return client.post("/v1/refunds", json=build_refund(charge_id, amount_cents, reason))
"""


def test_relocate_call_finds_its_call_when_the_enclosing_def_is_reflowed() -> None:
    """Found on the refund-wrapper eval: the edit replaced the def and the call lines
    as one block, whose first line (the def) holds no call."""
    assert relocate_call(RELOCATE_BEFORE, RELOCATE_AFTER, 2, 12) == (7, 12)


def test_relocate_call_prefers_the_same_function_over_another_call_in_the_block() -> None:
    before = "x = 1\nr = client.post(url)\n"
    after = "log(1)\nr = client.post(url, json=b)\n"

    assert relocate_call(before, after, 2, 5) == (2, 5)


def test_relocate_call_is_none_when_the_call_is_gone() -> None:
    before = "def f():\n    return client.post(url)\n"
    after = "def f():\n    return None\n"

    assert relocate_call(before, after, 2, 12) is None


def test_relocate_call_follows_an_unchanged_line() -> None:
    before = "r = client.post(url)\n"
    after = "# note\nr = client.post(url)\n"

    assert relocate_call(before, after, 1, 5) == (2, 5)
