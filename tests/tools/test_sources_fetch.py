from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from apimend.errors import ApimendError, ToolError
from apimend.tools.sources import (
    Fetcher,
    NotFoundError,
    cache_root,
    fetch_pinned_spec,
    sha256_hex,
    spec_cache_path,
)

RAW = "https://raw.githubusercontent.com/o/r/" + "a" * 40 + "/spec.json"
BODY = b'{"openapi": "3.0.3", "paths": {}}'


@pytest.fixture(autouse=True)
def cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cache"
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(root))
    return root


class Server:
    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        return httpx.MockTransport(handle)


def _fetcher(server: Server, **kwargs: object) -> Fetcher:
    return Fetcher(transport=server.transport(), **kwargs)  # type: ignore[arg-type]


def _get(fetcher: Fetcher, url: str, max_bytes: int = 1_000_000) -> bytes:
    return asyncio.run(fetcher.get_bytes(url, max_bytes=max_bytes))


def test_rejects_http() -> None:
    server = Server(lambda r: httpx.Response(200, content=BODY))

    with pytest.raises(ToolError, match="https"):
        _get(_fetcher(server), "http://raw.githubusercontent.com/x")
    assert server.requests == []


def test_rejects_unlisted_host() -> None:
    server = Server(lambda r: httpx.Response(200, content=BODY))

    with pytest.raises(ToolError, match=r"evil\.example"):
        _get(_fetcher(server), "https://evil.example/spec.json")
    assert server.requests == []


def test_extra_hosts_are_allowed() -> None:
    server = Server(lambda r: httpx.Response(200, content=b"ok"))

    assert (
        _get(_fetcher(server, extra_hosts={"docs.stripe.com"}), "https://docs.stripe.com/x")
        == b"ok"
    )


def _redirect(location: str) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, content=BODY)

    return handle


@pytest.mark.parametrize(
    "location", ["https://evil.example/spec.json", "http://raw.githubusercontent.com/x"]
)
def test_redirect_off_allowlist_refused(location: str, cache: Path) -> None:
    server = Server(_redirect(location))

    with pytest.raises(ToolError, match="redirect"):
        _get(_fetcher(server), "https://api.github.com/x")
    assert [r.url.host for r in server.requests] == ["api.github.com"]
    assert not cache.exists() or not any(cache.rglob("*.json"))


def test_redirect_within_allowlist_followed() -> None:
    server = Server(_redirect(RAW))

    assert _get(_fetcher(server), "https://api.github.com/x") == BODY
    assert [r.url.host for r in server.requests] == ["api.github.com", "raw.githubusercontent.com"]


def test_too_many_redirects() -> None:
    server = Server(lambda r: httpx.Response(302, headers={"location": "https://api.github.com/x"}))

    with pytest.raises(ToolError, match="redirects"):
        _get(_fetcher(server), "https://api.github.com/x")
    assert len(server.requests) == 6


def test_no_auth_header_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
    server = Server(lambda r: httpx.Response(200, content=BODY))

    _get(_fetcher(server), RAW)
    assert "authorization" not in server.requests[0].headers


def test_size_cap(cache: Path) -> None:
    server = Server(lambda r: httpx.Response(200, content=b"x" * 11))

    with pytest.raises(ToolError, match="10 bytes"):
        _get(_fetcher(server), RAW, max_bytes=10)
    assert not cache.exists() or not any(cache.rglob("*.*"))


def test_404_is_not_found_error() -> None:
    server = Server(lambda r: httpx.Response(404, text="secret body"))

    with pytest.raises(NotFoundError) as info:
        _get(_fetcher(server), RAW)
    assert "secret body" not in str(info.value)


def test_server_error_names_host_and_status() -> None:
    server = Server(lambda r: httpx.Response(500, text="secret body"))

    with pytest.raises(ToolError, match=r"raw\.githubusercontent\.com.*500") as info:
        _get(_fetcher(server), RAW)
    assert "secret body" not in str(info.value)


def test_get_json() -> None:
    server = Server(lambda r: httpx.Response(200, json={"a": 1}))

    assert asyncio.run(_fetcher(server).get_json("https://api.github.com/repos/o/r")) == {"a": 1}


def test_cache_root_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "x"))
    assert cache_root() == tmp_path / "a"
    monkeypatch.delenv("APIMEND_CACHE_DIR")
    assert cache_root() == tmp_path / "x" / "apimend"
    monkeypatch.delenv("XDG_CACHE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert cache_root() == tmp_path / "home" / ".cache" / "apimend"


def test_spec_cache_path(cache: Path) -> None:
    sha = sha256_hex(BODY)

    assert spec_cache_path("stripe", "2026-09-30.endive", sha, RAW) == (
        cache / "specs" / "stripe" / f"2026-09-30.endive-{sha[:12]}.json"
    )
    assert spec_cache_path("openai", "2026-11-24", sha, "https://x/openapi.yaml").suffix == ".yaml"


def _pinned(server: Server, sha: str, **kwargs: bool) -> Path:
    return asyncio.run(
        fetch_pinned_spec(
            Fetcher(transport=server.transport()), RAW, sha, provider="p", version="v1", **kwargs
        )
    )


def test_pinned_spec_cached_then_reused() -> None:
    server = Server(lambda r: httpx.Response(200, content=BODY))
    sha = hashlib.sha256(BODY).hexdigest()

    first = _pinned(server, sha)
    second = _pinned(server, sha)

    assert first == second
    assert first.read_bytes() == BODY
    assert len(server.requests) == 1


def test_refresh_refetches() -> None:
    server = Server(lambda r: httpx.Response(200, content=BODY))
    sha = sha256_hex(BODY)

    _pinned(server, sha)
    _pinned(server, sha, refresh=True)

    assert len(server.requests) == 2


def test_tampered_cache_is_refetched() -> None:
    server = Server(lambda r: httpx.Response(200, content=BODY))
    sha = sha256_hex(BODY)
    path = _pinned(server, sha)
    path.write_bytes(b"tampered")

    again = _pinned(server, sha)

    assert again.read_bytes() == BODY
    assert len(server.requests) == 2


def test_upstream_mismatch_is_an_error() -> None:
    server = Server(lambda r: httpx.Response(200, content=b"changed upstream"))

    with pytest.raises(ToolError, match="does not match its pinned sha256"):
        _pinned(server, sha256_hex(BODY))
    assert not spec_cache_path("p", "v1", sha256_hex(BODY), RAW).exists()


@pytest.mark.parametrize(
    ("provider", "version", "sha"),
    [
        ("p", "../../etc", "a" * 64),
        ("p", "..", "a" * 64),
        ("../p", "v1", "a" * 64),
        ("p", "v1", "../" + "a" * 61),
    ],
)
def test_spec_cache_path_rejects_traversal(provider: str, version: str, sha: str) -> None:
    with pytest.raises(ApimendError):
        spec_cache_path(provider, version, sha, RAW)
