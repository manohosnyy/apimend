"""Watcher: decides which API changes are real and relevant.

`StaticWatcher` is the deterministic version used until S6: every change in a
hand-written manifest becomes a `ChangeEvent`. It implements the `Watcher` protocol
from `apimend.orchestrator.interface` structurally (agents never import the orchestrator).
"""

from __future__ import annotations

from apimend.models import ChangeEvent, RenameFieldSpec, RunState
from apimend.registry.schema import Change, Manifest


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
            transforms=[
                RenameFieldSpec(from_pointer=t.rename_field.from_, to_pointer=t.rename_field.to)
                for t in change.migration.transforms
            ],
            guidance=change.migration.guidance,
        )
