"""Fixer: edits the workspace to apply a plan.

`StaticFixer` applies `codemod` plans with the deterministic transforms in
`apimend.tools.transforms`; other strategies are left for later slices. A site the
transform can't prove safe is reported `unresolved` and left untouched.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from apimend.errors import ToolError
from apimend.log import get_logger
from apimend.models import CallSite, MigrationPlan, Patch, RunState, SiteOutcome
from apimend.tools import sandbox
from apimend.tools.transforms import apply_rename_field

_log = get_logger("apimend.agents.fixer")


class StaticFixer:
    async def fix(self, plans: Sequence[MigrationPlan], state: RunState) -> Patch:
        root = state.source_dir
        outcomes: list[SiteOutcome] = []
        for plan in plans:
            if plan.strategy == "codemod":
                outcomes.extend(self._apply(plan, state))
        files = await sandbox.changed_files(root)
        if not files:
            return Patch(diff="", files=[], outcomes=outcomes)
        _log.info("fixer.patched", files=len(files), sites=len(outcomes))
        return Patch(diff=await sandbox.diff(root), files=files, outcomes=outcomes)

    def _apply(self, plan: MigrationPlan, state: RunState) -> list[SiteOutcome]:
        by_file: dict[str, list[CallSite]] = defaultdict(list)
        for site in plan.sites:
            by_file[site.file].append(site)
        outcomes: list[SiteOutcome] = []
        for file, sites in sorted(by_file.items()):
            for transform in plan.transforms:
                try:
                    edits = apply_rename_field(
                        state.source_dir,
                        file,
                        sites=[(s.line, s.column) for s in sites],
                        location=plan.location,
                        from_pointer=transform.from_pointer,
                        to_pointer=transform.to_pointer,
                    )
                except ToolError as exc:
                    outcomes.extend(
                        SiteOutcome(
                            change_id=plan.change_id,
                            file=file,
                            line=s.line,
                            column=s.column,
                            status="unresolved",
                            detail=str(exc),
                        )
                        for s in sites
                    )
                    continue
                outcomes.extend(
                    SiteOutcome(
                        change_id=plan.change_id,
                        file=file,
                        line=e.line,
                        column=e.column,
                        status=e.status,
                        detail=e.detail,
                    )
                    for e in edits
                )
        return outcomes
