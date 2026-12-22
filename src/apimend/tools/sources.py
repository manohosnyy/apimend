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
import re
import tempfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Literal, cast

import httpx
import yaml

from apimend.errors import ConfigError, ToolError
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


_PROVIDER_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _check_cache_key(provider: str, version: str) -> None:
    if not _PROVIDER_ID.match(provider):
        raise ConfigError(f"invalid provider id {provider!r}")
    check_version(version)


def spec_cache_path(provider: str, version: str, sha256: str, url: str) -> Path:
    """Where a spec is cached. Every part is validated, so a manifest's version can't
    point the cache outside `cache_root()`."""
    _check_cache_key(provider, version)
    if not _SHA256.match(sha256):
        raise ConfigError(f"invalid sha256 {sha256!r}")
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


# --- providers and versions --------------------------------------------------------

VersionCheck = Literal["info_version", "file_exists", "commit_date"]
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"


@dataclass(frozen=True)
class ProviderSource:
    """Where a provider publishes its OpenAPI spec and changelog (design §5)."""

    id: str
    name: str
    repo: str
    spec_path: str  # may contain {version}
    version_check: VersionCheck
    versioning_scheme: Literal["path", "header", "query", "none"]
    versioning_header: str | None
    changelog_urls: tuple[str, ...]  # may contain {codename}
    changelog_hosts: frozenset[str]
    # `versioning.default_version` and `hosts` of its manifests (manifest spec §5)
    default_version: str | None = None
    api_hosts: tuple[str, ...] = ()

    @property
    def spec_home(self) -> str:
        return f"https://github.com/{self.repo}"


PROVIDERS: Mapping[str, ProviderSource] = MappingProxyType(
    {
        "stripe": ProviderSource(
            id="stripe",
            name="Stripe",
            repo="stripe/openapi",
            spec_path="openapi/spec3.json",
            version_check="info_version",
            versioning_scheme="header",
            versioning_header="Stripe-Version",
            changelog_urls=("https://docs.stripe.com/changelog/{codename}",),
            changelog_hosts=frozenset({"docs.stripe.com"}),
        ),
        "github": ProviderSource(
            id="github",
            name="GitHub",
            repo="github/rest-api-description",
            spec_path="descriptions/api.github.com/api.github.com.{version}.json",
            version_check="file_exists",
            versioning_scheme="header",
            versioning_header="X-GitHub-Api-Version",
            changelog_urls=("https://docs.github.com/en/rest/about-the-rest-api/breaking-changes",),
            changelog_hosts=frozenset({"docs.github.com"}),
            default_version="2022-11-28",
            api_hosts=("api.github.com",),
        ),
        "openai": ProviderSource(
            id="openai",
            name="OpenAI",
            repo="openai/openai-openapi",
            spec_path="openapi.yaml",
            version_check="commit_date",
            versioning_scheme="none",
            versioning_header=None,
            changelog_urls=("https://developers.openai.com/api/docs/changelog",),
            changelog_hosts=frozenset({"developers.openai.com"}),
        ),
    }
)

_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def provider_source(provider: str) -> ProviderSource:
    try:
        return PROVIDERS[provider]
    except KeyError:
        known = ", ".join(sorted(PROVIDERS))
        raise ConfigError(f"unknown provider {provider!r}; known providers: {known}") from None


def check_version(version: str) -> str:
    """A version safe to put in a URL or a file name (no `/`, no leading `.`)."""
    if not _VERSION.match(version):
        raise ConfigError(
            f"invalid version {version!r}: use letters, digits, `.`, `_` and `-` only"
        )
    return version


def parse_version_arg(arg: str) -> tuple[str, str | None]:
    """`<version>[@<git ref>]`, both validated before any URL or path is built."""
    version, sep, ref = arg.partition("@")
    check_version(version)
    if not sep:
        return version, None
    if not _REF.match(ref) or ".." in ref:
        raise ConfigError(f"invalid git ref {ref!r} in {arg!r}")
    return version, ref


@dataclass(frozen=True)
class ResolvedSpec:
    provider: str
    version: str
    commit: str
    url: str
    sha256: str
    path: Path


def _mapping(data: object, what: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ToolError(f"unexpected GitHub API response for {what}")
    return cast(Mapping[str, Any], data)


async def _default_branch(fetcher: Fetcher, repo: str) -> str:
    data = _mapping(await fetcher.get_json(f"{API}/repos/{repo}"), repo)
    branch = data.get("default_branch")
    if not isinstance(branch, str) or not _REF.match(branch):
        raise ToolError(f"cannot read the default branch of {repo}")
    return branch


async def _commit(fetcher: Fetcher, repo: str, ref: str) -> Mapping[str, Any]:
    try:
        data = await fetcher.get_json(f"{API}/repos/{repo}/commits/{ref}")
    except NotFoundError:
        raise ToolError(f"{repo} has no commit, branch or tag {ref!r}") from None
    commit = _mapping(data, f"{repo}@{ref}")
    if not isinstance(commit.get("sha"), str) or not _SHA.match(commit["sha"]):
        raise ToolError(f"unexpected GitHub API response for {repo}@{ref}")
    return commit


async def _commit_on_or_before(fetcher: Fetcher, repo: str, path: str, ref: str, day: str) -> str:
    url = httpx.URL(
        f"{API}/repos/{repo}/commits",
        params={"sha": ref, "path": path, "until": f"{day}T23:59:59Z", "per_page": "1"},
    )
    data = await fetcher.get_json(str(url))
    commits = cast(list[Any], data) if isinstance(data, list) else []
    sha = _mapping(commits[0], repo).get("sha") if commits else None
    if not isinstance(sha, str) or not _SHA.match(sha):
        raise ToolError(f"{repo} has no commit touching {path} on or before {day} on {ref}")
    return sha


def _parse_spec(data: bytes, path: str) -> Mapping[str, Any]:
    try:
        doc: object = yaml.safe_load(data) if path.endswith((".yaml", ".yml")) else json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ToolError(f"cannot parse the spec at {path}: {exc}") from exc
    return _mapping(doc, path)


async def _commit_for(
    fetcher: Fetcher, source: ProviderSource, version: str, ref: str | None, path: str
) -> tuple[str, str]:
    """The commit sha the version's spec is read at, and the ref named in errors."""
    if source.version_check == "commit_date":
        if not _DATE.match(version):
            raise ConfigError(f"{source.name} versions are snapshot dates (YYYY-MM-DD)")
        if ref is not None and _SHA.match(ref):
            commit = await _commit(fetcher, source.repo, ref)
            committer = _mapping(_mapping(commit.get("commit"), ref).get("committer"), ref)
            day = str(committer.get("date", ""))[:10]
            if day != version:
                raise ToolError(f"commit {ref[:12]} is from {day}, not {version}")
            return ref, ref
        ref = ref or await _default_branch(fetcher, source.repo)
        return await _commit_on_or_before(fetcher, source.repo, path, ref, version), ref
    ref = ref or await _default_branch(fetcher, source.repo)
    return str((await _commit(fetcher, source.repo, ref))["sha"]), ref


def _index_path(provider: str, commit: str, path: str) -> Path:
    key = sha256_hex(f"{commit}/{path}".encode())[:16]
    return cache_root() / "specs" / provider / f".{key}.sha256"


async def resolve_spec(
    fetcher: Fetcher, source: ProviderSource, arg: str, *, refresh: bool = False
) -> ResolvedSpec:
    """Resolve `<version>[@ref]` to a commit permalink, check it is that version, and
    cache its bytes. Raises `ToolError` saying which `@ref` to pass when it isn't."""
    version, ref = parse_version_arg(arg)
    path = source.spec_path.format(version=version)
    commit, ref_name = await _commit_for(fetcher, source, version, ref, path)
    url = f"{RAW}/{source.repo}/{commit}/{path}"

    index = _index_path(source.id, commit, path)
    known = None if refresh or not index.is_file() else index.read_text(encoding="utf-8").strip()
    if known and _cached(spec_cache_path(source.id, version, known, url), known):
        return ResolvedSpec(
            source.id, version, commit, url, known, spec_cache_path(source.id, version, known, url)
        )

    try:
        data = await fetcher.get_bytes(url, max_bytes=MAX_SPEC_BYTES)
    except NotFoundError:
        raise ToolError(f"{source.name} has no {path} at {ref_name}") from None
    if source.version_check == "info_version":
        info = _parse_spec(data, path).get("info")
        found = cast(Mapping[str, Any], info).get("version") if isinstance(info, Mapping) else None
        if found != version:
            raise ToolError(
                f"the {source.name} spec at {ref_name} is version {found}, not {version}: "
                f"pass --from/--to {version}@<tag> with the tag or commit of that version"
            )
    sha = sha256_hex(data)
    stored = spec_cache_path(source.id, version, sha, url)
    store(stored, data)
    store(index, sha.encode())
    return ResolvedSpec(source.id, version, commit, url, sha, stored)


# --- changelogs ------------------------------------------------------------------------


def changelog_urls_for(source: ProviderSource, version: str) -> list[str]:
    """Default changelog pages; `{codename}` is the version's part after the first `.`
    (a version without one skips that page)."""
    _, dot, codename = version.partition(".")
    urls: list[str] = []
    for template in source.changelog_urls:
        if "{codename}" in template:
            if not dot or not codename:
                continue
            urls.append(template.format(codename=codename))
        else:
            urls.append(template)
    return urls


_SKIP = frozenset({"script", "style", "nav", "noscript", "svg", "template"})
_BLOCK = frozenset(
    {
        "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
        "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main",
        "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
    }
)  # fmt: skip


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self._current: list[str] = []
        self._skip = 0

    def _break(self) -> None:
        line = " ".join("".join(self._current).split())
        if line:
            self.lines.append(line)
        self._current = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._skip += 1
        elif tag in _BLOCK and not self._skip:
            self._break()

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK and not self._skip:
            self._break()

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._current.append(data)


def html_to_text(html: str, *, limit: int = 60_000) -> str:
    """Readable text of an HTML page: scripts, styles, navigation and SVG dropped, one
    line per block, whitespace collapsed, cut to `limit` characters."""
    parser = _TextParser()
    parser.feed(html)
    parser.close()
    parser._break()  # pyright: ignore[reportPrivateUsage]
    return "\n".join(parser.lines)[:limit]


async def fetch_changelog(
    fetcher: Fetcher, url: str, *, provider: str, version: str, refresh: bool = False
) -> str:
    """A changelog page as text, cached per provider, version and URL."""
    _check_cache_key(provider, version)
    path = cache_root() / "changelogs" / provider / version / f"{sha256_hex(url.encode())[:16]}.txt"
    if not refresh and path.is_file():
        return path.read_text(encoding="utf-8")
    data = await fetcher.get_bytes(url, max_bytes=MAX_PAGE_BYTES)
    text = html_to_text(data.decode("utf-8", errors="replace"))
    store(path, text.encode("utf-8"))
    return text
