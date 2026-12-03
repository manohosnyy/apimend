"""Provider sources: fetch specs and changelog pages, and cache them.

Fetching is https-only to an allowlist of hosts (GitHub's API and raw hosts plus each
provider's changelog hosts); every redirect target is checked again, bodies are
size-capped, and no credential is ever sent. Specs are cached by the sha256 of their
bytes and re-verified on every read, so a released manifest's spec never changes
silently under it (design §5).
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Collection
from pathlib import Path, PurePosixPath

import httpx

from apimend.errors import ToolError
from apimend.log import get_logger

_log = get_logger("apimend.tools.sources")

MAX_SPEC_BYTES = 64 * 2**20
MAX_PAGE_BYTES = 8 * 2**20
FETCH_TIMEOUT = 60.0
MAX_REDIRECTS = 5
GITHUB_HOSTS = frozenset({"api.github.com", "raw.githubusercontent.com"})
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


class NotFoundError(ToolError):
    """The server answered 404."""


def cache_root() -> Path:
    """`$APIMEND_CACHE_DIR`, else `$XDG_CACHE_HOME/apimend`, else `~/.cache/apimend`."""
    if explicit := os.environ.get("APIMEND_CACHE_DIR"):
        return Path(explicit)
    if xdg := os.environ.get("XDG_CACHE_HOME"):
        return Path(xdg) / "apimend"
    return Path.home() / ".cache" / "apimend"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Fetcher:
    """GETs from allowlisted https hosts. Unauthenticated; redirects re-checked."""

    def __init__(
        self,
        *,
        extra_hosts: Collection[str] = (),
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._hosts = GITHUB_HOSTS | frozenset(h.lower() for h in extra_hosts)
        self._transport = transport

    def allows(self, url: str) -> bool:
        parsed = httpx.URL(url)
        return parsed.scheme == "https" and parsed.host.lower() in self._hosts

    def _check(self, url: str, *, redirect: bool = False) -> httpx.URL:
        parsed = httpx.URL(url)
        what = "redirect to" if redirect else "refusing"
        if parsed.scheme != "https":
            raise ToolError(f"{what} {parsed.scheme}://{parsed.host}: only https is fetched")
        if parsed.host.lower() not in self._hosts:
            raise ToolError(f"{what} host {parsed.host}: not on the fetch allowlist")
        return parsed

    async def get_bytes(self, url: str, *, max_bytes: int) -> bytes:
        target = self._check(url)
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=FETCH_TIMEOUT,
            follow_redirects=False,
            headers={"User-Agent": "apimend"},
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                try:
                    async with client.stream("GET", target) as response:
                        if response.status_code in _REDIRECTS:
                            location = response.headers.get("location", "")
                            target = self._check(str(target.join(location)), redirect=True)
                            continue
                        return await self._read(response, target, max_bytes)
                except httpx.HTTPError as exc:
                    raise ToolError(
                        f"GET {target.host}{target.path} failed: {type(exc).__name__}"
                    ) from None
        raise ToolError(f"GET {url}: more than {MAX_REDIRECTS} redirects")

    @staticmethod
    async def _read(response: httpx.Response, target: httpx.URL, max_bytes: int) -> bytes:
        if response.status_code == 404:
            raise NotFoundError(f"GET {target.host}{target.path}: 404 not found")
        if not response.is_success:
            raise ToolError(f"GET {target.host}{target.path}: HTTP {response.status_code}")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise ToolError(
                    f"GET {target.host}{target.path}: response is larger than {max_bytes} bytes"
                )
        _log.info("sources.fetched", host=target.host, path=target.path, bytes=len(body))
        return bytes(body)

    async def get_json(self, url: str) -> object:
        data = await self.get_bytes(url, max_bytes=MAX_PAGE_BYTES)
        try:
            return json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ToolError(f"GET {httpx.URL(url).host}: invalid JSON ({exc})") from exc


def spec_cache_path(provider: str, version: str, sha256: str, url: str) -> Path:
    suffix = PurePosixPath(httpx.URL(url).path).suffix.lower()
    if suffix not in {".json", ".yaml", ".yml"}:
        suffix = ".json"
    return cache_root() / "specs" / provider / f"{version}-{sha256[:12]}{suffix}"


def store(path: Path, data: bytes) -> None:
    """Write atomically: a temp file in the same directory, then `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _cached(path: Path, sha256: str) -> bool:
    try:
        return sha256_hex(path.read_bytes()) == sha256
    except OSError:
        return False


async def fetch_pinned_spec(
    fetcher: Fetcher,
    url: str,
    sha256: str,
    *,
    provider: str,
    version: str,
    refresh: bool = False,
) -> Path:
    """The local path of the spec at `url` whose bytes hash to `sha256`.

    A cache hit with the right hash makes no request; a miss or a mismatch (an edited
    cache file) fetches once. Fetched bytes that don't match the pin are an error and
    are not cached."""
    path = spec_cache_path(provider, version, sha256, url)
    if not refresh and _cached(path, sha256):
        return path
    data = await fetcher.get_bytes(url, max_bytes=MAX_SPEC_BYTES)
    if sha256_hex(data) != sha256:
        raise ToolError(f"spec at {url} does not match its pinned sha256")
    store(path, data)
    return path
