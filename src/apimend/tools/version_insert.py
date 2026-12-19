"""Set Stripe's API version in code that sets none (libcst; the rest of the file is kept).

A repo that sets no version sends the one its stripe-python release does. To move it, the
version is written where the code gives stripe-python its key, since no call can work
before that: `stripe.api_version = "..."` after each `stripe.api_key = ...`, and
`stripe_version="..."` on each `StripeClient(...)`. The key itself is not touched. These
are the places `pinned_versions.find_version_places` reads.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

import libcst as cst
from libcst.metadata import CodeRange, MetadataWrapper, PositionProvider

from apimend.errors import ToolError
from apimend.log import get_logger
from apimend.tools.code_search import iter_python_sources
from apimend.tools.pinned_versions import (
    STRIPE,
    STRIPE_CLIENT,
    STRIPE_OPTION,
    VERSION_PATTERN,
    version_places_in_source,
)
from apimend.tools.transforms import safe_path

_log = get_logger("apimend.tools.version_insert")


def _newlines(whitespace: cst.BaseParenthesizableWhitespace) -> int:
    return cst.Module(body=[]).code_for_node(whitespace).count("\n")


class _Insert(cst.CSTTransformer):
    def __init__(self, version: str, positions: Mapping[cst.CSTNode, CodeRange]) -> None:
        super().__init__()
        self._positions = positions
        self._value = cst.SimpleString(f'"{version}"')
        self._modules: set[str] = set()
        self._clients: set[str] = set()
        self.added_after: list[int] = []  # each line of the source a new line follows

    def visit_Module(self, node: cst.Module) -> None:
        """Every import binds first: a function may use one written below it."""
        for found in self._positions:
            if isinstance(found, cst.Import):
                self._import(found)
            elif isinstance(found, cst.ImportFrom):
                self._import_from(found)

    def _import(self, node: cst.Import) -> None:
        for alias in node.names:
            if isinstance(alias.name, cst.Name) and alias.name.value == STRIPE:
                self._modules.add(alias.evaluated_alias or STRIPE)

    def _import_from(self, node: cst.ImportFrom) -> None:
        root: cst.BaseExpression | None = node.module
        while isinstance(root, cst.Attribute):
            root = root.value
        if node.relative or not isinstance(root, cst.Name) or root.value != STRIPE:
            return
        if isinstance(node.names, cst.ImportStar):
            return
        for alias in node.names:
            if alias.evaluated_name == STRIPE_CLIENT:
                self._clients.add(alias.evaluated_alias or STRIPE_CLIENT)

    def _settings(self, body: Iterable[cst.BaseSmallStatement]) -> list[cst.BaseSmallStatement]:
        """`s.api_version = "..."` for each `s.api_key = ...` in `body`."""
        keyed: dict[str, cst.BaseSmallStatement] = {}
        for stmt in body:
            if not isinstance(stmt, cst.Assign):
                continue
            if isinstance(stmt.value, cst.Name) and stmt.value.value == "None":
                continue
            for target in (t.target for t in stmt.targets):
                if (
                    isinstance(target, cst.Attribute)
                    and target.attr.value == "api_key"
                    and isinstance(target.value, cst.Name)
                    and target.value.value in self._modules
                ):
                    name = target.value.value
                    version = cst.Attribute(cst.Name(name), cst.Name("api_version"))
                    keyed[name] = cst.Assign([cst.AssignTarget(version)], self._value)
        return list(keyed.values())

    def leave_SimpleStatementLine(
        self, original_node: cst.SimpleStatementLine, updated_node: cst.SimpleStatementLine
    ) -> cst.BaseStatement | cst.FlattenSentinel[cst.BaseStatement]:
        settings = self._settings(original_node.body)
        if not settings:
            return updated_node
        end = self._positions[original_node].end.line
        self.added_after += [end] * len(settings)
        return cst.FlattenSentinel(
            [updated_node, *(cst.SimpleStatementLine([s]) for s in settings)]
        )

    def leave_SimpleStatementSuite(
        self, original_node: cst.SimpleStatementSuite, updated_node: cst.SimpleStatementSuite
    ) -> cst.BaseSuite:
        """`if live: stripe.api_key = KEY` stays on its line."""
        settings = self._settings(original_node.body)
        return updated_node.with_changes(body=[*updated_node.body, *settings])

    def _is_client(self, func: cst.BaseExpression) -> bool:
        if isinstance(func, cst.Name):
            return func.value in self._clients
        return (
            isinstance(func, cst.Attribute)
            and func.attr.value == STRIPE_CLIENT
            and isinstance(func.value, cst.Name)
            and func.value.value in self._modules
        )

    def leave_Call(self, original_node: cst.Call, updated_node: cst.Call) -> cst.BaseExpression:
        args = list(updated_node.args)
        if not self._is_client(original_node.func) or any(
            a.keyword is not None and a.keyword.value == STRIPE_OPTION for a in args
        ):
            return updated_node
        option = cst.Arg(
            self._value,
            keyword=cst.Name(STRIPE_OPTION),
            equal=cst.AssignEqual(cst.SimpleWhitespace(""), cst.SimpleWhitespace("")),
        )
        if not args:
            return updated_node.with_changes(args=[option])
        # One argument per line stays so: the new one is laid out as the last one was.
        last = args[-1]
        opening = updated_node.whitespace_before_args
        between: cst.BaseParenthesizableWhitespace = cst.SimpleWhitespace(" ")
        if len(args) > 1 and isinstance(args[-2].comma, cst.Comma):
            between = args[-2].comma.whitespace_after
        elif _newlines(opening):
            between = opening
        option = option.with_changes(
            comma=last.comma, whitespace_after_arg=last.whitespace_after_arg
        )
        args[-1] = last.with_changes(
            comma=cst.Comma(whitespace_after=between),
            whitespace_after_arg=cst.SimpleWhitespace(""),
        )
        end = self._positions[original_node.args[-1]].end.line
        self.added_after += [end] * _newlines(between)
        return updated_node.with_changes(args=[*args, option])


def insert_version_in_source(source: str, version: str) -> tuple[str, list[int]]:
    """`source` with Stripe's version set to `version` at every place, and the line each new
    line follows (the same line twice for two). Raises `ToolError` if it can't be parsed."""
    if not VERSION_PATTERN.match(version):
        raise ToolError("not an API version")
    try:
        wrapper = MetadataWrapper(cst.parse_module(source))
        insert = _Insert(version, wrapper.resolve(PositionProvider))
        new = wrapper.module.visit(insert)
    except (cst.ParserSyntaxError, RecursionError) as exc:
        raise ToolError(f"cannot parse the file: {type(exc).__name__}") from exc
    return new.code, sorted(insert.added_after)


def insert_version(repo_dir: Path, version: str) -> dict[str, list[int]]:
    """Set Stripe's version wherever the code under `repo_dir` could and does not; for each
    edited file, the lines (before the edit) a new line follows. A file that can't be
    edited is left alone (logged by name): `find_version_places` still lists it."""
    edited: dict[str, list[int]] = {}
    for file, source in iter_python_sources(repo_dir):
        if not version_places_in_source(source, file):
            continue
        try:
            new, added_after = insert_version_in_source(source, version)
        except ToolError as exc:
            _log.warning("version_insert.skipped", file=file, reason=str(exc))
            continue
        if new != source:
            safe_path(repo_dir, file).write_bytes(new.encode("utf-8"))
            edited[file] = added_after
    return edited


def moved_line(line: int, added_after: Sequence[int]) -> int:
    """Where `line` is after the edit that added a line after each of `added_after`."""
    return line + sum(after < line for after in added_after)
