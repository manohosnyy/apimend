"""Analyst: finds the code a change affects.

`StaticAnalyst` is the deterministic version: ast-grep call search plus URL resolution
against the `from_version` spec, and calls to the change's `sdk_symbols`. Every site it
reports is certain (`confidence=1.0`). The LLM Analyst adds the sites static rules
miss, behind the same protocol.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from apimend.log import get_logger
from apimend.models import CallSite, ChangeEvent, ImpactReport, RunState
from apimend.tools.code_search import SdkCall, find_http_calls, find_sdk_calls
from apimend.tools.http_resolver import ResolvedCall, resolve_call
from apimend.tools.openapi_spec import SpecIndex

_log = get_logger("apimend.agents.analyst")


class StaticAnalyst:
    def __init__(self, spec: SpecIndex) -> None:
        self._spec = spec
        self._resolved: dict[Path, list[ResolvedCall]] = {}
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
        if repo not in self._resolved:
            calls = await asyncio.to_thread(find_http_calls, repo)
            resolved = [r for c in calls if (r := resolve_call(c, self._spec)) is not None]
            _log.info("analyst.calls_found", calls=len(calls), resolved=len(resolved))
            self._resolved[repo] = resolved
        return self._resolved[repo]

    async def _sdk_calls(self, repo: Path, symbols: list[str]) -> list[SdkCall]:
        key = (repo, tuple(sorted(symbols)))
        if key not in self._sdk:
            self._sdk[key] = await asyncio.to_thread(find_sdk_calls, repo, key[1])
        return self._sdk[key]
