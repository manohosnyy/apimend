"""Cross-checks between a manifest and the OpenAPI spec it points into."""

from __future__ import annotations

from collections.abc import Collection

from apimend.models import OperationRef
from apimend.registry.schema import Manifest, ReplaceOperationTransform


def missing_operation_targets(
    manifest: Manifest, operations: Collection[OperationRef]
) -> list[str]:
    """One message per change whose target operation is not among `operations`."""
    return [
        f"{change.id}: {change.target.ref} not in spec"
        for change in manifest.changes
        if change.target.ref not in operations
    ]


def missing_to_version_targets(
    manifest: Manifest, operations: Collection[OperationRef]
) -> list[str]:
    """Like `missing_operation_targets`, for the to_version spec's `operations`: a change
    whose `replace_operation` moves its target away may lose it, but every replacement
    operation must exist."""
    missing: list[str] = []
    for change in manifest.changes:
        replacements = [
            t.replace_operation
            for t in change.migration.transforms
            if isinstance(t, ReplaceOperationTransform)
        ]
        moved = any(r.from_ref == change.target.ref for r in replacements)
        if change.target.ref not in operations and not moved:
            missing.append(f"{change.id}: {change.target.ref} not in spec")
        missing += [
            f"{change.id}: {r.to_ref} not in spec"
            for r in replacements
            if r.to_ref not in operations
        ]
    return missing
