"""Which top-level request-body fields a call sends.

A change to one body field (removed, retyped, narrowed) reaches only the calls that may
send it. This module reads, from Python's `ast`, the top-level keys of a call's body when
the source shows all of them, and None otherwise. `Fields.sure` are always sent;
`Fields.maybe` may also be:

- an HTTP call (`requests`/`httpx` style): the keys of a dict literal passed as `json=`
  or `data=`, directly, through `json.dumps(...)`, or through a name the call's function
  binds once to a dict literal (`url_values` binding rules) and otherwise uses only in
  this call and in `name["key"] = ...` stores, whose keys may be sent (they are often
  under an `if`). A call with no body argument sends no field. Positional data,
  `content=`, `files=`, a `**` in the dict, a non-literal key or any other expression or
  use of the name make the body unknown;
- an SDK call: its keyword argument names (a trailing `_`, as in `from_`, dropped), since
  SDKs send their keyword arguments as body fields, plus the keys of a `**name` read by
  the same rules as `json=name`; a `*`, or a `**` of anything else, makes it unknown;
- a call on an object an SDK call returned (`intent.confirm(...)`, or chained to that call):
  the same;
- a call on a `StripeClient`: the keys of its `params` argument (by keyword or position),
  read by the same rules as `json=`. No `params` sends no field.

A form key keeps its top-level name: `payment_method_types[0]` counts as
`payment_method_types`. Unknown means the caller keeps the site: a missed breakage costs
more than a site the fix finds nothing to change in.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Literal, NamedTuple

from apimend.tools.url_values import FunctionNames, function_chains

_Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda

CallStyle = Literal["verb", "generic", "sdk", "chained", "params", "id_params"]
# The positional arguments an HTTP call may have before its body would be one: `post(url)`,
# `request(method, url)`.
_POSITIONAL = {"verb": 1, "generic": 2}
# Where a `StripeClient` method takes its `params`: first, or after the object's id.
_PARAMS_AT = {"params": 0, "id_params": 1}
_BODY_ARGS = frozenset({"json", "data"})
_OPAQUE_BODY_ARGS = frozenset({"content", "files"})
_NEWLINE = re.compile(r"\r\n|\r|\n")


class Fields(NamedTuple):
    sure: frozenset[str]
    maybe: frozenset[str] = frozenset()


Keys = Fields | None
# A dict literal a name holds at a call, and the keys `name["key"] = ...` stores may add.
LocalDict = tuple[ast.Dict, frozenset[str]]


def body_keys(source: str, calls: Sequence[tuple[int, int, CallStyle]]) -> list[Keys]:
    """For each `(line, column, style)` (1-based; the column counts characters, as the
    scanner does), the top-level body fields the call sends, or None."""
    try:
        module = ast.parse(source)
    # Hostile sources exhaust the parser rather than fail to parse; null bytes raise.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [None for _ in calls]
    # The scanner counts characters, `ast` counts UTF-8 bytes: map each wanted column to
    # its byte offset, one pass per line, so many calls on one long line stay linear.
    lines = _NEWLINE.split(source)
    by_line: dict[int, list[int]] = {}
    for line, column, _ in calls:
        by_line.setdefault(line, []).append(column)
    offsets: dict[tuple[int, int], tuple[int, int]] = {}
    for line, columns in by_line.items():
        if not 0 < line <= len(lines):
            continue
        text, done, size = lines[line - 1], 0, 0
        for column in sorted(set(columns)):
            size += len(text[done : column - 1].encode("utf-8"))
            done = column - 1
            offsets[(line, size)] = (line, column)
    at: dict[tuple[int, int], list[ast.Call]] = {}
    for node in ast.walk(module):
        if isinstance(node, ast.Call):
            position = offsets.get((node.lineno, node.col_offset))
            if position is not None:
                at.setdefault(position, []).append(node)
    chains = function_chains(module, [line for line, _, _ in calls])
    names: dict[int, tuple[FunctionNames, Counter[str], dict[str, list[ast.Subscript]]]] = {}

    def function(
        f: _Function,
    ) -> tuple[FunctionNames, Counter[str], dict[str, list[ast.Subscript]]]:
        if id(f) not in names:
            # Every occurrence of each name, nested scopes included: a closure that
            # mutates or rebinds the dict shows up here.
            seen = Counter(n.id for n in ast.walk(f) if isinstance(n, ast.Name))
            stores: dict[str, list[ast.Subscript]] = {}
            for n in ast.walk(f):
                if (
                    isinstance(n, ast.Subscript)
                    and isinstance(n.ctx, ast.Store)
                    and isinstance(n.value, ast.Name)
                ):
                    stores.setdefault(n.value.id, []).append(n)
            names[id(f)] = (FunctionNames(f), seen, stores)
        return names[id(f)]

    def local_dict(line: int, name: str) -> LocalDict | None:
        """The dict literal `name` holds at the call and the keys stores may add: bound
        once in the call's function, not in an outer one, and seen nowhere in the function
        but there, in the call and in `name["key"] = ...` stores."""
        functions = chains.get(line, [])
        if not functions:
            return None
        inner, seen, stores = function(functions[-1])
        added: set[str] = set()
        for store in stores.get(name, []):
            key = store.slice
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                return None
            added.add(_field(key.value))
        if inner.counts[name] != 1 or seen[name] != 2 + len(stores.get(name, [])):
            return None
        if any(function(f)[0].counts[name] for f in functions[:-1]):
            return None
        value = inner.assigned.get(name)
        return (value, frozenset(added)) if isinstance(value, ast.Dict) else None

    results: list[Keys] = []
    for line, column, style in calls:
        call = _the_call(at.get((line, column), []), style)
        if call is None:
            results.append(None)
        elif style in ("sdk", "chained"):
            results.append(_keyword_names(call, lambda name, line=line: local_dict(line, name)))
        elif style in _PARAMS_AT:
            at_position = _PARAMS_AT[style]
            results.append(
                _params_keys(call, at_position, lambda name, line=line: local_dict(line, name))
            )
        else:
            results.append(_http_keys(call, style, lambda name, line=line: local_dict(line, name)))

    return results


def _the_call(candidates: list[ast.Call], style: CallStyle) -> ast.Call | None:
    """The scanned call among the calls starting at its position: `f(...).g()` starts
    where `f(...)` does. An HTTP call is `name.method(...)`, an SDK call a dotted name, a
    chained one a method of what a call returns (`stripe.PaymentIntent.retrieve(x).confirm()`)."""
    if style == "chained":
        matches = [c for c in candidates if _on_returned(c.func)]
    else:
        matches = [c for c in candidates if _dotted(c.func, sdk=style not in _POSITIONAL)]
    return matches[0] if len(matches) == 1 else None


def _on_returned(func: ast.expr) -> bool:
    value = func.value if isinstance(func, ast.Attribute) else None
    if isinstance(value, ast.Await):
        value = value.value
    return isinstance(value, ast.Call) and _dotted(value.func, sdk=True)


def _dotted(func: ast.expr, *, sdk: bool) -> bool:
    if not sdk:
        return isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
    while isinstance(func, ast.Attribute):
        func = func.value
    return isinstance(func, ast.Name)


def _keyword_names(call: ast.Call, local_dict: Callable[[str], LocalDict | None]) -> Keys:
    if any(isinstance(a, ast.Starred) for a in call.args):
        return None
    sure: set[str] = set()
    maybe: set[str] = set()
    for keyword in call.keywords:
        if keyword.arg is not None:
            sure.add(_field(keyword.arg.rstrip("_") or keyword.arg))
            continue
        found = _dict_keys(keyword.value, local_dict)
        if found is None:
            return None
        sure |= found.sure
        maybe |= found.maybe
    return Fields(frozenset(sure), frozenset(maybe - sure))


def _params_keys(
    call: ast.Call, position: int, local_dict: Callable[[str], LocalDict | None]
) -> Keys:
    """The fields of a `StripeClient` call: the keys of its `params`."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        k.arg is None for k in call.keywords
    ):
        return None
    given = [k.value for k in call.keywords if k.arg == "params"] or call.args[position:][:1]
    if not given or (isinstance(given[0], ast.Constant) and given[0].value is None):
        return Fields(frozenset())
    return _dict_keys(given[0], local_dict)


def _http_keys(
    call: ast.Call, style: CallStyle, local_dict: Callable[[str], LocalDict | None]
) -> Keys:
    if len(call.args) > _POSITIONAL[style] or any(isinstance(a, ast.Starred) for a in call.args):
        return None
    sure: set[str] = set()
    maybe: set[str] = set()
    for keyword in call.keywords:
        if keyword.arg is None or keyword.arg in _OPAQUE_BODY_ARGS:
            return None
        if keyword.arg in _BODY_ARGS:
            found = _dict_keys(keyword.value, local_dict)
            if found is None:
                return None
            sure |= found.sure
            maybe |= found.maybe
    return Fields(frozenset(sure), frozenset(maybe - sure))


def _dict_keys(expr: ast.expr, local_dict: Callable[[str], LocalDict | None]) -> Keys:
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and isinstance(expr.func.value, ast.Name)
        and (expr.func.value.id, expr.func.attr) == ("json", "dumps")
        and len(expr.args) == 1
        and all(k.arg is not None for k in expr.keywords)
    ):
        expr = expr.args[0]
    added: frozenset[str] = frozenset()
    if isinstance(expr, ast.Name):
        bound = local_dict(expr.id)
        if bound is None:
            return None
        expr, added = bound
    if not isinstance(expr, ast.Dict):
        return None
    keys: set[str] = set()
    for key in expr.keys:
        # A None key is `**mapping`.
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None
        keys.add(_field(key.value))
    return Fields(frozenset(keys), added - keys)


def _field(key: str) -> str:
    return key.split("[", 1)[0]
