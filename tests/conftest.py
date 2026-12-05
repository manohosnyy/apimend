"""Suite-wide test configuration.

Unit tests never hit the network or a real model: agents are exercised with
PydanticAI's `TestModel` / `FunctionModel`, and any attempt to call a real model
raises instead of silently spending tokens.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from pydantic_ai import models

models.ALLOW_MODEL_REQUESTS = False

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REPO = ROOT / "examples" / "sample-repo"
SAMPLE_PYTHON = SAMPLE_REPO / ".venv" / "bin" / "python"


@pytest.fixture
def fixtures_dir() -> Path:
    """Root of the checked-in test fixtures (`tests/fixtures/`)."""
    return FIXTURES


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    """structlog config is process-global; no test may inherit another test's setup."""
    yield
    structlog.reset_defaults()


@pytest.fixture(scope="session")
def sample_python() -> Path:
    """The sample repo's own interpreter (`uv sync --directory examples/sample-repo`).

    Skipped when missing locally; CI sets APIMEND_REQUIRE_SAMPLE_VENV=1 so a missing
    environment fails instead of silently skipping the S2 acceptance tests.
    """
    if not SAMPLE_PYTHON.exists():
        message = f"{SAMPLE_PYTHON} missing: run `uv sync --directory examples/sample-repo`"
        if os.environ.get("APIMEND_REQUIRE_SAMPLE_VENV") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return SAMPLE_PYTHON


async def _git_init(repo: Path) -> None:
    from apimend.tools.sandbox import run_git

    await run_git(["init", "-q", "-b", "main"], cwd=repo)
    await run_git(["add", "-A"], cwd=repo)
    await run_git(
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"],
        cwd=repo,
    )


@pytest.fixture
def sample_git_repo(tmp_path: Path) -> Path:
    """A committed git copy of examples/sample-repo (no venv or caches)."""
    repo = tmp_path / "repo"
    shutil.copytree(
        SAMPLE_REPO,
        repo,
        ignore=shutil.ignore_patterns(".venv", ".pytest_cache", "__pycache__", ".DS_Store"),
    )
    asyncio.run(_git_init(repo))
    return repo
