"""What a call's URL argument stands for, when it is held in a variable.

The keyless scan resolves URLs written in the call (`http_resolver.url_template`). This
module adds URLs held in names, and only where one value is certain:

- a name bound exactly once in the call's function, to a string, an f-string or a module
  constant (below), and never declared `global` or `nonlocal` there;
- a module constant: a name bound exactly once in the whole module, by a top-level
  `NAME = "..."` (or `NAME: str = "..."`), never declared `global` anywhere;
- in an f-string, `{NAME}` (no conversion or format spec) where NAME is such a module
  constant and is not bound in the call's function, is replaced by the constant's text.

Anything else (a parameter, two assignments, a closure variable, an import, a call) stays
unresolved and is left to the LLM Analyst. Class bodies are skipped, as Python skips them
when a method looks a name up.
"""

from __future__ import annotations

import ast
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_UNBOUNDED = 1_000_000  # a `global` / `nonlocal` declaration: any number of bindings
# Longest URL text resolved or inlined: a URL argument, a constant or the result. Longer
# text is not a URL the resolver takes (`http_resolver.MAX_URL_SOURCE_CHARS`) and would
# only cost time.
MAX_VALUE_CHARS = 4096


def _children_in_scope(node: ast.AST) -> Iterator[ast.AST]:
    """Every node under `node` in its own scope: nested functions, lambdas and classes are
    yielded (they bind their name here) but not entered."""
    for child in ast.iter_child_nodes(node):
        yield child
        if not isinstance(child, _SCOPES):
            yield from _children_in_scope(child)


def _bindings(scope: ast.AST) -> Counter[str]:
    """How many times each name is bound in `scope` (a module or a function), counting
    every form of binding; a `global` or `nonlocal` name counts as unbounded."""
    counts: Counter[str] = Counter()
    if isinstance(scope, (*_FUNCTIONS, ast.Lambda)):
        args = scope.args
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg is not None:
                counts[arg.arg] += 1
    for node in _children_in_scope(scope):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            counts[node.id] += 1
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            counts[node.name] += 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                counts[alias.asname or alias.name.split(".", 1)[0]] += 1
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                counts[name] += _UNBOUNDED
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            counts[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            counts[node.rest] += 1
    return counts


def module_constants(module: ast.Module) -> dict[str, str]:
    """Names bound once in the whole module, by a top-level assignment of a plain string."""
    declared_global = {
        name for node in ast.walk(module) if isinstance(node, ast.Global) for name in node.names
    }
    counts = _bindings(module)
    constants: dict[str, str] = {}
    for stmt in module.body:
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.simple:
            target, value = stmt.target, stmt.value
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and len(value.value) <= MAX_VALUE_CHARS
            and counts[target.id] == 1
            and target.id not in declared_global
        ):
            constants[target.id] = value.value
    return constants


_Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


def function_chains(module: ast.Module, lines: Sequence[int]) -> dict[int, list[_Function]]:
    """For each line in `lines`, the functions (and lambdas) whose body holds it, outermost
    first. One walk of the module; each function finds its lines by bisection."""
    wanted = sorted(set(lines))
    chains: dict[int, list[_Function]] = {line: [] for line in wanted}
    functions = [
        node
        for node in ast.walk(module)
        if isinstance(node, (*_FUNCTIONS, ast.Lambda)) and node.end_lineno is not None
    ]
    # Outer functions start earlier (or at the same place, further left) than inner ones.
    for node in sorted(functions, key=lambda f: (f.lineno, f.col_offset)):
        start = node.lineno if isinstance(node, ast.Lambda) else node.body[0].lineno
        end = node.end_lineno or start
        for line in wanted[bisect_left(wanted, start) : bisect_right(wanted, end)]:
            chains[line].append(node)
    return chains


class FunctionNames:
    """One function's bindings, computed once however many calls it holds."""

    def __init__(self, function: _Function) -> None:
        self.counts = _bindings(function)
        self.assigned: dict[str, ast.expr | None] = {}
        for node in _children_in_scope(function):
            target: ast.expr | None = None
            value: ast.expr | None = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign):
                target, value = node.target, node.value
            if isinstance(target, ast.Name) and target.id not in self.assigned:
                self.assigned[target.id] = value


class Scope:
    """Name lookups as seen from one call site."""

    def __init__(self, constants: Mapping[str, str], functions: list[FunctionNames]) -> None:
        self._constants = constants
        self._functions = functions

    def constant(self, name: str) -> str | None:
        """The module constant `name` reaches, if no enclosing function binds it."""
        if any(f.counts[name] for f in self._functions):
            return None
        return self._constants.get(name)

    def local_value(self, name: str) -> ast.expr | None:
        """The one expression the innermost function binds `name` to, if that is the
        function's only binding of it and no outer function binds it too."""
        if not self._functions or self._functions[-1].counts[name] != 1:
            return None
        if any(f.counts[name] for f in self._functions[:-1]):
            return None
        return self._functions[-1].assigned.get(name)


def _inline(expr: ast.expr, scope: Scope) -> tuple[ast.expr, bool] | None:
    """`expr` as a string or f-string with module constants inlined, and whether anything
    changed; None if it is neither."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr, False
    if isinstance(expr, ast.Name):
        text = scope.constant(expr.id)
        return (ast.Constant(value=text), True) if text is not None else None
    if not isinstance(expr, ast.JoinedStr):
        return None
    changed = False
    size = 0
    values: list[ast.expr] = []
    for part in expr.values:
        if (
            isinstance(part, ast.FormattedValue)
            and part.conversion == -1
            and part.format_spec is None
            and isinstance(part.value, ast.Name)
            and (text := scope.constant(part.value.id)) is not None
        ):
            size += len(text)
            if size > MAX_VALUE_CHARS:
                return None
            values.append(ast.Constant(value=text))
            changed = True
        else:
            values.append(part)
    return ast.JoinedStr(values=values), changed


def url_values(source: str, calls: Sequence[tuple[int, str | None]]) -> list[str | None]:
    """For each `(line, url_source)`, the source text of the string or f-string the URL
    argument stands for, or None when it is written inline with nothing to inline or
    can't be resolved. `line` is the call's 1-based start line."""
    try:
        module = ast.parse(source)
    # Hostile sources exhaust the parser rather than fail to parse; null bytes raise.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [None for _ in calls]
    constants = module_constants(module)
    chains = function_chains(module, [line for line, _ in calls])
    names: dict[int, FunctionNames] = {}

    def scope(line: int) -> Scope:
        functions = chains.get(line, [])
        for f in functions:
            if id(f) not in names:
                names[id(f)] = FunctionNames(f)
        return Scope(constants, [names[id(f)] for f in functions])

    return [_value(scope, line, url_source) for line, url_source in calls]


def _value(scope_at: Callable[[int], Scope], line: int, url_source: str | None) -> str | None:
    if url_source is None or len(url_source) > MAX_VALUE_CHARS:
        return None
    try:
        expr = ast.parse(url_source.strip(), mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    scope = scope_at(line)
    resolved = False
    if isinstance(expr, ast.Name):
        local = scope.local_value(expr.id)
        if local is not None:
            expr, resolved = local, True
    inlined = _inline(expr, scope)
    if inlined is None:
        return None
    expr, changed = inlined
    if not (resolved or changed):
        return None
    try:
        text = ast.unparse(expr)
    except (ValueError, RecursionError):
        return None
    return text if len(text) <= MAX_VALUE_CHARS else None
