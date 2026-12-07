"""Deterministic code transforms (manifest spec §6), implemented with libcst.

`rename_field` rewrites the payload key a call sends, at the call sites the Analyst
found. It changes only what it can prove: a dict literal or `dict(...)` call passed as
`json=` / `data=` / `params=`, or a local name bound exactly once to one. Anything else
is reported `unresolved` and left untouched for a human or the LLM Fixer (S5).

`PayloadAnalysis` is the walk the payload codemods share (call lookup, local-name
binding rules, use checks); each codemod is a subclass supplying the edit as hooks.
"""

from __future__ import annotations

import ast
import keyword
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst
from libcst.helpers import get_full_name_for_node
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


def renamed_string(node: cst.SimpleString, new: str, *, what: str = "key") -> cst.SimpleString:
    """`node` holding `new`, in its own quotes; `what` names it in the detail."""
    quote = node.quote
    if "\\" in new or "\n" in new or quote[0] in new:
        raise SiteDecision("unresolved", f"cannot write {what} {new!r} as a {quote} string literal")
    return node.with_changes(value=f"{node.prefix}{quote}{new}{quote}")


_STATUS_RANK: dict[SiteStatus, int] = {"not_present": 0, "applied": 1, "unresolved": 2}


def _worst(*statuses: SiteStatus) -> SiteStatus:
    """The worst of `statuses`: `unresolved` > `applied` > `not_present`."""
    return max(statuses, key=_STATUS_RANK.__getitem__)


def _settled(status: SiteStatus) -> SiteStatus:
    """`status`, unless a hook returned `unresolved` instead of raising: then raise, so
    the site's pending edits (another branch's, say) are discarded."""
    if status == "unresolved":
        raise SiteDecision("unresolved", "the codemod cannot prove the edit is safe")
    return status


def _shows_query(node: cst.CSTNode) -> bool:
    """Whether a string literal in `node` visibly holds a `?` (a URL with a query)."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, cst.SimpleString):
            value = current.evaluated_value
            if isinstance(value, str) and "?" in value:
                return True
        elif isinstance(current, cst.FormattedStringText) and "?" in current.value:
            return True
        stack.extend(current.children)
    return False


def is_keyword_name(key: str) -> bool:
    """Whether `key` can be written as a keyword argument (`dict(key=...)`) and still
    send `key`: an identifier, not a keyword or `__debug__`, and unchanged by the
    NFKC normalisation Python applies to identifiers."""
    return (
        key.isidentifier()
        and not keyword.iskeyword(key)
        and key != "__debug__"
        and unicodedata.normalize("NFKC", key) == key
    )


def method_name(call: cst.Call) -> str:
    if isinstance(call.func, cst.Attribute):
        return call.func.attr.value
    return call.func.value if isinstance(call.func, cst.Name) else ""


@dataclass
class _BindingIndex:
    stores: dict[str, list[tuple[int, cst.Name]]] = field(
        default_factory=dict[str, list[tuple[int, cst.Name]]]
    )
    """name -> (id of the store's scope, the stored `Name`)"""
    declared: dict[str, set[int]] = field(default_factory=dict[str, set[int]])
    """name -> ids of the scopes that declare it `global` or `nonlocal`"""


class PayloadAnalysis:
    """Finds the payload a call sends and walks it to the pointer's last segment.

    The walk is shared by the payload codemods: it looks up the call at a site, follows
    the `json=` / `data=` / `params=` argument (a dict literal, a `dict(...)` call, or a
    local name bound exactly once to one, whose other uses are checked), and walks the
    pointer's parent segments. Subclasses supply the edit through the hooks below;
    anything the walk cannot prove raises `SiteDecision("unresolved", ...)`. Hooks
    should signal unresolved the same way, by raising (with a detail); a returned
    `"unresolved"` is also safe: the site's edits are all discarded either way.

    Not to be confused with `payload_transforms._PayloadAnalysis`, which follows a
    webhook payload a handler *reads* (`payload_shape_change`); this one edits the
    payload a call *sends*.
    """

    follow_conditionals: bool = False
    """When True, `A if c else B` with both branches mappings counts as a mapping: the
    walk and edit run on both branches, and the worst status wins."""

    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        segments: list[str],
    ) -> None:
        self._module = wrapper.module
        self._positions = wrapper.resolve(PositionProvider)
        self._parents = wrapper.resolve(ParentNodeProvider)
        self._contexts = wrapper.resolve(ExpressionContextProvider)
        self._kwargs = kwargs
        self.parent_path = segments[:-1]
        self.key = segments[-1]
        self._calls = self._index_calls()
        self._binding_index: _BindingIndex | None = None

    # Hooks -----------------------------------------------------------------------

    def keys(self) -> frozenset[str]:
        """Last-level keys whose reads elsewhere make a local name unsafe."""
        return frozenset({self.key})

    def edit_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        """The edit inside the mapping `node` that holds the pointer's last segment.
        `extra_keys` means keys we cannot see may be added to it elsewhere. Signal
        unresolved by raising `SiteDecision` (a returned "unresolved" is also safe)."""
        raise NotImplementedError

    def on_store(
        self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits
    ) -> str:
        """`name[key] = v` / `del name[key]` (`key` is None when not a string literal):
        'applied' (edited), 'unknown' (adds keys we cannot see) or ''. Signal
        unresolved by raising `SiteDecision`."""
        raise NotImplementedError

    def on_missing_parent(self, segment: str, *, unknown: bool) -> SiteStatus:
        """The parent `segment` is absent; `unknown` means it may still be sent. Signal
        unresolved by raising `SiteDecision` (a returned "unresolved" is also safe)."""
        if unknown:
            raise SiteDecision("unresolved", f"cannot tell whether {segment!r} is sent")
        return "not_present"

    def on_no_argument(self, call: cst.Call, edits: NodeEdits) -> SiteStatus:
        """`call` passes none of the payload keywords. Signal unresolved by raising
        `SiteDecision` (a returned "unresolved" is also safe)."""
        self._check_call(call)
        return "not_present"

    def _check_call(self, call: cst.Call) -> None:
        """A call without a payload keyword may still pass one positionally or through
        `*args` / `**kwargs` (`requests.post(url, data)`, `Session.request(m, url, p)`)."""
        if any(arg.star for arg in call.args):
            raise SiteDecision("unresolved", "the payload may be passed through *args or **kwargs")
        positional = sum(1 for arg in call.args if arg.keyword is None)
        if positional > (2 if method_name(call) == "request" else 1):
            raise SiteDecision("unresolved", "a positional argument may carry the payload")

    # Walk ------------------------------------------------------------------------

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
        pending = NodeEdits()
        if not args:
            status = _settled(self.on_no_argument(call, pending))
            edits.nodes.update(pending.nodes)
            return status, ""
        statuses: list[SiteStatus] = []
        for kwarg, value in args:
            statuses.append(_settled(self._argument(kwarg, value, call, pending)))
        edits.nodes.update(pending.nodes)
        return ("applied", "") if "applied" in statuses else ("not_present", "")

    def url_shows_query(self, call: cst.Call) -> bool:
        """Whether the call's URL (a positional argument or `url=`) visibly holds a `?`:
        in a string literal in it, or in what a name it uses is bound to, followed
        through further names. A name's bindings are looked up in the scopes the call
        can see (enclosing functions and the module, and `global` stores elsewhere). A
        URL from a parameter, an import, an attribute or a function call is not
        visible."""
        pending: list[cst.CSTNode] = [
            a.value for a in call.args if a.keyword is None or a.keyword.value == "url"
        ]
        seen: set[str] = set()
        while pending:
            node = pending.pop()
            if _shows_query(node):
                return True
            for name in (n for n in (node, *_descendants(node)) if isinstance(n, cst.Name)):
                if name.value in seen or not self._is_reference(name):
                    continue
                seen.add(name.value)
                pending.extend(self._bound_to(name.value, call))
        return False

    def _visible_scopes(self, call: cst.Call) -> list[cst.CSTNode]:
        """The scopes a name in `call` resolves through: its own scope, the enclosing
        functions (a class body is visible only from directly inside it) and the
        module."""
        scopes: list[cst.CSTNode] = []
        current: cst.CSTNode = call
        while not isinstance(current, cst.Module):
            current = self._parents[current]
            if isinstance(current, _SCOPE_NODES) and not (
                isinstance(current, cst.ClassDef) and scopes
            ):
                scopes.append(current)
        scopes.append(current)
        return scopes

    def _bound_to(self, name: str, call: cst.Call) -> list[cst.CSTNode]:
        """What `name` may be bound to, as seen from `call`: the value of each store in a
        visible scope, or for a store we don't model (tuple unpacking, `for`, `with`)
        the expression it comes from."""
        index = self._bindings()
        visible = {id(scope) for scope in self._visible_scopes(call)}
        visible |= index.declared.get(name, set())
        return [
            self._binding_source(store)
            for scope, store in index.stores.get(name, [])
            if scope in visible
        ]

    def _bindings(self) -> _BindingIndex:
        """Every store of every name with its scope, and the scopes that declare a name
        `global` / `nonlocal` (their stores bind it elsewhere), built once per file."""
        if self._binding_index is None:
            index = _BindingIndex()
            for node, context in self._contexts.items():
                if isinstance(node, cst.Name) and context == ExpressionContext.STORE:
                    scope = id(self._scope_of(node))
                    index.stores.setdefault(node.value, []).append((scope, node))
            for node in self._parents:
                if isinstance(node, cst.Global | cst.Nonlocal):
                    scope = id(self._scope_of(node))
                    for item in node.names:
                        index.declared.setdefault(item.name.value, set()).add(scope)
            self._binding_index = index
        return self._binding_index

    def _binding_source(self, target: cst.Name) -> cst.CSTNode:
        """The expression a store of `target` takes its value from."""
        current: cst.CSTNode = target
        while not isinstance(current, cst.Module):
            current = self._parents[current]
            if isinstance(current, cst.Assign | cst.AugAssign | cst.NamedExpr):
                return current.value
            if isinstance(current, cst.AnnAssign):
                return current.value if current.value is not None else target
            if isinstance(current, cst.For | cst.CompFor):
                return current.iter
            if isinstance(current, cst.WithItem):
                return current.item
            if isinstance(current, cst.BaseStatement):
                break
        return target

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

    def _is_mapping(self, node: cst.BaseExpression) -> bool:
        if (
            self.follow_conditionals
            and isinstance(node, cst.IfExp)
            and self._is_mapping(node.body)
            and self._is_mapping(node.orelse)
        ):
            return True
        return isinstance(node, cst.Dict) or (
            isinstance(node, cst.Call)
            and isinstance(node.func, cst.Name)
            and node.func.value == "dict"
        )

    def _mapping(
        self,
        node: cst.BaseExpression,
        edits: NodeEdits,
        *,
        extra_keys: bool,
        path: Sequence[str] | None = None,
    ) -> SiteStatus:
        """Walk `node` down the pointer's parent path (or the rest of it, `path`), then
        edit the mapping holding the last segment. A conditional (only a mapping when
        `follow_conditionals`) is walked down both branches."""
        path = self.parent_path if path is None else path
        if isinstance(node, cst.IfExp):  # callers gate on _is_mapping (follow_conditionals)
            return _worst(
                self._mapping(node.body, edits, extra_keys=extra_keys, path=path),
                self._mapping(node.orelse, edits, extra_keys=extra_keys, path=path),
            )
        for depth, segment in enumerate(path):
            child, unknown = self._entry(node, segment)
            if child is None:
                return self.on_missing_parent(segment, unknown=unknown or extra_keys)
            if not self._is_mapping(child):
                raise SiteDecision("unresolved", f"{segment!r} is not a dict literal")
            if isinstance(child, cst.IfExp):
                return self._mapping(child, edits, extra_keys=False, path=path[depth + 1 :])
            node, extra_keys = child, False
        return self.edit_in(node, edits, extra_keys=extra_keys)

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
        indexed by keys other than `keys()`. Any other use (passed to a helper,
        aliased, a method call, used from a nested scope) could read or re-add the
        key, so the site is left for a human."""
        passed = {id(arg.value) for arg in call.args}
        keys = self.keys()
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
                    continue  # handled by on_store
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
        return _worst("applied" if extra == "applied" else "not_present", status)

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
        """Pass each `name[...] = ...` / `del name[...]` to `on_store`; 'applied',
        'unknown' (keys we can't see, including mutating method calls) or ''."""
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
            outcome = self.on_store(name, subscript_key(node), node, edits)
            if outcome == "applied":
                result = "applied"
            elif outcome == "unknown":
                result = result or "unknown"
        return result


class _RenameAnalysis(PayloadAnalysis):
    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        from_segments: list[str],
        to_key: str,
        location: Location,
    ) -> None:
        super().__init__(wrapper, kwargs=kwargs, segments=from_segments)
        self._from_key = from_segments[-1]
        self._to_key = to_key
        self._location = location

    def keys(self) -> frozenset[str]:
        """The old and new keys, and for a nested pointer the top-level parent: a read
        or store through `name["<parent>"]` could set the key where the walk cannot see
        it."""
        return frozenset({self._from_key, self._to_key, *self.parent_path[:1]})

    def _call(self, call: cst.Call, edits: NodeEdits) -> tuple[SiteStatus, str]:
        # The URL may send the old key too: renaming it in params= alone would leave it.
        if self._location == "request.query" and self.url_shows_query(call):
            raise SiteDecision("unresolved", "the URL already carries a query string")
        return super()._call(call, edits)

    def edit_in(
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
                    if not is_keyword_name(self._to_key):
                        raise SiteDecision(
                            "unresolved", f"{self._to_key!r} is not a keyword name for dict()"
                        )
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

    def on_store(
        self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits
    ) -> str:
        """Rename `name["<from>"] = ...`. Under a nested pointer, a store of the parent
        could set the key where the walk cannot see it."""
        if key is None:
            return "unknown"
        if self.parent_path:
            if key.evaluated_value == self.parent_path[0]:
                raise SiteDecision("unresolved", f"`{name}` sets {self.parent_path[0]!r} elsewhere")
            return ""
        if key.evaluated_value == self._to_key:
            raise SiteDecision("unresolved", f"`{name}` already gets {self._to_key!r}")
        if key.evaluated_value == self._from_key:
            edits.nodes[id(key)] = renamed_string(key, self._to_key)
            return "applied"
        return ""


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
        wrapper,
        kwargs=kwargs,
        from_segments=from_segments,
        to_key=to_segments[-1],
        location=location,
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


def from_imports(module: cst.Module) -> dict[str, str]:
    """Local name -> `m.NAME`, for each absolute `from m import NAME` at module level
    (an alias is skipped unless it keeps the name)."""
    found: dict[str, str] = {}
    for stmt in module.body:
        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for small in stmt.body:
            if not isinstance(small, cst.ImportFrom) or small.relative:
                continue
            if small.module is None or isinstance(small.names, cst.ImportStar):
                continue
            dotted = get_full_name_for_node(small.module)
            for alias in small.names:
                if isinstance(alias.name, cst.Name) and dotted:
                    local = alias.asname.name if alias.asname else alias.name
                    if isinstance(local, cst.Name) and local.value == alias.name.value:
                        found[local.value] = f"{dotted}.{alias.name.value}"
    return found


def module_file(repo_dir: Path, dotted: str) -> str | None:
    """The repo file defining the dotted module, if it is in `repo_dir`."""
    parts = dotted.split(".")
    for candidate in ("/".join(parts) + ".py", "/".join([*parts, "__init__.py"])):
        if (repo_dir / candidate).is_file():
            return candidate
    return None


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
