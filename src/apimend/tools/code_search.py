"""Find HTTP calls made with `requests` and `httpx` (ast-grep over tree-sitter-python).

Static and conservative: a call counts only when its receiver is provably the library
(an `import requests` / `import httpx` name) or a client built from it in the same
function (`requests.Session()`, `httpx.Client()`, `httpx.AsyncClient()`). Wrappers,
clients stored on `self`, and URLs built elsewhere are the LLM Analyst's job (S4).
"""

from __future__ import annotations

import ast
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ast_grep_py import SgNode, SgRoot
from pydantic import BaseModel, ConfigDict

from apimend.log import get_logger

_log = get_logger("apimend.tools.code_search")

LIBRARIES = ("requests", "httpx")
# Client constructors per library: attribute/imported name -> client label.
CONSTRUCTORS: dict[str, dict[str, str]] = {
    "requests": {"Session": "requests.Session", "session": "requests.Session"},
    "httpx": {"Client": "httpx.Client", "AsyncClient": "httpx.AsyncClient"},
}
VERB_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
GENERIC_METHODS = frozenset({"request", "stream"})  # (method, url, ...)
SKIPPED_DIRS = frozenset({"__pycache__", "node_modules", "site-packages", "build", "dist"})
_PUNCTUATION = frozenset({"(", ")", ",", "comment"})
# Scanned repos may be untrusted (PR contents in CI): never read a file larger than this.
MAX_SOURCE_BYTES = 2 * 1024 * 1024
_MAX_LITERAL_CHARS = 256  # an HTTP method name is never longer


class HttpCall(BaseModel):
    """One outgoing HTTP call found in source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based
    column: int  # 1-based, start of the call expression (after any `await`)
    client: str  # requests | requests.Session | httpx | httpx.Client | httpx.AsyncClient
    method: str | None  # upper case; None when not a string literal
    url_source: str | None  # exact source text of the URL argument


@dataclass(frozen=True)
class _Binding:
    name: str
    client: str
    scope_start: int
    scope_end: int
    position: int


def iter_python_files(root: Path) -> Iterator[Path]:
    """Regular `.py` files under `root`, sorted.

    Skips symlinks, virtualenvs (any dir with `pyvenv.cfg`), hidden and build dirs.
    """
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [
            d
            for d in dirnames
            if not d.startswith(".")
            and d not in SKIPPED_DIRS
            and not (current / d / "pyvenv.cfg").exists()
        ]
        found.extend(
            current / f
            for f in filenames
            # Symlinks could point outside the repo or at a device; only regular files.
            if f.endswith(".py") and not (current / f).is_symlink() and (current / f).is_file()
        )
    yield from sorted(found)


def find_http_calls(root: Path) -> list[HttpCall]:
    """All HTTP calls under `root`, sorted by (file, line, column)."""
    calls: list[HttpCall] = []
    for path in iter_python_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                _log.warning("code_search.skipped_file", file=rel, reason="too_large")
                continue
            source = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            _log.warning("code_search.skipped_file", file=rel, reason=type(exc).__name__)
            continue
        calls.extend(find_http_calls_in_source(source, rel))
    return sorted(calls, key=lambda c: (c.file, c.line, c.column))


def find_http_calls_in_source(source: str, file: str) -> list[HttpCall]:
    """HTTP calls in one module's source; `file` is recorded on each result."""
    root = SgRoot(source, "python").root()
    receivers, constructors = _imports(root)
    if not receivers and not constructors:
        return []
    bindings = _bindings(root, receivers, constructors)

    calls: list[HttpCall] = []
    for call in root.find_all(kind="call"):
        function = call.field("function")
        if function is None or function.kind() != "attribute":
            continue
        obj, attr = function.field("object"), function.field("attribute")
        if obj is None or attr is None or obj.kind() != "identifier":
            continue
        method_name = attr.text()
        if method_name not in VERB_METHODS | GENERIC_METHODS:
            continue
        client = receivers.get(obj.text()) or _bound_client(obj.text(), call, bindings)
        if client is None:
            continue
        method, url = _method_and_url(call, method_name)
        start = call.range().start
        calls.append(
            HttpCall(
                file=file,
                line=start.line + 1,
                column=start.column + 1,
                client=client,
                method=method,
                url_source=url,
            )
        )
    return calls


def _imports(root: SgNode) -> tuple[dict[str, str], dict[str, str]]:
    """(module receivers: local name -> library, constructors: local name -> client)."""
    receivers: dict[str, str] = {}
    constructors: dict[str, str] = {}
    for stmt in root.find_all(kind="import_statement"):
        for name, local in _imported_names(stmt, skip=None):
            if name in LIBRARIES:
                receivers[local] = name
    for stmt in root.find_all(kind="import_from_statement"):
        module = stmt.field("module_name")
        if module is None or module.text() not in LIBRARIES:
            continue
        table = CONSTRUCTORS[module.text()]
        for name, local in _imported_names(stmt, skip=module):
            if name in table:
                constructors[local] = table[name]
    return receivers, constructors


def _imported_names(stmt: SgNode, skip: SgNode | None) -> Iterator[tuple[str, str]]:
    for child in stmt.children():
        if skip is not None and child.range() == skip.range():
            continue
        if child.kind() == "dotted_name":
            yield child.text(), child.text()
        elif child.kind() == "aliased_import":
            name, alias = child.field("name"), child.field("alias")
            if name is not None and alias is not None:
                yield name.text(), alias.text()


def _constructor_client(
    call: SgNode, receivers: dict[str, str], constructors: dict[str, str]
) -> str | None:
    function = call.field("function")
    if function is None:
        return None
    if function.kind() == "identifier":
        return constructors.get(function.text())
    if function.kind() == "attribute":
        obj, attr = function.field("object"), function.field("attribute")
        if obj is not None and attr is not None and obj.kind() == "identifier":
            library = receivers.get(obj.text())
            if library is not None:
                return CONSTRUCTORS[library].get(attr.text())
    return None


def _bindings(
    root: SgNode, receivers: dict[str, str], constructors: dict[str, str]
) -> list[_Binding]:
    """Names bound to a client by `x = Client(...)` or `with Client(...) as x`."""
    bindings: list[_Binding] = []
    for call in root.find_all(kind="call"):
        client = _constructor_client(call, receivers, constructors)
        parent = call.parent()
        if client is None or parent is None:
            continue
        target: SgNode | None = None
        if parent.kind() == "as_pattern":
            alias = parent.field("alias")
            target = alias.child(0) if alias is not None else None
        elif parent.kind() == "assignment":
            right = parent.field("right")
            if right is not None and right.range() == call.range():
                target = parent.field("left")
        if target is None or target.kind() != "identifier":
            continue
        scope = next(
            (a for a in call.ancestors() if a.kind() == "function_definition"), root
        ).range()
        bindings.append(
            _Binding(
                name=target.text(),
                client=client,
                scope_start=scope.start.index,
                scope_end=scope.end.index,
                position=call.range().start.index,
            )
        )
    return bindings


def _bound_client(name: str, call: SgNode, bindings: list[_Binding]) -> str | None:
    at = call.range().start.index
    candidates = [b for b in bindings if b.name == name and b.scope_start <= at < b.scope_end]
    if not candidates:
        return None
    # Innermost scope wins; within it, the latest binding.
    return max(candidates, key=lambda b: (b.scope_start, b.position)).client


def _method_and_url(call: SgNode, method_name: str) -> tuple[str | None, str | None]:
    arguments = call.field("arguments")
    if arguments is None or arguments.kind() != "argument_list":
        return None, None
    positional: list[SgNode] = []
    keywords: dict[str, SgNode] = {}
    for arg in arguments.children():
        if arg.kind() in _PUNCTUATION:
            continue
        if arg.kind() == "keyword_argument":
            key, value = arg.field("name"), arg.field("value")
            if key is not None and value is not None:
                keywords[key.text()] = value
        else:
            positional.append(arg)

    def pick(index: int, keyword: str) -> SgNode | None:
        return positional[index] if len(positional) > index else keywords.get(keyword)

    if method_name in VERB_METHODS:
        url = pick(0, "url")
        return method_name.upper(), url.text() if url is not None else None
    method_node, url = pick(0, "method"), pick(1, "url")
    method = _string_literal(method_node) if method_node is not None else None
    return (method.upper() if method else None), (url.text() if url is not None else None)


def _string_literal(node: SgNode) -> str | None:
    if node.kind() != "string" or len(node.text()) > _MAX_LITERAL_CHARS:
        return None
    try:
        value: object = ast.literal_eval(node.text())
    # f-strings and other non-constants; hostile sources can exhaust the parser.
    except (ValueError, SyntaxError, RecursionError, MemoryError):
        return None
    return value if isinstance(value, str) else None
