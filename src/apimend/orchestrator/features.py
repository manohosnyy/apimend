"""Feature changes in GitHub mode (spec §7.1): the manifest split and the feature branch."""

from __future__ import annotations

from pathlib import Path

from apimend.orchestrator.memory_run import free_branch
from apimend.registry.schema import Change, Manifest
from apimend.tools.github import GitHubClient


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


async def feature_branch(gh: GitHubClient, repo: Path, release: str) -> str:
    """`apimend/<release>-features`, else `-features-r<N>` from 2: the first name free
    locally and on GitHub. Old branches are never deleted."""
    return await free_branch(gh, repo, release, False, suffix="-features", probe_base=True)
