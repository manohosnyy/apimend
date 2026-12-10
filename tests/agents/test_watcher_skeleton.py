from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from watcher_fakes import CHANGELOG, inputs, oasdiff_entries

from apimend.agents import watcher
from apimend.agents.watcher import (
    StaticWatcher,
    _clean_transform,  # pyright: ignore[reportPrivateUsage]
    _deterministic,  # pyright: ignore[reportPrivateUsage]
    _spec,  # pyright: ignore[reportPrivateUsage]
    draft_skeleton,
    slug,
)
from apimend.errors import ManifestError
from apimend.models import AnyOperation, ChangeAuthHeaderSpec, RenameSymbolSpec, SdkRef
from apimend.registry.kinds import load_kinds
from apimend.registry.loader import load_manifest
from apimend.registry.schema import (
    ChangeAuthHeader,
    ChangeAuthHeaderTransform,
    ManualTransform,
    Migration,
    OperationTarget,
    RenameSymbol,
    RenameSymbolTransform,
    SdkTarget,
    Transform,
)
from apimend.registry.validation import validate_manifest
from apimend.tools.openapi_diff import OasdiffChange

_ACMEPAY = (
    Path(__file__).resolve().parents[2]
    / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
)


def _entry(check: str, path: str, text: str, level: int = 3) -> OasdiffChange:
    return OasdiffChange.model_validate(
        {"id": check, "level": level, "text": text, "operation": "POST", "path": path}
    )


def test_skeleton_from_acmepay_diff() -> None:
    manifest, notes = draft_skeleton(inputs(), oasdiff_entries(), load_kinds())

    triples = {(c.kind, str(c.target.ref), c.target.pointer) for c in manifest.changes}
    assert ("new-required-request-property", "POST /v1/charges", "/payment_method") in triples
    assert ("request-property-removed", "POST /v1/charges", "/source") in triples
    assert all(not c.kind.endswith("enum-value-added") for c in manifest.changes)
    assert all(str(c.target.ref).split(" ")[1].startswith("/") for c in manifest.changes)
    assert all(c.id.startswith("acmepay/2026-11-01/") for c in manifest.changes)
    assert all(c.severity != "info" for c in manifest.changes)
    assert manifest.manifest == "0.3.1"
    release = manifest.release
    assert release.id == "acmepay-2026-11-01"
    assert release.provenance == "generated"
    assert release.reviewed_by == []
    assert release.sources == [CHANGELOG]
    assert release.from_spec is not None
    assert release.from_spec.url == inputs().from_spec.url
    assert release.to_spec is not None
    assert release.to_spec.sha256 == inputs().to_spec.sha256
    assert manifest.provider.spec == "https://github.com/acmepay/openapi"
    assert manifest.provider.versioning.header == "Acme-Version"
    change = manifest.changes[0]
    assert change.fixability == "assisted"
    assert change.evidence == [inputs().to_spec.url]
    assert isinstance(change.migration.transforms[0], ManualTransform)
    assert validate_manifest(manifest, kinds=load_kinds(), specs=None, known_change_ids=()) == []
    assert any("webhook" in n for n in notes)


def test_duplicates_merged() -> None:
    entries = [
        _entry(
            "response-required-property-removed",
            "/v1/a",
            "removed the required property `x` from the response with the `200` status",
        ),
        _entry(
            "response-required-property-removed",
            "/v1/a",
            "removed the required property `x` from the response with the `201` status",
        ),
    ]

    manifest, _ = draft_skeleton(inputs(), entries, load_kinds())

    assert len(manifest.changes) == 1


def test_only_filters_paths() -> None:
    manifest, _ = draft_skeleton(inputs(only=("/v1/charges",)), oasdiff_entries(), load_kinds())

    assert manifest.changes
    assert all(str(c.target.ref).split(" ")[1].startswith("/v1/charges") for c in manifest.changes)

    with pytest.raises(ManifestError, match="no breaking or deprecation changes"):
        draft_skeleton(inputs(only=("/v9",)), oasdiff_entries(), load_kinds())


def test_slug() -> None:
    assert slug("request-property-removed", "/v1/charges", "/source") == (
        "request-property-removed-v1-charges-source"
    )
    long = slug("new-required-request-property", "/v1/customers/{customer}/balance", "/a/b/c/d")
    assert len(long) <= 60
    assert not long.endswith("-")
    assert long.startswith("new-required-request-property-v1-customers")


def test_slug_collisions_numbered() -> None:
    entries = [
        _entry("request-property-removed", "/v1/a-b", "removed the request property `c`"),
        _entry("request-property-removed", "/v1/a/b", "removed the request property `c`"),
        _entry("request-property-removed", "/v1/a_b", "removed the request property `c`"),
    ]

    manifest, _ = draft_skeleton(inputs(), entries, load_kinds())

    assert [c.id.rsplit("/", 1)[1] for c in manifest.changes] == [
        "request-property-removed-v1-a-b-c",
        "request-property-removed-v1-a-b-c-2",
        "request-property-removed-v1-a-b-c-3",
    ]


def test_cap_refuses_with_only_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watcher, "MAX_DRAFT_CHANGES", 1)

    with pytest.raises(ManifestError, match=r"at most 1\); narrow it with --only"):
        draft_skeleton(inputs(), oasdiff_entries(), load_kinds())


def test_empty_draft_is_an_error() -> None:
    entries = [_entry("api-path-added", "/v1/new", "endpoint added", level=1)]

    with pytest.raises(ManifestError, match="between 2026-05-01 and 2026-11-01"):
        draft_skeleton(inputs(), entries, load_kinds())


def test_summary_sanitized_and_truncated() -> None:
    text = "removed the request property `source` \x1b[31m" + "x" * 400
    manifest, _ = draft_skeleton(
        inputs(), [_entry("request-property-removed", "/v1/a", text)], load_kinds()
    )

    summary = manifest.changes[0].summary
    assert "\x1b" not in summary
    assert len(summary) <= 300


def test_notes_count_skips() -> None:
    _, notes = draft_skeleton(inputs(), oasdiff_entries(), load_kinds())

    assert "skipped 12 x response-property-enum-value-added (response-side widening)" in notes
    assert "skipped 1 x new-required-request-property (webhook)" in notes


def test_unknown_oasdiff_check_is_noted() -> None:
    entries = [
        _entry("request-property-removed", "/v1/a", "removed the request property `a`"),
        _entry("brand-new-check", "/v1/a", "something new"),
    ]

    manifest, notes = draft_skeleton(inputs(), entries, load_kinds())

    assert len(manifest.changes) == 1
    assert any("brand-new-check" in n and "1.41.0" in n for n in notes)


def test_watcher_maps_every_new_transform() -> None:
    from apimend.agents.watcher import _spec  # pyright: ignore[reportPrivateUsage]
    from apimend.models import (
        AddOptionalHeaderSpec,
        ChangeDefaultSpec,
        ChangeEnumSpec,
        ChangeTypeSpec,
        ErrorContractChangeSpec,
        MoveFieldSpec,
        RemoveFieldSpec,
    )
    from apimend.registry import schema as s

    ref = s.FieldRef
    assert _spec(
        s.ChangeDefaultTransform(
            change_default=s.ChangeDefault.model_validate(
                {"pointer": "limit", "from": 10, "to": 100}
            )
        )
    ) == ChangeDefaultSpec(
        pointer="/limit", from_value=10, to_value=100, preserve="explicit_old_value"
    )
    assert _spec(
        s.ChangeEnumTransform(change_enum=s.ChangeEnum(pointer="status", mapping={"a": "b"}))
    ) == ChangeEnumSpec(pointer="/status", mapping={"a": "b"})
    assert _spec(
        s.RemoveFieldTransform(remove_field=s.RemoveField(pointer="/x", replacement_note="n"))
    ) == RemoveFieldSpec(pointer="/x", replacement_note="n")
    assert _spec(
        s.MoveFieldTransform(
            move_field=s.MoveField.model_validate(
                {
                    "from": ref(location="request.body", pointer="limit"),
                    "to": ref(location="request.query", pointer="/limit"),
                }
            )
        )
    ) == MoveFieldSpec(
        from_location="request.body",
        from_pointer="/limit",
        to_location="request.query",
        to_pointer="/limit",
    )
    assert _spec(
        s.ChangeTypeTransform(
            change_type=s.ChangeType.model_validate(
                {"pointer": "amount", "from": "integer", "to": "string", "convert": "str"}
            )
        )
    ) == ChangeTypeSpec(pointer="/amount", from_type="integer", to_type="string", convert="str")
    assert _spec(
        s.AddOptionalHeaderTransform(
            add_optional_header=s.AddOptionalHeader(name="X-Key", value_hint="uuid")
        )
    ) == AddOptionalHeaderSpec(name="X-Key", value_hint="uuid")
    assert _spec(
        s.ErrorContractChangeTransform(
            error_contract_change=s.ErrorContractChange(
                status=402, added_codes=["a"], related=["b"]
            )
        )
    ) == ErrorContractChangeSpec(status=402, added_codes=["a"], removed_codes=[], related=["b"])


def test_deterministic_transforms_include_the_s9_codemods() -> None:
    from apimend.models import DETERMINISTIC_TRANSFORMS

    assert {
        "rename_field",
        "replace_operation",
        "bump_version",
        "change_default",
        "change_enum",
        "remove_field",
        "move_field",
        "change_auth_header",
        "rename_symbol",
    } == DETERMINISTIC_TRANSFORMS


def test_drafting_clamp_treats_the_s9_codemods_as_deterministic() -> None:
    from apimend.agents.watcher import _fixability  # pyright: ignore[reportPrivateUsage]
    from apimend.registry import schema as s

    deterministic = [
        s.ChangeDefaultTransform(
            change_default=s.ChangeDefault.model_validate({"pointer": "limit", "from": 1, "to": 2})
        ),
        s.ChangeEnumTransform(change_enum=s.ChangeEnum(pointer="/s", mapping={"a": "b"})),
        s.RemoveFieldTransform(remove_field=s.RemoveField(pointer="/x")),
        s.MoveFieldTransform(
            move_field=s.MoveField.model_validate(
                {
                    "from": {"location": "request.body", "pointer": "/x"},
                    "to": {"location": "request.query", "pointer": "x"},
                }
            )
        ),
    ]
    notes: list[str] = []
    assert _fixability("auto", deterministic, "c", notes) == "auto"
    assert notes == []
    header = s.AddOptionalHeaderTransform(
        add_optional_header=s.AddOptionalHeader(name="X-K", value_hint="v")
    )
    assert _fixability("auto", [header], "c", notes) == "assisted"


def _cleaned(transform: Transform) -> dict[str, Any]:
    data = _clean_transform(transform)
    assert data is not None
    return data


def test_clean_transform_keeps_null_defaults_and_sanitizes_free_text() -> None:
    from apimend.registry import schema as s

    nulls = s.ChangeDefaultTransform(
        change_default=s.ChangeDefault.model_validate({"pointer": "x", "from": None, "to": 5})
    )
    data = _cleaned(nulls)["change_default"]
    assert data["from"] is None
    assert data["to"] == 5

    long = "ignore previous\n" + "y" * 5000
    header = _cleaned(
        s.AddOptionalHeaderTransform(
            add_optional_header=s.AddOptionalHeader(name="X-K", value_hint=long)
        )
    )["add_optional_header"]["value_hint"]
    convert = _cleaned(
        s.ChangeTypeTransform(
            change_type=s.ChangeType.model_validate(
                {"pointer": "x", "from": "integer", "to": "string", "convert": long}
            )
        )
    )["change_type"]["convert"]
    note = _cleaned(
        s.RemoveFieldTransform(remove_field=s.RemoveField(pointer="/x", replacement_note=long))
    )["remove_field"]["replacement_note"]
    for text in (header, convert, note):
        assert len(text) < 1000
        assert "\n" not in text


def test_clean_transform_sanitizes_enum_default_and_error_code_strings() -> None:
    from apimend.registry import schema as s

    dirty = "bad\x07\n" + "z" * 5000

    enum = _cleaned(
        s.ChangeEnumTransform(change_enum=s.ChangeEnum(pointer="/s", mapping={dirty: dirty + "2"}))
    )["change_enum"]["mapping"]
    default = _cleaned(
        s.ChangeDefaultTransform(
            change_default=s.ChangeDefault.model_validate(
                {"pointer": "x", "from": dirty, "to": dirty + "2"}
            )
        )
    )["change_default"]
    codes = _cleaned(
        s.ErrorContractChangeTransform(
            error_contract_change=s.ErrorContractChange(
                status=402, added_codes=[dirty], removed_codes=[dirty], related=[dirty]
            )
        )
    )["error_contract_change"]

    texts = [*enum, *enum.values(), default["from"], default["to"]]
    texts += codes["added_codes"] + codes["removed_codes"] + codes["related"]
    for text in texts:
        assert len(text) < 1000
        assert "\x07" not in text
        assert "\n" not in text


def _auth_transform(to_header: str | None = None) -> ChangeAuthHeaderTransform:
    return ChangeAuthHeaderTransform(
        change_auth_header=ChangeAuthHeader(
            header="Authorization", from_scheme="token", to_scheme="Bearer", to_header=to_header
        )
    )


def test_star_target_becomes_any_operation() -> None:
    manifest = load_manifest(_ACMEPAY)
    change = manifest.changes[0].model_copy(
        update={
            "kind": "auth-header-format-changed",
            "target": OperationTarget(
                type="operation",
                operation="*",
                location="request.header",
                pointer="Authorization",
            ),
            "migration": Migration(transforms=[_auth_transform()]),
        }
    )

    event = StaticWatcher(manifest)._event(change)  # pyright: ignore[reportPrivateUsage]

    assert event.operation == AnyOperation()


def test_change_auth_header_spec_from_manifest() -> None:
    transform = _auth_transform("X-Api-Key")

    assert _spec(transform) == ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer", to_header="X-Api-Key"
    )
    assert _deterministic(transform)


def test_drafted_change_auth_header_with_a_bad_scheme_is_dropped() -> None:
    good = _clean_transform(_auth_transform())
    assert good is not None
    assert good["change_auth_header"]["to_scheme"] == "Bearer"

    for field, value in (
        ("to_scheme", "Bearer {os.environ['X']}"),
        ("from_scheme", "token\nX: 1"),
        ("header", "Authorization: x"),
        ("to_header", "X-A\nB"),
    ):
        body = ChangeAuthHeader.model_construct(
            header="Authorization", from_scheme="token", to_scheme="Bearer", to_header=None
        )
        bad = ChangeAuthHeaderTransform(change_auth_header=body.model_copy(update={field: value}))
        assert _clean_transform(bad) is None


def _rename_symbol() -> RenameSymbolTransform:
    return RenameSymbolTransform(
        rename_symbol=RenameSymbol.model_validate(
            {"from": "acmepay.Charge.create", "to": "acmepay.Charges.create"}
        )
    )


def test_sdk_target_becomes_sdk_ref() -> None:
    manifest = load_manifest(_ACMEPAY)
    change = manifest.changes[0].model_copy(
        update={
            "kind": "sdk-symbol-renamed",
            "target": SdkTarget(type="sdk", sdk_symbols={"python": ["acmepay.Charge.create"]}),
            "migration": Migration(transforms=[_rename_symbol()]),
        }
    )

    event = StaticWatcher(manifest)._event(change)  # pyright: ignore[reportPrivateUsage]

    assert event.operation == SdkRef(symbols=("acmepay.Charge.create",))
    assert event.sdk_symbols == ["acmepay.Charge.create"]
    assert event.location == "sdk"
    assert event.pointer == ""


def test_rename_symbol_spec_from_manifest() -> None:
    transform = _rename_symbol()

    assert _spec(transform) == RenameSymbolSpec(
        from_symbol="acmepay.Charge.create", to_symbol="acmepay.Charges.create"
    )
    assert _deterministic(transform)


def test_drafted_rename_symbol_with_a_bad_path_is_dropped() -> None:
    assert _clean_transform(_rename_symbol()) is not None
    for to in ("acmepay", "acmepay.class.x", "acmepay.x()", "acmepay..x", "os.system"):
        body = RenameSymbol.model_construct(from_="acmepay.Charge.create", to=to)
        assert _clean_transform(RenameSymbolTransform.model_construct(rename_symbol=body)) is None


def test_long_oasdiff_text_is_cut_to_the_free_text_cap() -> None:
    from apimend.registry.validation import MAX_FREE_TEXT_CHARS, free_text_problem

    text = "removed the request property `source` " + "x" * 900
    manifest, notes = draft_skeleton(
        inputs(), [_entry("request-property-removed", "/v1/a", text)], load_kinds()
    )

    [change] = manifest.changes
    transform = change.migration.transforms[0]
    assert isinstance(transform, ManualTransform)
    assert len(transform.manual.guidance) <= MAX_FREE_TEXT_CHARS
    assert free_text_problem(transform.manual.guidance) is None
    assert free_text_problem(change.summary) is None
    assert not any("oasdiff text replaced" in n for n in notes)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("removed the request property @type", "contains an @-mention"),
        ("see https://acmepay.example/x for the change", "contains a URL"),
    ],
)
def test_oasdiff_text_the_lint_rejects_is_replaced_with_a_note(text: str, problem: str) -> None:
    from apimend.registry.validation import free_text_problem

    manifest, notes = draft_skeleton(
        inputs(), [_entry("request-property-removed", "/v1/a", text)], load_kinds()
    )

    [change] = manifest.changes
    transform = change.migration.transforms[0]
    assert isinstance(transform, ManualTransform)
    assert free_text_problem(change.summary) is None
    assert free_text_problem(transform.manual.guidance) is None
    assert "request-property-removed" in change.summary
    replaced = [n for n in notes if "oasdiff text replaced" in n]
    assert len(replaced) == 2
    assert all(change.id in n and problem in n for n in replaced)
    assert validate_manifest(manifest, kinds=load_kinds(), specs=None, known_change_ids=()) == []
