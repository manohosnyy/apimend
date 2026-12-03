"""Liaison: writes what a reviewer needs to see, for each change the policy routed.

`StaticLiaison` is the templated version (S3, no LLM). Changes routed to `draft_pr` or
`pr` share one pull request (draft unless every one of them is `pr`); changes routed
to `issue` share one issue; `skip` and `report` produce nothing (the run's summary
covers them). Every body ends with the hidden metadata block that dedup reads back.
It returns `Delivery` models only: opening them is the orchestrator's job.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from apimend.models import (
    ChangeEvent,
    Decision,
    Delivery,
    PRMeta,
    RunState,
    SiteOutcome,
    VerificationReport,
)
from apimend.tools.github import render_meta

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


def _notes_section(state: RunState) -> list[str]:
    if not state.notes:
        return []
    return ["## Notes", "", *(f"- {_cell(n)}" for n in state.notes), ""]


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
    lines = [f"### `{event.change_id}`", "", _text(event.summary.strip()), "", meta, ""]
    lines += [f"**Routing:** {_cell('; '.join(decision.reasons))}", ""]
    lines += [f"**Edited by:** {edited_by(list(outcomes.values()))}", ""]
    if event.guidance:
        lines += [f"> {_cell(event.guidance.strip())}", ""]
    links = [url for url in event.evidence if _is_http(url)]
    if links:
        lines += ["**Evidence**", "", *(f"- {_text(url)}" for url in links), ""]
    lines += ["| Call site | Client | Status | Detail |", "|---|---|---|---|"]
    for site in impact.call_sites if impact else []:
        outcome = outcomes.get((site.file, site.line, site.column))
        status = outcome.status if outcome else "not changed"
        detail = _cell(outcome.detail) if outcome else ""
        lines.append(
            f"| {_cell(site.file)}:{site.line}:{site.column} | {_cell(site.client)} | {status} "
            f"| {detail} |"
        )
    return [*lines, ""]


def _verification_section(report: VerificationReport | None) -> list[str]:
    if report is None:
        return ["## Verification", "", "No fix was applied, so nothing was verified.", ""]
    lines = ["## Verification", "", "| Check | Status | Summary |", "|---|---|---|"]
    lines += [f"| {c.name} | {c.status} | {_cell(c.summary)} |" for c in report.checks]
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
            f"- {_cell(o.file or '?')}:{o.line or '?'}: {_cell(o.problem)}"
            for o in report.objections
        ]
        lines.append("")
    return lines


class StaticLiaison:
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
        provider, old, new = (
            _text(first.provider),
            _text(first.from_version),
            _text(first.to_version),
        )
        ids = [d.change_id for d in decisions]
        n = len(ids)
        noun = "change" if n == 1 else "changes"
        if kind == "pull_request":
            title = f"fix({provider}): migrate to API {new}"
            intro = (
                f"Migrates {n} {noun} from {provider} API {old} to "
                f"{new}. The fix was verified against the {new} "
                "spec, not just the repo's tests."
            )
            action = "draft_pr" if draft else "pr"
        else:
            title = f"{provider} API {new}: action needed"
            intro = (
                f"{n} {noun} in {provider} API {new} affect this repo "
                "and could not be fixed and verified automatically."
            )
            action = "issue"
        lines = [intro, "", "## Changes", ""]
        for decision in decisions:
            lines += _change_section(state, events[decision.change_id], decision)
        lines += _verification_section(state.verification)
        lines += _repair_section(state)
        lines += _notes_section(state)
        meta = PRMeta(release=first.release, run_id=state.run_id, action=action, change_ids=ids)
        lines += ["---", "", _NEVER_MERGES, "", render_meta(meta)]
        return Delivery(
            kind=kind,
            draft=draft,
            title=title,
            body="\n".join(lines) + "\n",
            change_ids=ids,
        )
