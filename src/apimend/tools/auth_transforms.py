"""Deterministic `change_auth_header` codemod (manifest spec §6, §11), with libcst.

It starts at the provider's call sites and follows each one's header sources: the call's
`headers=`, and for a call on a `requests.Session` / `httpx.Client` / `httpx.AsyncClient`
bound once in scope, the constructor's `headers=`, `NAME.headers.update(...)` and
`NAME.headers[key] = ...`. A source is a dict literal, a `dict(...)` call, a local name
bound once to one, or a call to a header function defined in the module or imported with
`from m import f` (followed one hop by `apply_change_auth_header`), whose returns are
such dicts.

In an entry for the header, only the visible scheme prefix of the value changes: the
leading `"<from_scheme> "` text of an f-string, a string literal, `"..." + expr`,
`"...".format(...)` or `"..." % expr`. The credential expression after it is never
touched, and nothing but the validated `to_scheme` / `to_header` is ever written. A
header function also called from code that is not a traced provider call is left alone.
A client that can send auth outside its headers (built with `auth=`, `transport=`,
`mounts=`, `event_hooks=` or `*` / `**` arguments, or whose `.auth`, `.mount`, `.hooks`
or `.event_hooks` is used) makes every site through it `unresolved`. Anything it cannot
see is `unresolved`, for a human (the LLM Fixer never takes a site this codemod refused).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeGuard

import libcst as cst
import libcst.matchers as m
from libcst.helpers import get_full_name_for_node
from libcst.metadata import ExpressionContext, MetadataWrapper

from apimend.errors import ToolError
from apimend.models import (
    AUTH_SCHEME_MAX,
    AUTH_SCHEME_PATTERN,
    HEADER_NAME_MAX,
    HEADER_NAME_PATTERN,
    SiteStatus,
)
from apimend.tools.code_search import MAX_SOURCE_BYTES, iter_python_files
from apimend.tools.transforms import (
    ApplyEdits,
    NodeEdits,
    PayloadAnalysis,
    SiteDecision,
    SiteEdit,
    from_imports,
    is_keyword_name,
    method_name,
    module_file,
    renamed_string,
    safe_path,
    subscript_key,
)

_CLIENTS = frozenset({"requests.Session", "requests.session", "httpx.Client", "httpx.AsyncClient"})
_SCOPES = (cst.FunctionDef, cst.ClassDef, cst.Lambda)
_HTTP_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options", "request", "send", "stream"}
)
_RANK: dict[SiteStatus, int] = {"not_present": 0, "applied": 1, "unresolved": 2}
# A client built with one of these, or whose attribute is used, can send auth that never
# shows in its headers (an auth object, transport, adapter or hook).
_HIDDEN_AUTH_KWARGS = ("auth", "transport", "mounts", "event_hooks")
_HIDDEN_AUTH_ATTRS = frozenset({"auth", "mount", "hooks", "event_hooks"})
_STORES = (ExpressionContext.STORE, ExpressionContext.DEL)
Position = tuple[int, int]


@dataclass(frozen=True)
class ImportedSource:
    """A header-building function imported with `from module import function`."""

    module: str
    function: str


@dataclass(frozen=True)
class AuthChange:
    """A validated `change_auth_header`: build it with `validated_change`."""

    header: str
    from_scheme: str
    to_scheme: str
    to_header: str | None


@dataclass(frozen=True)
class _Source:
    """An expression that may hold the header; with `key`, `NAME.headers[key] = value`."""

    value: cst.BaseExpression
    key: cst.SimpleString | None = None


class _HiddenAuth(SiteDecision):
    """The client can send auth the codemod cannot see: every site through it is
    `unresolved`, even one that sets the header itself (the client may override it)."""

    def __init__(self, detail: str) -> None:
        super().__init__("unresolved", detail)


@dataclass(frozen=True)
class _Plan:
    """A site's header sources: its own (`headers=`), and its client's. The client's are
    None for a client we cannot see, or the reason its headers cannot be used."""

    own: list[_Source]
    client: list[_Source] | SiteDecision | None


@dataclass
class _Outcome:
    status: SiteStatus = "not_present"
    detail: str = ""
    found: bool = False  # an entry for the header was seen
    edits: NodeEdits = field(default_factory=NodeEdits)


@dataclass
class _Trace(_Outcome):
    """One site, as far as its own file shows."""

    needs_entry: bool = False  # sent by a client we cannot see: only a found entry settles it
    helpers: list[str] = field(default_factory=list[str])  # header functions in this module
    imported: list[ImportedSource] = field(default_factory=list[ImportedSource])


def _worst(*statuses: SiteStatus) -> SiteStatus:
    worst: SiteStatus = "not_present"
    for status in statuses:
        worst = status if _RANK[status] > _RANK[worst] else worst
    return worst


def validated_change(
    header: str, from_scheme: str, to_scheme: str, to_header: str | None
) -> AuthChange:
    """The change, if every field matches its pattern. The values are not echoed: a
    manifest that fails here may carry a secret."""
    checks = [
        ("header", header, HEADER_NAME_PATTERN, HEADER_NAME_MAX),
        ("from_scheme", from_scheme, AUTH_SCHEME_PATTERN, AUTH_SCHEME_MAX),
        ("to_scheme", to_scheme, AUTH_SCHEME_PATTERN, AUTH_SCHEME_MAX),
    ]
    if to_header is not None:
        checks.append(("to_header", to_header, HEADER_NAME_PATTERN, HEADER_NAME_MAX))
    for name, value, pattern, limit in checks:
        if len(value) > limit or re.fullmatch(pattern, value) is None:
            raise ToolError(
                f"change_auth_header: {name} must match {pattern}, at most {limit} chars"
            )
    return AuthChange(header, from_scheme, to_scheme, to_header)


def _parse(source: str) -> MetadataWrapper:
    try:
        return MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as exc:
        raise ToolError(f"cannot parse source: {exc.message}") from exc


def _plain_imports(module: cst.Module) -> dict[str, str]:
    """Local name -> dotted module, for module-level `import a.b [as c]`."""
    found: dict[str, str] = {}
    for stmt in module.body:
        if not isinstance(stmt, cst.SimpleStatementLine):
            continue
        for small in stmt.body:
            if not isinstance(small, cst.Import):
                continue
            for alias in small.names:
                dotted = get_full_name_for_node(alias.name) or ""
                if alias.asname is not None and isinstance(alias.asname.name, cst.Name):
                    found[alias.asname.name.value] = dotted
                elif dotted:
                    found[dotted.split(".")[0]] = dotted.split(".")[0]
    return found


def prefix_literal(value: cst.BaseExpression) -> cst.SimpleString | cst.FormattedString | None:
    """The literal whose text starts `value`: the value itself, the left of `+` / `%`,
    or the receiver of `.format(...)`."""
    if isinstance(value, cst.SimpleString | cst.FormattedString):
        return value
    if isinstance(value, cst.BinaryOperation) and isinstance(value.operator, cst.Add | cst.Modulo):
        return prefix_literal(value.left)
    if (
        isinstance(value, cst.Call)
        and isinstance(value.func, cst.Attribute)
        and value.func.attr.value == "format"
        and isinstance(value.func.value, cst.SimpleString)
    ):
        return value.func.value
    return None


def leading_text(literal: cst.SimpleString | cst.FormattedString) -> str:
    """The literal's leading source text, as written (escapes are not decoded)."""
    if isinstance(literal, cst.SimpleString):
        if "b" in literal.prefix.lower():
            return ""
        quote = literal.quote
        return literal.value[len(literal.prefix) + len(quote) : -len(quote)]
    first = literal.parts[0] if literal.parts else None
    return first.value if isinstance(first, cst.FormattedStringText) else ""


def starts_with_scheme(text: str, scheme: str) -> bool:
    """Whether `text` starts with `"<scheme> "`, ignoring case."""
    return text[: len(scheme) + 1].lower() == f"{scheme.lower()} "


def with_scheme(
    literal: cst.SimpleString | cst.FormattedString, old: str, new: str
) -> cst.BaseExpression:
    """`literal` with its leading `"<old> "` text replaced by `"<new> "`; the rest of
    the literal, credential included, is kept as written."""
    rest = leading_text(literal)[len(old) + 1 :]
    if isinstance(literal, cst.SimpleString):
        quote, prefix = literal.quote, literal.value[: len(literal.prefix)]  # .prefix is lowered
        return literal.with_changes(value=f"{prefix}{quote}{new} {rest}{quote}")
    first = literal.parts[0]
    if not isinstance(first, cst.FormattedStringText):  # pragma: no cover - leading_text
        raise SiteDecision("unresolved", "the f-string does not start with text")
    return literal.with_changes(
        parts=[first.with_changes(value=f"{new} {rest}"), *literal.parts[1:]]
    )


class _HeaderAnalysis(PayloadAnalysis):
    """Traces header sources in one file. It reuses `PayloadAnalysis` for the call index,
    scopes and local-name bindings; its `edit_in` / `on_store` hooks edit header entries."""

    def __init__(self, wrapper: MetadataWrapper, change: AuthChange) -> None:
        super().__init__(wrapper, kwargs=("headers",), segments=[change.header])
        self._change = change
        self._hidden = f"cannot see where the {change.header} header comes from"
        self._keys = {change.header.lower(), (change.to_header or change.header).lower()}
        self._imports = from_imports(wrapper.module)
        self._plain = _plain_imports(wrapper.module)
        self._traced: set[int] = set()  # ids of the source expressions sites reach
        self.helper_refs: set[Position] = set()  # `f` in each traced `f()` source
        self._functions: dict[str, _Outcome] = {}
        self._found = False
        self._sites: set[Position] = set()

    # Sites -----------------------------------------------------------------------

    def trace(self, sites: Sequence[Position]) -> list[_Trace]:
        """Every site's sources first (so a name or function they share is known to be
        traced), then each source resolved."""
        self._sites = set(sites)
        found: list[_Plan | SiteDecision] = []
        for line, column in sites:
            call = self._calls.get((line, column))
            try:
                if call is None:
                    raise SiteDecision("unresolved", f"no call at {line}:{column}")
                plan = self._sources(call)
            except SiteDecision as outcome:
                found.append(outcome)
                continue
            client = plan.client if isinstance(plan.client, list) else []
            for source in (*plan.own, *client):
                self._traced.add(id(source.value))
                if isinstance(source.value, cst.Call) and isinstance(source.value.func, cst.Name):
                    self.helper_refs.add(self._start(source.value.func))
            found.append(plan)
        return [self._resolve_site(item) for item in found]

    def _resolve_site(self, item: _Plan | SiteDecision) -> _Trace:
        """The call's own sources first. When they set the header, the client's are not
        consulted: a call-level header overrides the client's in `requests` and `httpx`,
        and the client may also serve calls that are not the provider's."""
        if isinstance(item, SiteDecision):
            return _Trace(status=item.status, detail=item.detail)
        if isinstance(item.client, _HiddenAuth):
            return _Trace(status="unresolved", detail=item.client.detail)
        trace = _Trace()
        try:
            self._resolve_all(item.own, trace)
            if trace.found:
                return trace
            if isinstance(item.client, SiteDecision):
                raise item.client
            trace.needs_entry = item.client is None
            self._resolve_all(item.client or [], trace)
        except SiteDecision as outcome:
            return _Trace(status="unresolved", detail=outcome.detail)
        return trace

    def _resolve_all(self, sources: list[_Source], trace: _Trace) -> None:
        for source in sources:
            self._found = False
            trace.status = _worst(trace.status, self._resolve(source, trace))
            trace.found = trace.found or self._found

    def _sources(self, call: cst.Call) -> _Plan:
        """The call's header sources and its client's."""
        keywords = [a.keyword.value for a in call.args if a.keyword is not None]
        positional = sum(1 for a in call.args if a.keyword is None)
        if any(a.star for a in call.args) or (method_name(call) == "request" and positional > 4):
            raise SiteDecision("unresolved", f"{self._hidden}: arguments are passed indirectly")
        if "auth" in keywords:
            raise SiteDecision("unresolved", f"{self._hidden}: the call passes `auth=`")
        own = [_Source(a.value) for a in call.args if a.keyword and a.keyword.value == "headers"]
        client: list[_Source] | SiteDecision | None = []
        if isinstance(call.func, cst.Attribute):
            try:
                client = self._client_sources(call.func.value, call)
            except SiteDecision as decision:
                client = decision
        if not own and isinstance(client, SiteDecision):
            raise client
        if not own and not client:
            raise SiteDecision("unresolved", self._hidden)
        return _Plan(own, client)

    def _client_sources(self, receiver: cst.BaseExpression, call: cst.Call) -> list[_Source] | None:
        """The header sources of the client a `NAME.method(...)` call is made on: [] for
        a module API (`requests.get`), None for a client we cannot see."""
        if not isinstance(receiver, cst.Name):
            return None
        name = receiver.value
        nodes = self._in_scope(self._scope_of(call))
        stores = [n for n in nodes if self._is_name(n, name) and self._contexts.get(n) in _STORES]
        if not stores:
            return [] if name in self._plain else None
        ctor = self._client_ctor(stores[0]) if len(stores) == 1 else None
        if ctor is None or self._declared(name, nodes) or self._used_in_nested(name, nodes):
            return None
        keywords = {a.keyword.value for a in ctor.args if a.keyword is not None}
        for keyword in _HIDDEN_AUTH_KWARGS:
            if keyword in keywords:
                raise _HiddenAuth(f"{self._hidden}: `{name}` is built with `{keyword}=`")
        if any(a.star for a in ctor.args):
            raise _HiddenAuth(f"{self._hidden}: `{name}` is built with `*` / `**` arguments")
        sources = [
            _Source(a.value) for a in ctor.args if a.keyword and a.keyword.value == "headers"
        ]
        uses = [
            n
            for n in nodes
            if self._is_name(n, name) and self._contexts.get(n) == ExpressionContext.LOAD
        ]
        for node in uses:
            attr = self._parents[node]
            if (
                isinstance(attr, cst.Attribute)
                and attr.value is node
                and attr.attr.value in _HIDDEN_AUTH_ATTRS
            ):
                raise _HiddenAuth(
                    f"{self._hidden}: `{name}.{attr.attr.value}` can add auth outside the headers"
                )
        for node in uses:
            attr = self._parents[node]
            if not isinstance(attr, cst.Attribute) or attr.value is not node:
                raise SiteDecision("unresolved", f"{self._hidden}: `{name}` is used elsewhere")
            if attr.attr.value in _HTTP_METHODS and not self._is_site(attr):
                raise SiteDecision(
                    "unresolved", f"`{name}` also sends calls that are not the provider's"
                )
            if attr.attr.value == "headers":
                source = self._headers_use(attr, name)
                if source is not None:
                    sources.append(source)
        return sources

    def _is_site(self, func: cst.Attribute) -> bool:
        call = self._parents[func]
        if not isinstance(call, cst.Call) or call.func is not func:
            return False
        line, column = self._start(call)
        return (line, column + 1) in self._sites

    def _client_ctor(self, store: cst.Name) -> cst.Call | None:
        """The client constructor `NAME = <Client>(...)` / `with <Client>(...) as NAME`."""
        value = self._bound_value(store)
        parent = self._parents[store]
        if value is None and isinstance(parent, cst.AsName):
            item = self._parents[parent]
            value = item.item if isinstance(item, cst.WithItem) else None
        if not isinstance(value, cst.Call):
            return None
        full = get_full_name_for_node(value.func) or ""
        head, dot, rest = full.partition(".")
        qualified = self._imports.get(head) or self._plain.get(head, head)
        return value if f"{qualified}{dot}{rest}" in _CLIENTS else None

    def _headers_use(self, attr: cst.Attribute, name: str) -> _Source | None:
        """`NAME.headers.update(x)` -> x; `NAME.headers[k] = v` -> v under k; a read -> None."""
        parent = self._parents[attr]
        if isinstance(parent, cst.Attribute) and parent.attr.value == "update":
            call = self._parents[parent]
            if isinstance(call, cst.Call) and call.func is parent and len(call.args) == 1:
                arg = call.args[0]
                if arg.keyword is None and not arg.star:
                    return _Source(arg.value)
        if isinstance(parent, cst.Subscript) and parent.value is attr:
            context = self._contexts.get(parent)
            if context != ExpressionContext.STORE:
                return None
            key, value = subscript_key(parent), self._store_value(parent)
            if key is not None and value is not None:
                return _Source(value, key)
        raise SiteDecision("unresolved", f"cannot see what `{name}.headers` is set to")

    # Sources ---------------------------------------------------------------------

    def _resolve(self, source: _Source, trace: _Trace) -> SiteStatus:
        value, edits = source.value, trace.edits
        if source.key is not None:
            key = source.key.evaluated_value
            if not isinstance(key, str) or key.lower() not in self._keys:
                return "not_present"
            return self._header_entry(source.key, key, value, edits)
        if self._is_mapping(value):
            return self.edit_in(value, edits, extra_keys=False)
        if isinstance(value, cst.Name):
            return self._local_dict(value, edits)
        if isinstance(value, cst.Call) and isinstance(value.func, cst.Name):
            function = value.func.value
            if function in self._defs():
                trace.helpers.append(function)
                return "not_present"
            if function in self._imports:
                module, _, name = self._imports[function].rpartition(".")
                trace.imported.append(ImportedSource(module=module, function=name))
                return "not_present"
        raise SiteDecision("unresolved", self._hidden)

    def _defs(self) -> dict[str, cst.FunctionDef]:
        """Module-level functions defined exactly once."""
        defs = [s for s in self._module.body if isinstance(s, cst.FunctionDef)]
        names = [d.name.value for d in defs]
        return {d.name.value: d for d in defs if names.count(d.name.value) == 1}

    def function(self, name: str) -> _Outcome:
        """What the header function `name` returns (computed once per file)."""
        if name not in self._functions:
            outcome = _Outcome()
            try:
                self._found = False
                outcome.status = self._function(name, outcome.edits)
                outcome.found = self._found
            except SiteDecision as decision:
                outcome = _Outcome(status="unresolved", detail=decision.detail)
            self._functions[name] = outcome
        return self._functions[name]

    def _function(self, name: str, edits: NodeEdits) -> SiteStatus:
        definition = self._defs().get(name)
        if definition is None or definition.decorators:
            raise SiteDecision("unresolved", f"{self._hidden}: `{name}` is not a plain function")
        returns = [n for n in self._in_scope(definition) if isinstance(n, cst.Return)]
        values = [r.value for r in returns if r.value is not None]
        if not returns or len(values) != len(returns):
            raise SiteDecision("unresolved", f"{self._hidden}: `{name}` does not return a dict")
        self._traced.update(id(v) for v in values)
        status: SiteStatus = "not_present"
        for value in values:
            if self._is_mapping(value):
                status = _worst(status, self.edit_in(value, edits, extra_keys=False))
            elif isinstance(value, cst.Name):
                status = _worst(status, self._local_dict(value, edits))
            else:
                raise SiteDecision("unresolved", f"{self._hidden}: `{name}` does not return a dict")
        return status

    def _local_dict(self, node: cst.Name, edits: NodeEdits) -> SiteStatus:
        """A name bound once to a dict literal before `node`, with its `[key] = v` stores.
        Any other use of it (passed on, aliased, a method call) could change the header."""
        name = node.value
        scope = self._scope_of(node)
        nodes = self._in_scope(scope)
        stores = [n for n in nodes if self._is_name(n, name) and self._contexts.get(n) in _STORES]
        value = self._bound_value(stores[0]) if len(stores) == 1 else None
        if (
            value is None
            or not self._is_mapping(value)
            or self._start(stores[0]) > self._start(node)
            or self._declared(name, nodes)
            or self._used_in_nested(name, nodes)
        ):
            raise SiteDecision(
                "unresolved", f"`{name}` is not a dict literal bound once before use"
            )
        for other in nodes:
            if (
                self._is_name(other, name)
                and self._contexts.get(other) == ExpressionContext.LOAD
                and id(other) not in self._traced
                and not self._indexed(other)
            ):
                raise SiteDecision("unresolved", f"`{name}` is used elsewhere; it may change")
        extra = self._subscript_stores(name, nodes, edits)
        status = self.edit_in(value, edits, extra_keys=extra == "unknown")
        stored: SiteStatus = "applied" if extra == "applied" else "not_present"
        return _worst(stored, status)

    def _indexed(self, node: cst.Name) -> bool:
        parent = self._parents[node]
        return isinstance(parent, cst.Subscript) and parent.value is node

    def _is_name(self, node: cst.CSTNode, name: str) -> TypeGuard[cst.Name]:
        return isinstance(node, cst.Name) and node.value == name and self._is_reference(node)

    def _declared(self, name: str, nodes: list[cst.CSTNode]) -> bool:
        return any(
            isinstance(n, cst.Global | cst.Nonlocal) and any(i.name.value == name for i in n.names)
            for n in nodes
        )

    def _used_in_nested(self, name: str, nodes: list[cst.CSTNode]) -> bool:
        return any(isinstance(n, _SCOPES) and m.findall(n, m.Name(name)) for n in nodes)

    def _store_value(self, target: cst.Subscript) -> cst.BaseExpression | None:
        parent = self._parents[target]
        statement = self._parents[parent] if isinstance(parent, cst.AssignTarget) else None
        if isinstance(statement, cst.Assign) and len(statement.targets) == 1:
            return statement.value
        return None

    # Entries (the PayloadAnalysis hooks) -----------------------------------------

    def edit_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        entries: list[tuple[cst.SimpleString | cst.Name, str, cst.BaseExpression]] = []
        unknown = extra_keys
        if isinstance(node, cst.Dict):
            for element in node.elements:
                key = element.key if isinstance(element, cst.DictElement) else None
                text = key.evaluated_value if isinstance(key, cst.SimpleString) else None
                if isinstance(key, cst.SimpleString) and isinstance(text, str):
                    if text.lower() in self._keys:
                        entries.append((key, text, element.value))
                else:
                    unknown = True
        elif isinstance(node, cst.Call):
            for arg in node.args:
                if arg.keyword is None or arg.star:
                    unknown = True
                elif arg.keyword.value.lower() in self._keys:
                    entries.append((arg.keyword, arg.keyword.value, arg.value))
        if not entries and unknown:
            raise SiteDecision("unresolved", f"{self._hidden}: a ** spread or computed key")
        if len({text.lower() for _, text, _ in entries}) > 1:
            raise SiteDecision(
                "unresolved", f"both {self._change.header} and the new header are set"
            )
        statuses: list[SiteStatus] = [
            self._header_entry(key, text, value, edits) for key, text, value in entries
        ]
        return _worst(*statuses)

    def on_store(
        self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits
    ) -> str:
        if key is None:
            return "unknown"
        text, value = key.evaluated_value, self._store_value(store)
        if not isinstance(text, str) or text.lower() not in self._keys:
            return ""
        if self._contexts.get(store) == ExpressionContext.DEL:
            return ""
        if value is None:
            raise SiteDecision("unresolved", f"cannot see what `{name}[{text!r}]` is set to")
        return "applied" if self._header_entry(key, text, value, edits) == "applied" else ""

    def _header_entry(
        self,
        key: cst.SimpleString | cst.Name,
        text: str,
        value: cst.BaseExpression,
        edits: NodeEdits,
    ) -> SiteStatus:
        """Rewrite one header entry: the scheme prefix if it is the old one, the key if
        `to_header` is set. Already `to_scheme` (with the right key) is `not_present`."""
        self._found = True
        change = self._change
        literal = prefix_literal(value)
        leading = leading_text(literal) if literal is not None else ""
        rename = change.to_header is not None and text.lower() != change.to_header.lower()
        if literal is not None and starts_with_scheme(leading, change.to_scheme):
            if not rename:
                return "not_present"
        elif literal is not None and starts_with_scheme(leading, change.from_scheme):
            edits.nodes[id(literal)] = with_scheme(literal, change.from_scheme, change.to_scheme)
        else:
            raise SiteDecision(
                "unresolved",
                f"the {change.header} value does not visibly start with `{change.from_scheme} `",
            )
        if rename and change.to_header is not None:
            if isinstance(key, cst.SimpleString):
                edits.nodes[id(key)] = renamed_string(key, change.to_header, what="header")
            elif is_keyword_name(change.to_header):
                edits.nodes[id(key)] = cst.Name(change.to_header)
            else:
                raise SiteDecision("unresolved", f"{change.to_header!r} is not a dict() keyword")
        return "applied"

    # References (a header function shared with other calls) ----------------------

    @property
    def module(self) -> cst.Module:
        return self._module

    def names_elsewhere(self, function: str, *, defines: bool) -> bool:
        """Whether this file names `function` anywhere but a traced `function()` source:
        any other name, attribute, import alias or string literal equal to it. An
        unaliased `from m import function` and its definition (`defines`) don't count."""
        for node, parent in self._parents.items():
            if isinstance(node, cst.SimpleString) and node.evaluated_value == function:
                return True
            if not isinstance(node, cst.Name) or node.value != function:
                continue
            if self._start(node) in self.helper_refs:
                continue
            if defines and isinstance(parent, cst.FunctionDef) and parent.name is node:
                continue
            if isinstance(parent, cst.ImportAlias) and parent.name is node and not parent.asname:
                continue
            return True
        return False


_Loader = Callable[[str], "_HeaderAnalysis | None"]


def _settle(change: AuthChange, trace: _Trace, helpers: Sequence[_Outcome]) -> _Outcome:
    """A site's status from its own sources and the header functions they call."""
    status, detail, found = trace.status, trace.detail, trace.found
    for helper in helpers:
        if _RANK[helper.status] > _RANK[status]:
            detail = helper.detail
        status, found = _worst(status, helper.status), found or helper.found
    if status != "unresolved" and trace.needs_entry and not found:
        status, detail = "unresolved", f"cannot see where the {change.header} header comes from"
    return _Outcome(status=status, detail=detail if status == "unresolved" else "", found=found)


def _shared(function: str) -> _Outcome:
    return _Outcome(
        status="unresolved",
        detail=f"`{function}` also builds headers for calls that are not the provider's",
    )


def change_auth_header_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    header: str,
    from_scheme: str,
    to_scheme: str,
    to_header: str | None,
) -> tuple[str, list[SiteEdit], list[ImportedSource]]:
    """Rewrite the auth header the calls at each 1-based `(line, column)` send, in one
    file. A site whose header comes from another module is `unresolved` here, and the
    function is returned for `apply_change_auth_header` to follow."""
    change = validated_change(header, from_scheme, to_scheme, to_header)
    wrapper = _parse(source)
    analysis = _HeaderAnalysis(wrapper, change)
    edits = NodeEdits()
    results: list[SiteEdit] = []
    imported: list[ImportedSource] = []
    for (line, column), trace in zip(sites, analysis.trace(sites), strict=True):
        helpers = [_local_helper(analysis, name) for name in trace.helpers]
        outcome = _settle(change, trace, helpers)
        imported += [i for i in trace.imported if i not in imported]
        if trace.imported and outcome.status != "unresolved":
            names = ", ".join(f"`{i.module}.{i.function}`" for i in trace.imported)
            outcome = _Outcome(status="unresolved", detail=f"the header comes from {names}")
        if outcome.status != "unresolved":
            edits.nodes.update(trace.edits.nodes)
            for helper in helpers:
                edits.nodes.update(helper.edits.nodes)
        results.append(
            SiteEdit(line=line, column=column, status=outcome.status, detail=outcome.detail)
        )
    new = wrapper.module.visit(ApplyEdits(edits)).code if edits.nodes else source
    return new, results, imported


def _local_helper(analysis: _HeaderAnalysis, name: str) -> _Outcome:
    if analysis.names_elsewhere(name, defines=True):
        return _shared(name)
    return analysis.function(name)


def apply_change_auth_header(
    repo_dir: Path,
    *,
    sites: Sequence[tuple[str, int, int]],
    header: str,
    from_scheme: str,
    to_scheme: str,
    to_header: str | None,
) -> list[tuple[str, SiteEdit]]:
    """Rewrite the auth header at every `(file, line, column)` site of a change across
    the repo in one call, following imported header functions one hop. A header
    function rewritten once counts as `applied` for every site that reaches it."""
    results, _refused = apply_change_auth_header_tracking_refusals(
        repo_dir,
        sites=sites,
        header=header,
        from_scheme=from_scheme,
        to_scheme=to_scheme,
        to_header=to_header,
    )
    return results


def apply_change_auth_header_tracking_refusals(
    repo_dir: Path,
    *,
    sites: Sequence[tuple[str, int, int]],
    header: str,
    from_scheme: str,
    to_scheme: str,
    to_header: str | None,
) -> tuple[list[tuple[str, SiteEdit]], set[str]]:
    """`apply_change_auth_header`, also returning the files holding a header source the
    codemod refused (a shared or unreadable helper): a model edit must not take those
    either. The files come from the trace, so nothing parses the detail prose."""
    refused: set[str] = set()
    change = validated_change(header, from_scheme, to_scheme, to_header)
    sources: dict[str, str] = {}
    analyses: dict[str, _HeaderAnalysis | None] = {}

    def load(file: str) -> _HeaderAnalysis | None:
        if file not in analyses:
            try:
                sources[file] = safe_path(repo_dir, file).read_text(encoding="utf-8")
                analyses[file] = _HeaderAnalysis(_parse(sources[file]), change)
            except (OSError, UnicodeDecodeError, ToolError):
                analyses[file] = None
        return analyses[file]

    by_file: dict[str, list[Position]] = {}
    for file, line, column in sites:
        safe_path(repo_dir, file)
        by_file.setdefault(file, []).append((line, column))
    traces: dict[tuple[str, int, int], _Trace] = {}
    for file, positions in by_file.items():
        analysis = load(file)
        found = analysis.trace(positions) if analysis else None
        for index, (line, column) in enumerate(positions):
            missing = _Trace(status="unresolved", detail=f"cannot read or parse {file}")
            traces[(file, line, column)] = found[index] if found else missing

    helpers: dict[tuple[str, str], _Outcome] = {}

    def helper(target: str | None, function: str) -> tuple[str, _Outcome]:
        key = (target or "", function)
        if key not in helpers:
            analysis = load(target) if target else None
            outcome = analysis.function(function) if analysis else _Outcome("unresolved")
            if outcome.status != "unresolved" and _is_shared(
                repo_dir, target or "", function, load
            ):
                outcome = _shared(function)
            helpers[key] = outcome
        return key[0], helpers[key]

    edits: dict[str, NodeEdits] = {}
    results: list[tuple[str, SiteEdit]] = []
    for file, line, column in sites:
        trace = traces[(file, line, column)]
        reached = [helper(file, name) for name in trace.helpers]
        reached += [helper(module_file(repo_dir, i.module), i.function) for i in trace.imported]
        outcome = _settle(change, trace, [o for _, o in reached])
        refused.update(t for t, o in reached if t and o.status == "unresolved")
        if outcome.status == "unresolved" and not outcome.detail:
            outcome.detail = f"cannot see where the {change.header} header comes from"
        if outcome.status != "unresolved":
            edits.setdefault(file, NodeEdits()).nodes.update(trace.edits.nodes)
            for target, reached_outcome in reached:
                edits.setdefault(target, NodeEdits()).nodes.update(reached_outcome.edits.nodes)
        results.append(
            (file, SiteEdit(line=line, column=column, status=outcome.status, detail=outcome.detail))
        )
    for file, file_edits in edits.items():
        analysis = analyses.get(file)
        if analysis is None or not file_edits.nodes:
            continue
        new = analysis.module.visit(ApplyEdits(file_edits)).code
        if new != sources[file]:
            safe_path(repo_dir, file).write_text(new, encoding="utf-8")
    return results, refused


def _is_shared(repo_dir: Path, target: str, function: str, load: _Loader) -> bool:
    """Whether a file of the repo names `function` (defined in `target`) anywhere but as
    a header source traced from the provider's call sites. A file whose bytes hold the
    name but that cannot be read or parsed counts as a use."""
    needle = function.encode()
    for path in iter_python_files(repo_dir):
        file = path.relative_to(repo_dir).as_posix()
        try:
            if needle not in path.read_bytes():
                continue
            if path.stat().st_size > MAX_SOURCE_BYTES:
                return True
        except OSError:
            return True
        analysis = load(file)
        if analysis is None or analysis.names_elsewhere(function, defines=file == target):
            return True
    return False
