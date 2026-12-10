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
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from apimend.errors import (
    BranchMovedError,
    ConfigError,
    GitHubContentError,
    GitHubError,
    MemoryConflictError,
)
from apimend.log import get_logger
from apimend.models import (
    DigestIssue,
    DigestState,
    PRMeta,
    ReplyMeta,
    RespondEvent,
    ReviewComment,
    TrackedItem,
)
from apimend.tools import sandbox

_log = get_logger("apimend.tools.github")

LABEL = "apimend"
META_PREFIX = "<!-- apimend:meta "
DIGEST_PREFIX = "<!-- apimend:digest "
DIGEST_TITLE = "API opportunities (apimend)"
REPLY_PREFIX = "<!-- apimend:reply"
REPLY_MARKER = f"{REPLY_PREFIX} -->"
# A reply answers at most this many comment ids, so its marker always parses back whole.
MAX_REPLY_ANSWERED = 100
_MAX_REPLY_RUN_ID = 64
_MAX_REPLY_JSON = 4096
# An apimend PR's meta block lists every change id it delivers: room for a few hundred.
_MAX_META_JSON = 60_000
# A cheap pre-filter on a comment's author: on a public repo anyone can comment. These
# associations do not imply write access (a MEMBER or COLLABORATOR can be read-only);
# `GitHubClient.has_write_access` is the real check wherever a comment starts work.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
# `permission` in the collaborator-permission answer: GitHub reports maintain as write,
# triage as read, and a custom role as its base role.
_WRITE_PERMISSIONS = frozenset({"admin", "write"})
_META_RE = re.compile(r"<!-- apimend:meta (\{.*?\}) -->", re.DOTALL)
_DIGEST_RE = re.compile(r"<!-- apimend:digest (\{.*?\}) -->", re.DOTALL)
# A valid digest block fits the 60,000-char body rule; this only stops abuse.
_MAX_DIGEST_JSON = 120_000
_REPLY_RE = re.compile(r"<!-- apimend:reply(?: (\{[^<>]*\}))? -->")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_PAGES = 20
_MAX_MESSAGE = 200
_TIMEOUT = 30.0
# Staging transfers (copy in, authenticated fetch or push, copy back) can carry a
# repository's full history.
TRANSFER_TIMEOUT = 600.0


class PullInfo(BaseModel):
    """The parts of a pull request `respond` needs. `head_repo` is "" when the head
    fork was deleted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    number: int
    state: str
    head_ref: str
    head_sha: str
    head_repo: str
    base_ref: str
    base_repo: str
    labels: list[str]
    body: str
    author: str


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
        if len(raw) > _MAX_META_JSON:
            return None
        try:
            data = json.loads(raw)
            return PRMeta.model_validate(data)
        except (ValueError, ValidationError, RecursionError):
            return None
    return None


def render_digest_meta(state: DigestState) -> str:
    """The digest issue's hidden block, escaped like the meta block."""
    payload = json.dumps(state.model_dump(mode="json"), separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f"{DIGEST_PREFIX}{payload} -->"


def parse_digest_meta(body: str | None) -> DigestState | None:
    """The last digest block in `body`, or None if there is none or it is invalid. The
    body is untrusted; never raises."""
    for raw in reversed(_DIGEST_RE.findall(body or "")):
        if len(raw) > _MAX_DIGEST_JSON:
            return None
        try:
            return DigestState.model_validate(json.loads(raw))
        except (ValueError, ValidationError, RecursionError):
            return None
    return None


def render_reply_meta(meta: ReplyMeta) -> str:
    """The marker on the last line of every apimend reply, escaped like the meta block.
    Refuses a marker `parse_reply_meta` would not read back whole."""
    if len(meta.answered) > MAX_REPLY_ANSWERED or len(meta.run_id) > _MAX_REPLY_RUN_ID:
        raise ValueError("reply marker exceeds the size parse_reply_meta reads back")
    payload = json.dumps(meta.model_dump(mode="json"), separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f"{REPLY_PREFIX} {payload} -->"


def parse_reply_meta(body: str) -> ReplyMeta | None:
    """The last reply marker in `body`. A bare marker is `ReplyMeta("", [])`. Comment text
    is untrusted: invalid JSON or schema gives None, `answered` is cut to 100 ids and
    `run_id` to 64 chars. Never raises."""
    found = _REPLY_RE.findall(body)
    if not found:
        return None
    raw = found[-1]
    if not raw:
        return ReplyMeta(run_id="", answered=[])
    if len(raw) > _MAX_REPLY_JSON:
        return None
    try:
        meta = ReplyMeta.model_validate(json.loads(raw))
    except (ValueError, ValidationError, RecursionError):
        return None
    return ReplyMeta(
        run_id=meta.run_id[:_MAX_REPLY_RUN_ID], answered=meta.answered[:MAX_REPLY_ANSWERED]
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return cast(Mapping[str, Any], value) if isinstance(value, Mapping) else {}


def parse_event(payload: Mapping[str, Any]) -> RespondEvent | None:
    """The comment that triggered a run, from a GitHub Actions event payload: an
    `issue_comment` on a PR or a `pull_request_review`. Anything else gives None."""
    issue = _mapping(payload.get("issue"))
    review = _mapping(payload.get("review"))
    action = payload.get("action")
    if issue and payload.get("comment") is not None:
        if action != "created" or not issue.get("pull_request"):
            return None
        number, comment = issue.get("number"), _mapping(payload["comment"])
    elif review and action == "submitted":
        number, comment = _mapping(payload.get("pull_request")).get("number"), review
    else:
        return None
    user = _mapping(comment.get("user"))
    comment_id = comment.get("id")
    if not isinstance(number, int) or not isinstance(comment_id, int) or not user:
        return None
    return RespondEvent(
        pr=number,
        author=str(user.get("login") or ""),
        association=str(comment.get("author_association") or "NONE"),
        user_type=str(user.get("type") or ""),
        body=str(comment.get("body") or ""),
        comment_id=comment_id,
    )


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


def scrub_token(text: str, token: str) -> str:
    """`text` without `token`, raw or in the basic-auth form git sends, for messages
    that are logged."""
    if not token:
        return text
    return _scrub(text, token, _basic_auth(token))


def _basic_auth(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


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
        self._write_access: dict[str, bool | None] = {}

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
        return (await self.tracked_and_digest())[0]

    async def tracked_and_digest(self) -> tuple[list[TrackedItem], list[DigestIssue]]:
        """One listing of the `apimend`-labelled items: those with a valid metadata block,
        and the digest issues: issues (not PRs) carrying the digest marker or titled
        exactly `DIGEST_TITLE`, whose `digest` is None if the block is unreadable or gone."""
        raws = await self._get_all(
            f"/repos/{self._repo}/issues?state=all&labels={LABEL}&per_page=100&sort=created"
            "&direction=asc"
        )
        tracked = [item for item in map(self._tracked, raws) if item is not None]
        digests = [issue for issue in map(self._digest_issue, raws) if issue is not None]
        return tracked, digests

    @staticmethod
    def _digest_issue(raw: dict[str, Any]) -> DigestIssue | None:
        if "pull_request" in raw:
            return None
        body = str(raw.get("body") or "")
        title = str(raw.get("title") or "")
        # A person may delete the block: the title still names the digest issue.
        if DIGEST_PREFIX not in body and title != DIGEST_TITLE:
            return None
        return DigestIssue(
            number=int(raw["number"]),
            state="open" if raw.get("state") == "open" else "closed",
            url=str(raw.get("html_url", "")),
            body=body,
            digest=parse_digest_meta(body),
            title=title,
        )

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

    async def update_issue_body(self, number: int, body: str) -> None:
        """Replace the body of issue `number`. Like `update_meta`, a human edit made
        since `body` was read is overwritten."""
        await self._request(
            "PATCH", f"/repos/{self._repo}/issues/{number}", json_body={"body": body}
        )
        _log.info("github.issue_body_updated", number=number)

    async def _fetch_comments(
        self, number: int
    ) -> list[tuple[Literal["comment", "review", "inline"], dict[str, Any]]]:
        """Every raw conversation comment, review and inline comment on PR `number`,
        oldest first (creation time, then id)."""
        base = f"/repos/{self._repo}"
        sources: list[tuple[Literal["comment", "review", "inline"], str]] = [
            ("comment", f"{base}/issues/{number}/comments?per_page=100"),
            ("review", f"{base}/pulls/{number}/reviews?per_page=100"),
            ("inline", f"{base}/pulls/{number}/comments?per_page=100"),
        ]
        dated: list[tuple[str, int, Literal["comment", "review", "inline"], dict[str, Any]]] = []
        for kind, url in sources:
            for raw in await self._get_all(url):
                when = raw.get("submitted_at" if kind == "review" else "created_at")
                dated.append((str(when or ""), int(raw["id"]), kind, raw))
        dated.sort(key=lambda d: (d[0], d[1]))
        return [(kind, raw) for _, _, kind, raw in dated]

    async def list_pr_comments(self, number: int) -> list[ReviewComment]:
        """The human comments on PR `number`: conversation comments, review bodies and
        inline review comments, oldest first (creation time, then id). Only trusted
        associations count (`TRUSTED_ASSOCIATIONS`, not proof of write access); bots and
        apimend's own replies are left out."""
        found = (self._comment(raw, kind) for kind, raw in await self._fetch_comments(number))
        return [comment for comment in found if comment is not None]

    async def unanswered_comments(self, number: int, *, replier: str) -> list[ReviewComment]:
        """The trusted human comments on PR `number` that no apimend reply answers, oldest
        first. A reply is a comment with the reply marker whose author is `replier` (the
        PR's author); its `answered` ids join the answered set. A marker in anyone else's
        comment answers nothing, and that comment is excluded itself."""
        fetched = await self._fetch_comments(number)
        answered: set[int] = set()
        for _, raw in fetched:
            login = _mapping(raw.get("user")).get("login")
            body = str(raw.get("body") or "")
            if replier and login == replier and REPLY_PREFIX in body:
                meta = parse_reply_meta(body)
                if meta is not None:
                    answered.update(meta.answered)
        found = (self._comment(raw, kind) for kind, raw in fetched)
        return [c for c in found if c is not None and c.id not in answered]

    async def get_pull(self, number: int) -> PullInfo:
        """Head, base, labels and author of pull request `number`."""
        response = await self._request("GET", f"/repos/{self._repo}/pulls/{number}")
        raw = _mapping(response.json())
        head, base = _mapping(raw.get("head")), _mapping(raw.get("base"))
        return PullInfo(
            number=int(raw["number"]),
            state=str(raw.get("state") or ""),
            head_ref=str(head.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            head_repo=str(_mapping(head.get("repo")).get("full_name") or ""),
            base_ref=str(base.get("ref") or ""),
            base_repo=str(_mapping(base.get("repo")).get("full_name") or ""),
            labels=[
                str(_mapping(label).get("name") or "")
                for label in cast(list[Any], raw.get("labels") or [])
            ],
            body=str(raw.get("body") or ""),
            author=str(_mapping(raw.get("user")).get("login") or ""),
        )

    async def has_write_access(self, login: str) -> bool:
        """Whether `login` has write, maintain or admin access to the repository (the
        `permission` field of `GET /collaborators/{login}/permission`). Fails closed: an
        empty login, `ghost`, any GitHub error (a token without metadata read gets 403 or
        404) or a malformed answer is False, with a warning. Asked once per login."""
        return await self.write_access(login) is True

    async def write_access(self, login: str) -> bool | None:
        """`has_write_access`, but None when GitHub could not tell: any GitHub error or a
        malformed answer (with a warning). An empty login or `ghost` is False. Asked once
        per login."""
        if login not in self._write_access:
            self._write_access[login] = await self._read_write_access(login)
        return self._write_access[login]

    async def _read_write_access(self, login: str) -> bool | None:
        if not login or login == "ghost":
            _log.warning("github.permission_unknown", login=login, reason="no usable login")
            return False
        try:
            response = await self._request(
                "GET", f"/repos/{self._repo}/collaborators/{quote(login, safe='')}/permission"
            )
            permission = _mapping(response.json()).get("permission")
        except (GitHubError, ValueError) as exc:
            # GitHubError messages are already scrubbed of the token.
            message = str(exc) if isinstance(exc, GitHubError) else "invalid JSON"
            _log.warning("github.permission_unknown", login=login, reason=message)
            return None
        if not isinstance(permission, str):
            _log.warning("github.permission_unknown", login=login, reason="malformed answer")
            return None
        return permission in _WRITE_PERMISSIONS

    async def post_reply(self, number: int, body: str, meta: ReplyMeta) -> int:
        """Comment on PR `number`; the reply marker is the last line. Returns the id."""
        response = await self._request(
            "POST",
            f"/repos/{self._repo}/issues/{number}/comments",
            json_body={"body": f"{body.rstrip()}\n\n{render_reply_meta(meta)}"},
        )
        return int(_mapping(response.json())["id"])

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
            or REPLY_PREFIX in body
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
            created_at=str(raw.get("submitted_at" if kind == "review" else "created_at") or ""),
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


# Git runs with no hooks (see `sandbox.GIT_ISOLATION`) and none of the user's global or
# system config: the repo's tests ran as this same user and could have planted a hook, a
# credential helper or a proxy in any of them, and git would hand the token to it.
_ISOLATED_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
_REJECTED = ("stale info", "already exists", "rejected", "fetch first")
# A lease push refused because the branch is not where apimend read it. Narrower than
# `_REJECTED`: a "remote rejected" (protected branch, hook) is not a moved branch.
_MOVED = ("(stale info)", "(fetch first)", "(non-fast-forward)")
# git's messages are matched below, so they must not be translated.
_C_LOCALE = {"LC_ALL": "C"}
_FETCH_NS = "refs/apimend/fetch/"
_MISSING_REF_RE = re.compile(r"couldn't find remote ref (\S+)")
_SHA1_HEX_RE = re.compile(r"[0-9a-f]{40}")
_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # SHA-1 or SHA-256
# Deliberately narrower than git's ref-name rules: plain names only, so a branch can
# never be read as an option (`-x`), a refspec (`+a`, `a:b`) or a revision (`a~1`, `@{-1}`).
_BRANCH_PART_RE = re.compile(r"[A-Za-z0-9_+-][A-Za-z0-9._+-]*")


def _token_env(server: str, token: str) -> tuple[dict[str, str], str]:
    encoded = _basic_auth(token)
    key = f"http.{server}/.extraheader"
    env = {
        **_ISOLATED_ENV,
        "PATH": "/usr/bin:/bin",
        "GIT_EXEC_PATH": sandbox.git_exec_path(),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": key,
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": key,
        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {encoded}",
    }
    return env, encoded


@dataclass(frozen=True)
class _Staging:
    path: Path
    config: bytes | None  # the `config` apimend's own `git init` wrote


def _read_config(staging: Path) -> bytes | None:
    try:
        return (staging / "config").read_bytes()
    except FileNotFoundError:
        return None


async def _init_staging(tmp: Path) -> _Staging:
    """A fresh bare repo in `tmp` for the token-bearing git to run in.

    No template (`--template=`) and no global or system config: the repo's tests share
    HOME and could plant an `init.templateDir` whose `config` (a proxy, `sslVerify`)
    would otherwise be copied in and honoured by the authenticated command. The config
    git wrote is kept, so `_check_staging` can compare against it."""
    staging = tmp / "staging.git"
    await sandbox.run_git(
        ["init", "--quiet", "--bare", "--template=", str(staging)],
        cwd=tmp,
        env=_ISOLATED_ENV,
    )
    try:
        return _Staging(staging, _read_config(staging))
    except OSError as exc:
        raise GitHubError(f"cannot read the staging repository's config: {exc.strerror}") from exc


def _check_staging(staging: _Staging) -> None:
    """Right before a token-bearing command: the staging repo's config must still be the
    bytes apimend's `git init` wrote, and nothing may point git at other config
    (`commondir`, `config.worktree`). Otherwise nothing is sent."""
    path = staging.path
    try:
        intact = _read_config(path) == staging.config
    except OSError:
        intact = False
    if not intact or any(os.path.lexists(path / n) for n in ("commondir", "config.worktree")):
        raise GitHubError(
            "the staging repository changed before the authenticated command; nothing was sent"
        )


def _read_shallow(path: Path) -> str | None:
    """The checkout's shallow boundary (commit ids, one per line), or None if it is not
    shallow. Anything else in the file is refused rather than copied."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise GitHubError(f"cannot read the checkout's shallow file: {exc.strerror}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise GitHubError("the checkout's shallow file is not a regular file")
    try:
        lines = path.read_bytes().decode("ascii").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise GitHubError("cannot read the checkout's shallow file") from exc
    if not all(_OBJECT_ID_RE.fullmatch(line) for line in lines):
        raise GitHubError("the checkout's shallow file holds something other than commit ids")
    return "".join(f"{line}\n" for line in lines)


async def _stage_commit(git_root: Path, tmp: Path, staging: Path, *, ref: str, sha: str) -> None:
    """Point `ref` in `staging` at the checkout's commit `sha`, with no git client
    running in the checkout.

    The repo's tests could have written the checkout's `.git/config`; a transport run
    there (push or fetch with the checkout as the client) would honour what they planted
    (`insteadOf` rewrites, `core.sshCommand`) and could change the staging repo before
    the token-bearing command. So the staging repo borrows the checkout's object store
    through `objects/info/alternates` (objects are addressed by id: borrowing can't
    change what `sha` is), takes a copy of its shallow boundary (actions/checkout
    clones with depth 1), and sets the ref itself. The one git call in the checkout
    reads where its object store is; it moves no data."""
    common = await sandbox.run_git(
        ["rev-parse", "--git-common-dir"], cwd=git_root, env=_copy_env(tmp, git_root)
    )
    common_dir = (git_root / common.strip()).resolve()
    objects = str(common_dir / "objects")
    if "\n" in objects or not objects.startswith("/"):
        raise GitHubError("the checkout's object store has a path git can't borrow from")
    info = staging / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(f"{objects}\n", encoding="utf-8")
    shallow = _read_shallow(common_dir / "shallow")
    if shallow is not None:
        (staging / "shallow").write_text(shallow, encoding="ascii")
    await sandbox.run_git(["update-ref", ref, sha, ""], cwd=staging, env=_ISOLATED_ENV)


def _quote_config(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _copy_env(tmp: Path, git_root: Path) -> dict[str, str]:
    """Environment for the token-free git that runs in the checkout: the read of its
    object store's path, and `fetch_refs`' copy back out of the staging repo.

    Over local transport git strips `-c` options before spawning the staging side, so
    `core.hooksPath=/dev/null` does not reach it; with the user's global config, a
    global hooksPath hook could run there. `GIT_CONFIG_GLOBAL` is inherited, so it
    points at a file in `tmp` (deleted with the staging repo) that holds only the
    checkout's `safe.directory` (CI sets that globally for container checkouts)."""
    config = tmp / "copy.gitconfig"
    config.write_text(f"[safe]\n\tdirectory = {_quote_config(str(git_root.resolve()))}\n")
    return {
        **_ISOLATED_ENV,
        "GIT_CONFIG_GLOBAL": str(config),
        "GIT_TERMINAL_PROMPT": "0",
        **_C_LOCALE,
    }


async def push_branch(
    git_root: Path,
    *,
    repo: str,
    branch: str,
    sha: str,
    token: str,
    server_url: str = "https://github.com",
) -> None:
    """Create `branch` on GitHub at the local commit `sha` (the one apimend committed
    and verified; the local branch ref is never read, so moving it changes nothing).

    The commit is made visible, without the token and without a git client in the
    checkout, in a fresh staging bare repo (`_stage_commit`); the authenticated push
    runs from there, so the consumer repo's `.git` (hooks, config, `insteadOf`
    rewrites) never sees the token, and `_check_staging` refuses to send it if the
    staging config changed. The token goes through git's
    environment config, not argv: the first entry clears any `extraheader` a checkout
    persisted (two Authorization headers are rejected), the second sets ours.

    Create-only: `--force-with-lease=<ref>:` (an empty expected value) makes the push
    fail if the remote branch already exists, even when it would fast-forward, so a
    branch someone else owns is never moved.
    """
    check_repo_name(repo)
    _check_sha(sha)
    server = server_url.rstrip("/")
    ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="apimend-push-") as tmp:
        staging = await _init_staging(Path(tmp))
        await _stage_commit(git_root, Path(tmp), staging.path, ref=ref, sha=sha)
        env, encoded = _token_env(server, token)
        _check_staging(staging)
        result = await sandbox.run_command(
            [
                "git",
                "push",
                "--no-verify",
                f"--force-with-lease={ref}:",
                f"{server}/{repo}.git",
                f"{sha}:{ref}",
            ],
            cwd=staging.path,
            timeout=TRANSFER_TIMEOUT,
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
        staging = await _init_staging(Path(tmp))
        env, encoded = _token_env(server, token)
        _check_staging(staging)
        result = await sandbox.run_command(
            [
                "git",
                "push",
                "--no-verify",
                f"--force-with-lease={ref}:{sha}",
                f"{server}/{repo}.git",
                f":{ref}",
            ],
            cwd=staging.path,
            timeout=TRANSFER_TIMEOUT,
            env=env,
        )
    if result.returncode != 0:
        detail = _scrub(result.stderr.strip(), token, encoded)[-_MAX_MESSAGE * 2 :]
        raise GitHubError(f"could not delete {branch} after a failed pull request: {detail}")
    _log.info("github.branch_deleted", branch=branch)


def _check_remote_branch(branch: str) -> str:
    parts = branch.split("/")
    if (
        branch.startswith(("-", "+"))
        or ".." in branch
        or not all(_BRANCH_PART_RE.fullmatch(p) and not p.endswith((".", ".lock")) for p in parts)
    ):
        raise GitHubError(f"invalid branch name: {branch!r}")
    return branch


def _check_sha(sha: str) -> str:
    if not _SHA1_HEX_RE.fullmatch(sha):
        raise GitHubError(f"invalid commit sha: {sha!r}")
    return sha


async def fetch_refs(
    git_root: Path,
    *,
    repo: str,
    refs: Sequence[str],
    token: str,
    server_url: str = "https://github.com",
) -> dict[str, str]:
    """Fetch branches `refs` of `repo` into `git_root` as `refs/apimend/fetch/<branch>`;
    return branch name → commit sha.

    Like `push_branch`, the authenticated fetch runs only in a fresh staging bare repo
    with the token in git's environment config; the commits then go from staging into
    `git_root` without a token, with no hooks, no global or system config and no tags.
    A branch missing on GitHub raises `GitHubError("branch <b> not found on <repo>")`.
    """
    check_repo_name(repo)
    branches = list(dict.fromkeys(_check_remote_branch(b) for b in refs))
    if not branches:
        return {}
    server = server_url.rstrip("/")
    names = ", ".join(branches)
    with tempfile.TemporaryDirectory(prefix="apimend-fetch-") as tmp:
        staging = await _init_staging(Path(tmp))
        env, encoded = _token_env(server, token)
        _check_staging(staging)
        result = await sandbox.run_command(
            [
                "git",
                "fetch",
                "--quiet",
                "--no-tags",
                f"{server}/{repo}.git",
                *(f"+refs/heads/{b}:{_FETCH_NS}{b}" for b in branches),
            ],
            cwd=staging.path,
            timeout=TRANSFER_TIMEOUT,
            env={**env, **_C_LOCALE},
        )
        if result.returncode != 0:
            detail = _scrub(result.stderr.strip(), token, encoded)[-_MAX_MESSAGE * 2 :]
            missing = _MISSING_REF_RE.search(detail)
            for b in branches:
                if missing and missing.group(1) == f"refs/heads/{b}":
                    raise GitHubError(f"branch {b} not found on {repo}")
            raise GitHubError(f"fetch of {names} failed: {detail}")
        # The one transport with the checkout as the client. It runs before any of the
        # repo's code: `respond` fetches the PR's branches first, once, before the worktree
        # is made and the tests run (`orchestrator/revise.py`). Its token-bearing half is
        # done by then, in staging. Keep it there if that order ever changes.
        local = await sandbox.run_command(
            [
                "git",
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                str(staging.path),
                *(f"+{_FETCH_NS}{b}:{_FETCH_NS}{b}" for b in branches),
            ],
            cwd=git_root,
            timeout=TRANSFER_TIMEOUT,
            env=_copy_env(Path(tmp), git_root),
        )
        if local.returncode != 0:
            detail = _scrub(local.stderr.strip(), token, encoded)[-_MAX_MESSAGE * 2 :]
            raise GitHubError(f"fetch of {names} into the checkout failed: {detail}")
    shas: dict[str, str] = {}
    for b in branches:
        out = await sandbox.run_git(
            ["rev-parse", "--verify", f"{_FETCH_NS}{b}^{{commit}}"], cwd=git_root
        )
        shas[b] = out.strip()
    _log.info("github.refs_fetched", branches=len(branches))
    return shas


async def push_commit(
    git_root: Path,
    *,
    repo: str,
    branch: str,
    sha: str,
    expected_sha: str,
    token: str,
    server_url: str = "https://github.com",
) -> None:
    """Move `branch` on GitHub from `expected_sha` to the local commit `sha`, a
    fast-forward only.

    The commit goes through a staging bare repo as in `push_branch`, so the token never
    reaches `git_root`. `--force-with-lease=refs/heads/<branch>:<expected_sha>` makes
    GitHub refuse the push if anyone moved the branch since apimend read it: that raises
    `BranchMovedError`. A `sha` that does not descend from `expected_sha` is refused
    before anything is pushed, so the lease can never turn into a force-push.
    """
    check_repo_name(repo)
    _check_remote_branch(branch)
    _check_sha(sha)
    _check_sha(expected_sha)
    ancestor = await sandbox.run_command(
        ["git", "merge-base", "--is-ancestor", expected_sha, sha], cwd=git_root
    )
    if ancestor.returncode == 1:
        raise GitHubError(
            f"push of {branch} refused: {sha[:12]} is not a fast-forward of {expected_sha[:12]}"
        )
    if ancestor.returncode != 0:
        detail = ancestor.stderr.strip()[-_MAX_MESSAGE * 2 :]
        raise GitHubError(f"push of {branch} failed: {detail}")
    server = server_url.rstrip("/")
    ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="apimend-push-") as tmp:
        staging = await _init_staging(Path(tmp))
        await _stage_commit(git_root, Path(tmp), staging.path, ref=ref, sha=sha)
        env, encoded = _token_env(server, token)
        _check_staging(staging)
        result = await sandbox.run_command(
            [
                "git",
                "push",
                "--no-verify",
                f"--force-with-lease={ref}:{expected_sha}",
                f"{server}/{repo}.git",
                f"{sha}:{ref}",
            ],
            cwd=staging.path,
            timeout=TRANSFER_TIMEOUT,
            env={**env, **_C_LOCALE},
        )
    if result.returncode != 0:
        detail = _scrub(result.stderr.strip(), token, encoded)[-_MAX_MESSAGE * 2 :]
        if any(marker in detail for marker in _MOVED):
            _log.info("github.commit_push_lease_lost", branch=branch)
            raise BranchMovedError("the branch moved; comment again")
        raise GitHubError(f"push of {branch} failed: {detail}")
    _log.info("github.commit_pushed", branch=branch)
