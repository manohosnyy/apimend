"""Markdown reports: `apimend-report.md` for a local `fix`, and the job summary of a
GitHub-mode `run`."""

from __future__ import annotations

import re

from apimend.agents.liaison import shown_summary
from apimend.agents.repo_tools import sanitize
from apimend.models import CheckResult, MigrationPlan, RunState, SiteOutcome, WritePlan
from apimend.orchestrator.github_run import RunResult
from apimend.orchestrator.pipeline import FixResult
from apimend.orchestrator.policy import unchecked_changes, unfollowed_in
from apimend.tools.memory_text import WORD_JOINER

_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
_MARKDOWN_PUNCTUATION = frozenset("\\`*_{}[]()#+-.!|~")
_MAX_MEMORY_LINE = 500
_AUTOLINK = re.compile(r"(?i)://|www\.|\bGH(?=-\d)")


def memory_line(note: str) -> str:
    """A memory note as one inert Markdown line: notes can carry model or API text, so
    markup, links, mentions and issue references must not render. At most 500 characters,
    cut only between whole escape units."""
    text = sanitize(note, _MAX_MEMORY_LINE)
    text = _AUTOLINK.sub(lambda m: m.group(0) + WORD_JOINER, text)
    units: list[str] = []
    for i, ch in enumerate(text):
        if ch in _ENTITIES:
            units.append(_ENTITIES[ch])
        elif ch == "#" and text[i + 1 : i + 2].isdigit():
            units.append("\\#" + WORD_JOINER)
        elif ch in _MARKDOWN_PUNCTUATION:
            units.append("\\" + ch)
        elif ch == "@":
            units.append("@" + WORD_JOINER)
        else:
            units.append(ch)
    out = ""
    for unit in units:
        if len(out) + len(unit) > _MAX_MEMORY_LINE:
            break
        out += unit
    return out


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def unfinished_check(state: RunState) -> str:
    """`the model did not finish checking 2 changes`, or nothing when it did."""
    n = len(unchecked_changes(state))
    return f"the model did not finish checking {n} change{'' if n == 1 else 's'}" if n else ""


def not_an_all_clear(state: RunState, handlers: str) -> str:
    """Why finding no call site proves nothing in this run, or nothing when it does.
    `handlers`: how to name the handler references that could not be followed."""
    unfollowed = f"{handlers} could not be followed" if unfollowed_in(state) else ""
    return " and ".join(reason for reason in (unfollowed, unfinished_check(state)) if reason)


def _verdict(result: FixResult) -> str:
    state = result.state
    if not state.plans:
        if why := not_an_all_clear(state, "some handler references"):
            return f"**Not fixed**: no call sites found, but {why}; see the notes."
        return "Nothing to fix: no affected call sites."
    unfinished = unfinished_check(state)
    rest = f"{unfinished}, so an affected call may be missing; see the notes."
    if state.verification is None:
        verdict = "**Not verified**: no call site could be rewritten automatically"
        return f"{verdict}, and {rest}" if unfinished else f"{verdict}."
    if not state.verification.passed:
        return f"**Not verified**, and {rest}" if unfinished else "**Not verified**"
    return f"**Verified**, but {rest}" if unfinished else "**Verified**"


def _change_section(result: FixResult, plan: MigrationPlan) -> list[str]:
    event = next((e for e in result.state.events if e.change_id == plan.change_id), None)
    outcomes: dict[tuple[str, int, int], SiteOutcome] = {}
    if result.state.patch is not None:
        outcomes = {
            (o.file, o.line, o.column): o
            for o in result.state.patch.outcomes
            if o.change_id == plan.change_id
        }
    lines = [f"### `{plan.change_id}`", ""]
    if event is not None:
        meta = f"{event.operation} · fixability `{event.fixability}`"
        if event.sunset_at:
            meta += f" · sunset {event.sunset_at.isoformat()}"
        lines += [shown_summary(result.state, event), "", meta, ""]
        if event.guidance:
            lines += [f"> {event.guidance.strip()}", ""]
    lines += [f"Strategy: `{plan.strategy}` ({_cell(plan.reason)})", ""]
    if plan.instructions:
        lines += ["Planner steps:", "", *(f"- {_cell(i)}" for i in plan.instructions), ""]
    lines += ["| Call site | Client | Status | Detail |", "|---|---|---|---|"]
    for site in plan.sites:
        outcome = outcomes.get((site.file, site.line, site.column))
        status = outcome.status if outcome else "not changed"
        detail = _cell(outcome.detail) if outcome else ""
        lines.append(
            f"| {site.file}:{site.line}:{site.column} | {site.client} | {status} | {detail} |"
        )
    for site in plan.escalated:
        lines.append(
            f"| {site.file}:{site.line}:{site.column} | {site.client} | escalated | needs a human |"
        )
    return [*lines, ""]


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


def _checks_section(checks: list[CheckResult]) -> list[str]:
    lines = ["## Verification", "", "| Check | Status | Summary |", "|---|---|---|"]
    lines += [f"| {c.name} | {c.status} | {_cell(c.summary)} |" for c in checks]
    lines.append("")
    for check in checks:
        if check.details:
            lines += [f"**{check.name}**", ""]
            lines += [f"- {_cell(d)}" for d in check.details]
            lines.append("")
    return lines


def render_report(result: FixResult) -> str:
    state = result.state
    lines = [f"# apimend report: {result.release_id}", "", _verdict(result), ""]
    if result.branch and result.commit:
        lines += [f"Branch: `{result.branch}` ({result.commit[:12]})", ""]
    elif result.commit_error:
        lines += [f"Branch not created: {_cell(result.commit_error)}", ""]
    elif state.plans:
        lines += ["No branch created.", ""]
    if state.plans:
        lines += ["## Changes", ""]
        for plan in state.plans:
            lines += _change_section(result, plan)
    report = state.verification
    if report is not None:
        lines += _checks_section(report.checks)
        if report.contract_violations:
            lines += [f"## Contract violations ({result.to_version} spec)", ""]
            lines += [f"- `{v.method} {v.path}`: {v.message}" for v in report.contract_violations]
            lines.append("")
        if report.objections:
            lines += ["## Critic objections", ""]
            lines += [
                f"- {_cell(o.file or '?')}:{o.line or '?'}: {_cell(o.problem)}"
                for o in report.objections
            ]
            lines.append("")
    lines += _repair_section(state)
    if state.notes:
        lines += ["## Notes", "", *(f"- {_cell(n)}" for n in state.notes), ""]
    if state.patch is not None and state.patch.diff:
        guard = report.check("secret_guard") if report else None
        lines += ["## Diff", ""]
        if guard is not None and guard.status == "failed":
            lines += ["The diff is withheld because the secret guard blocked it.", ""]
        else:
            lines += ["```diff", state.patch.diff.rstrip("\n"), "```", ""]
    return "\n".join(lines)


def render_summary(result: RunResult, *, planned: WritePlan | None = None) -> str:
    """The GitHub Actions job summary: one row per change, with what was opened. With
    `planned` (a `prepare` run, nothing opened yet), the changes the plan delivers show
    `(planned)` where a URL would be."""
    links: dict[str, str] = dict(result.duplicates)
    if planned is not None:
        for item in (*planned.pull_requests, *planned.issues):
            for change_id in item.change_ids:
                links[change_id] = "(planned)"
    for delivery, item in result.opened:
        for change_id in delivery.change_ids:
            links[change_id] = item.url
    lines = [f"## apimend: {result.release_id}", ""]
    decisions = result.state.decisions
    if not decisions:
        lines += ["Nothing to do for this repository.", ""]
    else:
        lines += ["| Change | Action | Why | Link |", "|---|---|---|---|"]
        lines += [
            f"| `{d.change_id}` | {d.action} | {memory_line('; '.join(d.reasons))} "
            f"| {links.get(d.change_id, '')} |"
            for d in decisions
        ]
        lines.append("")
    report = result.state.verification
    if report is not None:
        lines += ["### Verification", "", "| Check | Status | Summary |", "|---|---|---|"]
        lines += [f"| {c.name} | {c.status} | {_cell(c.summary)} |" for c in report.checks]
        lines.append("")
    lines += _opportunities_section(result, links)
    if planned is not None and planned.digest is not None:
        lines += ["Digest issue: (planned)", ""]
    if result.notes:
        lines += ["### Memory", "", *(f"- {memory_line(note)}" for note in result.notes), ""]
    return "\n".join(lines)


def render_opened(result: RunResult) -> str:
    """The publish job's summary section: what it opened, with URLs."""
    lines = [f"## apimend: {result.release_id}: opened", ""]
    for delivery, item in result.opened:
        kind = "issue"
        if delivery.kind == "pull_request":
            kind = "draft PR" if delivery.draft else "PR"
        lines.append(f"- {kind}: {item.url}")
    if result.digest is not None and result.digest.state == "open":
        lines.append(f"- digest issue: {result.digest.url}")
    if not result.opened and (result.digest is None or result.digest.state != "open"):
        lines.append("Nothing opened.")
    lines.append("")
    if result.notes:
        lines += ["### Memory", "", *(f"- {memory_line(note)}" for note in result.notes), ""]
    return "\n".join(lines)


def _opportunities_section(result: RunResult, links: dict[str, str]) -> list[str]:
    """Each feature change's decision, then the digest issue's link, or why it was not
    updated (a closed digest is left alone)."""
    if not result.feature_decisions:
        return []
    lines = ["### API opportunities", "", "| Feature | Action | Why | Link |", "|---|---|---|---|"]
    lines += [
        f"| `{d.change_id}` | {d.action} | {memory_line('; '.join(d.reasons))} "
        f"| {links.get(d.change_id, '')} |"
        for d in result.feature_decisions
    ]
    lines.append("")
    if result.feature_branch is not None:
        lines += [f"Feature PR branch: `{_cell(result.feature_branch)}`", ""]
    digest = result.digest
    if digest is not None and digest.state == "closed":
        lines += [memory_line(f"digest issue #{digest.number} is closed; not updated"), ""]
    elif digest is not None:
        lines += [f"Digest issue: {digest.url}", ""]
    return lines
