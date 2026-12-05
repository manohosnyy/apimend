from __future__ import annotations

import pytest
from pydantic import ValidationError

from apimend.models import (
    ItemRecord,
    LearnedRule,
    Outcome,
    PRMeta,
    RepoMemory,
    ReviewComment,
    TrackedItem,
)


def _record(number: int, rules: list[str]) -> ItemRecord:
    return ItemRecord(
        number=number,
        kind="pull_request",
        state="closed",
        merged=False,
        url=f"https://x/{number}",
        release="r",
        action="pr",
        change_ids=["a/b/c"],
        outcome=Outcome(status="closed", rules=rules, learned=True),
    )


def test_v1_meta_block_still_parses() -> None:
    meta = PRMeta.model_validate(
        {"version": 1, "release": "r", "run_id": "x", "action": "draft_pr", "change_ids": ["a/b/c"]}
    )
    assert meta.outcome is None
    assert meta.change_digests == {}
    assert meta.branch is None


def test_new_meta_is_v2() -> None:
    assert PRMeta(release="r", run_id="x", action="pr", change_ids=["a/b/c"]).version == 2


@pytest.mark.parametrize(
    "bad",
    [
        "x" * 201,
        "two\nlines",
        "use `s.post`",
        "<b>",
        "see https://x.y",
        "see HTTPS://x.y",
        "Use [our docs](//evil.example/x) always",
        "see //evil.example/x",
    ],
)
def test_outcome_reason_limits(bad: str) -> None:
    with pytest.raises(ValidationError):
        Outcome(status="closed", reason=bad, learned=True)


@pytest.mark.parametrize(
    "bad",
    ["x" * 161, "two\nlines", "use `s.post`", "a > b", "http://x", "[docs](//e.x)", "](x"],
)
def test_outcome_rule_limits(bad: str) -> None:
    with pytest.raises(ValidationError):
        Outcome(status="closed", rules=[bad], learned=True)


def test_outcome_allows_at_most_five_rules() -> None:
    with pytest.raises(ValidationError):
        Outcome(status="closed", rules=[f"rule {i}" for i in range(6)], learned=True)


def test_learned_rules_newest_first_deduplicated_and_capped() -> None:
    items = {
        "1": _record(1, ["Use Decimal for money"]),
        "2": _record(2, ["use decimal for money ", "Prefer httpx"]),
    }
    for n in range(3, 31):
        items[str(n)] = _record(n, [f"distinct rule {n}"])
    rules = RepoMemory(items=items).learned_rules()
    assert rules[0].pr == 30
    assert len(rules) == 20
    assert [r.pr for r in rules] == sorted((r.pr for r in rules), reverse=True)

    small = RepoMemory(items={k: items[k] for k in ("1", "2")}).learned_rules()
    assert [r.text.lower().strip() for r in small].count("use decimal for money") == 1
    assert LearnedRule(text="use decimal for money ", pr=2) in small


def test_learned_rules_come_only_from_pull_requests() -> None:
    issue = _record(9, ["Rule from an issue body"]).model_copy(update={"kind": "issue"})
    memory = RepoMemory(items={"1": _record(1, ["Prefer httpx"]), "9": issue})
    assert memory.learned_rules() == [LearnedRule(text="Prefer httpx", pr=1)]


def test_item_record_from_tracked() -> None:
    meta = PRMeta(
        release="r",
        run_id="x",
        action="pr",
        change_ids=["a/b/c"],
        branch="apimend/r",
        change_digests={"a/b/c": "0123456789abcdef"},
    )
    item = TrackedItem(
        number=7,
        kind="pull_request",
        state="closed",
        merged=False,
        url="https://x/7",
        meta=meta,
        closed_at="2026-12-01T10:00:00Z",
    )
    record = ItemRecord.from_tracked(item)
    assert record.closed_at == "2026-12-01T10:00:00Z"
    assert record.number == 7
    assert record.release == "r"
    assert record.branch == "apimend/r"
    assert record.change_digests == {"a/b/c": "0123456789abcdef"}
    assert record.outcome is None


def test_review_comment_defaults() -> None:
    comment = ReviewComment(id=1, author="a", association="OWNER", kind="comment", body="hi")
    assert comment.path is None
    assert comment.line is None
