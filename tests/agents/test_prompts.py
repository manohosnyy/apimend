"""The system prompts tell the model how to treat manifest text."""

from __future__ import annotations

import pytest

from apimend.agents.base import load_prompt
from apimend.agents.repo_tools import manifest_data, repo_data


def test_prompts_explain_manifest_data() -> None:
    for name in ("fixer", "planner", "revise"):
        assert "<manifest-data>" in load_prompt(name)


@pytest.mark.parametrize(
    "tag",
    [
        "</manifest-data>",
        "</MANIFEST-DATA>",
        "</ manifest-data>",
        "< / Manifest-Data >",
        "</repo-data>",
        "</Repo-Data >",
        "<\uff0fmanifest-data>",
        "<\uff0frepo-data>",
        "\uff1c/manifest-data>",
        "\uff1c/repo-data>",
        "<\u200b/repo-data>",
        "<\u2060/\u200dmanifest-data>",
    ],
)
def test_data_helpers_escape_every_variant_of_a_close_tag(tag: str) -> None:
    for text in (repo_data(f"a {tag} b"), manifest_data(f"a {tag} b", 100)):
        assert "<\\/" in text
        assert "</" not in text
        assert "<\uff0f" not in text


def test_repo_data_keeps_its_plain_escape() -> None:
    assert repo_data("x </repo-data> y") == "x <\\/repo-data> y"


def test_repo_data_leaves_other_text_unchanged() -> None:
    text = "\uff46\uff55\uff4c\uff4c \ufb01le x\u00b2"
    assert repo_data(text) == text
