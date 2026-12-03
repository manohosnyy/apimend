"""The agents' only write path into a consumer repo (CLAUDE.md hard rule 3).

`Workspace.replace` swaps one exact, unique piece of text in a Python source the
read side (`RepoFiles`) serves, and refuses anything else: other files, secret-named
files, ambiguous or missing text, results that don't parse, oversized text, and more
than `MAX_EDITS` edits per run. Refusals are `ToolError`s whose messages are safe to
show a model, so it can correct itself.
"""

from __future__ import annotations

import ast
from difflib import SequenceMatcher
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from ast_grep_py import SgNode, SgRoot
from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.log import get_logger
from apimend.tools.code_search import locate_call
from apimend.tools.repo_files import RepoFiles
from apimend.tools.secret_guard import SECRET_CONFIG_PATTERNS

_log = get_logger("apimend.tools.workspace")

MAX_EDITS = 60
MAX_NEW_CHARS = 20_000


class EditResult(BaseModel):
    """Where the new text landed (1-based, inclusive)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    first_line: int
    last_line: int


class Workspace:
    def __init__(self, root: Path) -> None:
        self._root = root
        self.files = RepoFiles(root)
        self.edits = 0

    def replace(self, path: str, old: str, new: str) -> EditResult:
        if path not in self.files.files() or not path.endswith(".py"):
            raise ToolError(f"unknown file: {path!r} (use a path from the file list)")
        name = PurePosixPath(path).name.lower()
        if any(fnmatchcase(name, pattern) for pattern in SECRET_CONFIG_PATTERNS):
            raise ToolError(f"refusing to edit {path}: its name marks it as holding secrets")
        if self.edits >= MAX_EDITS:
            raise ToolError(f"edit limit of {MAX_EDITS} reached for this run")
        if not old:
            raise ToolError("the text to replace is empty")
        if len(new) > MAX_NEW_CHARS:
            raise ToolError(f"the new text is too long (over {MAX_NEW_CHARS} characters)")

        target = self._root / path
        try:
            text = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ToolError(f"cannot read {path}") from exc
        crlf = "\r\n" in text
        current = text.replace("\r\n", "\n")
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        found = current.count(old)
        if found != 1:
            raise ToolError(
                f"the text to replace was found {found} times; include more surrounding lines"
                if found
                else "the text to replace was found 0 times; copy it exactly from read_file"
            )
        start = current.index(old)
        edited = current[:start] + new + current[start + len(old) :]
        try:
            ast.parse(edited)
        except SyntaxError as exc:
            raise ToolError(
                f"the edit leaves the file unparseable: {exc.msg} at line {exc.lineno}"
            ) from None
        try:
            target.write_bytes((edited.replace("\n", "\r\n") if crlf else edited).encode("utf-8"))
        except OSError as exc:
            raise ToolError(f"cannot write {path}") from exc
        self.edits += 1
        self.files.refresh(path)
        first = current.count("\n", 0, start) + 1
        last = first + new.rstrip("\n").count("\n")
        _log.info("workspace.edited", file=path, first_line=first, last_line=last)
        return EditResult(path=path, first_line=first, last_line=last)


def map_block(before: str, after: str, line: int) -> tuple[int, int]:
    """The 1-based, inclusive lines of `after` that hold `before`'s `line`: the line
    itself when unchanged, the whole replacement when it sits in a replaced block, and
    the next surviving line when it was deleted."""
    a, b = before.splitlines(), after.splitlines()
    index = line - 1
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if i1 <= index < i2:
            if tag == "equal":
                mapped = j1 + (index - i1) + 1
                return mapped, mapped
            return j1 + 1, max(j2, j1 + 1)
    last = max(len(b), 1)
    return last, last


def map_line(before: str, after: str, line: int) -> int:
    """The 1-based line of `after` holding `before`'s `line`. A line inside a replaced
    block maps to the start of its replacement; a deleted line to the next survivor."""
    return map_block(before, after, line)[0]


def _callee(call: SgNode) -> str | None:
    function = call.field("function")
    return "".join(function.text().split()) if function is not None else None


def relocate_call(before: str, after: str, line: int, column: int) -> tuple[int, int] | None:
    """The 1-based (line, column) in `after` of `before`'s call at (`line`, `column`).

    The line is mapped through the edit (`map_block`). When it fell inside a replaced
    block, the call to the same function that starts in the replacement is taken: an edit
    that reflows the enclosing `def` together with the call puts the def, not the call,
    on the block's first line. Otherwise this is `locate_call` on the mapped line.
    """
    first, last = map_block(before, after, line)
    fallback = locate_call(after, first)
    callee = next(
        (
            _callee(call)
            for call in SgRoot(before, "python").root().find_all(kind="call")
            if (call.range().start.line, call.range().start.column) == (line - 1, column - 1)
        ),
        None,
    )
    if callee is None:
        return fallback
    for call in SgRoot(after, "python").root().find_all(kind="call"):
        start = call.range().start
        if first - 1 <= start.line <= last - 1 and _callee(call) == callee:
            return start.line + 1, start.column + 1
    return fallback
