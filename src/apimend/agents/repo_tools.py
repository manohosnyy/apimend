"""Read-only repo tools shared by the agents that look at code, and the helpers that
keep repo and model text in its place (CLAUDE.md hard rule 3: agents reach the repo
only through `tools/`)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Protocol

from pydantic_ai import ModelRetry, RunContext, Tool

from apimend.errors import ToolError
from apimend.tools.repo_files import RepoFiles

MAX_LISTED_FILES = 2000
MAX_MANIFEST_CHARS = 1000
MAX_TRANSFORM_CHARS = 4000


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


# Whitespace plus the invisible format characters (soft hyphen, zero-width and bidi
# marks, word joiner, BOM) that may sit between the `<`, the `/` and the tag name.
_GAP = "[\\s\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff]*"
_CLOSE_TAG = re.compile(
    rf"(?i)[<\uff1c\ufe64]{_GAP}[/\uff0f\u2044]{_GAP}(?=(?:manifest|repo)-data)"
)


def _escape_close_tags(text: str) -> str:
    """Every case, spacing and look-alike-character variant of a data block's close tag
    becomes the inert `<\\/` form; the rest of the text is untouched."""
    return _CLOSE_TAG.sub(r"<\\/", text)


def repo_data(text: str) -> str:
    """Repo text for a prompt: it must not be able to close the data block. The text
    otherwise stays byte-identical, because the Fixer quotes it back into edits."""
    return _escape_close_tags(text)


def manifest_data(text: str, limit: int) -> str:
    """Registry or Planner text for a prompt: sanitized, cut to `limit`, and unable to
    close the `<manifest-data>` block (or the `<repo-data>` one)."""
    return _escape_close_tags(sanitize(unicodedata.normalize("NFKC", text), limit))
