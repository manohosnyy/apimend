"""An in-memory GitHub REST API for tests, served through `httpx.MockTransport`.

Covers the issues/pulls endpoints apimend delivers through, PR comment listings,
collaborator permissions (write unless `set_permission` says otherwise), and a
small Git Data API (trees, commits, refs, contents) backed by an in-memory object store,
where a ref moves with `force: false` only as a fast-forward, like GitHub.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import httpx

API_URL = "https://api.github.test"
STATE_BRANCH = "apimend/state"
MEMORY_FILE = "memory.json"
_CLOSED_AT = "2026-11-20T00:00:00Z"
# (endpoint segment, listing) -> the `add_comment` kind it lists.
_LISTINGS = {
    ("issues", "comments"): "comment",
    ("pulls", "reviews"): "review",
    ("pulls", "comments"): "inline",
}


@dataclass
class RecordedCall:
    method: str
    path: str
    json: Any


@dataclass
class _Commit:
    tree: str
    parents: list[str]
    message: str


@dataclass
class FakeGitHub:
    repo: str = "acme/shop"
    page_size: int = 100
    items: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    calls: list[RecordedCall] = field(default_factory=list[RecordedCall])
    comments: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    refs: dict[str, str] = field(default_factory=dict[str, str])
    _trees: dict[str, dict[str, str]] = field(default_factory=dict[str, dict[str, str]])
    _commits: dict[str, _Commit] = field(default_factory=dict[str, _Commit])
    _failure: tuple[int, str, str | None] | None = None
    # When set, every contents read answers 200 with this JSON (a malformed file answer).
    contents_payload: Any = None
    # The identity apimend's token acts as: opens PRs and posts replies.
    bot_login: str = "apimend[bot]"
    _pulls: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    # login -> the permission answer (JSON body) or an error status; default: write.
    _permissions: dict[str, Any] = field(default_factory=dict[str, Any])
    # Request paths as sent, still percent-encoded (`calls` holds them decoded).
    raw_paths: list[str] = field(default_factory=list[str])
    _failures_left: int = 0

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def fail_next(
        self, status: int, message: str, *, on: str | None = None, times: int = 1
    ) -> None:
        """Fail the next request, or the next one whose `METHOD path` ends with `on`;
        `times` such requests in a row."""
        self._failure = (status, message, on)
        self._failures_left = times

    def set_permission(
        self, login: str, permission: str | int | object, *, role_name: str | None = None
    ) -> None:
        """What `GET /collaborators/{login}/permission` answers: a permission name
        (`role_name` defaults to it), an HTTP error status, or any other JSON body."""
        if isinstance(permission, str):
            self._permissions[login] = {
                "permission": permission,
                "role_name": role_name or permission,
                "user": {"login": login},
            }
        else:
            self._permissions[login] = permission

    def add_item(
        self,
        *,
        body: str,
        kind: str = "pull_request",
        state: str = "open",
        merged: bool = False,
        labels: tuple[str, ...] = ("apimend",),
    ) -> dict[str, Any]:
        number = len(self.items) + 1
        segment = "pull" if kind == "pull_request" else "issues"
        item: dict[str, Any] = {
            "number": number,
            "html_url": f"https://github.test/{self.repo}/{segment}/{number}",
            "state": state,
            "closed_at": _CLOSED_AT if state == "closed" else None,
            "body": body,
            "labels": [{"name": name} for name in labels],
        }
        if kind == "pull_request":
            item["pull_request"] = {"merged_at": _CLOSED_AT if merged else None}
        self.items.append(item)
        return item

    def set_pull(
        self,
        number: int,
        *,
        head_ref: str,
        head_sha: str,
        head_repo: str | None = None,
        base_ref: str = "main",
    ) -> None:
        """Head and base of PR `number`, as `GET /pulls/{n}` reports them."""
        self._pulls[number] = {
            "head": {
                "ref": head_ref,
                "sha": head_sha,
                "repo": {"full_name": head_repo} if head_repo else None,
            },
            "base": {"ref": base_ref, "repo": {"full_name": self.repo}},
        }

    def close(self, number: int, *, merged: bool) -> None:
        item = self.items[number - 1]
        item["state"] = "closed"
        item["closed_at"] = _CLOSED_AT
        if "pull_request" in item:
            item["pull_request"]["merged_at"] = _CLOSED_AT if merged else None

    def add_comment(
        self,
        number: int,
        body: str,
        *,
        kind: str = "comment",
        bot: bool = False,
        path: str | None = None,
        line: int | None = None,
        association: str = "COLLABORATOR",
        created_at: str | None = None,
        user_type: str = "User",
        author: str | None = None,
    ) -> dict[str, Any]:
        """A comment on PR `number`: `comment` (conversation), `review` (a review body)
        or `inline` (a review comment on `path`/`line`). Ids are global and ascending;
        the time (`submitted_at` for a review, else `created_at`) defaults to one second
        per id."""
        if bot:
            user_type = "Bot"
        default_login = "ci-bot[bot]" if user_type == "Bot" else "alice"
        user = {"login": default_login if author is None else author, "type": user_type}
        number_id = len(self.comments) + 1
        when = created_at or f"2026-11-21T00:{number_id // 60:02d}:{number_id % 60:02d}Z"
        comment: dict[str, Any] = {
            "id": number_id,
            "number": number,
            "kind": kind,
            "user": user,
            "author_association": association,
            "body": body,
            "submitted_at" if kind == "review" else "created_at": when,
        }
        if kind == "inline":
            comment.update(path=path, line=line)
        self.comments.append(comment)
        return comment

    def delete_branch_ref(self, branch: str) -> None:
        del self.refs[branch]

    def memory_json(self) -> str | None:
        """`memory.json` on the state branch, or None if the branch or file is absent."""
        sha = self.refs.get(STATE_BRANCH)
        if sha is None:
            return None
        return self._trees[self._commits[sha].tree].get(MEMORY_FILE)

    def commit_parents(self, sha: str) -> list[str]:
        return list(self._commits[sha].parents)

    @property
    def writes(self) -> list[RecordedCall]:
        return [c for c in self.calls if c.method != "GET"]

    @property
    def delivery_writes(self) -> list[RecordedCall]:
        """Writes that deliver a PR or issue: not memory (Git Data API) or body updates."""
        body_patch = re.compile(rf"/repos/{re.escape(self.repo)}/issues/\d+")
        return [
            c
            for c in self.writes
            if "/git/" not in c.path and not (c.method == "PATCH" and body_patch.fullmatch(c.path))
        ]

    # --- request routing -------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        path = unquote(url.path)
        payload: dict[str, Any] = json.loads(request.content) if request.content else {}
        self.calls.append(RecordedCall(request.method, path, payload or None))
        self.raw_paths.append(request.url.raw_path.decode("ascii").split("?")[0])
        if self._failure is not None:
            status, message, on = self._failure
            if on is None or f"{request.method} {path}".endswith(on):
                self._failures_left -= 1
                if self._failures_left <= 0:
                    self._failure = None
                return httpx.Response(status, json={"message": message})
        base = f"/repos/{self.repo}"
        query = parse_qs(url.query)
        if path.startswith(f"{base}/git/") or path.startswith(f"{base}/contents/"):
            return self._git(request.method, path.removeprefix(base), query, payload)
        if request.method == "GET" and path == base:
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and path == f"{base}/issues":
            return self._list(path, query)
        if request.method == "POST" and path == f"{base}/pulls":
            item = self.add_item(body=payload["body"], labels=())
            item.update(title=payload["title"], draft=payload["draft"], head=payload["head"])
            item["base"] = payload["base"]
            return httpx.Response(201, json=item)
        if request.method == "POST" and path == f"{base}/issues":
            item = self.add_item(
                body=payload["body"],
                kind="issue",
                labels=tuple(cast(list[str], payload.get("labels", []))),
            )
            item["title"] = payload["title"]
            return httpx.Response(201, json=item)
        match = re.fullmatch(rf"{base}/pulls/(\d+)", path)
        if request.method == "GET" and match:
            return self._pull(int(match.group(1)))
        match = re.fullmatch(rf"{base}/collaborators/([^/]+)/permission", path)
        if request.method == "GET" and match:
            return self._permission(match.group(1))
        match = re.fullmatch(rf"{base}/issues/(\d+)/comments", path)
        if request.method == "POST" and match:
            number = int(match.group(1))
            if self._item(number) is None:
                return _not_found()
            posted = self.add_comment(
                number,
                payload["body"],
                association="NONE",
                user_type="Bot",
                author=self.bot_login,
            )
            return httpx.Response(201, json={"id": posted["id"]})
        match = re.fullmatch(rf"{base}/issues/(\d+)/labels", path)
        if request.method == "POST" and match:
            item = self.items[int(match.group(1)) - 1]
            item["labels"] += [{"name": name} for name in cast(list[str], payload["labels"])]
            return httpx.Response(200, json=item["labels"])
        match = re.fullmatch(rf"{base}/issues/(\d+)", path)
        if request.method == "PATCH" and match:
            item = self._item(int(match.group(1)))
            if item is None:
                return _not_found()
            item["body"] = payload["body"]
            return httpx.Response(200, json=item)
        match = re.fullmatch(rf"{base}/(issues|pulls)/(\d+)/(comments|reviews)", path)
        kind = _LISTINGS.get((match.group(1), match.group(3))) if match else None
        if request.method == "GET" and match and kind:
            number = match.group(2)
            chosen = [c for c in self.comments if c["number"] == int(number) and c["kind"] == kind]
            public = [{k: v for k, v in c.items() if k not in ("number", "kind")} for c in chosen]
            return self._page(path, query, public)
        return _not_found()

    def _pull(self, number: int) -> httpx.Response:
        item = self._item(number)
        if item is None or "pull_request" not in item:
            return _not_found()
        refs = self._pulls.get(number) or {
            "head": {"ref": f"apimend/pr-{number}", "sha": "0" * 40, "repo": None},
            "base": {"ref": "main", "repo": {"full_name": self.repo}},
        }
        pull = {
            "number": number,
            "state": item["state"],
            "body": item["body"],
            "labels": item["labels"],
            "user": {"login": self.bot_login, "type": "Bot"},
            **refs,
        }
        return httpx.Response(200, json=pull)

    def _permission(self, login: str) -> httpx.Response:
        answer = self._permissions.get(
            login, {"permission": "write", "role_name": "write", "user": {"login": login}}
        )
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "Not Found"})
        return httpx.Response(200, json=answer)

    def _item(self, number: int) -> dict[str, Any] | None:
        return self.items[number - 1] if 1 <= number <= len(self.items) else None

    def _list(self, path: str, query: dict[str, list[str]]) -> httpx.Response:
        labels = set(query.get("labels", [""])[0].split(",")) - {""}
        matching = [
            item for item in self.items if labels <= {label["name"] for label in item["labels"]}
        ]
        return self._page(path, query, matching)

    def _page(
        self, path: str, query: dict[str, list[str]], elements: list[dict[str, Any]]
    ) -> httpx.Response:
        page = int(query.get("page", ["1"])[0])
        start = (page - 1) * self.page_size
        headers: dict[str, str] = {}
        if start + self.page_size < len(elements):
            params = {k: v[0] for k, v in query.items() if k not in ("page", "per_page")}
            params.update(per_page=str(self.page_size), page=str(page + 1))
            headers["Link"] = f'<{API_URL}{path}?{urlencode(params)}>; rel="next"'
        return httpx.Response(200, json=elements[start : start + self.page_size], headers=headers)

    # --- Git Data API ----------------------------------------------------------

    def _git(
        self, method: str, path: str, query: dict[str, list[str]], payload: dict[str, Any]
    ) -> httpx.Response:
        if method == "POST" and path == "/git/trees":
            entries = cast(list[dict[str, str]], payload["tree"])
            files = {e["path"]: e["content"] for e in entries}
            sha = _sha("tree", files)
            self._trees[sha] = files
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and path == "/git/commits":
            parents = cast(list[str], payload["parents"])
            if payload["tree"] not in self._trees or any(p not in self._commits for p in parents):
                return _unprocessable("Tree or parent SHA does not exist")
            sha = _sha("commit", payload, len(self._commits))
            self._commits[sha] = _Commit(payload["tree"], list(parents), payload["message"])
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and path == "/git/refs":
            branch = str(payload["ref"]).removeprefix("refs/heads/")
            if branch in self.refs:
                return _unprocessable("Reference already exists")
            if payload["sha"] not in self._commits:
                return _unprocessable("Object does not exist")
            self.refs[branch] = payload["sha"]
            return httpx.Response(201, json=self._ref_json(branch))
        if method == "GET" and path.startswith("/git/ref/heads/"):
            branch = path.removeprefix("/git/ref/heads/")
            return (
                httpx.Response(200, json=self._ref_json(branch))
                if branch in self.refs
                else _not_found()
            )
        if method == "PATCH" and path.startswith("/git/refs/heads/"):
            branch = path.removeprefix("/git/refs/heads/")
            if branch not in self.refs:
                return _unprocessable("Reference does not exist")
            new = str(payload["sha"])
            if new not in self._commits:
                return _unprocessable("Object does not exist")
            if not payload.get("force") and not self._descends(new, self.refs[branch]):
                return _unprocessable("Update is not a fast forward")
            self.refs[branch] = new
            return httpx.Response(200, json=self._ref_json(branch))
        if method == "GET" and path.startswith("/contents/") and self.contents_payload is not None:
            return httpx.Response(200, json=self.contents_payload)
        if method == "GET" and path.startswith("/contents/"):
            ref = query.get("ref", [""])[0]
            sha = self.refs.get(ref, ref)
            commit = self._commits.get(sha)
            content = (
                None
                if commit is None
                else self._trees[commit.tree].get(path.removeprefix("/contents/"))
            )
            if content is None:
                return _not_found()
            encoded = base64.encodebytes(content.encode()).decode()  # newline every 76 chars
            return httpx.Response(
                200, json={"type": "file", "encoding": "base64", "content": encoded}
            )
        return _not_found()

    def _descends(self, sha: str, ancestor: str) -> bool:
        pending = [sha]
        while pending:
            current = pending.pop()
            if current == ancestor:
                return True
            pending.extend(self._commits[current].parents)
        return False

    def _ref_json(self, branch: str) -> dict[str, Any]:
        return {
            "ref": f"refs/heads/{branch}",
            "object": {"sha": self.refs[branch], "type": "commit"},
        }


def _sha(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:40]


def _not_found() -> httpx.Response:
    return httpx.Response(404, json={"message": "Not Found"})


def _unprocessable(message: str) -> httpx.Response:
    return httpx.Response(422, json={"message": message})
