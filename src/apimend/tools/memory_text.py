"""Deterministic scrubber for model-written text before it enters repo memory.

Memory stores metadata only (design doc §8): no code, secrets or URLs. A text that fails
any check is dropped whole (`None`); nothing is partially redacted.
"""

from __future__ import annotations

import re
import unicodedata

REASON_LIMIT = 200
RULE_LIMIT = 160

_STRIPPED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_BANNED_SUBSTRINGS = ("`", "<", ">", "http://", "https://", "www.")
_SECRET_PREFIX = re.compile(
    r"(?<![A-Za-z0-9])(?:sk_|pk_|rk_|ghp_|gho_|ghs_|github_pat_|xox|AKIA|sk-)[A-Za-z0-9_-]{8,}"
)
_LONG_RUN = re.compile(r"[A-Za-z0-9+/_=-]{24,}")
_CALL = re.compile(r"\w\((.*)\)")
_METHOD_CALL = re.compile(r"\w+\.\w+\(")
_CODE_SYMBOLS = re.compile(r"\{|\}|;|==|->|=>")


def _has_secret(text: str) -> bool:
    if _SECRET_PREFIX.search(text):
        return True
    return any(
        any(c.isalpha() for c in run) and any(c.isdigit() for c in run)
        for run in _LONG_RUN.findall(text)
    )


def _has_code(text: str) -> bool:
    call = _CALL.search(text)
    if call is not None and ("=" in call.group(1) or "." in call.group(1)):
        return True
    if _METHOD_CALL.search(text):
        return True
    return len(_CODE_SYMBOLS.findall(text)) >= 2


def clean_text(text: str, *, limit: int) -> str | None:
    """Return `text` normalised to one line, or None if it is empty, too long or unsafe."""
    collapsed = re.sub(r"\s+", " ", text)
    cleaned = "".join(
        c for c in collapsed if unicodedata.category(c) not in _STRIPPED_CATEGORIES
    ).strip()
    if not cleaned or len(cleaned) > limit:
        return None
    if any(banned in cleaned for banned in _BANNED_SUBSTRINGS):
        return None
    if _has_secret(cleaned) or _has_code(cleaned):
        return None
    return cleaned
