"""Every manifest in the registry loads and passes registry CI (manifest spec §9)."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.errors import ManifestError
from apimend.models import OperationRef
from apimend.registry.kinds import load_kinds
from apimend.registry.loader import load_manifest
from apimend.registry.validation import (
    SpecPair,
    layout_problems,
    missing_operation_targets,
    validate_manifest,
)
from apimend.tools.openapi_spec import load_spec_document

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


def _fixture_specs(fixtures_dir: Path, provider: str, versions: list[str]) -> SpecPair | None:
    paths = [fixtures_dir / provider / f"openapi-{v}.json" for v in versions]
    if not all(p.is_file() for p in paths):
        return None  # real-provider manifests check targets in the network job
    return SpecPair(
        from_document=load_spec_document(paths[0]), to_document=load_spec_document(paths[1])
    )


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.name)
def test_registry_ci_passes(path: Path, fixtures_dir: Path) -> None:
    manifest = load_manifest(path)
    known = {change.id for other in MANIFESTS for change in load_manifest(other).changes}
    specs = _fixture_specs(
        fixtures_dir,
        manifest.provider.id,
        [manifest.release.from_version, manifest.release.to_version],
    )

    problems = validate_manifest(manifest, kinds=load_kinds(), specs=specs, known_change_ids=known)

    assert problems == []
    assert layout_problems(path, manifest) == []


def test_acmepay_is_checked_against_its_fixture_specs(fixtures_dir: Path) -> None:
    assert _fixture_specs(fixtures_dir, "acmepay", ["2026-05-01", "2026-11-01"]) is not None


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
