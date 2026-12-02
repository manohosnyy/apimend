"""An in-memory GitHub REST API for tests, served through `httpx.MockTransport`."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import httpx

API_URL = "https://api.github.test"


@dataclass
class RecordedCall:
    method: str
    path: str
    json: Any


@dataclass
class FakeGitHub:
    repo: str = "acme/shop"
    page_size: int = 100
    items: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    calls: list[RecordedCall] = field(default_factory=list[RecordedCall])
    _failure: tuple[int, str, str | None] | None = None

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def fail_next(self, status: int, message: str, *, on: str | None = None) -> None:
        """Fail the next request, or the next one whose `METHOD path` ends with `on`."""
        self._failure = (status, message, on)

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
            "body": body,
            "labels": [{"name": name} for name in labels],
        }
        if kind == "pull_request":
            item["pull_request"] = {"merged_at": "2026-11-20T00:00:00Z" if merged else None}
        self.items.append(item)
        return item

    @property
    def writes(self) -> list[RecordedCall]:
        return [c for c in self.calls if c.method != "GET"]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        payload: dict[str, Any] = json.loads(request.content) if request.content else {}
        self.calls.append(RecordedCall(request.method, url.path, payload or None))
        if self._failure is not None:
            status, message, on = self._failure
            if on is None or f"{request.method} {url.path}".endswith(on):
                self._failure = None
                return httpx.Response(status, json={"message": message})
        base = f"/repos/{self.repo}"
        query = parse_qs(url.query)
        if request.method == "GET" and url.path == base:
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and url.path == f"{base}/issues":
            return self._list(query)
        if request.method == "POST" and url.path == f"{base}/pulls":
            item = self.add_item(body=payload["body"], labels=())
            item.update(title=payload["title"], draft=payload["draft"], head=payload["head"])
            item["base"] = payload["base"]
            return httpx.Response(201, json=item)
        if request.method == "POST" and url.path == f"{base}/issues":
            item = self.add_item(
                body=payload["body"],
                kind="issue",
                labels=tuple(cast(list[str], payload.get("labels", []))),
            )
            item["title"] = payload["title"]
            return httpx.Response(201, json=item)
        match = re.fullmatch(rf"{base}/issues/(\d+)/labels", url.path)
        if request.method == "POST" and match:
            item = self.items[int(match.group(1)) - 1]
            item["labels"] += [{"name": name} for name in cast(list[str], payload["labels"])]
            return httpx.Response(200, json=item["labels"])
        return httpx.Response(404, json={"message": "Not Found"})

    def _list(self, query: dict[str, list[str]]) -> httpx.Response:
        labels = set(query.get("labels", [""])[0].split(",")) - {""}
        matching = [
            item for item in self.items if labels <= {label["name"] for label in item["labels"]}
        ]
        page = int(query.get("page", ["1"])[0])
        start = (page - 1) * self.page_size
        chunk = matching[start : start + self.page_size]
        headers: dict[str, str] = {}
        if start + self.page_size < len(matching):
            labels_q = ",".join(sorted(labels))
            nxt = (
                f"{API_URL}/repos/{self.repo}/issues?state=all&labels={labels_q}"
                f"&per_page={self.page_size}&page={page + 1}"
            )
            headers["Link"] = f'<{nxt}>; rel="next"'
        return httpx.Response(200, json=chunk, headers=headers)
