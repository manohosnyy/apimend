"""The `payload_shape_change` codemod for webhook handlers (design-doc decision 4).

Renames one key of a webhook payload, in place, where a handler reads it. The field's
path is `pointer + from`; its new key is the last segment of `pointer + to`, and both
must share a parent (a move is `unresolved`). The handler comes from
`webhook_resolver.handler_at`: a function handler is rewritten in its body, a branch
handler in the body of its `if`/`elif` or `case` only, so another event's branch that
reads the same field keeps it. The rest of a branch's function still runs for its
event, so a branch site is also `unresolved` when that shared code reads the field or
lets an ancestor of it escape; code that cannot run for the event is exempt: later
`elif`/`else` links and (unguarded) later `case`s of the branch's own dispatch, and
other-event `if` bodies and `case`s that dispatch on the same type read.

Inside that scope the codemod follows the payload variable, and aliases bound exactly
once in the enclosing function (or module) to a read of it, through string-literal
subscripts, `.get("k", ...)`, attribute access and `"k" in x`, and renames the key
that reaches the field. It changes nothing at a site, and reports it `unresolved`,
when an ancestor of the field escapes inside the scope (passed to a call, returned,
stored, iterated, spread, written to, method-called other than `.get`, used in a
nested function), a key on the path is computed, the payload variable is rebound, or
an alias of a payload read is bound more than once.
"""

from __future__ import annotations

import keyword
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import libcst as cst
from libcst.metadata import (
    Assignment,
    ComprehensionScope,
    ExpressionContext,
    ExpressionContextProvider,
    MetadataWrapper,
    ParentNodeProvider,
    PositionProvider,
    Scope,
    ScopeProvider,
)

from apimend.errors import ToolError
from apimend.models import SiteStatus
from apimend.tools.transforms import (
    ApplyEdits,
    NodeEdits,
    SiteDecision,
    SiteEdit,
    pointer_segments,
    renamed_string,
    safe_path,
    subscript_key,
)
from apimend.tools.webhook_resolver import (
    WebhookHandler,
    find_webhook_handlers_by_event,
    handler_at,
)

_KeyPath = tuple[str, ...]
_WRITES = (ExpressionContext.STORE, ExpressionContext.DEL)


def _unresolved(detail: str) -> SiteDecision:
    return SiteDecision("unresolved", detail)


def _literal(node: cst.BaseExpression) -> cst.SimpleString | None:
    if isinstance(node, cst.SimpleString) and isinstance(node.evaluated_value, str):
        return node
    return None


def _get_key(call: cst.Call) -> cst.SimpleString | None:
    """The literal key of `x.get("k", ...)`, else None."""
    first = call.args[0] if call.args else None
    if first is None or first.keyword is not None or first.star:
        return None
    return _literal(first.value)


def _bound_value(
    target: cst.CSTNode, parents: Mapping[cst.CSTNode, cst.CSTNode]
) -> tuple[cst.BaseExpression | None, bool]:
    """(value, whether `target` is its only target) of the binding `target` makes."""
    parent = parents.get(target)
    if isinstance(parent, cst.AssignTarget):
        statement = parents.get(parent)
        if isinstance(statement, cst.Assign):
            return statement.value, len(statement.targets) == 1
    if isinstance(parent, cst.AnnAssign) and parent.target is target:
        return parent.value, True
    if isinstance(parent, cst.NamedExpr) and parent.target is target:
        return parent.value, True
    return None, False


def _in_source_order(root: cst.CSTNode) -> list[cst.CSTNode]:
    found: list[cst.CSTNode] = []
    stack: list[cst.CSTNode] = [root]
    while stack:
        node = stack.pop()
        found.append(node)
        stack.extend(reversed(node.children))
    return found


@dataclass
class _Shared:
    """Code around a branch handler that runs for its event too: `root` minus the
    subtrees in `skip` and the other-event dispatches on `subject` (a type read)."""

    root: cst.CSTNode
    skip: set[int]
    subject: str | None


def _other_events(pattern: cst.MatchPattern, event: str) -> bool:
    """Whether a `case` pattern matches only string literals other than `event`."""
    if isinstance(pattern, cst.MatchOr):
        return all(_other_events(element.pattern, event) for element in pattern.patterns)
    if isinstance(pattern, cst.MatchValue):
        literal = _literal(pattern.value)
        return literal is not None and literal.evaluated_value != event
    return False


class _PayloadAnalysis:
    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        source: str,
        file: str,
        event: str,
        old: _KeyPath,
        to_key: str,
    ) -> None:
        self._module = wrapper.module
        self._parents = wrapper.resolve(ParentNodeProvider)
        self._contexts = wrapper.resolve(ExpressionContextProvider)
        self._scopes = wrapper.resolve(ScopeProvider)
        self._source = source
        self._file = file
        self._event = event
        self._old = old
        self._new = (*old[:-1], to_key)
        self._to_key = to_key
        self._positions = wrapper.resolve(PositionProvider)
        self._starts: dict[tuple[int, int], list[cst.CSTNode]] = {}
        for node, pos in self._positions.items():
            if isinstance(node, cst.FunctionDef | cst.Comparison | cst.MatchValue):
                self._starts.setdefault((pos.start.line, pos.start.column + 1), []).append(node)

    def site(self, line: int, column: int, edits: NodeEdits) -> SiteEdit:
        pending = NodeEdits()
        status: SiteStatus
        try:
            self._site(line, column, pending)
        except SiteDecision as decision:
            status, detail = decision.status, decision.detail
        else:
            status, detail = ("applied" if pending.nodes else "not_present"), ""
            edits.nodes.update(pending.nodes)
        return SiteEdit(line=line, column=column, status=status, detail=detail)

    # --- the handler ----------------------------------------------------------------

    def _site(self, line: int, column: int, edits: NodeEdits) -> None:
        handler = handler_at(self._source, self._file, self._event, line, column)
        if handler is None:
            raise _unresolved(f"no {self._event} handler at {line}:{column}")
        if handler.event_var is None:
            raise _unresolved(f"the handler {handler.reason or 'takes no payload parameter'}")
        region, scope, shared = self._region(handler)
        rewriter = _Handler(self, region, scope, handler.event_var)
        rewriter.rewrite(edits)
        if shared is not None:
            rewriter.check_shared(shared, f"outside the {self._event} branch")

    def _region(self, handler: WebhookHandler) -> tuple[cst.CSTNode, Scope, _Shared | None]:
        """(the code to rewrite, the scope the payload variable is bound in, and for a
        branch the rest of its function that can run for this event)."""
        for node in self._starts.get((handler.line, handler.column), []):
            parent = self._parents.get(node)
            if handler.style != "branch":
                if isinstance(node, cst.FunctionDef):
                    self._refuse_shared(node, handler)
                    return node.body, self._scope(node.body), None
            elif isinstance(parent, cst.If) and parent.test is node:
                shared = self._shared(parent, parent.body, self._dispatch(node)[0])
                if parent.orelse is not None:  # later elif/else: not run once this matched
                    shared.skip.add(id(parent.orelse))
                return parent.body, self._scope(parent), shared
            elif isinstance(parent, cst.MatchCase) and parent.pattern is node:
                match = self._parents.get(parent)
                subject = self.code(match.subject) if isinstance(match, cst.Match) else None
                shared = self._shared(parent, parent.body, subject)
                if isinstance(match, cst.Match) and parent.guard is None:
                    cases = list(match.cases)
                    shared.skip.update(id(case) for case in cases[cases.index(parent) + 1 :])
                return parent.body, self._scope(parent), shared
        raise _unresolved(
            f"cannot find the {self._event} handler at {handler.line}:{handler.column}"
        )

    def _shared(self, branch: cst.CSTNode, region: cst.CSTNode, subject: str | None) -> _Shared:
        """The function (or class body, or module) around `branch`, minus `region` and
        what dispatches on `subject` to another event (`if`/`elif` bodies, `case`s)."""
        node: cst.CSTNode | None = self._parents.get(branch)
        while node is not None and not isinstance(node, cst.FunctionDef | cst.ClassDef):
            if isinstance(node, cst.Module):
                break
            node = self._parents.get(node)
        root = node.body if isinstance(node, cst.FunctionDef | cst.ClassDef) else self._module
        return _Shared(root, {id(region)}, subject)

    def _refuse_shared(self, function: cst.FunctionDef, handler: WebhookHandler) -> None:
        """`unresolved` when the resolver also finds `function` handling another event:
        registered for it (table entry, decorator) or dispatching on it in its body.
        The fixture check runs only this event, so a shared rename would go unseen."""
        name = function.name.value
        candidates: set[str] = set()
        for node in _in_source_order(self._module):
            if (
                isinstance(node, cst.DictElement)
                and isinstance(node.value, cst.Name)
                and node.value.value == name
                and (key := _literal(node.key)) is not None
            ):
                candidates.add(str(key.evaluated_value))
        for node in _in_source_order(function):  # decorators and body
            if (
                isinstance(node, cst.SimpleString)
                and isinstance(node.evaluated_value, str)
                and self._may_name_an_event(node)
            ):
                candidates.add(node.evaluated_value)
        candidates.discard(self._event)
        body = self._positions[function.body]
        start = (body.start.line, body.start.column + 1)
        end = (body.end.line, body.end.column + 1)
        by_event = find_webhook_handlers_by_event(self._source, self._file, candidates)
        others = sorted(
            other
            for other, handlers in by_event.items()
            if any(
                (found.line, found.column) == (handler.line, handler.column)
                or (found.style == "branch" and start <= (found.line, found.column) <= end)
                for found in handlers
            )
        )
        if others:
            raise _unresolved(f"`{name}` also handles {', '.join(others)}")

    def _dispatch(self, test: cst.CSTNode) -> tuple[str | None, str | None]:
        """(subject, event) of a `subject == "event"` test (either side), else Nones."""
        if not isinstance(test, cst.Comparison) or len(test.comparisons) != 1:
            return None, None
        target = test.comparisons[0]
        if not isinstance(target.operator, cst.Equal):
            return None, None
        for literal, other in ((test.left, target.comparator), (target.comparator, test.left)):
            value = _literal(literal)
            if value is not None and _literal(other) is None:
                return self.code(other), str(value.evaluated_value)
        return None, None

    def shared_nodes(self, shared: _Shared) -> list[cst.CSTNode]:
        """The nodes of `shared`, in source order, that can run for this event."""
        skip = set(shared.skip)
        found: list[cst.CSTNode] = []
        stack: list[cst.CSTNode] = [shared.root]
        while stack:
            node = stack.pop()
            if id(node) in skip:
                continue
            if shared.subject is not None:
                if isinstance(node, cst.If):
                    subject, event = self._dispatch(node.test)
                    if subject == shared.subject and event != self._event:
                        skip.add(id(node.body))
                elif isinstance(node, cst.Match) and self.code(node.subject) == shared.subject:
                    skip.update(
                        id(case) for case in node.cases if _other_events(case.pattern, self._event)
                    )
            found.append(node)
            stack.extend(reversed(node.children))
        return found

    def _may_name_an_event(self, literal: cst.CSTNode) -> bool:
        """Whether the resolver could read `literal` as an event: a comparison operand,
        a `case` value, or an argument of a decorator call."""
        parent = self._parents.get(literal)
        if isinstance(parent, cst.Comparison | cst.ComparisonTarget | cst.MatchValue):
            return True
        call = self._parents.get(parent) if isinstance(parent, cst.Arg) else None
        return isinstance(call, cst.Call) and isinstance(self._parents.get(call), cst.Decorator)

    def _scope(self, node: cst.CSTNode) -> Scope:
        scope = self._scopes.get(node)
        if scope is None:
            raise _unresolved("cannot tell the scope of the handler")
        return scope

    # --- helpers for _Handler -------------------------------------------------------

    def code(self, node: cst.CSTNode) -> str:
        return self._module.code_for_node(node)

    @property
    def parents(self) -> Mapping[cst.CSTNode, cst.CSTNode]:
        return self._parents

    def is_written(self, node: cst.CSTNode) -> bool:
        return self._contexts.get(node) in _WRITES

    def scope_of(self, node: cst.CSTNode) -> Scope | None:
        return self._scopes.get(node)

    @property
    def old(self) -> _KeyPath:
        return self._old

    @property
    def new(self) -> _KeyPath:
        return self._new

    @property
    def pointer(self) -> str:
        """The renamed field's JSON pointer (`pointer + from`)."""
        return "".join("/" + key.replace("~", "~0").replace("/", "~1") for key in self._old)

    def renamed(self, key: cst.SimpleString | cst.Name) -> cst.CSTNode:
        if isinstance(key, cst.SimpleString):
            return renamed_string(key, self._to_key)
        if not self._to_key.isidentifier() or keyword.iskeyword(self._to_key):
            raise _unresolved(f"{self._to_key!r} is not an attribute name")
        return key.with_changes(value=self._to_key)


class _Handler:
    """One handler: its code (`region`) and the scope its payload variable lives in."""

    def __init__(self, analysis: _PayloadAnalysis, region: cst.CSTNode, scope: Scope, var: str):
        self._a = analysis
        self._region = region
        self._scope = scope
        self._var = var
        self._parents = analysis.parents
        self._roots: dict[str, _KeyPath] = {var: ()}
        self._binders: dict[str, cst.CSTNode] = {}
        self._ambiguous: dict[str, str] = {}

    def rewrite(self, edits: NodeEdits) -> None:
        if self._var not in self._scope.assignments:
            raise _unresolved(f"`{self._var}` is not bound in the handler's scope")
        if len(self._scope.assignments[self._var]) != 1:
            raise _unresolved(f"`{self._var}` is rebound")
        self._find_aliases()
        nodes = _in_source_order(self._region)
        inside = {id(node) for node in nodes}
        for node in nodes:
            if isinstance(node, cst.Name) and self._refers_to_binding(node):
                self._reference(node, inside, edits)

    def check_shared(self, shared: _Shared, where: str) -> None:
        """`unresolved` when code in `shared` (run for this event, left as is) reads the
        field or lets an ancestor of it escape: the rename would leave it stale."""
        for node in self._a.shared_nodes(shared):
            if not (isinstance(node, cst.Name) and self._refers_to_binding(node)):
                continue
            reads = NodeEdits()
            try:
                self._reference(node, None, reads)
            except SiteDecision as decision:
                raise _unresolved(f"{decision.detail} {where}") from None
            if reads.nodes:
                raise _unresolved(f"{self._a.pointer} is also read {where}")

    # --- aliases --------------------------------------------------------------------

    def _find_aliases(self) -> None:
        """Names bound once in the scope to a payload read; names bound to one more
        often (or alongside other targets) are ambiguous."""
        bindings: dict[str, list[cst.CSTNode]] = {}
        for assignment in self._scope.assignments:
            if assignment.name != self._var and isinstance(assignment, Assignment):
                bindings.setdefault(assignment.name, []).append(assignment.node)
        single: dict[str, tuple[cst.CSTNode, cst.BaseExpression]] = {}
        for name, targets in bindings.items():
            value, only = _bound_value(targets[0], self._parents)
            if len(targets) == 1 and only and value is not None:
                single[name] = (targets[0], value)
        changed = True
        while changed:  # aliases of aliases, in any order
            changed = False
            for name, (target, value) in single.items():
                if name not in self._roots and (path := self._path_of(value)) is not None:
                    self._roots[name], self._binders[name] = path, target
                    changed = True
        for name, targets in bindings.items():
            if name in self._roots:
                continue
            for target in targets:
                value, _ = _bound_value(target, self._parents)
                if value is not None and self._path_of(value) is not None:
                    self._ambiguous[name] = (
                        f"`{name}` is bound more than once"
                        if len(targets) > 1
                        else f"`{name}` is bound alongside other targets"
                    )

    def _path_of(self, node: cst.BaseExpression) -> _KeyPath | None:
        """The payload path `node` reads, when it is a chain of literal-key reads."""
        keys: list[str] = []
        current: cst.BaseExpression = node
        while True:
            if isinstance(current, cst.Name):
                base = self._roots.get(current.value)
                return None if base is None else (*base, *reversed(keys))
            if isinstance(current, cst.Subscript):
                key = subscript_key(current)
                if key is None:
                    return None
                keys.append(str(key.evaluated_value))
                current = current.value
            elif isinstance(current, cst.Call) and isinstance(current.func, cst.Attribute):
                key = _get_key(current) if current.func.attr.value == "get" else None
                if key is None:
                    return None
                keys.append(str(key.evaluated_value))
                current = current.func.value
            elif isinstance(current, cst.Attribute):
                keys.append(current.attr.value)
                current = current.value
            else:
                return None

    # --- references -----------------------------------------------------------------

    def _refers_to_binding(self, name: cst.Name) -> bool:
        """Whether `name` reads a tracked variable of the handler's scope (not a
        comprehension variable or local of a nested function that shadows it)."""
        if name.value not in self._roots and name.value not in self._ambiguous:
            return False
        scope = self._a.scope_of(name)
        if scope is None:
            return False
        accesses = [a for a in scope.accesses[name.value] if a.node is name]
        referents = {r for access in accesses for r in access.referents}
        return bool(referents) and all(r.scope is self._scope for r in referents)

    def _reference(self, name: cst.Name, inside: set[int] | None, edits: NodeEdits) -> None:
        """Rename the field where `name` reaches it. `inside`: the ids of the handler's
        nodes, to refuse an alias of the field bound outside them; None skips that."""
        if name.value in self._ambiguous:
            raise _unresolved(self._ambiguous[name.value])
        path = self._roots[name.value]
        old = self._a.old
        if path[: len(old)] == old:  # holds the field's value (or something in it)
            if (
                inside is not None
                and name.value in self._binders
                and id(self._binders[name.value]) not in inside
            ):
                raise _unresolved(f"`{name.value}` holds the field, read outside the handler")
            return
        if path != old[: len(path)]:
            return  # another part of the payload
        scope = self._a.scope_of(name)
        while isinstance(scope, ComprehensionScope):
            scope = scope.parent
        if scope is not self._scope:
            raise _unresolved(f"`{name.value}` is used in a nested scope")
        self._climb(name, path, edits)

    def _climb(self, node: cst.BaseExpression, path: _KeyPath, edits: NodeEdits) -> None:
        """Follow reads from `node`, an ancestor of the field, renaming the key that
        reaches it."""
        old = self._a.old
        while len(path) < len(old) and path == old[: len(path)]:
            step = self._step(node, path)
            if step is None:
                return
            key, key_node, following = step
            path = (*path, key)
            if path == self._a.new:
                raise _unresolved(f"the handler already reads {key!r}")
            if path == old:
                edits.nodes[id(key_node)] = self._a.renamed(key_node)
            if following is None:
                return
            node = following

    def _step(
        self, node: cst.BaseExpression, path: _KeyPath
    ) -> tuple[str, cst.SimpleString | cst.Name, cst.BaseExpression | None] | None:
        """How `node` is used: (key, key node, the read expression or None) for a read
        by key, None for a use that reads no key, else `unresolved`."""
        parent = self._parents.get(node)
        text = self._a.code(node)
        if isinstance(parent, cst.Subscript) and parent.value is node:
            if self._a.is_written(parent):
                raise _unresolved(f"`{self._a.code(parent)}` is written")
            key = subscript_key(parent)
            if key is None:
                raise _unresolved(f"a key of `{text}` is computed")
            return str(key.evaluated_value), key, parent
        if isinstance(parent, cst.Attribute) and parent.value is node:
            call = self._parents.get(parent)
            if isinstance(call, cst.Call) and call.func is parent:
                if parent.attr.value != "get":
                    raise _unresolved(f"`{text}` is method-called (`.{parent.attr.value}`)")
                literal = _get_key(call)
                if literal is None:
                    raise _unresolved(f"a key of `{text}` is computed")
                return str(literal.evaluated_value), literal, call
            if self._a.is_written(parent):
                raise _unresolved(f"`{self._a.code(parent)}` is written")
            return parent.attr.value, parent.attr, parent
        if isinstance(parent, cst.ComparisonTarget) and parent.comparator is node:
            comparison = self._parents.get(parent)
            if isinstance(parent.operator, cst.In | cst.NotIn) and isinstance(
                comparison, cst.Comparison
            ):
                index = list(comparison.comparisons).index(parent)
                left = (
                    comparison.left if index == 0 else comparison.comparisons[index - 1].comparator
                )
                literal = _literal(left)
                if literal is None:
                    raise _unresolved(f"a key of `{text}` is computed")
                return str(literal.evaluated_value), literal, None
            if isinstance(parent.operator, cst.Is | cst.IsNot):
                return None
        if self._reads_nothing(node, parent, path):
            return None
        raise _unresolved(f"`{text}` is {self._escape(node, parent)}")

    def _reads_nothing(self, node: cst.CSTNode, parent: cst.CSTNode | None, path: _KeyPath) -> bool:
        """Truthiness, identity, or binding a tracked alias: no key is read here."""
        if isinstance(parent, cst.Comparison) and parent.left is node:
            return all(isinstance(t.operator, cst.Is | cst.IsNot) for t in parent.comparisons)
        if isinstance(parent, cst.UnaryOperation) and isinstance(parent.operator, cst.Not):
            return True
        if isinstance(parent, cst.If | cst.While | cst.IfExp) and parent.test is node:
            return True
        target: cst.CSTNode | None = None
        if isinstance(parent, cst.Assign) and parent.value is node and len(parent.targets) == 1:
            target = parent.targets[0].target
        elif isinstance(parent, cst.AnnAssign | cst.NamedExpr) and parent.value is node:
            target = parent.target
        return (
            isinstance(target, cst.Name)
            and self._binders.get(target.value) is target
            and self._roots[target.value] == path
        )

    @staticmethod
    def _escape(node: cst.CSTNode, parent: cst.CSTNode | None) -> str:
        if isinstance(parent, cst.Arg):
            return "spread" if parent.star else "passed to a call"
        if isinstance(parent, cst.StarredElement | cst.StarredDictElement):
            return "spread"
        if isinstance(parent, cst.Return):
            return "returned"
        if isinstance(
            parent,
            cst.Assign
            | cst.AnnAssign
            | cst.AugAssign
            | cst.NamedExpr
            | cst.Element
            | cst.DictElement,
        ):
            return "stored"
        if isinstance(parent, cst.For | cst.CompFor) and parent.iter is node:
            return "iterated"
        return "used in a way the codemod cannot follow"


def payload_shape_change_in_source(
    source: str,
    *,
    file: str,
    event: str,
    sites: Sequence[tuple[int, int]],
    pointer: str,
    from_pointer: str,
    to_pointer: str,
) -> tuple[str, list[SiteEdit]]:
    """Rename the payload key `pointer + from_pointer` in the `event` handlers reported
    at each 1-based `(line, column)` of `file` (decision 2 sites)."""
    base = pointer_segments(pointer)
    old = (*base, *pointer_segments(from_pointer))
    new = (*base, *pointer_segments(to_pointer))
    try:
        wrapper = MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as exc:
        raise ToolError(f"cannot parse source: {exc.message}") from exc
    if old[:-1] != new[:-1]:
        detail = f"{from_pointer} -> {to_pointer} moves the field to another object"
        return source, [
            SiteEdit(line=line, column=column, status="unresolved", detail=detail)
            for line, column in sites
        ]
    analysis = _PayloadAnalysis(
        wrapper, source=source, file=file, event=event, old=old, to_key=new[-1]
    )
    edits = NodeEdits()
    results = [analysis.site(line, column, edits) for line, column in sites]
    if not edits.nodes:
        return source, results
    return wrapper.module.visit(ApplyEdits(edits)).code, results


def apply_payload_shape_change(
    repo_dir: Path,
    file: str,
    *,
    event: str,
    sites: Sequence[tuple[int, int]],
    pointer: str,
    from_pointer: str,
    to_pointer: str,
) -> list[SiteEdit]:
    """`payload_shape_change_in_source` on `repo_dir / file`, written back only if it
    changed."""
    path = safe_path(repo_dir, file)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read {file}: {exc}") from exc
    new_source, results = payload_shape_change_in_source(
        source,
        file=file,
        event=event,
        sites=sites,
        pointer=pointer,
        from_pointer=from_pointer,
        to_pointer=to_pointer,
    )
    if new_source != source:
        path.write_text(new_source, encoding="utf-8")
    return results
