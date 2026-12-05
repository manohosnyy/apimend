"""Deterministic scrubber for model-written text before it enters repo memory.

Memory stores metadata only (design doc §8): no code, secrets or URLs. A text that fails
any check is dropped whole (`None`); nothing is partially redacted.

This is a last-line filter, not a secrets scanner: `secret_guard` and the agent prompts
are the main defence. It errs towards dropping:

- The text is NFKC-normalised after control/format characters are stripped, so
  full-width and compatibility forms are checked as their plain equivalents. If a
  stripped format character sat between two letters (a hidden word join), the text is
  dropped.
- Any text containing "bearer" (any case) is dropped, as is any word mixing Latin letters
  with Cyrillic or Greek ones (lookalike spoofing).
- A credential word (token, password, passwd, pwd, passphrase, secret, credential, api
  key, access key, private key, client secret; plurals, `_`/`-`/no-space compounds and
  embedded forms like `client_secret` or `STRIPE_SECRET` included) followed by "is", ":"
  or "=" and any value is dropped (e.g. "The token is rotated monthly"), as is
  `name=value`. A credential word followed by a value
  with a digit, an uppercase letter after its first character, or ≥ 12 characters is
  dropped too.

Accepted residual: a short, all-lowercase, letter-only value written right after a
credential word (e.g. "token abcdefg") is not caught. Such a value is already in a PR
comment of the same repo, and the learner's prompt forbids quoting values.
"""

from __future__ import annotations

import re
import unicodedata

REASON_LIMIT = 200
RULE_LIMIT = 160

# U+2060 WORD JOINER: inserted after `@`, `#` or `GH` where learned text is shown, so GitHub
# renders it without turning it into a mention or a cross-reference.
WORD_JOINER = "\u2060"

_STRIPPED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_BANNED_SUBSTRINGS = ("`", "<", ">", "http://", "https://", "www.", "//", "](")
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
# Letter boundaries, not `\b`, so `client_secret` and `STRIPE_SECRET` match too.
_CREDENTIAL_WORD = (
    r"(?<![A-Za-z])(?:tokens?|passwords?|passwd|pwd|passphrases?|secrets?|credentials?"
    r"|(?:api|access|private)[ _-]?keys?|client[ _-]?secrets?)(?![A-Za-z])"
)
_CREDENTIAL_ASSIGNMENT = re.compile(_CREDENTIAL_WORD + r"\s*(?:is|:|=)\s*\S", re.I)
_CREDENTIAL_VALUE = re.compile(_CREDENTIAL_WORD + r"\s*(?:(?:is\b|[:=])\s*)?(\S+)", re.I)
_AUTHORIZATION = re.compile(r"\bAuthorization\s*:", re.I)
_WORD = re.compile(r"\w+")
_LOOKALIKE_SCRIPTS = frozenset({"CYRILLIC", "GREEK"})
_CODE_SYMBOLS = re.compile(r"\{|\}|;|==|->|=>")


def _looks_like_value(word: str) -> bool:
    return any(c.isdigit() for c in word) or any(c.isupper() for c in word[1:]) or len(word) >= 12


def _has_mixed_script_word(text: str) -> bool:
    for word in _WORD.findall(text):
        scripts = {unicodedata.name(c, "").split(" ", 1)[0] for c in word if c.isalpha()}
        if "LATIN" in scripts and scripts & _LOOKALIKE_SCRIPTS:
            return True
    return False


def _has_secret(text: str) -> bool:
    if "bearer" in text.casefold() or _has_mixed_script_word(text):
        return True
    if _CREDENTIAL_ASSIGNMENT.search(text) or _AUTHORIZATION.search(text):
        return True
    if any(_looks_like_value(m.group(1)) for m in _CREDENTIAL_VALUE.finditer(text)):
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


def _strip_invisible(text: str) -> str | None:
    """Drop control/format characters; None if a format character joined two letters."""
    kept: list[str] = []
    format_gap = False
    for c in text:
        category = unicodedata.category(c)
        if category in _STRIPPED_CATEGORIES:
            format_gap = format_gap or category == "Cf"
            continue
        if format_gap and kept and kept[-1].isalpha() and c.isalpha():
            return None
        format_gap = False
        kept.append(c)
    return "".join(kept)


def clean_text(text: str, *, limit: int) -> str | None:
    """Return `text` normalised to one line, or None if it is empty, too long or unsafe."""
    stripped = _strip_invisible(re.sub(r"\s+", " ", text))
    if stripped is None:
        return None
    cleaned = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", stripped)).strip()
    if not cleaned or len(cleaned) > limit:
        return None
    if any(banned in cleaned for banned in _BANNED_SUBSTRINGS):
        return None
    if _has_secret(cleaned) or _has_code(cleaned):
        return None
    return cleaned
