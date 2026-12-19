"""Calls made on an SDK client object: `client = OpenAI()`, then
`client.responses.create(...)`.

`code_search.find_sdk_calls` follows a module's imports; most code that uses an SDK with
client classes calls it through an object instead. This module adds those calls, and only
where the object is certainly a client of the provider's own API:

- a constructor is one in `SDK_CLIENTS`, reached through the module's imports, with no
  `**` argument, no `provider` (openai-python's switch to Amazon Bedrock) and no
  `base_url` but a literal on the provider's own host: the same SDK often talks to another
  provider's compatible endpoint;
- a name is a client when every binding of it in its scope is such a constructor call
  (`=`, `with ... as`, `:=`), looked up as Python does, so a parameter or a local of the
  same name hides a module's client;
- `self.<name>` is one when every binding of that attribute in the class is (its body, and
  `self.<name>` / `cls.<name>` stores in its methods). Base classes are not followed.

A name any function declares `global` or `nonlocal`, a parameter (its annotation doesn't
show the host), a client returned by a call or imported from another module stay out: they
are left to the LLM Analyst.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import urlsplit

from apimend.tools.url_values import bindings, children_in_scope


class _Sdk(NamedTuple):
    constructors: frozenset[str]
    host: str  # the provider's domain: it or any subdomain is the provider's API


# Per package, the client classes whose attribute paths are the package's own
# (`OpenAI().responses.create` is `openai.responses.create`). `AzureOpenAI` is left out: it
# calls Azure, not OpenAI.
SDK_CLIENTS: Mapping[str, _Sdk] = {
    "openai": _Sdk(frozenset({"OpenAI", "AsyncOpenAI"}), "openai.com"),
}
# Client classes whose calls no scan sees, per provider id: their paths differ from the
# module's (`client.v1.payment_intents.create` is `stripe.PaymentIntent.create`). A repo that
# builds one may call an operation a release changes without any site saying so.
UNSCANNED_CLIENTS: Mapping[str, tuple[str, ...]] = {"stripe": ("stripe.StripeClient",)}
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_INSTANCE = frozenset({"self", "cls"})
_NEWLINE = re.compile(r"\r\n|\r|\n")


class ClientCall(NamedTuple):
    line: int  # 1-based
    column: int  # 1-based, in characters
    symbol: str


@dataclass(frozen=True)
class _Scope:
    node: ast.AST
    parent: _Scope | None


# Per name: how many times it is bound, and the package of each client bound to it.
class _Bound(NamedTuple):
    counts: Counter[str]
    clients: Mapping[str, list[str]]

    def package(self, name: str) -> str | None:
        """The package `name` is a client of, when every binding of it is one."""
        found = self.clients.get(name, [])
        return found[0] if len(found) == self.counts[name] and len(set(found)) == 1 else None


def find_client_calls(
    source: str, aliases: Mapping[str, str], symbols: Collection[str]
) -> list[ClientCall]:
    """Calls to one of `symbols` through a client object. `aliases` are the module's imports
    (`code_search.import_aliases`)."""
    packages = {s.split(".", 1)[0] for s in symbols} & SDK_CLIENTS.keys()
    if not any(name in source for p in packages for name in SDK_CLIENTS[p].constructors):
        return []
    try:
        calls = list(_Module(ast.parse(source), aliases).calls(frozenset(symbols)))
        return _in_characters(source, calls)
    # Hostile sources exhaust the parser or the walk rather than fail to parse.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []


class _Module:
    def __init__(self, module: ast.Module, aliases: Mapping[str, str]) -> None:
        self._module = module
        self._aliases = aliases
        self._names: dict[int, _Bound] = {}
        self._attributes: dict[int, _Bound] = {}
        self._shared = {
            name
            for node in ast.walk(module)
            if isinstance(node, (ast.Global, ast.Nonlocal))
            for name in node.names
        }

    def calls(self, symbols: Collection[str]) -> Iterator[ClientCall]:
        """Calls to `symbols`, with `ast`'s byte columns (0-based)."""
        tails = {s.split(".", 1)[1] for s in symbols if "." in s}
        stack: list[tuple[ast.AST, _Scope]] = [(self._module, _Scope(self._module, None))]
        while stack:
            node, scope = stack.pop()
            for child in ast.iter_child_nodes(node):
                inner = isinstance(child, (*_FUNCTIONS, ast.ClassDef))
                stack.append((child, _Scope(child, scope) if inner else scope))
            if not isinstance(node, ast.Call):
                continue
            chain = _chain(node.func)
            if chain is None:
                continue
            on_self = chain[0] == "self"
            tail = ".".join(chain[2 if on_self else 1 :])
            if tail not in tails:
                continue
            package = self._attribute(chain[1], scope) if on_self else self._name(chain[0], scope)
            if package is not None and f"{package}.{tail}" in symbols:
                yield ClientCall(node.lineno, node.col_offset, f"{package}.{tail}")

    def _name(self, name: str, scope: _Scope) -> str | None:
        """The package `name` is a client of where `scope` reads it."""
        if name in self._shared:
            return None
        current: _Scope | None = scope
        while current is not None:
            # A class body's names are not visible in its methods.
            if current is scope or not isinstance(current.node, ast.ClassDef):
                bound = self._bound(current.node)
                if bound.counts[name]:
                    return bound.package(name)
            current = current.parent
        return None

    def _attribute(self, name: str, scope: _Scope) -> str | None:
        """The package `self.<name>` is a client of in the method around `scope`."""
        current: _Scope | None = scope
        while current is not None and isinstance(current.node, _FUNCTIONS):
            method = isinstance(current.parent and current.parent.node, ast.ClassDef)
            # `self` is the method's parameter, and nothing in between rebinds it.
            if self._bound(current.node).counts["self"] != (1 if method else 0):
                return None
            current = current.parent
        if current is None or current is scope or not isinstance(current.node, ast.ClassDef):
            return None
        return self._class_attributes(current.node).package(name)

    def _bound(self, node: ast.AST) -> _Bound:
        if id(node) not in self._names:
            clients: dict[str, list[str]] = {}
            counts = bindings(node)
            for child in children_in_scope(node):
                for target, package in self._client_targets(child):
                    if isinstance(target, ast.Name):
                        clients.setdefault(target.id, []).append(package)
                if (
                    isinstance(child, ast.AnnAssign)
                    and child.value is None
                    and isinstance(child.target, ast.Name)
                ):
                    counts[child.target.id] -= 1  # `client: OpenAI` alone binds nothing
            self._names[id(node)] = _Bound(counts, clients)
        return self._names[id(node)]

    def _class_attributes(self, node: ast.ClassDef) -> _Bound:
        if id(node) not in self._attributes:
            body = self._bound(node)
            counts = body.counts.copy()
            clients = {name: list(found) for name, found in body.clients.items()}
            stack: list[ast.AST] = list(node.body)
            while stack:
                child = stack.pop()
                if isinstance(child, ast.ClassDef):
                    continue  # its `self` is another object
                stack.extend(ast.iter_child_nodes(child))
                if (name := _instance_attribute(child)) is not None:
                    counts[name] += 1
                for target, package in self._client_targets(child):
                    if (name := _instance_attribute(target)) is not None:
                        clients.setdefault(name, []).append(package)
                if (
                    isinstance(child, ast.AnnAssign)
                    and child.value is None
                    and (name := _instance_attribute(child.target)) is not None
                ):
                    counts[name] -= 1
            self._attributes[id(node)] = _Bound(counts, clients)
        return self._attributes[id(node)]

    def _client_targets(self, node: ast.AST) -> Iterator[tuple[ast.expr, str]]:
        """What `node` binds to a new client, with the client's package."""
        pairs: list[tuple[ast.expr, ast.expr]] = []
        if isinstance(node, ast.Assign):
            pairs = [(target, node.value) for target in node.targets]
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            pairs = [(node.target, node.value)]
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            pairs = [(node.optional_vars, node.context_expr)]
        for target, value in pairs:
            if (package := self._constructed(value)) is not None:
                yield target, package

    def _constructed(self, value: ast.expr) -> str | None:
        """The package of the client `value` constructs, when it calls the provider's API."""
        if not isinstance(value, ast.Call):
            return None
        chain = _chain(value.func)
        if chain is None or chain[0] not in self._aliases:
            return None
        package, _, name = ".".join([self._aliases[chain[0]], *chain[1:]]).partition(".")
        sdk = SDK_CLIENTS.get(package)
        if sdk is None or name not in sdk.constructors:
            return None
        for keyword in value.keywords:
            if keyword.arg is None:
                return None
            if keyword.arg == "base_url" and not _is_host(keyword.value, sdk.host):
                return None
            if keyword.arg == "provider" and not _is_none(keyword.value):
                return None
        return package


def _is_host(value: ast.expr, host: str) -> bool:
    """Whether a `base_url` argument certainly keeps the provider's host."""
    if _is_none(value):  # the SDK's default
        return True
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        return False
    try:
        found = urlsplit(value.value).hostname or ""
    except ValueError:
        return False
    return found == host or found.endswith(f".{host}")


def _is_none(value: ast.expr) -> bool:
    return isinstance(value, ast.Constant) and value.value is None


def _instance_attribute(node: ast.AST) -> str | None:
    """`x` when `node` binds (or deletes) `self.x` or `cls.x`."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.ctx, (ast.Store, ast.Del))
        and isinstance(node.value, ast.Name)
        and node.value.id in _INSTANCE
    ):
        return node.attr
    return None


_MAX_PARTS = 32  # `code_search.MAX_DOTTED_PARTS`: no SDK symbol is deeper


def _chain(func: ast.expr) -> list[str] | None:
    """`a.b.c` -> ["a", "b", "c"]; None for anything but names and attributes."""
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        if len(parts) >= _MAX_PARTS:
            return None
        parts.append(func.attr)
        func = func.value
    if not isinstance(func, ast.Name):
        return None
    return [func.id, *reversed(parts)]


def _in_characters(source: str, calls: list[ClientCall]) -> list[ClientCall]:
    """`calls` with `ast`'s 0-based UTF-8 byte columns turned into the scanner's 1-based
    character ones. One pass per line, so many calls on one long line stay linear."""
    lines = _NEWLINE.split(source) if calls else []
    by_line: dict[int, list[ClientCall]] = {}
    for call in calls:
        by_line.setdefault(call.line, []).append(call)
    found: list[ClientCall] = []
    for line, here in sorted(by_line.items()):
        if line > len(lines):
            continue
        data = lines[line - 1].encode("utf-8")
        done = characters = 0
        for call in sorted(here, key=lambda c: c.column):
            characters += len(data[done : call.column].decode("utf-8"))
            done = call.column
            found.append(call._replace(column=characters + 1))
    return found
