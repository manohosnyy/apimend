"""Deterministic `rename_symbol` codemod for official-SDK call sites (manifest spec §6),
with libcst.

A site is a call whose callee chain `L.a1...` resolves through the module's imports to
`from`. Names resolve exactly as `code_search.find_sdk_calls` resolves them (its
`import_aliases`: absolute imports only, `import pkg.sub` binding `pkg`), so the sites it
reports are the sites this codemod sees, except calls on a client object (`sdk_clients`),
which are `unresolved` here.

With `F` / `T` the segments of `from` / `to`, `k` the first index where they differ, and
`P` the dotted path the local name `L` is imported as:

- `len(P) <= k`: the changed segment is in the attribute chain. The chain's segments
  after `P` become `T[len(P):]`; the import is not touched. A plain `import` proves only
  the modules it names importable, so the site is `unresolved` when `L` is bound by a
  plain `import` and `to` has another depth than `from`, or by `import a.b` (no `as`)
  whose path spells `from` through the changed segment (`import acmepay.v1` never
  imports `acmepay.v2`).
- `len(P) > k`: the import binds the changed part. The import alone is rewritten, to
  import `T[:len(P)]` as `L` (the local name is kept, so no use of it is renamed), and
  the chain tail after `L` becomes `T[len(P):]`. Only when every use of `L` in the
  module is a reference to `F`, and `L` is bound by exactly one import, of the form
  `import a.b as L` / `import a` / `from a.b import c [as L]`. When `to` has a different
  depth than `from`, nothing shows that `T[:len(P)]` is importable as a module, so only
  a `from` import whose module part stays the same is rewritten (`from a import c as L`
  -> `from a import d as L`); any other import is left `unresolved`.

In a module with a site, every other attribute reference to `F` through the same names
is rewritten too; a module without a site is never touched. Anything else (a dynamic
callee, a relative or star import, a shared import) is `unresolved`, for a human.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import libcst as cst
from libcst.helpers import get_full_name_for_node
from libcst.metadata import MetadataWrapper, ParentNodeProvider, PositionProvider

from apimend.errors import ToolError
from apimend.models import SYMBOL_MAX, SYMBOL_PATTERN, SiteStatus
from apimend.tools.code_search import MAX_DOTTED_PARTS, MAX_SOURCE_BYTES, import_aliases
from apimend.tools.transforms import ApplyEdits, NodeEdits, SiteEdit, is_keyword_name, safe_path

Position = tuple[int, int]


@dataclass(frozen=True)
class _Rename:
    from_: list[str]
    to: list[str]
    k: int  # first index where `from_` and `to` differ

    @property
    def from_text(self) -> str:
        return ".".join(self.from_)

    @property
    def to_text(self) -> str:
        return ".".join(self.to)


@dataclass(frozen=True)
class _Binding:
    """One import alias binding a local name."""

    alias: cst.ImportAlias
    statement: cst.Import | cst.ImportFrom
    path: list[str] | None  # None for a relative import


@dataclass
class _Decision:
    """Whether the references through one local name can be rewritten, and how."""

    detail: str = ""  # empty when they can
    edits: NodeEdits = field(default_factory=NodeEdits)


def _validated(from_symbol: str, to_symbol: str) -> _Rename:
    for name, value in (("from", from_symbol), ("to", to_symbol)):
        if (
            len(value) > SYMBOL_MAX
            or re.fullmatch(SYMBOL_PATTERN, value) is None
            or not all(is_keyword_name(segment) for segment in value.split("."))
        ):
            raise ToolError(
                f"rename_symbol: {name} must match {SYMBOL_PATTERN}, at most {SYMBOL_MAX} "
                "chars, with no keyword segment"
            )
    if from_symbol == to_symbol:
        raise ToolError("rename_symbol: from and to must differ")
    from_, to = from_symbol.split("."), to_symbol.split(".")
    if from_[0] != to[0]:
        raise ToolError("rename_symbol: from and to must share their top-level package")
    k = next(
        (i for i, (a, b) in enumerate(zip(from_, to, strict=False)) if a != b),
        min(len(from_), len(to)),
    )
    return _Rename(from_, to, k)


def _parse(source: str) -> MetadataWrapper:
    try:
        return MetadataWrapper(cst.parse_module(source))
    except cst.ParserSyntaxError as exc:
        raise ToolError(f"cannot parse source: {exc.message}") from exc
    except RecursionError as exc:
        raise ToolError("cannot parse source: nested too deeply") from exc


def _callee_chain(node: cst.BaseExpression) -> list[str] | None:
    """`a.b.c` -> ["a", "b", "c"], with the rules of `code_search._dotted`: names and
    attributes only (no parentheses anywhere), at most `MAX_DOTTED_PARTS` attributes."""
    parts: list[str] = []
    current: cst.BaseExpression = node
    while isinstance(current, cst.Attribute):
        if current.lpar or len(parts) >= MAX_DOTTED_PARTS:
            return None
        parts.append(current.attr.value)
        current = current.value
    if not isinstance(current, cst.Name) or current.lpar:
        return None
    parts.append(current.value)
    return parts[::-1]


def _dotted_node(segments: Sequence[str]) -> cst.Name | cst.Attribute:
    node: cst.Name | cst.Attribute = cst.Name(segments[0])
    for segment in segments[1:]:
        node = cst.Attribute(value=node, attr=cst.Name(segment))
    return node


class _Module:
    """One parsed module: its calls by position, its imports, and the references
    through each local name."""

    def __init__(self, source: str, rename: _Rename) -> None:
        self.wrapper = _parse(source)
        self.rename = rename
        self.aliases = import_aliases(source)
        try:
            self._positions = self.wrapper.resolve(PositionProvider)
            self._parents = self.wrapper.resolve(ParentNodeProvider)
        except RecursionError as exc:  # hostile nesting (scanned repos may be untrusted)
            raise ToolError("cannot parse source: nested too deeply") from exc
        self._calls = self._index_calls()
        self._bindings: dict[str, list[_Binding]] = {}
        self._star = False
        self._index_imports()

    def _index_calls(self) -> dict[Position, cst.Call]:
        """Innermost call starting at each 1-based (line, column)."""
        calls: dict[Position, cst.Call] = {}
        spans: dict[Position, Position] = {}
        for node, pos in self._positions.items():
            if not isinstance(node, cst.Call):
                continue
            key = (pos.start.line, pos.start.column + 1)
            end = (pos.end.line, pos.end.column)
            if key not in spans or end < spans[key]:
                calls[key], spans[key] = node, end
        return calls

    def _index_imports(self) -> None:
        for node in self._parents:
            if isinstance(node, cst.Import):
                for alias in node.names:
                    dotted = (get_full_name_for_node(alias.name) or "").split(".")
                    local = alias.evaluated_alias or dotted[0]
                    self._bind(local, _Binding(alias, node, dotted))
            elif isinstance(node, cst.ImportFrom):
                if isinstance(node.names, cst.ImportStar):
                    self._star = True
                    continue
                module = get_full_name_for_node(node.module) if node.module else None
                for alias in node.names:
                    name = alias.evaluated_name
                    local = alias.evaluated_alias or name
                    path = None if node.relative or not module else [*module.split("."), name]
                    self._bind(local, _Binding(alias, node, path))

    def _bind(self, local: str, binding: _Binding) -> None:
        self._bindings.setdefault(local, []).append(binding)

    # Sites -------------------------------------------------------------------------

    def site(self, line: int, column: int) -> tuple[SiteStatus, str, str]:
        """(status, detail, local name) of the call at a site; the name is set only for
        a call to `from`, whose outcome is the decision for that name."""
        call = self._calls.get((line, column))
        if call is None:
            return "unresolved", f"no call at {line}:{column}", ""
        chain = _callee_chain(call.func)
        if chain is None:
            return "unresolved", "the callee is not a dotted name", ""
        head = chain[0]
        if head not in self.aliases:
            return "unresolved", self._unimported(head), ""
        resolved = [*self.aliases[head].split("."), *chain[1:]]
        if resolved == self.rename.to:
            return "not_present", f"already calls `{self.rename.to_text}`", ""
        if resolved != self.rename.from_:
            return "unresolved", f"the call is to `{'.'.join(resolved)}`", ""
        return "applied", "", head

    def _unimported(self, head: str) -> str:
        if any(b.path is None for b in self._bindings.get(head, [])):
            return f"`{head}` comes from a relative import"
        if self._star:
            return f"`{head}` may come from a star import"
        return f"`{head}` is not imported"

    # Decisions -----------------------------------------------------------------------

    def candidates(self) -> list[str]:
        """Local names imported as a prefix of `from`: the names references go through."""
        from_ = self.rename.from_
        return [
            local
            for local, dotted in self.aliases.items()
            if (path := dotted.split(".")) == from_[: len(path)]
        ]

    def decide(self, local: str) -> _Decision:
        rename = self.rename
        path = self.aliases[local].split(".")
        tail = rename.to[len(path) :]
        decision = _Decision()
        refs = self._references(local, len(rename.from_) - len(path))
        if len(path) <= rename.k:
            if rename.to[: len(path)] != path:  # cannot happen: `to` shares the first k
                return _Decision(f"`{rename.to_text}` is not under `{'.'.join(path)}`")
            problem = self._chain_import_problem(local)
            if problem:
                return _Decision(problem)
        else:
            if any(ref is None for ref in refs):
                return _Decision(f"`{local}` is used for other names too")
            if len(rename.to) < len(path):
                return _Decision(
                    f"`{local}` imports `{'.'.join(path)}`, deeper than `{rename.to_text}`"
                )
            problem = self._import_edit(local, path, decision.edits)
            if problem:
                return _Decision(problem)
        for ref in refs:
            if ref is not None:
                self._respell(ref, tail, decision.edits)
        return decision

    def _references(self, local: str, depth: int) -> list[list[cst.Name | cst.Attribute] | None]:
        """Every use of `local` outside imports: the chain `[L, L.a1, ...]` of `depth`
        attributes that spells `from`, or None for a use that is not a reference to it."""
        found: list[list[cst.Name | cst.Attribute] | None] = []
        want = self.rename.from_[len(self.rename.from_) - depth :]
        for node in self._parents:
            if not isinstance(node, cst.Name) or node.value != local or self._not_a_use(node):
                continue
            chain: list[cst.Name | cst.Attribute] = [node]
            current: cst.Name | cst.Attribute = node
            while len(chain) <= depth and not current.lpar:
                parent = self._parents.get(current)
                if not isinstance(parent, cst.Attribute) or parent.value is not current:
                    break
                chain.append(parent)
                current = parent
            spelled = [n.attr.value for n in chain[1:] if isinstance(n, cst.Attribute)]
            found.append(chain if spelled == want and len(chain) == depth + 1 else None)
        return found

    def _not_a_use(self, node: cst.Name) -> bool:
        """An attribute name (`x.L`), a keyword (`f(L=1)`), or a name in an import."""
        parent = self._parents.get(node)
        if isinstance(parent, cst.Attribute) and parent.attr is node:
            return True
        if isinstance(parent, cst.Arg) and parent.keyword is node:
            return True
        current: cst.CSTNode | None = parent
        while current is not None and not isinstance(current, cst.BaseStatement):
            if isinstance(current, cst.Import | cst.ImportFrom):
                return True
            current = self._parents.get(current)
        return False

    def _chain_import_problem(self, local: str) -> str:
        """Why the chain after `local` cannot be respelled, or "". A plain `import`
        proves only the modules it names importable: with `to` at another depth than
        `from`, `to`'s new module path may never be imported; and `import a.b` (no `as`)
        whose path spells `from` up to the changed segment imports the old submodule,
        never the new one."""
        rename = self.rename
        for binding in self._bindings.get(local, []):
            if not isinstance(binding.statement, cst.Import) or binding.path is None:
                continue
            dotted = binding.path
            if len(rename.to) != len(rename.from_):
                return f"`{rename.to_text}` changes depth and `{local}` is a plain import"
            k = rename.k
            if (
                binding.alias.asname is None
                and k < len(dotted)
                and dotted[: k + 1] == rename.from_[: k + 1]
            ):
                return (
                    f"`import {'.'.join(dotted)}` does not import `{'.'.join(rename.to[: k + 1])}`"
                )
        return ""

    def _import_edit(self, local: str, path: list[str], edits: NodeEdits) -> str:
        """Rewrite the one import binding `local` to import `to[:len(path)]` as `local`;
        returns why it cannot be, or ""."""
        bindings = self._bindings.get(local, [])
        if len(bindings) != 1:
            return f"`{local}` is bound by more than one import"
        binding = bindings[0]
        if binding.path != path:
            return f"cannot rewrite the import of `{local}`"
        new = self.rename.to[: len(path)]
        statement = binding.statement
        if len(self.rename.to) != len(self.rename.from_) and (
            isinstance(statement, cst.Import) or new[:-1] != path[:-1]
        ):
            # The old import proves `from[:len(P)]` (or its module part) importable;
            # at another depth nothing proves the same of `to[:len(P)]`.
            return f"the import of `{local}` would change depth"
        asname = binding.alias.asname or (
            cst.AsName(name=cst.Name(local)) if new[-1] != local else None
        )
        if isinstance(statement, cst.Import):
            edits.nodes[id(binding.alias)] = binding.alias.with_changes(
                name=_dotted_node(new), asname=asname
            )
            return ""
        alias = binding.alias.with_changes(name=cst.Name(new[-1]), asname=asname)
        if new[:-1] == path[:-1]:
            edits.nodes[id(binding.alias)] = alias
            return ""
        if isinstance(statement.names, cst.ImportStar) or len(statement.names) != 1:
            return f"the import of `{local}` also imports other names"
        edits.nodes[id(statement)] = statement.with_changes(
            module=_dotted_node(new[:-1]), names=[alias]
        )
        return ""

    @staticmethod
    def _respell(chain: list[cst.Name | cst.Attribute], tail: list[str], edits: NodeEdits) -> None:
        """Replace the chain `[L, L.a1, ...]` (its last node spelling `from`) by `L`
        followed by `tail`, reusing the old nodes' dots where it can."""
        old = [n for n in chain[1:] if isinstance(n, cst.Attribute)]
        if [n.attr.value for n in old] == tail:
            return
        last = chain[-1]
        node: cst.Name | cst.Attribute = chain[0]
        for index, segment in enumerate(tail):
            if index < len(old):
                node = old[index].with_changes(
                    value=node, attr=old[index].attr.with_changes(value=segment), lpar=[], rpar=[]
                )
            else:
                node = cst.Attribute(value=node, attr=cst.Name(segment))
        edits.nodes[id(last)] = node.with_changes(lpar=last.lpar, rpar=last.rpar)


def _rename_in_module(
    module: _Module, sites: Sequence[Position]
) -> tuple[list[SiteEdit], NodeEdits]:
    found = [(line, column, *module.site(line, column)) for line, column in sites]
    edits = NodeEdits()
    decisions: dict[str, _Decision] = {}
    if any(local for *_, local in found):  # a module without a site is never touched
        for local in module.candidates():
            decisions[local] = decision = module.decide(local)
            if not decision.detail:
                edits.nodes.update(decision.edits.nodes)
    results: list[SiteEdit] = []
    for line, column, status, detail, local in found:
        if local and decisions[local].detail:
            status, detail = "unresolved", decisions[local].detail
        results.append(SiteEdit(line=line, column=column, status=status, detail=detail))
    return results, edits


def rename_symbol_in_source(
    source: str, *, sites: Sequence[tuple[int, int]], from_symbol: str, to_symbol: str
) -> tuple[str, list[SiteEdit]]:
    """Rename `from_symbol` to `to_symbol` at the calls starting at each 1-based
    `(line, column)`, and at every other reference to it in the module."""
    rename = _validated(from_symbol, to_symbol)
    module = _Module(source, rename)
    results, edits = _rename_in_module(module, sites)
    if not edits.nodes:
        return source, results
    return module.wrapper.module.visit(ApplyEdits(edits)).code, results


def apply_rename_symbol(
    repo_dir: Path, *, sites: Sequence[tuple[str, int, int]], from_symbol: str, to_symbol: str
) -> list[tuple[str, SiteEdit]]:
    """`rename_symbol_in_source` over every `(file, line, column)` site of a change,
    each file read once and written back once, only if it changed."""
    rename = _validated(from_symbol, to_symbol)
    by_file: dict[str, list[Position]] = {}
    for file, line, column in sites:
        safe_path(repo_dir, file)
        by_file.setdefault(file, []).append((line, column))
    outcomes: dict[tuple[str, int, int], SiteEdit] = {}
    for file, positions in by_file.items():
        path = safe_path(repo_dir, file)
        try:
            if path.stat().st_size > MAX_SOURCE_BYTES:
                raise ToolError(f"{file} is too large")
            source = path.read_bytes().decode("utf-8")
            module = _Module(source, rename)
        except (OSError, UnicodeDecodeError, ToolError):
            detail = f"cannot read or parse {file}"
            for line, column in positions:
                outcomes[(file, line, column)] = SiteEdit(
                    line=line, column=column, status="unresolved", detail=detail
                )
            continue
        results, edits = _rename_in_module(module, positions)
        for edit in results:
            outcomes[(file, edit.line, edit.column)] = edit
        if edits.nodes:
            new = module.wrapper.module.visit(ApplyEdits(edits)).code
            if new != source:
                path.write_text(new, encoding="utf-8")
    return [(file, outcomes[(file, line, column)]) for file, line, column in sites]
