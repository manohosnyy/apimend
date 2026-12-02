"""GitHub: the only code that talks to it. Lists apimend's PRs and issues, opens new
ones, and pushes branches.

The token is sent only as a request header (REST) or through git's environment
config (push), never on a command line, in a log line or in an exception message.
Every PR and issue apimend opens carries the `apimend` label and a hidden
`<!-- apimend:meta {...} -->` block (design doc §9, recovery layer), which is what
dedup reads back. Nothing here merges anything.
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
from pathlib import Path
from types import TracebackType
from typing import Any, Self, cast

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from apimend.errors import ConfigError, GitHubError
from apimend.log import get_logger
from apimend.models import PRMeta, TrackedItem
from apimend.tools import sandbox

_log = get_logger("apimend.tools.github")

LABEL = "apimend"
META_PREFIX = "<!-- apimend:meta "
_META_RE = re.compile(r"<!-- apimend:meta (\{.*?\}) -->", re.DOTALL)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_PAGES = 20
_MAX_MESSAGE = 200
_TIMEOUT = 30.0
_PUSH_TIMEOUT = 120.0


class CreatedItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    url: str


def render_meta(meta: PRMeta) -> str:
    """The hidden metadata block. `<`, `>` and `&` are JSON-escaped, so no value can
    close the HTML comment (`-->`, `--!>`) or inject markup."""
    payload = json.dumps(meta.model_dump(mode="json"), separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f"{META_PREFIX}{payload} -->"


def parse_meta(body: str | None) -> PRMeta | None:
    """The last metadata block in `body`, or None if there is none or it is invalid."""
    for raw in reversed(_META_RE.findall(body or "")):
        try:
            data = json.loads(raw)
            return PRMeta.model_validate(data)
        except (ValueError, ValidationError):
            return None
    return None


def check_repo_name(repo: str) -> str:
    if not _REPO_RE.fullmatch(repo) or ".." in repo:
        raise ConfigError(f"invalid GitHub repository {repo!r}: expected OWNER/NAME")
    return repo


def _scrub(text: str, *secrets: str) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


class GitHubClient:
    """REST client for one repository. Use as `async with GitHubClient(...) as gh:`."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        api_url: str = "https://api.github.com",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._repo = check_repo_name(repo)
        self._token = token
        self._api_url = api_url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=self._api_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "apimend",
            },
            timeout=_TIMEOUT,
            transport=transport,
            follow_redirects=False,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._http.aclose()

    async def _request(
        self, method: str, url: str, *, json_body: dict[str, Any] | None = None
    ) -> httpx.Response:
        path = httpx.URL(url).path
        try:
            response = await self._http.request(method, url, json=json_body)
        except httpx.HTTPError as exc:
            message = _scrub(str(exc), self._token)
            raise GitHubError(f"GitHub {method} {path} failed: {message}") from None
        if response.is_success:
            return response
        try:
            message = str(cast(dict[str, Any], response.json()).get("message", ""))
        except (ValueError, AttributeError):
            message = ""
        message = _scrub(message, self._token)[:_MAX_MESSAGE]
        raise GitHubError(f"GitHub {method} {path} failed ({response.status_code}): {message}")

    async def list_tracked(self) -> list[TrackedItem]:
        """Every PR and issue with the `apimend` label and a valid metadata block, in any
        state. Follows pagination (at most 20 pages), only within the API host."""
        url: str | None = (
            f"/repos/{self._repo}/issues?state=all&labels={LABEL}&per_page=100&sort=created"
            "&direction=asc"
        )
        items: list[TrackedItem] = []
        for _ in range(_MAX_PAGES):
            if url is None:
                break
            response = await self._request("GET", url)
            for raw in cast(list[dict[str, Any]], response.json()):
                item = self._tracked(raw)
                if item is not None:
                    items.append(item)
            url = self._next_page(response)
        else:
            if url is not None:
                _log.warning("github.list_truncated", pages=_MAX_PAGES)
        return items

    def _next_page(self, response: httpx.Response) -> str | None:
        nxt = response.links.get("next", {}).get("url")
        if nxt is None:
            return None
        if not nxt.startswith(self._api_url + "/"):
            # Never send the token to a host the Link header names.
            raise GitHubError("GitHub pagination pointed outside the API host")
        return nxt

    @staticmethod
    def _tracked(raw: dict[str, Any]) -> TrackedItem | None:
        meta = parse_meta(raw.get("body"))
        if meta is None:
            return None
        pull = cast(dict[str, Any] | None, raw.get("pull_request"))
        return TrackedItem(
            number=int(raw["number"]),
            kind="pull_request" if pull is not None else "issue",
            state="open" if raw.get("state") == "open" else "closed",
            merged=bool(pull and pull.get("merged_at")),
            url=str(raw.get("html_url", "")),
            meta=meta,
        )

    async def default_branch(self) -> str:
        response = await self._request("GET", f"/repos/{self._repo}")
        return str(cast(dict[str, Any], response.json())["default_branch"])

    async def open_pull_request(
        self, *, head: str, base: str, title: str, body: str, draft: bool
    ) -> CreatedItem:
        response = await self._request(
            "POST",
            f"/repos/{self._repo}/pulls",
            json_body={"title": title, "body": body, "head": head, "base": base, "draft": draft},
        )
        created = self._created(response)
        await self._request(
            "POST",
            f"/repos/{self._repo}/issues/{created.number}/labels",
            json_body={"labels": [LABEL]},
        )
        _log.info("github.pull_request_opened", number=created.number, draft=draft)
        return created

    async def open_issue(self, *, title: str, body: str) -> CreatedItem:
        response = await self._request(
            "POST",
            f"/repos/{self._repo}/issues",
            json_body={"title": title, "body": body, "labels": [LABEL]},
        )
        created = self._created(response)
        _log.info("github.issue_opened", number=created.number)
        return created

    @staticmethod
    def _created(response: httpx.Response) -> CreatedItem:
        data = cast(dict[str, Any], response.json())
        return CreatedItem(number=int(data["number"]), url=str(data["html_url"]))


# Git runs with no hooks and none of the user's global or system config: the repo's
# tests ran as this same user and could have planted a hook, a credential helper or a
# proxy in any of them, and git would hand the token to it.
_ISOLATED_GIT = ("-c", "core.hooksPath=/dev/null")
_ISOLATED_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
_REJECTED = ("stale info", "already exists", "rejected", "fetch first")


def _token_env(server: str, token: str) -> tuple[dict[str, str], str]:
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    key = f"http.{server}/.extraheader"
    env = {
        **_ISOLATED_ENV,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": key,
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": key,
        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {encoded}",
    }
    return env, encoded


async def push_branch(
    git_root: Path,
    *,
    repo: str,
    branch: str,
    token: str,
    server_url: str = "https://github.com",
) -> None:
    """Create `branch` on GitHub from the local branch of that name.

    The branch is first copied, without the token, into a fresh staging bare repo; the
    authenticated push runs from there, so the consumer repo's `.git` (hooks, config,
    `insteadOf` rewrites) never sees the token. The token goes through git's
    environment config, not argv: the first entry clears any `extraheader` a checkout
    persisted (two Authorization headers are rejected), the second sets ours.

    Create-only: `--force-with-lease=<ref>:` (an empty expected value) makes the push
    fail if the remote branch already exists, even when it would fast-forward, so a
    branch someone else owns is never moved.
    """
    check_repo_name(repo)
    server = server_url.rstrip("/")
    ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="apimend-push-") as tmp:
        staging = Path(tmp) / "staging.git"
        await sandbox.run_git(
            [*_ISOLATED_GIT, "init", "--quiet", "--bare", str(staging)], cwd=Path(tmp)
        )
        # actions/checkout clones with depth 1: let the staging repo take a shallow history.
        # GitHub already has the commits below the shallow boundary.
        await sandbox.run_git(
            [*_ISOLATED_GIT, "config", "receive.shallowUpdate", "true"], cwd=staging
        )
        await sandbox.run_git(
            [*_ISOLATED_GIT, "push", "--quiet", "--no-verify", str(staging), f"{ref}:{ref}"],
            cwd=git_root,
        )
        env, encoded = _token_env(server, token)
        result = await sandbox.run_command(
            [
                "git",
                *_ISOLATED_GIT,
                "push",
                "--no-verify",
                f"--force-with-lease={ref}:",
                f"{server}/{repo}.git",
                f"{ref}:{ref}",
            ],
            cwd=staging,
            timeout=_PUSH_TIMEOUT,
            env=env,
        )
    if result.returncode != 0:
        detail = _scrub(result.stderr.strip(), token, encoded)[-_MAX_MESSAGE * 2 :]
        if any(marker in detail for marker in _REJECTED):
            raise GitHubError(
                f"push of {branch} failed: {branch} already exists on {repo}; delete it "
                "(or merge or close its pull request) so apimend can open a new one"
            )
        raise GitHubError(f"push of {branch} failed: {detail}")
    _log.info("github.branch_pushed", branch=branch)


async def delete_branch(
    *, repo: str, branch: str, sha: str, token: str, server_url: str = "https://github.com"
) -> None:
    """Delete `branch` on GitHub, but only if it still points at `sha` (the commit
    apimend pushed): undoes a push whose pull request could not be opened."""
    check_repo_name(repo)
    server = server_url.rstrip("/")
    ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="apimend-push-") as tmp:
        staging = Path(tmp) / "staging.git"
        await sandbox.run_git(
            [*_ISOLATED_GIT, "init", "--quiet", "--bare", str(staging)], cwd=Path(tmp)
        )
        env, encoded = _token_env(server, token)
        result = await sandbox.run_command(
            [
                "git",
                *_ISOLATED_GIT,
                "push",
                "--no-verify",
                f"--force-with-lease={ref}:{sha}",
                f"{server}/{repo}.git",
                f":{ref}",
            ],
            cwd=staging,
            timeout=_PUSH_TIMEOUT,
            env=env,
        )
    if result.returncode != 0:
        detail = _scrub(result.stderr.strip(), token, encoded)[-_MAX_MESSAGE * 2 :]
        raise GitHubError(f"could not delete {branch} after a failed pull request: {detail}")
    _log.info("github.branch_deleted", branch=branch)
