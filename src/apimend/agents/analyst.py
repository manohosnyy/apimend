"""Analyst: finds the code a change affects.

`StaticAnalyst` is the deterministic version: ast-grep call search plus URL resolution
against the `from_version` spec, and calls to the change's `sdk_symbols`. Every site it
reports is certain (`confidence=1.0`).

`LLMAnalyst` adds the sites static rules miss (wrappers, URLs built across functions,
base URLs from settings). Static sites stay as they are; every site the model claims is
checked against the source before it is kept (`merge_sites`).
"""

from __future__ import annotations

import asyncio
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import ModelRetry, RunContext, Tool

from apimend.agents.base import (
    ModelSpec,
    RunBudget,
    load_prompt,
    make_agent,
    run_structured,
)
from apimend.errors import AgentError, BudgetExceededError, ToolError
from apimend.log import get_logger
from apimend.models import CallSite, ChangeEvent, ImpactReport, RunState
from apimend.tools.code_search import (
    HttpCall,
    SdkCall,
    find_http_calls,
    find_sdk_calls,
    locate_call,
)
from apimend.tools.http_resolver import ResolvedCall, resolve_call
from apimend.tools.openapi_spec import SpecIndex
from apimend.tools.repo_files import Mention, RepoFiles

_log = get_logger("apimend.agents.analyst")


class StaticAnalyst:
    def __init__(self, spec: SpecIndex) -> None:
        self._spec = spec
        self._calls: dict[Path, tuple[list[HttpCall], list[ResolvedCall]]] = {}
        self._sdk: dict[tuple[Path, tuple[str, ...]], list[SdkCall]] = {}

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        resolved = await self._resolved_calls(state.source_dir)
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
            if r.operation == event.operation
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
            for c in await self._sdk_calls(state.source_dir, event.sdk_symbols)
        )
        sites.sort(key=lambda s: (s.file, s.line, s.column))
        return ImpactReport(change_id=event.change_id, call_sites=sites)

    async def _resolved_calls(self, repo: Path) -> list[ResolvedCall]:
        return (await self._scan(repo))[1]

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

    async def _sdk_calls(self, repo: Path, symbols: list[str]) -> list[SdkCall]:
        key = (repo, tuple(sorted(symbols)))
        if key not in self._sdk:
            self._sdk[key] = await asyncio.to_thread(find_sdk_calls, repo, key[1])
        return self._sdk[key]


MIN_CONFIDENCE = 0.5
CLIENT_CHARS, URL_CHARS, REASONING_CHARS = 100, 500, 300
MAX_LISTED_FILES = 2000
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


def list_files(ctx: RunContext[AnalystDeps]) -> list[str]:
    """All Python files in the repository, as relative paths."""
    return ctx.deps.files.files()[:MAX_LISTED_FILES]


def read_file(ctx: RunContext[AnalystDeps], path: str, start_line: int, end_line: int) -> str:
    """Lines `start_line`..`end_line` (1-based, inclusive, at most 200) of a file from
    `list_files`, each prefixed with its line number."""
    try:
        return ctx.deps.files.read(path, start_line, end_line)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None


def search_code(ctx: RunContext[AnalystDeps], text: str) -> list[str]:
    """Lines containing `text` (literal and case-sensitive, 2-200 characters), as
    `file:line: code`; at most 50 results."""
    try:
        return [f"{m.file}:{m.line}: {m.text}" for m in ctx.deps.files.search(text)]
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None


_TOOLS = [
    Tool(list_files, takes_ctx=True),
    Tool(read_file, takes_ctx=True),
    Tool(search_code, takes_ctx=True),
]


def sanitize(text: str, limit: int) -> str:
    """Model text made safe to store and print: control, format and separator
    characters (terminal escapes, bidi overrides, newlines) become spaces, whitespace
    runs collapse, and the result is cut to `limit` characters."""
    cleaned = "".join(
        " "
        if unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp")
        else ch
        for ch in text
    )
    collapsed = " ".join(cleaned.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1] + "…"


def merge_sites(
    event: ChangeEvent,
    static: Sequence[CallSite],
    found: Sequence[FoundSite],
    files: RepoFiles,
    min_confidence: float,
) -> list[CallSite]:
    """Static sites unchanged, plus the model's sites that survive verification: a
    confident claim, on a file apimend scans, at a line where a call starts or that a
    call spans (normalized to the call's start), not already a static site. One site
    per line, the most confident."""
    known = set(files.files())
    taken = {(s.file, s.line) for s in static}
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


def _data(text: str) -> str:
    """Repo text for the prompt: it must not be able to close the data block."""
    return text.replace("</repo-data", "<\\/repo-data")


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
    lines = [
        f"Changed operation: {event.operation} (change {event.change_id})",
        f"Summary: {event.summary}",
        f"Changed part: {event.location} {event.pointer}",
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
        _data(calls) or "none",
        "",
        "Lines mentioning the operation's path or the API host:",
        _data("\n".join(f"{m.file}:{m.line}: {m.text}" for m in mentions)) or "none",
        "",
        "Modules importing an HTTP client library:",
        _data("\n".join(f"{m.file}:{m.line}: {m.text}" for m in http_modules)) or "none",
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
            tools=_TOOLS,
        )

    async def analyze(self, event: ChangeEvent, state: RunState) -> ImpactReport:
        static = await self._static.analyze(event, state)
        root = state.source_dir
        files = self._files.setdefault(root, RepoFiles(root))
        unresolved = await self._static.unresolved_calls(root)
        mentions, http_modules = await asyncio.to_thread(self._leads, files, event)
        prompt = build_prompt(
            event, self._spec.servers, static.call_sites, unresolved, mentions, http_modules
        )
        try:
            findings = await run_structured(
                self._agent, prompt, deps=AnalystDeps(files), budget=self._budget
            )
        except (AgentError, BudgetExceededError) as exc:
            _log.warning("analyst.llm_failed", change_id=event.change_id, error=type(exc).__name__)
            return static.model_copy(
                update={"notes": [*static.notes, f"LLM analysis stopped: {exc}"]}
            )
        sites = await asyncio.to_thread(
            merge_sites, event, static.call_sites, findings.sites, files, self._min_confidence
        )
        _log.info(
            "analyst.llm_sites",
            change_id=event.change_id,
            claimed=len(findings.sites),
            kept=len(sites) - len(static.call_sites),
        )
        return ImpactReport(change_id=event.change_id, call_sites=sites, notes=static.notes)

    def _leads(self, files: RepoFiles, event: ChangeEvent) -> tuple[list[Mention], list[Mention]]:
        needles: list[str] = []
        prefix = _path_prefix(event.operation.path)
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
