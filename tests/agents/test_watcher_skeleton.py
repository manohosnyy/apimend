from __future__ import annotations

import pytest
from watcher_fakes import CHANGELOG, inputs, oasdiff_entries

from apimend.agents import watcher
from apimend.agents.watcher import draft_skeleton, slug
from apimend.errors import ManifestError
from apimend.registry.kinds import load_kinds
from apimend.registry.schema import ManualTransform
from apimend.registry.validation import validate_manifest
from apimend.tools.openapi_diff import OasdiffChange


def _entry(check: str, path: str, text: str, level: int = 3) -> OasdiffChange:
    return OasdiffChange.model_validate(
        {"id": check, "level": level, "text": text, "operation": "POST", "path": path}
    )


def test_skeleton_from_acmepay_diff() -> None:
    manifest, notes = draft_skeleton(inputs(), oasdiff_entries(), load_kinds())

    triples = {(c.kind, c.target.operation, c.target.pointer) for c in manifest.changes}
    assert ("new-required-request-property", "POST /v1/charges", "/payment_method") in triples
    assert ("request-property-removed", "POST /v1/charges", "/source") in triples
    assert all(not c.kind.endswith("enum-value-added") for c in manifest.changes)
    assert all(c.target.operation.split(" ")[1].startswith("/") for c in manifest.changes)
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
    assert all(c.target.operation.split(" ")[1].startswith("/v1/charges") for c in manifest.changes)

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
