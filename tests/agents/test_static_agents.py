from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pytest
from release_specs import spec_for

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.watcher import StaticWatcher
from apimend.models import (
    AddRequiredFieldSpec,
    AnyOperation,
    BumpVersionSpec,
    ChangeEvent,
    DefaultVersion,
    ImpactReport,
    ManualSpec,
    OperationRef,
    RenameFieldSpec,
    ReplaceOperationSpec,
    RunState,
    SdkRef,
)
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.tools.openapi_spec import SpecIndex, load_spec

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"


def test_static_watcher_emits_one_event_per_change(tmp_path: Path) -> None:
    events = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(RunState(repo=tmp_path)))

    assert len(events) == 2
    event = events[0]
    assert event.change_id == "acmepay/2026-11-01/charges-source-renamed"
    assert event.provider == "acmepay"
    assert event.release == "acmepay-2026-11-01"
    assert (event.from_version, event.to_version) == ("2026-05-01", "2026-11-01")
    assert event.operation == OperationRef(method="POST", path="/v1/charges")
    assert (event.location, event.pointer) == ("request.body", "/source")
    assert event.fixability == "auto"
    assert event.provenance == "community"
    assert event.deprecated_at == date(2026, 5, 1)
    assert event.sunset_at == date(2027, 5, 1)
    assert event.evidence == ["https://docs.acmepay.example/changelog#2026-11-01"]


def test_static_watcher_carries_transforms_and_guidance(tmp_path: Path) -> None:
    [event, _webhook] = asyncio.run(
        StaticWatcher(load_manifest(MANIFEST)).watch(RunState(repo=tmp_path))
    )

    assert event.transforms == [
        RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")
    ]
    assert event.guidance is not None
    assert event.guidance.startswith("If `source` held a card token")


def test_static_analyst_scans_the_workspace_when_set(tmp_path: Path) -> None:
    repo, workspace = tmp_path / "repo", tmp_path / "workspace"
    repo.mkdir()
    workspace.mkdir()
    (workspace / "app.py").write_text(
        'import requests\nrequests.post("https://api.acmepay.example/v1/charges", json=SOURCE)\n',
        encoding="utf-8",
    )
    state = RunState(repo=repo, workspace=workspace)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state))

    assert [s.file for s in report.call_sites] == ["app.py"]


def test_static_analyst_reports_only_the_target_operation(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "import requests\n"
        'requests.post("https://api.acmepay.example/v1/charges", json=SOURCE)\n'
        'requests.get("https://api.acmepay.example/v1/charges")\n'
        'requests.post(f"{BASE}/v1/charges")\n',
        encoding="utf-8",
    )
    state = RunState(repo=tmp_path)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state))

    assert report.change_id == event.change_id
    assert [(s.file, s.line, s.client, s.found_by) for s in report.call_sites] == [
        ("app.py", 2, "requests", "static")
    ]
    assert report.call_sites[0].url == "https://api.acmepay.example/v1/charges"


def test_static_watcher_carries_sdk_symbols(tmp_path: Path) -> None:
    [event, _webhook] = asyncio.run(
        StaticWatcher(load_manifest(MANIFEST)).watch(RunState(repo=tmp_path))
    )

    assert event.sdk_symbols == ["acmepay.Charge.create"]


def test_static_analyst_reports_sdk_calls(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        'import acmepay\n\nacmepay.Charge.create(amount=1, source="tok")\n', encoding="utf-8"
    )
    state = RunState(repo=tmp_path)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state))

    [site] = report.call_sites
    assert (site.file, site.line, site.column) == ("app.py", 3, 1)
    assert site.client == "acmepay.Charge.create"
    assert site.url is None
    assert site.found_by == "static"
    assert site.confidence == 1.0
    assert site.operation == event.operation


NEXT = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml"
BUMP = ROOT / "tests/fixtures/manifests/acmepay-version-bump.yaml"
STRIPE = ROOT / "src/apimend/registry/providers/stripe/stripe-2026-03-25.dahlia.yaml"


def test_watcher_maps_every_transform_kind(tmp_path: Path) -> None:
    state = RunState(repo=tmp_path)
    events = {
        e.change_id: e
        for path in (NEXT, BUMP)
        for e in asyncio.run(StaticWatcher(load_manifest(path)).watch(state))
    }

    [required] = events["acmepay/2027-03-01/refunds-reason-required"].transforms
    assert isinstance(required, AddRequiredFieldSpec)
    assert (required.pointer, required.type) == ("/reason", "string")
    [moved] = events["acmepay/2027-03-01/charges-retrieve-moved"].transforms
    assert moved == ReplaceOperationSpec(
        from_operation=OperationRef(method="GET", path="/v1/charges/{charge_id}"),
        to_operation=OperationRef(method="GET", path="/v2/charges/{charge_id}"),
        param_mapping={},
    )
    [manual] = events["acmepay/2027-03-01/list-charges-paginated"].transforms
    assert isinstance(manual, ManualSpec)
    assert "starting_after" in manual.guidance
    [bump] = events["acmepay/2026-11-01/version-header"].transforms
    assert bump == BumpVersionSpec(
        header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )
    assert {e.fixability for e in events.values()} == {"assisted", "auto"}


def test_only_a_release_wide_bump_starts_from_the_releases_older_versions(tmp_path: Path) -> None:
    state = RunState(repo=tmp_path)
    one_call = load_manifest(BUMP)
    release = one_call.release.model_copy(update={"also_from": ["2026-03-01"]})

    def bump(manifest: Manifest) -> BumpVersionSpec:
        events = asyncio.run(StaticWatcher(manifest).watch(state))
        [spec] = [t for e in events for t in e.transforms if isinstance(t, BumpVersionSpec)]
        return spec

    stripe = load_manifest(STRIPE)
    assert bump(stripe).also_from == tuple(stripe.release.also_from)
    assert len(bump(stripe).also_from) == 5
    assert bump(one_call.model_copy(update={"release": release})).also_from == ()


def test_static_watcher_maps_a_webhook_change(tmp_path: Path) -> None:
    from apimend.models import PayloadShapeChangeSpec, WebhookRef

    events = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(RunState(repo=tmp_path)))

    event = events[-1]
    assert event.operation == WebhookRef(event="charge.succeeded")
    assert event.location == "payload"
    assert event.pointer == "/data/object/source"
    assert event.transforms == [
        PayloadShapeChangeSpec(
            transform="payload_shape_change",
            pointer="/data/object",
            from_pointer="/source",
            to_pointer="/payment_method",
        )
    ]


WEBHOOK_APP = (
    "def on_succeeded(event):\n"
    '    charge = event["data"]["object"]\n'
    '    return charge["source"]\n'
    "\n\n"
    'TABLE = {"charge.succeeded": on_succeeded}\n'
)


def webhook_event(**update: object) -> ChangeEvent:
    from apimend.models import PayloadShapeChangeSpec, WebhookRef

    event = ChangeEvent(
        change_id="acmepay/2026-11-01/webhook-charge-source-renamed",
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind="webhook-payload-changed",
        category="breaking",
        severity="error",
        operation=WebhookRef(event="charge.succeeded"),
        location="payload",
        pointer="/data/object/source",
        fixability="auto",
        provenance="community",
        summary="s",
        transforms=[
            PayloadShapeChangeSpec(
                transform="payload_shape_change",
                pointer="/data/object",
                from_pointer="/source",
                to_pointer="/payment_method",
            )
        ],
    )
    return event.model_copy(update=update)


def test_static_analyst_finds_webhook_handlers(tmp_path: Path) -> None:
    (tmp_path / "hooks.py").write_text(WEBHOOK_APP, encoding="utf-8")
    event = webhook_event(sdk_symbols=["acmepay.Charge.create"])

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, RunState(repo=tmp_path)))

    [site] = report.call_sites
    assert (site.file, site.line, site.client) == ("hooks.py", 1, "webhook:table")
    assert (site.operation, site.confidence, site.found_by) == (event.operation, 1.0, "static")


def test_star_change_reaches_every_resolved_call(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "import requests\n"
        'requests.post("https://api.acmepay.example/v1/charges")\n'
        'requests.get("https://api.acmepay.example/v1/charges")\n'
        'requests.post(f"{BASE}/v1/charges")\n',
        encoding="utf-8",
    )
    state = RunState(repo=tmp_path)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))
    star = event.model_copy(update={"operation": AnyOperation(), "sdk_symbols": []})

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(star, state))

    assert [(s.line, s.operation) for s in report.call_sites] == [
        (2, OperationRef(method="POST", path="/v1/charges")),
        (3, OperationRef(method="GET", path="/v1/charges")),
    ]


def test_star_change_keeps_any_operation_on_sdk_sites(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "import acmepay\nimport requests\n"
        'acmepay.Charge.create(amount=1, source="tok")\n'
        'requests.get("https://api.acmepay.example/v1/charges")\n',
        encoding="utf-8",
    )
    state = RunState(repo=tmp_path)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))
    star = event.model_copy(update={"operation": AnyOperation()})

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(star, state))

    by_line = {s.line: s for s in report.call_sites}
    assert by_line[3].client == "acmepay.Charge.create"
    assert by_line[3].operation == AnyOperation()
    assert by_line[4].operation == OperationRef(method="GET", path="/v1/charges")


def test_sdk_change_sites_are_the_sdk_calls_only() -> None:
    repo = ROOT / "examples/sample-repo-wrapped"
    state = RunState(repo=repo)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))
    sdk = event.model_copy(
        update={
            "operation": SdkRef(symbols=("acmepay.Charge.create",)),
            "sdk_symbols": ["acmepay.Charge.create"],
            "location": "sdk",
            "pointer": "",
        }
    )

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(sdk, state))

    assert [(s.file, s.client, s.url) for s in report.call_sites] == [
        ("acme_ops/sdk_billing.py", "acmepay.Charge.create", None),
        ("acme_ops/sdk_billing.py", "acmepay.Charge.create", None),
    ]
    assert all(s.operation == sdk.operation for s in report.call_sites)


def test_an_sdk_change_never_resolves_http_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins the `_analyze_sdk` branch: the HTTP path would give the same sites here,
    but an SDK change must not scan, resolve or match a single HTTP call."""
    repo = ROOT / "examples/sample-repo-wrapped"
    state = RunState(repo=repo)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))
    sdk = event.model_copy(
        update={
            "operation": SdkRef(symbols=("acmepay.Charge.create",)),
            "sdk_symbols": ["acmepay.Charge.create"],
            "location": "sdk",
            "pointer": "",
        }
    )

    async def no_http(self: StaticAnalyst, root: Path) -> object:
        raise AssertionError("an SDK change resolved HTTP calls")

    monkeypatch.setattr(StaticAnalyst, "_resolved_calls", no_http)

    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(sdk, state))

    assert [s.client for s in report.call_sites] == ["acmepay.Charge.create"] * 2


# The AcmePay change removes `source` from the charge request body (request-property-removed).
CHARGES = '"https://api.acmepay.example/v1/charges"'


def _sites(tmp_path: Path, code: str, **update: object) -> list[int]:
    (tmp_path / "app.py").write_text(
        f"import acmepay\nimport requests\ndef pay(extra):\n{code}", encoding="utf-8"
    )
    state = RunState(repo=tmp_path)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))
    event = event.model_copy(update=update)
    report = asyncio.run(StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state))
    return [s.line for s in report.call_sites]


def test_a_removed_field_reaches_only_calls_that_may_send_it(tmp_path: Path) -> None:
    code = (
        f'    requests.post({CHARGES}, json={{"amount": 1, "source": "tok"}})\n'  # 4: sends it
        f'    requests.post({CHARGES}, json={{"amount": 1}})\n'  # 5: certainly not
        f"    requests.post({CHARGES}, json=extra)\n"  # 6: unknown
        f"    requests.post({CHARGES})\n"  # 7: no body
        f'    requests.post({CHARGES}, data={{"source[type]": "card"}})\n'  # 8: form key
    )
    assert _sites(tmp_path, code) == [4, 6, 8]


def test_a_deprecated_field_reaches_only_calls_that_may_send_it(tmp_path: Path) -> None:
    code = (
        f'    requests.post({CHARGES}, json={{"amount": 1, "source": "tok"}})\n'  # 4: sends it
        f'    requests.post({CHARGES}, json={{"amount": 1}})\n'  # 5: certainly not
        "    acmepay.Charge.create(amount=1)\n"  # 6: certainly not
        "    acmepay.Charge.create(**extra)\n"  # 7: unknown
    )
    for kind in ("request-property-deprecated", "request-property-deprecated-with-sunset"):
        assert _sites(tmp_path, code, kind=kind) == [4, 7], kind


def test_a_removed_field_reaches_only_sdk_calls_that_may_send_it(tmp_path: Path) -> None:
    code = (
        '    acmepay.Charge.create(amount=1, source="tok")\n'  # 4
        "    acmepay.Charge.create(amount=1)\n"  # 5: certainly not
        "    acmepay.Charge.create(**extra)\n"  # 6: unknown
    )
    assert _sites(tmp_path, code) == [4, 6]


def test_other_kinds_reach_every_call_of_the_operation(tmp_path: Path) -> None:
    # A new required field breaks exactly the calls that don't send it.
    code = f'    requests.post({CHARGES}, json={{"amount": 1}})\n'
    assert _sites(tmp_path, code, kind="new-required-request-property") == [4]
    assert _sites(tmp_path, code, location="request.query") == [4]


def test_a_nested_required_field_reaches_only_calls_that_may_send_its_parent(
    tmp_path: Path,
) -> None:
    # `source.type` becomes required: it matters only to calls that send `source`.
    code = (
        f'    requests.post({CHARGES}, json={{"source": {{"id": "tok"}}}})\n'  # 4: sends it
        f'    requests.post({CHARGES}, json={{"amount": 1}})\n'  # 5: certainly not
        f"    requests.post({CHARGES}, json=extra)\n"  # 6: unknown
        "    acmepay.Charge.create(amount=1)\n"  # 7: certainly not
    )
    for kind in ("new-required-request-property", "request-property-became-required"):
        assert _sites(tmp_path, code, kind=kind, pointer="/source/type") == [4, 6], kind


def test_a_new_required_field_reaches_only_calls_that_may_lack_it(tmp_path: Path) -> None:
    code = (
        f'    requests.post({CHARGES}, json={{"source": "tok"}})\n'  # 4: already sends it
        f'    requests.post({CHARGES}, json={{"amount": 1}})\n'  # 5: lacks it
        f"    requests.post({CHARGES}, json=extra)\n"  # 6: unknown
        '    acmepay.Charge.create(source="tok")\n'  # 7: already sends it
    )
    assert _sites(tmp_path, code, kind="new-required-request-property") == [5, 6]


def test_a_body_dict_built_up_by_key_counts_its_added_keys_as_maybe_sent(tmp_path: Path) -> None:
    # TimeTracker: `data = {...}; if x: data["k"] = ...; stripe.PaymentIntent.create(**data)`.
    code = (
        '    with_source = {"amount": 1}\n'
        "    if extra:\n"
        '        with_source["source"] = extra\n'
        f"    requests.post({CHARGES}, json=with_source)\n"  # 7: may send it
        '    without = {"amount": 1}\n'
        "    if extra:\n"
        '        without["description"] = extra\n'
        "    acmepay.Charge.create(**without)\n"  # 11: certainly not
    )
    assert _sites(tmp_path, code) == [7]
    # Becomes required at the top level: a call that only may send it may lack it.
    assert _sites(tmp_path, code, kind="new-required-request-property") == [7, 11]
    # Nested in `source`: only a call that may send `source`.
    assert _sites(tmp_path, code, kind="new-required-request-property", pointer="/source/type") == [
        7
    ]


# --- a repo that sends no version, to a provider with a documented default ---------------

GITHUB = ROOT / "src/apimend/registry/providers/github/github-2026-03-10.yaml"
CREATE_ISSUE = (
    "import requests\n"
    'requests.post("https://api.github.com/repos/o/r/issues", json={"assignee": "x"})\n'
)
SEND_IT = (
    "your code sends no X-GitHub-Api-Version, so GitHub uses 2022-11-28: "
    "send 2026-03-10 when you merge this"
)


def _github_reports(tmp_path: Path, **files: str) -> list[ImpactReport]:
    for name, source in files.items():
        (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
    manifest = load_manifest(GITHUB)
    analyst = StaticAnalyst(SpecIndex.from_document(spec_for(manifest)))
    state = RunState(repo=tmp_path)

    async def analyze() -> list[ImpactReport]:
        events = await StaticWatcher(manifest).watch(state)
        return [await analyst.analyze(event, state) for event in events]

    return asyncio.run(analyze())


def test_every_event_carries_the_providers_default_version(tmp_path: Path) -> None:
    state = RunState(repo=tmp_path)

    github = asyncio.run(StaticWatcher(load_manifest(GITHUB)).watch(state))
    acmepay = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))

    assert {e.default_version for e in github} == {
        DefaultVersion(
            provider_name="GitHub",
            header="X-GitHub-Api-Version",
            version="2022-11-28",
            hosts=("api.github.com",),
        )
    }
    assert {e.default_version for e in acmepay} == {None}


def test_every_report_says_the_version_is_assumed(tmp_path: Path) -> None:
    """Not only the bump's: a bump that is already handled has no report."""
    reports = _github_reports(tmp_path, bot=CREATE_ISSUE)

    assert [r.assumed_version for r in reports] == [SEND_IT] * 3
    assert [len(r.call_sites) for r in reports] == [1, 0, 1]


@pytest.mark.parametrize(
    "header",
    [
        "H = {'X-GitHub-Api-Version': '2022-11-28'}\n",
        "H = {'X-GitHub-Api-Version': settings.VERSION}\n",
    ],
)
def test_no_version_is_assumed_when_the_code_names_the_header(tmp_path: Path, header: str) -> None:
    reports = _github_reports(tmp_path, bot=CREATE_ISSUE, headers=header)

    assert [r.assumed_version for r in reports] == [None] * 3


def test_no_version_is_assumed_for_a_repo_that_does_not_call_the_provider(tmp_path: Path) -> None:
    assert [r.assumed_version for r in _github_reports(tmp_path)] == [None] * 3
