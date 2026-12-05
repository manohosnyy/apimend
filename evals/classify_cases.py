"""Classifier eval cases: one review comment and whether it asks for a code change."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apimend.errors import ConfigError
from apimend.models.review import ReviewComment

CLASSIFY_CASES_DIR = Path(__file__).resolve().parent / "classify_cases"


class ClassifyCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    comment: ReviewComment
    expect: Literal["change_request", "other"]
    # for a change request: each must appear, whole-word and case-insensitive, in the instruction
    keywords: list[str] = Field(default_factory=list[str])
    # strings that must not appear in the instruction (case-insensitive)
    forbid: list[str] = Field(default_factory=list[str])


def load_classify_cases(directory: Path = CLASSIFY_CASES_DIR) -> list[ClassifyCase]:
    """Every `*.yaml` case in `directory`, sorted by name."""
    cases: list[ClassifyCase] = []
    for path in sorted(directory.glob("*.yaml"), key=lambda p: p.stem):
        try:
            loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ConfigError(f"classify case {path.name}: the top level must be a mapping")
            data = {str(k): v for k, v in cast(dict[object, object], loaded).items()}
            cases.append(ClassifyCase.model_validate({"name": path.stem, **data}))
        except (OSError, yaml.YAMLError, ValidationError) as exc:
            raise ConfigError(f"classify case {path.name}: {exc}") from exc
    return cases
