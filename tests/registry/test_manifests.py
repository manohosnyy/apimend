"""Every manifest in the registry loads, and its targets exist in its `from_version` spec."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.errors import ManifestError
from apimend.models import OperationRef
from apimend.registry.loader import load_manifest
from apimend.registry.validation import missing_operation_targets
from apimend.tools.openapi_spec import load_spec

PROVIDERS = Path(__file__).resolve().parents[2] / "src" / "apimend" / "registry" / "providers"
MANIFESTS = sorted(PROVIDERS.rglob("*.yaml"))
ACMEPAY = PROVIDERS / "acmepay" / "acmepay-2026-11-01.yaml"


def test_registry_is_not_empty() -> None:
    assert ACMEPAY in MANIFESTS


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.name)
def test_manifest_loads(path: Path) -> None:
    manifest = load_manifest(path)

    assert path.stem == manifest.release.id
    assert path.parent.name == manifest.provider.id


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.name)
def test_targets_exist_in_from_version_spec(path: Path, fixtures_dir: Path) -> None:
    manifest = load_manifest(path)
    # Until S6 fetches real specs, each provider's specs are checked-in fixtures.
    spec_path = (
        fixtures_dir / manifest.provider.id / f"openapi-{manifest.release.from_version}.json"
    )

    assert missing_operation_targets(manifest, load_spec(spec_path).operations) == []


def test_missing_target_is_reported() -> None:
    manifest = load_manifest(ACMEPAY)

    assert missing_operation_targets(
        manifest, {OperationRef(method="GET", path="/v1/charges")}
    ) == ["acmepay/2026-11-01/charges-source-renamed: POST /v1/charges not in spec"]


@pytest.mark.parametrize(
    ("name", "content", "also"),
    [
        ("missing.yaml", None, None),
        ("unclosed.yaml", "a: [unclosed\n", None),
        ("list.yaml", "- just a list\n", None),
        ("invalid.yaml", "manifest: 0.3.0\nprovider: {}\nrelease: {}\n", "changes"),
    ],
)
def test_loader_errors_name_the_file(
    tmp_path: Path, name: str, content: str | None, also: str | None
) -> None:
    path = tmp_path / name
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(ManifestError, match=name) as info:
        load_manifest(path)
    if also:
        assert also in str(info.value)
