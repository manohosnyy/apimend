from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from apimend.models import (
    CallSite,
    ChangeEvent,
    ImpactReport,
    OperationRef,
    RunState,
    Stage,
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
