"""Feature changes in GitHub mode (spec §7): the manifest split, the feature analysis
and routing, the digest issue, piggyback notes and the feature branch."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Literal

from apimend.agents.liaison import Opportunity, render_digest
from apimend.agents.watcher import StaticWatcher
from apimend.errors import GitHubError, ToolError
from apimend.log import get_logger
from apimend.memory.digest import adopted_changes, merge_digest
from apimend.models import (
    Action,
    Autonomy,
    Decision,
    Patch,
    RepoMemory,
    RunState,
    Stage,
)
from apimend.models.memory import (
    DIGEST_SITE_LIMIT,
    DIGEST_TEXT_LIMIT,
    MAX_DIGEST_SITES,
    DigestEntry,
    DigestIssue,
    DigestState,
)
from apimend.orchestrator.memory_run import free_branch
from apimend.orchestrator.pipeline import Pipeline
from apimend.orchestrator.policy import route_feature
from apimend.orchestrator.stages import Stages
from apimend.registry.digest import change_digest
from apimend.registry.schema import Change, Manifest
from apimend.tools.github import DIGEST_TITLE, GitHubClient

_log = get_logger("apimend.orchestrator.features")

Adoption = Literal["off", "digest", "pr"]

# Feature decisions that list the feature somewhere: a piggyback note can name them.
_NOTED: tuple[Action, ...] = ("report", "digest", "draft_pr", "pr")


def _is_migration(change: Change) -> bool:
    """A feature that replaces another change migrates like any other change."""
    if change.category != "feature":
        return True
    return change.adoption is not None and change.adoption.replaces is not None


def _subset(manifest: Manifest, changes: list[Change]) -> Manifest | None:
    """`manifest` limited to `changes`, or `None` when that is empty (`Manifest.changes`
    needs one). `model_copy` skips validation, which is safe: a subset of a valid
    manifest keeps its release, provider and unique, scoped ids."""
    if not changes:
        return None
    return manifest.model_copy(update={"changes": changes})


def split_manifest(manifest: Manifest) -> tuple[Manifest | None, Manifest | None]:
    """(migration changes, feature changes); a side with no changes is `None`."""
    migrations = [c for c in manifest.changes if _is_migration(c)]
    features = [c for c in manifest.changes if not _is_migration(c)]
    return _subset(manifest, migrations), _subset(manifest, features)


def without(manifest: Manifest, change_ids: Collection[str]) -> Manifest | None:
    """`manifest` minus `change_ids`, or `None` when nothing is left."""
    return _subset(manifest, [c for c in manifest.changes if c.id not in change_ids])


async def feature_branch(gh: GitHubClient, repo: Path, release: str) -> str:
    """`apimend/<release>-features`, else `-features-r<N>` from 2: the first name free
    locally and on GitHub. Old branches are never deleted."""
    return await free_branch(gh, repo, release, False, suffix="-features", probe_base=True)


async def analyze_features(
    manifest: Manifest, stages: Stages, workspace: Path, repo: Path
) -> RunState:
    """Watcher plus Analyst over the feature changes (decision 1): read-only, on the
    migration worktree before the migration pass. The stages are the run's, so its LLM
    budget covers this pass too."""
    pipeline = Pipeline(watcher=StaticWatcher(manifest), analyst=stages.analyst)
    start = RunState(repo=repo, workspace=workspace)
    return await pipeline.run(start, stop_after=Stage.ANALYZED)


def route_features(
    features: Manifest,
    state: RunState | None,
    *,
    handled: Mapping[str, str],
    adoption: Adoption,
    autonomy: Autonomy,
) -> list[Decision]:
    """One decision per feature change, in manifest order. A change in `handled`
    (change id -> why: an open or merged apimend PR lists it) is skipped with that
    reason; `adoption: off` skips every feature without analysing it; the rest are
    routed by `route_feature` from `state`'s analysis."""
    events = {e.change_id: e for e in state.events} if state is not None else {}
    sites = {r.change_id: len(r.call_sites) for r in state.impacts} if state is not None else {}
    decisions: list[Decision] = []
    for change in features.changes:
        if change.id in handled:
            decisions.append(
                Decision(change_id=change.id, action="skip", reasons=[handled[change.id]])
            )
        elif adoption == "off":
            decisions.append(
                Decision(change_id=change.id, action="skip", reasons=["adoption `off`"])
            )
        elif change.id not in events:
            raise ToolError(f"feature {change.id} was not analysed")
        else:
            decisions.append(
                route_feature(
                    events[change.id],
                    call_sites=sites.get(change.id, 0),
                    adoption=adoption,
                    autonomy=autonomy,
                )
            )
    return decisions


def to_digest(decisions: Sequence[Decision]) -> list[Decision]:
    """Spec §7.1: a feature never opens an issue, and one that gets no verified feature
    PR is listed in the digest instead. The feature pass (`adoption: pr`) runs before
    this over the `draft_pr`/`pr` candidates; what it leaves lands here."""
    out: list[Decision] = []
    for decision in decisions:
        if decision.action in ("issue", "draft_pr", "pr"):
            decision = Decision(
                change_id=decision.change_id,
                action="digest",
                reasons=[*decision.reasons, "no feature PR: listed in the digest"],
            )
        out.append(decision)
    return out


def _line(text: str, limit: int) -> str:
    """`text` as one line of at most `limit` characters (the digest's text caps)."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _benefit(change: Change) -> str:
    return change.adoption.benefit if change.adoption is not None else change.summary


def digest_entries(
    state: RunState, manifest: Manifest, decisions: Sequence[Decision], run_id: str
) -> list[DigestEntry]:
    """One digest entry per `digest` decision. `benefit` and `suggest_when` come from
    the change's `adoption` block (else `summary` and ""); sites are `file:line` from
    the impact report, deduplicated, at most `MAX_DIGEST_SITES`."""
    changes = {c.id: c for c in manifest.changes}
    impacts = {r.change_id: r for r in state.impacts}
    entries: list[DigestEntry] = []
    for decision in decisions:
        if decision.action != "digest":
            continue
        change = changes[decision.change_id]
        impact = impacts.get(change.id)
        sites: list[str] = []
        for site in impact.call_sites if impact is not None else []:
            text = _line(f"{site.file}:{site.line}", DIGEST_SITE_LIMIT)
            if text not in sites:
                sites.append(text)
        adoption = change.adoption
        entries.append(
            DigestEntry(
                change_id=change.id,
                provider=manifest.provider.id,
                release=manifest.release.id,
                published=manifest.release.published.isoformat(),
                change_digest=change_digest(change),
                summary=_line(change.summary, DIGEST_TEXT_LIMIT),
                benefit=_line(_benefit(change), DIGEST_TEXT_LIMIT),
                suggest_when=_line(adoption.suggest_when, DIGEST_TEXT_LIMIT) if adoption else "",
                sites=sites[:MAX_DIGEST_SITES],
                first_seen_run=run_id,
            )
        )
    return entries


def opportunities_for(
    patch: Patch, state: RunState, manifest: Manifest, decisions: Sequence[Decision]
) -> list[Opportunity]:
    """Decision 5: the features (not skipped) with a call site at the (file, line) of an
    applied migration edit, in manifest order. Both coordinates are pre-edit. Under
    `adoption: off` every feature is skipped, so there are none."""
    applied = {(o.file, o.line) for o in patch.outcomes if o.status == "applied"}
    noted = {d.change_id for d in decisions if d.action in _NOTED}
    sites = {r.change_id: {(s.file, s.line) for s in r.call_sites} for r in state.impacts}
    return [
        Opportunity(change_id=c.id, summary=c.summary, benefit=_benefit(c))
        for c in manifest.changes
        if c.id in noted and sites.get(c.id, set()) & applied
    ]


async def publish_digest(
    gh: GitHubClient,
    issue: DigestIssue | None,
    memory: RepoMemory,
    entries: Sequence[DigestEntry],
    *,
    release: str,
    released: Collection[str],
    notes: list[str],
) -> tuple[DigestState | None, DigestIssue | None]:
    """Merge this run's entries into the digest and bring the digest issue up to date.

    `issue` is the chosen digest issue, already applied to `memory.digest`. `memory` is
    the run's memory after its openings (for "adopted in #N"). Returns the digest state
    to store in memory (None: leave `memory.digest` alone) and the digest issue as it
    stands after the run. A closed issue is never written; an issue memory knows but
    GitHub no longer lists is never replaced; a new issue is opened only when there is
    none at all and there is something to list."""
    current = memory.digest
    if not entries and current is None:
        return None, None
    merged = merge_digest(
        current, entries, release=release, released=released, adopted=adopted_changes(memory)
    )
    if merged.number is not None and (issue is None or issue.state == "closed"):
        if merged.state == "closed":
            notes.append(f"digest issue #{merged.number} is closed; not updated")
        else:
            notes.append(f"digest issue #{merged.number} not found; not updated")
        return merged, issue
    if issue is None and not merged.entries:
        return None, None
    if issue is not None and issue.digest is None:
        notes.append(
            f"digest issue #{issue.number}: data block unreadable; "
            "rewritten from memory and this run"
        )
    # The block leaves out number and state: GitHub holds both, and a body that does
    # not depend on them stays byte-identical when nothing else changed.
    body, shown = render_digest(merged.model_copy(update={"number": None, "state": "open"}))
    try:
        if issue is None:
            created = await gh.open_issue(title=DIGEST_TITLE, body=body)
            number, url = created.number, created.url
        else:
            number, url = issue.number, issue.url
            if body != issue.body:
                await gh.update_issue_body(issue.number, body)
    except GitHubError as exc:
        # The run's PR and issue are already open: keep them and memory, note the rest.
        notes.append(f"digest issue not updated ({exc})")
        return None, issue
    stored = shown.model_copy(update={"number": number, "state": "open"})
    _log.info("features.digest", number=number, entries=len(stored.entries))
    return stored, DigestIssue(number=number, state="open", url=url, body=body, digest=stored)
