"""Read-only repo tools shared by the agents that look at code, and the helpers that
keep repo and model text in its place (CLAUDE.md hard rule 3: agents reach the repo
only through `tools/`)."""

from __future__ import annotations

import unicodedata
from typing import Any, Protocol

from pydantic_ai import ModelRetry, RunContext, Tool

from apimend.errors import ToolError
from apimend.tools.repo_files import RepoFiles

MAX_LISTED_FILES = 2000
MAX_MANIFEST_CHARS = 1000


class RepoDeps(Protocol):
    @property
    def files(self) -> RepoFiles: ...


def list_files(ctx: RunContext[RepoDeps]) -> list[str]:
    """All Python files in the repository, as relative paths."""
    return ctx.deps.files.files()[:MAX_LISTED_FILES]


def read_file(ctx: RunContext[RepoDeps], path: str, start_line: int, end_line: int) -> str:
    """Lines `start_line`..`end_line` (1-based, inclusive, at most 200) of a file from
    `list_files`, each prefixed with its line number."""
    try:
        return ctx.deps.files.read(path, start_line, end_line)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None


def search_code(ctx: RunContext[RepoDeps], text: str) -> list[str]:
    """Lines containing `text` (literal and case-sensitive, 2-200 characters), as
    `file:line: code`; at most 50 results."""
    try:
        return [f"{m.file}:{m.line}: {m.text}" for m in ctx.deps.files.search(text)]
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None


READ_TOOLS: list[Tool[Any]] = [
    Tool(list_files, takes_ctx=True),
    Tool(read_file, takes_ctx=True),
    Tool(search_code, takes_ctx=True),
]


def sanitize(text: str, limit: int) -> str:
    """Model text made safe to store and print: control, format and separator
    characters (terminal escapes, bidi overrides, newlines) become spaces, whitespace
    runs collapse, and the result is cut to `limit` characters."""
    cleaned = "".join(
        " "
        if unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        else ch
        for ch in text
    )
    collapsed = " ".join(cleaned.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


def repo_data(text: str) -> str:
    """Repo text for a prompt: it must not be able to close the data block."""
    return text.replace("</repo-data", "<\\/repo-data")


def manifest_data(text: str, limit: int) -> str:
    """Registry or Planner text for a prompt: sanitized, cut to `limit`, and unable to
    close the `<manifest-data>` block (or the `<repo-data>` one)."""
    return repo_data(sanitize(text, limit)).replace("</manifest-data", "<\\/manifest-data")
