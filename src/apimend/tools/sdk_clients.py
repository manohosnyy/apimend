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

stripe-python's objects make calls too: `intent.confirm()` is `stripe.PaymentIntent.confirm`.
`find_returned_object_calls` adds those where every binding of the name, looked up the same
way, is a stripe-python call that returns that class, or the call is chained to one.
`customer.save()` is `stripe.Customer.modify`, sending the attributes set on the object
(`saved_fields`).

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
from apimend.tools.saved_fields import SavedFields, SavedObjects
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


# stripe-python's methods that return an object of their own class (17.2.0: checked on every
# class of the bundled symbols).
_STRIPE_RETURNS_OWN = frozenset(
    {
        "apply_customer_balance",
        "cancel",
        "capture",
        "confirm",
        "create",
        "increment_authorization",
        "migrate",
        "modify",
        "pause",
        "reject",
        "resume",
        "retrieve",
        "verify_microdeposits",
    }
)


class _Sdk(NamedTuple):
    constructors: frozenset[str]
    host: str  # the provider's domain: it or any subdomain is the provider's API
    paths: Callable[[str], tuple[str, ...]]  # a symbol without its package -> client paths
    returns_own: frozenset[str] = frozenset()  # methods that return their own class's object


_SAVE = "save"  # an object's method that sends what `modify` would
# Methods called on the class, not on an object of it.
_STRIPE_NO_OBJECT = _STRIPE_NO_ID | {"modify", "retrieve"}


# Per package, its client classes. `AzureOpenAI` is left out: it calls Azure, not OpenAI.
SDK_CLIENTS: Mapping[str, _Sdk] = {
    "openai": _Sdk(frozenset({"OpenAI", "AsyncOpenAI"}), "openai.com", _own_path),
    "stripe": _Sdk(frozenset({"StripeClient"}), "stripe.com", _stripe_paths, _STRIPE_RETURNS_OWN),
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
    saved: SavedFields | None = None  # the fields of a `save()`, which no argument shows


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


# Per name: how many times it is bound, the package of each client bound to it, and the values.
class _Bound(NamedTuple):
    counts: Counter[str]
    clients: Mapping[str, list[str]]
    values: Mapping[str, list[ast.expr]] = {}  # what each name is assigned, where shown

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


def find_returned_object_calls(
    source: str, aliases: Mapping[str, str], symbols: Collection[str]
) -> list[ClientCall]:
    """Calls to one of `symbols` on an object the SDK returned (`intent.confirm()`)."""
    methods = _object_methods(symbols)
    if not any(f".{name}" in source for name in methods):
        return []
    try:
        calls = list(_Module(ast.parse(source), aliases).object_calls(methods))
        return _in_characters(source, calls)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []


def find_unfollowed_object_calls(
    source: str, aliases: Mapping[str, str], symbols: Collection[str]
) -> list[ClientCall]:
    """Calls named like one of `symbols` on an object nothing shows the class of. The name
    proves little (`payment.confirm()` is often a database record's), so a caller needs more,
    such as the field the call sends. Leads, never call sites."""
    methods = {
        name: owners
        for name, owners in _object_methods(symbols).items()
        if name.removesuffix("_async") not in _STRIPE_NO_OBJECT
    }
    if not any(f".{name}" in source for name in methods):
        return []
    try:
        module = _Module(ast.parse(source), aliases)
        return _in_characters(source, list(module.unfollowed_object_calls(methods)))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []


# Per method name, `_async` included, the symbol it is on each class: `confirm` ->
# {"stripe.PaymentIntent": "stripe.PaymentIntent.confirm"}; `save` is the class's `modify`.
_Methods = Mapping[str, Mapping[str, str]]


def _object_methods(symbols: Collection[str]) -> _Methods:
    methods: dict[str, dict[str, str]] = {}
    for symbol in sorted(symbols):
        owner, _, method = symbol.rpartition(".")
        package, _, resource = owner.partition(".")
        sdk = SDK_CLIENTS.get(package)
        if sdk is None or not sdk.returns_own or not resource:
            continue
        for name in (method, f"{method}_async", *([_SAVE] if method == "modify" else [])):
            methods.setdefault(name, {})[owner] = symbol
    return methods


class _MethodCall(NamedTuple):
    call: ClientCall  # its symbol left empty
    method: str
    chain: list[str]  # the dotted name it is called on; empty for any other expression
    owner: str | None  # the SDK class of that object
    arguments: bool  # any but `idempotency_key`


class _Module:
    def __init__(self, module: ast.Module, aliases: Mapping[str, str]) -> None:
        self._module = module
        self._aliases = aliases
        self._names: dict[int, _Bound] = {}
        self._attributes: dict[int, _Bound] = {}
        self._objects: dict[tuple[int, str], str | None] = {}
        self._saved: dict[int, SavedObjects] = {}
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

    def object_calls(self, methods: _Methods) -> Iterator[ClientCall]:
        """Calls to `methods` on an object of their class, with `ast`'s byte columns."""
        for found in self._method_calls(methods):
            symbol = methods[found.method].get(found.owner) if found.owner is not None else None
            if symbol is not None:
                yield found.call._replace(symbol=symbol)

    def unfollowed_object_calls(self, methods: _Methods) -> Iterator[ClientCall]:
        """Calls named like `methods` on an object of no known class, likewise."""
        for found in self._method_calls(methods):
            if found.owner is not None or (found.chain and found.chain[0] in self._aliases):
                continue
            # `save(update_fields=...)` and `self.save()` are a database record's.
            if found.method == _SAVE and (found.arguments or found.chain in (["self"], ["cls"])):
                continue
            for symbol in methods[found.method].values():
                yield found.call._replace(symbol=symbol)

    def _method_calls(self, methods: _Methods) -> Iterator[_MethodCall]:
        """Each call whose method is named in `methods`, with the SDK class of the object it
        is made on where the source shows it."""
        producers = _producers({owner for owners in methods.values() for owner in owners})
        for node, scope in self._nodes():
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            method, value = node.func.attr, node.func.value
            if method not in methods:
                continue
            chain = _chain(value)
            if isinstance(value, ast.Name):
                owner = self._object(value.id, scope, producers)
            else:
                owner = self._returned(value, scope, producers)
            style: CallStyle | None = "sdk" if chain is not None else "chained"
            saved: SavedFields | None = None
            if method == _SAVE:
                if chain is None:
                    continue  # `retrieve(...).save()`: no change to send
                saved, style = self._saved_fields(node, chain, scope), None
            call = ClientCall(node.lineno, node.col_offset, "", style, saved)
            arguments = bool(node.args) or any(k.arg != "idempotency_key" for k in node.keywords)
            yield _MethodCall(call, method, chain or [], owner, arguments)

    def _saved_fields(self, call: ast.Call, chain: list[str], scope: _Scope) -> SavedFields:
        if id(scope.node) not in self._saved:
            self._saved[id(scope.node)] = SavedObjects(scope.node)
        found = self._saved[id(scope.node)].fields(call, chain)
        # An object of an outer scope may be changed there too.
        here = self._bound(scope.node).counts[chain[0]] > 0
        return found._replace(complete=found.complete and here)

    def _object(self, name: str, scope: _Scope, producers: Mapping[str, str]) -> str | None:
        """The SDK class `name` is an object of where `scope` reads it: every binding of it is
        a call that returns one, `None`, or a method of the object that returns it again."""
        if name in self._shared:
            return None
        current: _Scope | None = scope
        while current is not None:
            if current is scope or not isinstance(current.node, ast.ClassDef):
                bound = self._bound(current.node)
                if bound.counts[name]:
                    key = (id(current.node), name)
                    if key not in self._objects:
                        self._objects[key] = self._bound_object(name, bound, current, producers)
                    return self._objects[key]
            current = current.parent
        return None

    def _bound_object(
        self, name: str, bound: _Bound, scope: _Scope, producers: Mapping[str, str]
    ) -> str | None:
        values = bound.values.get(name, [])
        if len(values) != bound.counts[name]:
            return None
        found = {
            self._returned(value, scope, producers)
            for value in values
            if not _is_none(value) and not _returns_itself(value, name)
        }
        return found.pop() if len(found) == 1 else None

    def _returned(self, value: ast.expr, scope: _Scope, producers: Mapping[str, str]) -> str | None:
        """The SDK class of the object `value` returns, when it is a call that shows it."""
        if isinstance(value, ast.Await):
            value = value.value
        chain = _chain(value.func) if isinstance(value, ast.Call) else None
        if chain is None:
            return None
        if chain[0] in self._aliases:
            return _returned_class(".".join([self._aliases[chain[0]], *chain[1:]]))
        found = self._on_client(chain, scope)
        if found is None:
            return None
        # A path no known class has still shows that the object is none of those.
        path = f"{found[0]}:{found[1]}"
        return producers.get(path, path)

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
            values: dict[str, list[ast.expr]] = {}
            counts = bindings(node)
            for child in children_in_scope(node):
                if not isinstance(child, ast.withitem):  # `__enter__` may return another object
                    for target, value in _assigned(child):
                        if isinstance(target, ast.Name):
                            values.setdefault(target.id, []).append(value)
                for target, package in self._client_targets(child):
                    if isinstance(target, ast.Name):
                        clients.setdefault(target.id, []).append(package)
                if (
                    isinstance(child, ast.AnnAssign)
                    and child.value is None
                    and isinstance(child.target, ast.Name)
                ):
                    counts[child.target.id] -= 1  # `client: OpenAI` alone binds nothing
            self._names[id(node)] = _Bound(counts, clients, values)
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
        for target, value in _assigned(node):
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


def _assigned(node: ast.AST) -> list[tuple[ast.expr, ast.expr]]:
    """What `node` binds, each with its value; a `with` item's value is its context."""
    if isinstance(node, ast.Assign):
        return [(target, node.value) for target in node.targets]
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        return [(node.target, node.value)]
    if isinstance(node, ast.withitem) and node.optional_vars is not None:
        return [(node.optional_vars, node.context_expr)]
    return []


def _returned_class(called: str) -> str | None:
    """The class of the object a call to the dotted name `called` returns: the class itself
    (`stripe.PaymentIntent(...)`), or a method of it that returns its own object."""
    owner, _, name = called.rpartition(".")
    sdk = SDK_CLIENTS.get(called.split(".", 1)[0])
    if sdk is None or not sdk.returns_own or not owner:
        return None
    if name[:1].isupper():
        return called
    return owner if name.removesuffix("_async") in sdk.returns_own and "." in owner else None


def _producers(owners: Collection[str]) -> dict[str, str]:
    """The client calls (`<package>:<path>`) that return an object of one of `owners`, each
    with its class."""
    return {
        f"{package}:{path}": owner
        for owner in owners
        for package in [owner.split(".", 1)[0]]
        for method in SDK_CLIENTS[package].returns_own
        for path in client_paths(f"{owner}.{method}")
    }


def _returns_itself(value: ast.expr, name: str) -> bool:
    """`intent.confirm(...)` assigned to `intent`: an object of the class it already had."""
    if isinstance(value, ast.Await):
        value = value.value
    chain = _chain(value.func) if isinstance(value, ast.Call) else None
    if chain is None or len(chain) != 2 or chain[0] != name:
        return False
    method = chain[1].removesuffix("_async")
    return method in _STRIPE_RETURNS_OWN or method in (_SAVE, "refresh")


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
