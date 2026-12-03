"""Registry CI checks (manifest spec §9) on single changes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from apimend.registry.kinds import load_kinds
from apimend.registry.loader import load_manifest
from apimend.registry.schema import (
    AddRequiredField,
    AddRequiredFieldTransform,
    Adoption,
    Change,
    Manifest,
    Manual,
    ManualTransform,
    Migration,
    RenameField,
    RenameFieldTransform,
)
from apimend.registry.validation import SpecPair, layout_problems, validate_manifest
from apimend.tools.openapi_spec import load_spec_document

PROVIDERS = Path(__file__).resolve().parents[2] / "src" / "apimend" / "registry" / "providers"
ACMEPAY = PROVIDERS / "acmepay" / "acmepay-2026-11-01.yaml"
CHANGE_ID = "acmepay/2026-11-01/charges-source-renamed"


@pytest.fixture
def manifest() -> Manifest:
    return load_manifest(ACMEPAY)


@pytest.fixture
def specs(fixtures_dir: Path) -> SpecPair:
    return SpecPair(
        from_document=load_spec_document(fixtures_dir / "acmepay" / "openapi-2026-05-01.json"),
        to_document=load_spec_document(fixtures_dir / "acmepay" / "openapi-2026-11-01.json"),
    )


def _with_change(manifest: Manifest, **update: Any) -> Manifest:
    change = manifest.changes[0].model_copy(update=update)
    return manifest.model_copy(update={"changes": [change]})


def _problems(manifest: Manifest, specs: SpecPair | None) -> list[str]:
    return validate_manifest(manifest, kinds=load_kinds(), specs=specs, known_change_ids=())


def _manual() -> Migration:
    return Migration(transforms=[ManualTransform(manual=Manual(guidance="Read the changelog."))])


def test_clean_manifest_has_no_problems(manifest: Manifest, specs: SpecPair) -> None:
    assert _problems(manifest, specs) == []


def test_unknown_kind(manifest: Manifest, specs: SpecPair) -> None:
    problems = _problems(_with_change(manifest, kind="made-up-kind"), specs)

    assert problems == [f"{CHANGE_ID}: unknown kind 'made-up-kind'"]


def test_fixability_above_kind_max(manifest: Manifest, specs: SpecPair) -> None:
    changed = _with_change(
        manifest, kind="rate-limit-changed", fixability="assisted", migration=_manual()
    )

    problems = _problems(changed, specs)

    assert len(problems) == 1
    assert problems[0].startswith(f"{CHANGE_ID}: fixability assisted")
    assert "report_only" in problems[0]


def test_adoption_only_kind_needs_feature_and_adoption(manifest: Manifest, specs: SpecPair) -> None:
    without = _with_change(
        manifest, kind="webhook-event-added", fixability="assisted", migration=_manual()
    )
    assert any("webhook-event-added" in p and "adoption" in p for p in _problems(without, specs))

    with_adoption = _with_change(
        manifest,
        kind="webhook-event-added",
        category="feature",
        fixability="assisted",
        migration=_manual(),
        adoption=Adoption(suggest_when="always", benefit="events"),
    )
    assert _problems(with_adoption, specs) == []


def test_adoption_replaces_unknown_id(manifest: Manifest, specs: SpecPair) -> None:
    changed = _with_change(
        manifest,
        kind="webhook-event-added",
        category="feature",
        fixability="assisted",
        migration=_manual(),
        adoption=Adoption(
            suggest_when="always", benefit="events", replaces="acmepay/2026-05-01/old-polling"
        ),
    )

    assert _problems(changed, specs) == [
        f"{CHANGE_ID}: adoption.replaces 'acmepay/2026-05-01/old-polling' is not a known change id"
    ]
    assert (
        validate_manifest(
            changed,
            kinds=load_kinds(),
            specs=specs,
            known_change_ids={"acmepay/2026-05-01/old-polling"},
        )
        == []
    )


def test_generated_change_needs_evidence(manifest: Manifest, specs: SpecPair) -> None:
    release = manifest.release.model_copy(update={"provenance": "generated"})
    changed = _with_change(manifest, evidence=[]).model_copy(update={"release": release})

    assert _problems(changed, specs) == [
        f"{CHANGE_ID}: generated changes need at least one evidence URL"
    ]


def test_rename_on_response_refused(manifest: Manifest, specs: SpecPair) -> None:
    target = manifest.changes[0].target.model_copy(update={"location": "response.body"})

    problems = _problems(_with_change(manifest, target=target), specs)

    assert problems == [f"{CHANGE_ID}: rename_field cannot apply to response.body"]


def test_rename_to_field_missing_in_to_spec(manifest: Manifest, specs: SpecPair) -> None:
    migration = Migration(
        transforms=[
            RenameFieldTransform(
                rename_field=RenameField.model_validate({"from": "/source", "to": "/payment_methd"})
            )
        ]
    )

    problems = _problems(_with_change(manifest, migration=migration), specs)

    assert problems == [
        f"{CHANGE_ID}: rename_field.to /payment_methd is not a request.body field of "
        "POST /v1/charges in the to_version spec"
    ]


def test_rename_from_field_missing_in_from_spec(manifest: Manifest, specs: SpecPair) -> None:
    migration = Migration(
        transforms=[
            RenameFieldTransform(
                rename_field=RenameField.model_validate({"from": "/sorce", "to": "/payment_method"})
            )
        ]
    )

    problems = _problems(_with_change(manifest, migration=migration), specs)

    assert problems == [
        f"{CHANGE_ID}: rename_field.from /sorce is not a request.body field of "
        "POST /v1/charges in the from_version spec"
    ]


def test_add_required_field_missing_in_to_spec(manifest: Manifest, specs: SpecPair) -> None:
    migration = Migration(
        transforms=[
            AddRequiredFieldTransform(
                add_required_field=AddRequiredField(
                    pointer="/nope", type="string", value_hint="anything"
                )
            )
        ]
    )

    problems = _problems(_with_change(manifest, fixability="assisted", migration=migration), specs)

    assert problems == [
        f"{CHANGE_ID}: add_required_field.pointer /nope is not a request.body field of "
        "POST /v1/charges in the to_version spec"
    ]


def test_missing_operation_target(manifest: Manifest, specs: SpecPair) -> None:
    target = manifest.changes[0].target.model_copy(update={"operation": "POST /v1/nope"})

    problems = _problems(_with_change(manifest, target=target, migration=_manual()), specs)

    assert f"{CHANGE_ID}: POST /v1/nope not in spec" in problems


def test_specs_none_skips_spec_checks(manifest: Manifest) -> None:
    migration = Migration(
        transforms=[
            RenameFieldTransform(
                rename_field=RenameField.model_validate({"from": "/source", "to": "/payment_methd"})
            )
        ]
    )

    assert _problems(_with_change(manifest, migration=migration), None) == []


def test_layout_problems(manifest: Manifest, tmp_path: Path) -> None:
    assert layout_problems(ACMEPAY, manifest) == []
    wrong = tmp_path / "other" / "acmepay-2099.yaml"

    assert layout_problems(wrong, manifest) == [
        f"{wrong}: file name must be acmepay-2026-11-01.yaml",
        f"{wrong}: must be in a directory named acmepay",
    ]


def test_change_is_reachable_through_change_problems(manifest: Manifest) -> None:
    from apimend.registry.validation import change_problems

    change: Change = manifest.changes[0].model_copy(update={"kind": "made-up-kind"})

    assert change_problems(
        change, manifest, kinds=load_kinds(), specs=None, known_change_ids=()
    ) == [f"{CHANGE_ID}: unknown kind 'made-up-kind'"]


def test_removed_target_need_not_exist_in_to_spec(manifest: Manifest, specs: SpecPair) -> None:
    to_without_charges: dict[str, Any] = {**specs.to_document, "paths": {}}
    pair = SpecPair(from_document=specs.from_document, to_document=to_without_charges)
    changed = _with_change(
        manifest, kind="api-path-removed-without-deprecation", migration=_manual()
    )

    assert _problems(changed, pair) == []
