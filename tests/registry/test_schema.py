from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from apimend.models import OperationRef
from apimend.registry.json_schema import manifest_json_schema
from apimend.registry.schema import (
    ChangeDefaultTransform,
    Manifest,
    RenameFieldTransform,
)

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


def test_unquoted_yaml_versions_in_also_from_become_strings() -> None:
    data = _valid()
    data["release"].update(yaml.safe_load("also_from: [2026-03-01, '2026-04-01.acme']\n"))

    assert Manifest.model_validate(data).release.also_from == ["2026-03-01", "2026-04-01.acme"]


@pytest.mark.parametrize(
    ("versions", "problem"),
    [
        (["v3"], "also_from v3 doesn't start with a YYYY-MM-DD date"),
        (["2026-06-01"], "also_from 2026-06-01 is not older than from_version 2026-05-01"),
        (["2026-05-01.x"], "also_from 2026-05-01.x is not older than from_version 2026-05-01"),
        (["2026-05-01"], "also_from repeats from_version 2026-05-01"),
        (["2026-04-01", "2026-04-01"], "also_from lists 2026-04-01 more than once"),
    ],
)
def test_also_from_entries_that_make_no_sense(versions: list[str], problem: str) -> None:
    """Refused by every command, not only by registry CI: a version that isn't older would
    be moved backwards."""
    data = _valid()
    data["release"]["also_from"] = versions

    with pytest.raises(ValidationError, match=re.escape(f"Value error, {problem}")):
        Manifest.model_validate(data)


def test_also_from_needs_a_dated_from_version() -> None:
    data = _valid()
    data["release"] |= {"from_version": "v5", "also_from": ["2026-04-01"]}

    with pytest.raises(ValidationError, match="also_from needs a from_version that starts with"):
        Manifest.model_validate(data)


def test_also_from_is_empty_by_default() -> None:
    assert Manifest.model_validate(_valid()).release.also_from == []


def test_header_versioning_requires_a_header_name() -> None:
    data = _valid()
    data["provider"]["versioning"] = {"scheme": "header"}

    with pytest.raises(ValidationError, match="header"):
        Manifest.model_validate(data)


def _versioning(text: str) -> dict[str, Any]:
    data = _valid()
    data["provider"]["versioning"] = yaml.safe_load(text)
    return data


def test_a_provider_can_have_a_default_version() -> None:
    data = _versioning(
        "{scheme: header, header: Acme-Version, default_version: 2026-05-01,"
        " hosts: [api.acmepay.example]}"
    )

    versioning = Manifest.model_validate(data).provider.versioning

    assert versioning.default_version == "2026-05-01"  # unquoted in the YAML
    assert versioning.hosts == ["api.acmepay.example"]


def test_a_provider_has_no_default_version_unless_it_says_so() -> None:
    versioning = Manifest.model_validate(_valid()).provider.versioning

    assert (versioning.default_version, versioning.hosts) == (None, [])


@pytest.mark.parametrize(
    ("versioning", "problem"),
    [
        (
            "{scheme: header, header: Acme-Version, default_version: '2026-05-01'}",
            "default_version and hosts go together",
        ),
        (
            "{scheme: header, header: Acme-Version, hosts: [api.acmepay.example]}",
            "default_version and hosts go together",
        ),
        (
            "{scheme: path, default_version: '2026-05-01', hosts: [api.acmepay.example]}",
            "default_version needs the versioning scheme `header`",
        ),
        (
            "{scheme: header, header: Acme-Version, default_version: 'a b', hosts: [a.example]}",
            r"default_version\n  String should match pattern",
        ),
        *(
            (
                "{scheme: header, header: Acme-Version, default_version: '2026-05-01',"
                f" hosts: ['{host}']}}",
                r"hosts\.0\n  String should match pattern",
            )
            for host in (
                "https://api.acmepay.example",
                "api.acmepay.example/v1",
                "api.acmepay.example:443",
                "API.acmepay.example",
                "localhost",
                "",
            )
        ),
    ],
)
def test_default_version_fields_that_make_no_sense(versioning: str, problem: str) -> None:
    with pytest.raises(ValidationError, match=problem):
        Manifest.model_validate(_versioning(versioning))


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


_PIN_FROM = {
    "url": "https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/spec.json",
    "sha256": "0" * 64,
}
_PIN_TO = {
    "url": "https://raw.githubusercontent.com/o/r/" + "b" * 40 + "/spec.json",
    "sha256": "f" * 64,
}


def test_release_accepts_spec_pins() -> None:
    data = _valid()
    data["release"]["from_spec"] = _PIN_FROM
    data["release"]["to_spec"] = _PIN_TO
    manifest = Manifest.model_validate(data)
    assert manifest.release.from_spec is not None
    assert manifest.release.from_spec.url == _PIN_FROM["url"]
    assert manifest.release.to_spec is not None
    assert manifest.release.to_spec.sha256 == "f" * 64
    dumped = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert Manifest.model_validate(dumped) == manifest


@pytest.mark.parametrize(
    "pin",
    [
        {"url": "http://x", "sha256": "0" * 64},
        {"url": "https://x", "sha256": "0" * 63},
        {"url": "https://x", "sha256": "A" * 64},
    ],
    ids=["http", "short-sha", "uppercase-sha"],
)
def test_spec_pin_rejects_http_and_short_sha(pin: dict[str, str]) -> None:
    data = _valid()
    data["release"]["to_spec"] = pin
    with pytest.raises(ValidationError):
        Manifest.model_validate(data)


_ADOPTION = {"suggest_when": "the repo polls for status", "benefit": "fewer requests"}


def test_adoption_only_on_feature() -> None:
    data = _valid()
    _change(data)["adoption"] = _ADOPTION
    with pytest.raises(ValidationError, match="adoption is allowed only on category: feature"):
        Manifest.model_validate(data)
    _change(data)["category"] = "feature"
    manifest = Manifest.model_validate(data)
    assert manifest.changes[0].adoption is not None
    assert manifest.changes[0].adoption.benefit == "fewer requests"


def test_adoption_replaces_must_be_a_change_id() -> None:
    data = _valid()
    _change(data)["category"] = "feature"
    _change(data)["adoption"] = {**_ADOPTION, "replaces": "not a change id"}
    with pytest.raises(ValidationError):
        Manifest.model_validate(data)
    _change(data)["adoption"] = {**_ADOPTION, "replaces": "acmepay/2026-05-01/old-polling"}
    assert Manifest.model_validate(data).changes[0].adoption is not None


_WEBHOOK_CHANGE: dict[str, Any] = {
    "id": "acmepay/2026-11-01/webhook-charge-source-renamed",
    "kind": "webhook-payload-changed",
    "category": "breaking",
    "severity": "error",
    "target": {
        "type": "webhook",
        "event": "charge.succeeded",
        "location": "payload",
        "pointer": "/data/object/source",
    },
    "fixability": "auto",
    "summary": "`charge.succeeded` payloads carry `payment_method` instead of `source`.",
    "migration": {
        "transforms": [
            {
                "payload_shape_change": {
                    "pointer": "/data/object",
                    "from": "/source",
                    "to": "/payment_method",
                }
            }
        ]
    },
    "verification": {"contract": True, "fixture_from_spec": True},
    "evidence": ["https://docs.acmepay.example/changelog#2026-11-01"],
}


def _with_change(change: dict[str, Any]) -> dict[str, Any]:
    data = yaml.safe_load(ACMEPAY_MANIFEST.read_text())
    # the shipped manifest already carries the webhook change; replace it by id
    data["changes"] = [c for c in data["changes"] if c["id"] != change["id"]]
    data["changes"].append(change)
    return data


def test_webhook_change_loads() -> None:
    manifest = Manifest.model_validate(_with_change(copy.deepcopy(_WEBHOOK_CHANGE)))

    change = manifest.changes[-1]
    assert str(change.target.ref) == "webhook charge.succeeded"


def test_webhook_target_rejects_rename_field() -> None:
    change = copy.deepcopy(_WEBHOOK_CHANGE)
    change["migration"]["transforms"] = [
        {"rename_field": {"from": "/source", "to": "/payment_method"}}
    ]

    with pytest.raises(ValidationError, match="webhook targets take only payload_shape_change"):
        Manifest.model_validate(_with_change(change))


def test_payload_shape_change_rejected_on_request_targets() -> None:
    change = copy.deepcopy(_WEBHOOK_CHANGE)
    change["target"] = {
        "type": "operation",
        "operation": "POST /v1/charges",
        "location": "request.body",
        "pointer": "/source",
    }

    with pytest.raises(ValidationError, match="payload_shape_change applies only to webhook"):
        Manifest.model_validate(_with_change(change))


def test_payload_shape_change_allowed_on_response_body() -> None:
    change = copy.deepcopy(_WEBHOOK_CHANGE)
    change["target"] = {
        "type": "operation",
        "operation": "POST /v1/charges",
        "location": "response.body",
        "pointer": "/source",
    }

    manifest = Manifest.model_validate(_with_change(change))

    assert manifest.changes[-1].target.type == "operation"


# --- S9 payload and behavioral transforms ------------------------------------------

_NEW_TRANSFORMS: list[dict[str, Any]] = [
    {
        "change_default": {
            "pointer": "limit",
            "from": 10,
            "to": 100,
            "preserve": "explicit_old_value",
        }
    },
    {"change_enum": {"pointer": "/status", "mapping": {"pending": "processing"}}},
    {"remove_field": {"pointer": "/legacy", "replacement_note": "use `modern`"}},
    {
        "move_field": {
            "from": {"location": "request.body", "pointer": "/limit"},
            "to": {"location": "request.query", "pointer": "limit"},
        }
    },
    {"change_type": {"pointer": "/amount", "from": "integer", "to": "string", "convert": "str"}},
    {"add_optional_header": {"name": "Idempotency-Key", "value_hint": "a uuid"}},
]
_ERROR_CONTRACT: dict[str, Any] = {
    "error_contract_change": {
        "status": 402,
        "added_codes": ["card_velocity_exceeded"],
        "related": ["card_declined"],
    }
}


def _with_transform(
    transform: dict[str, Any], location: str = "request.body", pointer: str = "/source"
) -> dict[str, Any]:
    data = _valid()
    change = _change(data)
    change["target"]["location"] = location
    change["target"]["pointer"] = pointer
    change["migration"]["transforms"] = [transform]
    return data


@pytest.mark.parametrize("transform", _NEW_TRANSFORMS, ids=lambda t: next(iter(t)))
def test_new_transforms_parse_from_yaml(transform: dict[str, Any]) -> None:
    text = yaml.safe_dump(_with_transform(transform))

    manifest = Manifest.model_validate(yaml.safe_load(text))

    assert next(iter(manifest.changes[0].migration.transforms[0].model_fields_set)) in transform


def test_error_contract_change_parses_from_yaml() -> None:
    text = yaml.safe_dump(_with_transform(_ERROR_CONTRACT, location="response.body"))

    manifest = Manifest.model_validate(yaml.safe_load(text))

    assert manifest.changes[0].migration.transforms[0].model_fields_set == {"error_contract_change"}


def test_change_default_values_keep_their_json_type() -> None:
    def parsed(value: object) -> object:
        transform = {"change_default": {"pointer": "limit", "from": value, "to": 100}}
        manifest = Manifest.model_validate(_with_transform(transform))
        t = manifest.changes[0].migration.transforms[0]
        assert isinstance(t, ChangeDefaultTransform)
        return t.change_default.from_

    assert type(parsed(10)) is int
    assert parsed("10") == "10"
    assert parsed(True) is True


@pytest.mark.parametrize(
    "transform",
    [
        {"change_enum": {"pointer": "/status", "mapping": {}}},
        {"change_enum": {"pointer": "/status", "mapping": {"a": "a"}}},
        {
            "move_field": {
                "from": {"location": "request.body", "pointer": "/x"},
                "to": {"location": "request.body", "pointer": "/x"},
            }
        },
        {"change_type": {"pointer": "/amount", "from": "integer", "to": "integer"}},
        {"error_contract_change": {"status": 402}},
        {"error_contract_change": {"status": 99, "added_codes": ["x"]}},
    ],
    ids=["empty-enum", "identity-enum", "same-move", "same-type", "no-codes", "bad-status"],
)
def test_transform_field_rules(transform: dict[str, Any]) -> None:
    location = "response.body" if "error_contract_change" in transform else "request.body"

    with pytest.raises(ValidationError):
        Manifest.model_validate(_with_transform(transform, location=location))


def test_new_request_transforms_reject_response_targets() -> None:
    with pytest.raises(ValidationError, match="request"):
        Manifest.model_validate(_with_transform(_NEW_TRANSFORMS[0], location="response.body"))


def test_error_contract_change_needs_a_response_target() -> None:
    with pytest.raises(ValidationError, match="response"):
        Manifest.model_validate(_with_transform(_ERROR_CONTRACT, location="request.body"))

    Manifest.model_validate(_with_transform(_ERROR_CONTRACT, location="response.body"))


def test_webhook_targets_still_take_only_payload_shape_change_and_manual() -> None:
    change = copy.deepcopy(_WEBHOOK_CHANGE)
    change["migration"]["transforms"] = [{"remove_field": {"pointer": "/data/object/source"}}]

    with pytest.raises(ValidationError, match="webhook targets take only payload_shape_change"):
        Manifest.model_validate(_with_change(change))


def _auth_change(
    *, operation: str = "*", location: str = "request.header", pointer: str = "Authorization"
) -> dict[str, Any]:
    data = _valid()
    change = _change(data)
    change["kind"] = "auth-header-format-changed"
    change["target"] = {
        "type": "operation",
        "operation": operation,
        "location": location,
        "pointer": pointer,
    }
    change["migration"] = {
        "transforms": [
            {
                "change_auth_header": {
                    "header": "Authorization",
                    "from_scheme": "token",
                    "to_scheme": "Bearer",
                }
            }
        ]
    }
    return data


def test_change_auth_header_round_trips() -> None:
    from apimend.models import AnyOperation
    from apimend.registry.schema import ChangeAuthHeaderTransform

    manifest = Manifest.model_validate(_auth_change())
    change = manifest.changes[0]

    assert change.target.ref == AnyOperation()
    [transform] = change.migration.transforms
    assert isinstance(transform, ChangeAuthHeaderTransform)
    assert transform.change_auth_header.to_header is None
    dumped = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert Manifest.model_validate(dumped) == manifest


@pytest.mark.parametrize(
    "to_scheme",
    ["Bearer {os.environ['X']}", "Bearer sk_live_abcdefghijklmnop", "Bearer\nX-Evil: 1", ""],
)
def test_change_auth_header_rejects_an_injected_scheme(to_scheme: str) -> None:
    data = _auth_change()
    _change(data)["migration"]["transforms"][0]["change_auth_header"]["to_scheme"] = to_scheme

    with pytest.raises(ValidationError):
        Manifest.model_validate(data)


def test_change_auth_header_rejects_an_injected_header_name() -> None:
    data = _auth_change()
    _change(data)["migration"]["transforms"][0]["change_auth_header"]["to_header"] = "X-A\nB: 1"

    with pytest.raises(ValidationError):
        Manifest.model_validate(data)


def test_star_operation_needs_a_header_location() -> None:
    with pytest.raises(ValidationError, match=r"request\.header"):
        Manifest.model_validate(_auth_change(location="request.body", pointer="/source"))

    with pytest.raises(ValidationError):
        Manifest.model_validate(_auth_change(operation="**"))


def test_change_auth_header_header_matches_the_pointer() -> None:
    Manifest.model_validate(_auth_change(pointer="authorization"))

    with pytest.raises(ValidationError, match="pointer"):
        Manifest.model_validate(_auth_change(pointer="X-Api-Key"))
    with pytest.raises(ValidationError, match=r"request\.header"):
        Manifest.model_validate(
            _auth_change(
                operation="POST /v1/charges", location="request.body", pointer="Authorization"
            )
        )


def test_change_auth_header_must_change_something() -> None:
    data = _auth_change()
    body = _change(data)["migration"]["transforms"][0]["change_auth_header"]
    body["to_scheme"] = "TOKEN"

    with pytest.raises(ValidationError, match="changes nothing"):
        Manifest.model_validate(data)

    body["to_header"] = "X-Api-Key"
    Manifest.model_validate(data)


def _sdk_change(
    *,
    from_: str = "acmepay.Charge.create",
    to: str = "acmepay.Charges.create",
    symbols: list[str] | None = None,
) -> dict[str, Any]:
    data = _valid()
    change = _change(data)
    change["kind"] = "sdk-symbol-renamed"
    change["target"] = {
        "type": "sdk",
        "sdk_symbols": {"python": symbols if symbols is not None else ["acmepay.Charge.create"]},
    }
    change["migration"] = {"transforms": [{"rename_symbol": {"from": from_, "to": to}}]}
    return data


def test_sdk_target_with_rename_symbol_round_trips() -> None:
    from apimend.models import SdkRef
    from apimend.registry.schema import RenameSymbolTransform

    manifest = Manifest.model_validate(_sdk_change())
    change = manifest.changes[0]

    assert change.target.ref == SdkRef(symbols=("acmepay.Charge.create",))
    [transform] = change.migration.transforms
    assert isinstance(transform, RenameSymbolTransform)
    assert transform.rename_symbol.from_ == "acmepay.Charge.create"
    assert transform.rename_symbol.to == "acmepay.Charges.create"
    dumped = manifest.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert Manifest.model_validate(dumped) == manifest


@pytest.mark.parametrize(
    "to",
    [
        "acmepay",
        "acmepay.class.x",
        "acmepay.Charge.create()",
        "acmepay..x",
        "",
        "a." + "b" * 199,
    ],
)
def test_rename_symbol_rejects_bad_paths(to: str) -> None:
    with pytest.raises(ValidationError):
        Manifest.model_validate(_sdk_change(to=to))


def test_rename_symbol_rejects_a_no_op_and_a_keyword_in_from() -> None:
    with pytest.raises(ValidationError, match="changes nothing"):
        Manifest.model_validate(_sdk_change(to="acmepay.Charge.create"))
    with pytest.raises(ValidationError, match="keyword"):
        Manifest.model_validate(
            _sdk_change(from_="acmepay.None.create", symbols=["acmepay.None.create"])
        )


@pytest.mark.parametrize("to", ["os.system", "subprocess.run", "acmepay_evil.Charge.create"])
def test_rename_symbol_stays_inside_the_sdk_package(to: str) -> None:
    """A rename cannot point consumer code at another package."""
    with pytest.raises(ValidationError, match="same top-level package"):
        Manifest.model_validate(_sdk_change(to=to))


def test_sdk_target_needs_valid_python_symbols() -> None:
    for symbols in ([], ["acmepay"], ["acmepay.import.x"], ["acmepay.Charge.create()"]):
        with pytest.raises(ValidationError):
            Manifest.model_validate(_sdk_change(symbols=symbols))
    data = _sdk_change()
    _change(data)["target"]["sdk_symbols"] = {"ruby": ["Acmepay::Charge.create"]}
    with pytest.raises(ValidationError, match=r"sdk_symbols\.python"):
        Manifest.model_validate(data)


def test_rename_symbol_from_must_be_a_target_symbol() -> None:
    with pytest.raises(ValidationError, match=r"must be one of the target's sdk_symbols"):
        Manifest.model_validate(_sdk_change(from_="acmepay.Customer.create"))


def test_rename_symbol_needs_an_sdk_target() -> None:
    data = _valid()
    _change(data)["migration"] = {
        "transforms": [
            {"rename_symbol": {"from": "acmepay.Charge.create", "to": "acmepay.Charges.create"}}
        ]
    }

    with pytest.raises(ValidationError, match="rename_symbol needs an sdk target"):
        Manifest.model_validate(data)


def test_sdk_target_takes_only_rename_symbol_or_manual() -> None:
    data = _sdk_change()
    _change(data)["migration"]["transforms"] = [{"remove_field": {"pointer": "/source"}}]
    with pytest.raises(ValidationError, match="sdk targets take only rename_symbol and manual"):
        Manifest.model_validate(data)

    _change(data)["migration"]["transforms"] = [{"manual": {"guidance": "Read the changelog."}}]
    Manifest.model_validate(data)
