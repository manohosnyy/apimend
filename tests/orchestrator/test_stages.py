"""Which stage implementations a run uses, from the config and the CLI flags."""

from __future__ import annotations

import sys
from pathlib import Path

from pydantic_ai.models.test import TestModel

from apimend.agents.analyst import LLMAnalyst, StaticAnalyst
from apimend.agents.fixer import LLMFixer, StaticFixer
from apimend.agents.liaison import OutcomeLearner
from apimend.agents.planner import LLMPlanner, StaticPlanner
from apimend.agents.responder import CommentClassifier
from apimend.agents.verifier import CriticVerifier, LLMCritic
from apimend.config import ApimendConfig
from apimend.orchestrator.stages import Stages, build_stages
from apimend.tools.openapi_spec import load_spec, load_spec_document

ROOT = Path(__file__).resolve().parents[2]
OLD = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"


def _build(config: ApimendConfig | None = None, **kwargs: object) -> Stages:
    return build_stages(
        config or ApimendConfig(),
        from_spec=load_spec(OLD),
        to_spec=load_spec_document(NEW),
        python=Path(sys.executable),
        test_env=None,
        **kwargs,  # type: ignore[arg-type]
    )


def test_build_stages_without_models_is_fully_static() -> None:
    stages = _build()

    assert isinstance(stages.analyst, StaticAnalyst)
    assert isinstance(stages.planner, StaticPlanner)
    assert isinstance(stages.fixer, StaticFixer)
    assert isinstance(stages.verifier, CriticVerifier)
    assert stages.verifier.critic is None
    assert (stages.budget, stages.max_repair_rounds) == (None, 0)


def test_build_stages_with_default_model_builds_llm_roles() -> None:
    stages = _build(models={"default": TestModel()})

    assert isinstance(stages.analyst, LLMAnalyst)
    assert isinstance(stages.planner, LLMPlanner)
    assert isinstance(stages.fixer, LLMFixer)
    assert isinstance(stages.verifier, CriticVerifier)
    assert isinstance(stages.verifier.critic, LLMCritic)
    assert stages.budget is not None
    assert stages.max_repair_rounds == 3


def test_fixer_without_critic_model_has_no_critic() -> None:
    stages = _build(models={"fixer": TestModel()})

    assert isinstance(stages.fixer, LLMFixer)
    assert isinstance(stages.verifier, CriticVerifier)
    assert stages.verifier.critic is None


def test_use_llm_false_ignores_models() -> None:
    config = ApimendConfig.model_validate({"models": {"default": "openai:gpt-5"}})

    stages = _build(config, use_llm=False)

    assert isinstance(stages.fixer, StaticFixer)
    assert stages.budget is None


def test_static_analysis_keeps_the_other_models() -> None:
    stages = _build(models={"default": TestModel()}, analysis="static")

    assert isinstance(stages.analyst, StaticAnalyst)
    assert isinstance(stages.planner, LLMPlanner)
    assert isinstance(stages.fixer, LLMFixer)
    assert isinstance(stages.verifier, CriticVerifier)
    assert isinstance(stages.verifier.critic, LLMCritic)
    assert stages.budget is not None


def test_static_analysis_needs_no_budget_for_an_analyst_model() -> None:
    models = {"analyst": TestModel()}

    assert _build(models=models).budget is not None
    assert _build(models=models, analysis="static").budget is None


def test_budget_comes_from_max_cost_then_config() -> None:
    config = ApimendConfig.model_validate({"budget": {"max_llm_cost_per_run": 0.5}})

    from_config = _build(config, models={"default": TestModel()})
    explicit = _build(config, models={"default": TestModel()}, max_cost=0.1)

    assert from_config.budget is not None
    assert explicit.budget is not None
    assert (float(from_config.budget.remaining()), float(explicit.budget.remaining())) == (0.5, 0.1)


def test_the_time_limit_comes_from_the_config() -> None:
    config = ApimendConfig.model_validate({"budget": {"max_llm_minutes_per_run": 5}})

    default = _build(models={"default": TestModel()})
    chosen = _build(config, models={"default": TestModel()}, max_cost=0.1)

    assert default.budget is not None
    assert chosen.budget is not None
    assert (default.budget.seconds_left(), chosen.budget.seconds_left()) == (1800, 300)


def test_stages_build_outcome_learner_only_with_a_liaison_model_and_learning_on() -> None:
    liaison_only = _build(models={"liaison": TestModel()})
    assert isinstance(liaison_only.outcome_learner, OutcomeLearner)
    assert liaison_only.budget is not None
    assert isinstance(liaison_only.fixer, StaticFixer)

    off = ApimendConfig.model_validate({"conventions": {"learn": False}})
    assert _build(off, models={"liaison": TestModel()}).outcome_learner is None
    assert _build(models={"fixer": TestModel()}).outcome_learner is None
    assert _build().outcome_learner is None


def test_stages_build_classifier_only_with_a_liaison_model() -> None:
    assert isinstance(_build(models={"liaison": TestModel()}).classifier, CommentClassifier)
    off = ApimendConfig.model_validate({"conventions": {"learn": False}})
    assert isinstance(_build(off, models={"liaison": TestModel()}).classifier, CommentClassifier)
    assert _build(models={"fixer": TestModel()}).classifier is None
    assert _build().classifier is None
