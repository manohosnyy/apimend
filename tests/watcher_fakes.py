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
