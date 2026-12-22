from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from apimend.agents.watcher import StaticWatcher
from apimend.models import RunState
from apimend.registry.digest import change_digest
from apimend.registry.loader import load_manifest, registry_ids
from apimend.registry.schema import Change, Verification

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


STRIPE = ROOT / "src/apimend/registry/providers/stripe/stripe-2026-09-30.endive.yaml"


def test_digest_golden_value_of_a_real_stripe_change() -> None:
    change = load_manifest(STRIPE).changes[0]
    assert change.id == (
        "stripe/2026-09-30.endive/request-property-became-enum-v1-accounts-account-reject"
    )
    assert change_digest(change) == "978f0dfcc9b29055"  # since its sdk_symbols were added


def test_published_changes_keep_the_digest_of_0_5_4() -> None:
    """A changed digest makes every repo that handled the change get it proposed again."""
    snapshot = ROOT / "tests/fixtures/manifests/change-digests-0.5.4.json"
    published = json.loads(snapshot.read_text(encoding="utf-8"))
    bundled = {
        change.id: change_digest(change)
        for path in registry_ids().values()
        for change in load_manifest(path).changes
    }

    assert len(published) > 50
    assert {i: bundled.get(i) for i in published} == published


class _FutureChange(Change):
    """`Change` as it might look after a later release adds an optional field."""

    reviewed: bool = False


def test_a_new_defaulted_field_does_not_change_the_digest() -> None:
    change = load_manifest(STRIPE).changes[0]
    raw = change.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    future = _FutureChange.model_validate(raw)
    assert change_digest(future) == change_digest(change)
    assert change_digest(future.model_copy(update={"reviewed": True})) != change_digest(change)


def test_explicitly_defaulted_fields_do_not_change_the_digest() -> None:
    change = load_manifest(STRIPE).changes[0]
    raw = change.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    assert "lifecycle" not in raw
    assert "adoption" not in raw
    explicit = Change.model_validate(
        {**raw, "lifecycle": None, "adoption": None, "verification": Verification()}
    )
    assert change_digest(explicit) == change_digest(change)
