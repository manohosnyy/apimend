"""Find HTTP calls made with `requests` and `httpx` (ast-grep over tree-sitter-python).

Static and conservative: a call counts only when its receiver is provably the library
(an `import requests` / `import httpx` name) or a client built from it in the same
function (`requests.Session()`, `httpx.Client()`, `httpx.AsyncClient()`). Wrappers,
clients stored on `self`, and URLs built elsewhere are the LLM Analyst's job (S4).
"""

from __future__ import annotations

import ast
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ast_grep_py import SgNode, SgRoot
from pydantic import BaseModel, ConfigDict

from apimend.log import get_logger
from apimend.tools import sdk_clients
from apimend.tools.body_keys import CallStyle, Fields, body_keys
from apimend.tools.url_values import url_values

_log = get_logger("apimend.tools.code_search")

LIBRARIES = ("requests", "httpx")
# Client constructors per library: attribute/imported name -> client label.
CONSTRUCTORS: dict[str, dict[str, str]] = {
    "requests": {"Session": "requests.Session", "session": "requests.Session"},
    "httpx": {"Client": "httpx.Client", "AsyncClient": "httpx.AsyncClient"},
}
# Every `HttpCall.client` label: the call sites `rename_field` knows how to rewrite.
HTTP_CLIENTS = frozenset(LIBRARIES) | frozenset(
    label for table in CONSTRUCTORS.values() for label in table.values()
)
VERB_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
GENERIC_METHODS = frozenset({"request", "stream"})  # (method, url, ...)
SKIPPED_DIRS = frozenset({"__pycache__", "node_modules", "site-packages", "build", "dist"})
_PUNCTUATION = frozenset({"(", ")", ",", "comment"})
# Scanned repos may be untrusted (PR contents in CI): never read a file larger than this.
MAX_SOURCE_BYTES = 2 * 1024 * 1024
_MAX_LITERAL_CHARS = 256  # an HTTP method name is never longer
MAX_DOTTED_PARTS = 32  # no SDK symbol is deeper


class HttpCall(BaseModel):
    """One outgoing HTTP call found in source."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based
    column: int  # 1-based, start of the call expression (after any `await`)
    client: str  # requests | requests.Session | httpx | httpx.Client | httpx.AsyncClient
    method: str | None  # upper case; None when not a string literal
    url_source: str | None  # exact source text of the URL argument
    # The string or f-string the URL argument stands for when that isn't the argument
    # itself: a variable bound once, or module string constants inlined (`url_values`).
    url_value: str | None = None
    # The top-level request-body fields the call certainly sends, sorted; None when the
    # source doesn't show them all (`body_keys`). `()` is a call with no body.
    body_keys: tuple[str, ...] | None = None
    # Fields it may also send (`d["key"] = ...` on its body dict), sorted.
    optional_keys: tuple[str, ...] = ()


class SdkCall(BaseModel):
    """A call to an SDK callable named in a manifest's `sdk_symbols`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str
    line: int  # 1-based
    column: int  # 1-based, start of the call expression
    symbol: str  # the matched symbol, e.g. "acmepay.Charge.create"
    # Its keyword argument names and the keys of a `**` local dict, sorted; None with `*`
    # or another `**` (`body_keys`). `optional_keys`: as on `HttpCall`. A `save()` has the
    # attributes set on its object there (`saved_fields`), with `body_keys` () when they are
    # all it can send, and None when it may send others.
    body_keys: tuple[str, ...] | None = None
    optional_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Binding:
    name: str
    client: str
    scope_start: int
    scope_end: int
    position: int


def is_test_file(path: str) -> bool:
    """A test module (a POSIX path relative to the repo): in a `tests` / `test` dir, or
    named `test_*` / `*_test.py`. `conftest.py` is not one: it configures the test run
    that verification depends on, so no Fixer or tool edits it as a test."""
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    if name == "conftest.py":
        return False
    in_test_dir = any(p in ("tests", "test") for p in parts[:-1])
    return in_test_dir or name.startswith("test_") or name.endswith("_test.py")


def iter_files(root: Path, wanted: Callable[[str], bool]) -> Iterator[Path]:
    """Regular files under `root` whose name is `wanted`, sorted.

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
            if wanted(f) and not (current / f).is_symlink() and (current / f).is_file()
        )
    yield from sorted(found)


def iter_python_files(root: Path) -> Iterator[Path]:
    """`iter_files` for `.py` files."""
    return iter_files(root, lambda name: name.endswith(".py"))


def iter_python_sources(root: Path) -> Iterator[tuple[str, str]]:
    """(relative POSIX path, text) of every readable source `iter_python_files` yields.

    Files over `MAX_SOURCE_BYTES` and files that aren't UTF-8 are skipped with a warning.
    """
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
        yield rel, source


def find_http_calls(root: Path) -> list[HttpCall]:
    """All HTTP calls under `root`, sorted by (file, line, column)."""
    calls: list[HttpCall] = []
    for rel, source in iter_python_sources(root):
        calls.extend(find_http_calls_in_source(source, rel))
    return sorted(calls, key=lambda c: (c.file, c.line, c.column))


def find_sdk_calls(root: Path, symbols: Sequence[str]) -> list[SdkCall]:
    """Calls to any of `symbols` (dotted Python paths) under `root`, sorted."""
    if not symbols:
        return []
    calls: list[SdkCall] = []
    for rel, source in iter_python_sources(root):
        calls.extend(find_sdk_calls_in_source(source, rel, symbols))
    return sorted(calls, key=lambda c: (c.file, c.line, c.column))


def find_sdk_calls_in_source(source: str, file: str, symbols: Sequence[str]) -> list[SdkCall]:
    """Calls whose callee resolves to one of `symbols` through this module's imports.

    `import pkg`, `import pkg as p`, `from pkg import A`, `from pkg import A as X` and
    `from pkg.A import b` are followed, and so are the SDK's own client objects
    (`client = OpenAI()`) and the objects stripe-python returns (`intent.confirm()`,
    `customer.save()`), both in `sdk_clients`; other rebindings are not.
    """
    wanted = frozenset(symbols)
    packages = {symbol.split(".", 1)[0] for symbol in wanted}
    if not any(package in source for package in packages):
        return []
    root = SgRoot(source, "python").root()
    aliases = _aliases(root)
    if not aliases:
        return []
    calls: list[sdk_clients.ClientCall] = []
    for call in root.find_all(kind="call"):
        function = call.field("function")
        chain = _dotted(function) if function is not None else None
        if not chain or chain[0] not in aliases:
            continue
        symbol = ".".join([aliases[chain[0]], *chain[1:]])
        if symbol not in wanted:
            continue
        start = call.range().start
        calls.append(sdk_clients.ClientCall(start.line + 1, start.column + 1, symbol))
    calls += sdk_clients.find_client_calls(source, aliases, wanted)
    calls += sdk_clients.find_returned_object_calls(source, aliases, wanted)
    return _with_fields(source, file, calls)


def _with_fields(source: str, file: str, calls: list[sdk_clients.ClientCall]) -> list[SdkCall]:
    """`calls`, sorted, with the fields each one sends where its source shows them."""
    calls = sorted(calls, key=lambda c: (c.line, c.column, c.symbol))
    readable: list[tuple[int, int, CallStyle]] = [
        (c.line, c.column, c.style) for c in calls if c.style is not None
    ]
    fields = iter(body_keys(source, readable) if readable else [])
    found: list[SdkCall] = []
    for c in calls:
        if c.saved is not None:
            keys = {
                "body_keys": () if c.saved.complete else None,
                "optional_keys": tuple(sorted(c.saved.names)),
            }
        else:
            keys = _keys(next(fields) if c.style is not None else None)
        call = SdkCall(file=file, line=c.line, column=c.column, symbol=c.symbol)
        found.append(call.model_copy(update=keys))
    return found


def find_unfollowed_calls(root: Path, symbols: Sequence[str]) -> list[SdkCall]:
    """What looks like a call to one of `symbols` on an SDK client that can't be followed
    (`sdk_clients.find_unfollowed_calls`), sorted. Leads, never call sites; none in a repo
    that never names the client class, nor in test files, which patch a client's services."""
    packages = {symbol.split(".", 1)[0] for symbol in symbols}
    classes = {c.rpartition(".")[2] for p in packages for c in sdk_clients.client_classes(p)}
    sources = list(iter_python_sources(root)) if classes else []
    if not any(name in source for _, source in sources for name in classes):
        return []
    return [
        call
        for rel, source in sources
        if not is_test_file(rel)
        for call in find_unfollowed_calls_in_source(source, rel, symbols)
    ]


def find_unfollowed_calls_in_source(
    source: str, file: str, symbols: Sequence[str]
) -> list[SdkCall]:
    """`find_unfollowed_calls` in one module, with the fields each call sends where its
    source shows them."""
    leads = sdk_clients.find_unfollowed_calls(source, import_aliases(source), symbols)
    return _with_fields(source, file, leads)


def find_unfollowed_object_calls(root: Path, symbols: Sequence[str]) -> list[SdkCall]:
    """Calls named like one of `symbols` on an object whose class the source doesn't show
    (`sdk_clients.find_unfollowed_object_calls`), where it shows a field they send. Leads,
    never call sites; only modules that mention the package are read, and no test files."""
    packages = {symbol.split(".", 1)[0] for symbol in symbols}
    found: list[SdkCall] = []
    for rel, source in iter_python_sources(root) if packages else ():
        if is_test_file(rel) or not any(package in source for package in packages):
            continue
        leads = sdk_clients.find_unfollowed_object_calls(source, import_aliases(source), symbols)
        found += [c for c in _with_fields(source, rel, leads) if c.body_keys or c.optional_keys]
    return found


def _keys(fields: Fields | None) -> dict[str, tuple[str, ...] | None]:
    if fields is None:
        return {"body_keys": None, "optional_keys": ()}
    return {"body_keys": tuple(sorted(fields.sure)), "optional_keys": tuple(sorted(fields.maybe))}


def import_aliases(source: str) -> dict[str, str]:
    """Local name -> the dotted path it stands for, from the module's absolute imports,
    exactly as `find_sdk_calls_in_source` resolves a callee's first name (the
    `rename_symbol` codemod resolves its sites with it, so the two always agree)."""
    return _aliases(SgRoot(source, "python").root())


def _aliases(root: SgNode) -> dict[str, str]:
    """`import_aliases` of a parsed module."""
    aliases: dict[str, str] = {}
    for stmt in root.find_all(kind="import_statement"):
        for name, local in _imported_names(stmt, skip=None):
            if local == name:  # `import pkg.sub` binds `pkg`
                first = name.split(".", 1)[0]
                aliases[first] = first
            else:
                aliases[local] = name
    for stmt in root.find_all(kind="import_from_statement"):
        module = stmt.field("module_name")
        if module is None or module.kind() != "dotted_name":  # skip relative imports
            continue
        for name, local in _imported_names(stmt, skip=module):
            aliases[local] = f"{module.text()}.{name}"
    return aliases


def _dotted(node: SgNode) -> list[str] | None:
    """`a.b.c` -> ["a", "b", "c"]; None for anything but names and attributes, or for a
    chain longer than `MAX_DOTTED_PARTS` (hostile sources; walked without recursion)."""
    parts: list[str] = []
    current: SgNode | None = node
    while current is not None and current.kind() == "attribute":
        attr = current.field("attribute")
        if attr is None or len(parts) >= MAX_DOTTED_PARTS:
            return None
        parts.append(attr.text())
        current = current.field("object")
    if current is None or current.kind() != "identifier":
        return None
    parts.append(current.text())
    return parts[::-1]


def find_http_calls_in_source(source: str, file: str) -> list[HttpCall]:
    """HTTP calls in one module's source; `file` is recorded on each result."""
    root = SgRoot(source, "python").root()
    receivers, constructors = _imports(root)
    if not receivers and not constructors:
        return []
    bindings = _bindings(root, receivers, constructors)

    calls: list[HttpCall] = []
    styles: list[CallStyle] = []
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
        styles.append("generic" if method_name in GENERIC_METHODS else "verb")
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
    if not calls:
        return calls
    values = url_values(source, [(c.line, c.url_source) for c in calls])
    found = body_keys(source, [(c.line, c.column, s) for c, s in zip(calls, styles, strict=True)])
    return [
        c.model_copy(update={"url_value": value, **_keys(keys)})
        for c, value, keys in zip(calls, values, found, strict=True)
    ]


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


def locate_call(source: str, line: int) -> tuple[int, int] | None:
    """The 1-based (line, column) of the call to report for `line`, or None.

    A call starting on `line` wins (the first in document order: the outermost at the
    earliest column). Otherwise the innermost call spanning `line` is reported at its
    start, so an argument line of a multi-line call maps to that call, even when it is
    nested in another multi-line call such as `gather(...)`.
    """
    if line < 1:
        return None
    target = line - 1
    innermost: SgNode | None = None
    for call in SgRoot(source, "python").root().find_all(kind="call"):
        span = call.range()
        if span.start.line == target:
            return line, span.start.column + 1
        # Spanning calls nest, so the one that starts last is the innermost.
        if span.start.line < target <= span.end.line and (
            innermost is None or span.start.index > innermost.range().start.index
        ):
            innermost = call
    if innermost is None:
        return None
    start = innermost.range().start
    return start.line + 1, start.column + 1
