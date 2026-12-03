"""Draft a `generated` manifest for one provider release (design §9).

resolve both spec versions → fetch changelogs → oasdiff → skeleton → LLM Watcher
(optional) → registry checks. Writing the YAML is separate (`write_manifest`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from apimend.agents.watcher import DraftInputs, LLMWatcher, draft_skeleton
from apimend.errors import ManifestError, ToolError
from apimend.log import get_logger
from apimend.registry.kinds import KindRegistry
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.registry.validation import SpecPair, validate_manifest
from apimend.tools.openapi_diff import OASDIFF_VERSION, diff_specs, oasdiff_version
from apimend.tools.openapi_spec import load_spec_document
from apimend.tools.sources import (
    Fetcher,
    ProviderSource,
    changelog_urls_for,
    fetch_changelog,
    resolve_spec,
)

_log = get_logger("apimend.orchestrator.drafting")


@dataclass
class DraftResult:
    manifest: Manifest
    notes: list[str] = field(default_factory=list[str])


async def draft_release(
    source: ProviderSource,
    from_arg: str,
    to_arg: str,
    *,
    fetcher: Fetcher,
    kinds: KindRegistry,
    watcher: LLMWatcher | None,
    only: Sequence[str] = (),
    extra_changelogs: Sequence[str] = (),
    published: date,
    refresh: bool = False,
) -> DraftResult:
    """A validated draft manifest for `from_arg` → `to_arg` (`<version>[@ref]` each).
    A changelog page that can't be fetched is a note; anything else that fails raises."""
    from_spec = await resolve_spec(fetcher, source, from_arg, refresh=refresh)
    to_spec = await resolve_spec(fetcher, source, to_arg, refresh=refresh)
    notes: list[str] = []

    changelogs: dict[str, str] = {}
    urls = dict.fromkeys([*changelog_urls_for(source, to_spec.version), *extra_changelogs])
    for url in urls:
        try:
            changelogs[url] = await fetch_changelog(
                fetcher, url, provider=source.id, version=to_spec.version, refresh=refresh
            )
        except ToolError as exc:
            notes.append(f"changelog {url} not fetched: {exc}")

    installed = await oasdiff_version()
    if installed != OASDIFF_VERSION:
        notes.append(
            f"oasdiff {installed} is installed; drafts are checked against the pinned "
            f"{OASDIFF_VERSION} check list"
        )
    entries = await diff_specs(from_spec.path, to_spec.path)
    _log.info("drafting.diff", provider=source.id, entries=len(entries))

    inputs = DraftInputs(
        source=source,
        from_spec=from_spec,
        to_spec=to_spec,
        changelog_urls=tuple(changelogs),
        published=published,
        only=tuple(only),
    )
    manifest, skeleton_notes = draft_skeleton(inputs, entries, kinds)
    notes += skeleton_notes
    specs = SpecPair(
        from_document=load_spec_document(from_spec.path),
        to_document=load_spec_document(to_spec.path),
    )
    if watcher is None:
        notes.append("no watcher model: skeleton only")
    else:
        manifest, watcher_notes = await watcher.enrich(
            manifest, specs=specs, changelogs=changelogs, only=only
        )
        notes += watcher_notes

    problems = validate_manifest(manifest, kinds=kinds, specs=specs, known_change_ids=())
    if problems:  # every change was validated on the way in: this is a bug
        raise ManifestError("the draft fails registry checks: " + "; ".join(problems[:5]))
    return DraftResult(manifest=manifest, notes=notes)


def draft_path(out_dir: Path, provider_id: str, to_version: str) -> Path:
    """Where `write_manifest` puts the draft of `<provider>-<to_version>`."""
    return out_dir / provider_id / f"{provider_id}-{to_version}.yaml"


def refuse_existing(path: Path) -> None:
    """Checked before drafting too, so a model run is never paid for and then discarded."""
    if path.exists():
        raise ManifestError(f"{path} exists; remove it or pass another --out")


def write_manifest(manifest: Manifest, out_dir: Path) -> Path:
    """Write `<out>/<provider>/<release id>.yaml` (never overwriting) and load it back."""
    path = out_dir / manifest.provider.id / f"{manifest.release.id}.yaml"
    refuse_existing(path)
    data = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        handle.write(text)
    return path if load_manifest(path) == manifest else _mismatch(path)


def _mismatch(path: Path) -> Path:
    raise ManifestError(f"{path} does not load back as the draft that was written")
