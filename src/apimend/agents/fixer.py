"""Fixer: edits the workspace to apply a plan.

`StaticFixer` applies `codemod` plans with the deterministic transforms
(`rename_field`, `replace_operation`, header `bump_version`); other strategies are
left to the LLM Fixer. A site no transform can prove safe is reported `unresolved`
and left untouched.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence

from apimend.errors import ToolError
from apimend.log import get_logger
from apimend.models import (
    BumpVersionSpec,
    CallSite,
    MigrationPlan,
    Patch,
    RenameFieldSpec,
    ReplaceOperationSpec,
    RunState,
    SiteOutcome,
    SiteStatus,
)
from apimend.tools import sandbox
from apimend.tools.code_search import HTTP_CLIENTS
from apimend.tools.operation_transforms import apply_bump_version, apply_replace_operation
from apimend.tools.transforms import SiteEdit, apply_rename_field

_log = get_logger("apimend.agents.fixer")

# When several transforms touch one site, the least certain result wins.
_PRECEDENCE: dict[SiteStatus, int] = {"unresolved": 2, "applied": 1, "not_present": 0}
Key = tuple[str, int, int]


class StaticFixer:
    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        root = state.source_dir
        outcomes: list[SiteOutcome] = []
        for plan in plans:
            if plan.strategy == "codemod":
                outcomes.extend(self.apply(plan, state))
        files = await sandbox.changed_files(root)
        if not files:
            return Patch(diff="", files=[], outcomes=outcomes)
        _log.info("fixer.patched", files=len(files), sites=len(outcomes))
        return Patch(diff=await sandbox.diff(root), files=files, outcomes=outcomes)

    def apply(self, plan: MigrationPlan, state: RunState) -> list[SiteOutcome]:
        """Apply every transform of one plan; one outcome per site."""
        results: dict[Key, tuple[SiteStatus, str]] = {}

        def record(key: Key, status: SiteStatus, detail: str) -> None:
            previous = results.get(key)
            if previous is None or _PRECEDENCE[status] > _PRECEDENCE[previous[0]]:
                results[key] = (status, detail)

        by_file: dict[str, list[CallSite]] = defaultdict(list)
        for site in plan.sites:
            if site.client in HTTP_CLIENTS:
                by_file[site.file].append(site)
            else:
                # SDK calls send their arguments as the payload: the transforms only
                # understand raw HTTP calls, so these need a human or the LLM Fixer.
                record(
                    (site.file, site.line, site.column),
                    "unresolved",
                    f"`{site.client}` is not a raw HTTP call; rewrite it by hand",
                )
        http_sites = [s for sites in by_file.values() for s in sites]
        for transform in plan.transforms:
            if isinstance(transform, RenameFieldSpec | ReplaceOperationSpec):
                for file, sites in sorted(by_file.items()):
                    for key, status, detail in self._per_file(plan, state, file, sites, transform):
                        record(key, status, detail)
            elif isinstance(transform, BumpVersionSpec) and transform.header is not None:
                status, detail = self._bump(state, transform, transform.header)
                for site in http_sites:
                    record((site.file, site.line, site.column), status, detail)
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
    def _per_file(
        plan: MigrationPlan,
        state: RunState,
        file: str,
        sites: list[CallSite],
        transform: RenameFieldSpec | ReplaceOperationSpec,
    ) -> list[tuple[Key, SiteStatus, str]]:
        positions = [(s.line, s.column) for s in sites]
        apply: Callable[[], list[SiteEdit]]
        if isinstance(transform, RenameFieldSpec):

            def apply() -> list[SiteEdit]:
                return apply_rename_field(
                    state.source_dir,
                    file,
                    sites=positions,
                    location=plan.location,
                    from_pointer=transform.from_pointer,
                    to_pointer=transform.to_pointer,
                )

        else:

            def apply() -> list[SiteEdit]:
                return apply_replace_operation(
                    state.source_dir,
                    file,
                    sites=positions,
                    from_operation=transform.from_operation,
                    to_operation=transform.to_operation,
                )

        try:
            edits = apply()
        except ToolError as exc:
            return [((file, s.line, s.column), "unresolved", str(exc)) for s in sites]
        return [((file, e.line, e.column), e.status, e.detail) for e in edits]

    @staticmethod
    def _bump(state: RunState, transform: BumpVersionSpec, header: str) -> tuple[SiteStatus, str]:
        try:
            edits = apply_bump_version(
                state.source_dir,
                header=header,
                from_version=transform.from_version,
                to_version=transform.to_version,
            )
        except ToolError as exc:
            return "unresolved", str(exc)
        if not edits:
            return "unresolved", f"no {header} value {transform.from_version} found"
        where = ", ".join(f"{file}:{line}" for file, line in edits)
        return "applied", f"{header} now {transform.to_version} ({where})"
