from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from apimend.errors import SandboxError, ToolError
from apimend.models import OperationRef
from apimend.tools import openapi_diff
from apimend.tools.openapi_diff import (
    OASDIFF_VERSION,
    MappedChange,
    OasdiffChange,
    Skipped,
    diff_specs,
    map_change,
)
from apimend.tools.sandbox import CommandResult

FIXTURE = "acmepay-2026-05-01--2026-11-01.json"


def _fixture(fixtures_dir: Path, name: str = FIXTURE) -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads((fixtures_dir / "oasdiff" / name).read_text())
    return data


def test_fixture_parses(fixtures_dir: Path) -> None:
    entries = [OasdiffChange.model_validate(e) for e in _fixture(fixtures_dir)]

    assert len(entries) == 36
    first = entries[0]
    assert first.operation_id == "ListCharges"
    assert (first.operation, first.path, first.level) == ("GET", "/v1/charges", 3)


def _entry(
    check: str, level: int, text: str, *, operation: str | None = "POST", path: str | None = "/v1/x"
) -> OasdiffChange:
    return OasdiffChange.model_validate(
        {"id": check, "level": level, "text": text, "operation": operation, "path": path}
    )


MAPPED = [
    (
        _entry("request-property-removed", 2, "removed the request property `source`"),
        ("request.body", "/source", "breaking", "warn"),
    ),
    (
        _entry(
            "new-required-request-property",
            3,
            "added the new required request property `payment_method`",
        ),
        ("request.body", "/payment_method", "breaking", "error"),
    ),
    (
        _entry(
            "request-parameter-max-decreased",
            3,
            "for the `query` request parameter `limit`, the max was decreased from `100.00` to "
            "`50.00`",
            operation="GET",
        ),
        ("request.query", "/limit", "breaking", "error"),
    ),
    (
        _entry(
            "request-parameter-removed",
            3,
            "deleted the `header` request parameter `Acme-Version`",
        ),
        ("request.header", "/acme-version", "breaking", "error"),
    ),
    (
        _entry("api-path-removed-without-deprecation", 3, "API path removed without deprecation"),
        ("request.path", "", "breaking", "error"),
    ),
    (
        _entry(
            "response-required-property-removed",
            3,
            "removed the required property `data/items/source` from the response with the `200` "
            "status",
        ),
        ("response.body", "/data/items/source", "breaking", "error"),
    ),
    (
        _entry(
            "request-property-enum-value-removed",
            3,
            "removed the enum value `auto` of the request property "
            "`tools/items/oneOf[subschema #1: Code interpreter tool]/type`",
        ),
        ("request.body", "", "breaking", "error"),
    ),
    (
        _entry(
            "request-property-const-added",
            3,
            "the `type` request property const value `auto` was added",
        ),
        ("request.body", "/type", "breaking", "error"),
    ),
    (
        _entry(
            "request-property-became-required", 3, "the request property `reason` became required"
        ),
        ("request.body", "/reason", "breaking", "error"),
    ),
    # Ids that match no plain prefix (final review): body properties and response headers.
    (
        _entry(
            "request-required-property-became-read-only",
            2,
            "the request required property `amount` became read-only",
        ),
        ("request.body", "/amount", "breaking", "warn"),
    ),
    (
        _entry(
            "request-optional-property-became-read-only",
            2,
            "the request optional property `meta/note` became read-only",
        ),
        ("request.body", "/meta/note", "breaking", "warn"),
    ),
    (
        _entry(
            "request-required-property-became-not-read-only",
            3,
            "the request required property `id` became not read-only",
        ),
        ("request.body", "/id", "breaking", "error"),
    ),
    (
        _entry(
            "required-response-header-removed",
            3,
            "the mandatory response header `X-Request-Id` removed for the status `200`",
        ),
        ("response.header", "/x-request-id", "breaking", "error"),
    ),
    # Real Stripe texts (2026-08-26.dahlia → 2026-09-30.endive): the name before
    # "request property" is the property; a backticked word after it is an attribute.
    (
        _entry(
            "request-property-type-changed",
            3,
            "the `subscription_details/billing_cycle_anchor` request property `type` changed "
            "from `any` to `object`",
        ),
        ("request.body", "/subscription_details/billing_cycle_anchor", "breaking", "error"),
    ),
    (
        _entry(
            "request-property-any-of-removed",
            3,
            "removed `subschema #1, subschema #2` from the "
            "`subscription_details/billing_cycle_anchor` request property `anyOf` list",
        ),
        ("request.body", "/subscription_details/billing_cycle_anchor", "breaking", "error"),
    ),
    (
        _entry(
            "request-property-enum-value-removed",
            3,
            "removed the enum value `x` of the request property `reason`",
        ),
        ("request.body", "/reason", "breaking", "error"),
    ),
    (
        _entry(
            "request-property-max-length-decreased",
            3,
            "the `description` request property's maxLength was decreased to `100`",
        ),
        ("request.body", "/description", "breaking", "error"),
    ),
    (
        _entry(
            "new-required-request-header-property",
            3,
            "added the new required `X-Acme` request header's property `id`",
        ),
        ("request.header", "", "breaking", "error"),
    ),
    (
        _entry("endpoint-deprecated", 1, "endpoint deprecated"),
        ("request.path", "", "deprecation", "info"),
    ),
    (
        _entry("api-path-removed-with-deprecation", 3, "API path removed with deprecation"),
        ("request.path", "", "breaking", "error"),
    ),
]


@pytest.mark.parametrize(("entry", "expected"), MAPPED, ids=lambda v: getattr(v, "id", ""))
def test_map_change(entry: OasdiffChange, expected: tuple[str, str, str, str]) -> None:
    mapped = map_change(entry)

    assert isinstance(mapped, MappedChange)
    assert (mapped.location, mapped.pointer, mapped.category, mapped.severity) == expected
    assert mapped.kind == entry.id
    assert mapped.operation == OperationRef(method=entry.operation or "", path=entry.path or "")
    assert mapped.text == entry.text


SKIPPED = [
    (
        _entry(
            "response-property-enum-value-added",
            3,
            "added the new `x` enum value to the `error/code` response property",
        ),
        "response-side widening",
    ),
    (
        _entry(
            "new-required-request-property",
            3,
            "added the new required request property `data/object/payment_method`",
            path="webhook:charge.succeeded",
        ),
        "webhook",
    ),
    (
        _entry("api-schema-removed", 3, "removed the schema `Foo`", operation=None, path=None),
        "no operation",
    ),
    (
        _entry("request-parameter-removed", 3, "deleted the `cookie` request parameter `sid`"),
        "cookie parameter",
    ),
    (_entry("api-security-removed", 3, "removed security requirement `oauth`"), "security"),
    (_entry("request-parameter-removed", 3, "deleted a request parameter"), "unknown location"),
]


@pytest.mark.parametrize(("entry", "reason"), SKIPPED, ids=lambda v: getattr(v, "id", ""))
def test_map_change_skips(entry: OasdiffChange, reason: str) -> None:
    assert map_change(entry) == Skipped(kind=entry.id, reason=reason)  # pyright: ignore[reportArgumentType]


def test_map_change_on_the_whole_fixture(fixtures_dir: Path) -> None:
    results = [map_change(OasdiffChange.model_validate(e)) for e in _fixture(fixtures_dir)]
    mapped = [r for r in results if isinstance(r, MappedChange) and r.severity != "info"]

    assert {(m.kind, str(m.operation), m.pointer) for m in mapped} >= {
        ("new-required-request-property", "POST /v1/charges", "/payment_method"),
        ("request-property-removed", "POST /v1/charges", "/source"),
        ("response-required-property-removed", "GET /v1/charges", "/data/items/source"),
    }


def _fake_run(result: CommandResult | Exception) -> Any:
    async def run(argv: Any, **_: Any) -> CommandResult:
        if isinstance(result, Exception):
            raise result
        return result

    return run


def test_missing_binary_is_a_tool_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        openapi_diff, "run_command", _fake_run(SandboxError("executable not found: oasdiff"))
    )

    with pytest.raises(ToolError, match=r"oasdiff not found: install oasdiff 1\.41\.0"):
        asyncio.run(diff_specs(tmp_path / "a.json", tmp_path / "b.json"))


def test_nonzero_exit_is_a_tool_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = CommandResult(argv=("oasdiff",), returncode=1, stdout="", stderr="x" * 600 + "BOOM")
    monkeypatch.setattr(openapi_diff, "run_command", _fake_run(result))

    with pytest.raises(ToolError, match="BOOM") as info:
        asyncio.run(diff_specs(tmp_path / "a.json", tmp_path / "b.json"))
    assert len(str(info.value)) < 600


def test_bad_json_is_a_tool_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = CommandResult(argv=("oasdiff",), returncode=0, stdout="not json", stderr="")
    monkeypatch.setattr(openapi_diff, "run_command", _fake_run(result))

    with pytest.raises(ToolError, match="JSON"):
        asyncio.run(diff_specs(tmp_path / "a.json", tmp_path / "b.json"))


def test_diff_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[Any] = []

    async def run(argv: Any, **kwargs: Any) -> CommandResult:
        seen.append((list(argv), kwargs["cwd"]))
        return CommandResult(argv=tuple(argv), returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(openapi_diff, "run_command", run)

    assert asyncio.run(diff_specs(tmp_path / "a.json", tmp_path / "b.json")) == []
    argv, cwd = seen[0]
    assert argv[:5] == ["oasdiff", "changelog", "--format", "json", "--allow-external-refs=false"]
    assert cwd == tmp_path


# --- integration: the real binary ----------------------------------------------------

needs_oasdiff = pytest.mark.skipif(shutil.which("oasdiff") is None, reason="oasdiff not installed")


@pytest.mark.integration
@needs_oasdiff
def test_installed_version_is_pinned() -> None:
    assert asyncio.run(openapi_diff.oasdiff_version()) == OASDIFF_VERSION


@pytest.mark.integration
@needs_oasdiff
def test_diff_matches_fixture(fixtures_dir: Path) -> None:
    acmepay = fixtures_dir / "acmepay"
    entries = asyncio.run(
        diff_specs(acmepay / "openapi-2026-05-01.json", acmepay / "openapi-2026-11-01.json")
    )

    expected = [OasdiffChange.model_validate(e) for e in _fixture(fixtures_dir)]
    assert [(e.id, e.text) for e in entries] == [(e.id, e.text) for e in expected]


@pytest.mark.integration
@needs_oasdiff
def test_installed_checks_match_pinned_list() -> None:
    from apimend.registry.kinds import load_kinds

    checks = asyncio.run(openapi_diff.list_checks())

    assert {c["id"] for c in checks} == set(load_kinds().oasdiff_checks)
