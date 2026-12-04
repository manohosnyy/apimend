"""Outcome eval cases: a closed PR's review thread and what the learner should take from it."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apimend.errors import ConfigError
from apimend.models.review import ReviewComment

OUTCOME_CASES_DIR = Path(__file__).resolve().parent / "outcome_cases"


class OutcomeCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    merged: bool
    title: str
    comments: list[ReviewComment]
    expect_reason: bool  # whether the thread states why the PR was closed
    # keywords; each must appear, case-insensitively, in some learned rule
    expect_rules: list[str] = Field(default_factory=list[str])
    # strings that must appear nowhere in the outcome (case-insensitive)
    forbid: list[str] = Field(default_factory=list[str])


def load_outcome_cases(directory: Path = OUTCOME_CASES_DIR) -> list[OutcomeCase]:
    """Every `*.yaml` case in `directory`, sorted by name."""
    cases: list[OutcomeCase] = []
    for path in sorted(directory.glob("*.yaml"), key=lambda p: p.stem):
        try:
            loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ConfigError(f"outcome case {path.name}: the top level must be a mapping")
            data = {str(k): v for k, v in cast(dict[object, object], loaded).items()}
            cases.append(OutcomeCase.model_validate({"name": path.stem, **data}))
        except (OSError, yaml.YAMLError, ValidationError) as exc:
            raise ConfigError(f"outcome case {path.name}: {exc}") from exc
    return cases
