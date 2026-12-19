"""Calls made on an SDK client object: `client = OpenAI()`, then
`client.responses.create(...)`.

`code_search.find_sdk_calls` follows a module's imports; most code that uses an SDK with
client classes calls it through an object instead. This module adds those calls, and only
where the object is certainly a client of the provider's own API:

- a constructor is one in `SDK_CLIENTS`, reached through the module's imports, with no
  `**` argument, no `provider` (openai-python's switch to Amazon Bedrock), no
  `base_addresses` (stripe-python's, e.g. for stripe-mock) and no `base_url` but a literal on
  the provider's own host: the same SDK often talks to another provider's compatible endpoint;
- a name is a client when every binding of it in its scope is such a constructor call
  (`=`, `with ... as`, `:=`), looked up as Python does, so a parameter or a local of the
  same name hides a module's client;
- `self.<name>` is one when every binding of that attribute in the class is (its body, and
  `self.<name>` / `cls.<name>` stores in its methods). Base classes are not followed.

A name any function declares `global` or `nonlocal`, a parameter (its annotation doesn't
show the host), a client returned by a call or imported from another module stay out: they
are left to the LLM Analyst. `find_unfollowed_calls` names the calls that look like one of
these, for a caller that must not miss any.

Calls are reported under the module-level symbols manifests name. openai-python's client has
the module's own paths; stripe-python's doesn't (`stripe.PaymentIntent.modify` is
`client.v1.payment_intents.update`), and `client_paths` derives them.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import urlsplit

from apimend.tools.body_keys import CallStyle
from apimend.tools.url_values import bindings, children_in_scope


def _own_path(tail: str) -> tuple[str, ...]:
    return (tail,)


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _plural(noun: str) -> str:
    if re.search(r"[^aeiou]y$", noun):
        return f"{noun[:-1]}ies"
    return f"{noun}es" if re.search(r"(?:s|x|ch|sh)$", noun) else f"{noun}s"


def _stripe_paths(tail: str) -> tuple[str, ...]:
    """`checkout.Session.create` -> `v1.checkout.sessions.create`, and the same without `v1`
    (deprecated, still works) and with stripe-python's `_async` suffix.

    Checked against stripe-python 17.2.0: of its 438 module-level methods, 358 have the
    derived path and it calls the same operation. The rest are mostly methods of a
    sub-resource (`Customer.create_source`); their derived path doesn't exist, so it matches
    nothing. `tests/registry` pins the path of each symbol a bundled manifest names."""
    *namespace, resource, method = ["", *tail.split(".")]
    service = ".".join([*namespace[1:], _plural(_snake(resource))])
    path = f"{service}.{'update' if method == 'modify' else method}"
    return f"v1.{path}", f"v1.{path}_async", path, f"{path}_async"


# stripe-python's client methods that take `params` first. The others take the object's id
# before it: `payment_intents.update("pi_1", params)`.
_STRIPE_NO_ID = frozenset(
    {
        "create",
        "create_from_calculation",
        "create_preview",
        "create_reversal",
        "delete_where",
        "find",
        "list",
        "preview",
        "report_payment",
    }
)


class _Sdk(NamedTuple):
    constructors: frozenset[str]
    host: str  # the provider's domain: it or any subdomain is the provider's API
    paths: Callable[[str], tuple[str, ...]]  # a symbol without its package -> client paths


# Per package, its client classes. `AzureOpenAI` is left out: it calls Azure, not OpenAI.
SDK_CLIENTS: Mapping[str, _Sdk] = {
    "openai": _Sdk(frozenset({"OpenAI", "AsyncOpenAI"}), "openai.com", _own_path),
    "stripe": _Sdk(frozenset({"StripeClient"}), "stripe.com", _stripe_paths),
}
# A StripeClient call takes no other keyword: an ORM's `user.subscriptions.create(plan=...)`
# isn't one.
_CLIENT_KEYWORDS = frozenset({None, "params", "options"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_INSTANCE = frozenset({"self", "cls"})
_NEWLINE = re.compile(r"\r\n|\r|\n")


class ClientCall(NamedTuple):
    line: int  # 1-based
    column: int  # 1-based, in characters
    symbol: str
    style: CallStyle | None = "sdk"  # how `body_keys` reads its fields; None: it can't


def client_paths(symbol: str) -> tuple[str, ...]:
    """The attribute paths of `symbol` on its SDK's client objects; none without clients."""
    package, _, tail = symbol.partition(".")
    sdk = SDK_CLIENTS.get(package)
    return sdk.paths(tail) if sdk is not None and tail else ()


def client_classes(package: str) -> list[str]:
    """The dotted names of `package`'s client classes (`stripe.StripeClient`)."""
    sdk = SDK_CLIENTS.get(package)
    return sorted(f"{package}.{name}" for name in sdk.constructors) if sdk is not None else []


def _style(package: str, path: str) -> CallStyle:
    if package != "stripe":
        return "sdk"
    method = path.rpartition(".")[2].removesuffix("_async")
    return "params" if method in _STRIPE_NO_ID else "id_params"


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


def find_unfollowed_calls(
    source: str, aliases: Mapping[str, str], symbols: Collection[str]
) -> list[ClientCall]:
    """What looks like a call to one of `symbols` on a client `find_client_calls` can't
    follow: the client came from elsewhere (`get_client().v1.payment_intents.create(...)`),
    or a service or method was kept for later (`intents = client.v1.payment_intents`). Only
    the path says so, so these are leads for a person, never call sites; meant for code that
    is known to use the client class, and for paths as distinctive as stripe-python's."""
    # A kept namespace (`client.v1.checkout`) names only the path's first part after `v1`.
    if not any(path.split(".")[0] in source for s in symbols for path in client_paths(s)):
        return []
    try:
        calls = list(_Module(ast.parse(source), aliases).unfollowed(frozenset(symbols)))
        return _in_characters(source, calls)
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

    def _nodes(self) -> Iterator[tuple[ast.AST, _Scope]]:
        stack: list[tuple[ast.AST, _Scope]] = [(self._module, _Scope(self._module, None))]
        while stack:
            node, scope = stack.pop()
            yield node, scope
            for child in ast.iter_child_nodes(node):
                inner = isinstance(child, (*_FUNCTIONS, ast.ClassDef))
                stack.append((child, _Scope(child, scope) if inner else scope))

    def calls(self, symbols: Collection[str]) -> Iterator[ClientCall]:
        """Calls to `symbols`, with `ast`'s byte columns (0-based)."""
        paths = {(s.split(".", 1)[0], path): s for s in symbols for path in client_paths(s)}
        tails = {path for _, path in paths}
        for node, scope in self._nodes():
            if not isinstance(node, ast.Call):
                continue
            chain = _chain(node.func)
            if chain is None or ".".join(chain[2 if chain[0] == "self" else 1 :]) not in tails:
                continue
            found = self._on_client(chain, scope)
            if found is not None and (symbol := paths.get(found)) is not None:
                yield ClientCall(node.lineno, node.col_offset, symbol, _style(*found))

    def _on_client(self, chain: list[str], scope: _Scope) -> tuple[str, str] | None:
        """The package of the client a chain starts with, and the path after it."""
        if chain[0] == "self":
            package = self._attribute(chain[1], scope) if len(chain) > 1 else None
            return (package, ".".join(chain[2:])) if package is not None else None
        package = self._name(chain[0], scope)
        return (package, ".".join(chain[1:])) if package is not None else None

    def unfollowed(self, symbols: Collection[str]) -> Iterator[ClientCall]:
        """`find_unfollowed_calls`, with `ast`'s byte columns (0-based)."""
        paths = {path: s for s in sorted(symbols) for path in client_paths(s)}
        depths = sorted({path.count(".") + 1 for path in paths}, reverse=True)
        calls: dict[int, ast.Call] = {}
        inner: set[int] = set()  # attributes another attribute is read from
        for node in ast.walk(self._module):
            if isinstance(node, ast.Call):
                calls[id(node.func)] = node
            elif isinstance(node, ast.Attribute):
                inner.add(id(node.value))
        for node, scope in self._nodes():
            if not isinstance(node, ast.Attribute) or id(node) in inner:
                continue
            attributes = _attributes(node)
            if attributes is None or not isinstance(node.ctx, ast.Load):
                continue
            chain = _chain(node)
            followed = self._on_client(chain, scope) if chain is not None else None
            call = calls.get(id(node))
            if call is None:
                kept = _after_v1(attributes) or (followed[1] if followed else "")
                found = {s for path, s in paths.items() if f"{path}.".startswith(f"{kept}.")}
                for symbol in sorted(found) if kept else ():
                    yield ClientCall(node.lineno, node.col_offset, symbol, None)
                continue
            if followed is not None and followed[1] in paths:
                continue  # a call site
            tails = (".".join(attributes[-depth:]) for depth in depths if depth <= len(attributes))
            path = next((tail for tail in tails if tail in paths), None)
            if path is None:
                continue
            if not path.startswith("v1.") and {k.arg for k in call.keywords} - _CLIENT_KEYWORDS:
                continue
            symbol = paths[path]
            style = _style(symbol.split(".", 1)[0], path) if chain is not None else None
            yield ClientCall(call.lineno, call.col_offset, symbol, style)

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
            if keyword.arg in ("provider", "base_addresses") and not _is_none(keyword.value):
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


def _attributes(node: ast.Attribute) -> list[str] | None:
    """The attribute names read from any expression, in order: `f().a.b` -> ["a", "b"]."""
    parts: list[str] = []
    value: ast.expr = node
    while isinstance(value, ast.Attribute):
        if len(parts) >= _MAX_PARTS:
            return None
        parts.append(value.attr)
        value = value.value
    return parts[::-1]


def _after_v1(attributes: list[str]) -> str:
    """The path below a client's `v1`, "" when there is none."""
    return ".".join(attributes[attributes.index("v1") + 1 :]) if "v1" in attributes else ""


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
