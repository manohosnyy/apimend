"""Which API version a repository pins, and the bundled release that comes next.

Deterministic: no LLM, no network, and the repo's code never runs. Every file scan reads
(`code_search.iter_python_sources`, so the same skipped dirs) is parsed with `ast`, so a
version in a comment or a docstring is not a pin. A pin is a string sent under a
provider's versioning header (`versioning.header` of its bundled manifests):

- a dict entry `{"Stripe-Version": "..."}`: `headers=`, a module dict, `.update({...})`;
- a subscript store `headers["Stripe-Version"] = "..."` (`session.headers[...]` too);

header names compared case-insensitively. For Stripe also `stripe.api_version = "..."`
(through `import stripe` or `import stripe as s`), a `stripe_version="..."` keyword
argument on any call, and a `"stripe_version"` key like a header's
(`options={"stripe_version": "..."}`). These are stripe-python's own settings:
`find_sdk_pins` gives their places, which are the call sites of a version bump in a repo
that sends no raw HTTP request to Stripe.

The value is a string literal, or a name for a module string constant of the same file
(`url_values.module_constants`) that no enclosing function or class binds; a constant is
located at its assignment. Anything else (an f-string, a constant imported from another
module, a parameter) is not read: no pin is better than a guessed one. Text that doesn't
look like a version (`VERSION_PATTERN`) is not one either.

A repo that sets no version at all sends the one its SDK does. `find_sent_versions` takes
that from the locked release (`sdk_versions`), only when no version is set anywhere: one
set in a way this module can't read (`stripe.api_version = settings.VERSION`) also
counts as set. `find_version_places` gives where the code could set one: next to each
`stripe.api_key = ...`, without which no module-level call works, and on each
`StripeClient(...)`.

A provider may document the version it uses for a request that sends none
(`versioning.default_version` of its manifests: GitHub does, Stripe's depends on the
account). `find_assumed_version` takes it when a `requests` or `httpx` call goes to one of
the provider's `hosts` and no file names the version header, which would mean the code
sets a version, read or not. That is weaker evidence than a pin: the release after it is
in `Detection.unsure`.

`detect` then chooses at most one release per provider: the bundled release whose
`from_version` is the pin, or that lists the pin in its `also_from` (an earlier version of
the same named release). Several versions pinned: the oldest is the pin. No match: nothing
is chosen, never a later release across a gap, and the reason says why. One release per
provider per run, like Dependabot's one bump at a time.

It also lists the releases the pin is already past (`Detection.past`): the version moved, by
hand or with an SDK upgrade, but the code may still be written for the older one. Whether
it is takes a scan, which is not done here: this module stays offline.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ConfigDict

from apimend.tools.code_search import find_http_calls_in_source, iter_python_sources
from apimend.tools.http_resolver import url_host_and_path
from apimend.tools.sdk_versions import LockedVersion, SdkPins, locked_versions, sdk_for
from apimend.tools.url_values import FunctionNames, Scope, module_constants

STRIPE = "stripe"
STRIPE_HEADER = "Stripe-Version"
STRIPE_OPTION = "stripe_version"
STRIPE_CLIENT = "StripeClient"
# `SdkPin.name`, and the `client` of the call sites a version bump gets from them.
SDK_PINS = frozenset({"stripe.api_version", STRIPE_OPTION})
# `VersionPlace.name`, and the `client` of the sites a bump gets from them when the code
# sets no version.
SDK_PLACES = frozenset({"stripe.api_key", "stripe.StripeClient"})
# What a pinned version may look like: `2026-05-01`, `2025-08-27.basil`. Anything else
# found under a version header is ignored, so no odd text reaches the output.
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# On the host of a REST API, but no part of it: its requests have no version.
_GRAPHQL_PATH = "/graphql"
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_SCOPES = (*_FUNCTIONS, ast.ClassDef)


class PinnedVersion(BaseModel):
    """One version string a provider's requests are pinned to, and where it is written."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    version: str
    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based


class SdkPin(BaseModel):
    """Where code sets the API version through the provider's SDK: the version's literal,
    or the assignment of the module constant that holds it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str  # one of `SDK_PINS`
    version: str
    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based
    column: int  # 1-based, in characters


class VersionPlace(BaseModel):
    """Where code that sets no API version could set it: the `stripe.api_key = ...`
    statement it goes after, or the `StripeClient(...)` call it goes into."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str  # one of `SDK_PLACES`
    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based
    column: int  # 1-based, in characters


class SdkDefault(BaseModel):
    """The API version a repo sends because its locked SDK release does."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    package: str
    locked: LockedVersion
    api_version: str | None
    reason: str | None  # set exactly when `api_version` is None
    versions: tuple[str, ...] = ()  # all that the locked releases send: several if they differ


class AssumedVersion(BaseModel):
    """The version a provider uses for the requests of a repo that names none, and the
    first call it is assumed for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based


class BundledRelease(BaseModel):
    """What `detect` needs to know of one bundled manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str  # registry id, `<provider dir>/<file stem>`
    provider: str
    provider_name: str
    header: str  # the provider's `versioning.header`
    from_version: str
    also_from: tuple[str, ...] = ()  # older versions the release can start from too
    to_version: str
    default_version: str | None = None  # the provider's `versioning.default_version`
    hosts: tuple[str, ...] = ()  # and `versioning.hosts`


class Detection(BaseModel):
    """One provider's pins and the release that comes next, or why there is none."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    pins: tuple[PinnedVersion, ...]  # every place found, sorted by file and line
    pin: str | None  # the oldest version pinned; None when they can't be ordered
    next_release: str | None  # a registry id
    reason: str | None  # set exactly when `next_release` is None
    sdk: SdkDefault | None = None  # set when the code sets no version: `pins` is empty
    # Registry ids of the releases that end at `pin` or before it, oldest first. The version
    # moved past them, which doesn't say the code did.
    past: tuple[str, ...] = ()
    assumed: AssumedVersion | None = None  # set when `pin` is the provider's default

    @property
    def certain(self) -> str | None:
        """The next release, unless the version it starts from is only assumed."""
        return None if self.assumed is not None else self.next_release

    @property
    def unsure(self) -> tuple[str, ...]:
        """The releases that may not matter to the code, oldest first: the past ones, and the
        next one when the version is assumed. A scan can tell."""
        if self.assumed is None or self.next_release is None:
            return self.past
        return (*self.past, self.next_release)


def _class_binds(cls: ast.ClassDef, name: str) -> bool:
    """Whether a class body binds `name` (a use in the body itself would see it)."""
    stack: list[ast.AST] = list(cls.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                return True
            continue
        if isinstance(node, ast.Lambda):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == name:
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            (alias.asname or alias.name.split(".", 1)[0]) == name for alias in node.names
        ):
            return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _constant_places(module: ast.Module, names: Collection[str]) -> dict[str, tuple[int, int]]:
    """The line and column of each module constant's one top-level assignment."""
    places: dict[str, tuple[int, int]] = {}
    for stmt in module.body:
        target: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
        if isinstance(target, ast.Name) and target.id in names:
            places.setdefault(target.id, (stmt.lineno, stmt.col_offset))
    return places


def _client_names(module: ast.Module) -> set[str]:
    """Names `from stripe import StripeClient [as C]` binds."""
    return {
        alias.asname or alias.name
        for node in ast.walk(module)
        if isinstance(node, ast.ImportFrom)
        and not node.level
        and (node.module or "").split(".", 1)[0] == STRIPE
        for alias in node.names
        if alias.name == STRIPE_CLIENT
    }


def _stripe_names(module: ast.Module) -> set[str]:
    """Names bound to the `stripe` module by `import stripe` / `import stripe as s`."""
    return {
        alias.asname or alias.name
        for node in ast.walk(module)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == STRIPE
    }


class _Finder:
    def __init__(self, module: ast.Module, file: str, by_header: Mapping[str, str]) -> None:
        self._file = file
        self._by_header = by_header
        self._stripe = STRIPE in by_header.values()
        self._stripe_names = _stripe_names(module) if self._stripe else set[str]()
        self._constants = module_constants(module)
        self._places = _constant_places(module, self._constants)
        self._functions: dict[int, FunctionNames] = {}
        self.found: set[PinnedVersion] = set()
        # (name, version, line, 0-based column in UTF-8 bytes) of each stripe-python pin
        self.sdk: set[tuple[str, str, int, int]] = set()
        # (provider, line) of each version set to something that can't be read
        self.unread: set[tuple[str, int]] = set()
        self._client_names = _client_names(module) if self._stripe else set[str]()

    def _resolve(self, expr: ast.expr, scopes: Sequence[ast.AST]) -> tuple[str, int, int] | None:
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value, expr.lineno, expr.col_offset
        if not isinstance(expr, ast.Name):
            return None
        functions: list[FunctionNames] = []
        for scope in scopes:
            if isinstance(scope, ast.ClassDef):
                if _class_binds(scope, expr.id):
                    return None
            elif isinstance(scope, _FUNCTIONS):
                names = self._functions.setdefault(id(scope), FunctionNames(scope))
                functions.append(names)
        text = Scope(self._constants, functions).constant(expr.id)
        if text is None:
            return None
        return text, *self._places[expr.id]

    def _add(
        self, provider: str, expr: ast.expr, scopes: Sequence[ast.AST], sdk: str | None = None
    ) -> None:
        """Keep the pin `expr` is, if it is one. `sdk`: its name when an SDK setting."""
        resolved = self._resolve(expr, scopes)
        if resolved is None or not VERSION_PATTERN.match(resolved[0]):
            self.unread.add((provider, expr.lineno))
            return
        version, line, column = resolved
        self.found.add(
            PinnedVersion(provider=provider, version=version, file=self._file, line=line)
        )
        if sdk is not None:
            self.sdk.add((sdk, version, line, column))

    def _keyed(self, key: ast.expr | None, value: ast.expr, scopes: Sequence[ast.AST]) -> None:
        """`{<key>: <value>}` or `x[<key>] = <value>`."""
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            return
        provider = self._by_header.get(key.value.lower())
        if provider is not None:
            self._add(provider, value, scopes)
        elif self._stripe and key.value == STRIPE_OPTION:
            self._add(STRIPE, value, scopes, STRIPE_OPTION)

    def _store(self, target: ast.expr, value: ast.expr, scopes: Sequence[ast.AST]) -> None:
        if isinstance(target, ast.Subscript):
            self._keyed(target.slice, value, scopes)
        elif (
            self._stripe
            and isinstance(target, ast.Attribute)
            and target.attr == "api_version"
            and isinstance(target.value, ast.Name)
            and target.value.id in self._stripe_names
        ):
            self._add(STRIPE, value, scopes, "stripe.api_version")

    def check(self, node: ast.AST, scopes: Sequence[ast.AST]) -> None:
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                self._keyed(key, value, scopes)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                self._store(target, node.value, scopes)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            self._store(node.target, node.value, scopes)
        elif isinstance(node, ast.Call) and self._stripe:
            for keyword in node.keywords:
                if keyword.arg == STRIPE_OPTION:
                    self._add(STRIPE, keyword.value, scopes, STRIPE_OPTION)
                elif keyword.arg is None and self.is_client(node):
                    self.unread.add((STRIPE, node.lineno))  # `**` may hold the version
            if self._sets_attribute(node):
                self.unread.add((STRIPE, node.lineno))

    def is_client(self, node: ast.Call) -> bool:
        """`StripeClient(...)` or `stripe.StripeClient(...)`."""
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in self._client_names
        return (
            isinstance(func, ast.Attribute)
            and func.attr == STRIPE_CLIENT
            and isinstance(func.value, ast.Name)
            and func.value.id in self._stripe_names
        )

    def _sets_attribute(self, node: ast.Call) -> bool:
        """`setattr(stripe, "api_version", ...)`, `monkeypatch.setattr` the same way."""
        func, args = node.func, node.args
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        return (
            name == "setattr"
            and len(args) >= 2
            and isinstance(args[0], ast.Name)
            and args[0].id in self._stripe_names
            and isinstance(args[1], ast.Constant)
            and args[1].value == "api_version"
        )

    def places(self, node: ast.AST) -> Iterator[tuple[str, int, int]]:
        """(name, line, 0-based column in UTF-8 bytes) of each `VersionPlace` at `node`."""
        if isinstance(node, ast.Call):
            if self.is_client(node) and all(k.arg != STRIPE_OPTION for k in node.keywords):
                yield "stripe.StripeClient", node.lineno, node.col_offset
            return
        for block in ("body", "orelse", "finalbody"):
            statements: object = getattr(node, block, None)
            if not isinstance(statements, list):
                continue  # a lambda's or a conditional expression's body
            stores = [s for s in cast("list[object]", statements) if isinstance(s, ast.Assign)]
            versioned = {n for s in stores for n in self._stripe_targets(s, "api_version")}
            for store in stores:
                keyed = self._stripe_targets(store, "api_key")
                cleared = isinstance(store.value, ast.Constant) and store.value.value is None
                if not cleared and keyed - versioned:
                    yield "stripe.api_key", store.lineno, store.col_offset

    def _stripe_targets(self, store: ast.Assign, attribute: str) -> set[str]:
        """The names `s` of `s.<attribute> = ...` that are the `stripe` module."""
        return {
            t.value.id
            for t in store.targets
            if isinstance(t, ast.Attribute)
            and t.attr == attribute
            and isinstance(t.value, ast.Name)
            and t.value.id in self._stripe_names
        }


def _walk(module: ast.Module) -> Iterator[tuple[ast.AST, tuple[ast.AST, ...]]]:
    """Every node with the functions, lambdas and classes around it, outermost first.
    Iterative: a deeply nested file can't exhaust the stack."""
    stack: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(module, ())]
    while stack:
        node, scopes = stack.pop()
        yield node, scopes
        inner = (*scopes, node) if isinstance(node, _SCOPES) else scopes
        stack.extend((child, inner) for child in ast.iter_child_nodes(node))


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    # Hostile sources exhaust the parser rather than fail to parse; null bytes raise.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _find(source: str, file: str, headers: Mapping[str, str]) -> _Finder | None:
    module = _parse(source)
    if module is None:
        return None
    finder = _Finder(module, file, {name.lower(): p for name, p in headers.items()})
    for node, scopes in _walk(module):
        finder.check(node, scopes)
    return finder


def pins_in_source(source: str, file: str, headers: Mapping[str, str]) -> list[PinnedVersion]:
    """The pins in one file. `headers`: version header name -> provider id."""
    finder = _find(source, file, headers)
    if finder is None:
        return []
    return sorted(finder.found, key=lambda p: (p.provider, p.file, p.line, p.version))


def _lines(source: str) -> list[str]:
    """The lines Python counts, unlike `splitlines()`."""
    return re.split(r"\r\n|\r|\n", source)


def _column(line: str, column: int) -> int:
    """A 0-based column in UTF-8 bytes as a 1-based one in characters."""
    return len(line.encode()[:column].decode(errors="replace")) + 1


def version_places_in_source(source: str, file: str) -> list[VersionPlace]:
    """Where one file could set Stripe's API version and does not."""
    if STRIPE not in source or (module := _parse(source)) is None:
        return []
    finder = _Finder(module, file, {STRIPE_HEADER.lower(): STRIPE})
    found = {place for node in ast.walk(module) for place in finder.places(node)}
    lines = _lines(source)
    return [
        VersionPlace(name=name, file=file, line=line, column=_column(lines[line - 1], column))
        for name, line, column in sorted(found, key=lambda p: (p[1], p[2], p[0]))
        if line <= len(lines)
    ]


def find_version_places(root: Path) -> list[VersionPlace]:
    """Every place under `root` that could set Stripe's API version and does not."""
    return [
        place
        for rel, source in iter_python_sources(root)
        for place in version_places_in_source(source, rel)
    ]


def imports_stripe(root: Path) -> bool:
    """Whether any file under `root` imports stripe-python."""
    return any(
        isinstance(node, (ast.Import, ast.ImportFrom)) and _imports_stripe(node)
        for _, source in iter_python_sources(root)
        if STRIPE in source and (module := _parse(source)) is not None
        for node in ast.walk(module)
    )


def _imports_stripe(node: ast.Import | ast.ImportFrom) -> bool:
    if isinstance(node, ast.ImportFrom):
        return not node.level and (node.module or "").split(".", 1)[0] == STRIPE
    return any(alias.name.split(".", 1)[0] == STRIPE for alias in node.names)


def sdk_pins_in_source(source: str, file: str) -> list[SdkPin]:
    """The stripe-python version settings in one file."""
    if STRIPE not in source:
        return []
    finder = _find(source, file, {STRIPE_HEADER: STRIPE})
    if finder is None:
        return []
    lines = _lines(source)
    return [
        SdkPin(
            name=name,
            version=version,
            file=file,
            line=line,
            column=_column(lines[line - 1], column),
        )
        for name, version, line, column in sorted(finder.sdk, key=lambda p: (p[2], p[3], p[0]))
        if line <= len(lines)
    ]


def find_sdk_pins(root: Path, *, header: str, versions: Collection[str]) -> list[SdkPin]:
    """Where `root` sets one of `versions` through the SDK of the provider whose version header is
    `header`: stripe-python for `Stripe-Version`, none for any other."""
    if header.lower() != STRIPE_HEADER.lower():
        return []
    return [
        pin
        for rel, source in iter_python_sources(root)
        for pin in sdk_pins_in_source(source, rel)
        if pin.version in versions
    ]


def _scan(
    root: Path, headers: Mapping[str, str]
) -> tuple[list[PinnedVersion], dict[str, tuple[str, int]]]:
    """Every pin under `root`, sorted, and for each provider the first place (file, line)
    that sets a version this module can't read."""
    found: list[PinnedVersion] = []
    unread: dict[str, tuple[str, int]] = {}
    for rel, source in iter_python_sources(root):
        finder = _find(source, rel, headers)
        if finder is None:
            continue
        found.extend(finder.found)
        for provider, line in sorted(finder.unread):
            unread.setdefault(provider, (rel, line))
    return sorted(found, key=lambda p: (p.provider, p.file, p.line, p.version)), unread


def find_pinned_versions(root: Path, headers: Mapping[str, str]) -> list[PinnedVersion]:
    """Every pin under `root`, sorted by provider, file, line and version."""
    return _scan(root, headers)[0]


def _sdk_default(root: Path, sdk: SdkPins, unread: tuple[str, int] | None) -> SdkDefault | None:
    """What the locked release of `sdk` sends, for a repo with no pin this module read.
    Files that don't agree on one API version give none. A locked SDK no file imports
    sends nothing: None."""
    locked = locked_versions(root, sdk.package)
    if not locked or not imports_stripe(root):
        return None

    sent = [(v, *sdk.api_version(v.version)) for v in locked]
    versions = tuple(sorted({version for _, version, _ in sent if version is not None}))

    def default(
        api_version: str | None, reason: str | None, at: LockedVersion = locked[0]
    ) -> SdkDefault:
        return SdkDefault(
            package=sdk.package,
            locked=at,
            api_version=api_version,
            reason=reason,
            versions=versions,
        )

    if unread is not None:
        file, line = unread
        return default(
            None, f"the code sets the version at {file}:{line} in a way apimend can't read"
        )
    for release, _, reason in sent:
        if reason is not None:
            return default(None, reason, release)
    if len(versions) == 1:
        return default(versions[0], None)
    places = ", ".join(f"{v.version} at {v.file}:{v.line}" for v in locked)
    return default(
        None, f"the locked {sdk.package} releases send different API versions ({places})"
    )


def find_sent_versions(
    root: Path, *, provider: str, header: str, sdks: Sequence[SdkPins]
) -> tuple[list[str], SdkDefault | None]:
    """The versions `root` sends to `provider`, oldest first, and what its locked SDK has to
    do with it. Versions the code sets count alone, with no `SdkDefault`; so does a repo
    with no locked release, or no file that imports it, which gives no version either. A
    default that isn't clear (its `reason`) gives none."""
    pins, unread = _scan(root, {header: provider})
    if pins:
        return sorted({pin.version for pin in pins}), None  # the date comes first
    sdk = sdk_for(sdks, provider)
    default = _sdk_default(root, sdk, unread.get(provider)) if sdk is not None else None
    if default is None or default.api_version is None:
        return [], default
    return [default.api_version], default


def names_version_header(root: Path, header: str) -> bool:
    """Whether any file under `root` names `header`: the code then sets a version, readable
    or not."""
    return any(_names_header(source, header.lower()) for _, source in iter_python_sources(root))


def _names_header(source: str, header: str) -> bool:
    """Whether a string in `source` is the name `header`, in any case; also when the text has
    it and the file can't be parsed."""
    if header not in source.lower():
        return False
    module = _parse(source)
    if module is None:
        return True
    names = (header, header.encode())
    return any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, (str, bytes))
        and node.value.lower() in names
        for node in ast.walk(module)
    )


def _default_version_call(source: str, file: str, hosts: Collection[str]) -> int | None:
    """The line of the first call in `source` to a REST path on one of `hosts`."""
    if not any(host in source.lower() for host in hosts):
        return None
    for call in sorted(find_http_calls_in_source(source, file), key=lambda c: c.line):
        url = url_host_and_path(call.url_value or call.url_source or "")
        if url is not None and url[0] in hosts and url[1].rstrip("/") != _GRAPHQL_PATH:
            return call.line
    return None


def find_assumed_version(
    root: Path, *, header: str, version: str, hosts: Collection[str]
) -> AssumedVersion | None:
    """`version`, the default of the provider that serves `hosts`, with the first call under
    `root` it is assumed for. None when no `requests` or `httpx` call is known to go there,
    or when the code sets a version (`names_version_header`)."""
    if names_version_header(root, header):
        return None
    found: AssumedVersion | None = None
    for rel, source in iter_python_sources(root):
        line = _default_version_call(source, rel, hosts)
        if line is not None and (found is None or rel < found.file):
            found = AssumedVersion(version=version, file=rel, line=line)
    return found


def version_date(version: str) -> str | None:
    """The `YYYY-MM-DD` a version starts with; two of them compare as strings."""
    match = _DATE_PREFIX.match(version)
    return match.group(1) if match else None


def _by_date(versions: Collection[str]) -> list[tuple[str, str]] | None:
    """(date, version) for each version, or None if one has no `YYYY-MM-DD` start."""
    dated = [(date, v) for v in versions if (date := version_date(v)) is not None]
    return dated if versions and len(dated) == len(versions) else None


def oldest(versions: Collection[str]) -> str | None:
    """The oldest of `versions`: the only one, or the earliest by its `YYYY-MM-DD` start
    (every bundled header-versioned API dates its versions). None when there are several
    and one has no date, so they can't be ordered."""
    distinct = set(versions)
    if len(distinct) == 1:
        return next(iter(distinct))
    dated = _by_date(distinct)
    return min(dated)[1] if dated else None


def _newest(versions: Collection[str]) -> str | None:
    distinct = set(versions)
    if len(distinct) == 1:
        return next(iter(distinct))
    dated = _by_date(distinct)
    return max(dated)[1] if dated else None


def is_past(pin: str, version: str) -> bool:
    """Whether `pin` is `version` or a later one, as far as their dates tell."""
    pinned, date = version_date(pin), version_date(version)
    return pin == version or (pinned is not None and date is not None and pinned >= date)


def past_releases(pin: str, releases: Sequence[BundledRelease]) -> tuple[str, ...]:
    """The registry ids of `releases` (one provider's) that end at `pin` or before it,
    oldest first; none for a pin with no date."""
    if version_date(pin) is None:
        return ()
    dated = [(date, r) for r in releases if (date := version_date(r.to_version)) is not None]
    past = [(date, r.id) for date, r in dated if is_past(pin, r.to_version)]
    return tuple(release_id for _, release_id in sorted(past))


def next_release(
    provider: str, pin: str, releases: Sequence[BundledRelease]
) -> tuple[str | None, str | None]:
    """(registry id, None) for the one bundled release of `provider` that starts at `pin`
    (its `from_version`, or a version in its `also_from`), else (None, why not).
    `releases`: that provider's bundled releases."""
    starting = sorted(r.id for r in releases if pin in (r.from_version, *r.also_from))
    if len(starting) == 1:
        return starting[0], None
    if starting:
        return None, f"several bundled {provider} releases start at {pin}: {', '.join(starting)}"
    newest = _newest([r.to_version for r in releases])
    if newest is not None and is_past(pin, newest):
        # Not "up to date": the provider may have released more than apimend bundles.
        return None, f"no later {provider} release is bundled: the newest goes to {newest}"
    starts = ", ".join(sorted({r.from_version for r in releases}))
    return None, (
        f"no bundled {provider} release starts at {pin} "
        f"(bundled {provider} releases start at {starts})"
    )


def _assumed_detection(
    root: Path, provider: str, releases: Sequence[BundledRelease]
) -> Detection | None:
    # Registry CI holds the manifests of a provider to one default.
    default = next((r for r in releases if r.default_version is not None), None)
    if default is None or default.default_version is None:
        return None
    assumed = find_assumed_version(
        root, header=default.header, version=default.default_version, hosts=default.hosts
    )
    if assumed is None:
        return None
    chosen, reason = next_release(provider, assumed.version, releases)
    return Detection(
        provider=provider,
        pins=(),
        pin=assumed.version,
        next_release=chosen,
        reason=reason,
        past=past_releases(assumed.version, releases),
        assumed=assumed,
    )


def detect(
    root: Path, releases: Sequence[BundledRelease], sdks: Sequence[SdkPins] = ()
) -> list[Detection]:
    """One `Detection` per provider pinned in `root`, sorted by provider. A provider with no
    pin gets the version its locked SDK release sends (`sdks`), or else its documented
    default (`find_assumed_version`); with none of them it is left out."""
    by_provider: dict[str, list[BundledRelease]] = defaultdict(list)
    for release in releases:
        by_provider[release.provider].append(release)
    headers = {r.header: r.provider for r in releases}
    pins: dict[str, list[PinnedVersion]] = defaultdict(list)
    found_pins, unread = _scan(root, headers)
    for pin in found_pins:
        pins[pin.provider].append(pin)

    detections: list[Detection] = []
    for provider in sorted(pins):
        found = tuple(sorted(pins[provider], key=lambda p: (p.file, p.line, p.version)))
        versions = sorted({p.version for p in found})
        pin = oldest(versions)
        chosen: str | None = None
        reason: str | None
        if pin is None:
            reason = f"can't tell which of {', '.join(versions)} is oldest"
        else:
            chosen, reason = next_release(provider, pin, by_provider[provider])
        detections.append(
            Detection(
                provider=provider,
                pins=found,
                pin=pin,
                next_release=chosen,
                reason=reason,
                past=past_releases(pin, by_provider[provider]) if pin is not None else (),
            )
        )
    for provider in sorted(by_provider.keys() - pins.keys()):
        sdk = sdk_for(sdks, provider)
        default = _sdk_default(root, sdk, unread.get(provider)) if sdk is not None else None
        if default is None:
            assumed = _assumed_detection(root, provider, by_provider[provider])
            if assumed is not None:
                detections.append(assumed)
            continue
        chosen, reason, past = None, default.reason, ()
        if default.api_version is not None:
            chosen, reason = next_release(provider, default.api_version, by_provider[provider])
            past = past_releases(default.api_version, by_provider[provider])
        detections.append(
            Detection(
                provider=provider,
                pins=(),
                pin=default.api_version,
                next_release=chosen,
                reason=reason,
                sdk=default,
                past=past,
            )
        )
    return sorted(detections, key=lambda d: d.provider)
