"""Which fields `obj.save()` sends: stripe-python sends the attributes set on the object
since it was fetched or last saved.

Read from Python's `ast`, in the function (or module body) that holds the call. Checked on
stripe-python 17.2.0, these count as sent:

- `obj.x = ...`, `obj["x"] = ...`, `obj.update({"x": ...})`, `setattr(obj, "x", ...)`;
- a change inside an object it holds, also through a name: `obj.x.y = ...`,
  `obj.x.update(...)`, `a = obj.x` then `a.y = ...`;
- not the id, the request options (`obj.api_key = ...`), nor a list changed in place.

Only what can run before the call counts: what stands above it, or anywhere in a loop around
it. A new object assigned to the name, or an earlier `save()` / `refresh()`, starts again
when it always runs before the call.

The fields are complete only when the name is bound in that scope and every other use of it
is one that can't set a field: passed to a function, given another name, used in a nested
function or under a computed key, the object may hold more than the source shows.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from typing import NamedTuple, cast

from apimend.tools.url_values import children_in_scope

_OPTIONS = frozenset({"api_key", "stripe_account", "stripe_context", "stripe_version"})
_STARTS_AGAIN = frozenset({"save", "refresh"})
_SETTERS = frozenset({"update", "setdefault"})
_READERS = frozenset({"hasattr", "isinstance", "print", "repr", "str"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_LOOPS = (
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)
# Each save of an object reads every use of it in the scope. Past this many reads (say 100
# saves and 200 uses) its saves are not told apart: hostile sources would cost minutes.
_MAX_READS = 20_000

_Position = tuple[int, int]  # line and byte column
_Block = tuple[int, str]  # the statement list a statement is in: its owner and field
_Reference = ast.Name | ast.Attribute | ast.Subscript
_START: _Position = (0, 0)
_NOTHING: frozenset[str] = frozenset()


class SavedFields(NamedTuple):
    names: frozenset[str]  # fields the source shows the call may send
    complete: bool  # it can send no other


class _Use(NamedTuple):
    """One occurrence of a name and what is read from it: `c.x["y"]`, with ("x", "y")."""

    node: _Reference  # the whole expression
    path: tuple[str | None, ...]  # None for a key that is no string literal


class _Around(NamedTuple):
    """What a call stands in."""

    blocks: dict[_Block, _Position]  # each statement list, with where the call's part starts
    loops: list[ast.AST]


class SavedObjects:
    """The objects of one scope (a function or a module) that it calls `save()` on."""

    def __init__(self, scope: ast.AST) -> None:
        self._parents: dict[int, ast.AST] = {}
        self._blocks: dict[int, _Block] = {}
        self._nested: dict[str, list[ast.AST]] = {}  # the inner scopes that mention a name
        names: list[ast.Name] = []
        for node in (scope, *children_in_scope(scope)):
            if node is not scope and isinstance(node, _SCOPES):
                for name in {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}:
                    self._nested.setdefault(name, []).append(node)
                continue
            if isinstance(node, ast.Name):
                names.append(node)
            for child in ast.iter_child_nodes(node):
                self._parents[id(child)] = node
            for field, value in ast.iter_fields(node):
                for child in cast("list[object]", value) if isinstance(value, list) else ():
                    if isinstance(child, ast.stmt):
                        self._blocks[id(child)] = (id(node), field)
        self._uses: dict[str, list[_Use]] = {}
        for name in names:
            self._uses.setdefault(name.id, []).append(self._use(name))
        self._changed = {name for name, uses in self._uses.items() if any(map(self._changes, uses))}
        self._of: dict[tuple[str, int], dict[tuple[str | None, ...], list[_Use]]] = {}
        self._crowded: dict[tuple[str, ...], SavedFields | None] = {}

    def fields(self, call: ast.Call, base: Sequence[str]) -> SavedFields:
        """What `call`, a `save()` on the dotted name `base` in this scope, sends."""
        key, below = tuple(base), tuple(base[1:])
        uses = self._uses_of(base[0], below)
        inner = self._nested.get(base[0], []) if not below else []
        if key not in self._crowded:
            saves = sum(use.path == ("save",) for use in uses)
            self._crowded[key] = None
            if saves * (len(uses) + len(inner)) > _MAX_READS:
                shown = (self._set_by(use)[0] for use in uses)
                self._crowded[key] = SavedFields(_NOTHING.union(*shown), complete=False)
        crowded = self._crowded[key]
        if crowded is not None:
            return crowded
        around = self._around(call)
        new = clean = _START  # the latest new object, and the latest with no change to send
        for use in uses:
            statement, fresh = self._starts_again(use, key)
            if statement is None or not self._always_before(statement, around):
                continue
            clean = max(clean, _end(statement))
            new = max(new, _end(statement)) if fresh else new
        names: set[str] = set()
        # An attribute (`self.customer`) may be changed from anywhere.
        complete = not below
        for use in uses:
            found, known = self._set_by(use)
            if found and _runs_before(use.node, call, around, clean):
                names |= found
            # Whatever took the object before an earlier save may still change it.
            if not known and _runs_before(use.node, call, around, new):
                complete = False
        if any(_runs_before(scope, call, around, new) for scope in inner):
            complete = False
        return SavedFields(frozenset(names), complete)

    # Uses of a name ----------------------------------------------------------------

    def _uses_of(self, name: str, below: tuple[str, ...]) -> list[_Use]:
        """The uses of `name.<below>`, with what is read from it. Grouped once per depth, so
        thousands of objects under one name each read only their own."""
        depth = len(below)
        if (name, depth) not in self._of:
            grouped = self._of[(name, depth)] = {}
            for use in self._uses.get(name, []):
                if len(use.path) >= depth:
                    own = _Use(use.node, use.path[depth:])
                    grouped.setdefault(use.path[:depth], []).append(own)
        return self._of[(name, depth)].get(below, [])

    def _use(self, name: ast.Name) -> _Use:
        node: _Reference = name
        path: list[str | None] = []
        while True:
            parent = self._parents.get(id(node))
            if isinstance(parent, ast.Attribute):
                path.append(parent.attr)
            elif isinstance(parent, ast.Subscript) and parent.value is node:
                path.append(_text(parent.slice))
            else:
                return _Use(node, tuple(path))
            node = parent

    def _call_of(self, use: _Use) -> ast.Call | None:
        parent = self._parents.get(id(use.node))
        return parent if isinstance(parent, ast.Call) and parent.func is use.node else None

    def _changes(self, use: _Use) -> bool:
        """Whether `use` sets something in the object."""
        if not use.path or isinstance(use.node.ctx, ast.Del):
            return False
        stored = isinstance(use.node.ctx, ast.Store)
        return stored or (use.path[-1] in _SETTERS and self._call_of(use) is not None)

    def _set_by(self, use: _Use) -> tuple[frozenset[str], bool]:
        """The fields `use` sets, and whether it can set no other."""
        if isinstance(use.node.ctx, ast.Del):
            return _NOTHING, True
        parent = self._parents.get(id(use.node))
        if not use.path:
            if isinstance(use.node.ctx, ast.Store):
                return _NOTHING, self._only_name(use.node, parent)
            return self._whole(use.node, parent)
        call = self._call_of(use)
        if len(use.path) == 1 and call is not None:
            method = use.path[0]
            if method in _SETTERS:
                return _set_by_call(call, method)
            return _NOTHING, method is not None and not method.startswith("_")
        if self._changes(use):
            return _field(use.path[0])
        if use.path[0] in _SETTERS:
            return _NOTHING, False  # `change = c.update`
        if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            if any(isinstance(t, ast.Name) and t.id in self._changed for t in targets):
                return _field(use.path[0])
        return _NOTHING, True

    def _only_name(self, node: ast.expr, parent: ast.AST | None) -> bool:
        """Whether the binding of `node` gives the object no other name."""
        if isinstance(parent, ast.Assign):
            return len(parent.targets) == 1
        if isinstance(parent, ast.NamedExpr):
            return self._only_read(parent, self._parents.get(id(parent)))
        return isinstance(parent, ast.AnnAssign)

    def _whole(self, node: ast.expr, parent: ast.AST | None) -> tuple[frozenset[str], bool]:
        """`_set_by` for the object itself, read as a value."""
        if (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and parent.func.id == "setattr"
            and parent.args[:1] == [node]
            and len(parent.args) == 3
        ):
            return _field(_text(parent.args[1]))
        return _NOTHING, self._only_read(node, parent)

    def _only_read(self, node: ast.expr, parent: ast.AST | None) -> bool:
        """Whether `node`'s value goes nowhere that could change it later in this scope."""
        while isinstance(parent, ast.BoolOp):
            node, parent = parent, self._parents.get(id(parent))
        if isinstance(parent, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            return parent.test is node
        if isinstance(node, ast.BoolOp):
            return isinstance(parent, ast.UnaryOp)
        if isinstance(parent, ast.Call):
            return isinstance(parent.func, ast.Name) and parent.func.id in _READERS
        return isinstance(
            parent, (ast.Compare, ast.UnaryOp, ast.FormattedValue, ast.Return, ast.Expr)
        )

    # What runs before a call -------------------------------------------------------

    def _around(self, call: ast.Call) -> _Around:
        blocks: dict[_Block, _Position] = {}
        loops: list[ast.AST] = []
        node: ast.AST | None = call
        while node is not None:
            if isinstance(node, ast.stmt) and id(node) in self._blocks:
                blocks[self._blocks[id(node)]] = _begin(node)
            if isinstance(node, _LOOPS):
                loops.append(node)
            node = self._parents.get(id(node))
        return _Around(blocks, loops)

    def _starts_again(self, use: _Use, base: tuple[str, ...]) -> tuple[ast.stmt | None, bool]:
        """The statement after which the object has no change to send, when `use` is in one,
        and whether it is a new object."""
        parent = self._parents.get(id(use.node))
        if use.path:
            statement = self._parents.get(id(parent)) if self._call_of(use) is not None else None
            again = len(use.path) == 1 and use.path[0] in _STARTS_AGAIN
            return (statement if again and isinstance(statement, ast.Expr) else None), False
        if (
            not isinstance(use.node.ctx, ast.Store)
            or not isinstance(parent, (ast.Assign, ast.AnnAssign))
            or parent.value is None
        ):
            return None, False
        own = _own_method(parent.value, base)
        if own is None:
            return parent, self._only_name(use.node, parent)
        return (parent if own in _STARTS_AGAIN else None), False

    def _always_before(self, statement: ast.stmt, around: _Around) -> bool:
        block = self._blocks.get(id(statement))
        return block in around.blocks and _begin(statement) < around.blocks[block]


def _runs_before(node: ast.AST, call: ast.Call, around: _Around, start: _Position) -> bool:
    """Whether `node` may run between `start` and `call`: it stands there, or in a loop
    around the call that begins after `start`."""
    at = _begin(node)
    if start <= at < _end(call):
        return True
    return any(start <= _begin(loop) <= at < _end(loop) for loop in around.loops)


def _own_method(value: ast.expr, base: tuple[str, ...]) -> str | None:
    """`save` when `value` is `<base>.save(...)`: the object itself, not a new one."""
    if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute):
        return None
    node, parts = value.func.value, list[str]()
    while isinstance(node, ast.Attribute) and len(parts) < len(base):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or (node.id, *reversed(parts)) != base:
        return None
    return value.func.attr


def _set_by_call(call: ast.Call, method: str) -> tuple[frozenset[str], bool]:
    """The fields `obj.update({...})` or `obj.setdefault("x", ...)` sets."""
    if method == "setdefault":
        return _field(_text(call.args[0]) if call.args else None)
    keys = [keyword.arg for keyword in call.keywords]
    for arg in call.args:
        keys += [_text(key) for key in arg.keys] if isinstance(arg, ast.Dict) else [None]
    return frozenset(k for k in keys if k is not None), None not in keys


def _field(name: str | None) -> tuple[frozenset[str], bool]:
    if name is None:
        return _NOTHING, False
    sent = name != "id" and name not in _OPTIONS and not name.startswith("_")
    return (frozenset({name}) if sent else _NOTHING), True


def _text(node: ast.expr | None) -> str | None:
    """The value of a string literal; None for anything else (a dict's `**` has no key)."""
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _begin(node: ast.AST) -> _Position:
    return getattr(node, "lineno", 0), getattr(node, "col_offset", 0)


def _end(node: ast.AST) -> _Position:
    return getattr(node, "end_lineno", None) or 0, getattr(node, "end_col_offset", None) or 0
