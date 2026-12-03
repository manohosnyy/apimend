"""Watcher: decides which API changes are real and relevant.

`StaticWatcher` is the deterministic version used until S6: every change in a
hand-written manifest becomes a `ChangeEvent`. It implements the `Watcher` protocol
from `apimend.orchestrator.interface` structurally (agents never import the orchestrator).
"""

from __future__ import annotations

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
from apimend.registry.schema import (
    AddRequiredFieldTransform,
    BumpVersionTransform,
    Change,
    Manifest,
    RenameFieldTransform,
    ReplaceOperationTransform,
    Transform,
)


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
