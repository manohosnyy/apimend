"""Deterministic code transforms (manifest spec §6), implemented with libcst.

`rename_field` rewrites the payload key a call sends, at the call sites the Analyst
found. It changes only what it can prove: a dict literal or `dict(...)` call passed as
`json=` / `data=` / `params=`, or a local name bound exactly once to one. Anything else
is reported `unresolved` and left untouched for a human or the LLM Fixer (S5).
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst
from libcst.metadata import (
    ExpressionContext,
    ExpressionContextProvider,
    MetadataWrapper,
    ParentNodeProvider,
    PositionProvider,
)
from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.models import Location, SiteStatus

KWARGS_BY_LOCATION: dict[Location, tuple[str, ...]] = {
    "request.body": ("json", "data"),
    "request.query": ("params",),
}
_MUTATING_METHODS = frozenset({"update", "setdefault", "pop", "popitem", "clear", "__setitem__"})
_SCOPE_NODES = (cst.FunctionDef, cst.ClassDef, cst.Lambda)


class SiteEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    line: int
    column: int
    status: SiteStatus
    detail: str = ""


def pointer_segments(pointer: str) -> list[str]:
    if not pointer.startswith("/") or pointer == "/":
        raise ToolError(f"invalid JSON pointer {pointer!r}")
    return [s.replace("~1", "/").replace("~0", "~") for s in pointer[1:].split("/")]


@dataclass
class NodeEdits:
    """Replacements keyed by the id of the original node."""

    nodes: dict[int, cst.CSTNode] = field(default_factory=dict[int, cst.CSTNode])


class SiteDecision(Exception):
    """Ends the analysis of one site with a status (raised and caught inside the
    codemods; never escapes their public functions)."""

    def __init__(self, status: SiteStatus, detail: str = "") -> None:
        super().__init__(detail)
        self.status: SiteStatus = status
        self.detail = detail


def _string_key(node: cst.BaseExpression) -> str | None:
    if isinstance(node, cst.SimpleString):
        value = node.evaluated_value
        return value if isinstance(value, str) else None
    return None


def renamed_string(node: cst.SimpleString, new: str) -> cst.SimpleString:
    quote = node.quote
    if "\\" in new or "\n" in new or quote[0] in new:
        raise SiteDecision("unresolved", f"cannot write key {new!r} as a {quote} string literal")
    return node.with_changes(value=f"{node.prefix}{quote}{new}{quote}")


class _RenameAnalysis:
    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        from_segments: list[str],
        to_key: str,
    ) -> None:
        self._module = wrapper.module
        self._positions = wrapper.resolve(PositionProvider)
        self._parents = wrapper.resolve(ParentNodeProvider)
        self._contexts = wrapper.resolve(ExpressionContextProvider)
        self._kwargs = kwargs
        self._parent_path = from_segments[:-1]
        self._from_key = from_segments[-1]
        self._to_key = to_key
        self._calls = self._index_calls()

    def _index_calls(self) -> dict[tuple[int, int], cst.Call]:
        """Innermost call starting at each 1-based (line, column)."""
        calls: dict[tuple[int, int], cst.Call] = {}
        spans: dict[tuple[int, int], tuple[int, int]] = {}
        for node, pos in self._positions.items():
            if not isinstance(node, cst.Call):
                continue
            key = (pos.start.line, pos.start.column + 1)
            end = (pos.end.line, pos.end.column)
            if key not in spans or end < spans[key]:
                calls[key], spans[key] = node, end
        return calls

    def site(self, line: int, column: int, edits: NodeEdits) -> SiteEdit:
        call = self._calls.get((line, column))
        try:
            if call is None:
                raise SiteDecision("unresolved", f"no call at {line}:{column}")
            status, detail = self._call(call, edits)
        except SiteDecision as outcome:
            status, detail = outcome.status, outcome.detail
        return SiteEdit(line=line, column=column, status=status, detail=detail)

    def _call(self, call: cst.Call, edits: NodeEdits) -> tuple[SiteStatus, str]:
        args = [
            (a.keyword.value, a.value)
            for a in call.args
            if a.keyword is not None and a.keyword.value in self._kwargs
        ]
        if not args:
            if any(a.star == "**" for a in call.args):
                raise SiteDecision("unresolved", "the payload may be passed through **kwargs")
            return "not_present", ""
        pending = NodeEdits()
        statuses: list[SiteStatus] = []
        for kwarg, value in args:
            statuses.append(self._argument(kwarg, value, call, pending))
        edits.nodes.update(pending.nodes)
        return ("applied", "") if "applied" in statuses else ("not_present", "")

    def _argument(
        self, kwarg: str, value: cst.BaseExpression, call: cst.Call, edits: NodeEdits
    ) -> SiteStatus:
        if isinstance(value, cst.Name):
            return self._name(value.value, call, edits)
        if not self._is_mapping(value):
            raise SiteDecision(
                "unresolved",
                f"`{kwarg}=` argument is not a dict literal, dict() call or local name",
            )
        return self._mapping(value, edits, extra_keys=False)

    @staticmethod
    def _is_mapping(node: cst.BaseExpression) -> bool:
        return isinstance(node, cst.Dict) or (
            isinstance(node, cst.Call)
            and isinstance(node.func, cst.Name)
            and node.func.value == "dict"
        )

    def _mapping(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        """Walk `node` down the pointer's parent path, then rename the last key in it."""
        for segment in self._parent_path:
            child, unknown = self._entry(node, segment)
            if child is None:
                if unknown or extra_keys:
                    raise SiteDecision("unresolved", f"cannot tell whether {segment!r} is sent")
                return "not_present"
            if not self._is_mapping(child):
                raise SiteDecision("unresolved", f"{segment!r} is not a dict literal")
            node, extra_keys = child, False
        return self._rename_in(node, edits, extra_keys=extra_keys)

    def _entry(self, node: cst.BaseExpression, key: str) -> tuple[cst.BaseExpression | None, bool]:
        """(value under `key`, whether unknown keys may exist)."""
        unknown = False
        if isinstance(node, cst.Dict):
            for element in node.elements:
                if isinstance(element, cst.DictElement) and _string_key(element.key) is not None:
                    if _string_key(element.key) == key:
                        return element.value, unknown
                else:
                    unknown = True
        elif isinstance(node, cst.Call):
            for arg in node.args:
                if arg.keyword is not None and not arg.star:
                    if arg.keyword.value == key:
                        return arg.value, unknown
                else:
                    unknown = True
        return None, unknown

    def _rename_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        found: list[tuple[cst.CSTNode, cst.CSTNode]] = []
        unknown = extra_keys
        has_target = False
        if isinstance(node, cst.Dict):
            for element in node.elements:
                key = element.key if isinstance(element, cst.DictElement) else None
                name = _string_key(key) if key is not None else None
                if name is None or not isinstance(key, cst.SimpleString):
                    unknown = True
                elif name == self._to_key:
                    has_target = True
                elif name == self._from_key:
                    found.append((key, renamed_string(key, self._to_key)))
        elif isinstance(node, cst.Call):
            for arg in node.args:
                if arg.keyword is None or arg.star:
                    unknown = True
                elif arg.keyword.value == self._to_key:
                    has_target = True
                elif arg.keyword.value == self._from_key:
                    if not self._to_key.isidentifier():
                        raise SiteDecision("unresolved", f"{self._to_key!r} is not a keyword name")
                    found.append((arg.keyword, cst.Name(self._to_key)))
        if has_target:
            raise SiteDecision("unresolved", f"the payload already has {self._to_key!r}")
        if not found:
            if unknown:
                raise SiteDecision(
                    "unresolved", f"{self._from_key!r} may come from **spread or a computed key"
                )
            return "not_present"
        for old, new in found:
            edits.nodes[id(old)] = new
        return "applied"

    # Local names -----------------------------------------------------------------

    def _scope_of(self, node: cst.CSTNode) -> cst.CSTNode:
        current = node
        while not isinstance(current, cst.Module):
            current = self._parents[current]
            if isinstance(current, _SCOPE_NODES):
                return current
        return current

    def _is_reference(self, node: cst.Name) -> bool:
        """A use of a variable, not an attribute name (`x.body`) or keyword (`body=`)."""
        parent = self._parents[node]
        if isinstance(parent, cst.Attribute) and parent.attr is node:
            return False
        return not (isinstance(parent, cst.Arg) and parent.keyword is node)

    def _check_uses(self, name: str, call: cst.Call, nodes: list[cst.CSTNode]) -> None:
        """The dict may only be read where we can see it: passed to this call, or
        indexed by keys other than the renamed ones. Any other use (passed to a
        helper, aliased, a method call, used from a nested scope) could read or
        re-add the old key, so the site is left for a human."""
        passed = {id(arg.value) for arg in call.args}
        keys = {self._from_key, self._to_key}
        for node in nodes:
            if isinstance(node, _SCOPE_NODES) and any(
                isinstance(inner, cst.Name) and inner.value == name and self._is_reference(inner)
                for inner in _descendants(node)
            ):
                raise SiteDecision("unresolved", f"`{name}` is used in a nested scope")
            if not (
                isinstance(node, cst.Name)
                and node.value == name
                and self._is_reference(node)
                and self._contexts.get(node) == ExpressionContext.LOAD
                and id(node) not in passed
            ):
                continue
            parent = self._parents[node]
            if isinstance(parent, cst.Subscript) and parent.value is node:
                if self._contexts.get(parent) in (ExpressionContext.STORE, ExpressionContext.DEL):
                    continue  # renamed or flagged by _subscript_stores
                key = subscript_key(parent)
                if key is not None and key.evaluated_value not in keys:
                    continue
                raise SiteDecision("unresolved", f"`{name}` is read by key elsewhere")
            raise SiteDecision(
                "unresolved", f"`{name}` is used elsewhere; it may be read or changed"
            )

    def _in_scope(self, scope: cst.CSTNode) -> list[cst.CSTNode]:
        """Every node in `scope`, not descending into nested functions/classes/lambdas."""
        found: list[cst.CSTNode] = []
        stack: list[cst.CSTNode] = list(scope.children)
        while stack:
            node = stack.pop()
            found.append(node)
            if not isinstance(node, _SCOPE_NODES):
                stack.extend(node.children)
        return found

    def _start(self, node: cst.CSTNode) -> tuple[int, int]:
        pos = self._positions[node].start
        return pos.line, pos.column

    def _name(self, name: str, call: cst.Call, edits: NodeEdits) -> SiteStatus:
        scope = self._scope_of(call)
        if isinstance(scope, cst.Lambda):
            raise SiteDecision("unresolved", f"`{name}` is used inside a lambda")
        if isinstance(scope, cst.FunctionDef) and any(
            p.name.value == name for p in _params(scope.params)
        ):
            raise SiteDecision("unresolved", f"`{name}` is a parameter")
        nodes = self._in_scope(scope)
        stores = [
            n
            for n in nodes
            if isinstance(n, cst.Name)
            and n.value == name
            and self._contexts.get(n) in (ExpressionContext.STORE, ExpressionContext.DEL)
        ]
        declared = any(
            isinstance(n, cst.Global | cst.Nonlocal)
            and any(item.name.value == name for item in n.names)
            for n in nodes
        )
        if len(stores) != 1 or declared:
            raise SiteDecision("unresolved", f"`{name}` is bound more than once")
        target = stores[0]
        value = self._bound_value(target)
        if value is None or not self._is_mapping(value) or self._start(target) > self._start(call):
            raise SiteDecision(
                "unresolved", f"`{name}` is not bound to a dict literal before the call"
            )
        self._check_uses(name, call, nodes)
        extra = self._subscript_stores(name, nodes, edits)
        status = self._mapping(value, edits, extra_keys=extra == "unknown")
        return "applied" if extra == "applied" else status

    def _bound_value(self, target: cst.Name) -> cst.BaseExpression | None:
        """The value of `target = <value>` or `target: T = <value>`, else None."""
        parent = self._parents[target]
        if isinstance(parent, cst.AnnAssign):
            return parent.value
        if isinstance(parent, cst.AssignTarget):
            statement = self._parents[parent]
            if isinstance(statement, cst.Assign) and len(statement.targets) == 1:
                return statement.value
        return None

    def _subscript_stores(self, name: str, nodes: list[cst.CSTNode], edits: NodeEdits) -> str:
        """Rename `name["<from>"] = ...`; 'applied', 'unknown' (keys we can't see) or ''."""
        result = ""
        for node in nodes:
            if (
                isinstance(node, cst.Call)
                and isinstance(node.func, cst.Attribute)
                and isinstance(node.func.value, cst.Name)
                and node.func.value.value == name
                and node.func.attr.value in _MUTATING_METHODS
            ):
                result = result or "unknown"
            if not (
                isinstance(node, cst.Subscript)
                and isinstance(node.value, cst.Name)
                and node.value.value == name
                and self._contexts.get(node) in (ExpressionContext.STORE, ExpressionContext.DEL)
            ):
                continue
            key = subscript_key(node)
            if self._parent_path or key is None:
                result = result or "unknown"
            elif key.evaluated_value == self._to_key:
                raise SiteDecision("unresolved", f"`{name}` already gets {self._to_key!r}")
            elif key.evaluated_value == self._from_key:
                edits.nodes[id(key)] = renamed_string(key, self._to_key)
                result = "applied"
        return result


def _descendants(node: cst.CSTNode) -> list[cst.CSTNode]:
    found: list[cst.CSTNode] = []
    stack = list(node.children)
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(current.children)
    return found


def _params(params: cst.Parameters) -> list[cst.Param]:
    found = [*params.posonly_params, *params.params, *params.kwonly_params]
    for star in (params.star_arg, params.star_kwarg):
        if isinstance(star, cst.Param):
            found.append(star)
    return found


def subscript_key(node: cst.Subscript) -> cst.SimpleString | None:
    if len(node.slice) != 1:
        return None
    index = node.slice[0].slice
    if (
        isinstance(index, cst.Index)
        and isinstance(index.value, cst.SimpleString)
        and _string_key(index.value) is not None
    ):
        return index.value
    return None


class ApplyEdits(cst.CSTTransformer):
    def __init__(self, edits: NodeEdits) -> None:
        super().__init__()
        self._edits = edits

    def on_leave(
        self, original_node: cst.CSTNode, updated_node: cst.CSTNode
    ) -> cst.CSTNode | cst.RemovalSentinel | cst.FlattenSentinel[cst.CSTNode]:
        return self._edits.nodes.get(id(original_node), updated_node)


def rename_field_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    from_pointer: str,
    to_pointer: str,
) -> tuple[str, list[SiteEdit]]:
    """Rename a payload key at the calls starting at each 1-based `(line, column)`."""
    kwargs = KWARGS_BY_LOCATION.get(location)
    if kwargs is None:
        supported = ", ".join(KWARGS_BY_LOCATION)
        raise ToolError(f"rename_field at {location} is not supported (only {supported})")
    from_segments, to_segments = pointer_segments(from_pointer), pointer_segments(to_pointer)
    if from_segments[:-1] != to_segments[:-1]:
        raise ToolError(
            f"{from_pointer} -> {to_pointer} changes the parent object: that is a move_field"
        )
    try:
        wrapper = MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as exc:
        raise ToolError(f"cannot parse source: {exc.message}") from exc
    analysis = _RenameAnalysis(
        wrapper, kwargs=kwargs, from_segments=from_segments, to_key=to_segments[-1]
    )
    edits = NodeEdits()
    results = [analysis.site(line, column, edits) for line, column in sites]
    if not edits.nodes:
        return source, results
    return wrapper.module.visit(ApplyEdits(edits)).code, results


def safe_path(repo_dir: Path, file: str) -> Path:
    path = repo_dir / file
    if path.is_symlink():
        raise ToolError(f"refusing to edit symlink {file}")
    if not path.resolve().is_relative_to(repo_dir.resolve()):
        raise ToolError(f"refusing to edit {file}: outside the repository")
    return path


def apply_rename_field(
    repo_dir: Path,
    file: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    from_pointer: str,
    to_pointer: str,
) -> list[SiteEdit]:
    """`rename_field_in_source` on `repo_dir / file`, written back only if it changed."""
    path = safe_path(repo_dir, file)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read {file}: {exc}") from exc
    new_source, results = rename_field_in_source(
        source, sites=sites, location=location, from_pointer=from_pointer, to_pointer=to_pointer
    )
    if new_source != source:
        path.write_text(new_source, encoding="utf-8")
    return results


def call_span(source: str, *, line: int, column: int) -> tuple[int, int] | None:
    """First and last line of the call starting at (`line`, 1-based `column`)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and node.lineno == line
            and node.col_offset == column - 1
            and node.end_lineno is not None
        ):
            return node.lineno, node.end_lineno
    return None


def site_call_span(repo_dir: Path, file: str, *, line: int, column: int) -> tuple[int, int] | None:
    """`call_span` of a call site in a file of `repo_dir`."""
    path = safe_path(repo_dir, file)
    try:
        return call_span(path.read_text(encoding="utf-8"), line=line, column=column)
    except (OSError, UnicodeDecodeError):
        return None
