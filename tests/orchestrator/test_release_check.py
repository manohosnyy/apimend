"""`affected_sites`: whether a release a repo is already past still affects its code."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from release_specs import spec_for

from apimend.errors import ManifestError
from apimend.orchestrator.release_check import affected_sites
from apimend.registry.loader import load_manifest, registry_ids
from apimend.tools.openapi_spec import SpecIndex

PAST = Path(__file__).resolve().parents[1] / "fixtures/repos/stripe_past"
ENDIVE = "stripe/stripe-2026-09-30.endive"


def _sites(repo: Path, manifest_id: str) -> int:
    manifest = load_manifest(registry_ids()[manifest_id])
    spec = SpecIndex.from_document(spec_for(manifest))
    return asyncio.run(affected_sites(repo, manifest, spec))


@pytest.mark.parametrize(
    ("manifest_id", "count"),
    [
        ("stripe/stripe-2025-09-30.clover", 0),
        ("stripe/stripe-2026-03-25.dahlia", 0),
        (ENDIVE, 1),
    ],
)
def test_a_call_the_release_broke_counts(manifest_id: str, count: int) -> None:
    assert _sites(PAST, manifest_id) == count


def test_the_version_bump_alone_is_no_effect(tmp_path: Path) -> None:
    """Its sites are where the version is set, or every call: they say nothing of the code."""
    (tmp_path / "pay.py").write_text(
        "import stripe\nstripe.api_version = '2026-08-26.dahlia'\n", encoding="utf-8"
    )

    assert _sites(tmp_path, ENDIVE) == 0


def test_a_call_two_changes_break_counts_once(tmp_path: Path) -> None:
    (tmp_path / "pay.py").write_text(
        "import stripe\n\n\ndef pay(params):\n"
        "    stripe.checkout.Session.create(**params)\n"  # may send any removed field
        "    stripe.checkout.Session.create(payment_method_types=['card'])\n",
        encoding="utf-8",
    )

    assert _sites(tmp_path, ENDIVE) == 2


def test_a_spec_without_the_releases_operations_is_an_error() -> None:
    """Not a false "none of them affects your code"."""
    manifest = load_manifest(registry_ids()[ENDIVE])
    spec = spec_for(manifest)
    spec["paths"] = {}

    with pytest.raises(ManifestError, match="missing from the spec"):
        asyncio.run(affected_sites(PAST, manifest, SpecIndex.from_document(spec)))
