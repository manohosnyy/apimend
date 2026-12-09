"""Update test expectations that pin the old auth scheme (manifest spec §6), with libcst.

After `change_auth_header` rewrote a provider call site, the repo's own tests often still
assert the old value (`assert sent.headers["Authorization"] == "token test-key"`), so a
correct fix fails them. This tool rewrites such expectations, in test files only
(`code_search.is_test_file`: never `conftest.py`, never application code):

- a string literal, or the literal start of an f-string, starting with `"<from_scheme> "`
  (any case) on one side of `==` or `in` (never `!=`) whose other side is a subscript keyed by
  the header or a `.get(<header>)` call;
- such a literal as the value of a dict-literal entry keyed by the header.

Header names match ignoring case. Only the scheme prefix changes, with `auth_transforms`'
own prefix logic: the rest of the literal, test credential included, is kept as written,
and nothing but the validated `to_scheme` / `to_header` is ever written. With `to_header`,
the header key of those same expressions is renamed too.

It cannot tell the provider's assertions from another API's that uses the same scheme.
Such a rewrite is undone by verification: that API's code is unchanged, so its test
fails, the plan is not verified and the change goes to a human.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import libcst as cst
from libcst.metadata import CodeRange, MetadataWrapper, PositionProvider

from apimend.log import get_logger
from apimend.tools.auth_transforms import (
    AuthChange,
    leading_text,
    starts_with_scheme,
    validated_change,
    with_scheme,
)
from apimend.tools.code_search import MAX_SOURCE_BYTES, is_test_file, iter_python_files
from apimend.tools.transforms import (
    ApplyEdits,
    NodeEdits,
    SiteDecision,
    renamed_string,
    safe_path,
    subscript_key,
)

_log = get_logger("apimend.tools.auth_tests")

# `!=` is not here: rewriting a negative assertion can't make a failing test pass.
_COMPARISONS = (cst.Equal, cst.In)


class _Expectations(cst.CSTVisitor):
    """Collects the edits for one test module, and the line of each rewritten literal."""

    def __init__(self, change: AuthChange, positions: Mapping[cst.CSTNode, CodeRange]) -> None:
        super().__init__()
        self._change = change
        self._positions = positions
        self.edits = NodeEdits()
        self.lines: set[int] = set()

    def visit_Comparison(self, node: cst.Comparison) -> None:
        left = node.left
        for target in node.comparisons:
            right = target.comparator
            if isinstance(target.operator, _COMPARISONS) and not self._pair(left, right):
                self._pair(right, left)
            left = right

    def visit_Dict(self, node: cst.Dict) -> None:
        for element in node.elements:
            if (
                isinstance(element, cst.DictElement)
                and isinstance(element.key, cst.SimpleString)
                and self._is_header(element.key)
            ):
                self._rewrite(element.value, element.key)

    def _pair(self, lookup: cst.BaseExpression, value: cst.BaseExpression) -> bool:
        key = self._header_key(lookup)
        return key is not None and self._rewrite(value, key)

    def _header_key(self, node: cst.BaseExpression) -> cst.SimpleString | None:
        """The header key of `X[<header>]` or `X.get(<header>[, default])`."""
        key: cst.SimpleString | None = None
        if isinstance(node, cst.Subscript):
            key = subscript_key(node)
        elif (
            isinstance(node, cst.Call)
            and isinstance(node.func, cst.Attribute)
            and node.func.attr.value == "get"
            and 1 <= len(node.args) <= 2
            and all(arg.keyword is None and not arg.star for arg in node.args)
            and isinstance(node.args[0].value, cst.SimpleString)
        ):
            key = node.args[0].value
        return key if key is not None and self._is_header(key) else None

    def _is_header(self, key: cst.SimpleString) -> bool:
        value = key.evaluated_value
        return isinstance(value, str) and value.lower() == self._change.header.lower()

    def _rewrite(self, value: cst.BaseExpression, key: cst.SimpleString) -> bool:
        change = self._change
        if not isinstance(value, cst.SimpleString | cst.FormattedString):
            return False
        if not starts_with_scheme(leading_text(value), change.from_scheme):
            return False
        try:
            replacement = with_scheme(value, change.from_scheme, change.to_scheme)
            renamed = (
                renamed_string(key, change.to_header, what="header")
                if change.to_header is not None
                else None
            )
        except SiteDecision:
            return False
        self.edits.nodes[id(value)] = replacement
        if renamed is not None:
            self.edits.nodes[id(key)] = renamed
        self.lines.add(self._positions[value].start.line)
        return True


def update_auth_test_expectations(
    repo_dir: Path,
    *,
    header: str,
    from_scheme: str,
    to_scheme: str,
    to_header: str | None,
) -> list[tuple[str, int]]:
    """Rewrite test expectations that pin `from_scheme` for `header`; the `(file, line)`
    of each rewritten expectation, in order. The fields are validated as for
    `apply_change_auth_header` before anything is read. A test file that cannot be read
    or parsed, or that is nested too deeply to walk, is left alone (logged by name): its
    test fails verification if it pins the old scheme."""
    change = validated_change(header, from_scheme, to_scheme, to_header)
    found: list[tuple[str, int]] = []
    for path in iter_python_files(repo_dir):
        file = path.relative_to(repo_dir).as_posix()
        if not is_test_file(file):
            continue
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                _log.warning("auth_tests.skipped", file=file, reason="too large")
                continue
            source = path.read_text(encoding="utf-8")
            wrapper = MetadataWrapper(cst.parse_module(source))
            visitor = _Expectations(change, wrapper.resolve(PositionProvider))
            wrapper.module.visit(visitor)
            if not visitor.edits.nodes:
                continue
            new = wrapper.module.visit(ApplyEdits(visitor.edits)).code
        except (OSError, UnicodeDecodeError, cst.ParserSyntaxError, RecursionError) as exc:
            # Hostile nesting raises RecursionError (scanned repos may be untrusted).
            _log.warning("auth_tests.skipped", file=file, reason=type(exc).__name__)
            continue
        if new != source:
            safe_path(repo_dir, file).write_text(new, encoding="utf-8")
            found += [(file, line) for line in sorted(visitor.lines)]
    return found
