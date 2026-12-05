"""Content digest of a manifest change, used by dedup to detect edited change text."""

from __future__ import annotations

import hashlib
import json

from apimend.registry.schema import Change


def change_digest(change: Change) -> str:
    """First 16 hex chars of sha256 over the canonical JSON of the change.

    Fields left at their default are excluded, so adding a new optional field with a
    default to `Change` later does not change the digest of every published change.
    """
    payload = json.dumps(
        change.model_dump(mode="json", by_alias=True, exclude_defaults=True),
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
