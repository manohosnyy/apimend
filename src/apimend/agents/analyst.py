"""Analyst: finds the code a change affects.

`StaticAnalyst` is the deterministic version: ast-grep call search plus URL resolution
against the `from_version` spec, and calls to the change's `sdk_symbols`. Every site it
reports is certain (`confidence=1.0`). A change to one request-body field skips the calls
that certainly escape it (`may_be_affected`, `tools/body_keys.py`).

`LLMAnalyst` adds the sites static rules miss (wrappers, URLs built across functions,
base URLs from settings). Static sites stay as they are; every site the model claims is
checked against the source before it is kept (`merge_sites`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from apimend.agents.base import (
    ModelSpec,
    RunBudget,
    load_prompt,
    make_agent,
    run_structured,
)
from apimend.agents.repo_tools import (
    MAX_MANIFEST_CHARS,
    READ_TOOLS,
    manifest_data,
    repo_data,
    sanitize,
)
from apimend.errors import AgentError, BudgetExceededError
from apimend.log import get_logger
from apimend.models import (
    AnyOperation,
    BumpVersionSpec,
    CallSite,
    ChangeEvent,
    DefaultVersion,
    ImpactReport,
    OperationRef,
    RunState,
    SdkRef,
    WebhookRef,
)
from apimend.registry.sdk_pins import load_sdk_pins
from apimend.tools.code_search import (
    HttpCall,
    SdkCall,
    find_http_calls,
    find_sdk_calls,
    find_unfollowed_calls,
    find_unfollowed_object_calls,
    locate_call,
)
from apimend.tools.field_changes import may_be_affected, shows_field
from apimend.tools.http_resolver import ResolvedCall, resolve_call
from apimend.tools.openapi_spec import SpecIndex
from apimend.tools.pinned_versions import (
    SDK_PINS,
    SDK_PLACES,
    SdkDefault,
    find_assumed_version,
    find_sdk_pins,
    find_sent_versions,
    find_version_places,
    names_version_header,
)
from apimend.tools.repo_files import Mention, RepoFiles
from apimend.tools.webhook_resolver import WebhookHandler, find_webhook_handlers

_log = get_logger("apimend.agents.analyst")


@dataclass(frozen=True)
class _SdkVersion:
    """A repo that sends the version a bump moves only because its locked SDK does."""

    sites: list[CallSite]  # where the code can set it
    note: str
    unmovable: str | None  # why no edit can: no such place, or no telling what is sent


def _sent_versions(event: ChangeEvent, root: Path) -> tuple[list[str], _SdkVersion | None]:
    """For a release's version bump, the versions the repo sends, and `_sdk_version` when
    it sends one only because its locked SDK does."""
    bump = next((t for t in event.transforms if isinstance(t, BumpVersionSpec) and t.header), None)
    if bump is None or bump.header is None:
        return [], None
    versions, default = find_sent_versions(
        root, provider=event.provider, header=bump.header, sdks=load_sdk_pins()
    )
    return versions, _sdk_version(event, bump, default, root) if default is not None else None


def _sdk_version(
    event: ChangeEvent, bump: BumpVersionSpec, default: SdkDefault, root: Path
) -> _SdkVersion | None:
    """The places to write the new version in a repo that sets none: those where the code
    gives the SDK its key (`find_version_places`). When its files lock several releases and
    only some send a version the bump moves, there is none: which one runs isn't known. None
    when the locked SDK sends a version the bump doesn't move."""
    where = f"{default.locked.file}:{default.locked.line}"
    by_hand = f'set `stripe.api_version = "{bump.to_version}"` by hand with the other changes'
    if default.reason is not None and not bump.from_versions.isdisjoint(default.versions):
        place = "" if where in default.reason else f" ({where})"
        unclear = "the code sets no API version, and which one requests send isn't clear"
        return _SdkVersion(
            sites=[], note="", unmovable=f"{unclear}: {default.reason}{place}: {by_hand}"
        )
    if default.api_version not in bump.from_versions:
        return None
    sdk = f"{default.package} {default.locked.version}"
    sites = [
        CallSite(
            file=place.file,
            line=place.line,
            column=place.column,
            client=place.name,
            operation=event.operation,
            confidence=1.0,
            found_by="static",
        )
        for place in find_version_places(root)
    ]
    note = (
        f"the code sets no API version, so requests send {default.api_version}, the one {sdk} "
        f"({where}) sends. Once the code sets a version, upgrading {default.package} no longer "
        "changes it: from then on, apimend or you move it"
    )
    unmovable = (
        None
        if sites
        else f"the code sets no API version, so requests send the one {sdk} ({where}) sends, and "
        f"there is no `stripe.api_key = ...` or `StripeClient(...)` to set one next to: {by_hand}"
    )
    return _SdkVersion(sites=sites, note=note, unmovable=unmovable)


def _assumed_reason(event: ChangeEvent, default: DefaultVersion) -> str:
    return (
        f"your code sends no {default.header}, so {default.provider_name} uses "
        f"{default.version}: send {event.to_version} when you merge this"
    )


class StaticAnalyst:
    def __init__(self, spec: SpecIndex) -> None:
        self._spec = spec
        self._calls: dict[Path, tuple[list[HttpCall], list[ResolvedCall]]] = {}
        self._sdk: dict[tuple[Path, tuple[str, ...]], list[SdkCall]] = {}
        self._webhooks: dict[tuple[Path, str], tuple[list[WebhookHandler], list[str]]] = {}
        self._assumed: dict[tuple[Path, DefaultVersion], bool] = {}

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        report = await self._analyze(event, state)
        default, root = event.default_version, state.source_dir
        if default is None:
            return report
        if (root, default) not in self._assumed:
            found = await asyncio.to_thread(
                find_assumed_version,
                root,
                header=default.header,
                version=default.version,
                hosts=default.hosts,
            )
            self._assumed[root, default] = found is not None
        if not self._assumed[root, default]:
            return report
        return report.model_copy(update={"assumed_version": _assumed_reason(event, default)})

    async def _analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        if isinstance(event.operation, WebhookRef):
            return await self._analyze_webhook(event, event.operation, state.source_dir)
        if isinstance(event.operation, SdkRef):
            return await self._analyze_sdk(event, state.source_dir)
        resolved = await self._resolved_calls(state.source_dir)
        # "*" (auth kinds, a release's version bump): every resolved provider call is
        # affected, each keeping its own operation. SDK calls resolve to no operation, so
        # they keep "*" (see below).
        star = isinstance(event.operation, AnyOperation)
        sites = [
            CallSite(
                file=r.call.file,
                line=r.call.line,
                column=r.call.column,
                client=r.call.client,
                operation=r.operation,
                url=r.url,
                confidence=1.0,
                found_by="static",
            )
            for r in resolved
            if star or (r.operation == event.operation and may_be_affected(event, r.call))
        ]
        sites.extend(
            CallSite(
                file=c.file,
                line=c.line,
                column=c.column,
                client=c.symbol,
                operation=event.operation,
                confidence=1.0,
                found_by="static",
            )
            for c in await self.sdk_calls(state.source_dir, event.sdk_symbols)
            if star or may_be_affected(event, c)
        )
        pins, unscanned = await self._version_pins(event, state) if star else ([], [])
        sites.extend(pins)
        code_versions, default = (
            await asyncio.to_thread(_sent_versions, event, state.source_dir) if star else ([], None)
        )
        if default is not None:
            sites.extend(default.sites)
        sites.sort(key=lambda s: (s.file, s.line, s.column))
        if not sites:
            unscanned = []  # nothing to bump: the change is skipped
        return ImpactReport(
            change_id=event.change_id,
            call_sites=sites,
            unmovable_version=default.unmovable if default is not None else None,
            notes=[
                *([default.note] if default is not None and default.sites else []),
                *(
                    f"{call} may be called on a client or object the scan can't follow: check it "
                    "against this release's changes"
                    for call in unscanned
                ),
            ],
            unscanned_calls=unscanned,
            code_versions=code_versions,
        )

    async def _version_pins(
        self, event: ChangeEvent, state: RunState
    ) -> tuple[list[CallSite], list[str]]:
        """For a release's version bump, where the repo sets the old version through the
        provider's SDK: a site each, since `"*"` names no SDK call. And the calls another
        change of the release may break that look made on an SDK client the scan can't
        follow, or on an object of an unknown class when they show the changed field
        (`payment.confirm()` alone is often a database record's), so no site says so."""
        root = state.source_dir
        bumps = [t for t in event.transforms if isinstance(t, BumpVersionSpec) and t.header]
        if not bumps:
            return [], []
        sites = [
            CallSite(
                file=pin.file,
                line=pin.line,
                column=pin.column,
                client=pin.name,
                operation=event.operation,
                confidence=1.0,
                found_by="static",
            )
            for bump in bumps
            for pin in await asyncio.to_thread(
                find_sdk_pins, root, header=bump.header or "", versions=bump.from_versions
            )
        ]
        others = [
            e
            for e in state.events
            if (e.provider, e.release) == (event.provider, event.release) and e.sdk_symbols
        ]
        symbols = sorted({s for e in others for s in e.sdk_symbols})
        leads = await asyncio.to_thread(find_unfollowed_calls, root, symbols)
        objects = await asyncio.to_thread(find_unfollowed_object_calls, root, symbols)
        found = [
            c
            for rule, calls in ((may_be_affected, leads), (shows_field, objects))
            for c in calls
            if any(c.symbol in e.sdk_symbols and rule(e, c) for e in others)
        ]
        found.sort(key=lambda c: (c.file, c.line, c.column, c.symbol))
        unscanned = [f"{c.symbol} ({c.file}:{c.line})" for c in found]
        return sites, list(dict.fromkeys(unscanned))

    async def _analyze_sdk(self, event: ChangeEvent, root: Path) -> ImpactReport:
        """An SDK change reaches exactly the calls of its symbols: no HTTP site is one."""
        sites = [
            CallSite(
                file=c.file,
                line=c.line,
                column=c.column,
                client=c.symbol,
                operation=event.operation,
                confidence=1.0,
                found_by="static",
            )
            for c in await self.sdk_calls(root, event.sdk_symbols)
        ]
        sites.sort(key=lambda s: (s.file, s.line, s.column))
        return ImpactReport(change_id=event.change_id, call_sites=sites)

    async def _analyze_webhook(
        self, event: ChangeEvent, webhook: WebhookRef, root: Path
    ) -> ImpactReport:
        key = (root, webhook.event)
        if key not in self._webhooks:
            self._webhooks[key] = await asyncio.to_thread(
                find_webhook_handlers, root, webhook.event
            )
        handlers, notes = self._webhooks[key]
        sites = [
            CallSite(
                file=h.file,
                line=h.line,
                column=h.column,
                client=h.client,
                operation=event.operation,
                confidence=1.0,
                found_by="static",
            )
            for h in handlers
        ]
        return ImpactReport(change_id=event.change_id, call_sites=sites, notes=list(notes))

    async def _resolved_calls(self, repo: Path) -> list[ResolvedCall]:
        return (await self._scan(repo))[1]

    async def http_calls(self, repo: Path) -> list[HttpCall]:
        """Every HTTP call found, resolved or not."""
        return (await self._scan(repo))[0]

    async def unresolved_calls(self, repo: Path) -> list[HttpCall]:
        """HTTP calls whose URL static resolution could not map to an operation."""
        calls, resolved = await self._scan(repo)
        done = {(r.call.file, r.call.line, r.call.column) for r in resolved}
        return [c for c in calls if (c.file, c.line, c.column) not in done]

    async def _scan(self, repo: Path) -> tuple[list[HttpCall], list[ResolvedCall]]:
        if repo not in self._calls:
            calls = await asyncio.to_thread(find_http_calls, repo)
            resolved = [r for c in calls if (r := resolve_call(c, self._spec)) is not None]
            _log.info("analyst.calls_found", calls=len(calls), resolved=len(resolved))
            self._calls[repo] = (calls, resolved)
        return self._calls[repo]

    async def sdk_calls(self, repo: Path, symbols: list[str]) -> list[SdkCall]:
        """Every call to one of `symbols`, whatever fields it sends."""
        key = (repo, tuple(sorted(symbols)))
        if key not in self._sdk:
            self._sdk[key] = await asyncio.to_thread(find_sdk_calls, repo, key[1])
        return self._sdk[key]


MIN_CONFIDENCE = 0.5
CLIENT_CHARS, URL_CHARS, REASONING_CHARS = 100, 500, 300
MAX_MENTIONS = 50
MAX_LISTED_CALLS = 100
_URL_SOURCE_CHARS = 120
_HTTP_IMPORTS = ("import requests", "import httpx", "from requests", "from httpx")


class FoundSite(BaseModel):
    """One call site the model claims, before verification."""

    file: str = Field(description="Path exactly as list_files gives it")
    line: int = Field(ge=1, description="Line where the call expression starts")
    client: str = Field(description="How the request is made, e.g. AcmeClient.post")
    url: str | None = Field(default=None, description="URL template, `{}` per interpolation")
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = Field(description="One short sentence a reviewer can check")


class AnalystFindings(BaseModel):
    """Call sites of the changed operation beyond the confirmed ones."""

    model_config = ConfigDict(extra="forbid")

    sites: list[FoundSite] = Field(default_factory=list[FoundSite])


@dataclass(frozen=True)
class AnalystDeps:
    files: RepoFiles


def merge_sites(
    event: ChangeEvent,
    static: Sequence[CallSite],
    found: Sequence[FoundSite],
    files: RepoFiles,
    min_confidence: float,
    excluded: Collection[tuple[str, int]] = (),
) -> list[CallSite]:
    """Static sites unchanged, plus the model's sites that survive verification: a
    confident claim, on a file apimend scans, at a line where a call starts or that a
    call spans (normalized to the call's start), not already a static site and not a
    call `excluded` (`(file, line)` of calls certainly unaffected). One site per line,
    the most confident."""
    known = set(files.files())
    taken = {(s.file, s.line) for s in static} | set(excluded)
    best: dict[tuple[str, int], CallSite] = {}
    for claim in found:
        if claim.confidence < min_confidence or claim.file not in known:
            continue
        if claim.line > files.line_count(claim.file):
            continue
        located = locate_call(files.source(claim.file), claim.line)
        if located is None or (claim.file, located[0]) in taken:
            continue
        key = (claim.file, located[0])
        if key in best and best[key].confidence >= claim.confidence:
            continue
        url = sanitize(claim.url, URL_CHARS) if claim.url else None
        best[key] = CallSite(
            file=claim.file,
            line=located[0],
            column=located[1],
            client=sanitize(claim.client, CLIENT_CHARS) or "unknown",
            operation=event.operation,
            url=url or None,
            confidence=claim.confidence,
            found_by="llm",
            reasoning=sanitize(claim.reasoning, REASONING_CHARS) or None,
        )
    return sorted([*static, *best.values()], key=lambda s: (s.file, s.line, s.column))


def _path_prefix(path: str) -> str | None:
    """`/v1/charges/{id}/capture` -> `/v1/charges/`; None if too short to search."""
    prefix = path.split("{", 1)[0]
    return prefix if len(prefix) >= 2 else None


def _capped(lines: Sequence[str]) -> str:
    """At most MAX_LISTED_CALLS lines, saying how many were left out."""
    shown = list(lines[:MAX_LISTED_CALLS])
    if len(lines) > MAX_LISTED_CALLS:
        shown.append(f"... {len(lines) - MAX_LISTED_CALLS} more not listed (use search_code)")
    return "\n".join(shown)


def build_prompt(
    event: ChangeEvent,
    servers: Sequence[str],
    static: Sequence[CallSite],
    unresolved: Sequence[HttpCall],
    mentions: Sequence[Mention],
    http_modules: Sequence[Mention],
) -> str:
    confirmed = _capped([f"- {s.file}:{s.line} ({s.client})" for s in static]) or "- none"
    calls = _capped(
        [
            f"{c.file}:{c.line} {c.client} {(c.url_source or '?')[:_URL_SOURCE_CHARS]}"
            for c in unresolved
        ]
    )
    operation = (
        "* (every operation)" if isinstance(event.operation, AnyOperation) else event.operation
    )
    lines = [
        f"Changed operation: {operation} (change {event.change_id})",
        f"Changed part: {event.location}",
        "<manifest-data>",
        f"Pointer: {manifest_data(event.pointer, MAX_MANIFEST_CHARS)}",
        f"Summary: {manifest_data(event.summary, MAX_MANIFEST_CHARS)}",
        "</manifest-data>",
        f"API servers: {', '.join(servers) or 'none'}",
    ]
    if event.sdk_symbols:
        lines.append(f"SDK callables for this operation: {', '.join(event.sdk_symbols)}")
    lines += [
        "",
        "Call sites static analysis already confirmed (do not report these):",
        confirmed,
        "",
        "<repo-data>",
        "HTTP calls whose URL could not be resolved statically:",
        repo_data(calls) or "none",
        "",
        "Lines mentioning the operation's path or the API host:",
        repo_data("\n".join(f"{m.file}:{m.line}: {m.text}" for m in mentions)) or "none",
        "",
        "Modules importing an HTTP client library:",
        repo_data("\n".join(f"{m.file}:{m.line}: {m.text}" for m in http_modules)) or "none",
        "</repo-data>",
        "",
        "Find every other call site of this operation and return them.",
    ]
    return "\n".join(lines)


class LLMAnalyst:
    """Static sites, plus the model's verified, scored sites. Satisfies `Analyst`."""

    def __init__(
        self,
        spec: SpecIndex,
        *,
        model: ModelSpec,
        budget: RunBudget,
        min_confidence: float = MIN_CONFIDENCE,
    ) -> None:
        self._spec = spec
        self._static = StaticAnalyst(spec)
        self._budget = budget
        self._min_confidence = min_confidence
        self._files: dict[Path, RepoFiles] = {}
        self._agent = make_agent(
            role="analyst",
            model=model,
            output_type=AnalystFindings,
            deps_type=AnalystDeps,
            instructions=load_prompt("analyst"),
            tools=READ_TOOLS,
        )

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        static = await self._static.analyze(event, state)
        if isinstance(event.operation, WebhookRef):
            return static  # decision 8: webhook handlers never reach a model
        if isinstance(event.operation, SdkRef):
            return static  # an SDK symbol is found exactly: there are no leads for a model
        if static.unmovable_version is not None or any(
            s.client in SDK_PINS | SDK_PLACES for s in static.call_sites
        ):
            return static  # a version bump rewrites the pins found, not the calls they reach
        root = state.source_dir
        files = self._files.setdefault(root, RepoFiles(root))
        unresolved = [
            c for c in await self._static.unresolved_calls(root) if may_be_affected(event, c)
        ]
        # Calls that certainly escape the change: not leads, never sites.
        read = [
            *await self._static.http_calls(root),
            *await self._static.sdk_calls(root, event.sdk_symbols),
        ]
        cleared = {(c.file, c.line) for c in read if not may_be_affected(event, c)}
        mentions, http_modules = await asyncio.to_thread(self._leads, files, event)
        mentions = [m for m in mentions if (m.file, m.line) not in cleared]
        prompt = build_prompt(
            event, self._spec.servers, static.call_sites, unresolved, mentions, http_modules
        )
        try:
            findings = await run_structured(
                self._agent,
                prompt,
                deps=AnalystDeps(files),
                budget=self._budget,
                about=event.change_id,
            )
        except (AgentError, BudgetExceededError) as exc:
            _log.warning("analyst.llm_failed", change_id=event.change_id, error=type(exc).__name__)
            return static.model_copy(
                update={
                    "notes": [*static.notes, f"LLM analysis stopped: {exc}"],
                    "llm_failed": True,
                }
            )
        sites = await asyncio.to_thread(
            merge_sites,
            event,
            static.call_sites,
            findings.sites,
            files,
            self._min_confidence,
            cleared,
        )
        _log.info(
            "analyst.llm_sites",
            change_id=event.change_id,
            claimed=len(findings.sites),
            kept=len(sites) - len(static.call_sites),
        )
        assumed, default = static.assumed_version, event.default_version
        # No URL in the source may show the host while the model found a call that goes there.
        if (
            assumed is None
            and default is not None
            and any(s.found_by == "llm" for s in sites)
            and not await asyncio.to_thread(names_version_header, root, default.header)
        ):
            assumed = _assumed_reason(event, default)
        return static.model_copy(update={"call_sites": sites, "assumed_version": assumed})

    def _leads(self, files: RepoFiles, event: ChangeEvent) -> tuple[list[Mention], list[Mention]]:
        needles: list[str] = []
        operation = event.operation
        prefix = _path_prefix(operation.path) if isinstance(operation, OperationRef) else None
        if prefix:
            needles.append(prefix)
        needles += [h for s in self._spec.servers if (h := urlsplit(s).hostname)]
        seen: dict[tuple[str, int], Mention] = {}
        for needle in needles:
            for mention in files.search(needle, limit=MAX_MENTIONS):
                seen.setdefault((mention.file, mention.line), mention)
        modules: dict[str, Mention] = {}
        for needle in _HTTP_IMPORTS:
            for mention in files.search(needle, limit=MAX_MENTIONS):
                modules.setdefault(mention.file, mention)
        mentions = sorted(seen.values(), key=lambda m: (m.file, m.line))[:MAX_MENTIONS]
        return mentions, sorted(modules.values(), key=lambda m: m.file)
