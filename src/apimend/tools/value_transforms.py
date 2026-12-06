"""`change_default`, `change_enum`, `remove_field` and `move_field` (manifest spec §6),
with libcst.

Each rewrites the payload a `requests` / `httpx` call sends, at the call sites the
Analyst found, on top of the walk `PayloadAnalysis` shares with `rename_field`: a dict
literal or `dict(...)` call passed as `json=` / `data=` / `params=`, a local name bound
exactly once to one, or a conditional whose branches are both (each branch is edited).
Anything the walk or the edit cannot prove is `unresolved` and left untouched.

- `change_default` pins the old default by sending it explicitly (`"limit": 10`). In a
  query string or form body a bool is written as its wire string (`"true"`), and a
  `None` cannot be pinned there at all.
- `change_enum` rewrites a string-literal enum value per `mapping`.
- `remove_field` drops the key from the payload.
- `move_field` moves a key between request locations (`params=` to `json=`, say), and
  only between mappings written inline at the call: no local names, no helpers.
"""

from __future__ import annotations

import json
import keyword
import math
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TypeVar

import libcst as cst
from libcst.metadata import ExpressionContext, MetadataWrapper

from apimend.errors import ToolError
from apimend.models import Location, SiteStatus
from apimend.tools.transforms import (
    KWARGS_BY_LOCATION,
    ApplyEdits,
    NodeEdits,
    PayloadAnalysis,
    SiteDecision,
    SiteEdit,
    pointer_segments,
    renamed_string,
    safe_path,
)

Scalar = str | int | float | bool | None
Rebuild = Callable[[cst.CSTNode], cst.CSTNode]


def python_literal(value: Scalar) -> str:
    """`value` as Python source: `True`/`False`/`None`, `repr` for numbers and a
    double-quoted string for `str`."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolError(f"cannot write {value!r} as a Python literal")
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ToolError(f"cannot write {value!r} to a source file: {exc.reason}") from exc
        return json.dumps(value, ensure_ascii=False)
    return repr(value)


# Comma-aware sequence edits ---------------------------------------------------------
#
# Items are dict elements or call arguments. They are edited in a normal form where
# each item's comma carries only the whitespace up to the next item, and the whitespace
# before the closing bracket (with the last line's comment) is held apart as `closing`.

_Item = TypeVar("_Item", cst.BaseDictElement, cst.Arg)
_Whitespace = cst.BaseParenthesizableWhitespace
_NONE = cst.SimpleWhitespace("")


def _separator(items: Sequence[_Item], opening: _Whitespace) -> _Whitespace:
    """The whitespace between two items: the layout of the existing ones, else a space."""
    previous = items[-2].comma if len(items) >= 2 else None
    found = previous.whitespace_after if isinstance(previous, cst.Comma) else opening
    if isinstance(found, cst.ParenthesizedWhitespace):
        return found.with_changes(first_line=cst.TrailingWhitespace(), empty_lines=[])
    return cst.SimpleWhitespace(" ")


def _append(
    items: list[_Item], new: _Item, opening: _Whitespace, closing: _Whitespace
) -> tuple[list[_Item], _Whitespace]:
    if not items:
        return [new.with_changes(comma=cst.MaybeSentinel.DEFAULT)], closing
    separator = _separator(items, opening)
    between: _Whitespace = separator
    if isinstance(closing, cst.ParenthesizedWhitespace) and isinstance(
        separator, cst.ParenthesizedWhitespace
    ):
        # The last item's comment stays on its line; the new item gets a fresh one.
        between = closing.with_changes(last_line=separator.last_line)
        closing = closing.with_changes(first_line=cst.TrailingWhitespace(), empty_lines=[])
    last = items[-1]
    trailing = last.comma
    comma = (
        trailing.with_changes(whitespace_after=between)
        if isinstance(trailing, cst.Comma)
        else cst.Comma(whitespace_after=between)
    )
    return [*items[:-1], last.with_changes(comma=comma), new.with_changes(comma=trailing)], closing


def _remove(
    items: list[_Item], index: int, closing: _Whitespace
) -> tuple[list[_Item], _Whitespace]:
    removed = items[index]
    rest = items[:index] + items[index + 1 :]
    if not rest:
        return [], _NONE
    if index < len(rest):
        return rest, closing
    # The last item went: the new last one keeps its comment and the trailing-comma style.
    last = rest[-1]
    comma = last.comma
    if isinstance(comma, cst.Comma):
        kept = comma.whitespace_after  # holds the new last item's comment, if any
        if isinstance(kept, cst.ParenthesizedWhitespace):
            last_line = (
                closing.last_line if isinstance(closing, cst.ParenthesizedWhitespace) else _NONE
            )
            closing = kept.with_changes(last_line=last_line)
        comma = (
            comma.with_changes(whitespace_after=_NONE)
            if isinstance(removed.comma, cst.Comma)
            else cst.MaybeSentinel.DEFAULT
        )
    return [*rest[:-1], last.with_changes(comma=comma)], closing


def _dict_parts(node: cst.Dict) -> tuple[list[cst.BaseDictElement], _Whitespace, _Whitespace]:
    return list(node.elements), node.lbrace.whitespace_after, node.rbrace.whitespace_before


def _dict_from(node: cst.Dict, items: list[cst.BaseDictElement], closing: _Whitespace) -> cst.Dict:
    if not items:
        return node.with_changes(
            elements=[], lbrace=cst.LeftCurlyBrace(), rbrace=cst.RightCurlyBrace()
        )
    return node.with_changes(
        elements=items, rbrace=node.rbrace.with_changes(whitespace_before=closing)
    )


def _call_parts(node: cst.Call) -> tuple[list[cst.Arg], _Whitespace, _Whitespace]:
    items = list(node.args)
    if not items:
        return items, node.whitespace_before_args, _NONE
    last = items[-1]
    if isinstance(last.comma, cst.Comma):
        closing = last.comma.whitespace_after
        items[-1] = last.with_changes(comma=last.comma.with_changes(whitespace_after=_NONE))
    else:
        closing = last.whitespace_after_arg
        items[-1] = last.with_changes(whitespace_after_arg=_NONE)
    return items, node.whitespace_before_args, closing


def _call_from(node: cst.Call, items: list[cst.Arg], closing: _Whitespace) -> cst.Call:
    if not items:
        return node.with_changes(args=[], whitespace_before_args=_NONE)
    last = items[-1]
    if isinstance(last.comma, cst.Comma):
        items[-1] = last.with_changes(comma=last.comma.with_changes(whitespace_after=closing))
    else:
        items[-1] = last.with_changes(whitespace_after_arg=closing)
    return node.with_changes(args=items)


def _appended(node: cst.CSTNode, new: cst.BaseDictElement | cst.Arg) -> cst.CSTNode:
    """`node` (a dict literal or call) with `new` as its last item."""
    if isinstance(node, cst.Dict) and isinstance(new, cst.BaseDictElement):
        elements, opening, closing = _dict_parts(node)
        return _dict_from(node, *_append(elements, new, opening, closing))
    if isinstance(node, cst.Call) and isinstance(new, cst.Arg):
        args, opening, closing = _call_parts(node)
        return _call_from(node, *_append(args, new, opening, closing))
    raise TypeError(f"cannot append {type(new).__name__} to {type(node).__name__}")


def _without(node: cst.CSTNode, indices: Sequence[int]) -> cst.CSTNode:
    """`node` (a dict literal or call) without the items at `indices`."""
    if isinstance(node, cst.Dict):
        elements, _, closing = _dict_parts(node)
        for index in sorted(indices, reverse=True):
            elements, closing = _remove(elements, index, closing)
        return _dict_from(node, elements, closing)
    if isinstance(node, cst.Call):
        args, _, closing = _call_parts(node)
        for index in sorted(indices, reverse=True):
            args, closing = _remove(args, index, closing)
        return _call_from(node, args, closing)
    raise TypeError(f"cannot remove items from {type(node).__name__}")


class _ApplyValueEdits(ApplyEdits):
    """`ApplyEdits`, except a replaced dict or call is rebuilt from its *updated* node,
    so an edit inside it (another site's call nested in the payload) is kept."""

    def __init__(self, edits: NodeEdits, rebuilds: Mapping[int, Rebuild]) -> None:
        super().__init__(edits)
        self._committed = edits
        self._rebuilds = rebuilds

    def on_leave(
        self, original_node: cst.CSTNode, updated_node: cst.CSTNode
    ) -> cst.CSTNode | cst.RemovalSentinel | cst.FlattenSentinel[cst.CSTNode]:
        rebuild = self._rebuilds.get(id(original_node))
        if rebuild is not None and id(original_node) in self._committed.nodes:
            return rebuild(updated_node)
        return super().on_leave(original_node, updated_node)


# Analyses ---------------------------------------------------------------------------


def _is_keyword_name(key: str) -> bool:
    return key.isidentifier() and not keyword.iskeyword(key)


def _method_name(call: cst.Call) -> str:
    if isinstance(call.func, cst.Attribute):
        return call.func.attr.value
    return call.func.value if isinstance(call.func, cst.Name) else ""


def _item_value(node: cst.BaseExpression, index: int) -> cst.BaseExpression:
    if isinstance(node, cst.Dict):
        return node.elements[index].value
    if isinstance(node, cst.Call):
        return node.args[index].value
    raise TypeError(f"{type(node).__name__} is not a mapping")


def _at(node: cst.BaseExpression, path: Sequence[int]) -> cst.BaseExpression:
    """The item value `path` leads to: each index picks a call's argument or a dict's
    element, and the walk goes on in its value."""
    for index in path:
        node = _item_value(node, index)
    return node


def _updated(node: cst.CSTNode, path: Sequence[int], change: Rebuild) -> cst.CSTNode:
    """`node` with `change` applied to the item value `path` leads to (see `_at`)."""
    if not path:
        return change(node)
    index, rest = path[0], path[1:]
    if isinstance(node, cst.Dict):
        elements = list(node.elements)
        elements[index] = elements[index].with_changes(
            value=_updated(elements[index].value, rest, change)
        )
        return node.with_changes(elements=elements)
    if isinstance(node, cst.Call):
        args = list(node.args)
        args[index] = args[index].with_changes(value=_updated(args[index].value, rest, change))
        return node.with_changes(args=args)
    raise TypeError(f"{type(node).__name__} is not a mapping")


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


def _url_shows_query(call: cst.Call) -> bool:
    """Whether the call's URL (a positional argument or `url=`) visibly holds a `?`."""
    return any(
        _shows_query(arg.value)
        for arg in call.args
        if arg.keyword is None or arg.keyword.value == "url"
    )


_BODY_OVERRIDES = frozenset({"files", "content"})
"""Keywords that send a body in place of `json=` (requests and httpx ignore it then)."""


def _body_overridden(call: cst.Call) -> bool:
    """Whether the call passes `files=` / `content=`, which may send the body instead."""
    return any(
        arg.keyword is not None and arg.keyword.value in _BODY_OVERRIDES for arg in call.args
    )


def _contains(node: cst.CSTNode, kinds: tuple[type[cst.CSTNode], ...]) -> bool:
    """Whether `node` or anything inside it is one of `kinds`."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, kinds):
            return True
        stack.extend(current.children)
    return False


_BINDS_OR_SUSPENDS: tuple[type[cst.CSTNode], ...] = (cst.NamedExpr, cst.Yield, cst.Await)
"""A value holding one of these cannot be dropped or reordered: it binds a name (`:=`)
or suspends the function (`yield`, `await`)."""


class _ValueAnalysis(PayloadAnalysis):
    """Shared by the three codemods: finds the key in a mapping, handles stores of it
    under a nested pointer, and records container rebuilds for `_ApplyValueEdits`."""

    follow_conditionals = True

    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        segments: list[str],
        location: Location,
    ) -> None:
        super().__init__(wrapper, kwargs=kwargs, segments=segments)
        self._location = location
        self.rebuilds: dict[int, Rebuild] = {}

    def _call(self, call: cst.Call, edits: NodeEdits) -> tuple[SiteStatus, str]:
        if self._location == "request.body" and _body_overridden(call):
            raise SiteDecision("unresolved", "the body may be sent by files= or content=")
        return super()._call(call, edits)

    def _keep_value(self, value: cst.CSTNode) -> None:
        """A value that binds a name or suspends must stay where it is."""
        if _contains(value, _BINDS_OR_SUSPENDS):
            raise SiteDecision(
                "unresolved",
                f"the value of `{self.key}` binds a name or suspends (:=, yield, await)",
            )

    def keys(self) -> frozenset[str]:
        """The key, and for a nested pointer the top-level parent: any read or store
        through `name["<parent>"]` could set the key where the walk cannot see it."""
        return frozenset({self.key, *self.parent_path[:1]})

    def _check_call(self, call: cst.Call) -> None:
        """A call without a payload keyword may still pass one positionally or through
        `*args` / `**kwargs` (`requests.post(url, data)`, `Session.request(m, url, p)`)."""
        if any(arg.star for arg in call.args):
            raise SiteDecision("unresolved", "the payload may be passed through *args or **kwargs")
        positional = sum(1 for arg in call.args if arg.keyword is None)
        if positional > (2 if _method_name(call) == "request" else 1):
            raise SiteDecision("unresolved", "a positional argument may carry the payload")

    def on_no_argument(self, call: cst.Call, edits: NodeEdits) -> SiteStatus:
        self._check_call(call)
        return "not_present"

    def _replace(self, node: cst.CSTNode, rebuild: Rebuild, edits: NodeEdits) -> None:
        edits.nodes[id(node)] = rebuild(node)
        self.rebuilds[id(node)] = rebuild

    def _find(self, node: cst.BaseExpression, key: str | None = None) -> tuple[list[int], bool]:
        """(indices of the items under `key` (default: the pointer's) in the mapping
        `node`, whether keys we cannot see — **spread, computed keys, positional
        `dict()` args — exist)."""
        key = self.key if key is None else key
        found: list[int] = []
        unknown = False
        if isinstance(node, cst.Dict):
            for index, element in enumerate(node.elements):
                name = element.key if isinstance(element, cst.DictElement) else None
                if isinstance(name, cst.SimpleString) and isinstance(name.evaluated_value, str):
                    if name.evaluated_value == key:
                        found.append(index)
                else:
                    unknown = True
        elif isinstance(node, cst.Call):
            for index, arg in enumerate(node.args):
                if arg.keyword is None or arg.star:
                    unknown = True
                elif arg.keyword.value == key:
                    found.append(index)
        else:
            raise SiteDecision("unresolved", "the payload is not a dict literal")
        return found, unknown

    def _assigned(self, store: cst.Subscript) -> cst.BaseExpression | None:
        """The value of `name[key] = <value>` / `name[key]: T = <value>`, else None."""
        parent = self._parents[store]
        if isinstance(parent, cst.AnnAssign) and parent.target is store:
            return parent.value
        if isinstance(parent, cst.AssignTarget):
            statement = self._parents[parent]
            if isinstance(statement, cst.Assign) and len(statement.targets) == 1:
                return statement.value
        return None

    def _is_del(self, store: cst.Subscript) -> bool:
        return self._contexts.get(store) == ExpressionContext.DEL

    def on_store(
        self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits
    ) -> str:
        if key is None:
            return "unknown"
        if self.parent_path:
            if key.evaluated_value == self.parent_path[0]:
                raise SiteDecision("unresolved", f"`{name}` sets {self.parent_path[0]!r} elsewhere")
            return ""
        if key.evaluated_value != self.key:
            return ""
        return self.on_key_store(name, store, edits)

    def on_key_store(self, name: str, store: cst.Subscript, edits: NodeEdits) -> str:
        """`name["<key>"] = ...` / `del name["<key>"]` (pointer without parents)."""
        raise NotImplementedError


class _ChangeDefaultAnalysis(_ValueAnalysis):
    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        segments: list[str],
        location: Location,
        value: Scalar,
    ) -> None:
        super().__init__(wrapper, kwargs=kwargs, segments=segments, location=location)
        self._pinned = value
        self._key_literal = python_literal(self.key)
        self._sent = False  # some mapping already sends the key
        self._kwarg = kwargs[0]  # the payload keyword being edited

    def site(self, line: int, column: int, edits: NodeEdits) -> SiteEdit:
        self._sent = False
        edit = super().site(line, column, edits)
        if edit.status == "not_present" and self._sent and not edit.detail:
            return edit.model_copy(update={"detail": f"already sends `{self.key}`"})
        return edit

    def _call(self, call: cst.Call, edits: NodeEdits) -> tuple[SiteStatus, str]:
        # The URL may already send the key: a pin in params= would send it twice, and
        # which one the server keeps is its own choice.
        if self._location == "request.query" and _url_shows_query(call):
            raise SiteDecision("unresolved", "the URL already carries a query string")
        return super()._call(call, edits)

    def _argument(
        self, kwarg: str, value: cst.BaseExpression, call: cst.Call, edits: NodeEdits
    ) -> SiteStatus:
        self._kwarg = kwarg
        return super()._argument(kwarg, value, call, edits)

    def _value(self) -> cst.BaseExpression:
        """The pin as the payload keyword sends it: `json=` serializes Python literals
        (`True` is `true`), but a query string or form body sends `str(value)`."""
        value = self._pinned
        if self._kwarg == "json":
            return cst.parse_expression(python_literal(value))
        if value is None:
            raise SiteDecision(
                "unresolved",
                f"a None default for `{self.key}` cannot be pinned in `{self._kwarg}=`: "
                "requests drops the key and httpx sends it empty",
            )
        if isinstance(value, bool):
            value = "true" if value else "false"
        return cst.parse_expression(python_literal(value))

    def _element(self) -> cst.DictElement:
        return cst.DictElement(cst.SimpleString(self._key_literal), self._value())

    def edit_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        found, unknown = self._find(node)
        if found:
            self._sent = True
            return "not_present"
        if unknown or extra_keys:
            raise SiteDecision(
                "unresolved", f"`{self.key}` may already be sent by **spread or a computed key"
            )
        if isinstance(node, cst.Dict):
            element = self._element()
            self._replace(node, lambda n: _appended(n, element), edits)
            return "applied"
        if not _is_keyword_name(self.key):
            raise SiteDecision("unresolved", f"{self.key!r} is not a keyword name for dict()")
        arg = cst.Arg(
            keyword=cst.Name(self.key),
            value=self._value(),
            equal=cst.AssignEqual(whitespace_before=_NONE, whitespace_after=_NONE),
        )
        self._replace(node, lambda n: _appended(n, arg), edits)
        return "applied"

    def on_store(
        self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits
    ) -> str:
        """A store never counts as already sent: the pin goes in, a store that runs
        overrides it and one that doesn't keeps the old default. A `del` that may hit
        the key could drop the pin, so it is unresolved."""
        if key is None:
            if self._is_del(store):
                raise SiteDecision("unresolved", f"`{name}` deletes a computed key")
            return ""
        return super().on_store(name, key, store, edits)

    def on_key_store(self, name: str, store: cst.Subscript, edits: NodeEdits) -> str:
        if self._is_del(store):
            raise SiteDecision("unresolved", f"`{name}` deletes `{self.key}` elsewhere")
        return ""

    def on_missing_parent(self, segment: str, *, unknown: bool) -> SiteStatus:
        raise SiteDecision("unresolved", f"the payload has no {segment!r} to pin `{self.key}` in")

    def on_no_argument(self, call: cst.Call, edits: NodeEdits) -> SiteStatus:
        if self._location != "request.query":
            raise SiteDecision(
                "unresolved", "the call sends no body; adding one is not pinning a default"
            )
        self._check_call(call)
        if self.parent_path:
            raise SiteDecision(
                "unresolved", f"the call sends no {self.parent_path[0]!r} to pin `{self.key}` in"
            )
        self._kwarg = self._kwargs[0]
        arg = cst.Arg(
            keyword=cst.Name(self._kwargs[0]),
            value=cst.Dict([self._element()]),
            equal=cst.AssignEqual(whitespace_before=_NONE, whitespace_after=_NONE),
        )
        self._replace(call, lambda n: _appended(n, arg), edits)
        return "applied"


class _ChangeEnumAnalysis(_ValueAnalysis):
    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        segments: list[str],
        location: Location,
        mapping: Mapping[str, str],
    ) -> None:
        super().__init__(wrapper, kwargs=kwargs, segments=segments, location=location)
        self._values = dict(mapping)

    def _rewrite(self, value: cst.BaseExpression, edits: NodeEdits) -> bool:
        """Rewrite the literal `value` if `mapping` has it; True when rewritten."""
        if not (isinstance(value, cst.SimpleString) and isinstance(value.evaluated_value, str)):
            raise SiteDecision("unresolved", f"`{self.key}` is computed")
        new = self._values.get(value.evaluated_value)
        if new is None:
            return False
        edits.nodes[id(value)] = renamed_string(value, new, what="value")
        return True

    def edit_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        found, unknown = self._find(node)
        if unknown or extra_keys:
            raise SiteDecision(
                "unresolved", f"`{self.key}` may also come from **spread or a computed key"
            )
        if not found:
            return "not_present"
        rewritten = [self._rewrite(_item_value(node, index), edits) for index in found]
        return "applied" if any(rewritten) else "not_present"

    def on_key_store(self, name: str, store: cst.Subscript, edits: NodeEdits) -> str:
        if self._is_del(store):
            return ""
        value = self._assigned(store)
        if value is None:
            raise SiteDecision(
                "unresolved", f"`{name}` gets `{self.key}` by a non-plain assignment"
            )
        return "applied" if self._rewrite(value, edits) else ""


class _RemoveFieldAnalysis(_ValueAnalysis):
    def edit_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        found, unknown = self._find(node)
        if unknown or extra_keys:
            raise SiteDecision(
                "unresolved", f"`{self.key}` may also come from **spread or a computed key"
            )
        if not found:
            return "not_present"
        for index in found:
            self._keep_value(_item_value(node, index))
        self._replace(node, lambda n: _without(n, found), edits)
        return "applied"

    def on_key_store(self, name: str, store: cst.Subscript, edits: NodeEdits) -> str:
        raise SiteDecision("unresolved", f"`{name}` sets or deletes `{self.key}` elsewhere")


class _MoveFieldAnalysis(_ValueAnalysis):
    """Moves the key between two mappings written inline at the call. The whole move is
    one rebuild of the call, run on its updated node, so the value keeps any edit
    another site made inside it, and a site is all-or-nothing."""

    def __init__(
        self,
        wrapper: MetadataWrapper,
        *,
        kwargs: tuple[str, ...],
        segments: list[str],
        from_location: Location,
        to_location: Location,
        to_kwargs: tuple[str, ...],
        to_segments: list[str],
    ) -> None:
        super().__init__(wrapper, kwargs=kwargs, segments=segments, location=from_location)
        self._locations = (from_location, to_location)
        self._to_kwargs = to_kwargs
        self._to_parents = to_segments[:-1]
        self._to_key = to_segments[-1]
        self._to_key_literal = python_literal(self._to_key)

    def _call(self, call: cst.Call, edits: NodeEdits) -> tuple[SiteStatus, str]:
        self._check_call(call)
        if "request.query" in self._locations and _url_shows_query(call):
            raise SiteDecision("unresolved", "the URL already carries a query string")
        if "request.body" in self._locations and _body_overridden(call):
            raise SiteDecision("unresolved", "the body may be sent by files= or content=")

        source = self._inline_argument(call, self._kwargs)
        if source is None:
            return "not_present", ""
        holder = self._walk(call, [source], self.parent_path)
        if holder is None:
            return "not_present", ""
        found = self._present(_at(call, holder), self.key)
        if found is None:
            return "not_present", ""
        self._keep_value(_at(call, [*holder, found]))
        # Moving the value reorders it against the call's other arguments: a binding
        # anywhere in them could then be read before it is made, or the other way round.
        if any(_contains(arg.value, (cst.NamedExpr,)) for arg in call.args):
            raise SiteDecision("unresolved", "the call binds a name (:=) a move could reorder")

        destination = self._inline_argument(call, self._to_kwargs)
        target: list[int] | None = None
        if destination is None:
            if self._to_parents:
                raise SiteDecision(
                    "unresolved", f"the call sends no {self._to_parents[0]!r} to move into"
                )
        else:
            target = self._walk(call, [destination], self._to_parents)
            if target is None:
                raise SiteDecision(
                    "unresolved", f"the payload has no {self._to_parents[-1]!r} to move into"
                )
            mapping = _at(call, target)
            if self._present(mapping, self._to_key) is not None:
                raise SiteDecision("unresolved", f"the destination already has {self._to_key!r}")
            if isinstance(mapping, cst.Call) and not _is_keyword_name(self._to_key):
                raise SiteDecision(
                    "unresolved", f"{self._to_key!r} is not a keyword name for dict()"
                )

        def rebuild(node: cst.CSTNode) -> cst.CSTNode:
            if not isinstance(node, cst.Call):
                raise TypeError(f"{type(node).__name__} is not a call")
            value = _at(node, [*holder, found])
            if target is None:
                added = cst.Arg(
                    keyword=cst.Name(self._to_kwargs[0]),
                    value=cst.Dict([self._element(node, holder, found, value)]),
                    equal=cst.AssignEqual(whitespace_before=_NONE, whitespace_after=_NONE),
                )
                moved = _appended(node, added)
            else:
                item = self._item(node, holder, found, value, into=_at(node, target))
                moved = _updated(node, target, lambda mapping: _appended(mapping, item))
            # Appending never shifts an index, so `holder` still leads to the source.
            return _updated(moved, holder, lambda mapping: _without(mapping, [found]))

        self._replace(call, rebuild, edits)
        return "applied", ""

    def _inline_argument(self, call: cst.Call, kwargs: tuple[str, ...]) -> int | None:
        """The index of the call's one `kwargs` argument, None when it has none. It must
        be a dict literal or `dict(...)` call written at the call."""
        found = [
            (index, arg.keyword.value)
            for index, arg in enumerate(call.args)
            if arg.keyword is not None and arg.keyword.value in kwargs
        ]
        if not found:
            return None
        if len(found) > 1:
            names = " and ".join(f"`{name}=`" for _, name in found)
            raise SiteDecision("unresolved", f"the call sends both {names}")
        index, name = found[0]
        if not self._is_inline(call.args[index].value):
            raise SiteDecision(
                "unresolved", f"`{name}=` is not an inline dict literal or dict() call"
            )
        return index

    @staticmethod
    def _is_inline(node: cst.BaseExpression) -> bool:
        return isinstance(node, cst.Dict) or (
            isinstance(node, cst.Call)
            and isinstance(node.func, cst.Name)
            and node.func.value == "dict"
        )

    def _present(self, mapping: cst.BaseExpression, key: str) -> int | None:
        """The index of `key` in `mapping`, None when absent. Keys we cannot see
        (**spread, computed keys) could hold it too, and a repeated key is ambiguous."""
        found, unknown = self._find(mapping, key)
        if unknown:
            raise SiteDecision(
                "unresolved", f"{key!r} may also come from **spread or a computed key"
            )
        if len(found) > 1:
            raise SiteDecision("unresolved", f"{key!r} is set more than once")
        return found[0] if found else None

    def _walk(self, call: cst.Call, path: list[int], segments: Sequence[str]) -> list[int] | None:
        """The path from `call` to the mapping under `segments`, each an inline mapping;
        None when a segment is absent."""
        for segment in segments:
            index = self._present(_at(call, path), segment)
            if index is None:
                return None
            path = [*path, index]
            if not self._is_inline(_at(call, path)):
                raise SiteDecision("unresolved", f"{segment!r} is not an inline dict literal")
        return path

    def _element(
        self, call: cst.Call, holder: Sequence[int], index: int, value: cst.BaseExpression
    ) -> cst.DictElement:
        """`"<to key>": value`, keeping the source key's quotes when it is the same key."""
        source = _at(call, holder)
        if isinstance(source, cst.Dict):
            old = source.elements[index]
            if (
                isinstance(old, cst.DictElement)
                and isinstance(old.key, cst.SimpleString)
                and old.key.evaluated_value == self._to_key
            ):
                return cst.DictElement(old.key, value)
        return cst.DictElement(cst.SimpleString(self._to_key_literal), value)

    def _item(
        self,
        call: cst.Call,
        holder: Sequence[int],
        index: int,
        value: cst.BaseExpression,
        *,
        into: cst.BaseExpression,
    ) -> cst.BaseDictElement | cst.Arg:
        if isinstance(into, cst.Call):
            return cst.Arg(
                keyword=cst.Name(self._to_key),
                value=value,
                equal=cst.AssignEqual(whitespace_before=_NONE, whitespace_after=_NONE),
            )
        return self._element(call, holder, index, value)


# Public functions -------------------------------------------------------------------

_Make = Callable[[MetadataWrapper, tuple[str, ...], list[str]], _ValueAnalysis]


def _run(
    source: str,
    *,
    transform: str,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
    make: _Make,
) -> tuple[str, list[SiteEdit]]:
    kwargs = KWARGS_BY_LOCATION.get(location)
    if kwargs is None:
        supported = ", ".join(KWARGS_BY_LOCATION)
        raise ToolError(f"{transform} at {location} is not supported (only {supported})")
    segments = pointer_segments(pointer)
    try:
        wrapper = MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as exc:
        raise ToolError(f"cannot parse source: {exc.message}") from exc
    analysis = make(wrapper, kwargs, segments)
    edits = NodeEdits()
    results = [analysis.site(line, column, edits) for line, column in sites]
    if not edits.nodes:
        return source, results
    return wrapper.module.visit(_ApplyValueEdits(edits, analysis.rebuilds)).code, results


def change_default_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
    value: Scalar,
) -> tuple[str, list[SiteEdit]]:
    """Pin the old default `value` of `pointer` at the calls starting at each 1-based
    `(line, column)`. A call that already sends the key is `not_present`."""
    python_literal(value)  # a value no source file can hold raises here, for every site
    return _run(
        source,
        transform="change_default",
        sites=sites,
        location=location,
        pointer=pointer,
        make=lambda wrapper, kwargs, segments: _ChangeDefaultAnalysis(
            wrapper, kwargs=kwargs, segments=segments, location=location, value=value
        ),
    )


def change_enum_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
    mapping: Mapping[str, str],
) -> tuple[str, list[SiteEdit]]:
    """Rewrite the string-literal value of `pointer` per `mapping` at each call site."""
    return _run(
        source,
        transform="change_enum",
        sites=sites,
        location=location,
        pointer=pointer,
        make=lambda wrapper, kwargs, segments: _ChangeEnumAnalysis(
            wrapper, kwargs=kwargs, segments=segments, location=location, mapping=mapping
        ),
    )


def remove_field_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
) -> tuple[str, list[SiteEdit]]:
    """Drop `pointer` from the payload at each call site."""
    return _run(
        source,
        transform="remove_field",
        sites=sites,
        location=location,
        pointer=pointer,
        make=lambda wrapper, kwargs, segments: _RemoveFieldAnalysis(
            wrapper, kwargs=kwargs, segments=segments, location=location
        ),
    )


def move_field_in_source(
    source: str,
    *,
    sites: Sequence[tuple[int, int]],
    from_location: Location,
    from_pointer: str,
    to_location: Location,
    to_pointer: str,
) -> tuple[str, list[SiteEdit]]:
    """Move `from_pointer` at `from_location` to `to_pointer` at `to_location` at each
    call site. Both sides must be mappings written inline at the call; a missing
    destination keyword is created (`params=`, or `json=` for a body)."""
    to_kwargs = KWARGS_BY_LOCATION.get(to_location)
    if to_kwargs is None:
        supported = ", ".join(KWARGS_BY_LOCATION)
        raise ToolError(f"move_field to {to_location} is not supported (only {supported})")
    from_segments, to_segments = pointer_segments(from_pointer), pointer_segments(to_pointer)
    if from_location == to_location and to_segments[: len(from_segments)] == from_segments:
        raise ToolError(f"move_field cannot move {from_pointer} into itself ({to_pointer})")
    return _run(
        source,
        transform="move_field",
        sites=sites,
        location=from_location,
        pointer=from_pointer,
        make=lambda wrapper, kwargs, segments: _MoveFieldAnalysis(
            wrapper,
            kwargs=kwargs,
            segments=segments,
            from_location=from_location,
            to_location=to_location,
            to_kwargs=to_kwargs,
            to_segments=to_segments,
        ),
    )


def _apply(
    repo_dir: Path, file: str, run: Callable[[str], tuple[str, list[SiteEdit]]]
) -> list[SiteEdit]:
    """`run` on `repo_dir / file`, written back only if it changed."""
    path = safe_path(repo_dir, file)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read {file}: {exc}") from exc
    new_source, results = run(source)
    if new_source != source:
        path.write_text(new_source, encoding="utf-8")
    return results


def apply_change_default(
    repo_dir: Path,
    file: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
    value: Scalar,
) -> list[SiteEdit]:
    """`change_default_in_source` on `repo_dir / file`."""
    return _apply(
        repo_dir,
        file,
        lambda source: change_default_in_source(
            source, sites=sites, location=location, pointer=pointer, value=value
        ),
    )


def apply_change_enum(
    repo_dir: Path,
    file: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
    mapping: Mapping[str, str],
) -> list[SiteEdit]:
    """`change_enum_in_source` on `repo_dir / file`."""
    return _apply(
        repo_dir,
        file,
        lambda source: change_enum_in_source(
            source, sites=sites, location=location, pointer=pointer, mapping=mapping
        ),
    )


def apply_remove_field(
    repo_dir: Path,
    file: str,
    *,
    sites: Sequence[tuple[int, int]],
    location: Location,
    pointer: str,
) -> list[SiteEdit]:
    """`remove_field_in_source` on `repo_dir / file`."""
    return _apply(
        repo_dir,
        file,
        lambda source: remove_field_in_source(
            source, sites=sites, location=location, pointer=pointer
        ),
    )


def apply_move_field(
    repo_dir: Path,
    file: str,
    *,
    sites: Sequence[tuple[int, int]],
    from_location: Location,
    from_pointer: str,
    to_location: Location,
    to_pointer: str,
) -> list[SiteEdit]:
    """`move_field_in_source` on `repo_dir / file`."""
    return _apply(
        repo_dir,
        file,
        lambda source: move_field_in_source(
            source,
            sites=sites,
            from_location=from_location,
            from_pointer=from_pointer,
            to_location=to_location,
            to_pointer=to_pointer,
        ),
    )
