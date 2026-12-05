"""GitHub: the only code that talks to it. Lists apimend's PRs and issues, opens new
ones, and pushes branches.

The token is sent only as a request header (REST) or through git's environment
config (push), never on a command line, in a log line or in an exception message.
Every PR and issue apimend opens carries the `apimend` label and a hidden
`<!-- apimend:meta {...} -->` block (design doc §9, recovery layer), which is what
dedup reads back. Repo memory lives on an orphan branch written through the Git Data
API; a ref only moves by fast-forward, which is the memory store's compare-and-swap.
Nothing here merges anything.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import tempfile
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from apimend.errors import ConfigError, GitHubContentError, GitHubError, MemoryConflictError
from apimend.log import get_logger
from apimend.models import PRMeta, ReviewComment, TrackedItem
from apimend.tools import sandbox

_log = get_logger("apimend.tools.github")

LABEL = "apimend"
META_PREFIX = "<!-- apimend:meta "
REPLY_MARKER = "<!-- apimend:reply -->"
# Only people with write access to the repo teach apimend: on a public repo anyone can
# comment on a closed PR, and those comments become learned team rules.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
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


def replace_meta(body: str, meta: PRMeta) -> str:
    """`body` with its last metadata block replaced by `meta`'s, every other byte kept
    (a human may have edited the text around it). With no block, one is appended after
    a blank line."""
    block = render_meta(meta)
    matches = list(_META_RE.finditer(body))
    if matches:
        last = matches[-1]
        return body[: last.start()] + block + body[last.end() :]
    if not body:
        return block
    separator = "" if body.endswith("\n\n") else "\n" if body.endswith("\n") else "\n\n"
    return body + separator + block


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
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        ok_statuses: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        """Send one request. A non-2xx status raises `GitHubError`, unless it is listed
        in `ok_statuses`: then the response is returned for the caller to read."""
        path = httpx.URL(url).path
        try:
            response = await self._http.request(method, url, json=json_body)
        except httpx.HTTPError as exc:
            message = _scrub(str(exc), self._token)
            raise GitHubError(f"GitHub {method} {path} failed: {message}") from None
        if response.is_success or response.status_code in ok_statuses:
            return response
        message = self._error_message(response)
        raise GitHubError(f"GitHub {method} {path} failed ({response.status_code}): {message}")

    def _error_message(self, response: httpx.Response) -> str:
        try:
            message = str(cast(dict[str, Any], response.json()).get("message", ""))
        except (ValueError, AttributeError):
            message = ""
        return _scrub(message, self._token)[:_MAX_MESSAGE]

    async def _get_all(self, url: str) -> list[dict[str, Any]]:
        """Every element of a paginated list. Follows pagination (at most 20 pages),
        only within the API host."""
        next_url: str | None = url
        out: list[dict[str, Any]] = []
        for _ in range(_MAX_PAGES):
            if next_url is None:
                break
            response = await self._request("GET", next_url)
            out.extend(cast(list[dict[str, Any]], response.json()))
            next_url = self._next_page(response)
        else:
            if next_url is not None:
                _log.warning("github.list_truncated", pages=_MAX_PAGES)
        return out

    async def list_tracked(self) -> list[TrackedItem]:
        """Every PR and issue with the `apimend` label and a valid metadata block, in any
        state."""
        raws = await self._get_all(
            f"/repos/{self._repo}/issues?state=all&labels={LABEL}&per_page=100&sort=created"
            "&direction=asc"
        )
        return [item for item in map(self._tracked, raws) if item is not None]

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
            body=str(raw.get("body") or ""),
            closed_at=cast(str | None, raw.get("closed_at")),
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

    async def update_meta(self, number: int, body: str, meta: PRMeta) -> None:
        """Rewrite the metadata block of PR/issue `number`, whose current body is `body`;
        the human text around the block is kept byte-for-byte.

        The issues API has no If-Match: a human edit made between reading `body` and
        this PATCH is overwritten."""
        await self._request(
            "PATCH",
            f"/repos/{self._repo}/issues/{number}",
            json_body={"body": replace_meta(body, meta)},
        )
        _log.info("github.meta_updated", number=number)

    async def list_pr_comments(self, number: int) -> list[ReviewComment]:
        """The human comments on PR `number`: conversation comments, review bodies and
        inline review comments, oldest first (creation time, then id). Only people with
        write access count (`TRUSTED_ASSOCIATIONS`); bots and apimend's own replies are
        left out."""
        base = f"/repos/{self._repo}"
        sources: list[tuple[Literal["comment", "review", "inline"], str]] = [
            ("comment", f"{base}/issues/{number}/comments?per_page=100"),
            ("review", f"{base}/pulls/{number}/reviews?per_page=100"),
            ("inline", f"{base}/pulls/{number}/comments?per_page=100"),
        ]
        dated: list[tuple[str, int, ReviewComment]] = []
        for kind, url in sources:
            for raw in await self._get_all(url):
                comment = self._comment(raw, kind)
                if comment is not None:
                    when = raw.get("submitted_at" if kind == "review" else "created_at")
                    dated.append((str(when or ""), comment.id, comment))
        return [comment for _, _, comment in sorted(dated, key=lambda d: (d[0], d[1]))]

    @staticmethod
    def _comment(
        raw: dict[str, Any], kind: Literal["comment", "review", "inline"]
    ) -> ReviewComment | None:
        user = cast(dict[str, Any], raw.get("user") or {})
        body = str(raw.get("body") or "")
        association = str(raw.get("author_association") or "NONE")
        if (
            user.get("type") == "Bot"
            or association not in TRUSTED_ASSOCIATIONS
            or not body.strip()
            or REPLY_MARKER in body
        ):
            return None
        line = raw.get("line") if kind == "inline" else None
        return ReviewComment(
            id=int(raw["id"]),
            author=str(user.get("login") or "ghost"),
            association=association,
            kind=kind,
            body=body,
            path=str(raw["path"]) if kind == "inline" and raw.get("path") else None,
            line=int(line) if line is not None else None,
        )

    # --- Git Data API: the repo-memory branch -----------------------------------

    async def get_ref(self, branch: str) -> str | None:
        """The commit sha `branch` points at, or None if it does not exist."""
        response = await self._request(
            "GET",
            f"/repos/{self._repo}/git/ref/heads/{quote(branch, safe='/')}",
            ok_statuses=frozenset({404}),
        )
        if response.status_code == 404:
            return None
        data = cast(dict[str, Any], response.json())
        return str(cast(dict[str, Any], data["object"])["sha"])

    async def read_file(self, path: str, ref: str) -> str | None:
        """The text of `path` at commit `ref`, or None if there is no such file. Bytes
        that are not UTF-8 are replaced, so a corrupt file reads as invalid text. An answer
        that is not a readable file is a `GitHubContentError`."""
        response = await self._request(
            "GET",
            f"/repos/{self._repo}/contents/{quote(path, safe='/')}?ref={quote(ref, safe='')}",
            ok_statuses=frozenset({404}),
        )
        if response.status_code == 404:
            return None
        try:
            data: object = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise GitHubContentError(f"GitHub returned {path} as something other than a file")
        file = cast(dict[str, Any], data)
        if file.get("encoding") != "base64":
            raise GitHubContentError(f"GitHub returned {path} without base64 content")
        try:
            raw = base64.b64decode(str(file.get("content", "")))
        except binascii.Error:
            raise GitHubContentError(
                f"GitHub returned {path} with malformed base64 content"
            ) from None
        return raw.decode("utf-8", errors="replace")

    async def commit_file(
        self, *, path: str, content: str, message: str, parent: str | None
    ) -> str:
        """A new commit whose tree holds only `path` with `content`, on top of `parent`
        (or a root commit when None). Moves no ref; returns the commit sha."""
        tree = await self._request(
            "POST",
            f"/repos/{self._repo}/git/trees",
            json_body={
                "tree": [{"path": path, "mode": "100644", "type": "blob", "content": content}]
            },
        )
        tree_sha = str(cast(dict[str, Any], tree.json())["sha"])
        commit = await self._request(
            "POST",
            f"/repos/{self._repo}/git/commits",
            json_body={
                "message": message,
                "tree": tree_sha,
                "parents": [parent] if parent is not None else [],
            },
        )
        return str(cast(dict[str, Any], commit.json())["sha"])

    async def create_ref(self, branch: str, sha: str) -> None:
        """Create `branch` at `sha`; `MemoryConflictError` if it already exists."""
        response = await self._request(
            "POST",
            f"/repos/{self._repo}/git/refs",
            json_body={"ref": f"refs/heads/{branch}", "sha": sha},
            ok_statuses=frozenset({422}),
        )
        if response.status_code == 422:
            raise MemoryConflictError(f"{branch} was not created: {self._error_message(response)}")
        _log.info("github.ref_created", branch=branch)

    async def update_ref(self, branch: str, sha: str) -> None:
        """Move `branch` to `sha`, only as a fast-forward (`force: false`); if the branch
        moved since `sha`'s parent was read, `MemoryConflictError`."""
        response = await self._request(
            "PATCH",
            f"/repos/{self._repo}/git/refs/heads/{quote(branch, safe='/')}",
            json_body={"sha": sha, "force": False},
            ok_statuses=frozenset({422}),
        )
        if response.status_code == 422:
            raise MemoryConflictError(f"{branch} was not updated: {self._error_message(response)}")
        _log.info("github.ref_updated", branch=branch)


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
