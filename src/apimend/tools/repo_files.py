"""Read-only access to a consumer repo's Python sources, for agents.

Agents reach the repo only through this tool (CLAUDE.md hard rule 3). It serves exactly
the files `code_search` scans: no symlinks, hidden or virtualenv dirs, oversized or
undecodable files. Any other path, including `..` and absolute paths, is refused.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.tools.code_search import iter_python_sources

MAX_READ_LINES = 200
MAX_LINE_CHARS = 300
MAX_READ_CHARS = 40_000  # one read_file answer; budgets are only checked per request
MIN_NEEDLE_CHARS = 2
MAX_NEEDLE_CHARS = 200


class Mention(BaseModel):
    """One line containing a searched-for text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str
    line: int  # 1-based
    text: str  # the stripped line, at most MAX_LINE_CHARS


class RepoFiles:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._sources: dict[str, list[str]] | None = None

    def _all(self) -> dict[str, list[str]]:
        if self._sources is None:
            self._sources = {rel: _split(text) for rel, text in iter_python_sources(self._root)}
        return self._sources

    def _lines(self, path: str) -> list[str]:
        lines = self._all().get(path)
        if lines is None:
            raise ToolError(f"unknown file: {path!r} (use a path from the file list)")
        return lines

    def refresh(self, path: str) -> None:
        """Re-read one file after it was edited (it must be one `files()` lists)."""
        sources = self._all()
        self._lines(path)
        try:
            text = (self._root / path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ToolError(f"cannot re-read {path}") from exc
        sources[path] = _split(text)

    def files(self) -> list[str]:
        """Relative POSIX paths of every readable Python source, sorted."""
        return sorted(self._all())

    def source(self, path: str) -> str:
        return "\n".join(self._lines(path)) + "\n"

    def line_count(self, path: str) -> int:
        return len(self._lines(path))

    def read(self, path: str, start: int, end: int) -> str:
        """Lines `start..end` (1-based, inclusive, at most MAX_READ_LINES), numbered;
        each line cut to MAX_LINE_CHARS and the whole to MAX_READ_CHARS, so a hostile
        file (one huge minified line) can't inflate a model request."""
        lines = self._lines(path)
        first = max(start, 1)
        last = min(end, len(lines), first + MAX_READ_LINES - 1)
        out: list[str] = []
        size = 0
        for n in range(first, last + 1):
            text = lines[n - 1]
            if len(text) > MAX_LINE_CHARS:
                text = text[:MAX_LINE_CHARS] + "…"
            numbered = f"{n:>5}| {text}"
            size += len(numbered) + 1
            if size > MAX_READ_CHARS:
                break
            out.append(numbered)
        return "\n".join(out)

    def search(self, needle: str, limit: int = 50) -> list[Mention]:
        """Lines containing `needle` (literal, case-sensitive), in file order."""
        if not MIN_NEEDLE_CHARS <= len(needle) <= MAX_NEEDLE_CHARS:
            raise ToolError(f"search text must be {MIN_NEEDLE_CHARS}-{MAX_NEEDLE_CHARS} characters")
        found: list[Mention] = []
        for path in self.files():
            for number, text in enumerate(self._all()[path], start=1):
                if needle in text:
                    found.append(
                        Mention(file=path, line=number, text=text.strip()[:MAX_LINE_CHARS])
                    )
                    if len(found) >= limit:
                        return found
        return found


def _split(text: str) -> list[str]:
    """Lines as the parser numbers them: split on `\n` only (`str.splitlines` also
    splits on form feeds and Unicode separators), dropping a trailing `\r`."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]
