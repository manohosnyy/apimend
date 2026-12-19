"""Every manifest in the registry loads and passes registry CI (manifest spec §9)."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from apimend.errors import ManifestError
from apimend.models import OperationRef
from apimend.registry.kinds import load_kinds
from apimend.registry.loader import load_manifest
from apimend.registry.validation import (
    SpecPair,
    layout_problems,
    missing_operation_targets,
    validate_manifest,
)
from apimend.tools.openapi_spec import load_spec_document

PROVIDERS = Path(__file__).resolve().parents[2] / "src" / "apimend" / "registry" / "providers"
MANIFESTS = sorted(PROVIDERS.rglob("*.yaml"))
ACMEPAY = PROVIDERS / "acmepay" / "acmepay-2026-11-01.yaml"


def test_registry_is_not_empty() -> None:
    assert ACMEPAY in MANIFESTS


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.name)
def test_manifest_loads(path: Path) -> None:
    manifest = load_manifest(path)

    assert path.stem == manifest.release.id
    assert path.parent.name == manifest.provider.id


def _fixture_specs(fixtures_dir: Path, provider: str, versions: list[str]) -> SpecPair | None:
    paths = [fixtures_dir / provider / f"openapi-{v}.json" for v in versions]
    if not all(p.is_file() for p in paths):
        return None  # real-provider manifests check targets in the network job
    return SpecPair(
        from_document=load_spec_document(paths[0]), to_document=load_spec_document(paths[1])
    )


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: p.name)
def test_registry_ci_passes(path: Path, fixtures_dir: Path) -> None:
    manifest = load_manifest(path)
    known = {change.id for other in MANIFESTS for change in load_manifest(other).changes}
    specs = _fixture_specs(
        fixtures_dir,
        manifest.provider.id,
        [manifest.release.from_version, manifest.release.to_version],
    )

    problems = validate_manifest(manifest, kinds=load_kinds(), specs=specs, known_change_ids=known)

    assert problems == []
    assert layout_problems(path, manifest) == []


def test_acmepay_is_checked_against_its_fixture_specs(fixtures_dir: Path) -> None:
    assert _fixture_specs(fixtures_dir, "acmepay", ["2026-05-01", "2026-11-01"]) is not None


def test_missing_target_is_reported() -> None:
    manifest = load_manifest(ACMEPAY)

    assert missing_operation_targets(
        manifest, {OperationRef(method="GET", path="/v1/charges")}
    ) == ["acmepay/2026-11-01/charges-source-renamed: POST /v1/charges not in spec"]


@pytest.mark.parametrize(
    ("name", "content", "also"),
    [
        ("missing.yaml", None, None),
        ("unclosed.yaml", "a: [unclosed\n", None),
        ("list.yaml", "- just a list\n", None),
        ("invalid.yaml", "manifest: 0.3.0\nprovider: {}\nrelease: {}\n", "changes"),
    ],
)
def test_loader_errors_name_the_file(
    tmp_path: Path, name: str, content: str | None, also: str | None
) -> None:
    path = tmp_path / name
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(ManifestError, match=name) as info:
        load_manifest(path)
    if also:
        assert also in str(info.value)


STRIPE = PROVIDERS / "stripe" / "stripe-2026-09-30.endive.yaml"


@pytest.mark.parametrize(
    "path", sorted((PROVIDERS / "stripe").glob("*.yaml")), ids=lambda p: p.stem
)
def test_stripe_changes_name_their_python_sdk_call(path: Path) -> None:
    # Stripe users call the API through stripe-python, not raw HTTP: without these
    # names the scan finds none of their code (dogfooding, 2026-12-15).
    for change in load_manifest(path).changes:
        target = change.target
        assert target.type == "operation"
        if target.operation == "*":
            # The release's version bump targets every call and names no SDK call; a
            # repo that reaches Stripe only through stripe-python gives it no site
            # (known limit, design doc decisions log).
            assert change.kind == "api-version-released", change.id
            continue
        symbols = target.sdk_symbols.get("python", [])
        assert symbols, change.id
        assert all(s.startswith("stripe.") for s in symbols), change.id


def test_stripe_checkout_sdk_call_is_a_site() -> None:
    from apimend.tools.code_search import find_sdk_calls_in_source

    (change,) = [
        c
        for c in load_manifest(STRIPE).changes
        if c.target.type == "operation" and c.target.operation == "POST /v1/checkout/sessions"
    ]
    source = (
        "import stripe\n"
        "def checkout():\n"
        "    return stripe.checkout.Session.create(\n"
        '        payment_method_types=["card"], mode="payment"\n'
        "    )\n"
    )

    calls = find_sdk_calls_in_source(source, "app.py", change.target.sdk_symbols["python"])

    assert [(c.line, c.symbol) for c in calls] == [(3, "stripe.checkout.Session.create")]


def test_stripe_releases_chain_without_a_gap() -> None:
    # Each bundled Stripe release runs from the last version of one named release to the
    # first version of the next (only that one ships breaking changes), so a repo on any
    # version from the oldest manifest onward has a path to the newest. Version strings
    # are `YYYY-MM-DD.<codename>` and sort by date.
    releases = sorted(
        (load_manifest(p).release for p in (PROVIDERS / "stripe").glob("*.yaml")),
        key=lambda r: r.to_version,
    )
    assert len(releases) >= 3
    for earlier, later in itertools.pairwise(releases):
        assert earlier.to_version < later.from_version, (earlier.id, later.id)
        assert earlier.to_version.partition(".")[2] == later.from_version.partition(".")[2], (
            earlier.id,
            later.id,
        )


OPENAI = PROVIDERS / "openai" / "openai-2026-12-01.yaml"


def test_openai_changes_name_their_python_sdk_call() -> None:
    for change in load_manifest(OPENAI).changes:
        target = change.target
        assert target.type == "operation"
        symbols = target.sdk_symbols.get("python", [])
        assert symbols, change.id
        assert all(s.startswith("openai.") for s in symbols), change.id


def test_openai_prompt_and_evals_sdk_calls_are_sites() -> None:
    from apimend.tools.code_search import find_sdk_calls_in_source

    source = (
        "import openai\n"
        'openai.responses.create(prompt={"id": "pmpt_1"})\n'
        'openai.evals.runs.output_items.list("run_1", eval_id="eval_1")\n'
    )
    symbols = [
        s
        for c in load_manifest(OPENAI).changes
        if c.target.type == "operation"
        for s in c.target.sdk_symbols["python"]
    ]

    calls = find_sdk_calls_in_source(source, "app.py", symbols)

    assert [(c.line, c.symbol) for c in calls] == [
        (2, "openai.responses.create"),
        (3, "openai.evals.runs.output_items.list"),
    ]
