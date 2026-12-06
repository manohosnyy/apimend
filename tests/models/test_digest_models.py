from __future__ import annotations

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from apimend.models import (
    Action,
    DigestEntry,
    DigestIssue,
    DigestState,
    RepoMemory,
)
from apimend.models.memory import (
    DIGEST_SITE_LIMIT,
    DIGEST_TEXT_LIMIT,
    MAX_DIGEST_ENTRIES,
    MAX_DIGEST_SITES,
)


def _entry(**over: Any) -> DigestEntry:
    data: dict[str, Any] = {
        "change_id": "stripe/2026-01/new-thing",
        "provider": "stripe",
        "release": "2026-01",
        "published": "2026-01-15",
        "change_digest": "abc123",
        "summary": "A new thing",
        "benefit": "Fewer calls",
        "suggest_when": "You call the old endpoint",
        "sites": ["app/pay.py:12"],
        "first_seen_run": "run-1",
    }
    data.update(over)
    return DigestEntry(**data)


def test_action_order_includes_digest_between_report_and_issue() -> None:
    assert get_args(Action) == ("skip", "report", "digest", "issue", "draft_pr", "pr")


def test_policy_action_order_matches_action() -> None:
    from apimend.orchestrator.policy import ACTION_ORDER

    assert get_args(Action) == ACTION_ORDER


@pytest.mark.parametrize("field", ["summary", "benefit", "suggest_when"])
def test_digest_entry_rejects_long_or_multiline_text(field: str) -> None:
    assert _entry(**{field: "x" * DIGEST_TEXT_LIMIT}).model_dump()[field]
    with pytest.raises(ValidationError, match="longer than"):
        _entry(**{field: "x" * (DIGEST_TEXT_LIMIT + 1)})
    with pytest.raises(ValidationError, match="single line"):
        _entry(**{field: "a\nb"})
    with pytest.raises(ValidationError, match="single line"):
        _entry(**{field: "a\rb"})


def test_digest_entry_caps_sites() -> None:
    assert _entry(sites=["a.py:1"] * MAX_DIGEST_SITES)
    with pytest.raises(ValidationError):
        _entry(sites=["a.py:1"] * (MAX_DIGEST_SITES + 1))
    with pytest.raises(ValidationError, match="longer than"):
        _entry(sites=["x" * (DIGEST_SITE_LIMIT + 1)])
    with pytest.raises(ValidationError, match="single line"):
        _entry(sites=["a.py:1\nb"])


def test_digest_state_caps_entries_at_50() -> None:
    assert MAX_DIGEST_ENTRIES == 50
    assert DigestState(entries=[_entry()] * 50)
    with pytest.raises(ValidationError):
        DigestState(entries=[_entry()] * 51)


def test_digest_state_defaults() -> None:
    state = DigestState(entries=[])
    assert state.number is None
    assert state.state == "open"


def test_repo_memory_without_digest_still_parses() -> None:
    memory = RepoMemory.model_validate_json('{"version": 1, "items": {}}')
    assert memory.digest is None


def test_repo_memory_round_trips_digest() -> None:
    digest = DigestState(number=7, state="closed", entries=[_entry(adopted_in=3)])
    memory = RepoMemory(digest=digest)
    assert RepoMemory.model_validate_json(memory.model_dump_json()) == memory


def test_digest_issue_holds_state() -> None:
    issue = DigestIssue(
        number=7,
        state="open",
        url="https://example.test/7",
        body="b",
        digest=DigestState(entries=[]),
    )
    assert issue.digest == DigestState(entries=[])
    assert DigestIssue(number=8, state="closed", url="u", body="b", digest=None).digest is None
