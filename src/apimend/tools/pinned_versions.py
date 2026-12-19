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

`detect` then chooses at most one release per provider: the bundled release whose
`from_version` is the pin exactly. Several versions pinned: the oldest is the pin. No
exact match: nothing is chosen, never a later release across a gap, and the reason says
why. One release per provider per run, like Dependabot's one bump at a time.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from apimend.tools.code_search import iter_python_sources
from apimend.tools.url_values import FunctionNames, Scope, module_constants

STRIPE = "stripe"
STRIPE_HEADER = "Stripe-Version"
STRIPE_OPTION = "stripe_version"
# `SdkPin.name`, and the `client` of the call sites a version bump gets from them.
SDK_PINS = frozenset({"stripe.api_version", STRIPE_OPTION})
# What a pinned version may look like: `2026-05-01`, `2025-08-27.basil`. Anything else
# found under a version header is ignored, so no odd text reaches the output.
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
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


class BundledRelease(BaseModel):
    """What `detect` needs to know of one bundled manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str  # registry id, `<provider dir>/<file stem>`
    provider: str
    header: str  # the provider's `versioning.header`
    from_version: str
    to_version: str


class Detection(BaseModel):
    """One provider's pins and the release that comes next, or why there is none."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    pins: tuple[PinnedVersion, ...]  # every place found, sorted by file and line
    pin: str | None  # the oldest version pinned; None when they can't be ordered
    next_release: str | None  # a registry id
    reason: str | None  # set exactly when `next_release` is None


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
        if resolved is None:
            return
        version, line, column = resolved
        if VERSION_PATTERN.match(version):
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


def _walk(module: ast.Module) -> Iterator[tuple[ast.AST, tuple[ast.AST, ...]]]:
    """Every node with the functions, lambdas and classes around it, outermost first.
    Iterative: a deeply nested file can't exhaust the stack."""
    stack: list[tuple[ast.AST, tuple[ast.AST, ...]]] = [(module, ())]
    while stack:
        node, scopes = stack.pop()
        yield node, scopes
        inner = (*scopes, node) if isinstance(node, _SCOPES) else scopes
        stack.extend((child, inner) for child in ast.iter_child_nodes(node))


def _find(source: str, file: str, headers: Mapping[str, str]) -> _Finder | None:
    try:
        module = ast.parse(source)
    # Hostile sources exhaust the parser rather than fail to parse; null bytes raise.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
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


def sdk_pins_in_source(source: str, file: str) -> list[SdkPin]:
    """The stripe-python version settings in one file."""
    if STRIPE not in source:
        return []
    finder = _find(source, file, {STRIPE_HEADER: STRIPE})
    if finder is None:
        return []
    lines = re.split(r"\r\n|\r|\n", source)  # the line ends Python counts, unlike splitlines()
    return [
        SdkPin(
            name=name,
            version=version,
            file=file,
            line=line,
            column=len(lines[line - 1].encode()[:column].decode(errors="replace")) + 1,
        )
        for name, version, line, column in sorted(finder.sdk, key=lambda p: (p[2], p[3], p[0]))
        if line <= len(lines)
    ]


def find_sdk_pins(root: Path, *, header: str, version: str) -> list[SdkPin]:
    """Where `root` sets `version` through the SDK of the provider whose version header is
    `header`: stripe-python for `Stripe-Version`, none for any other."""
    if header.lower() != STRIPE_HEADER.lower():
        return []
    return [
        pin
        for rel, source in iter_python_sources(root)
        for pin in sdk_pins_in_source(source, rel)
        if pin.version == version
    ]


def find_pinned_versions(root: Path, headers: Mapping[str, str]) -> list[PinnedVersion]:
    """Every pin under `root`, sorted by provider, file, line and version."""
    found: list[PinnedVersion] = []
    for rel, source in iter_python_sources(root):
        found.extend(pins_in_source(source, rel, headers))
    return sorted(found, key=lambda p: (p.provider, p.file, p.line, p.version))


def _by_date(versions: Collection[str]) -> list[tuple[str, str]] | None:
    """(date, version) for each version, or None if one has no `YYYY-MM-DD` start."""
    dated = [(m.group(1), v) for v in versions if (m := _DATE_PREFIX.match(v))]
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


def next_release(
    provider: str, pin: str, releases: Sequence[BundledRelease]
) -> tuple[str | None, str | None]:
    """(registry id, None) for the one bundled release of `provider` that starts at `pin`,
    else (None, why not). `releases`: that provider's bundled releases."""
    starting = sorted(r.id for r in releases if r.from_version == pin)
    if len(starting) == 1:
        return starting[0], None
    if starting:
        return None, f"several bundled {provider} releases start at {pin}: {', '.join(starting)}"
    if pin == _newest([r.to_version for r in releases]):
        return None, f"{pin} is the newest {provider} version apimend bundles"
    starts = ", ".join(sorted({r.from_version for r in releases}))
    return None, (
        f"no bundled {provider} release starts at {pin} "
        f"(bundled {provider} releases start at {starts})"
    )


def detect(root: Path, releases: Sequence[BundledRelease]) -> list[Detection]:
    """One `Detection` per provider pinned in `root`, sorted by provider. Providers with no
    pin are left out: no version is assumed."""
    by_provider: dict[str, list[BundledRelease]] = defaultdict(list)
    for release in releases:
        by_provider[release.provider].append(release)
    headers = {r.header: r.provider for r in releases}
    pins: dict[str, list[PinnedVersion]] = defaultdict(list)
    for pin in find_pinned_versions(root, headers):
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
            Detection(provider=provider, pins=found, pin=pin, next_release=chosen, reason=reason)
        )
    return detections
