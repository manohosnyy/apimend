"""Suite-wide test configuration.

Unit tests never hit the network or a real model: agents are exercised with
PydanticAI's `TestModel` / `FunctionModel`, and any attempt to call a real model
raises instead of silently spending tokens.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from pydantic_ai import models

models.ALLOW_MODEL_REQUESTS = False

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures_dir() -> Path:
    """Root of the checked-in test fixtures (`tests/fixtures/`)."""
    return FIXTURES


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    """structlog config is process-global; no test may inherit another test's setup."""
    yield
    structlog.reset_defaults()
