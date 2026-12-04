"""S1 acceptance: `apimend scan` finds every literal-URL call site of the changed
operation in the sample repo, and nothing else."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner, Result

from apimend.cli import app
from apimend.models import OperationRef, RunState

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_REPO = ROOT / "examples" / "sample-repo"
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"

runner = CliRunner()


def _scan(*extra: str, manifest: Path = MANIFEST, spec: Path = OLD_SPEC) -> Result:
    return runner.invoke(
        app, ["scan", str(SAMPLE_REPO), "--manifest", str(manifest), "--spec", str(spec), *extra]
    )


def test_scan_json_finds_every_literal_call_site_and_nothing_else() -> None:
    result = _scan("--json")

    assert result.exit_code == 0, result.stderr
    state = RunState.model_validate_json(result.stdout)
    impact, webhook_impact = state.impacts
    assert impact.change_id == "acmepay/2026-11-01/charges-source-renamed"
    assert {(s.file, s.line, s.client) for s in impact.call_sites} == {
        ("acme_shop/billing.py", 15, "requests"),
        ("acme_shop/checkout.py", 19, "httpx.Client"),
        ("acme_shop/checkout.py", 33, "httpx.AsyncClient"),
    }
    assert len(impact.call_sites) == 3
    assert {s.operation for s in impact.call_sites} == {
        OperationRef(method="POST", path="/v1/charges")
    }
    assert webhook_impact.change_id == "acmepay/2026-11-01/webhook-charge-source-renamed"
    assert {(s.file, s.line, s.client) for s in webhook_impact.call_sites} == {
        ("acme_shop/webhooks.py", 12, "webhook:table")
    }


def test_scan_table_output() -> None:
    result = _scan()

    assert result.exit_code == 0, result.stderr
    out = result.stdout
    assert out.startswith("acmepay/2026-11-01/charges-source-renamed")
    assert "POST /v1/charges" in out
    assert "fixability=auto" in out
    assert "sunset=2027-05-01" in out
    assert "acme_shop/billing.py:15:" in out
    assert "acme_shop/checkout.py:19:" in out
    assert "acme_shop/checkout.py:33:" in out
    assert "httpx.AsyncClient" in out
    assert "refunds.py" not in out
    assert out.endswith("4 affected call sites across 2 changes.\n")


def test_scan_with_the_wrong_spec_is_a_user_error(tmp_path: Path) -> None:
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "servers": [{"url": "https://api.acmepay.example"}],
                "paths": {"/v1/charges": {"get": {}}},
            }
        ),
        encoding="utf-8",
    )

    result = _scan(spec=spec)

    assert result.exit_code == 1
    assert "POST /v1/charges" in result.stderr
    assert result.stdout == ""


def test_scan_with_an_invalid_manifest_is_a_user_error(tmp_path: Path) -> None:
    manifest = tmp_path / "bad-manifest.yaml"
    manifest.write_text("- not a manifest\n", encoding="utf-8")

    result = _scan(manifest=manifest)

    assert result.exit_code == 1
    assert "bad-manifest.yaml" in result.stderr
    assert result.stdout == ""


def test_scan_with_a_spec_without_servers_is_a_user_error(tmp_path: Path) -> None:
    spec = tmp_path / "relative.json"
    spec.write_text(
        json.dumps({"servers": [{"url": "/"}], "paths": {"/v1/charges": {"post": {}}}}),
        encoding="utf-8",
    )

    result = _scan(spec=spec)

    assert result.exit_code == 1
    assert "absolute server URL" in result.stderr
    assert result.stdout == ""
