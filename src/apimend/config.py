"""Loads and validates `.apimend.yml` (design doc §8)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apimend.errors import ConfigError
from apimend.models import Autonomy

CONFIG_FILE = ".apimend.yml"

ModelRole = Literal["default", "watcher", "analyst", "planner", "fixer", "critic", "liaison"]
_MODEL = r"^[A-Za-z0-9_-]+:\S+$"
_PROVIDER = r"^[a-z0-9][a-z0-9-]*$"
ModelString = Annotated[str, Field(pattern=_MODEL)]
ProviderId = Annotated[str, Field(pattern=_PROVIDER)]


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Budget(_Strict):
    max_llm_cost_per_run: float = Field(default=2.0, ge=0)
    max_repair_rounds: int = Field(default=3, ge=0)


class Conventions(_Strict):
    http_client: str | None = None
    test_style: str | None = None
    notes: list[str] = Field(default_factory=list[str])
    learn: bool = True


class ApimendConfig(_Strict):
    version: Literal[1] = 1
    providers: list[ProviderId] = Field(default_factory=list[ProviderId])
    autonomy: Autonomy = "draft_pr"
    adoption: Literal["off", "digest", "pr"] = "digest"
    schedule: Literal["hourly", "daily", "weekly", "manual"] = "daily"
    models: dict[ModelRole, ModelString] = Field(default_factory=dict[ModelRole, ModelString])
    budget: Budget = Field(default_factory=Budget)
    conventions: Conventions = Field(default_factory=Conventions)


def _describe(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(p) for p in error["loc"]) or "(top level)"
        parts.append(f"{loc}: {error['msg']}")
    return "; ".join(parts)


def load_config(path: Path) -> ApimendConfig:
    """Parse and validate one config file. Every problem is a `ConfigError`."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: the top level must be a mapping")
    try:
        return ApimendConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path}: {_describe(exc)}") from exc


def find_config(repo: Path, explicit: Path | None = None) -> ApimendConfig:
    """`explicit` if given (it must exist), else `<repo>/.apimend.yml`, else defaults."""
    if explicit is not None:
        return load_config(explicit)
    candidate = repo / CONFIG_FILE
    return load_config(candidate) if candidate.is_file() else ApimendConfig()
