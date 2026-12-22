from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from apimend.models import (
    DETERMINISTIC_TRANSFORMS,
    AddOptionalHeaderSpec,
    AddRequiredFieldSpec,
    BumpVersionSpec,
    CallSite,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    ChangeEvent,
    ChangeTypeSpec,
    CheckResult,
    ContractViolation,
    ErrorContractChangeSpec,
    ImpactReport,
    ManualSpec,
    MigrationPlan,
    MoveFieldSpec,
    OperationRef,
    Patch,
    PayloadShapeChangeSpec,
    RemoveFieldSpec,
    RenameFieldSpec,
    RenameSymbolSpec,
    ReplaceOperationSpec,
    RunState,
    SiteOutcome,
    Stage,
    TransformSpec,
    VerificationReport,
    WebhookRef,
)


def _event() -> ChangeEvent:
    return ChangeEvent(
        change_id="acmepay/2026-11-01/charges-source-renamed",
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind="request-property-removed",
        category="breaking",
        severity="error",
        operation=OperationRef(method="POST", path="/v1/charges"),
        location="request.body",
        pointer="/source",
        fixability="auto",
        provenance="community",
        summary="`source` replaced by `payment_method` on charge creation.",
        deprecated_at=date(2026, 5, 1),
        sunset_at=date(2027, 5, 1),
        evidence=["https://docs.acmepay.example/changelog#2026-11-01"],
    )


def _site(**overrides: object) -> CallSite:
    values: dict[str, object] = {
        "file": "acme_shop/billing.py",
        "line": 15,
        "column": 16,
        "client": "requests",
        "operation": OperationRef(method="POST", path="/v1/charges"),
        "url": "https://api.acmepay.example/v1/charges",
    }
    values.update(overrides)
    return CallSite.model_validate(values)


def test_operation_ref_normalises_method_and_prints_like_the_manifest() -> None:
    a = OperationRef(method="post", path="/v1/charges")
    b = OperationRef(method="POST", path="/v1/charges")

    assert str(a) == "POST /v1/charges"
    assert len({a, b}) == 1


def test_operation_ref_rejects_relative_paths() -> None:
    with pytest.raises(ValidationError):
        OperationRef(method="GET", path="v1/charges")


@pytest.mark.parametrize("override", [{"line": 0}, {"confidence": 1.5}])
def test_call_site_rejects_zero_line_and_out_of_range_confidence(
    override: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        _site(**override)


def test_call_site_defaults_to_a_certain_static_match() -> None:
    site = _site()

    assert site.confidence == 1.0
    assert site.found_by == "static"


def test_run_state_round_trips_through_json() -> None:
    state = RunState(
        repo=Path("/r"),
        events=[_event()],
        impacts=[ImpactReport(change_id=_event().change_id, call_sites=[_site()])],
    )

    assert RunState.model_validate_json(state.model_dump_json()) == state
    assert RunState(repo=Path("/r")).run_id != RunState(repo=Path("/r")).run_id
    assert state.stage is Stage.START


def test_models_are_frozen() -> None:
    state = RunState(repo=Path("/r"))

    with pytest.raises(ValidationError):
        state.stage = Stage.WATCHED  # type: ignore[misc]


def _checks(**statuses: str) -> list[CheckResult]:
    return [
        CheckResult.model_validate({"name": name, "status": status, "summary": ""})
        for name, status in statuses.items()
    ]


def test_verification_passes_only_when_required_checks_pass() -> None:
    ok = {"secret_guard": "passed", "tests": "passed", "contract": "passed"}

    assert VerificationReport(checks=_checks(**ok, lint="skipped")).passed
    assert not VerificationReport(checks=_checks(**{**ok, "contract": "failed"})).passed
    assert not VerificationReport(checks=_checks(secret_guard="passed", tests="passed")).passed
    assert not VerificationReport(checks=_checks(**ok, lint="error")).passed
    assert not VerificationReport(checks=_checks(**ok, types="failed")).passed


def test_verification_check_lookup() -> None:
    report = VerificationReport(checks=_checks(tests="failed"))

    tests = report.check("tests")
    assert tests is not None
    assert tests.status == "failed"
    assert report.check("contract") is None


def _outcome(status: str) -> SiteOutcome:
    return SiteOutcome.model_validate(
        {
            "change_id": "acmepay/2026-11-01/charges-source-renamed",
            "file": "acme_shop/billing.py",
            "line": 15,
            "column": 16,
            "status": status,
        }
    )


def test_patch_applied_reflects_outcomes() -> None:
    assert not Patch(diff="", files=[], outcomes=[_outcome("not_present")]).applied
    assert Patch(diff="d", files=["a.py"], outcomes=[_outcome("applied")]).applied


def test_run_state_source_dir_prefers_workspace() -> None:
    assert RunState(repo=Path("/r")).source_dir == Path("/r")
    assert RunState(repo=Path("/r"), workspace=Path("/w")).source_dir == Path("/w")


def test_change_event_round_trips_transforms() -> None:
    event = _event().model_copy(
        update={
            "transforms": [RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")],
            "guidance": "Exchange tokens first.",
        }
    )

    restored = ChangeEvent.model_validate_json(event.model_dump_json())

    assert restored == event
    assert restored.transforms[0].transform == "rename_field"


def test_migration_plan_and_full_run_state_round_trip() -> None:
    plan = MigrationPlan(
        change_id=_event().change_id,
        strategy="codemod",
        operation=_event().operation,
        location="request.body",
        transforms=[RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")],
        sites=[_site()],
        reason="auto: deterministic rename_field transform",
    )
    state = RunState(
        repo=Path("/r"),
        stage=Stage.VERIFIED,
        plans=[plan],
        patch=Patch(diff="d", files=["a.py"], outcomes=[_outcome("applied")]),
        verification=VerificationReport(
            checks=_checks(secret_guard="passed"),
            contract_violations=[
                ContractViolation(
                    method="POST",
                    path="/v1/charges",
                    operation=OperationRef(method="POST", path="/v1/charges"),
                    message="'payment_method' is a required property",
                )
            ],
            requests_checked=3,
        ),
    )

    assert RunState.model_validate_json(state.model_dump_json()) == state


def test_impact_report_notes_default_empty() -> None:
    assert ImpactReport(change_id="x").notes == []


def test_call_site_url_optional() -> None:
    site = _site(url=None, client="acmepay.Charge.create", reasoning=None)

    assert site.url is None
    assert site.reasoning is None
    assert _site(found_by="llm", reasoning="calls the wrapper").reasoning == "calls the wrapper"


def test_transform_spec_round_trips_by_discriminator() -> None:
    transforms: list[TransformSpec] = [
        RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method"),
        AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why"),
        ReplaceOperationSpec(
            from_operation=OperationRef(method="GET", path="/v1/charges/{charge_id}"),
            to_operation=OperationRef(method="GET", path="/v2/charges/{charge_id}"),
            param_mapping={},
        ),
        BumpVersionSpec(header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"),
        ChangeDefaultSpec(pointer="/limit", from_value=10, to_value=100),
        ChangeEnumSpec(pointer="/status", mapping={"a": "b"}),
        RemoveFieldSpec(pointer="/legacy"),
        MoveFieldSpec(
            from_location="request.body",
            from_pointer="/limit",
            to_location="request.query",
            to_pointer="/limit",
        ),
        ChangeTypeSpec(pointer="/amount", from_type="integer", to_type="string"),
        AddOptionalHeaderSpec(name="X-Key", value_hint="uuid"),
        ChangeAuthHeaderSpec(header="Authorization", from_scheme="token", to_scheme="Bearer"),
        RenameSymbolSpec(from_symbol="acmepay.Charge.create", to_symbol="acmepay.Charges.create"),
        ErrorContractChangeSpec(status=402, added_codes=["x"]),
        ManualSpec(guidance="Paginate."),
    ]
    event = _event().model_copy(update={"transforms": transforms})

    restored = ChangeEvent.model_validate_json(event.model_dump_json())

    assert restored.transforms == transforms
    assert [type(t) for t in restored.transforms] == [type(t) for t in transforms]
    assert {t.transform for t in transforms} >= DETERMINISTIC_TRANSFORMS


def test_a_bumps_older_versions_stay_out_of_what_a_model_reads() -> None:
    plain = BumpVersionSpec(
        header="Stripe-Version", from_version="2026-02-25.clover", to_version="2026-03-25.dahlia"
    )
    listed = plain.model_copy(update={"also_from": ("2025-09-30.clover",)})

    assert listed.model_dump_json() == plain.model_dump_json()
    assert listed.from_versions == {"2026-02-25.clover", "2025-09-30.clover"}
    assert plain.from_versions == {"2026-02-25.clover"}


def test_webhook_ref_str_and_hash() -> None:
    ref = WebhookRef(event="charge.succeeded")

    assert str(ref) == "webhook charge.succeeded"
    assert {ref, WebhookRef(event="charge.succeeded")} == {ref}


def test_change_event_round_trips_a_webhook() -> None:
    event = _event().model_copy(
        update={
            "operation": WebhookRef(event="charge.succeeded"),
            "location": "payload",
            "transforms": [
                PayloadShapeChangeSpec(
                    transform="payload_shape_change",
                    pointer="/data/object",
                    from_pointer="/source",
                    to_pointer="/payment_method",
                )
            ],
        }
    )

    assert ChangeEvent.model_validate(event.model_dump(mode="json")) == event


def test_payload_shape_change_paths() -> None:
    spec = PayloadShapeChangeSpec(
        transform="payload_shape_change",
        pointer="/data/object",
        from_pointer="/source",
        to_pointer="/payment_method",
    )

    assert spec.old_path == "/data/object/source"
    assert spec.new_path == "/data/object/payment_method"


def test_any_operation_str_and_hash() -> None:
    from apimend.models import AnyOperation

    star = AnyOperation()

    assert str(star) == "*"
    assert {star: 1}[AnyOperation()] == 1
    assert star != OperationRef(method="POST", path="/v1/charges")


def test_sdk_ref_str_and_hash() -> None:
    from apimend.models import SdkRef

    ref = SdkRef(symbols=("acmepay.Charge.create", "acmepay.Charge.list"))

    assert str(ref) == "acmepay.Charge.create, acmepay.Charge.list"
    assert {ref: 1}[SdkRef(symbols=("acmepay.Charge.create", "acmepay.Charge.list"))] == 1
    assert ref != OperationRef(method="POST", path="/v1/charges")
    with pytest.raises(ValidationError):
        SdkRef(symbols=())


def test_change_event_round_trips_with_sdk_ref() -> None:
    from apimend.models import SdkRef

    event = _event().model_copy(
        update={
            "operation": SdkRef(symbols=("acmepay.Charge.create",)),
            "location": "sdk",
            "pointer": "",
            "sdk_symbols": ["acmepay.Charge.create"],
            "transforms": [
                RenameSymbolSpec(
                    from_symbol="acmepay.Charge.create", to_symbol="acmepay.Charges.create"
                )
            ],
        }
    )

    restored = ChangeEvent.model_validate_json(event.model_dump_json())

    assert restored == event
    assert restored.transforms[0].transform == "rename_symbol"
    assert "rename_symbol" in DETERMINISTIC_TRANSFORMS


def test_call_site_plan_and_run_state_round_trip_with_sdk_ref(tmp_path: Path) -> None:
    from apimend.models import SdkRef

    ref = SdkRef(symbols=("acmepay.Charge.create",))
    site = CallSite(
        file="pay.py",
        line=5,
        column=12,
        client="acmepay.Charge.create",
        operation=ref,
        confidence=1.0,
        found_by="static",
    )
    plan = MigrationPlan(
        change_id="acmepay/2027-03-01/charge-renamed",
        strategy="codemod",
        operation=ref,
        location="sdk",
        transforms=[
            RenameSymbolSpec(
                from_symbol="acmepay.Charge.create", to_symbol="acmepay.Charges.create"
            )
        ],
        sites=[site],
        reason="auto",
    )
    state = RunState(
        repo=tmp_path,
        impacts=[ImpactReport(change_id=plan.change_id, call_sites=[site])],
        plans=[plan],
    )

    assert CallSite.model_validate_json(site.model_dump_json()) == site
    assert MigrationPlan.model_validate_json(plan.model_dump_json()) == plan
    restored = RunState.model_validate_json(state.model_dump_json())
    assert restored == state
    assert isinstance(restored.plans[0].operation, SdkRef)
    assert isinstance(restored.impacts[0].call_sites[0].operation, SdkRef)
