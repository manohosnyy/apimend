from __future__ import annotations

import pytest
from pydantic import ValidationError

from apimend.models.review import (
    MAX_INSTRUCTION_CHARS,
    MAX_REQUESTS,
    ChangeRequest,
    ReplyMeta,
    ReviewComment,
)


def test_change_request_needs_a_comment_id() -> None:
    with pytest.raises(ValidationError):
        ChangeRequest(comment_ids=[], instruction="x")
    assert ChangeRequest(comment_ids=[1], instruction="").path is None


def test_instruction_over_1000_chars_is_rejected() -> None:
    assert MAX_INSTRUCTION_CHARS == 1000
    assert MAX_REQUESTS == 10
    ChangeRequest(comment_ids=[1], instruction="a" * 1000)
    with pytest.raises(ValidationError):
        ChangeRequest(comment_ids=[1], instruction="a" * 1001)


def test_reply_meta_round_trips_json() -> None:
    meta = ReplyMeta(run_id="r1", answered=[1, 2])
    assert ReplyMeta.model_validate_json(meta.model_dump_json()) == meta


def test_review_comment_created_at_defaults_empty() -> None:
    c = ReviewComment(id=1, author="a", association="OWNER", kind="comment", body="b")
    assert c.created_at == ""
