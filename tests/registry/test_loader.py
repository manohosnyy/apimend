from __future__ import annotations

from importlib import resources
from pathlib import Path

import pytest

from apimend.errors import ManifestError
from apimend.registry.loader import registry_ids, resolve_manifest

GITHUB = "github/github-2026-03-10"


def test_registry_ids_cover_bundled_providers() -> None:
    ids = registry_ids()
    root = Path(str(resources.files("apimend.registry") / "providers"))

    assert {
        GITHUB,
        "stripe/stripe-2025-09-30.clover",
        "stripe/stripe-2026-03-25.dahlia",
        "stripe/stripe-2026-09-30.endive",
        "openai/openai-2026-12-01",
        "acmepay/acmepay-2026-11-01",
    } <= set(ids)
    assert all(path.is_file() and root in path.parents for path in ids.values())


def test_resolve_manifest_returns_existing_file(tmp_path: Path) -> None:
    (tmp_path / "m.yml").write_text("x", encoding="utf-8")

    assert resolve_manifest("m.yml", cwd=tmp_path) == (tmp_path / "m.yml").resolve()


def test_resolve_manifest_prefers_existing_file(tmp_path: Path) -> None:
    (tmp_path / "github").mkdir()
    local = tmp_path / "github" / "github-2026-03-10"
    local.write_text("x", encoding="utf-8")

    assert resolve_manifest(GITHUB, cwd=tmp_path) == local.resolve()


def test_resolve_manifest_registry_id() -> None:
    assert resolve_manifest(GITHUB) == registry_ids()[GITHUB]


def test_resolve_manifest_unknown_names_both_readings() -> None:
    with pytest.raises(ManifestError) as info:
        resolve_manifest("apimend/acme.yml")

    message = str(info.value)
    assert "no manifest file apimend/acme.yml" in message
    assert "no registry manifest with that id" in message
    assert GITHUB in message


def test_resolve_manifest_directory_is_not_a_file(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()

    with pytest.raises(ManifestError, match="is not a file"):
        resolve_manifest("d", cwd=tmp_path)


@pytest.mark.parametrize("value", ["../../etc/passwd", "github/../github/github-2026-03-10"])
def test_resolve_manifest_traversal_id_is_unknown(value: str, tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="no registry manifest with that id"):
        resolve_manifest(value, cwd=tmp_path)
