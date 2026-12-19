"""Fix eval cases: a repo, a release, both specs and the outcome each change should get."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, cast

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from apimend.errors import ConfigError
from evals.cases import ROOT

FIX_CASES_DIR = Path(__file__).resolve().parent / "fix_cases"
SAMPLE_PYTHON = ROOT / "examples/sample-repo/.venv/bin/python"

Expected = Literal["verified", "issue"]


class FixCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    repo: Path
    manifest: Path
    spec: Path
    to_spec: Path
    python: Path = SAMPLE_PYTHON  # interpreter for the repo's tests
    # False when the change can't make an unfixed request violate the new spec (a changed
    # default, an optional header, a new error code). The Verifier's transform check catches
    # the first two; the error case has none, so the Critic alone judges it
    contract_fails_unfixed: bool = True
    # True for an SDK change: the repo already vendors the new SDK, so its own tests fail until
    # the calls are fixed, and the plan has no HTTP contract (the spec pair is a placeholder)
    sdk: bool = False
    # A directory of SDK stand-ins the repo's tests import as if installed: outside the repo, so
    # the stand-in's own requests are no call sites
    sdk_path: Path | None = None
    # change id -> `verified` (a verified, Critic-accepted PR) or `issue`
    expect: dict[str, Expected] = Field(default_factory=dict[str, Expected])

    @property
    def test_env(self) -> dict[str, str]:
        """What the repo's tests need in their environment."""
        return {"PYTHONPATH": str(self.sdk_path)} if self.sdk_path is not None else {}


def load_fix_cases(directory: Path = FIX_CASES_DIR) -> list[FixCase]:
    """Every `*.yaml` case in `directory`, sorted by name; paths resolve from the repo root."""
    cases: list[FixCase] = []
    for path in sorted(directory.glob("*.yaml"), key=lambda p: p.stem):
        try:
            loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ConfigError(f"fix case {path.name}: the top level must be a mapping")
            data = {str(k): v for k, v in cast(dict[object, object], loaded).items()}
            for key in ("repo", "manifest", "spec", "to_spec", "python", "sdk_path"):
                if key in data:
                    data[key] = ROOT / str(data[key])
            cases.append(FixCase.model_validate({"name": path.stem, **data}))
        except (OSError, yaml.YAMLError, ValidationError) as exc:
            raise ConfigError(f"fix case {path.name}: {exc}") from exc
    return cases
