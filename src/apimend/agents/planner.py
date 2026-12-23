"""Planner: picks the fix strategy for one change and which sites to edit.

`route` is the deterministic table (manifest spec §3): `report_only` changes are never
edited; `auto` changes whose transforms are all deterministic get a codemod; anything
else needs the LLM Fixer, or a human when no fixer model is configured.

`LLMPlanner` asks a model, for `assisted` changes only, which sites a human must take
(business decisions, admin actions, secrets, false positives) and what concrete steps
the Fixer should follow. It can narrow a plan, never widen it: the model is not asked
about changes the table routes elsewhere.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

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
from apimend.errors import AgentError
from apimend.log import get_logger
from apimend.models import (
    DETERMINISTIC_TRANSFORMS,
    WEBHOOK_CODEMODS,
    CallSite,
    ChangeEvent,
    FixStrategy,
    ImpactReport,
    LearnedRule,
    MigrationPlan,
    RunState,
    WebhookRef,
)
from apimend.registry.kinds import is_report_only
from apimend.tools.repo_files import RepoFiles

_log = get_logger("apimend.agents.planner")

MAX_LLM_SITES = 20
MAX_STEPS = 8
STEP_CHARS = 300
_SITE_LINE_CHARS = 200


def route(event: ChangeEvent, *, llm: bool) -> tuple[FixStrategy, str]:
    """The strategy for `event` and why; `llm` says whether a fixer model is configured."""
    if event.fixability == "report_only":
        return "report_only", "report_only: no code fix exists"
    if is_report_only(event):
        return "report_only", f"kind `{event.kind}`: no code fix exists"
    names = {t.transform for t in event.transforms}
    # Only a webhook is routed as one; `"*"` (auth, version bump) takes the operation branch.
    if isinstance(event.operation, WebhookRef):
        # Decision 8: no LLM edits a webhook handler, so only codemods apply.
        if event.fixability == "auto" and names and names <= WEBHOOK_CODEMODS:
            return "codemod", "auto: webhook payload codemod"
        return "escalate", "webhook handlers are fixed by codemods only"
    if event.fixability == "auto" and names and names <= DETERMINISTIC_TRANSFORMS:
        return "codemod", "auto: deterministic transforms"
    if llm:
        return "llm_edit", f"{event.fixability}: the LLM Fixer edits"
    return "escalate", f"{event.fixability}: no fixer model configured"


def _base_plan(event: ChangeEvent, impact: ImpactReport, *, llm: bool) -> MigrationPlan:
    strategy, reason = route(event, llm=llm)
    sites = list(impact.call_sites)
    escalated: list[CallSite] = []
    if strategy == "escalate":
        sites, escalated = [], sites
    elif strategy == "llm_edit" and len(sites) > MAX_LLM_SITES:
        sites, escalated = sites[:MAX_LLM_SITES], sites[MAX_LLM_SITES:]
        reason += f"; {len(escalated)} more: too many sites for one LLM edit"
    return MigrationPlan(
        change_id=event.change_id,
        strategy=strategy,
        operation=event.operation,
        location=event.location,
        transforms=list(event.transforms),
        sites=sites,
        escalated=escalated,
        llm_glue=strategy == "codemod" and llm and not isinstance(event.operation, WebhookRef),
        reason=reason,
    )


class StaticPlanner:
    """The routing table alone, for runs without a fixer model."""

    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan:
        return _base_plan(event, impact, llm=False)


class PlannerDecision(BaseModel):
    """What the Fixer should do with an assisted change."""

    model_config = ConfigDict(extra="forbid")

    strategy: Literal["llm_edit", "escalate"] = Field(
        description="escalate when no site can be fixed from the code alone"
    )
    escalate_sites: list[str] = Field(
        default_factory=list[str], description="`file:line` of each site a human must fix"
    )
    steps: list[str] = Field(
        default_factory=list[str], description="Concrete edit steps, at most 8"
    )
    reason: str = Field(description="One short sentence")

    @field_validator("steps")
    @classmethod
    def _steps(cls, steps: list[str]) -> list[str]:
        return [s for s in (sanitize(step, STEP_CHARS) for step in steps[:MAX_STEPS]) if s]

    @field_validator("reason")
    @classmethod
    def _reason(cls, reason: str) -> str:
        return sanitize(reason, STEP_CHARS)


@dataclass(frozen=True)
class PlannerDeps:
    files: RepoFiles


def _site_lines(files: RepoFiles, sites: list[CallSite]) -> str:
    known = set(files.files())
    out: list[str] = []
    for site in sites:
        code = ""
        if site.file in known and site.line <= files.line_count(site.file):
            code = files.source(site.file).split("\n")[site.line - 1].strip()
        out.append(f"{site.file}:{site.line} {site.client}: {code[:_SITE_LINE_CHARS]}")
    return "\n".join(out)


def build_planner_prompt(
    event: ChangeEvent,
    sites: list[CallSite],
    files: RepoFiles,
    conventions: Conventions,
    learned: Sequence[LearnedRule] = (),
) -> str:
    transforms = [
        f"- {manifest_data(t.model_dump_json(), MAX_TRANSFORM_CHARS)}" for t in event.transforms
    ] or ["- none"]
    convention_lines = [
        f"HTTP client: {conventions.http_client or 'not set'}",
        f"Test style: {conventions.test_style or 'not set'}",
        *(f"Note: {n}" for n in conventions.notes),
    ]
    learned_block = (
        [
            "",
            "Learned from past reviews (follow unless a team rule says otherwise):",
            repo_data("\n".join(f"- {r.text} (PR #{r.pr})" for r in learned)),
        ]
        if learned
        else []
    )
    return "\n".join(
        [
            f"Change: {event.change_id} ({event.fixability})",
            f"Operation: {event.operation}",
            f"Changed part: {event.location}",
            "<manifest-data>",
            f"Pointer: {manifest_data(event.pointer, MAX_MANIFEST_CHARS)}",
            f"Summary: {manifest_data(event.summary, MAX_MANIFEST_CHARS)}",
            "Transforms:",
            *transforms,
            "Manifest guidance: " + manifest_data(event.guidance or "none", MAX_MANIFEST_CHARS),
            "</manifest-data>",
            "",
            "<repo-data>",
            "Team rules (from .apimend.yml; these always win):",
            repo_data("\n".join(convention_lines)),
            *learned_block,
            "",
            "Affected call sites (file:line client: code):",
            repo_data(_site_lines(files, sites)),
            "</repo-data>",
            "",
            "Decide which sites a human must fix and give the Fixer concrete steps.",
        ]
    )


class LLMPlanner:
    """`route`, then (for assisted changes, with a model) a model's narrowing of the
    plan. Satisfies `Planner`."""

    def __init__(
        self,
        *,
        model: ModelSpec | None,
        fixer_available: bool,
        budget: RunBudget,
        conventions: Conventions,
    ) -> None:
        self._fixer = fixer_available
        self._budget = budget
        self._conventions = conventions
        self._files: dict[Path, RepoFiles] = {}
        self._agent = (
            make_agent(
                role="planner",
                model=model,
                output_type=PlannerDecision,
                deps_type=PlannerDeps,
                instructions=load_prompt("planner"),
                tools=READ_TOOLS,
            )
            if model is not None
            else None
        )

    async def plan(
        self, event: ChangeEvent, impact: ImpactReport, state: RunState
    ) -> MigrationPlan:
        plan = _base_plan(event, impact, llm=self._fixer)
        if (
            self._agent is None
            or plan.strategy != "llm_edit"
            or event.fixability != "assisted"
            or not plan.sites
        ):
            return plan
        root = state.source_dir
        files = self._files.setdefault(root, RepoFiles(root))
        prompt = build_planner_prompt(
            event, plan.sites, files, self._conventions, state.learned_rules
        )
        try:
            decision = await run_structured(
                self._agent,
                prompt,
                deps=PlannerDeps(files),
                budget=self._budget,
                about=event.change_id,
            )
        except AgentError as exc:
            _log.warning("planner.llm_failed", change_id=event.change_id, error=str(exc))
            return plan.model_copy(
                update={"reason": f"{plan.reason}; planner model failed; editing every site"}
            )
        return _apply(plan, decision)


def _apply(plan: MigrationPlan, decision: PlannerDecision) -> MigrationPlan:
    if decision.strategy == "escalate":
        named = set(range(len(plan.sites)))
    else:
        wanted = set(decision.escalate_sites)
        named = {i for i, s in enumerate(plan.sites) if f"{s.file}:{s.line}" in wanted}
    keep = [s for i, s in enumerate(plan.sites) if i not in named]
    escalated = [*plan.escalated, *(s for i, s in enumerate(plan.sites) if i in named)]
    reason = f"{plan.reason}; planner: {decision.reason}" if decision.reason else plan.reason
    return plan.model_copy(
        update={
            "strategy": "llm_edit" if keep else "escalate",
            "sites": keep,
            "escalated": escalated,
            "instructions": decision.steps if keep else [],
            "reason": reason,
        }
    )
