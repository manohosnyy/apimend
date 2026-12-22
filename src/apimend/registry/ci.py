"""Registry CI: every manifest passes manifest spec §9 against the specs it targets.

Pinned specs (`release.from_spec` / `to_spec`) are fetched and sha256-checked; unpinned
manifests read `<spec_dir>/<provider>/openapi-<version>.json` (the fixture layout).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from apimend.errors import ApimendError, ManifestError
from apimend.log import get_logger
from apimend.registry.kinds import load_kinds
from apimend.registry.loader import load_manifest, registry_ids
from apimend.registry.loader import registry_manifests as registry_manifests  # re-export
from apimend.registry.schema import Manifest, SpecPin
from apimend.registry.validation import (
    SpecPair,
    layout_problems,
    release_problems,
    validate_manifest,
)
from apimend.tools.openapi_spec import load_spec_document
from apimend.tools.sources import Fetcher, fetch_pinned_spec

_log = get_logger("apimend.registry.ci")


async def _pinned(
    fetcher: Fetcher, pin: SpecPin, provider: str, version: str, refresh: bool
) -> Path:
    return await fetch_pinned_spec(
        fetcher, pin.url, pin.sha256, provider=provider, version=version, refresh=refresh
    )


async def _specs(
    manifest: Manifest, *, fetcher: Fetcher, spec_dir: Path | None, refresh: bool
) -> SpecPair | None:
    release, provider = manifest.release, manifest.provider.id
    if release.from_spec is not None and release.to_spec is not None:
        from_path = await _pinned(
            fetcher, release.from_spec, provider, release.from_version, refresh
        )
        to_path = await _pinned(fetcher, release.to_spec, provider, release.to_version, refresh)
        return SpecPair(load_spec_document(from_path), load_spec_document(to_path))
    if spec_dir is not None:
        paths = [
            spec_dir / provider / f"openapi-{v}.json"
            for v in (release.from_version, release.to_version)
        ]
        if all(p.is_file() for p in paths):
            return SpecPair(load_spec_document(paths[0]), load_spec_document(paths[1]))
    return None


def _bundled() -> list[Manifest]:
    """Every bundled manifest that loads. One that doesn't is a problem of its own when it
    is among the checked files; it must not hide the others'."""
    manifests: list[Manifest] = []
    for manifest_id, path in registry_ids().items():
        try:
            manifests.append(load_manifest(path))
        except ManifestError as exc:
            _log.warning("registry.unreadable_manifest", id=manifest_id, error=str(exc))
    return manifests


async def check_registry(
    paths: Sequence[Path], *, fetcher: Fetcher, spec_dir: Path | None, refresh: bool = False
) -> list[str]:
    """One line per problem across `paths`; empty when every manifest passes."""
    problems: list[str] = []
    manifests: list[tuple[Path, Manifest]] = []
    for path in paths:
        try:
            manifests.append((path, load_manifest(path)))
        except ManifestError as exc:
            problems.append(str(exc))
    known = {change.id for _, manifest in manifests for change in manifest.changes}
    kinds = load_kinds()
    releases = [m for _, m in manifests] + _bundled()
    for path, manifest in manifests:
        problems += layout_problems(path, manifest)
        problems += release_problems(manifest, releases)
        try:
            specs = await _specs(manifest, fetcher=fetcher, spec_dir=spec_dir, refresh=refresh)
        except ApimendError as exc:
            problems.append(f"{manifest.release.id}: {exc}")
            continue
        if specs is None:
            problems.append(f"{manifest.release.id}: no spec to check targets against")
        problems += validate_manifest(manifest, kinds=kinds, specs=specs, known_change_ids=known)
    return problems
