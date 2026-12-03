from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from apimend.errors import ConfigError, ToolError
from apimend.tools.sources import (
    PROVIDERS,
    Fetcher,
    ResolvedSpec,
    changelog_urls_for,
    fetch_changelog,
    html_to_text,
    parse_version_arg,
    provider_source,
    resolve_spec,
    sha256_hex,
)

SHA = "c" * 40
STRIPE_SPEC = json.dumps(
    {"openapi": "3.0.0", "info": {"version": "2026-09-30.endive"}, "paths": {}}
).encode()


@pytest.fixture(autouse=True)
def cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(root))
    return root


Handler = Callable[[httpx.Request], httpx.Response]


def _github(routes: dict[str, httpx.Response], seen: list[httpx.Request]) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        key = f"{request.url.host}{request.url.path}"
        if key in routes:
            return routes[key]
        return httpx.Response(404)

    return handle


def _resolve(handler: Handler, provider: str, arg: str) -> ResolvedSpec:
    source = provider_source(provider)
    fetcher = Fetcher(transport=httpx.MockTransport(handler))
    return asyncio.run(resolve_spec(fetcher, source, arg))


def test_stripe_resolves_matching_info_version(cache: Path) -> None:
    seen: list[httpx.Request] = []
    routes = {
        "api.github.com/repos/stripe/openapi": httpx.Response(
            200, json={"default_branch": "master"}
        ),
        "api.github.com/repos/stripe/openapi/commits/master": httpx.Response(
            200, json={"sha": SHA}
        ),
        f"raw.githubusercontent.com/stripe/openapi/{SHA}/openapi/spec3.json": httpx.Response(
            200, content=STRIPE_SPEC
        ),
    }

    resolved = _resolve(_github(routes, seen), "stripe", "2026-09-30.endive")

    assert resolved.commit == SHA
    assert (
        resolved.url == f"https://raw.githubusercontent.com/stripe/openapi/{SHA}/openapi/spec3.json"
    )
    assert resolved.sha256 == sha256_hex(STRIPE_SPEC)
    assert resolved.path.read_bytes() == STRIPE_SPEC
    assert cache in resolved.path.parents
    assert all("authorization" not in r.headers for r in seen)


def test_stripe_uses_explicit_ref_and_reuses_cache() -> None:
    seen: list[httpx.Request] = []
    routes = {
        "api.github.com/repos/stripe/openapi/commits/v2603": httpx.Response(200, json={"sha": SHA}),
        f"raw.githubusercontent.com/stripe/openapi/{SHA}/openapi/spec3.json": httpx.Response(
            200, content=STRIPE_SPEC
        ),
    }

    first = _resolve(_github(routes, seen), "stripe", "2026-09-30.endive@v2603")
    second = _resolve(_github(routes, seen), "stripe", "2026-09-30.endive@v2603")

    assert first == second
    assert [r.url.host for r in seen].count("raw.githubusercontent.com") == 1


def test_stripe_wrong_version_names_the_fix() -> None:
    routes = {
        "api.github.com/repos/stripe/openapi/commits/master": httpx.Response(
            200, json={"sha": SHA}
        ),
        "api.github.com/repos/stripe/openapi": httpx.Response(
            200, json={"default_branch": "master"}
        ),
        f"raw.githubusercontent.com/stripe/openapi/{SHA}/openapi/spec3.json": httpx.Response(
            200, content=STRIPE_SPEC
        ),
    }

    with pytest.raises(ToolError, match=r"2026-09-30\.endive") as info:
        _resolve(_github(routes, []), "stripe", "2026-08-26.dahlia")
    assert "2026-08-26.dahlia@<tag>" in str(info.value)


def test_github_missing_version_file() -> None:
    routes = {
        "api.github.com/repos/github/rest-api-description": httpx.Response(
            200, json={"default_branch": "main"}
        ),
        "api.github.com/repos/github/rest-api-description/commits/main": httpx.Response(
            200, json={"sha": SHA}
        ),
    }

    with pytest.raises(
        ToolError, match=r"GitHub has no .*api\.github\.com\.2099-01-01\.json at main"
    ):
        _resolve(_github(routes, []), "github", "2099-01-01")


def test_openai_resolves_by_date() -> None:
    seen: list[httpx.Request] = []
    routes = {
        "api.github.com/repos/openai/openai-openapi": httpx.Response(
            200, json={"default_branch": "manual_spec"}
        ),
        "api.github.com/repos/openai/openai-openapi/commits": httpx.Response(
            200, json=[{"sha": SHA}]
        ),
        f"raw.githubusercontent.com/openai/openai-openapi/{SHA}/openapi.yaml": httpx.Response(
            200, content=b"openapi: 3.1.0\npaths: {}\n"
        ),
    }

    resolved = _resolve(_github(routes, seen), "openai", "2026-11-24")

    listing = next(r for r in seen if r.url.path.endswith("/commits"))
    assert listing.url.params["until"] == "2026-11-24T23:59:59Z"
    assert listing.url.params["path"] == "openapi.yaml"
    assert listing.url.params["sha"] == "manual_spec"
    assert listing.url.params["per_page"] == "1"
    assert resolved.commit == SHA
    assert resolved.path.suffix == ".yaml"


def test_openai_no_commit_before_date() -> None:
    routes = {
        "api.github.com/repos/openai/openai-openapi/commits": httpx.Response(200, json=[]),
    }

    with pytest.raises(ToolError, match="no commit"):
        _resolve(_github(routes, []), "openai", "2001-01-01@master")


def test_openai_explicit_sha_must_match_date() -> None:
    routes = {
        f"api.github.com/repos/openai/openai-openapi/commits/{SHA}": httpx.Response(
            200, json={"sha": SHA, "commit": {"committer": {"date": "2026-11-20T10:00:00Z"}}}
        ),
    }

    with pytest.raises(ToolError, match="2026-11-20"):
        _resolve(_github(routes, []), "openai", f"2026-11-24@{SHA}")


def test_openai_version_must_be_a_date() -> None:
    with pytest.raises(ConfigError, match="date"):
        _resolve(_github({}, []), "openai", "2.3.0")


@pytest.mark.parametrize("arg", ["../x", "a/b", "v@..", "", "v@../x", "v@-x", "@ref"])
def test_version_arg_rejects_traversal(arg: str) -> None:
    with pytest.raises(ConfigError):
        parse_version_arg(arg)


def test_version_arg_parses() -> None:
    assert parse_version_arg("2026-09-30.endive@v2603") == ("2026-09-30.endive", "v2603")
    assert parse_version_arg("2026-03-10") == ("2026-03-10", None)
    assert parse_version_arg("2026-03-10@feature/x") == ("2026-03-10", "feature/x")


def test_unknown_provider() -> None:
    with pytest.raises(ConfigError, match="github, openai, stripe"):
        provider_source("acme")


def test_provider_table() -> None:
    assert set(PROVIDERS) == {"stripe", "github", "openai"}
    assert PROVIDERS["stripe"].spec_home == "https://github.com/stripe/openapi"
    assert PROVIDERS["github"].versioning_header == "X-GitHub-Api-Version"
    assert PROVIDERS["openai"].versioning_scheme == "none"


def test_stripe_changelog_codename() -> None:
    stripe = provider_source("stripe")

    assert changelog_urls_for(stripe, "2026-09-30.endive") == [
        "https://docs.stripe.com/changelog/endive"
    ]
    assert changelog_urls_for(stripe, "2026-09-30") == []
    assert changelog_urls_for(provider_source("github"), "2026-03-10") == [
        "https://docs.github.com/en/rest/about-the-rest-api/breaking-changes"
    ]


def test_html_to_text_drops_scripts_and_caps() -> None:
    html = (
        "<html><head><style>p{}</style><script>alert('x')</script></head><body>"
        "<nav>Menu</nav><h1>Changes</h1><p>Removed   <code>source</code>.</p>"
        "<ul><li>One</li><li>Two</li></ul><svg><text>icon</text></svg></body></html>"
    )

    text = html_to_text(html)

    assert text == "Changes\nRemoved source.\nOne\nTwo"
    assert html_to_text("<p>" + "a" * 100 + "</p>", limit=10) == "a" * 10


def test_changelog_cached(cache: Path) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="<p>Hello</p>")

    fetcher = Fetcher(extra_hosts={"docs.stripe.com"}, transport=httpx.MockTransport(handle))
    url = "https://docs.stripe.com/changelog/endive"

    first = asyncio.run(
        fetch_changelog(fetcher, url, provider="stripe", version="2026-09-30.endive")
    )
    second = asyncio.run(
        fetch_changelog(fetcher, url, provider="stripe", version="2026-09-30.endive")
    )
    third = asyncio.run(
        fetch_changelog(fetcher, url, provider="stripe", version="2026-09-30.endive", refresh=True)
    )

    assert first == second == third == "Hello"
    assert len(seen) == 2
    assert list((cache / "changelogs" / "stripe" / "2026-09-30.endive").glob("*.txt"))
