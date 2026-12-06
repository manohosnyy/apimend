"""Repo memory, recovery layer (design doc §9): metadata apimend leaves on GitHub.

Metadata only: change ids, the release, the run and the action. Never code,
payloads or secrets.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

MAX_REASON_CHARS = 200
MAX_RULE_CHARS = 160
MAX_RULES = 5
MAX_LEARNED_RULES = 20
DIGEST_TEXT_LIMIT = 240
MAX_DIGEST_SITES = 10
DIGEST_SITE_LIMIT = 200
MAX_DIGEST_ENTRIES = 50


def _check_text(text: str, limit: int, label: str) -> str:
    """Metadata only: short, single-line, no code, no markup, no links."""
    if len(text) > limit:
        raise ValueError(f"{label} is longer than {limit} characters")
    if "\n" in text or "\r" in text:
        raise ValueError(f"{label} must be a single line")
    if "`" in text:
        raise ValueError(f"{label} must not contain backticks")
    if "<" in text or ">" in text:
        raise ValueError(f"{label} must not contain angle brackets")
    if "//" in text or "](" in text:
        raise ValueError(f"{label} must not contain URLs or links")
    return text


def _check_line(text: str, limit: int, label: str) -> str:
    """Manifest text kept in the digest: bounded and single-line. Markup is neutralised
    where it is rendered, not here."""
    if len(text) > limit:
        raise ValueError(f"{label} is longer than {limit} characters")
    if "\n" in text or "\r" in text:
        raise ValueError(f"{label} must be a single line")
    return text


class Outcome(BaseModel):
    """What happened to an apimend PR, and what a human's feedback taught us."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["merged", "closed"]
    reason: str | None = None
    rules: list[str] = Field(default_factory=list[str], max_length=MAX_RULES)
    learned: bool

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str | None) -> str | None:
        return None if value is None else _check_text(value, MAX_REASON_CHARS, "reason")

    @field_validator("rules")
    @classmethod
    def _rules(cls, value: list[str]) -> list[str]:
        return [_check_text(rule, MAX_RULE_CHARS, "rule") for rule in value]


class PRMeta(BaseModel):
    """The hidden `<!-- apimend:meta {...} -->` block in every PR and issue body."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1, 2] = 2
    release: str
    run_id: str
    action: Literal["issue", "draft_pr", "pr"]
    change_ids: list[str] = Field(min_length=1)
    branch: str | None = None
    change_digests: dict[str, str] = Field(default_factory=dict[str, str])
    outcome: Outcome | None = None


class TrackedItem(BaseModel):
    """An existing apimend PR or issue, read back for dedup. `body` is kept so an outcome
    can be written into it without touching the human text around the meta block."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    kind: Literal["pull_request", "issue"]
    state: Literal["open", "closed"]
    merged: bool
    url: str
    meta: PRMeta
    body: str = ""
    closed_at: str | None = None


class LearnedRule(BaseModel):
    """A rule learned from a human's feedback on PR `pr`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    pr: int


class ItemRecord(BaseModel):
    """One tracked PR or issue as kept in repo memory."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    kind: Literal["pull_request", "issue"]
    state: Literal["open", "closed"]
    merged: bool
    url: str
    release: str
    branch: str | None = None
    action: Literal["issue", "draft_pr", "pr"]
    change_ids: list[str]
    change_digests: dict[str, str] = Field(default_factory=dict[str, str])
    outcome: Outcome | None = None
    closed_at: str | None = None  # GitHub's ISO 8601 timestamp, for oldest-closed-first

    @classmethod
    def from_tracked(cls, item: TrackedItem) -> ItemRecord:
        return cls(
            number=item.number,
            kind=item.kind,
            state=item.state,
            merged=item.merged,
            url=item.url,
            release=item.meta.release,
            branch=item.meta.branch,
            action=item.meta.action,
            change_ids=list(item.meta.change_ids),
            change_digests=dict(item.meta.change_digests),
            outcome=item.meta.outcome,
            closed_at=item.closed_at,
        )


class DigestEntry(BaseModel):
    """One API opportunity listed in the digest issue, keyed by change id."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    provider: str
    release: str
    published: str  # ISO date
    change_digest: str
    summary: str
    benefit: str
    suggest_when: str
    sites: list[str] = Field(default_factory=list[str], max_length=MAX_DIGEST_SITES)
    first_seen_run: str
    adopted_in: int | None = None

    @field_validator("summary", "benefit", "suggest_when")
    @classmethod
    def _text(cls, value: str, info: ValidationInfo) -> str:
        return _check_line(value, DIGEST_TEXT_LIMIT, info.field_name or "text")

    @field_validator("sites")
    @classmethod
    def _sites(cls, value: list[str]) -> list[str]:
        return [_check_line(site, DIGEST_SITE_LIMIT, "site") for site in value]


class DigestState(BaseModel):
    """The digest as kept in repo memory and in the issue's hidden block."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int | None = None
    state: Literal["open", "closed"] = "open"
    entries: list[DigestEntry] = Field(max_length=MAX_DIGEST_ENTRIES)


class DigestIssue(BaseModel):
    """The digest issue as read back from GitHub."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    state: Literal["open", "closed"]
    url: str
    body: str
    # None: the block did not parse, or a person removed it (the title still matches).
    digest: DigestState | None
    title: str = ""


class RepoMemory(BaseModel):
    """The `memory.json` document: every apimend item in the repo, keyed by str(number)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    items: dict[str, ItemRecord] = Field(default_factory=dict[str, ItemRecord])
    digest: DigestState | None = None

    def learned_rules(self) -> list[LearnedRule]:
        """Rules from human feedback on PRs (never issues), newest PR first, deduplicated,
        capped."""
        rules: list[LearnedRule] = []
        seen: set[str] = set()
        for record in sorted(self.items.values(), key=lambda r: r.number, reverse=True):
            if record.kind != "pull_request" or record.outcome is None:
                continue
            for text in record.outcome.rules:
                key = text.strip().lower()
                if key in seen:
                    continue
                seen.add(key)
                rules.append(LearnedRule(text=text, pr=record.number))
        return rules[:MAX_LEARNED_RULES]
