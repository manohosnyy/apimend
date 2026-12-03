"""Watcher: decides which API changes are real and relevant, and drafts manifests.

`StaticWatcher` turns every change of a manifest into a `ChangeEvent`. It implements
the `Watcher` protocol from `apimend.orchestrator.interface` structurally (agents never
import the orchestrator).

Drafting (design §9): `draft_skeleton` builds a `generated` manifest from oasdiff's
facts alone; `LLMWatcher` may only enrich it, and everything it adds is re-validated.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from apimend.agents.repo_tools import sanitize
from apimend.errors import ManifestError
from apimend.models import (
    AddRequiredFieldSpec,
    BumpVersionSpec,
    ChangeEvent,
    ManualSpec,
    RenameFieldSpec,
    ReplaceOperationSpec,
    RunState,
    TransformSpec,
)
from apimend.registry.kinds import KindRegistry
from apimend.registry.schema import (
    AddRequiredFieldTransform,
    BumpVersionTransform,
    Change,
    Manifest,
    Manual,
    ManualTransform,
    Migration,
    OperationTarget,
    Provider,
    Release,
    RenameFieldTransform,
    ReplaceOperationTransform,
    SpecPin,
    Transform,
    Versioning,
)
from apimend.tools.openapi_diff import MappedChange, OasdiffChange, map_change
from apimend.tools.sources import ProviderSource, ResolvedSpec


class StaticWatcher:
    def __init__(self, manifest: Manifest) -> None:
        self._manifest = manifest

    async def watch(self, state: RunState) -> list[ChangeEvent]:
        return [self._event(change) for change in self._manifest.changes]

    def _event(self, change: Change) -> ChangeEvent:
        manifest = self._manifest
        lifecycle = change.lifecycle
        return ChangeEvent(
            change_id=change.id,
            provider=manifest.provider.id,
            release=manifest.release.id,
            from_version=manifest.release.from_version,
            to_version=manifest.release.to_version,
            kind=change.kind,
            category=change.category,
            severity=change.severity,
            operation=change.target.ref,
            location=change.target.location,
            pointer=change.target.pointer,
            sdk_symbols=list(change.target.sdk_symbols.get("python", [])),
            fixability=change.fixability,
            provenance=manifest.release.provenance,
            summary=change.summary,
            deprecated_at=lifecycle.deprecated_at if lifecycle else None,
            sunset_at=lifecycle.sunset_at if lifecycle else None,
            evidence=list(change.evidence),
            transforms=[_spec(t) for t in change.migration.transforms],
            guidance=change.migration.guidance,
        )


def _spec(transform: Transform) -> TransformSpec:
    """The pipeline's form of one manifest transform."""
    if isinstance(transform, RenameFieldTransform):
        t = transform.rename_field
        return RenameFieldSpec(from_pointer=t.from_, to_pointer=t.to)
    if isinstance(transform, AddRequiredFieldTransform):
        a = transform.add_required_field
        return AddRequiredFieldSpec(pointer=a.pointer, type=a.type, value_hint=a.value_hint)
    if isinstance(transform, ReplaceOperationTransform):
        r = transform.replace_operation
        return ReplaceOperationSpec(
            from_operation=r.from_ref, to_operation=r.to_ref, param_mapping=dict(r.param_mapping)
        )
    if isinstance(transform, BumpVersionTransform):
        b = transform.bump_version
        return BumpVersionSpec(header=b.header, path=b.path, from_version=b.from_, to_version=b.to)
    return ManualSpec(guidance=transform.manual.guidance)


# --- drafting: the deterministic skeleton ------------------------------------------

MAX_DRAFT_CHANGES = 200
SUMMARY_CHARS = 300
GUIDANCE_CHARS = 1_000
MANIFEST_VERSION = "0.3.1"
_SLUG_CHARS = 60


@dataclass(frozen=True)
class DraftInputs:
    source: ProviderSource
    from_spec: ResolvedSpec
    to_spec: ResolvedSpec
    changelog_urls: tuple[str, ...]  # the pages that were fetched
    published: date
    only: tuple[str, ...]  # path prefixes; empty = every path


def slug(kind: str, path: str, pointer: str) -> str:
    """A change id's last segment: lowercase, `[a-z0-9-]`, at most 60 characters."""
    raw = re.sub(r"[^a-z0-9]+", "-", f"{kind}-{path}-{pointer}".lower()).strip("-")
    if len(raw) > _SLUG_CHARS:
        cut = raw[:_SLUG_CHARS]
        raw = cut.rsplit("-", 1)[0] if "-" in cut else cut
    return raw.strip("-") or "change"


def _in_scope(path: str | None, only: Sequence[str]) -> bool:
    return not only or (path is not None and any(path.startswith(p) for p in only))


def _change(
    inputs: DraftInputs, mapped: MappedChange, change_slug: str, kinds: KindRegistry
) -> Change:
    kind = kinds.registry_kind(mapped.kind)
    fixability = "report_only" if kind and kind.max_fixability == "report_only" else "assisted"
    return Change(
        id=f"{inputs.source.id}/{inputs.to_spec.version}/{change_slug}",
        kind=mapped.kind,
        category=mapped.category,
        severity=mapped.severity,
        target=OperationTarget(
            type="operation",
            operation=str(mapped.operation),
            operation_id=mapped.operation_id,
            location=mapped.location,
            pointer=mapped.pointer,
        ),
        fixability=fixability,
        summary=sanitize(mapped.text, SUMMARY_CHARS),
        migration=Migration(
            transforms=[
                ManualTransform(manual=Manual(guidance=sanitize(mapped.text, GUIDANCE_CHARS)))
            ]
        ),
        evidence=[inputs.to_spec.url],
    )


def draft_skeleton(
    inputs: DraftInputs, entries: Sequence[OasdiffChange], kinds: KindRegistry
) -> tuple[Manifest, list[str]]:
    """A `generated` manifest from oasdiff's breaking and deprecation entries (level >= 2)
    under `inputs.only`, one change per (kind, operation, pointer), plus notes on what
    was left out. Raises `ManifestError` when the draft would be empty or too large."""
    skipped: Counter[tuple[str, str]] = Counter()
    unknown: Counter[str] = Counter()
    merged = 0
    seen: set[tuple[str, str, str]] = set()
    mapped_changes: list[MappedChange] = []
    for entry in entries:
        if entry.level < 2 or not _in_scope(entry.path, inputs.only):
            continue
        mapped = map_change(entry)
        if not isinstance(mapped, MappedChange):
            skipped[(mapped.kind, mapped.reason)] += 1
            continue
        if not kinds.is_known(mapped.kind):
            unknown[mapped.kind] += 1
            continue
        key = (mapped.kind, str(mapped.operation), mapped.pointer)
        if key in seen:
            merged += 1
            continue
        seen.add(key)
        mapped_changes.append(mapped)

    from_version, to_version = inputs.from_spec.version, inputs.to_spec.version
    if not mapped_changes:
        raise ManifestError(
            f"no breaking or deprecation changes between {from_version} and {to_version}"
            + (f" under {', '.join(inputs.only)}" if inputs.only else "")
            + " that a manifest can target"
        )
    if len(mapped_changes) > MAX_DRAFT_CHANGES:
        raise ManifestError(
            f"the draft would hold {len(mapped_changes)} changes (at most {MAX_DRAFT_CHANGES}); "
            "narrow it with --only <path-prefix>"
        )

    used: Counter[str] = Counter()
    changes: list[Change] = []
    for mapped in mapped_changes:
        base = slug(mapped.kind, mapped.operation.path, mapped.pointer)
        used[base] += 1
        change_slug = base if used[base] == 1 else f"{base}-{used[base]}"
        changes.append(_change(inputs, mapped, change_slug, kinds))

    source = inputs.source
    manifest = Manifest(
        manifest=MANIFEST_VERSION,
        provider=Provider(
            id=source.id,
            name=source.name,
            spec=source.spec_home,
            versioning=Versioning(scheme=source.versioning_scheme, header=source.versioning_header),
        ),
        release=Release(
            id=f"{source.id}-{to_version}",
            from_version=from_version,
            to_version=to_version,
            published=inputs.published,
            provenance="generated",
            reviewed_by=[],
            sources=list(inputs.changelog_urls),
            from_spec=SpecPin(url=inputs.from_spec.url, sha256=inputs.from_spec.sha256),
            to_spec=SpecPin(url=inputs.to_spec.url, sha256=inputs.to_spec.sha256),
        ),
        changes=changes,
    )
    notes = [f"skipped {n} x {kind} ({reason})" for (kind, reason), n in skipped.items()]
    notes += [
        f"skipped {n} x {kind} (not in the pinned oasdiff {kinds.oasdiff_version} check list)"
        for kind, n in unknown.items()
    ]
    if merged:
        notes.append(f"merged {merged} duplicate oasdiff entries (same kind, operation, pointer)")
    return manifest, notes
