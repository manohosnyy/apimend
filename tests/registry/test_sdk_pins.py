"""The bundled `sdk-pins.yaml`."""

from __future__ import annotations

import asyncio
import importlib.util
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

from apimend import cli
from apimend.errors import ManifestError
from apimend.registry.loader import load_manifest, registry_ids
from apimend.registry.sdk_pins import load_sdk_pins, parse_sdk_pins
from apimend.tools.pinned_versions import VERSION_PATTERN, next_release

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "src/apimend/registry/sdk-pins.yaml"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sdk_pins", ROOT / "scripts/update_sdk_pins.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("release", "api_version"),
    [
        # Read from stripe-python's source at these tags.
        ("6.0.0", "2023-08-16"),
        ("12.5.2", "2025-08-27.basil"),
        ("14.3.0", "2026-01-28.clover"),
        ("14.4.1", "2026-02-25.clover"),
        ("15.6.2", "2026-08-26.dahlia"),
        ("17.0.0", "2026-10-28.endive"),  # a new major that kept the version
        ("17.2.0", "2026-12-16.endive"),
    ],
)
def test_what_stripe_python_releases_send(release: str, api_version: str) -> None:
    [stripe] = load_sdk_pins()

    assert (stripe.provider, stripe.package) == ("stripe", "stripe")
    assert stripe.api_version(release) == (api_version, None)


def test_every_row_is_a_version_detect_can_use() -> None:
    [stripe] = load_sdk_pins()
    assert all(VERSION_PATTERN.match(p.api_version) for p in stripe.pins)


def test_every_bundled_stripe_release_starts_where_some_sdk_does() -> None:
    [stripe] = load_sdk_pins()
    sent = {p.api_version for p in stripe.pins}
    starts = {
        manifest.release.from_version
        for path in registry_ids().values()
        if (manifest := load_manifest(path)).provider.id == "stripe"
    }
    assert starts
    assert starts <= sent


def test_also_from_is_every_other_version_of_the_starting_named_release() -> None:
    [stripe] = load_sdk_pins()
    releases = [
        manifest.release
        for path in registry_ids().values()
        if (manifest := load_manifest(path)).provider.id == "stripe"
    ]

    for release in releases:
        name = release.from_version.partition(".")[2]
        same = [p.api_version for p in stripe.pins if p.api_version.endswith(f".{name}")]
        assert [*release.also_from, release.from_version] == same
    assert [len(r.also_from) for r in releases] == [5, 5, 5]


def test_eighteen_of_the_sdk_versions_have_a_next_release() -> None:
    [stripe] = load_sdk_pins()
    releases = [
        r
        for r in cli._bundled_header_releases()  # pyright: ignore[reportPrivateUsage]
        if r.provider == "stripe"
    ]

    chosen = [next_release("stripe", p.api_version, releases)[0] for p in stripe.pins]

    assert Counter(chosen) == {
        "stripe/stripe-2025-09-30.clover": 6,
        "stripe/stripe-2026-03-25.dahlia": 6,
        "stripe/stripe-2026-09-30.endive": 6,
        None: 14,
    }


def test_the_script_writes_the_file_it_would_read() -> None:
    [stripe] = load_sdk_pins()
    assert _script().render(stripe) == DATA.read_text(encoding="utf-8")


@pytest.mark.parametrize("text", ["sdks: 3", "sdks: [", "sdks:\n  - provider: stripe\n"])
def test_an_invalid_table_is_refused(text: str) -> None:
    with pytest.raises(ManifestError):
        parse_sdk_pins(text)


@pytest.mark.integration
def test_the_table_matches_stripe_pythons_source() -> None:
    [stripe] = load_sdk_pins()
    now = asyncio.run(_script().fetch_pins())
    assert now.pins[: len(stripe.pins)] == stripe.pins
