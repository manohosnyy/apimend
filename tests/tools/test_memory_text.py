from __future__ import annotations

import pytest

from apimend.tools.memory_text import REASON_LIMIT, RULE_LIMIT, clean_text


@pytest.mark.parametrize(
    "text",
    [
        "We use our own session wrapper for all HTTP calls",
        "Closed: the team is moving off AcmePay next quarter",
        "Money amounts are Decimal, never float",
        "Never log tokens",
        "Follow risk-management-guidelines for retries",
    ],
)
def test_keeps_plain_sentences(text: str) -> None:
    assert clean_text(text, limit=200) == text


@pytest.mark.parametrize(
    "text",
    [
        "use `app.http.session` instead",
        "```python\nx = 1\n```",
        "call session.post(url, json=body) instead",
        "set key to sk_live_51Habcdefgh",
        "token ghp_ABCDEFGHIJ0123456789abcd",
        "see https://example.com/style",
        "see www.example.com",
        "if (a == b) { return; }",
        "use <b>bold</b>",
        "key AKIAIOSFODNN7EXAMPLE here",
        "blob abcdefghij0123456789abcdefgh here",
        "foo(bar=1)",
        "x" * 161,
        "   \n\t ",
        "​",
    ],
)
def test_drops_code_secrets_urls_and_long_text(text: str) -> None:
    assert clean_text(text, limit=160) is None


def test_collapses_whitespace_and_control_chars() -> None:
    assert clean_text("  Prefer​  httpx\n", limit=160) == "Prefer httpx"


def test_limit_is_inclusive() -> None:
    assert clean_text("a" * 160, limit=160) == "a" * 160


def test_limits_exported() -> None:
    assert (REASON_LIMIT, RULE_LIMIT) == (200, 160)
