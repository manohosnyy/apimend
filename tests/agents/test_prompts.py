"""The system prompts tell the model how to treat manifest text."""

from __future__ import annotations

from apimend.agents.base import load_prompt


def test_prompts_explain_manifest_data() -> None:
    for name in ("fixer", "planner", "revise"):
        assert "<manifest-data>" in load_prompt(name)
