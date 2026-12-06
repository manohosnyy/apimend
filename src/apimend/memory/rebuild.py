"""Rebuild repo memory from GitHub alone (design: spec §5.3)."""

from __future__ import annotations

from collections.abc import Sequence

from apimend.memory.sync import apply_tracked
from apimend.models.memory import DigestIssue, RepoMemory, TrackedItem


def rebuild(tracked: Sequence[TrackedItem], digest: DigestIssue | None = None) -> RepoMemory:
    """Memory is derivable from the PR/issue metadata, so a lost or corrupt file is not fatal."""
    return apply_tracked(RepoMemory(), tracked, digest).memory
