"""Fixer: edits the workspace to apply a plan.

`StaticFixer` applies `codemod` plans with the deterministic transforms
(`rename_field`, `replace_operation`, header `bump_version`, `change_default`,
`change_enum`, `remove_field`, `move_field`); other strategies are
left to the LLM Fixer. A site no transform can prove safe is reported `unresolved`
and left untouched.

`LLMFixer` runs the codemods first, then has a model edit the `llm_edit` plans' sites
and the sites a `llm_glue` codemod plan left unresolved, only through the workspace
edit tool. Its claims are checked against the files before they become outcomes.
A raw HTTP site the `change_auth_header` codemod refused is never glued.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import ModelRetry, RunContext, Tool

from apimend.agents.base import ModelSpec, RunBudget, load_prompt, make_agent, run_structured
from apimend.agents.repo_tools import (
    MAX_MANIFEST_CHARS,
    MAX_TRANSFORM_CHARS,
    READ_TOOLS,
    manifest_data,
    repo_data,
    sanitize,
)
from apimend.config import Conventions
from apimend.errors import AgentError, ToolError
from apimend.log import get_logger
from apimend.models import (
    AnyOperation,
    BumpVersionSpec,
    CallSite,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    ChangeEvent,
    ChangeRequest,
    LearnedRule,
    MigrationPlan,
    MoveFieldSpec,
    Patch,
    PayloadShapeChangeSpec,
    RemoveFieldSpec,
    RenameFieldSpec,
    RenameSymbolSpec,
    RepairFeedback,
    ReplaceOperationSpec,
    RunState,
    SdkRef,
    SiteOutcome,
    SiteStatus,
    WebhookRef,
)
from apimend.tools import sandbox
from apimend.tools.auth_tests import update_auth_test_expectations
from apimend.tools.auth_transforms import apply_change_auth_header_tracking_refusals
from apimend.tools.code_search import HTTP_CLIENTS, is_test_file
from apimend.tools.openapi_spec import operation_excerpt
from apimend.tools.operation_transforms import (
    apply_bump_version,
    apply_replace_operation,
    update_version_test_expectations,
)
from apimend.tools.payload_transforms import apply_payload_shape_change
from apimend.tools.pinned_versions import (
    SDK_PINS,
    SDK_PLACES,
    find_sdk_pins,
    find_version_places,
)
from apimend.tools.repo_files import RepoFiles
from apimend.tools.sdk_transforms import apply_rename_symbol
from apimend.tools.transforms import SiteEdit, apply_rename_field
from apimend.tools.value_transforms import (
    apply_change_default,
    apply_change_enum,
    apply_move_field,
    apply_remove_field,
)
from apimend.tools.version_insert import insert_version, moved_line
from apimend.tools.workspace import Workspace, relocate_call

_log = get_logger("apimend.agents.fixer")

# When several transforms touch one site, the least certain result wins.
_PRECEDENCE: dict[SiteStatus, int] = {"unresolved": 2, "applied": 1, "not_present": 0}
Key = tuple[str, int, int]
_FILE_TRANSFORMS = (
    RenameFieldSpec,
    ReplaceOperationSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    RemoveFieldSpec,
    MoveFieldSpec,
)
FileTransform = (
    RenameFieldSpec
    | ReplaceOperationSpec
    | ChangeDefaultSpec
    | ChangeEnumSpec
    | RemoveFieldSpec
    | MoveFieldSpec
)


def set_versions(
    plans: Sequence[MigrationPlan],
    state: RunState,
    outcomes: Sequence[SiteOutcome],
    tests: dict[str, list[str]],
) -> list[SiteOutcome]:
    """The last codemod: write the version a bump moves to in a repo that sets none, at the
    plan's `SDK_PLACES` sites. It adds lines, so it runs after every edit that goes by line,
    and the other outcomes (`outcomes`) get their new position. `tests` receives the test
    files whose assertion of the old version it updated. Returns all outcomes."""
    root = state.source_dir
    done = list(outcomes)
    for plan in plans:
        places = [s for s in plan.sites if s.client in SDK_PLACES]
        bump = next(
            (t for t in plan.transforms if isinstance(t, BumpVersionSpec) and t.header), None
        )
        if plan.strategy != "codemod" or not places or bump is None or bump.header is None:
            continue
        edited = insert_version(root, bump.to_version)
        _log.info("fixer.version_set", files=len(edited))
        done = [_moved(o, edited.get(o.file, [])) for o in done]
        try:
            updated = update_version_test_expectations(
                root,
                header=bump.header,
                from_version=bump.from_version,
                to_version=bump.to_version,
                also_from=bump.also_from,
            )
        except ToolError as exc:
            # The version stands; a test still pinning the old one fails it.
            _log.warning("fixer.test_expectations_failed", error=str(exc))
        else:
            if updated:
                files = [*tests.get(plan.change_id, []), *(f for f, _ in updated)]
                tests[plan.change_id] = list(dict.fromkeys(files))
        left = {p.file for p in find_version_places(root)}
        done += [
            SiteOutcome(
                change_id=plan.change_id,
                file=s.file,
                line=s.line,
                column=s.column,
                status="unresolved" if s.file in left else "applied",
                detail="sets no version; add it by hand"
                if s.file in left
                else f"{bump.header} set to {bump.to_version}",
            )
            for s in places
        ]
    return done


def _moved(outcome: SiteOutcome, added_after: Sequence[int]) -> SiteOutcome:
    line = outcome.after_line or outcome.line
    now = moved_line(line, added_after)
    if now == line:
        return outcome
    return outcome.model_copy(
        update={"after_line": now, "after_column": outcome.after_column or outcome.column}
    )


class StaticFixer:
    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        root = state.source_dir
        outcomes: list[SiteOutcome] = []
        tests: dict[str, list[str]] = {}
        moved: dict[str, list[str]] = {}
        for plan in plans:
            if plan.strategy == "codemod":
                updated: list[str] = []
                replaced: set[str] = set()
                outcomes.extend(self.apply(plan, state, test_files=updated, versions=replaced))
                if updated:
                    tests[plan.change_id] = updated
                if replaced:
                    moved[plan.change_id] = sorted(replaced)
        outcomes = set_versions(plans, state, outcomes, tests)
        files = await sandbox.changed_files(root)
        if not files:
            return Patch(diff="", files=[], outcomes=outcomes)
        _log.info("fixer.patched", files=len(files), sites=len(outcomes))
        return Patch(
            diff=await sandbox.diff(root),
            files=files,
            outcomes=outcomes,
            test_expectations=tests,
            moved_versions=moved,
        )

    def apply(
        self,
        plan: MigrationPlan,
        state: RunState,
        refused_files: set[str] | None = None,
        test_files: list[str] | None = None,
        versions: set[str] | None = None,
    ) -> list[SiteOutcome]:
        """Apply every transform of one plan; one outcome per site. `refused_files`, when
        given, receives the files holding a header source `change_auth_header` refused;
        `test_files` the test files whose pinned auth scheme or API version it updated;
        `versions` the API versions a version bump replaced.
        `SDK_PLACES` sites get their outcome from `set_versions`, which runs last."""
        # `"*"` is not a webhook: it takes the operation path below.
        if isinstance(plan.operation, WebhookRef):
            return self._apply_webhook(plan, plan.operation, state)
        results: dict[Key, tuple[SiteStatus, str]] = {}

        def record(key: Key, status: SiteStatus, detail: str) -> None:
            previous = results.get(key)
            if previous is None or _PRECEDENCE[status] > _PRECEDENCE[previous[0]]:
                results[key] = (status, detail)

        by_file: dict[str, list[CallSite]] = defaultdict(list)
        pins = [s for s in plan.sites if s.client in SDK_PINS]
        settings = SDK_PINS | SDK_PLACES
        sdk_sites = [s for s in plan.sites if s.client not in HTTP_CLIENTS | settings]
        renames = any(isinstance(t, RenameSymbolSpec) for t in plan.transforms)
        for site in plan.sites:
            if site.client in HTTP_CLIENTS:
                by_file[site.file].append(site)
            elif site.client not in settings and not renames:
                # SDK calls send their arguments as the payload: the transforms only
                # understand raw HTTP calls, so these need a human or the LLM Fixer.
                # `rename_symbol` is the one transform that reads SDK sites.
                record(
                    (site.file, site.line, site.column),
                    "unresolved",
                    f"`{site.client}` is not a raw HTTP call; rewrite it by hand",
                )
        http_sites = [s for sites in by_file.values() for s in sites]
        for transform in plan.transforms:
            if isinstance(transform, _FILE_TRANSFORMS):
                for file, sites in sorted(by_file.items()):
                    for key, status, detail in self._per_file(plan, state, file, sites, transform):
                        record(key, status, detail)
            elif isinstance(transform, BumpVersionSpec) and transform.header is not None:
                status, detail = self._bump(
                    state,
                    transform,
                    transform.header,
                    every_operation=isinstance(plan.operation, AnyOperation),
                    test_files=test_files,
                    versions=versions,
                )
                for site in http_sites:
                    record((site.file, site.line, site.column), status, detail)
                for key, pin_status, pin_detail in self._bumped_pins(
                    state, pins, transform, transform.header, status, detail
                ):
                    record(key, pin_status, pin_detail)
            elif isinstance(transform, ChangeAuthHeaderSpec):
                for key, status, detail in self._auth_header(
                    state, http_sites, transform, refused_files, test_files
                ):
                    record(key, status, detail)
            elif isinstance(transform, RenameSymbolSpec):
                for key, status, detail in self._rename_symbol(state, sdk_sites, transform):
                    record(key, status, detail)
                for site in http_sites:
                    record(
                        (site.file, site.line, site.column),
                        "unresolved",
                        "`rename_symbol` rewrites SDK calls only; rewrite this call by hand",
                    )
            else:
                for site in http_sites:
                    record(
                        (site.file, site.line, site.column),
                        "unresolved",
                        f"`{transform.transform}` needs an LLM edit",
                    )
        return [
            SiteOutcome(
                change_id=plan.change_id,
                file=file,
                line=line,
                column=column,
                status=status,
                detail=detail,
            )
            for (file, line, column), (status, detail) in sorted(results.items())
        ]

    @staticmethod
    def _apply_webhook(
        plan: MigrationPlan, webhook: WebhookRef, state: RunState
    ) -> list[SiteOutcome]:
        """Webhook plans: `payload_shape_change` per file, nothing else (decision 8)."""
        by_file: dict[str, list[CallSite]] = defaultdict(list)
        for site in plan.sites:
            by_file[site.file].append(site)
        results: dict[Key, tuple[SiteStatus, str]] = {}

        def record(key: Key, status: SiteStatus, detail: str) -> None:
            previous = results.get(key)
            if previous is None or _PRECEDENCE[status] > _PRECEDENCE[previous[0]]:
                results[key] = (status, detail)

        for transform in plan.transforms:
            if not isinstance(transform, PayloadShapeChangeSpec):
                detail = f"`{transform.transform}` is not supported for webhook handlers"
                for site in plan.sites:
                    record((site.file, site.line, site.column), "unresolved", detail)
                continue
            for file, sites in sorted(by_file.items()):
                try:
                    edits = apply_payload_shape_change(
                        state.source_dir,
                        file,
                        event=webhook.event,
                        sites=[(s.line, s.column) for s in sites],
                        pointer=transform.pointer,
                        from_pointer=transform.from_pointer,
                        to_pointer=transform.to_pointer,
                    )
                except ToolError as exc:
                    for site in sites:
                        record((file, site.line, site.column), "unresolved", str(exc))
                    continue
                for edit in edits:
                    record((file, edit.line, edit.column), edit.status, edit.detail)
        return [
            SiteOutcome(
                change_id=plan.change_id,
                file=file,
                line=line,
                column=column,
                status=status,
                detail=detail,
            )
            for (file, line, column), (status, detail) in sorted(results.items())
        ]

    @staticmethod
    def _per_file(
        plan: MigrationPlan,
        state: RunState,
        file: str,
        sites: list[CallSite],
        transform: FileTransform,
    ) -> list[tuple[Key, SiteStatus, str]]:
        positions = [(s.line, s.column) for s in sites]
        apply: Callable[[], list[SiteEdit]]
        root = state.source_dir
        if isinstance(transform, ReplaceOperationSpec):

            def apply() -> list[SiteEdit]:
                return apply_replace_operation(
                    root,
                    file,
                    sites=positions,
                    from_operation=transform.from_operation,
                    to_operation=transform.to_operation,
                )

        elif isinstance(transform, MoveFieldSpec):

            def apply() -> list[SiteEdit]:
                return apply_move_field(
                    root,
                    file,
                    sites=positions,
                    from_location=transform.from_location,
                    from_pointer=transform.from_pointer,
                    to_location=transform.to_location,
                    to_pointer=transform.to_pointer,
                )

        else:
            location = plan.location
            if location == "sdk":
                # An sdk plan has no operation location; its behavior comes with rename_symbol.
                reason = f"`{transform.transform}` does not apply to sdk symbols"
                return [((file, s.line, s.column), "unresolved", reason) for s in sites]
            if location == "payload" or location == "header":
                # A webhook location is not an operation location; webhooks use codemods only.
                reason = f"`{transform.transform}` does not apply to webhook location {location}"
                return [((file, s.line, s.column), "unresolved", reason) for s in sites]
            if isinstance(transform, RenameFieldSpec):

                def apply() -> list[SiteEdit]:
                    return apply_rename_field(
                        root,
                        file,
                        sites=positions,
                        location=location,
                        from_pointer=transform.from_pointer,
                        to_pointer=transform.to_pointer,
                    )

            elif isinstance(transform, ChangeDefaultSpec):

                def apply() -> list[SiteEdit]:
                    return apply_change_default(
                        root,
                        file,
                        sites=positions,
                        location=location,
                        pointer=transform.pointer,
                        value=transform.from_value,
                    )

            elif isinstance(transform, ChangeEnumSpec):

                def apply() -> list[SiteEdit]:
                    return apply_change_enum(
                        root,
                        file,
                        sites=positions,
                        location=location,
                        pointer=transform.pointer,
                        mapping=transform.mapping,
                    )

            else:

                def apply() -> list[SiteEdit]:
                    return apply_remove_field(
                        root, file, sites=positions, location=location, pointer=transform.pointer
                    )

        try:
            edits = apply()
        except ToolError as exc:
            return [((file, s.line, s.column), "unresolved", str(exc)) for s in sites]
        return [((file, e.line, e.column), e.status, e.detail) for e in edits]

    @staticmethod
    def _auth_header(
        state: RunState,
        sites: list[CallSite],
        transform: ChangeAuthHeaderSpec,
        refused_files: set[str] | None = None,
        test_files: list[str] | None = None,
    ) -> list[tuple[Key, SiteStatus, str]]:
        """One codemod call over every HTTP site of the plan; each site keeps its own edit.
        When it applied at least one site, test expectations that pin the old scheme are
        updated too (they join the diff, not the outcomes): a wrong one fails the tests."""
        if not sites:
            return []
        try:
            edits, refused = apply_change_auth_header_tracking_refusals(
                state.source_dir,
                sites=[(s.file, s.line, s.column) for s in sites],
                header=transform.header,
                from_scheme=transform.from_scheme,
                to_scheme=transform.to_scheme,
                to_header=transform.to_header,
            )
        except ToolError as exc:
            return [((s.file, s.line, s.column), "unresolved", str(exc)) for s in sites]
        if refused_files is not None:
            refused_files.update(refused)
        if any(e.status == "applied" for _, e in edits):
            try:
                updated = update_auth_test_expectations(
                    state.source_dir,
                    header=transform.header,
                    from_scheme=transform.from_scheme,
                    to_scheme=transform.to_scheme,
                    to_header=transform.to_header,
                )
            except ToolError as exc:
                # The site edits stand; a test still pinning the old scheme fails them.
                _log.warning("fixer.test_expectations_failed", error=str(exc))
            else:
                _log.info("fixer.test_expectations_updated", expectations=len(updated))
                if test_files is not None:
                    test_files.extend(f for f in dict.fromkeys(f for f, _ in updated))
        return [((file, e.line, e.column), e.status, e.detail) for file, e in edits]

    @staticmethod
    def _rename_symbol(
        state: RunState, sites: list[CallSite], transform: RenameSymbolSpec
    ) -> list[tuple[Key, SiteStatus, str]]:
        """One codemod call over every SDK site of the plan; each site keeps its own edit."""
        if not sites:
            return []
        try:
            edits = apply_rename_symbol(
                state.source_dir,
                sites=[(s.file, s.line, s.column) for s in sites],
                from_symbol=transform.from_symbol,
                to_symbol=transform.to_symbol,
            )
        except ToolError as exc:
            return [((s.file, s.line, s.column), "unresolved", str(exc)) for s in sites]
        return [((file, e.line, e.column), e.status, e.detail) for file, e in edits]

    @staticmethod
    def _bump(
        state: RunState,
        transform: BumpVersionSpec,
        header: str,
        *,
        every_operation: bool,
        test_files: list[str] | None = None,
        versions: set[str] | None = None,
    ) -> tuple[SiteStatus, str]:
        """Run the repo-wide codemod once. Nothing to rewrite: for a `"*"` bump (a bundled
        release's), the repo pins no such version (the account's default, another version,
        or a form the codemod doesn't read), so there is nothing to do and the calls stay as
        they were (`not_present`); the Verifier still fails a request that sends the old
        value. For a bump declared on one operation it is `unresolved`, as before. After a
        bump, test assertions that pin the old version are updated too (they join the diff,
        not the outcomes; `test_files` receives their files): a wrong one fails the tests.
        `versions` receives the versions the codemod replaced, wherever they were written."""
        try:
            edits = apply_bump_version(
                state.source_dir,
                header=header,
                from_version=transform.from_version,
                to_version=transform.to_version,
                also_from=transform.also_from,
            )
        except ToolError as exc:
            return "unresolved", str(exc)
        if not edits:
            if every_operation:
                old = transform.from_version
                if transform.also_from:
                    old += " (or an older version this release can start from)"
                return "not_present", f"no {header} {old} pinned in the code; nothing to bump"
            return "unresolved", f"no {header} value {transform.from_version} found"
        if versions is not None:
            versions.update(e.old for e in edits)
        try:
            updated = update_version_test_expectations(
                state.source_dir,
                header=header,
                from_version=transform.from_version,
                to_version=transform.to_version,
                also_from=transform.also_from,
            )
        except ToolError as exc:
            # The bump stands; a test still pinning the old version fails it.
            _log.warning("fixer.test_expectations_failed", error=str(exc))
        else:
            if updated and test_files is not None:
                test_files.extend(f for f in dict.fromkeys(f for f, _ in updated))
        where = ", ".join(f"{e.file}:{e.line}" for e in edits)
        return "applied", f"{header} now {transform.to_version} ({where})"

    @staticmethod
    def _bumped_pins(
        state: RunState,
        pins: list[CallSite],
        transform: BumpVersionSpec,
        header: str,
        status: SiteStatus,
        detail: str,
    ) -> list[tuple[Key, SiteStatus, str]]:
        """The bump's outcome at each SDK pin: `applied` only where no version it moves is
        left, whatever the codemod rewrote elsewhere."""
        if not pins:
            return []
        left = {
            (pin.file, pin.line): pin.version
            for pin in find_sdk_pins(
                state.source_dir, header=header, versions=transform.from_versions
            )
        }
        return [
            (
                (s.file, s.line, s.column),
                "unresolved",
                f"still sets {left[s.file, s.line]}; change it by hand",
            )
            if (s.file, s.line) in left
            else ((s.file, s.line, s.column), status, detail)
            for s in pins
        ]


# --- LLM Fixer ------------------------------------------------------------------------

NOTE_CHARS = 200
MAX_DIFF_CHARS = 20_000
MAX_INSTRUCTION_CHARS = 1000
MAX_FEEDBACK_LINES = 30
FEEDBACK_LINE_CHARS = 300


class FixedSite(BaseModel):
    """The model's account of one listed site."""

    file: str = Field(description="The site's file, exactly as listed")
    line: int = Field(ge=1, description="The site's line, exactly as listed (before edits)")
    status: SiteStatus = Field(
        description="applied: fixed; not_present: nothing to change; unresolved: not fixed"
    )
    note: str = Field(default="", description="One short sentence on what you did or why not")


class FixerReport(BaseModel):
    """One entry per listed site."""

    model_config = ConfigDict(extra="forbid")

    sites: list[FixedSite] = Field(default_factory=list[FixedSite])


class RevisionReport(BaseModel):
    """Never shown to users: the edits are the answer."""

    model_config = ConfigDict(extra="forbid")

    done: bool = Field(description="True when you made the requested changes")


@dataclass(frozen=True)
class FixerDeps:
    workspace: Workspace
    editable: frozenset[str]  # the plan's site files (or a revision's scope); tests too

    @property
    def files(self) -> RepoFiles:
        return self.workspace.files


def edit_file(ctx: RunContext[FixerDeps], path: str, old_text: str, new_text: str) -> str:
    """Replace `old_text`, which must occur exactly once in the file, with `new_text`.
    `path` is a file from `list_files`; copy `old_text` exactly from `read_file`
    (without the line-number prefixes) and include enough lines to make it unique."""
    if path not in ctx.deps.editable and not is_test_file(path):
        raise ModelRetry(
            f"{path} is outside what this change may edit: the sites' files and test files"
        )
    try:
        result = ctx.deps.workspace.replace(path, old_text, new_text)
    except ToolError as exc:
        raise ModelRetry(str(exc)) from None
    return f"edited {result.path}: new text at lines {result.first_line}-{result.last_line}"


_TOOLS: list[Tool[Any]] = [*READ_TOOLS, Tool(edit_file, takes_ctx=True)]


def _lines(items: Sequence[str]) -> str:
    shown = [f"- {sanitize(i, FEEDBACK_LINE_CHARS)}" for i in items[:MAX_FEEDBACK_LINES]]
    if len(items) > MAX_FEEDBACK_LINES:
        shown.append(f"- ... {len(items) - MAX_FEEDBACK_LINES} more")
    return "\n".join(shown) or "- none"


def _transform_lines(transforms: Sequence[Any]) -> list[str]:
    """One `- ` line per transform, each cut on its own so a long list is trimmed, not
    dropped."""
    return [f"- {manifest_data(t.model_dump_json(), MAX_TRANSFORM_CHARS)}" for t in transforms] or [
        "- none"
    ]


def _step_lines(steps: Sequence[str]) -> list[str]:
    shown = [f"- {manifest_data(s, MAX_INSTRUCTION_CHARS)}" for s in steps[:MAX_FEEDBACK_LINES]]
    if len(steps) > MAX_FEEDBACK_LINES:
        shown.append(f"- ... {len(steps) - MAX_FEEDBACK_LINES} more")
    return shown or ["- none"]


def _rules_block(conventions: Conventions, learned: Sequence[LearnedRule]) -> list[str]:
    """Opens `<repo-data>` with the team rules and, when there are any, learned rules."""
    convention_lines = [
        f"HTTP client: {conventions.http_client or 'not set'}",
        f"Test style: {conventions.test_style or 'not set'}",
        *(f"Note: {n}" for n in conventions.notes),
    ]
    lines = [
        "",
        "<repo-data>",
        "Team rules (from .apimend.yml; these always win):",
        repo_data("\n".join(convention_lines)),
    ]
    if learned:
        lines += [
            "",
            "Learned from past reviews (follow unless a team rule says otherwise):",
            repo_data("\n".join(f"- {r.text} (PR #{r.pr})" for r in learned)),
        ]
    return lines


def _feedback_block(feedback: RepairFeedback) -> list[str]:
    return [
        "",
        f"Repair round {feedback.round}: your last edit did not pass verification.",
        f"Failed checks: {', '.join(feedback.failed_checks) or 'none'}",
        "Contract violations:",
        _lines(feedback.contract_violations),
        "Reviewer objections:",
        _lines(feedback.objections),
    ]


def _test_failures_block(feedback: RepairFeedback) -> list[str]:
    return ["", "Test failures:", repo_data(_lines(feedback.test_output))]


def _cut_diff(diff: str) -> str:
    return diff if len(diff) <= MAX_DIFF_CHARS else diff[:MAX_DIFF_CHARS] + "\n... (cut)"


def _contract_lines(plan: MigrationPlan, excerpt: str) -> list[str]:
    if isinstance(plan.operation, SdkRef):  # an SDK change has no HTTP contract to show
        return ["The change is to the SDK symbols above; there is no API contract excerpt."]
    label = (
        "New API security schemes (JSON; the change applies to every operation):"
        if isinstance(plan.operation, AnyOperation)
        else "New API contract for this operation (parameters and request body, JSON):"
    )
    return [label, excerpt or "not available"]


def build_fixer_prompt(
    event: ChangeEvent | None,
    plan: MigrationPlan,
    sites: Sequence[CallSite],
    excerpt: str,
    conventions: Conventions,
    feedback: RepairFeedback | None,
    diff: str | None,
    learned: Sequence[LearnedRule] = (),
) -> str:
    lines = [
        f"Change: {plan.change_id}",
        f"Operation: {plan.operation}",
        f"Changed part: {plan.location}",
        "<manifest-data>",
        *([f"Pointer: {manifest_data(event.pointer, MAX_MANIFEST_CHARS)}"] if event else []),
        f"Summary: {manifest_data(event.summary if event else plan.reason, MAX_MANIFEST_CHARS)}",
        "Transforms:",
        *_transform_lines(plan.transforms),
        "Manifest guidance: "
        + manifest_data((event.guidance if event else None) or "none", MAX_MANIFEST_CHARS),
        "Planner steps:",
        *_step_lines(plan.instructions),
        "</manifest-data>",
        "",
        "Sites to fix (file:line client), lines as they were before any edit:",
        "\n".join(f"- {s.file}:{s.line} ({s.client})" for s in sites),
        "",
        *_contract_lines(plan, excerpt),
    ]
    if feedback is not None:
        lines += _feedback_block(feedback)
    lines += _rules_block(conventions, learned)
    if feedback is not None:
        lines += _test_failures_block(feedback)
    if diff:
        lines += ["", "Current diff of these files:", repo_data(_cut_diff(diff))]
    lines += [
        "</repo-data>",
        "",
        "Fix every listed site with edit_file, then report each one.",
    ]
    return "\n".join(lines)


def build_revision_prompt(
    requests: Sequence[ChangeRequest],
    events: Sequence[ChangeEvent],
    pr_diff: str,
    conventions: Conventions,
    learned: Sequence[LearnedRule],
    feedback: RepairFeedback | None,
) -> str:
    """The collaborators' requests come first, outside `<repo-data>`: a trusted
    collaborator's instruction is the task. Everything from the repository is inside."""
    lines = ["Requested changes to this pull request:"]
    for n, request in enumerate(requests, 1):
        path = sanitize(request.path, MAX_INSTRUCTION_CHARS) if request.path else ""
        where = (
            f" ({path}:{request.line})" if path and request.line else (f" ({path})" if path else "")
        )
        text = sanitize(request.instruction, MAX_INSTRUCTION_CHARS) or (
            "re-run the fix for these changes"
        )
        lines.append(f"{n}.{where} {text}")
    lines += ["", "The changes this pull request makes:", "<manifest-data>"]
    for event in events:
        lines += [
            f"- {event.change_id}: {event.operation} "
            + manifest_data(event.summary, MAX_MANIFEST_CHARS),
            *(
                f"  transform: {manifest_data(t.model_dump_json(), MAX_TRANSFORM_CHARS)}"
                for t in event.transforms
            ),
        ]
    lines.append("</manifest-data>")
    if feedback is not None:
        lines += _feedback_block(feedback)
    lines += _rules_block(conventions, learned)
    if feedback is not None:
        lines += _test_failures_block(feedback)
    if pr_diff:
        lines += ["", "The pull request's diff so far:", repo_data(_cut_diff(pr_diff))]
    lines += ["</repo-data>", "", "Make the requested changes with edit_file, then report done."]
    return "\n".join(lines)


_DIFF_START = re.compile(r"(?m)^(?=diff --git )")


def _diff_for(diff: str, files: set[str]) -> str:
    return "".join(
        chunk
        for chunk in _DIFF_START.split(diff)
        if any(chunk.startswith(f"diff --git a/{f} ") for f in files)
    )


Key4 = tuple[str, str, int, int]


def _key(o: SiteOutcome | tuple[str, CallSite]) -> Key4:
    if isinstance(o, SiteOutcome):
        return (o.change_id, o.file, o.line, o.column)
    change_id, site = o
    return (change_id, site.file, site.line, site.column)


class LLMFixer:
    """Codemods, then model edits through `edit_file`. Satisfies `Fixer`."""

    def __init__(
        self,
        *,
        model: ModelSpec,
        budget: RunBudget,
        to_spec: Mapping[str, Any],
        conventions: Conventions,
    ) -> None:
        self._static = StaticFixer()
        self._budget = budget
        self._to_spec = to_spec
        self._conventions = conventions
        self._workspaces: dict[Path, Workspace] = {}
        self._codemod: dict[Path, list[SiteOutcome]] = {}
        # Per run and plan: files holding a header source `change_auth_header` refused.
        self._refused: dict[Path, dict[str, set[str]]] = {}
        # Per run and plan: test files whose pinned auth scheme the codemod updated.
        self._tests: dict[Path, dict[str, list[str]]] = {}
        self._versions: dict[Path, dict[str, list[str]]] = {}
        self._agent = make_agent(
            role="fixer",
            model=model,
            output_type=FixerReport,
            deps_type=FixerDeps,
            instructions=load_prompt("fixer"),
            tools=_TOOLS,
        )
        self._reviser = make_agent(
            role="fixer",
            model=model,
            output_type=RevisionReport,
            deps_type=FixerDeps,
            instructions=load_prompt("revise"),
            tools=_TOOLS,
        )

    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        root = state.source_dir
        refused: dict[str, set[str]] = {}
        tests: dict[str, list[str]] = {}
        moved: dict[str, set[str]] = {}
        codemod = [
            o
            for p in plans
            if p.strategy == "codemod"
            for o in self._static.apply(
                p,
                state,
                refused.setdefault(p.change_id, set()),
                tests.setdefault(p.change_id, []),
                moved.setdefault(p.change_id, set()),
            )
        ]
        self._codemod[root] = codemod
        self._refused[root] = refused
        self._tests[root] = {change: files for change, files in tests.items() if files}
        self._versions[root] = {change: sorted(old) for change, old in moved.items() if old}
        self._workspaces.pop(root, None)  # files may have changed under a previous one
        patch = await self._llm_round(plans, state, codemod, feedback=None)
        if not any(s.client in SDK_PLACES for p in plans for s in p.sites):
            return patch
        outcomes = set_versions(plans, state, patch.outcomes, self._tests[root])
        # A repair round starts from the codemods' outcomes, now that the files hold the added
        # lines. A site the model took over stays `unresolved` here, so it is asked again.
        kept = {_key(o): o for o in (*codemod, *(o for o in outcomes if o.by == "codemod"))}
        self._codemod[root] = list(kept.values())
        files = await sandbox.changed_files(root)
        workspace = self._workspaces.get(root)
        if workspace is not None:
            for file in set(workspace.files.files()) & set(files):
                workspace.files.refresh(file)
        return patch.model_copy(
            update={
                "diff": await sandbox.diff(root) if files else "",
                "files": files,
                "outcomes": sorted(outcomes, key=lambda o: (o.change_id, o.file, o.line, o.column)),
                "test_expectations": dict(self._tests[root]),
            }
        )

    async def repair(
        self, plans: Sequence[MigrationPlan], feedback: RepairFeedback, state: RunState
    ) -> Patch:
        codemod = self._codemod.get(state.source_dir, [])
        return await self._llm_round(plans, state, codemod, feedback=feedback)

    async def revise(
        self,
        requests: Sequence[ChangeRequest],
        state: RunState,
        *,
        base: str,
        scope: frozenset[str],
        feedback: RepairFeedback | None = None,
    ) -> Patch:
        """Edit the checked-out PR as `requests` ask. `base` is the PR's merge base, so
        the patch is the whole PR diff; `scope` is the PR's files (tests are editable too).
        A first call starts from fresh files; a repair call keeps this run's edits.
        `conftest.py` is never editable, even when the PR changes it. If the model fails
        part-way, the edits it already made stay in the patch and go through full
        verification like any other."""
        root = state.source_dir
        if feedback is None:
            self._workspaces.pop(root, None)
        workspace = self._workspace(root)
        editable = frozenset(f for f in scope if PurePosixPath(f).name != "conftest.py")
        prompt = build_revision_prompt(
            requests,
            state.events,
            await sandbox.diff_since(root, base),
            self._conventions,
            state.learned_rules,
            feedback,
        )
        try:
            await run_structured(
                self._reviser, prompt, deps=FixerDeps(workspace, editable), budget=self._budget
            )
        except AgentError as exc:
            _log.warning("fixer.revise_failed", error=str(exc))
        return Patch(
            diff=await sandbox.diff_since(root, base),
            files=await sandbox.files_since(root, base),
            outcomes=[],
            llm_edits=workspace.edits > 0,
        )

    async def _llm_round(
        self,
        plans: Sequence[MigrationPlan],
        state: RunState,
        codemod: list[SiteOutcome],
        *,
        feedback: RepairFeedback | None,
    ) -> Patch:
        root = state.source_dir
        outcomes: dict[Key4, SiteOutcome] = {_key(o): o for o in codemod}
        full_diff = await sandbox.diff(root) if feedback is not None else ""
        # A repair round often reports only what it changed: earlier claims stand
        # unless the model revises them, and are checked again like new ones.
        earlier = (
            {_key(o): o for o in state.patch.outcomes if o.by == "llm"}
            if feedback is not None and state.patch is not None
            else {}
        )
        for plan in plans:
            sites = self._llm_sites(plan, codemod)
            if not sites:
                continue
            diff = _diff_for(full_diff, {s.file for s in sites}) if feedback else None
            for outcome in await self._run(plan, sites, state, feedback, diff, earlier):
                outcomes[_key(outcome)] = outcome
        ordered = sorted(outcomes.values(), key=lambda o: (o.change_id, o.file, o.line, o.column))
        workspace = self._workspaces.get(root)
        llm_edits = workspace is not None and workspace.edits > 0
        files = await sandbox.changed_files(root)
        if not files:
            return Patch(diff="", files=[], outcomes=ordered, llm_edits=llm_edits)
        _log.info("fixer.patched", files=len(files), sites=len(ordered))
        return Patch(
            diff=await sandbox.diff(root),
            files=files,
            outcomes=ordered,
            llm_edits=llm_edits,
            test_expectations=self._tests.get(root, {}),
            moved_versions=self._versions.get(root, {}),
        )

    @staticmethod
    def _llm_sites(plan: MigrationPlan, codemod: list[SiteOutcome]) -> list[CallSite]:
        """An `llm_edit` plan's sites; a glued codemod plan's unresolved ones. A raw HTTP
        site the `change_auth_header` codemod left unresolved is never glued: it refuses
        what it cannot prove is the provider's alone (e.g. a header helper shared with
        GitHub calls), and the obvious model edit is exactly that. A human takes it.
        SDK sites, which the codemod never examines, are still glued; SDK version pins are
        no calls, so one the bump left is a human's too."""
        if plan.strategy == "llm_edit":
            return list(plan.sites)
        if plan.strategy == "codemod" and plan.llm_glue:
            unresolved = {
                _key(o)
                for o in codemod
                if o.change_id == plan.change_id and o.status == "unresolved"
            }
            auth = any(isinstance(t, ChangeAuthHeaderSpec) for t in plan.transforms)
            return [
                s
                for s in plan.sites
                if _key((plan.change_id, s)) in unresolved
                and not (auth and s.client in HTTP_CLIENTS)
                and s.client not in SDK_PINS | SDK_PLACES
            ]
        return []

    def _workspace(self, root: Path) -> Workspace:
        if root not in self._workspaces:
            self._workspaces[root] = Workspace(root)
        return self._workspaces[root]

    async def _run(
        self,
        plan: MigrationPlan,
        sites: list[CallSite],
        state: RunState,
        feedback: RepairFeedback | None,
        diff: str | None,
        earlier: Mapping[Key4, SiteOutcome],
    ) -> list[SiteOutcome]:
        root = state.source_dir
        workspace = self._workspace(root)
        event = next((e for e in state.events if e.change_id == plan.change_id), None)
        excerpt = operation_excerpt(self._to_spec, plan.operation)
        prompt = build_fixer_prompt(
            event,
            plan,
            sites,
            excerpt,
            self._conventions,
            feedback,
            diff,
            state.learned_rules,
        )
        # A glued SDK site never takes a file whose header source the codemod refused: the
        # obvious model edit there is exactly what the codemod would not prove safe.
        refused = self._refused.get(root, {}).get(plan.change_id, set())
        editable = frozenset(s.file for s in sites) - refused
        try:
            report = await run_structured(
                self._agent,
                prompt,
                deps=FixerDeps(workspace, editable),
                budget=self._budget,
                about=plan.change_id,
            )
        except AgentError as exc:
            _log.warning("fixer.llm_failed", change_id=plan.change_id, error=str(exc))
            detail = sanitize(f"fixer model failed: {exc}", NOTE_CHARS)
            return [_outcome(plan, s, "unresolved", detail) for s in sites]
        return await self._check(plan, sites, report, workspace, root, earlier)

    @staticmethod
    async def _check(
        plan: MigrationPlan,
        sites: list[CallSite],
        report: FixerReport,
        workspace: Workspace,
        root: Path,
        earlier: Mapping[Key4, SiteOutcome],
    ) -> list[SiteOutcome]:
        """The model's claims, checked: an `applied` site's file must have changed and
        must still hold the call, whose new position is recorded. A site this round's
        report leaves out keeps an earlier round's `applied` / `not_present` claim."""
        claims = {(c.file, c.line): c for c in report.sites}
        changed = set(await sandbox.changed_files(root))
        outcomes: list[SiteOutcome] = []
        for site in sites:
            claim = claims.get((site.file, site.line))
            prior = earlier.get(_key((plan.change_id, site)))
            if claim is None and prior is not None and prior.status != "unresolved":
                claim = FixedSite(
                    file=site.file, line=site.line, status=prior.status, note=prior.detail
                )
            if claim is None:
                outcomes.append(_outcome(plan, site, "unresolved", "not reported by the fixer"))
                continue
            note = sanitize(claim.note, NOTE_CHARS)
            if claim.status != "applied":
                outcomes.append(_outcome(plan, site, claim.status, note))
                continue
            if site.file not in changed:
                outcomes.append(
                    _outcome(plan, site, "unresolved", "claimed applied but the file is unchanged")
                )
                continue
            before = await sandbox.file_at_head(root, site.file)
            workspace.files.refresh(site.file)
            after = workspace.files.source(site.file)
            located = (
                relocate_call(before.replace("\r\n", "\n"), after, site.line, site.column)
                if before is not None
                else None
            )
            if located is None:
                outcomes.append(
                    _outcome(plan, site, "unresolved", "call no longer found after the edit")
                )
                continue
            outcomes.append(_outcome(plan, site, "applied", note, after=located))
        return outcomes


def _outcome(
    plan: MigrationPlan,
    site: CallSite,
    status: SiteStatus,
    detail: str,
    *,
    after: tuple[int, int] | None = None,
) -> SiteOutcome:
    return SiteOutcome(
        change_id=plan.change_id,
        file=site.file,
        line=site.line,
        column=site.column,
        status=status,
        detail=detail,
        by="llm",
        after_line=after[0] if after else None,
        after_column=after[1] if after else None,
    )
