"""Planner: picks the fix strategy for one change, routed by its `fixability`.

`StaticPlanner` is the deterministic version (manifest spec §3): `auto` changes get a
codemod from the manifest's transforms; `assisted` ones need an LLM edit (S5);
`report_only` ones are never edited.
"""

from __future__ import annotations

from apimend.models import (
    ChangeEvent,
    Fixability,
    FixStrategy,
    ImpactReport,
    MigrationPlan,
    RunState,
)

ROUTES: dict[Fixability, tuple[FixStrategy, str]] = {
    "auto": ("codemod", "auto: deterministic rename_field transform"),
    "assisted": ("llm_edit", "assisted: needs an LLM edit (S5)"),
    "report_only": ("report_only", "report_only: no code fix exists"),
}


class StaticPlanner:
    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan:
        strategy, reason = ROUTES[event.fixability]
        return MigrationPlan(
            change_id=event.change_id,
            strategy=strategy,
            operation=event.operation,
            location=event.location,
            transforms=list(event.transforms),
            sites=list(impact.call_sites),
            reason=reason,
        )
