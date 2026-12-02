"""Unit tests must never reach a real model (CLAUDE.md, Testing)."""

from __future__ import annotations

from pydantic_ai import models


def test_real_model_requests_are_disabled_for_the_whole_suite() -> None:
    assert models.ALLOW_MODEL_REQUESTS is False
