from __future__ import annotations

import asyncio
import re
from pathlib import Path

from apimend.agents.watcher import StaticWatcher
from apimend.models import RunState
from apimend.registry.digest import change_digest
from apimend.registry.loader import load_manifest

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"


def test_digest_is_stable_and_16_hex() -> None:
    change = load_manifest(MANIFEST).changes[0]
    assert change_digest(change) == change_digest(change.model_copy())
    assert re.fullmatch(r"[0-9a-f]{16}", change_digest(change))


def test_any_field_change_changes_the_digest() -> None:
    change = load_manifest(MANIFEST).changes[0]
    assert change_digest(change) != change_digest(change.model_copy(update={"summary": "x"}))


def test_static_watcher_sets_content_digest() -> None:
    manifest = load_manifest(MANIFEST)
    events = asyncio.run(StaticWatcher(manifest).watch(RunState(repo=Path("."))))
    assert events[0].content_digest == change_digest(manifest.changes[0])
