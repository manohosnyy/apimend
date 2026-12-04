"""Find webhook handlers by event-type dispatch (stdlib `ast`).

Static and conservative (design-doc decision 3). A handler is one of:

- a branch: `if`/`elif` whose test compares a type read with `==` (either side) to the
  event literal, or a `case "<event>":` of a `match` on a type read;
- a table entry: a dict literal `"<event>": <name>` whose name is a module-level `def`
  in the same file;
- a decorator registration: a decorator call whose first positional argument is the
  event literal.

A type read is `<v>["type"]`, `<v>.get("type")` or `<v>.type` (keys `type` and
`event_type`), or a name bound exactly once in the same function to one of those.
Anything else (imported table values, lambdas, header-based dispatch) gives no site;
for tables it gives a note instead.

Sites (decision 2) are 1-based: a function handler at its `def` keyword (`async` for
async defs), a branch at its comparison or its case pattern. Only whitespace, `if`,
`elif`, `case` and brackets can precede those on their line, so ast's byte offsets are
also character offsets there.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.tools.code_search import iter_python_sources
from apimend.tools.transforms import safe_path

HandlerStyle = Literal["branch", "table", "decorator"]

TYPE_KEYS = frozenset({"type", "event_type"})
_SELF_NAMES = frozenset({"self", "cls"})
_NO_PAYLOAD = "takes no payload parameter"
# Function handler styles that can land on the same `def`; the first listed wins.
_STYLE_PRIORITY: dict[HandlerStyle, int] = {"decorator": 0, "table": 1, "branch": 2}

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Scope = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda


class WebhookHandler(BaseModel):
    """One place in a module that handles a given webhook event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based
    column: int  # 1-based: the `def`/`async` keyword, the comparison, or the case pattern
    style: HandlerStyle
    event_var: str | None  # the payload's name in the handler scope
    function: str | None  # module-level function to call with the payload
    reason: str = ""  # why `function` is None

    @property
    def client(self) -> str:
        return f"webhook:{self.style}"


def find_webhook_handlers(root: Path, event: str) -> tuple[list[WebhookHandler], list[str]]:
    """Handlers of `event` under `root`, sorted by (file, line, column), and notes."""
    handlers: list[WebhookHandler] = []
    notes: list[str] = []
    for rel, source in iter_python_sources(root):
        found, found_notes = find_webhook_handlers_in_source(source, rel, event)
        handlers.extend(found)
        notes.extend(found_notes)
    return sorted(handlers, key=lambda h: (h.file, h.line, h.column)), notes


def handler_at(source: str, file: str, event: str, line: int, column: int) -> WebhookHandler | None:
    """The handler of `event` reported at (line, column) in `source`, or None."""
    handlers, _ = find_webhook_handlers_in_source(source, file, event)
    return next((h for h in handlers if (h.line, h.column) == (line, column)), None)


def handler_in_file(
    repo_dir: Path, file: str, event: str, line: int, column: int
) -> WebhookHandler | None:
    """`handler_at` on `repo_dir / file`; `ToolError` when the file can't be read."""
    path = safe_path(repo_dir, file)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read {file}: {exc}") from exc
    return handler_at(source, file, event, line, column)


def find_webhook_handlers_in_source(
    source: str, file: str, event: str
) -> tuple[list[WebhookHandler], list[str]]:
    """Handlers of `event` in one module (one per (line, column), sorted) and notes.

    Unparseable source gives `([], [])`.
    """
    if not event or event not in source:  # every style needs the event literal
        return [], []
    tree = _parse(source)
    if tree is None:
        return [], []
    return _Resolver(tree, file, event, _parents(tree)).run()


def find_webhook_handlers_by_event(
    source: str, file: str, events: Iterable[str]
) -> dict[str, list[WebhookHandler]]:
    """`find_webhook_handlers_in_source`'s handlers for each of `events`, parsing the
    module once. Events with no handler (or not in `source`) are left out."""
    wanted = sorted({event for event in events if event and event in source})
    tree = _parse(source) if wanted else None
    if tree is None:
        return {}
    parents = _parents(tree)
    found = {event: _Resolver(tree, file, event, parents).run()[0] for event in wanted}
    return {event: handlers for event, handlers in found.items() if handlers}


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    # Hostile sources (deep nesting, NUL bytes) exhaust or refuse the parser.
    except (SyntaxError, RecursionError, MemoryError, ValueError):
        return None


def _parents(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):  # iterative: no recursion on hostile depth
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents


class _Resolver:
    def __init__(
        self, tree: ast.Module, file: str, event: str, parents: dict[ast.AST, ast.AST]
    ) -> None:
        self.tree = tree
        self.file = file
        self.event = event
        self.parents = parents
        self.handlers: dict[tuple[int, int], WebhookHandler] = {}
        self.notes: list[tuple[int, int, str]] = []
        self._bindings: dict[_Scope, tuple[Counter[str], dict[str, ast.expr]]] = {}

    def run(self) -> tuple[list[WebhookHandler], list[str]]:
        module_defs: dict[str, _Function] = {}
        imported: set[str] = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if self._is_module_level(node):
                    previous = module_defs.get(node.name)
                    # The later definition is the one the module name ends up bound to.
                    if previous is None or _position(node) > _position(previous):
                        module_defs[node.name] = node
            elif isinstance(node, ast.Import | ast.ImportFrom):
                for alias in node.names:
                    imported.add(alias.asname or alias.name.split(".", 1)[0])

        for node in ast.walk(self.tree):
            if isinstance(node, ast.If):
                self._branch_if(node)
            elif isinstance(node, ast.Match):
                self._branch_match(node)
            elif isinstance(node, ast.Dict):
                self._table(node, module_defs, imported)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                self._decorators(node)

        handlers = [self.handlers[key] for key in sorted(self.handlers)]
        notes = [note for _, _, note in sorted(self.notes)]
        return handlers, notes

    # --- styles -------------------------------------------------------------------

    def _branch_if(self, node: ast.If) -> None:
        test = node.test
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            return
        if not isinstance(test.ops[0], ast.Eq):
            return
        left, right = test.left, test.comparators[0]
        if self._is_event(right):
            read = left
        elif self._is_event(left):
            read = right
        else:
            return
        payload = self._type_read(read, node)
        if payload is not None:
            self._add_branch(test, payload)

    def _branch_match(self, node: ast.Match) -> None:
        payload = self._type_read(node.subject, node)
        if payload is None:
            return
        for case in node.cases:
            pattern = case.pattern
            if isinstance(pattern, ast.MatchValue) and self._is_event(pattern.value):
                self._add_branch(pattern, payload)

    def _table(self, node: ast.Dict, module_defs: dict[str, _Function], imported: set[str]) -> None:
        for key, value in zip(node.keys, node.values, strict=True):
            if key is None or not self._is_event(key):
                continue
            prefix = f"{self.file}:{key.lineno}: routing table maps {self.event} to"
            if isinstance(value, ast.Name):
                function = module_defs.get(value.id)
                if function is not None:
                    self._add_function(function, "table")
                elif value.id in imported:
                    self._note(key, f"{prefix} imported name {value.id}; not followed")
                else:
                    self._note(
                        key,
                        f"{prefix} {value.id}, which is not a module-level function"
                        " in this file; not followed",
                    )
            elif isinstance(value, ast.Lambda):
                self._note(key, f"{prefix} a lambda; not followed")
            elif isinstance(value, ast.Attribute | ast.Call | ast.Subscript):
                self._note(key, f"{prefix} an expression; not followed")
            # Constants and other values: a lookup table, not a routing table.

    def _decorators(self, node: _Function) -> None:
        for decorator in node.decorator_list:
            if (
                isinstance(decorator, ast.Call)
                and decorator.args
                and self._is_event(decorator.args[0])
            ):
                self._add_function(node, "decorator")
                return

    # --- results ------------------------------------------------------------------

    def _add_branch(self, site: ast.expr | ast.pattern, payload: str) -> None:
        scope = self._scope(site)
        if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
            function, reason = None, "the branch is not inside a function"
        else:
            function, reason = self._callable(scope, payload)
        self._add(
            WebhookHandler(
                file=self.file,
                line=site.lineno,
                column=site.col_offset + 1,
                style="branch",
                event_var=payload,
                function=function,
                reason=reason,
            )
        )

    def _add_function(self, node: _Function, style: HandlerStyle) -> None:
        payload = _payload_parameter(node)
        if payload is None:
            function, reason = None, _NO_PAYLOAD
        else:
            function, reason = self._callable(node, payload)
        self._add(
            WebhookHandler(
                file=self.file,
                line=node.lineno,
                column=node.col_offset + 1,
                style=style,
                event_var=payload,
                function=function,
                reason=reason,
            )
        )

    def _add(self, handler: WebhookHandler) -> None:
        key = (handler.line, handler.column)
        existing = self.handlers.get(key)
        if existing is None or _STYLE_PRIORITY[handler.style] < _STYLE_PRIORITY[existing.style]:
            self.handlers[key] = handler

    def _note(self, at: ast.expr, note: str) -> None:
        self.notes.append((at.lineno, at.col_offset, note))

    # --- analysis -----------------------------------------------------------------

    def _is_event(self, node: ast.expr) -> bool:
        return isinstance(node, ast.Constant) and node.value == self.event

    def _type_read(self, node: ast.expr, at: ast.AST) -> str | None:
        """The payload name when `node` reads its event type, directly or via an alias."""
        direct = _direct_type_read(node)
        if direct is not None or not isinstance(node, ast.Name):
            return direct
        scope = self._scope(at)
        counts, single = self._scope_bindings(scope)
        value = single.get(node.id)
        if counts[node.id] != 1 or value is None:
            return None
        return _direct_type_read(value)

    def _scope_bindings(self, scope: _Scope) -> tuple[Counter[str], dict[str, ast.expr]]:
        """(how often each name is bound anywhere under `scope`, name -> value of each
        plain `name = value` that belongs to `scope` itself). Counting nested scopes too
        only ever hides an alias, never invents one."""
        cached = self._bindings.get(scope)
        if cached is not None:
            return cached
        counts: Counter[str] = Counter(_bound_names(scope))
        single: dict[str, ast.expr] = {}
        for node in ast.walk(scope):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if isinstance(target, ast.Name) and self._scope(node) is scope:
                single[target.id] = value
        self._bindings[scope] = (counts, single)
        return counts, single

    def _scope(self, node: ast.AST) -> _Scope:
        """The innermost function, class or lambda containing `node`, else the module."""
        current = self.parents.get(node)
        while current is not None:
            if isinstance(
                current, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda
            ):
                return current
            current = self.parents.get(current)
        return self.tree

    def _is_module_level(self, node: _Function) -> bool:
        return self._scope(node) is self.tree

    def _callable(self, node: _Function, payload: str) -> tuple[str | None, str]:
        """(name, "") when `node` can be called as `name(payload)`, else (None, reason)."""
        scope = self._scope(node)
        if isinstance(scope, ast.ClassDef):
            return None, f"{node.name} is a method"
        if scope is not self.tree:
            return None, f"{node.name} is a nested function"
        args = node.args
        positional = [*args.posonlyargs, *args.args]
        names = [a.arg for a in positional]
        if payload not in names:
            if payload in {a.arg for a in args.kwonlyargs}:
                return None, f"the payload is not a positional parameter of {node.name}"
            return None, f"the payload is not a parameter of {node.name}"
        required = len(positional) - len(args.defaults)
        if required > 1 or any(default is None for default in args.kw_defaults):
            return None, f"{node.name} needs more than one argument"
        if names[0] != payload:
            return None, f"the payload is not the first parameter of {node.name}"
        return node.name, ""


def _payload_parameter(node: _Function) -> str | None:
    """The first positional parameter, skipping a leading `self`/`cls`."""
    positional = [a.arg for a in (*node.args.posonlyargs, *node.args.args)]
    if positional and positional[0] in _SELF_NAMES:
        positional = positional[1:]
    return positional[0] if positional else None


def _direct_type_read(node: ast.expr) -> str | None:
    """`v["type"]`, `v.get("type", ...)` or `v.type` (or `event_type`) -> "v"."""
    receiver: ast.expr | None = None
    if isinstance(node, ast.Subscript) and _is_type_key(node.slice):
        receiver = node.value
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
        and _is_type_key(node.args[0])
    ):
        receiver = node.func.value
    elif isinstance(node, ast.Attribute) and node.attr in TYPE_KEYS:
        receiver = node.value
    if isinstance(receiver, ast.Name) and receiver.id not in _SELF_NAMES:
        return receiver.id
    return None


def _is_type_key(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value in TYPE_KEYS


def _bound_names(scope: ast.AST) -> Iterator[str]:
    """Every name any construct under `scope` binds (one item per binding)."""
    for node in ast.walk(scope):  # includes the scope's own parameters (`ast.arg`)
        if node is scope:
            continue
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            yield node.id
        elif isinstance(node, ast.arg):
            yield node.arg
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield node.name
        elif isinstance(node, ast.ExceptHandler):
            if node.name is not None:
                yield node.name
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                yield alias.asname or alias.name.split(".", 1)[0]
        elif isinstance(node, ast.MatchAs | ast.MatchStar) and node.name is not None:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            yield node.rest
        elif isinstance(node, ast.Global | ast.Nonlocal):
            yield from node.names


def _position(node: ast.stmt) -> tuple[int, int]:
    return node.lineno, node.col_offset
