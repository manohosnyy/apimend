"""Deterministic `replace_operation` and `bump_version` codemods (manifest spec §6).

Like `transforms.py`, they change only what they can prove. `replace_operation`
rewrites a call whose URL is a string literal or f-string holding the old path's
static prefix exactly once, when the rest of the path keeps its shape, and changes the
HTTP method if it differs. `bump_version` rewrites the API version sent in a header:
a literal in a dict entry or `headers[...] = ...` keyed by the header, or the
module-level constant such an entry uses (followed through one `from m import NAME`).
For `Stripe-Version` it also rewrites Stripe's SDK pins, `stripe.api_version = ...`
(through `import stripe [as s]`), a `stripe_version=...` argument and a
`"stripe_version"` dict entry or store: the forms
`tools/pinned_versions.py` reads, so a pin `registry detect` finds is one a bump moves.
After a bump, `update_version_test_expectations` rewrites test assertions that pin the
old version (`assert sent.headers["Acme-Version"] == "2026-05-01"`).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import libcst as cst
from libcst.metadata import MetadataWrapper, PositionProvider

from apimend.errors import ToolError
from apimend.log import get_logger
from apimend.models import OperationRef
from apimend.tools.code_search import (
    MAX_SOURCE_BYTES,
    is_test_file,
    iter_python_files,
    iter_python_sources,
)
from apimend.tools.pinned_versions import STRIPE_HEADER, STRIPE_OPTION
from apimend.tools.transforms import (
    SiteEdit,
    from_imports,
    module_file,
    safe_path,
    subscript_key,
)

_log = get_logger("apimend.tools.operation_transforms")

_PARAM = re.compile(r"\{[^{}]*\}")
# What may be written into a source literal from a manifest: nothing that can end the
# string, start an f-string expression or escape.
_URL_SAFE = re.compile(r"[A-Za-z0-9/_.~-]*")
_VERSION_SAFE = re.compile(r"[A-Za-z0-9._-]+")
_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})


def _parse(source: str) -> MetadataWrapper:
    try:
        return MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as exc:
        raise ToolError(f"cannot parse source: {exc.message}") from exc


class _Replace(cst.CSTTransformer):
    def __init__(self, nodes: dict[int, cst.CSTNode]) -> None:
        super().__init__()
        self._nodes = nodes

    def on_leave(
        self, original_node: cst.CSTNode, updated_node: cst.CSTNode
    ) -> cst.CSTNode | cst.RemovalSentinel | cst.FlattenSentinel[cst.CSTNode]:
        return self._nodes.get(id(original_node), updated_node)


def _apply(wrapper: MetadataWrapper, nodes: dict[int, cst.CSTNode]) -> str:
    return wrapper.module.visit(_Replace(nodes)).code if nodes else wrapper.module.code


# --- replace_operation ----------------------------------------------------------------


def _static_prefix(path: str) -> str:
    return path.split("{", 1)[0]


def _shape(text: str) -> str:
    """A path with every `{param}` (or f-string placeholder) as `{}`."""
    return _PARAM.sub("{}", text)


def _rest_matches(shape: str, text: str) -> bool:
    """Whether a URL's text after the static prefix fits a template's shape: each `{}`
    stands for one path segment (a literal id or an f-string expression)."""
    pattern = "".join("[^/]+" if part == "{}" else re.escape(part) for part in _split(shape))
    return re.fullmatch(pattern, text) is not None


def _split(shape: str) -> list[str]:
    return [part for part in re.split(r"(\{\})", shape) if part]


class _Unresolved(Exception):
    pass


@dataclass
class _UrlParts:
    """The literal text of a URL argument, `{}` for each f-string expression."""

    node: cst.SimpleString | cst.FormattedString
    text: str


def _url_parts(node: cst.BaseExpression) -> _UrlParts:
    if isinstance(node, cst.SimpleString):
        value = node.evaluated_value
        if not isinstance(value, str):
            raise _Unresolved("the URL is a bytes literal")
        return _UrlParts(node, value)
    if isinstance(node, cst.FormattedString):
        text = "".join(
            part.value if isinstance(part, cst.FormattedStringText) else "{}" for part in node.parts
        )
        return _UrlParts(node, text)
    raise _Unresolved("the URL is not a string literal or f-string; rewrite it by hand")


def _with_prefix(url: _UrlParts, old: str, new: str) -> cst.BaseExpression:
    if not (_URL_SAFE.fullmatch(old) and _URL_SAFE.fullmatch(new)):
        raise _Unresolved("the path prefix has characters that can't go in a literal")
    node = url.node
    if "\\" in (
        node.value if isinstance(node, cst.SimpleString) else cst.Module([]).code_for_node(node)
    ):
        raise _Unresolved("the URL literal has escapes; rewrite it by hand")
    if isinstance(node, cst.SimpleString):
        raw = node.value
        if raw.count(old) != 1:
            raise _Unresolved(f"the URL literal does not contain {old!r} exactly once")
        return node.with_changes(value=raw.replace(old, new))
    matches = [
        i
        for i, part in enumerate(node.parts)
        if isinstance(part, cst.FormattedStringText) and old in part.value
    ]
    texts = [p for p in node.parts if isinstance(p, cst.FormattedStringText)]
    if len(matches) != 1 or sum(p.value.count(old) for p in texts) != 1:
        raise _Unresolved(f"the URL does not contain {old!r} exactly once")
    index = matches[0]
    part = node.parts[index]
    if not isinstance(part, cst.FormattedStringText):  # pragma: no cover - by construction
        raise _Unresolved("unexpected f-string part")
    parts = list(node.parts)
    parts[index] = part.with_changes(value=part.value.replace(old, new))
    return node.with_changes(parts=parts)


def _call_index(wrapper: MetadataWrapper) -> dict[tuple[int, int], cst.Call]:
    """Innermost call starting at each 1-based (line, column)."""
    positions = wrapper.resolve(PositionProvider)
    calls: dict[tuple[int, int], cst.Call] = {}
    ends: dict[tuple[int, int], tuple[int, int]] = {}
    for node, pos in positions.items():
        if isinstance(node, cst.Call):
            key = (pos.start.line, pos.start.column + 1)
            end = (pos.end.line, pos.end.column)
            if key not in ends or end < ends[key]:
                calls[key], ends[key] = node, end
    return calls


def _replace_at(
    call: cst.Call,
    from_operation: OperationRef,
    to_operation: OperationRef,
    nodes: dict[int, cst.CSTNode],
) -> None:
    func = call.func
    name = func.attr.value if isinstance(func, cst.Attribute) else None
    if name is None and isinstance(func, cst.Name):
        name = func.value
    positional = [a for a in call.args if a.keyword is None and a.star == ""]
    by_keyword = {a.keyword.value: a for a in call.args if a.keyword is not None}
    method_arg: cst.Arg | None = None
    if name == "request":
        method_arg = positional[0] if positional else by_keyword.get("method")
        url_arg = positional[1] if len(positional) > 1 else by_keyword.get("url")
    else:
        url_arg = positional[0] if positional else by_keyword.get("url")
    if url_arg is None:
        raise _Unresolved("no URL argument found")
    old_prefix, new_prefix = (
        _static_prefix(from_operation.path),
        _static_prefix(to_operation.path),
    )
    old_rest = _shape(from_operation.path[len(old_prefix) :])
    if old_rest != _shape(to_operation.path[len(new_prefix) :]):
        raise _Unresolved(
            f"{from_operation.path} -> {to_operation.path} changes more than the path prefix"
        )
    url = _url_parts(url_arg.value)
    after = url.text.split(old_prefix, 1)[1] if old_prefix in url.text else None
    if after is None or not _rest_matches(old_rest, after.split("?", 1)[0]):
        raise _Unresolved(f"the URL does not match {from_operation.path}")
    nodes[id(url_arg.value)] = _with_prefix(url, old_prefix, new_prefix)
    if from_operation.method == to_operation.method:
        return
    old_method, new_method = from_operation.method.lower(), to_operation.method.lower()
    if method_arg is not None:
        literal = method_arg.value
        if not (
            isinstance(literal, cst.SimpleString)
            and isinstance(literal.evaluated_value, str)
            and literal.evaluated_value.lower() == old_method
        ):
            raise _Unresolved("the HTTP method is not a string literal")
        quote = literal.quote
        nodes[id(literal)] = literal.with_changes(
            value=f"{literal.prefix}{quote}{to_operation.method}{quote}"
        )
    elif isinstance(func, cst.Attribute) and func.attr.value == old_method:
        nodes[id(func.attr)] = func.attr.with_changes(value=new_method)
    else:
        raise _Unresolved(f"cannot change the HTTP method of `{name or 'this call'}`")


def replace_operation_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    from_operation: OperationRef,
    to_operation: OperationRef,
) -> tuple[str, list[SiteEdit]]:
    """Point the calls starting at each 1-based `(line, column)` at `to_operation`."""
    wrapper = _parse(source)
    calls = _call_index(wrapper)
    nodes: dict[int, cst.CSTNode] = {}
    results: list[SiteEdit] = []
    for line, column in sites:
        call = calls.get((line, column))
        try:
            if call is None:
                raise _Unresolved(f"no call at {line}:{column}")
            site_nodes: dict[int, cst.CSTNode] = {}
            _replace_at(call, from_operation, to_operation, site_nodes)
        except _Unresolved as exc:
            results.append(SiteEdit(line=line, column=column, status="unresolved", detail=str(exc)))
            continue
        nodes.update(site_nodes)
        results.append(
            SiteEdit(line=line, column=column, status="applied", detail=f"now {to_operation}")
        )
    return _apply(wrapper, nodes), results


def apply_replace_operation(
    repo_dir: Path,
    file: str,
    *,
    sites: Sequence[tuple[int, int]],
    from_operation: OperationRef,
    to_operation: OperationRef,
) -> list[SiteEdit]:
    """`replace_operation_in_source` on `repo_dir / file`, written back only if changed."""
    path = safe_path(repo_dir, file)
    source = _read(path, file)
    new, results = replace_operation_in_source(
        source, sites=sites, from_operation=from_operation, to_operation=to_operation
    )
    if new != source:
        path.write_text(new, encoding="utf-8")
    return results


# --- bump_version ---------------------------------------------------------------------


class VersionEdit(NamedTuple):
    """One version literal a bump rewrote, and what it was."""

    file: str
    line: int
    old: str


@dataclass
class _Bump:
    header: str
    from_versions: frozenset[str]
    to_version: str
    nodes: dict[int, cst.CSTNode] = field(default_factory=dict[int, cst.CSTNode])
    edits: list[tuple[int, str]] = field(default_factory=list[tuple[int, str]])  # line, old
    names: set[str] = field(default_factory=set[str])  # constants used as the header value


def _string_value(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.SimpleString):
        value = node.evaluated_value
        return value if isinstance(value, str) else None
    return None


def _versioned(value: cst.BaseExpression, bump: _Bump, line: int) -> None:
    """Rewrite `value` if it is an old version literal; remember it if it is a name."""
    if not _VERSION_SAFE.fullmatch(bump.to_version):
        return
    old = _string_value(value)
    if isinstance(value, cst.SimpleString) and old is not None and old in bump.from_versions:
        quote = value.quote
        bump.nodes[id(value)] = value.with_changes(
            value=f"{value.prefix}{quote}{bump.to_version}{quote}"
        )
        bump.edits.append((line, old))
    elif isinstance(value, cst.Name):
        bump.names.add(value.value)


def _stripe_aliases(nodes: Iterable[cst.CSTNode]) -> set[str]:
    """Names `import stripe` / `import stripe as s` bind in the module."""
    aliases: set[str] = set()
    for node in nodes:
        if not isinstance(node, cst.Import):
            continue
        for alias in node.names:
            if isinstance(alias.name, cst.Name) and alias.name.value == "stripe":
                asname = alias.asname.name if alias.asname is not None else alias.name
                if isinstance(asname, cst.Name):
                    aliases.add(asname.value)
    return aliases


def _is_header(key: cst.BaseExpression | None, header: str) -> bool:
    text = _string_value(key) if key is not None else None
    return text is not None and text.lower() == header.lower()


def _module_constants(module: cst.Module) -> dict[str, list[cst.SimpleString]]:
    """Module-level `NAME = "..."` assignments, by name."""
    found: dict[str, list[cst.SimpleString]] = {}
    counts: Counter[str] = Counter()
    for stmt in module.body:
        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for small in stmt.body:
            if isinstance(small, cst.Assign) and len(small.targets) == 1:
                target = small.targets[0].target
                if isinstance(target, cst.Name):
                    counts[target.value] += 1
                    if isinstance(small.value, cst.SimpleString):
                        found.setdefault(target.value, []).append(small.value)
            elif isinstance(small, cst.AnnAssign) and isinstance(small.target, cst.Name):
                counts[small.target.value] += 1
                if isinstance(small.value, cst.SimpleString):
                    found.setdefault(small.target.value, []).append(small.value)
    return {name: values for name, values in found.items() if counts[name] == 1}


def _rewrite_constant(wrapper: MetadataWrapper, bump: _Bump, name: str) -> bool:
    positions = wrapper.resolve(PositionProvider)
    values = _module_constants(wrapper.module).get(name, [])
    if len(values) != 1 or _string_value(values[0]) not in bump.from_versions:
        return False
    _versioned(values[0], bump, positions[values[0]].start.line)
    return True


def _bump_source(source: str, bump: _Bump) -> tuple[str, list[str]]:
    """Rewrite one file; return it and the `module.NAME` imports to follow."""
    wrapper = _parse(source)
    positions = wrapper.resolve(PositionProvider)
    stripe = bump.header.lower() == STRIPE_HEADER.lower()
    aliases = _stripe_aliases(positions) if stripe else set[str]()

    def is_key(key: cst.BaseExpression | None) -> bool:
        if _is_header(key, bump.header):
            return True
        return stripe and key is not None and _string_value(key) == STRIPE_OPTION

    def store(target: cst.BaseExpression, value: cst.BaseExpression) -> None:
        if isinstance(target, cst.Subscript) and len(target.slice) == 1:
            index = target.slice[0].slice
            if isinstance(index, cst.Index) and is_key(index.value):
                _versioned(value, bump, positions[value].start.line)
        elif (
            isinstance(target, cst.Attribute)
            and target.attr.value == "api_version"
            and isinstance(target.value, cst.Name)
            and target.value.value in aliases
        ):
            _versioned(value, bump, positions[value].start.line)

    for node in positions:
        if isinstance(node, cst.DictElement) and is_key(node.key):
            _versioned(node.value, bump, positions[node.value].start.line)
        elif isinstance(node, cst.Assign) and len(node.targets) == 1:
            store(node.targets[0].target, node.value)
        elif isinstance(node, cst.AnnAssign) and node.value is not None:
            store(node.target, node.value)
        elif (
            stripe
            and isinstance(node, cst.Arg)
            and node.keyword is not None
            and node.keyword.value == STRIPE_OPTION
        ):
            _versioned(node.value, bump, positions[node.value].start.line)
    imports = from_imports(wrapper.module)
    follow: list[str] = []
    for name in sorted(bump.names):
        if not _rewrite_constant(wrapper, bump, name) and name in imports:
            follow.append(imports[name])
    return _apply(wrapper, bump.nodes), follow


def bump_version_in_source(
    source: str,
    *,
    header: str,
    from_version: str,
    to_version: str,
    also_from: Collection[str] = (),
) -> tuple[str, list[int]]:
    """Rewrite the version sent in `header` in one file, from `from_version` or one of
    `also_from`; return it and the edited lines."""
    bump = _Bump(header, frozenset({from_version, *also_from}), to_version)
    new, _follow = _bump_source(source, bump)
    return new, sorted(line for line, _ in bump.edits)


def apply_bump_version(
    repo_dir: Path,
    *,
    header: str,
    from_version: str,
    to_version: str,
    also_from: Collection[str] = (),
) -> list[VersionEdit]:
    """Bump the version header across the repo's Python files, from `from_version` or one of
    `also_from`; return the edits."""
    old = frozenset({from_version, *also_from})
    edits: list[VersionEdit] = []
    follows: set[str] = set()
    for file, source in iter_python_sources(repo_dir):
        bump = _Bump(header, old, to_version)
        new, follow = _bump_source(source, bump)
        follows.update(follow)
        if new != source:
            safe_path(repo_dir, file).write_text(new, encoding="utf-8")
            edits += [VersionEdit(file, *edit) for edit in bump.edits]
    for target in sorted(follows):
        module, name = target.rsplit(".", 1)
        file = module_file(repo_dir, module)
        if file is None:
            continue
        path = safe_path(repo_dir, file)
        source = _read(path, file)
        bump = _Bump(header, old, to_version)
        wrapper = _parse(source)
        if _rewrite_constant(wrapper, bump, name):
            path.write_text(_apply(wrapper, bump.nodes), encoding="utf-8")
            edits += [VersionEdit(file, *edit) for edit in bump.edits]
    return sorted(set(edits))


def _header_lookup(node: cst.BaseExpression) -> cst.SimpleString | None:
    """The key of `X[<key>]` or `X.get(<key>[, default])`."""
    if isinstance(node, cst.Subscript):
        return subscript_key(node)
    if (
        isinstance(node, cst.Call)
        and isinstance(node.func, cst.Attribute)
        and node.func.attr.value == "get"
        and 1 <= len(node.args) <= 2
        and all(arg.keyword is None and not arg.star for arg in node.args)
        and isinstance(node.args[0].value, cst.SimpleString)
    ):
        return node.args[0].value
    return None


class _VersionExpectations(cst.CSTVisitor):
    """Literals compared with `==` to the header's value: `X[<header>] == "<from>"`, or
    `X.get(<header>) == "<from>"`, either side. `!=` is left alone: rewriting a negative
    assertion can't make a failing test pass."""

    def __init__(self, bump: _Bump, wrapper: MetadataWrapper) -> None:
        super().__init__()
        self._bump = bump
        self._positions = wrapper.resolve(PositionProvider)

    def visit_Comparison(self, node: cst.Comparison) -> None:
        left = node.left
        for target in node.comparisons:
            right = target.comparator
            if isinstance(target.operator, cst.Equal) and not self._pair(left, right):
                self._pair(right, left)
            left = right

    def _pair(self, lookup: cst.BaseExpression, value: cst.BaseExpression) -> bool:
        key = _header_lookup(lookup)
        if key is None or not _is_header(key, self._bump.header):
            return False
        if not isinstance(value, cst.SimpleString):
            return False
        before = len(self._bump.nodes)
        _versioned(value, self._bump, self._positions[value].start.line)
        return len(self._bump.nodes) > before


def update_version_test_expectations(
    repo_dir: Path,
    *,
    header: str,
    from_version: str,
    to_version: str,
    also_from: Collection[str] = (),
) -> list[tuple[str, int]]:
    """After a bump, rewrite test assertions that compare the `header` value with an old
    version literal (`from_version` or one of `also_from`), in test files only
    (`code_search.is_test_file`: never `conftest.py`); the `(file, line)` of each. It can't
    tell the provider's assertion from another API's that sends the same header and version;
    such a rewrite fails that test, so the change is not verified and goes to a human. A
    test file that can't be read or parsed is left alone (logged by name)."""
    old = frozenset({from_version, *also_from})
    found: list[tuple[str, int]] = []
    for path in iter_python_files(repo_dir):
        file = path.relative_to(repo_dir).as_posix()
        if not is_test_file(file):
            continue
        bump = _Bump(header, old, to_version)
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                _log.warning("version_tests.skipped", file=file, reason="too large")
                continue
            source = path.read_text(encoding="utf-8")
            wrapper = MetadataWrapper(cst.parse_module(source))
            wrapper.module.visit(_VersionExpectations(bump, wrapper))
            new = _apply(wrapper, bump.nodes)
        except (OSError, UnicodeDecodeError, cst.ParserSyntaxError, RecursionError) as exc:
            # Hostile nesting raises RecursionError (scanned repos may be untrusted).
            _log.warning("version_tests.skipped", file=file, reason=type(exc).__name__)
            continue
        if new != source:
            safe_path(repo_dir, file).write_text(new, encoding="utf-8")
            found += [(file, line) for line, _ in sorted(bump.edits)]
    return found


def _read(path: Path, file: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read {file}: {exc}") from exc
