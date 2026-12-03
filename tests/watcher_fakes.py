"""Shared fakes for the Watcher drafting tests: an AcmePay provider and its specs."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from apimend.agents.watcher import DraftInputs
from apimend.tools.openapi_diff import OasdiffChange
from apimend.tools.sources import ProviderSource, ResolvedSpec, sha256_hex

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CHANGELOG = "https://docs.acmepay.example/changelog"

ACMEPAY = ProviderSource(
    id="acmepay",
    name="AcmePay",
    repo="acmepay/openapi",
    spec_path="openapi-{version}.json",
    version_check="file_exists",
    versioning_scheme="header",
    versioning_header="Acme-Version",
    changelog_urls=(CHANGELOG,),
    changelog_hosts=frozenset({"docs.acmepay.example"}),
)


def resolved(version: str) -> ResolvedSpec:
    path = FIXTURES / "acmepay" / f"openapi-{version}.json"
    commit = ("a" if version == "2026-05-01" else "b") * 40
    return ResolvedSpec(
        provider="acmepay",
        version=version,
        commit=commit,
        url=f"https://raw.githubusercontent.com/acmepay/openapi/{commit}/openapi-{version}.json",
        sha256=sha256_hex(path.read_bytes()),
        path=path,
    )


def inputs(
    from_version: str = "2026-05-01", to_version: str = "2026-11-01", only: tuple[str, ...] = ()
) -> DraftInputs:
    return DraftInputs(
        source=ACMEPAY,
        from_spec=resolved(from_version),
        to_spec=resolved(to_version),
        changelog_urls=(CHANGELOG,),
        published=date(2026, 10, 15),
        only=only,
    )


def oasdiff_entries(
    name: str = "acmepay-2026-05-01--2026-11-01.json",
) -> list[OasdiffChange]:
    data = json.loads((FIXTURES / "oasdiff" / name).read_text(encoding="utf-8"))
    return [OasdiffChange.model_validate(entry) for entry in data]


BRANCH_SHA = "d" * 40


def github_routes(changelog_html: str = "<p>`source` is replaced by `payment_method`.</p>"):
    """An httpx handler serving AcmePay's fixture specs as if from GitHub, plus a
    changelog page. Returns (handler, seen requests)."""
    import httpx

    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        host, path = request.url.host, request.url.path
        if host == "api.github.com" and path == "/repos/acmepay/openapi":
            return httpx.Response(200, json={"default_branch": "main"})
        if host == "api.github.com" and path == "/repos/acmepay/openapi/commits/main":
            return httpx.Response(200, json={"sha": BRANCH_SHA})
        prefix = f"/acmepay/openapi/{BRANCH_SHA}/"
        if host == "raw.githubusercontent.com" and path.startswith(prefix):
            file = FIXTURES / "acmepay" / path.removeprefix(prefix)
            if file.is_file():
                return httpx.Response(200, content=file.read_bytes())
        if host == "docs.acmepay.example" and path == "/changelog":
            return httpx.Response(200, text=changelog_html)
        return httpx.Response(404)

    return handle, seen


def pinned_acmepay_manifest(directory: Path) -> Path:
    """A copy of the AcmePay 2026-11-01 manifest pinned to its fixture specs, served by
    `github_routes()` at raw.githubusercontent.com."""
    import yaml

    source = (
        FIXTURES.parent.parent / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
    )
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    base = f"https://raw.githubusercontent.com/acmepay/openapi/{BRANCH_SHA}"
    for key, version in (("from_spec", "2026-05-01"), ("to_spec", "2026-11-01")):
        spec = FIXTURES / "acmepay" / f"openapi-{version}.json"
        data["release"][key] = {
            "url": f"{base}/openapi-{version}.json",
            "sha256": sha256_hex(spec.read_bytes()),
        }
    path = directory / "acmepay" / "acmepay-2026-11-01.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path
