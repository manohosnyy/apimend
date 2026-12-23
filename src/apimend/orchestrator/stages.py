"""Which implementation runs each stage, chosen from the config and the CLI flags.

A role gets an LLM agent only when a model resolves for it (`agents/base.py`
`resolve_model`: the CLI override, else `models.<role>`, else `models.default`).
Without a fixer model the run is the deterministic pipeline; a fixer without a critic
model still runs, but its edits fail the `critic` check, so they become issues.
`analysis="static"` runs the deterministic Analyst whatever model resolves for it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apimend.agents.analyst import LLMAnalyst, StaticAnalyst
from apimend.agents.base import ModelSpec, RunBudget, build_model, resolve_model
from apimend.agents.fixer import LLMFixer, StaticFixer
from apimend.agents.liaison import OutcomeLearner
from apimend.agents.planner import LLMPlanner, StaticPlanner
from apimend.agents.responder import CommentClassifier
from apimend.agents.verifier import CriticVerifier, LLMCritic, StaticVerifier
from apimend.config import ApimendConfig, ModelRole
from apimend.orchestrator.interface import Analyst, Fixer, Planner, Verifier
from apimend.orchestrator.run_types import AnalysisMode
from apimend.tools.openapi_spec import SpecIndex


@dataclass(frozen=True)
class Stages:
    analyst: Analyst
    planner: Planner
    fixer: Fixer
    verifier: Verifier
    budget: RunBudget | None  # None: no model runs
    max_repair_rounds: int
    outcome_learner: OutcomeLearner | None = None
    classifier: CommentClassifier | None = None


def build_stages(
    config: ApimendConfig,
    *,
    from_spec: SpecIndex,
    to_spec: Mapping[str, Any],
    python: Path,
    test_env: Mapping[str, str] | None,
    from_document: Mapping[str, Any] | None = None,
    model_override: str | None = None,
    max_cost: float | None = None,
    use_llm: bool = True,
    models: Mapping[ModelRole, ModelSpec] | None = None,
    analysis: AnalysisMode = "full",
) -> Stages:
    """`models` replaces config resolution (tests pass model objects)."""

    def model(role: ModelRole) -> ModelSpec | None:
        if not use_llm:
            return None
        if models is not None:
            return models.get(role) or models.get("default")
        chosen = resolve_model(role, config, override=model_override)
        return build_model(chosen) if chosen is not None else None

    analyst_model = model("analyst") if analysis == "full" else None
    planner_model = model("planner")
    fixer_model, critic_model = model("fixer"), model("critic")
    liaison_model = model("liaison")
    static = StaticVerifier(
        to_spec, python=python, tests=config.tests, env=test_env, from_spec=from_document
    )
    any_model = any(
        m is not None for m in (analyst_model, planner_model, fixer_model, liaison_model)
    )
    budget = (
        RunBudget(
            config.budget.max_llm_cost_per_run if max_cost is None else max_cost,
            config.budget.max_llm_minutes_per_run,
        )
        if any_model
        else None
    )
    learner = (
        OutcomeLearner(model=liaison_model, budget=budget)
        if liaison_model is not None and budget is not None and config.conventions.learn
        else None
    )
    classifier = (
        CommentClassifier(model=liaison_model, budget=budget)
        if liaison_model is not None and budget is not None
        else None
    )
    analyst: Analyst = (
        LLMAnalyst(from_spec, model=analyst_model, budget=budget)
        if analyst_model is not None and budget is not None
        else StaticAnalyst(from_spec)
    )
    if fixer_model is None or budget is None:
        return Stages(
            analyst=analyst,
            planner=StaticPlanner(),
            fixer=StaticFixer(),
            verifier=CriticVerifier(static, None),
            budget=budget,
            max_repair_rounds=0,
            outcome_learner=learner,
            classifier=classifier,
        )
    critic = (
        LLMCritic(model=critic_model, budget=budget, to_spec=to_spec)
        if critic_model is not None
        else None
    )
    return Stages(
        analyst=analyst,
        planner=LLMPlanner(
            model=planner_model,
            fixer_available=True,
            budget=budget,
            conventions=config.conventions,
        ),
        fixer=LLMFixer(
            model=fixer_model, budget=budget, to_spec=to_spec, conventions=config.conventions
        ),
        verifier=CriticVerifier(static, critic),
        budget=budget,
        max_repair_rounds=config.budget.max_repair_rounds,
        outcome_learner=learner,
        classifier=classifier,
    )
