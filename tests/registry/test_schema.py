from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from apimend.models import OperationRef
from apimend.registry.schema import Manifest, RenameFieldTransform, manifest_json_schema

ACMEPAY_MANIFEST = (
    Path(__file__).resolve().parents[2]
    / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
)

_VALID: dict[str, Any] = {
    "manifest": "0.3.0",
    "provider": {
        "id": "acmepay",
        "name": "AcmePay",
        "spec": "https://api.acmepay.example/openapi.json",
        "versioning": {"scheme": "header", "header": "Acme-Version"},
    },
    "release": {
        "id": "acmepay-2026-11-01",
        "from_version": "2026-05-01",
        "to_version": "2026-11-01",
        "published": "2026-10-15",
        "provenance": "community",
        "sources": ["https://docs.acmepay.example/changelog#2026-11-01"],
    },
    "changes": [
        {
            "id": "acmepay/2026-11-01/charges-source-renamed",
            "kind": "request-property-removed",
            "category": "breaking",
            "severity": "error",
            "target": {
                "type": "operation",
                "operation": "POST /v1/charges",
                "operation_id": "CreateCharge",
                "location": "request.body",
                "pointer": "/source",
                "sdk_symbols": {"python": ["acmepay.Charge.create"]},
            },
            "lifecycle": {"deprecated_at": "2026-05-01", "sunset_at": "2027-05-01"},
            "fixability": "auto",
            "summary": "`source` replaced by `payment_method` on charge creation.",
            "migration": {
                "transforms": [{"rename_field": {"from": "/source", "to": "/payment_method"}}],
                "confidence_hint": "medium",
            },
            "verification": {"contract": True},
            "evidence": ["https://docs.acmepay.example/changelog#2026-11-01"],
        }
    ],
}


def _valid() -> dict[str, Any]:
    return copy.deepcopy(_VALID)


def _change(data: dict[str, Any]) -> dict[str, Any]:
    change: dict[str, Any] = data["changes"][0]
    return change


def test_valid_manifest_parses_and_exposes_the_target_ref() -> None:
    manifest = Manifest.model_validate(_valid())
    change = manifest.changes[0]

    assert change.target.ref == OperationRef(method="POST", path="/v1/charges")
    [transform] = change.migration.transforms
    assert isinstance(transform, RenameFieldTransform)
    assert transform.rename_field.from_ == "/source"
    assert transform.rename_field.to == "/payment_method"


def test_sunset_before_deprecation_is_rejected() -> None:
    data = _valid()
    _change(data)["lifecycle"] = {"deprecated_at": "2027-05-01", "sunset_at": "2026-05-01"}

    with pytest.raises(ValidationError, match="sunset_at"):
        Manifest.model_validate(data)


def _unknown_transform(data: dict[str, Any]) -> None:
    _change(data)["migration"]["transforms"] = [{"move_field": {"from": "/a", "to": "/b"}}]


def _bad_fixability(data: dict[str, Any]) -> None:
    _change(data)["fixability"] = "maybe"


def _extra_key(data: dict[str, Any]) -> None:
    data["foo"] = 1


def _non_pointer_rename(data: dict[str, Any]) -> None:
    _change(data)["migration"]["transforms"] = [{"rename_field": {"from": "source", "to": "/x"}}]


def _lowercase_operation(data: dict[str, Any]) -> None:
    _change(data)["target"]["operation"] = "post /v1/charges"


@pytest.mark.parametrize(
    "mutate",
    [_unknown_transform, _bad_fixability, _extra_key, _non_pointer_rename, _lowercase_operation],
)
def test_invalid_values_and_extra_keys_are_rejected(mutate: Any) -> None:
    data = _valid()
    mutate(data)

    with pytest.raises(ValidationError):
        Manifest.model_validate(data)


@pytest.mark.parametrize(
    "change_id",
    ["stripe/2026-11-01/charges-source-renamed", "acmepay/2026-12-01/charges-source-renamed"],
)
def test_change_id_must_match_provider_and_release(change_id: str) -> None:
    data = _valid()
    _change(data)["id"] = change_id

    with pytest.raises(ValidationError, match="change id"):
        Manifest.model_validate(data)


def test_duplicate_change_ids_are_rejected() -> None:
    data = _valid()
    data["changes"].append(copy.deepcopy(_change(data)))

    with pytest.raises(ValidationError, match="duplicate"):
        Manifest.model_validate(data)


def test_unquoted_yaml_versions_become_strings() -> None:
    data = _valid()
    release = yaml.safe_load("from_version: 2026-05-01\nto_version: 2026-11-01\n")
    data["release"].update(release)

    manifest = Manifest.model_validate(data)

    assert manifest.release.from_version == "2026-05-01"
    assert manifest.release.to_version == "2026-11-01"


def test_header_versioning_requires_a_header_name() -> None:
    data = _valid()
    data["provider"]["versioning"] = {"scheme": "header"}

    with pytest.raises(ValidationError, match="header"):
        Manifest.model_validate(data)


def _is_valid(validator: Draft202012Validator, data: dict[str, Any]) -> bool:
    # jsonschema's stubs leave one overload of is_valid partially Unknown.
    valid: bool = validator.is_valid(data)  # pyright: ignore[reportUnknownMemberType]
    return valid


def test_json_schema_export_validates_the_acmepay_manifest() -> None:
    schema = manifest_json_schema()
    validator = Draft202012Validator(schema)
    raw = yaml.safe_load(ACMEPAY_MANIFEST.read_text(encoding="utf-8"))
    data = json.loads(json.dumps(raw, default=str))

    assert _is_valid(validator, data)
    data["changes"][0]["fixability"] = "maybe"
    assert not _is_valid(validator, data)
    assert "RenameField" in schema["$defs"]


NEW_TRANSFORMS: list[dict[str, Any]] = [
    {"add_required_field": {"pointer": "/reason", "type": "string", "value_hint": "a reason"}},
    {
        "replace_operation": {
            "from": "GET /v1/charges/{charge_id}",
            "to": "GET /v2/charges/{charge_id}",
            "param_mapping": {"charge_id": "charge_id"},
        }
    },
    {"bump_version": {"header": "Acme-Version", "from": "2026-05-01", "to": "2026-11-01"}},
    {"manual": {"guidance": "Paginate with starting_after."}},
]


@pytest.mark.parametrize("transform", NEW_TRANSFORMS, ids=lambda t: next(iter(t)))
def test_schema_accepts_each_new_transform(transform: dict[str, Any]) -> None:
    data = _valid()
    _change(data)["migration"]["transforms"] = [transform]

    manifest = Manifest.model_validate(data)

    [parsed] = manifest.changes[0].migration.transforms
    assert next(iter(transform)) in type(parsed).model_fields


@pytest.mark.parametrize(
    "fields",
    [{}, {"header": "Acme-Version", "path": "/v1"}],
    ids=["neither", "both"],
)
def test_bump_version_needs_exactly_one_of_header_or_path(fields: dict[str, str]) -> None:
    data = _valid()
    _change(data)["migration"]["transforms"] = [
        {"bump_version": {**fields, "from": "2026-05-01", "to": "2026-11-01"}}
    ]

    with pytest.raises(ValidationError, match="exactly one of `header` or `path`"):
        Manifest.model_validate(data)


def test_report_only_change_allows_only_manual() -> None:
    data = _valid()
    _change(data)["fixability"] = "report_only"

    with pytest.raises(ValidationError, match="report_only changes may contain only `manual`"):
        Manifest.model_validate(data)

    _change(data)["migration"]["transforms"] = [{"manual": {"guidance": "Ask an admin."}}]
    assert Manifest.model_validate(data).changes[0].fixability == "report_only"
