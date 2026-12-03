"""Analyst eval cases: a repo, a manifest, the from-version spec and the expected sites."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apimend.errors import ConfigError

ROOT = Path(__file__).resolve().parents[1]
CASES_DIR = Path(__file__).resolve().parent / "cases"


class EvalCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    repo: Path
    manifest: Path
    spec: Path
    # change id -> expected call sites as "file:line" (the line where the call starts)
    expected: dict[str, list[str]] = Field(default_factory=dict[str, list[str]])


def load_cases(directory: Path = CASES_DIR) -> list[EvalCase]:
    """Every `*.yaml` case in `directory`, sorted by name; paths resolve from the repo root."""
    cases: list[EvalCase] = []
    for path in sorted(directory.glob("*.yaml")):
        try:
            loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ConfigError(f"eval case {path.name}: the top level must be a mapping")
            data = {str(k): v for k, v in cast(dict[object, object], loaded).items()}
            for key in ("repo", "manifest", "spec"):
                if key in data:
                    data[key] = ROOT / str(data[key])
            cases.append(EvalCase.model_validate({"name": path.stem, **data}))
        except (OSError, yaml.YAMLError, ValidationError) as exc:
            raise ConfigError(f"eval case {path.name}: {exc}") from exc
    return cases
