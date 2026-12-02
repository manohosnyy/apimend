"""Cross-checks between a manifest and the OpenAPI spec it points into."""

from __future__ import annotations

from collections.abc import Collection

from apimend.models import OperationRef
from apimend.registry.schema import Manifest


def missing_operation_targets(
    manifest: Manifest, operations: Collection[OperationRef]
) -> list[str]:
    """One message per change whose target operation is not among `operations`."""
    return [
        f"{change.id}: {change.target.ref} not in spec"
        for change in manifest.changes
        if change.target.ref not in operations
    ]
