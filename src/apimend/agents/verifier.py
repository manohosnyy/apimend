"""Verifier: decides whether a fix is correct, not just green.

`StaticVerifier` is the deterministic part (design doc §4): secret guard first (a
blocked diff is never executed), then the repo's own tests with every outgoing
request recorded, the recordings validated against the `to_version` spec, every
rewritten webhook handler run on a `to_version` fixture (design-doc decision 5), then
the repo's linter and type checker on the changed files. It sees only the `Patch`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from apimend.agents.base import ModelSpec, RunBudget, load_prompt, make_agent, run_structured
from apimend.agents.repo_tools import (
    MAX_MANIFEST_CHARS,
    MAX_TRANSFORM_CHARS,
    READ_TOOLS,
    manifest_data,
    repo_data,
    sanitize,
)
from apimend.config import RepoTests
from apimend.errors import AgentError, SandboxError, ToolError
from apimend.log import get_logger
from apimend.models import (
    AddOptionalHeaderSpec,
    AddRequiredFieldSpec,
    AnyOperation,
    BumpVersionSpec,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    ChangeEvent,
    CheckName,
    CheckResult,
    ContractViolation,
    CriticObjection,
    MigrationPlan,
    MoveFieldSpec,
    OperationRef,
    Patch,
    PayloadShapeChangeSpec,
    RemoveFieldSpec,
    RenameFieldSpec,
    RenameSymbolSpec,
    ReplaceOperationSpec,
    RunState,
    SdkRef,
    SiteOutcome,
    VerificationReport,
    WebhookRef,
)
from apimend.tools.checks import run_lint, run_typecheck
from apimend.tools.code_search import find_sdk_calls
from apimend.tools.contract_check import (
    RecordedRequest,
    find_missing_fields,
    find_missing_header,
    find_stale_auth,
    find_stale_fields,
    find_stale_header,
    find_stale_operations,
    find_stale_values,
    record_test_run,
    sends_header,
    site_reached,
    validate_requests,
)
from apimend.tools.field_changes import sdk_call_at, unchecked_reason
from apimend.tools.openapi_spec import operation_excerpt, webhook_operation
from apimend.tools.pinned_versions import (
    SDK_PINS,
    SDK_PLACES,
    find_sdk_pins,
    find_version_places,
)
from apimend.tools.repo_files import RepoFiles
from apimend.tools.sandbox import worktree
from apimend.tools.secret_guard import (
    find_violations,
    find_worktree_violations,
)
from apimend.tools.transforms import site_call_span
from apimend.tools.webhook_check import (
    HANDLER_TIMEOUT,
    WebhookJob,
    WebhookRun,
    handler_problems,
    module_for,
    run_webhook_handlers,
)
from apimend.tools.webhook_fixtures import webhook_fixture
from apimend.tools.webhook_resolver import handler_in_file

_log = get_logger("apimend.agents.verifier")
_MAX_DETAILS = 20


_EDITED = ("codemod", "llm_edit")


def required_operations(plans: Sequence[MigrationPlan], patch: Patch) -> set[OperationRef]:
    """Operations some test request must reach: those of codemod plans, and of LLM plans
    with an applied site; a `replace_operation` plan requires its new operation."""
    applied = {o.change_id for o in patch.outcomes if o.status == "applied"}
    required: set[OperationRef] = set()
    for plan in plans:
        operation = plan.operation
        if isinstance(operation, WebhookRef | AnyOperation | SdkRef):
            continue
        if plan.strategy == "codemod" or (
            plan.strategy == "llm_edit" and plan.change_id in applied
        ):
            moved = [t for t in plan.transforms if isinstance(t, ReplaceOperationSpec)]
            required |= {t.to_operation for t in moved} or {operation}
    return required


NOT_SENT = "no test request sent the new version"


def _is_pin(plan: MigrationPlan, outcome: SiteOutcome) -> bool:
    """Whether `outcome` is where `plan` sets the version through the SDK: one of its pins
    (`SDK_PINS`), or a place that had none (`SDK_PLACES`). Neither is a call."""
    place = (outcome.file, outcome.line, outcome.column)
    return outcome.change_id == plan.change_id and any(
        s.client in SDK_PINS | SDK_PLACES and (s.file, s.line, s.column) == place
        for s in plan.sites
    )


# A rewritten webhook handler: (file, line, column, event), where it is after the edit.
WebhookSite = tuple[str, int, int, str]


def webhook_sites(
    plans: Sequence[MigrationPlan], patch: Patch
) -> dict[WebhookSite, list[PayloadShapeChangeSpec]]:
    """The handlers an edited webhook plan was applied at, each with the transforms its
    run is checked against. Empty when no webhook plan was edited: no `webhooks` check."""
    edited = {
        plan.change_id: (plan.operation.event, plan.transforms)
        for plan in plans
        if plan.strategy in _EDITED and isinstance(plan.operation, WebhookRef)
    }
    sites: dict[WebhookSite, list[PayloadShapeChangeSpec]] = {}
    for outcome in patch.outcomes:
        if outcome.status != "applied" or outcome.change_id not in edited:
            continue
        event, transforms = edited[outcome.change_id]
        line = outcome.after_line or outcome.line
        column = outcome.after_column or outcome.column
        specs = sites.setdefault((outcome.file, line, column, event), [])
        specs += [t for t in transforms if isinstance(t, PayloadShapeChangeSpec) and t not in specs]
    return sites


def renamed_symbols(plans: Sequence[MigrationPlan]) -> list[str]:
    """The `from_symbol` of every `rename_symbol` transform of a plan someone tried to
    fix (`codemod` / `llm_edit`), sorted; empty means no `stale_symbols` check. An
    escalated or report-only plan's calls stay on purpose, for a human. A plan with
    some sites escalated is still checked: its old calls remain, so it fails."""
    return sorted(
        {
            t.from_symbol
            for p in plans
            if p.strategy in _EDITED
            for t in p.transforms
            if isinstance(t, RenameSymbolSpec)
        }
    )


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def transform_violations(
    recordings: Sequence[RecordedRequest],
    plans: Sequence[MigrationPlan],
    *,
    to_spec: Mapping[str, Any],
    from_spec: Mapping[str, Any] | None,
) -> list[ContractViolation]:
    """What the spec alone can't catch, per transform of every edited plan: a renamed,
    removed or moved field still sent; a required field, pinned default or moved field
    missing; an old enum value still sent; an added optional header missing; the
    replaced operation still called; the old version header still sent; the old auth
    scheme still sent or the new auth header missing."""
    found: list[ContractViolation] = []
    for plan in plans:
        operation = plan.operation
        if plan.strategy not in _EDITED:
            continue
        if isinstance(operation, AnyOperation):
            # "*" targets are auth kinds and a release's version bump: `change_auth_header`
            # and header `bump_version` are checked against every request.
            for t in plan.transforms:
                if isinstance(t, BumpVersionSpec) and t.header is not None:
                    found += find_stale_header(
                        recordings,
                        to_spec,
                        operation=operation,
                        header=t.header,
                        from_values=t.from_versions,
                    )
                elif isinstance(t, ChangeAuthHeaderSpec):
                    found += find_stale_auth(
                        recordings,
                        to_spec,
                        operation=operation,
                        header=t.header,
                        from_scheme=t.from_scheme,
                        to_header=t.to_header,
                    )
            continue
        if not isinstance(operation, OperationRef):
            continue
        location = plan.location
        if location == "payload" or location == "header":
            continue
        for t in plan.transforms:
            if isinstance(t, RenameFieldSpec):
                found += find_stale_fields(
                    recordings,
                    to_spec,
                    operation=operation,
                    location=location,
                    pointer=t.from_pointer,
                    replacement=t.to_pointer,
                )
            elif isinstance(t, (AddRequiredFieldSpec, ChangeDefaultSpec)):
                found += find_missing_fields(
                    recordings,
                    to_spec,
                    operation=operation,
                    location=location,
                    pointer=t.pointer,
                )
            elif isinstance(t, ChangeEnumSpec):
                found += find_stale_values(
                    recordings,
                    to_spec,
                    operation=operation,
                    location=location,
                    pointer=t.pointer,
                    mapping=t.mapping,
                )
            elif isinstance(t, RemoveFieldSpec):
                found += find_stale_fields(
                    recordings,
                    to_spec,
                    operation=operation,
                    location=location,
                    pointer=t.pointer,
                    replacement=None,
                )
            elif isinstance(t, MoveFieldSpec):
                found += find_stale_fields(
                    recordings,
                    to_spec,
                    operation=operation,
                    location=t.from_location,
                    pointer=t.from_pointer,
                    replacement=t.to_pointer,
                )
                if t.to_location in ("request.body", "request.query"):
                    found += find_missing_fields(
                        recordings,
                        to_spec,
                        operation=operation,
                        location=t.to_location,
                        pointer=t.to_pointer,
                    )
            elif isinstance(t, AddOptionalHeaderSpec):
                found += find_missing_header(
                    recordings, to_spec, operation=operation, header=t.name
                )
            elif isinstance(t, ReplaceOperationSpec) and from_spec is not None:
                found += find_stale_operations(
                    recordings,
                    from_spec,
                    from_operation=t.from_operation,
                    to_operation=t.to_operation,
                )
            elif isinstance(t, ChangeAuthHeaderSpec):
                found += find_stale_auth(
                    recordings,
                    to_spec,
                    operation=operation,
                    header=t.header,
                    from_scheme=t.from_scheme,
                    to_header=t.to_header,
                )
            elif isinstance(t, BumpVersionSpec) and t.header is not None:
                found += find_stale_header(
                    recordings,
                    to_spec,
                    operation=operation,
                    header=t.header,
                    from_values=t.from_versions,
                )
    return found


def _with_selection(tests: CheckResult, config: RepoTests) -> CheckResult:
    """Name a configured test selection in the `tests` summary, so a reviewer sees what ran."""
    parts = [f"selected: {' '.join(config.paths)}"] if config.paths else []
    parts += [f"args: {' '.join(config.args)}"] if config.args else []
    if not parts:
        return tests
    return tests.model_copy(update={"summary": f"{tests.summary} ({'; '.join(parts)})"})


class StaticVerifier:
    def __init__(
        self,
        to_spec: Mapping[str, Any],
        *,
        python: Path,
        tests: RepoTests | None = None,
        env: Mapping[str, str] | None = None,
        from_spec: Mapping[str, Any] | None = None,
        handler_timeout: float = HANDLER_TIMEOUT,
    ) -> None:
        self._spec = to_spec
        self._handler_timeout = handler_timeout
        self._from_spec = from_spec
        self._env = dict(env or {})
        self._python = python
        self._tests = tests or RepoTests()
        info: object = to_spec.get("info")
        version = (
            cast(Mapping[str, object], info).get("version") if isinstance(info, Mapping) else None
        )
        self._spec_version = version if isinstance(version, str) else "new"

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        root = state.source_dir
        hooks = webhook_sites(state.plans, patch)
        violations = [
            *find_violations(patch.diff),
            *await find_worktree_violations(root, patch.files),
        ]
        if violations:
            _log.warning("verifier.secret_guard_blocked", violations=len(violations))
            details = [f"{v.file}: {v.rule}: {v.detail}" for v in violations]
            return self._blocked(
                details, webhooks=bool(hooks), stale=bool(renamed_symbols(state.plans))
            )
        guard = CheckResult(name="secret_guard", status="passed", summary="no secrets touched")
        tests, recordings, record_errors = await record_test_run(
            self._python,
            root,
            timeout=self._tests.timeout,
            env=self._env,
            args=self._tests.args,
            paths=self._tests.paths,
        )
        tests = _with_selection(tests, self._tests)
        result = validate_requests(recordings, self._spec)
        violations = [
            *result.violations,
            *transform_violations(
                recordings, state.plans, to_spec=self._spec, from_spec=self._from_spec
            ),
        ]
        unreached = self._unreached(recordings, patch, root, plans=state.plans)
        pins_left, bumps_from_source = await self._pins(recordings, patch, state.plans, root)
        unreached, reasons, settled = self._sdk_from_source(unreached, patch, state, root)
        plans = [p for p in state.plans if p.change_id not in settled]
        required = required_operations(plans, patch)
        version = self._version(state)
        contract = self._contract(
            version,
            tests,
            violations,
            result.operations_seen,
            required,
            unreached,
            result.requests_checked,
            record_errors,
            reasons=reasons,
            from_source=sum(1 for r in reasons.values() if r is None),
            pins_left=pins_left,
            bump_from_source=bool(bumps_from_source),
        )
        webhooks = [await self._webhooks(hooks, root, version)] if hooks else []
        stale = renamed_symbols(state.plans)
        stale_checks = [await self._stale_symbols(root, stale)] if stale else []
        lint, types = await self._style_checks(root, patch.files)
        report = VerificationReport(
            checks=[guard, tests, contract, *webhooks, *stale_checks, lint, types],
            contract_violations=violations,
            requests_checked=result.requests_checked,
            bumps_from_source=bumps_from_source,
        )
        _log.info("verifier.done", passed=report.passed, requests=result.requests_checked)
        return report

    def _version(self, state: RunState) -> str:
        """The API version the run migrates to, for the summaries. The spec's own version is
        only the fallback: GitHub's says 1.1.4 for every API version."""
        return next((e.to_version for e in state.events), self._spec_version)

    async def _pins(
        self,
        recordings: Sequence[RecordedRequest],
        patch: Patch,
        plans: Sequence[MigrationPlan],
        root: Path,
    ) -> tuple[list[str], list[str]]:
        """The SDK version pins a bump rewrote (`_is_pin`): those that still set the old
        version, or no version, and the change ids of bumps no recorded request sent.

        An assignment sends nothing, so a pin is not a call site to reach. The new version
        sent by a request proves it; without one (tests that mock the SDK) only the source
        does, read again here rather than taken from the Fixer."""
        left: list[str] = []
        from_source: list[str] = []
        for plan in plans:
            applied = {
                (o.file, o.line)
                for o in patch.outcomes
                if o.status == "applied" and _is_pin(plan, o)
            }
            for bump in plan.transforms if applied else ():
                if not isinstance(bump, BumpVersionSpec) or bump.header is None:
                    continue
                old = await asyncio.to_thread(
                    find_sdk_pins, root, header=bump.header, versions=bump.from_versions
                )
                left += [
                    f"{p.file}:{p.line} still sets {p.name} to {p.version}"
                    for p in old
                    if (p.file, p.line) in applied
                ]
                if any(s.client in SDK_PLACES for s in plan.sites):
                    left += [
                        f"{p.file}:{p.line} still sets no version for {p.name}"
                        for p in await asyncio.to_thread(find_version_places, root)
                    ]
                sent = sends_header(
                    recordings, self._spec, header=bump.header, value=bump.to_version
                )
                if not sent:
                    from_source.append(plan.change_id)
        return left, from_source

    async def _style_checks(
        self, root: Path, files: Sequence[str]
    ) -> tuple[CheckResult, CheckResult]:
        """Lint and types on the changed files. When one fails, it runs again on a checkout of
        the code before the change, and fails only on problems the change added."""
        lint = await run_lint(self._python, root, files)
        types = await run_typecheck(self._python, root, files)
        if "failed" not in (lint.status, types.status):
            return lint, types
        try:
            async with worktree(root) as base:
                if lint.status == "failed":
                    lint = await run_lint(self._python, root, files, base_dir=base.repo_dir)
                if types.status == "failed":
                    types = await run_typecheck(self._python, root, files, base_dir=base.repo_dir)
        except SandboxError as exc:
            _log.warning("verifier.no_base_checkout", error=str(exc))
        return lint, types

    @staticmethod
    def _unreached(
        recordings: list[RecordedRequest],
        patch: Patch,
        root: Path,
        *,
        plans: Sequence[MigrationPlan] = (),
    ) -> list[str]:
        """Rewritten call sites no recorded request was sent from (`file:line:column`).

        A request reaching the same operation from elsewhere proves nothing about
        these sites, and frames outside the worktree (e.g. an editable install of
        the original checkout) never count. Webhook handler sites send no request:
        the `webhooks` check covers them. SDK call sites send none either: the
        `stale_symbols` check covers them. An SDK version pin is no call: `_pins` checks it."""
        hooks = {p.change_id for p in plans if isinstance(p.operation, WebhookRef | SdkRef)}
        unreached: list[str] = []
        for outcome in patch.outcomes:
            if outcome.status != "applied" or outcome.change_id in hooks:
                continue
            if any(_is_pin(plan, outcome) for plan in plans):
                continue
            # An LLM edit may have moved the call: check it where it is now.
            line = outcome.after_line or outcome.line
            column = outcome.after_column or outcome.column
            span = site_call_span(root, outcome.file, line=line, column=column)
            first, last = span or (line, line)
            if not site_reached(recordings, outcome.file, first, last):
                unreached.append(f"{outcome.file}:{outcome.line}:{outcome.column}")
        return unreached

    @staticmethod
    def _sdk_from_source(
        unreached: list[str], patch: Patch, state: RunState, root: Path
    ) -> tuple[list[str], dict[str, str | None], set[str]]:
        """Check each unreached site that is an SDK call from its source instead: tests that
        mock the SDK send no request (decision "SDK calls checked from source").

        Returns the sites still unreached, a reason for each SDK site (None: checked from
        source, so no longer unreached) and the change ids whose every unreached site was
        checked, which then need no request to their operation."""
        events = {e.change_id: e for e in state.events}
        plans = {p.change_id: p for p in state.plans}
        reasons: dict[str, str | None] = {}
        for outcome in patch.outcomes:
            key = f"{outcome.file}:{outcome.line}:{outcome.column}"
            event, plan = events.get(outcome.change_id), plans.get(outcome.change_id)
            if key not in unreached or event is None or plan is None:
                continue
            place = (outcome.file, outcome.line, outcome.column)
            clients = {s.client for s in plan.sites if (s.file, s.line, s.column) == place}
            symbols = [c for c in clients if c in event.sdk_symbols]
            if not symbols:
                continue
            call = sdk_call_at(
                root,
                outcome.file,
                line=outcome.after_line or outcome.line,
                column=outcome.after_column or outcome.column,
                symbols=symbols,
            )
            reasons[key] = unchecked_reason(event, call)
        still = [site for site in unreached if reasons.get(site, "") is not None]
        settled = {
            o.change_id
            for o in patch.outcomes
            if reasons.get(f"{o.file}:{o.line}:{o.column}", "") is None
        }
        settled -= {
            o.change_id
            for o in patch.outcomes
            if o.status == "applied" and f"{o.file}:{o.line}:{o.column}" in still
        }
        return still, reasons, settled

    async def _webhooks(
        self, sites: Mapping[WebhookSite, list[PayloadShapeChangeSpec]], root: Path, version: str
    ) -> CheckResult:
        """Run each rewritten handler once on its event's `to_version` fixture (decision 5).

        `failed`: a handler raised, still reads the old key or never reads the new one.
        `error`: a handler can't be verified (not callable with the payload, its module
        won't import, the harness timed out, no fixture, or no `payload_shape_change`
        to check it against). `skipped`: the spec has no schema for the event. A
        handler is checked only against the transforms that were applied at it."""
        errors: list[str] = []
        skipped: list[str] = []
        fixtures: dict[str, dict[str, Any] | str] = {}
        jobs: list[WebhookJob] = []
        checked: dict[str, tuple[str, str, list[PayloadShapeChangeSpec]]] = {}
        for (file, line, column, event), specs in sorted(sites.items()):
            label = f"{file}:{line} {event}"
            if not specs:  # nothing to check the run against: never a pass
                errors.append(f"{label}: no payload_shape_change transform to check it against")
                continue
            if webhook_operation(self._spec, event) is None:
                note = f"no webhooks.{event} schema in the to_version spec"
                if note not in skipped:
                    skipped.append(note)
                continue
            try:
                handler = await asyncio.to_thread(handler_in_file, root, file, event, line, column)
            except ToolError as exc:
                errors.append(f"{label}: {exc}")
                continue
            if handler is None:
                errors.append(f"{label}: no {event} handler at {file}:{line}:{column}")
                continue
            if handler.function is None:
                errors.append(f"{label}: {handler.reason or 'not callable with the payload'}")
                continue
            module = module_for(file)
            if module is None:
                errors.append(f"{label}: {file} is not an importable module")
                continue
            if event not in fixtures:
                try:
                    fixtures[event] = await asyncio.to_thread(webhook_fixture, self._spec, event)
                except ToolError as exc:
                    fixtures[event] = str(exc)
            fixture = fixtures[event]
            if isinstance(fixture, str):
                errors.append(f"{label}: {fixture}")
                continue
            job_id = f"{file}:{line}:{column} {event}"
            jobs.append(
                WebhookJob(id=job_id, module=module, function=handler.function, fixture=fixture)
            )
            checked[job_id] = (label, module, specs)

        runs: list[WebhookRun] = []
        try:
            runs = await run_webhook_handlers(
                self._python, root, jobs, env=self._env, timeout=self._handler_timeout
            )
        except ToolError as exc:
            errors += [f"{checked[job.id][0]}: {exc}" for job in jobs]
        failures: list[str] = []
        failing = ran = 0
        for run in runs:
            label, module, specs = checked[run.id]
            if run.phase == "import":
                errors.append(f"{label}: cannot import {module}: {run.error}")
                continue
            problems = self._problems(run, specs)
            if problems:
                failing += 1
                failures += [f"{label}: {problem}" for problem in problems]
            else:
                ran += 1
        _log.info(
            "verifier.webhooks", ran=ran, failed=failing, errors=len(errors), skipped=len(skipped)
        )
        details = [*failures, *errors, *skipped][:_MAX_DETAILS]
        if failing:
            verb = "does" if failing == 1 else "do"
            summary = f"{_plural(failing, 'webhook handler', 'webhook handlers')} {verb} not "
            summary += f"match the {version} payload"
            return CheckResult(name="webhooks", status="failed", summary=summary, details=details)
        if errors:
            summary = f"{_plural(len(errors), 'webhook handler', 'webhook handlers')} could not "
            summary += "be checked"
            return CheckResult(name="webhooks", status="error", summary=summary, details=details)
        if not ran:
            return CheckResult(
                name="webhooks", status="skipped", summary=skipped[0], details=details
            )
        summary = f"{_plural(ran, 'webhook handler', 'webhook handlers')} ran against the "
        summary += f"{version} fixtures"
        return CheckResult(name="webhooks", status="passed", summary=summary, details=details)

    @staticmethod
    async def _stale_symbols(root: Path, symbols: list[str]) -> CheckResult:
        """Passes when no call to a renamed symbol is left in the workspace."""
        calls = await asyncio.to_thread(find_sdk_calls, root, symbols)
        if not calls:
            summary = f"no call to {', '.join(symbols)} remains"
            return CheckResult(name="stale_symbols", status="passed", summary=summary)
        details = [f"still calls {c.symbol} at {c.file}:{c.line}" for c in calls]
        summary = f"{_plural(len(calls), 'call', 'calls')} to a renamed SDK symbol remain"
        return CheckResult(
            name="stale_symbols", status="failed", summary=summary, details=details[:_MAX_DETAILS]
        )

    @staticmethod
    def _problems(run: WebhookRun, specs: Sequence[PayloadShapeChangeSpec]) -> list[str]:
        """`handler_problems` for every transform (at least one), each problem once."""
        problems: list[str] = []
        for spec in specs:
            for problem in handler_problems(run, old_path=spec.old_path, new_path=spec.new_path):
                if problem not in problems:
                    problems.append(problem)
        return problems

    def _contract(
        self,
        version: str,
        tests: CheckResult,
        violations: list[ContractViolation],
        seen: frozenset[OperationRef],
        required: set[OperationRef],
        unreached: list[str],
        checked: int,
        record_errors: int,
        *,
        reasons: Mapping[str, str | None] | None = None,
        from_source: int = 0,
        pins_left: Sequence[str] = (),
        bump_from_source: bool = False,
    ) -> CheckResult:
        if tests.status == "error":
            return CheckResult(
                name="contract", status="error", summary="tests did not run to completion"
            )
        missing = [
            f"no test request reached {op}" for op in sorted(str(o) for o in required - seen)
        ]
        why = reasons or {}
        missing += [
            f"no test request came from {site} (rewritten call site)"
            + (f", and {reason}" if (reason := why.get(site)) else "")
            for site in unreached
        ]
        missing += pins_left
        details = [f"{v.method} {v.path}: {v.message}" for v in violations[:_MAX_DETAILS]] + missing
        if record_errors:
            details.append(f"{record_errors} requests could not be recorded")
        if violations:
            noun = "request" if len(violations) == 1 else "requests"
            summary = f"{len(violations)} {noun} violate the {version} spec"
            return CheckResult(name="contract", status="failed", summary=summary, details=details)
        if missing or record_errors:
            summary = missing[0] if missing else "some requests could not be recorded"
            return CheckResult(name="contract", status="failed", summary=summary, details=details)
        summary = f"{checked} requests matched the {version} spec"
        if from_source:
            noun = "SDK call" if from_source == 1 else "SDK calls"
            summary += f"; {from_source} {noun} checked from source"
        if bump_from_source:
            summary += f"; version bump checked from source: {NOT_SENT}"
        return CheckResult(name="contract", status="passed", summary=summary)

    @staticmethod
    def _blocked(
        details: list[str], *, webhooks: bool = False, stale: bool = False
    ) -> VerificationReport:
        skipped: list[CheckName] = ["tests", "contract", "lint", "types"]
        if webhooks:
            skipped.insert(2, "webhooks")
        if stale:
            skipped.insert(len(skipped) - 2, "stale_symbols")
        return VerificationReport(
            checks=[
                CheckResult(
                    name="secret_guard",
                    status="failed",
                    summary="the diff touches secrets",
                    details=details,
                )
            ]
            + [
                CheckResult(name=name, status="skipped", summary="blocked by secret guard")
                for name in skipped
            ]
        )


# --- Critic ---------------------------------------------------------------------------

PROBLEM_CHARS = 300
MAX_OBJECTIONS = 20
MAX_CRITIC_DIFF_CHARS = 40_000


class CriticReview(BaseModel):
    """Whether the diff does what the changes require."""

    model_config = ConfigDict(extra="forbid")

    accept: bool = Field(description="true only when there is no blocking problem")
    objections: list[CriticObjection] = Field(
        default_factory=list[CriticObjection], description="Each blocking problem"
    )


@dataclass(frozen=True)
class CriticDeps:
    files: RepoFiles


def build_critic_prompt(
    diff: str, events: Sequence[ChangeEvent], excerpts: Mapping[str, str]
) -> str:
    """The Critic's whole input: the diff, the changes and the new contract. It is
    built from nothing else, so the Fixer's reasoning can't reach the Critic."""
    lines: list[str] = []
    for event in events:
        lines += [
            f"Change: {event.change_id}",
            f"Operation: {event.operation}",
            f"Changed part: {event.location}",
            "<manifest-data>",
            f"Pointer: {manifest_data(event.pointer, MAX_MANIFEST_CHARS)}",
            f"Summary: {manifest_data(event.summary, MAX_MANIFEST_CHARS)}",
            "Transforms:",
            *(
                f"- {manifest_data(t.model_dump_json(), MAX_TRANSFORM_CHARS)}"
                for t in event.transforms
            ),
            "Manifest guidance: " + manifest_data(event.guidance or "none", MAX_MANIFEST_CHARS),
            "</manifest-data>",
            "New API contract for this operation (JSON):",
            excerpts.get(event.change_id) or "not available",
            "",
        ]
    lines += [
        "<repo-data>",
        "The diff to review:",
        repo_data(diff),
        "</repo-data>",
        "",
        "Review the diff against these changes. Accept only if nothing blocks it.",
    ]
    return "\n".join(lines)


class LLMCritic:
    """An independent model review of an LLM diff."""

    def __init__(self, *, model: ModelSpec, budget: RunBudget, to_spec: Mapping[str, Any]) -> None:
        self._budget = budget
        self._to_spec = to_spec
        self._agent = make_agent(
            role="critic",
            model=model,
            output_type=CriticReview,
            deps_type=CriticDeps,
            instructions=load_prompt("critic"),
            tools=READ_TOOLS,
        )

    async def review(
        self, diff: str, events: Sequence[ChangeEvent], root: Path
    ) -> tuple[CheckResult, list[CriticObjection]]:
        if len(diff) > MAX_CRITIC_DIFF_CHARS:
            # Never pass a diff the Critic saw only part of.
            summary = "diff too large for review"
            return CheckResult(name="critic", status="failed", summary=summary), []
        excerpts = {e.change_id: operation_excerpt(self._to_spec, e.operation) for e in events}
        prompt = build_critic_prompt(diff, events, excerpts)
        try:
            review = await run_structured(
                self._agent,
                prompt,
                deps=CriticDeps(RepoFiles(root)),
                budget=self._budget,
                about=", ".join(e.change_id for e in events),
            )
        except AgentError as exc:
            _log.warning("critic.llm_failed", error=str(exc))
            return CheckResult(name="critic", status="error", summary=str(exc)), []
        known = {e.change_id for e in events}
        fallback = events[0].change_id if events else ""
        objections = [
            CriticObjection(
                change_id=o.change_id if o.change_id in known else fallback,
                file=sanitize(o.file, PROBLEM_CHARS) if o.file else None,
                line=o.line,
                problem=sanitize(o.problem, PROBLEM_CHARS) or "no reason given",
            )
            for o in review.objections[:MAX_OBJECTIONS]
        ]
        if not review.accept and not objections:
            objections = [CriticObjection(change_id=fallback, problem="rejected without a reason")]
        if review.accept and not objections:
            return CheckResult(name="critic", status="passed", summary="critic accepted"), []
        details = [f"{o.file or '?'}:{o.line or '?'}: {o.problem}" for o in objections]
        summary = f"critic objected ({len(objections)})"
        return CheckResult(name="critic", status="failed", summary=summary, details=details), (
            objections
        )


class _Verifies(Protocol):
    async def verify(self, patch: Patch, state: RunState) -> VerificationReport: ...


class CriticVerifier:
    """The static checks, then the Critic on any LLM-edited diff. Satisfies `Verifier`."""

    def __init__(self, static: _Verifies, critic: LLMCritic | None) -> None:
        self._static = static
        self.critic = critic

    async def verify(self, patch: Patch, state: RunState) -> VerificationReport:
        report = await self._static.verify(patch, state)
        llm_changes = {
            o.change_id for o in patch.outcomes if o.by == "llm" and o.status != "unresolved"
        }
        if patch.llm_edits:
            # Edits the model didn't claim are reviewed too, against every change it had.
            claimed = {o.change_id for o in patch.outcomes if o.by == "llm"}
            # A revision edits by instruction, not by site: no outcomes, so every change.
            llm_changes |= claimed or {e.change_id for e in state.events}
        if not llm_changes:
            return report
        objections: list[CriticObjection] = []
        if self.critic is None:
            check = CheckResult(
                name="critic", status="failed", summary="no critic model configured"
            )
        elif not report.passed:
            check = CheckResult(name="critic", status="skipped", summary="static checks failed")
        else:
            events = [e for e in state.events if e.change_id in llm_changes]
            check, objections = await self.critic.review(patch.diff, events, state.source_dir)
        return report.model_copy(
            update={"checks": [*report.checks, check], "objections": objections}
        )
