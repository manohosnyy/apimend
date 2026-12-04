"""Deterministic scrubber for model-written text before it enters repo memory.

Memory stores metadata only (design doc §8): no code, secrets or URLs. A text that fails
any check is dropped whole (`None`); nothing is partially redacted.

This is a last-line filter, not a secrets scanner: `secret_guard` and the agent prompts
are the main defence. It errs towards dropping, so a plain rule that names a credential
followed by "is", ":" or "=" (e.g. "The token is rotated monthly") or uses `name=value` is
dropped too.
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
_LONG_RUN = re.compile(r"[A-Za-z0-9+/_=-]{16,}")
_CALL = re.compile(r"\w\((.*)\)")
_METHOD_CALL = re.compile(r"\w+\.\w+\(")
_CODE_SHAPES = (
    re.compile(r"\b\w+\s*=\s*[^\s=]"),  # assignment
    re.compile(r"\w\[\s*[\"']"),  # string subscript
    re.compile(r"^(?:import\s+\w|from\s+\w+\s+import\s)"),
    re.compile(r"\bdef\s+\w+\("),
    re.compile(r"\w\([^)]*\)"),  # call with argument list
)
_CREDENTIAL_SHAPES = (
    re.compile(r"\b(?:password|passwd|secret|token|api[ _]?key)\s*(?:is|:|=)\s*\S", re.I),
    re.compile(
        r"\bBearer\s+(?!(?:tokens?|auth|authentication|authorization|scheme|header|credentials?)"
        r"(?:\s|$|[.,;:!?]))\S{6,}",
        re.I,
    ),
    re.compile(r"\bBearer\s+(?:\S+\s+)?(?=\S*\d|\S{16})\S+", re.I),
    re.compile(r"\bAuthorization\s*:", re.I),
)
_CODE_SYMBOLS = re.compile(r"\{|\}|;|==|->|=>")


def _has_secret(text: str) -> bool:
    if any(shape.search(text) for shape in _CREDENTIAL_SHAPES):
        return True
    if _SECRET_PREFIX.search(text):
        return True
    return any(
        any(c.isalpha() for c in run) and any(c.isdigit() for c in run)
        for run in _LONG_RUN.findall(text)
    )


def _has_code(text: str) -> bool:
    if any(shape.search(text) for shape in _CODE_SHAPES):
        return True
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
