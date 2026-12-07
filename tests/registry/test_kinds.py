from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from apimend.errors import ManifestError
from apimend.models import ChangeEvent, Fixability, OperationRef
from apimend.registry import kinds as kinds_module
from apimend.registry.kinds import collisions, load_kinds, needs_admin
from apimend.registry.loader import load_manifest

PROVIDERS = Path(__file__).resolve().parents[2] / "src/apimend/registry/providers"

SPEC_KINDS = {
    "default-value-changed",
    "error-code-added",
    "error-code-removed",
    "error-semantics-changed",
    "rate-limit-changed",
    "ordering-changed",
    "pagination-changed",
    "webhook-payload-changed",
    "webhook-event-renamed",
    "webhook-event-removed",
    "webhook-event-added",
    "webhook-signature-changed",
    "auth-header-format-changed",
    "auth-scope-required",
    "credential-format-changed",
    "auth-flow-changed",
    "api-version-released",
    "api-version-sunset",
    "base-url-changed",
    "sdk-symbol-renamed",
    "sdk-symbol-removed",
    "sdk-signature-changed",
    "sdk-package-renamed",
}


def test_registry_kinds_are_the_23_from_the_spec() -> None:
    assert set(load_kinds().registry_kinds) == SPEC_KINDS


def test_spot_values() -> None:
    registry = load_kinds()
    rate = registry.registry_kind("rate-limit-changed")
    assert rate is not None
    assert (rate.group, rate.max_fixability) == ("behavioral", "report_only")
    auth = registry.registry_kind("auth-flow-changed")
    assert auth is not None
    assert auth.max_fixability == "assisted"
    added = registry.registry_kind("webhook-event-added")
    assert added is not None
    assert added.max_fixability is None
    assert added.default_category == "feature"
    pagination = registry.registry_kind("pagination-changed")
    assert pagination is not None
    assert pagination.example_ref == "acmepay/2027-03-01/list-charges-paginated"
    assert registry.registry_kind("request-property-removed") is None


def test_no_collisions_with_oasdiff() -> None:
    assert collisions(load_kinds()) == []


def test_oasdiff_list_is_pinned() -> None:
    registry = load_kinds()
    assert registry.oasdiff_version == "1.41.0"
    assert len(registry.oasdiff_checks) == 792
    assert "request-property-removed" in registry.oasdiff_checks
    assert registry.is_known("request-property-removed")
    assert registry.is_known("rate-limit-changed")
    assert not registry.is_known("made-up-kind")


def test_acmepay_kinds_are_known() -> None:
    registry = load_kinds()
    for path in sorted(PROVIDERS.glob("*/*.yaml")):
        for change in load_manifest(path).changes:
            assert registry.is_known(change.kind), (path.name, change.kind)


def _write(path: Path, data: object) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


_KIND = {
    "kind": "rate-limit-changed",
    "group": "behavioral",
    "description": "Limits changed.",
    "default_category": "behavioral",
    "max_fixability": "report_only",
}
_CHECKS = {
    "oasdiff_version": "1.41.0",
    "checks": [{"id": "a", "level": "info", "description": "d"}],
}


def test_duplicate_kind_is_an_error(tmp_path: Path) -> None:
    kinds_path = _write(tmp_path / "kinds.yaml", {"kinds": [_KIND, _KIND]})
    checks_path = _write(tmp_path / "checks.yaml", _CHECKS)
    with pytest.raises(ManifestError, match=r"kinds\.yaml.*rate-limit-changed"):
        kinds_module._load(kinds_path, checks_path)  # pyright: ignore[reportPrivateUsage]


def test_malformed_file_names_it(tmp_path: Path) -> None:
    kinds_path = _write(tmp_path / "kinds.yaml", {"kinds": [{**_KIND, "group": "nope"}]})
    checks_path = _write(tmp_path / "checks.yaml", _CHECKS)
    with pytest.raises(ManifestError, match=r"kinds\.yaml"):
        kinds_module._load(kinds_path, checks_path)  # pyright: ignore[reportPrivateUsage]


def test_deprecated_kind_needs_replaced_by(tmp_path: Path) -> None:
    kinds_path = _write(tmp_path / "kinds.yaml", {"kinds": [{**_KIND, "deprecated": True}]})
    checks_path = _write(tmp_path / "checks.yaml", _CHECKS)
    with pytest.raises(ManifestError, match="replaced_by"):
        kinds_module._load(kinds_path, checks_path)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize(
    ("kind", "fixability", "admin"),
    [
        ("auth-scope-required", "auto", True),  # the kind's ceiling is report_only
        ("credential-format-changed", "report_only", True),
        ("credential-format-changed", "assisted", False),
        ("auth-header-format-changed", "auto", False),
        ("rate-limit-changed", "auto", False),  # report_only, but not an auth kind
        ("request-property-removed", "report_only", False),  # an oasdiff id
    ],
)
def test_needs_admin_is_report_only_auth_kinds(
    kind: str, fixability: Fixability, admin: bool
) -> None:
    event = ChangeEvent(
        change_id="acmepay/2026-11-01/x",
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind=kind,
        category="breaking",
        severity="error",
        operation=OperationRef(method="POST", path="/v1/charges"),
        location="request.body",
        pointer="/x",
        fixability=fixability,
        provenance="community",
        summary="x",
    )

    assert needs_admin(event) is admin
