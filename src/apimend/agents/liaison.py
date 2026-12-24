"""Liaison: writes what a reviewer needs to see, for each change the policy routed.

`StaticLiaison` is the templated version (S3, no LLM). Changes routed to `draft_pr` or
`pr` share one pull request (draft unless every one of them is `pr`); changes routed
to `issue` share one issue; `skip` and `report` produce nothing (the run's summary
covers them). Every body ends with the hidden metadata block that dedup reads back.
It returns `Delivery` models only: opening them is the orchestrator's job.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from apimend.agents.base import ModelSpec, RunBudget, load_prompt, make_agent, run_structured
from apimend.agents.repo_tools import repo_data
from apimend.errors import BudgetExceededError
from apimend.models import (
    BumpVersionSpec,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEvent,
    ChangeTypeSpec,
    Decision,
    Delivery,
    DigestEntry,
    DigestState,
    ErrorContractChangeSpec,
    Outcome,
    PRMeta,
    RemoveFieldSpec,
    ReviewComment,
    RevisionResult,
    RunState,
    SiteOutcome,
    VerificationReport,
)
from apimend.models.memory import MAX_RULES
from apimend.registry.kinds import needs_admin
from apimend.tools.github import render_digest_meta, render_meta
from apimend.tools.memory_text import REASON_LIMIT, RULE_LIMIT, WORD_JOINER, clean_text
from apimend.tools.pinned_versions import is_past

_NEVER_MERGES = "apimend never merges: a human reviews and merges this change."


# A validator message is split into quoted literals and bare words (with punctuation).
_TOKEN = re.compile(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|([^\s'\"]+)")
_EDGE = re.compile(r"^([(\[{]*)(.*?)([)\]},.:;]*)$")
_POINTER = re.compile(r"(/[a-z_]+)+")
_FIELD_NAME = re.compile(r"[a-z][a-z_]{0,39}")
# Words jsonschema, openapi-core and apimend's own checks use. Anything else in a
# message could be a request value, so it is masked (deny by default).
_VOCABULARY = frozenset(
    [
        "a",
        "additional",
        "allowed",
        "an",
        "and",
        "any",
        "are",
        "array",
        "as",
        "at",
        "be",
        "body",
        "boolean",
        "cast",
        "content",
        "cookie",
        "deserialize",
        "does",
        "elements",
        "empty",
        "enum",
        "equal",
        "expected",
        "failed",
        "for",
        "format",
        "given",
        "greater",
        "has",
        "header",
        "in",
        "integer",
        "invalid",
        "is",
        "items",
        "least",
        "less",
        "long",
        "match",
        "maximum",
        "media",
        "migration",
        "minimum",
        "missing",
        "more",
        "most",
        "multiple",
        "non-unique",
        "not",
        "null",
        "number",
        "object",
        "of",
        "on",
        "one",
        "or",
        "operation",
        "parameter",
        "path",
        "properties",
        "property",
        "query",
        "reached",
        "renames",
        "request",
        "required",
        "schemas",
        "sends",
        "server",
        "short",
        "should",
        "still",
        "string",
        "than",
        "the",
        "this",
        "to",
        "too",
        "type",
        "under",
        "unexpected",
        "valid",
        "value",
        "was",
        "were",
        "which",
        "with",
    ]
)
_MAX_MESSAGE = 300


def _text(text: str) -> str:
    """Untrusted text (manifest fields, outcome details, tool messages) as inert
    Markdown: no HTML tags or comments, so nothing can hide the rest of the body."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _code(text: str) -> str:
    """Text for inside a `code span`: a backtick would end the span."""
    return _cell(text).replace("`", "'")


def _cell(text: str) -> str:
    return _text(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _mask_values(message: str) -> str:
    """Validator messages quote request values, and PR bodies can be public. Keep only
    known validator words, JSON pointers and quoted field names (lowercase snake_case);
    mask every other token."""

    def mask(match: re.Match[str]) -> str:
        single, double, bare = match.groups()
        if bare is None:
            literal = single if single is not None else double or ""
            return match.group(0) if _FIELD_NAME.fullmatch(literal) else "'***'"
        edge = _EDGE.match(bare)
        lead, core, trail = edge.groups() if edge else ("", bare, "")
        known = not core or core.lower() in _VOCABULARY or _POINTER.fullmatch(core) is not None
        return f"{lead}{core if known else '***'}{trail}"

    masked = _TOKEN.sub(mask, message)  # whitespace between tokens is kept as it was
    return masked if len(masked) <= _MAX_MESSAGE else masked[:_MAX_MESSAGE] + "…"


def _is_http(url: str) -> bool:
    return url.startswith(("https://", "http://")) and not any(c.isspace() for c in url)


def edited_by(outcomes: Sequence[SiteOutcome]) -> str:
    """Who made the applied edits: `codemod`, `LLM`, `codemod + LLM` or `nobody`."""
    who = {o.by for o in outcomes if o.status == "applied"}
    if who == {"codemod", "llm"}:
        return "codemod + LLM"
    if who == {"llm"}:
        return "LLM"
    return "codemod" if who else "nobody"


def _repair_section(state: RunState) -> list[str]:
    if not state.repair_rounds:
        return []
    lines = ["## Repair rounds", "", "| Round | Failed checks | Verified |", "|---|---|---|"]
    lines += [
        f"| {r.round} | {_cell('; '.join(r.feedback.failed_checks))} "
        f"| {'yes' if r.passed else 'no'} |"
        for r in state.repair_rounds
    ]
    return [*lines, ""]


_MENTION_OR_REF = re.compile(r"@|#(?=\d)|(?i:\bGH)(?=-\d)")


def _inert_refs(text: str) -> str:
    """Stop GitHub turning `@name` into a mention, or `#42` / `GH-42` into a reference."""
    return _MENTION_OR_REF.sub(lambda m: m.group(0) + WORD_JOINER, text)


def _links_inert(text: str) -> str:
    """Escape backslashes and brackets so untrusted text cannot form a link or image."""
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


_WWW = re.compile(r"\bwww\.", re.IGNORECASE)


def _inert_urls(text: str) -> str:
    """Break `scheme://` and `www.` so GitHub does not autolink bare URLs."""
    return _WWW.sub(lambda m: m.group(0)[:-1] + "\\[.\\]", text.replace("://", "\\[:\\]//"))


def _untrusted(text: str) -> str:
    """Untrusted text (manifest, model or tool output) as one inert line: escaped, no link,
    no mention or reference, no autolinked URL. Brackets are escaped before the table
    escape, so the backslash in `\\|` is not doubled."""
    return _inert_urls(_inert_refs(_cell(_links_inert(text))))


_GITHUB_ITEM = re.compile(
    r"https\\\[:\\\]//(github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/(?:pull|issues)/\d+)(?=[),;\s]|$)"
)


def _reasons(reasons: Sequence[str]) -> str:
    """Routing reasons, inert: they can name a file of the scanned repo. Only the URL of a
    GitHub PR or issue stays a link, so a reviewer can follow the one a change waits for."""
    return _GITHUB_ITEM.sub(r"https://\1", _untrusted("; ".join(reasons)))


def _untrusted_block(text: str) -> str:
    """The same as `_untrusted`, keeping newlines (for the multi-line summary)."""
    return _inert_urls(_inert_refs(_text(_links_inert(text))))


def _learned_section(state: RunState) -> list[str]:
    if not state.learned_rules:
        return []
    lines = ["## Learned from past reviews", ""]
    lines += [f"- {_untrusted(r.text)} (from #{r.pr})" for r in state.learned_rules]
    lines += [
        "",
        "A rule in `.apimend.yml` `conventions:` overrides these; "
        "`conventions.learn: false` turns learning off.",
        "",
    ]
    return lines


def _notes_section(state: RunState) -> list[str]:
    if not state.notes:
        return []
    return ["## Notes", "", *(f"- {_untrusted(n)}" for n in state.notes), ""]


def _scalar(value: object) -> str:
    return _code(json.dumps(value) if not isinstance(value, str) else value)


def _transform_notes(event: ChangeEvent, test_files: Sequence[str] = ()) -> list[str]:
    """Reviewer notes for transforms whose effect a diff alone does not explain.
    `test_files`: the test files whose pinned auth scheme or API version this change's
    codemod updated (as the updater returned them), named under its auth or version
    change."""
    notes: list[str] = []
    for spec in event.transforms:
        if isinstance(spec, ChangeDefaultSpec):
            old, new = _scalar(spec.from_value), _scalar(spec.to_value)
            notes.append(
                f"**New default:** `{_code(spec.pointer)}` changes from `{old}` to `{new}`; "
                f"this PR sends `{old}` explicitly so behavior stays the same. "
                "Drop it to adopt the new default."
            )
        elif isinstance(spec, RemoveFieldSpec):
            if spec.replacement_note:
                notes.append(
                    f"**Removed:** `{_code(spec.pointer)}`: {_untrusted(spec.replacement_note)}"
                )
        elif isinstance(spec, ChangeTypeSpec):
            note = (
                f"**Type change:** `{_code(spec.pointer)}` "
                f"{_untrusted(spec.from_type)} → {_untrusted(spec.to_type)}"
            )
            if spec.convert:
                note += f" ({_untrusted(spec.convert)})"
            notes.append(note)
        elif isinstance(spec, ErrorContractChangeSpec):
            parts = [
                f"{label} {_untrusted(', '.join(codes))}"
                for label, codes in (
                    ("added", spec.added_codes),
                    ("removed", spec.removed_codes),
                    ("related", spec.related),
                )
                if codes
            ]
            notes.append(f"**Errors:** HTTP {spec.status}: " + "; ".join(parts))
        elif isinstance(spec, ChangeAuthHeaderSpec):
            note = (
                f"**Auth header:** `{_code(spec.header)}` now uses the "
                f"`{_code(spec.to_scheme)}` scheme"
            )
            if spec.to_header:
                note += f" and is sent as `{_code(spec.to_header)}`"
            notes.append(note)
            if test_files:
                files = ", ".join(f"`{_code(f)}`" for f in test_files)
                notes.append(f"Test expectations updated in: {files}")
        elif isinstance(spec, BumpVersionSpec) and test_files:
            files = ", ".join(f"`{_code(f)}`" for f in test_files)
            notes.append(f"Test expectations updated in: {files}")
    return notes


def _old_versions(state: RunState, event: ChangeEvent) -> list[str]:
    """The versions the code had that the version bump of `event`'s release moves, oldest
    first: those the scan read, and those the bump replaced where the scan doesn't look (an
    imported constant). The release's `from_version` when none is known."""
    replaced = state.patch.moved_versions if state.patch is not None else {}
    reports = {r.change_id: r for r in state.impacts}
    for other in state.events:
        if (other.provider, other.release) != (event.provider, event.release):
            continue
        report = reports.get(other.change_id)
        known = {*replaced.get(other.change_id, []), *(report.code_versions if report else [])}
        for spec in other.transforms:
            if isinstance(spec, BumpVersionSpec):
                moved = sorted(known & spec.from_versions)
                if moved:
                    return moved
    return [event.from_version]


def versions_past(state: RunState, release: str) -> list[str]:
    """The versions the code sends, oldest first, when `release` ends at each of them or
    before: the run then fixes calls and moves no version. Empty when one is older, when the
    scan can't tell, or when the bump did move one (an imported constant it doesn't read)."""
    if state.patch is not None and any(state.patch.moved_versions.values()):
        return []
    ends = {e.change_id: e.to_version for e in state.events if e.release == release}
    for report in state.impacts:
        if report.change_id in ends and report.code_versions:
            past = all(is_past(v, ends[report.change_id]) for v in report.code_versions)
            return report.code_versions if past else []
    return []


def migration_title(provider: str, to_version: str, *, past: bool) -> str:
    """The migration PR's title and its commit's subject. `past`: see `versions_past`."""
    verb = "update code for" if past else "migrate to"
    return f"fix({provider}): {verb} API {to_version}"


def _joined(items: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`; nothing for no item."""
    if not items:
        return ""
    *rest, last = items
    return f"{', '.join(rest)} and {last}" if rest else last


def shown_summary(state: RunState, event: ChangeEvent) -> str:
    """The summary of `event` for a reader. A bump that starts from several versions ends its
    summary with "(was `<from_version>`)" (manifest spec §6); the versions the code had go
    there. The manifest's own text can't change: `change_digest` covers it."""
    bump = next((t for t in event.transforms if isinstance(t, BumpVersionSpec)), None)
    if bump is None or not bump.also_from:
        return event.summary
    had = _joined([f"`{version}`" for version in _old_versions(state, event)])
    return event.summary.replace(f"(was `{bump.from_version}`)", f"(was {had})")


def _change_section(state: RunState, event: ChangeEvent, decision: Decision) -> list[str]:
    impact = next((r for r in state.impacts if r.change_id == event.change_id), None)
    outcomes: dict[tuple[str, int, int], SiteOutcome] = {}
    if state.patch is not None:
        outcomes = {
            (o.file, o.line, o.column): o
            for o in state.patch.outcomes
            if o.change_id == event.change_id
        }
    meta = f"**Operation:** `{_code(str(event.operation))}` · **Fixability:** `{event.fixability}`"
    if event.sunset_at:
        meta += f" · **Sunset:** {event.sunset_at.isoformat()}"
    summary = _untrusted_block(shown_summary(state, event).strip())
    lines = [f"### `{event.change_id}`", "", summary, "", meta, ""]
    lines += [f"**Routing:** {_reasons(decision.reasons)}", ""]
    lines += [f"**Edited by:** {edited_by(list(outcomes.values()))}", ""]
    if needs_admin(event):
        lines += ["**Admin action needed:** no code change in this repo fixes this.", ""]
    if event.guidance:
        lines += [f"> {_untrusted(event.guidance.strip())}", ""]
    test_files = state.patch.test_expectations.get(event.change_id, []) if state.patch else []
    notes = _transform_notes(event, test_files)
    if notes:
        lines += [
            *(f"{note}  " if i < len(notes) - 1 else note for i, note in enumerate(notes)),
            "",
        ]
    links = [url for url in event.evidence if _is_http(url)]
    if links:
        lines += ["**Evidence**", "", *(f"- {_text(url)}" for url in links), ""]
    lines += ["| Call site | Client | Status | Detail |", "|---|---|---|---|"]
    for site in impact.call_sites if impact else []:
        outcome = outcomes.get((site.file, site.line, site.column))
        status = outcome.status if outcome else "not changed"
        detail = _untrusted(outcome.detail) if outcome else ""
        lines.append(
            f"| {_cell(site.file)}:{site.line}:{site.column} | {_untrusted(site.client)} "
            f"| {status} | {detail} |"
        )
    return [*lines, ""]


def _verification_section(report: VerificationReport | None) -> list[str]:
    if report is None:
        return ["## Verification", "", "No fix was applied, so nothing was verified.", ""]
    lines = ["## Verification", "", "| Check | Status | Summary |", "|---|---|---|"]
    lines += [f"| {c.name} | {c.status} | {_untrusted(c.summary)} |" for c in report.checks]
    lines.append("")
    if report.contract_violations:
        lines += ["**Contract violations**", ""]
        lines += [
            f"- `{_code(v.method)} {_code(v.path)}`: {_cell(_mask_values(v.message))}"
            for v in report.contract_violations
        ]
        lines.append("")
    if report.objections:
        # Model text: escaped, never masked (it carries no request values).
        lines += ["**Critic objections**", ""]
        lines += [
            f"- {_untrusted(o.file or '?')}:{o.line or '?'}: {_untrusted(o.problem)}"
            for o in report.objections
        ]
        lines.append("")
    return lines


# --- Replies to review comments (`apimend respond`) -----------------------------------

NO_FIXER_NOTE = "apimend can't revise PRs without a fixer model (`models.fixer`)."
_MOVED = "The branch moved while apimend worked on it; nothing was pushed. Comment again to retry."
_NO_CHANGE = "apimend made no change for this request. Nothing was pushed."
_NOT_VERIFIED = "The revision did not pass verification. Nothing was pushed."
_NOTHING_PUSHED = "Nothing was pushed."


def too_large_note(files: int, chars: int) -> str:
    """The reply when a verified revision is over what a respond plan can carry."""
    return (
        f"The revision is too large to publish ({files} files, {chars} diff characters). "
        "Nothing was pushed; ask for a smaller change."
    )


def release_mismatch_note(pr_release: str, ran_release: str) -> str:
    """The reply when the workflow's manifest is for another release than the PR."""
    pr, ran = _inert_refs(_cell(pr_release)), _inert_refs(_cell(ran_release))
    return f"This PR is for release {pr}; the workflow ran with {ran}."


def error_note(error: BaseException) -> str:
    """A known error as reply text: its type, and its message masked like validator
    messages in PR bodies (a tool message can quote anything). A used-up budget is told in
    our own words, with the setting to raise: a retry alone would end the same way."""
    if isinstance(error, BudgetExceededError):
        return (
            f"apimend could not finish this revision: {error.what} used up. "
            f"Raise `{error.setting}` in `.apimend.yml` or use another model, then comment again."
        )
    return (
        f"apimend could not finish this revision ({type(error).__name__}: "
        f"{_cell(_mask_values(str(error)))}). Comment again to retry."
    )


def _reply_checks(report: VerificationReport | None) -> list[str]:
    """The PR body's verification table. Critic objections are model text, which a
    reply never carries."""
    shown = report.model_copy(update={"objections": []}) if report is not None else None
    return _verification_section(shown)


def render_reply(result: RevisionResult, request_count: int, run_id: str, cost: str | None) -> str:
    """The reply to a batch of review requests: deterministic text only (no model or
    comment text), ending with the run id and cost. The reply marker is added by
    `GitHubClient.post_reply`. Notes and cost come from a respond plan, which publish
    does not trust: they are made inert (no link, mention, reference or HTML)."""
    n = request_count
    lines = [f"apimend revision for {n} {'request' if n == 1 else 'requests'}.", ""] if n else []
    report = result.verification
    notes = [_untrusted(note) for note in result.notes]
    if result.moved:
        lines += [_MOVED, ""]
    elif result.pushed is not None:
        files = ", ".join(f"`{_code(f)}`" for f in result.files)
        lines += [f"Pushed {result.pushed[:7]}: changed {files}.", "", *_reply_checks(report)]
    elif report is not None and not report.passed:
        lines += [_NOT_VERIFIED, "", *_reply_checks(report)]
    elif notes:
        lines += [*notes, "", _NOTHING_PUSHED, ""]
        notes = []
    else:
        lines += [_NO_CHANGE, ""]
    if notes:
        lines += ["## Notes", "", *(f"- {note}" for note in notes), ""]
    footer = f"Run `{_code(run_id)}`"
    if cost:
        footer += f" · LLM cost: {_untrusted(cost)}"
    lines += ["---", "", footer, "", _NEVER_MERGES]
    return "\n".join(lines) + "\n"


class StaticLiaison:
    def __init__(self, *, features: bool = False) -> None:
        self._features = features

    async def compose(self, state: RunState) -> list[Delivery]:
        events = {e.change_id: e for e in state.events}
        to_pr = [d for d in state.decisions if d.action in ("draft_pr", "pr")]
        to_issue = [d for d in state.decisions if d.action == "issue"]
        deliveries: list[Delivery] = []
        if to_pr:
            draft = any(d.action == "draft_pr" for d in to_pr)
            deliveries.append(
                self._delivery(state, events, to_pr, kind="pull_request", draft=draft)
            )
        if to_issue:
            deliveries.append(self._delivery(state, events, to_issue, kind="issue", draft=False))
        return deliveries

    def _delivery(
        self,
        state: RunState,
        events: dict[str, ChangeEvent],
        decisions: Sequence[Decision],
        *,
        kind: Literal["pull_request", "issue"],
        draft: bool,
    ) -> Delivery:
        first = events[decisions[0].change_id]
        provider, new = _text(first.provider), _text(first.to_version)
        old = _joined([_text(v) for v in _old_versions(state, first)])
        past = _joined([_text(v) for v in versions_past(state, first.release)])
        ids = [d.change_id for d in decisions]
        n = len(ids)
        noun = "change" if n == 1 else "changes"
        if kind == "pull_request":
            if self._features:
                title = f"feat({provider}): adopt API {new} features"
                intro = (
                    f"Opt-in feature PR (`adoption: pr`): adopts {n} new {noun} from "
                    f"{provider} API {old} to {new}. The change was verified against "
                    f"the {new} spec, not just the repo's tests."
                )
            else:
                title = migration_title(provider, new, past=bool(past))
                what = (
                    f"Updates the code for {n} {noun} in {provider} API {new}. The code "
                    f"already sends {past}, so no version moves."
                    if past
                    else f"Migrates {n} {noun} from {provider} API {old} to {new}."
                )
                intro = (
                    f"{what} The fix was verified against the {new} spec, not just the "
                    "repo's tests."
                )
            action = "draft_pr" if draft else "pr"
        else:
            title = f"{provider} API {new}: action needed"
            if all(needs_admin(events[i]) for i in ids):
                verb = "needs" if n == 1 else "need"
                intro = (
                    f"{n} {noun} in {provider} API {new} {verb} action outside this repo's code."
                )
            else:
                intro = (
                    f"{n} {noun} in {provider} API {new} {'may ' if past else ''}affect this "
                    "repo and could not be fixed and verified automatically."
                )
                if past:
                    # The scan finds the calls a change touches, not whether they are right.
                    intro += (
                        f" The code already sends {past}, so it may be right already: check "
                        "the calls below, and close this issue if it is."
                    )
            action = "issue"
        lines = [intro, "", "## Changes", ""]
        for decision in decisions:
            lines += _change_section(state, events[decision.change_id], decision)
        lines += _verification_section(state.verification)
        lines += _repair_section(state)
        lines += _learned_section(state)
        lines += _notes_section(state)
        meta = PRMeta(
            release=first.release,
            run_id=state.run_id,
            action=action,
            change_ids=ids,
            branch=state.branch if kind == "pull_request" else None,
            change_digests={i: events[i].content_digest for i in ids if events[i].content_digest},
        )
        lines += ["---", "", _NEVER_MERGES, "", render_meta(meta)]
        return Delivery(
            kind=kind,
            draft=draft,
            title=title,
            body="\n".join(lines) + "\n",
            change_ids=ids,
        )


# --- Feature adoption: the digest issue and piggyback notes ---------------------------

MAX_DIGEST_BODY = 60_000
_OPPORTUNITIES_HEADING = "## Related API opportunities"
_FOOTER = "---\n\n" + _NEVER_MERGES


def _digest_entry(entry: DigestEntry) -> list[str]:
    lines = [
        f"### {_untrusted(entry.provider)} {_untrusted(entry.release)}: "
        f"{_untrusted(entry.change_id)}",
        "",
        # A fixed prefix: a summary alone on its line could open a fence or a heading.
        f"**Summary:** {_untrusted(entry.summary)}",
        "",
        f"**Benefit:** {_untrusted(entry.benefit)}",
        "",
        f"Suggested when: {_untrusted(entry.suggest_when)}",
        "",
    ]
    if entry.sites:
        lines += [*(f"- `{_code(site)}`" for site in entry.sites), ""]
    if entry.adopted_in is not None:
        lines += [f"Adopted in #{entry.adopted_in}", ""]
    lines += [f"First seen in run `{_code(entry.first_seen_run)}`", ""]
    return lines


def _digest_body(state: DigestState) -> str:
    lines = [
        "New API features that could help this repo. apimend keeps this list up to date; "
        "it changes no code for them unless `adoption: pr` is set.",
        "",
    ]
    if not state.entries:
        lines += ["No open API opportunities right now.", ""]
    for entry in state.entries:
        lines += _digest_entry(entry)
    lines += ["---", "", _NEVER_MERGES, "", render_digest_meta(state)]
    return "\n".join(lines) + "\n"


def render_digest(state: DigestState) -> tuple[str, DigestState]:
    """The digest issue body and the state it shows. Entries are newest first; when the
    body would pass `MAX_DIGEST_BODY`, the oldest (last) are dropped, so the hidden block
    always matches the visible text."""
    shown = state
    body = _digest_body(shown)
    while len(body) > MAX_DIGEST_BODY and shown.entries:
        shown = shown.model_copy(update={"entries": shown.entries[:-1]})
        body = _digest_body(shown)
    return body, shown


class Opportunity(BaseModel):
    """A feature the repo could adopt, noted on a migration PR."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    change_id: str
    summary: str
    benefit: str


def with_opportunities(body: str, opportunities: Sequence[Opportunity]) -> str:
    """`body` with a related-opportunities section before the closing footer (else before
    the meta block, else at the end). The meta block stays last."""
    if not opportunities:
        return body
    section = "\n".join(
        [
            _OPPORTUNITIES_HEADING,
            "",
            *(f"- {_untrusted(o.summary)}: {_untrusted(o.benefit)}" for o in opportunities),
            "",
            "",
        ]
    )
    at = body.rfind(_FOOTER)
    if at < 0:
        at = body.rfind("<!-- apimend:meta")
    if at < 0:
        return body.rstrip("\n") + "\n\n" + section.rstrip("\n") + "\n"
    return body[:at] + section + body[at:]


COMMENT_CHARS = 2_000
THREAD_CHARS = 20_000


class LearnedOutcome(BaseModel):
    """The model's raw reading of a closed PR's review thread (scrubbed before use)."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(
        default=None, description="Why the PR was closed, one sentence; null if not stated"
    )
    rules: list[str] = Field(
        default_factory=list[str],
        description="General team preferences a reviewer stated, one short sentence each",
    )


def build_outcome_prompt(*, merged: bool, title: str, comments: Sequence[ReviewComment]) -> str:
    """The review thread (oldest first), bounded, inside a `<repo-data>` block. Over the
    bound, the newest comments are kept (the closing comment usually carries the reason)
    and the cut is marked at the top."""
    lines: list[str] = []
    used = 0
    for c in reversed(comments):
        where = f" {c.path}:{c.line}" if c.path else ""
        line = f"{c.author} [{c.kind}]{where}: {c.body[:COMMENT_CHARS]}"
        if used + len(line) + 1 > THREAD_CHARS:
            lines.append("... (earlier comments cut)")
            break
        lines.append(line)
        used += len(line) + 1
    lines.reverse()
    return "\n".join(
        [
            f"The pull request was {'merged' if merged else 'closed without merging'}.",
            "",
            "<repo-data>",
            repo_data(f"Title: {title[:200]}"),
            repo_data("\n".join(lines)),
            "</repo-data>",
            "",
            "Return the reason (closed only) and the team rules.",
        ]
    )


class OutcomeLearner:
    """Reads a closed apimend PR's human comments once; returns a scrubbed `Outcome`."""

    def __init__(self, *, model: ModelSpec, budget: RunBudget) -> None:
        self._budget = budget
        self._agent = make_agent(
            role="liaison",
            model=model,
            output_type=LearnedOutcome,
            deps_type=type(None),
            instructions=load_prompt("outcome"),
        )

    async def learn(
        self, *, merged: bool, title: str, comments: Sequence[ReviewComment]
    ) -> tuple[Outcome, int]:
        """The outcome and how many model items the scrubber dropped (looked like code or
        secrets). Rules past the cap of `MAX_RULES` and duplicates are left out silently."""
        status: Literal["merged", "closed"] = "merged" if merged else "closed"
        if not comments:
            return Outcome(status=status, learned=True), 0
        prompt = build_outcome_prompt(merged=merged, title=title, comments=comments)
        raw = await run_structured(self._agent, prompt, deps=None, budget=self._budget)
        dropped = 0
        reason: str | None = None
        if not merged and raw.reason is not None:
            reason = clean_text(raw.reason, limit=REASON_LIMIT)
            dropped += reason is None
        rules: list[str] = []
        for rule in raw.rules:
            cleaned = clean_text(rule, limit=RULE_LIMIT)
            if cleaned is None:
                dropped += 1
            elif len(rules) < MAX_RULES and cleaned.lower() not in {r.lower() for r in rules}:
                rules.append(cleaned)
        return Outcome(status=status, reason=reason, rules=rules, learned=True), dropped
