from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.errors import ConfigError, GitHubError
from apimend.models import PRMeta
from apimend.tools import github, sandbox
from apimend.tools.github import GitHubClient, parse_meta, push_branch, render_meta
from apimend.tools.sandbox import CommandResult, run_git

TOKEN = "ghs_FAKEtoken0123456789"
META = PRMeta(
    release="acmepay-2026-11-01",
    run_id="r1",
    action="draft_pr",
    change_ids=["acmepay/2026-11-01/charges-source-renamed"],
)


def _client(fake: FakeGitHub) -> GitHubClient:
    return GitHubClient(fake.repo, TOKEN, api_url=API_URL, transport=fake.transport)


# --- metadata block ----------------------------------------------------------


def test_meta_round_trips_and_cannot_close_the_comment() -> None:
    meta = META.model_copy(update={"release": "x --> <b>&"})

    rendered = render_meta(meta)

    assert rendered.startswith("<!-- apimend:meta {")
    assert rendered.count("-->") == 1
    assert rendered.endswith("-->")
    assert parse_meta(f"Some PR text\n\n{rendered}\n") == meta


def test_parse_meta_takes_the_last_block() -> None:
    other = META.model_copy(update={"run_id": "r2"})

    assert parse_meta(render_meta(META) + "\n" + render_meta(other)) == other


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "no block here",
        "<!-- apimend:meta {not json} -->",
        '<!-- apimend:meta {"version": 2, "release": "r", "run_id": "x", '
        '"action": "pr", "change_ids": []} -->',
        '<!-- apimend:meta {"version": 1} -->',
        '<!-- apimend:meta ["a"] -->',
    ],
)
def test_parse_meta_ignores_malformed_blocks(body: str | None) -> None:
    assert parse_meta(body) is None


# --- REST client --------------------------------------------------------------


def test_list_tracked_follows_pagination_and_reads_merged() -> None:
    fake = FakeGitHub(page_size=2)
    fake.add_item(body=render_meta(META), state="closed", merged=True)
    fake.add_item(body=render_meta(META), kind="issue")
    fake.add_item(body=render_meta(META), state="closed")

    async def go() -> list[tuple[int, str, str, bool]]:
        async with _client(fake) as gh:
            items = await gh.list_tracked()
        return [(i.number, i.kind, i.state, i.merged) for i in items]

    assert asyncio.run(go()) == [
        (1, "pull_request", "closed", True),
        (2, "issue", "open", False),
        (3, "pull_request", "closed", False),
    ]
    assert [c.path for c in fake.calls] == [f"/repos/{fake.repo}/issues"] * 2


def test_list_tracked_drops_items_without_meta() -> None:
    fake = FakeGitHub()
    fake.add_item(body="a human issue with the apimend label", kind="issue")
    fake.add_item(body=render_meta(META))

    async def go() -> list[int]:
        async with _client(fake) as gh:
            return [i.number for i in await gh.list_tracked()]

    assert asyncio.run(go()) == [2]


def test_open_pull_request_sends_draft_and_label() -> None:
    fake = FakeGitHub()

    async def go() -> github.CreatedItem:
        async with _client(fake) as gh:
            return await gh.open_pull_request(
                head="apimend/x", base="main", title="t", body="b", draft=True
            )

    created = asyncio.run(go())

    assert created.number == 1
    assert created.url.endswith("/pull/1")
    pr, label = fake.writes
    assert (pr.path, pr.json["draft"], pr.json["head"], pr.json["base"]) == (
        f"/repos/{fake.repo}/pulls",
        True,
        "apimend/x",
        "main",
    )
    assert (label.path, label.json) == (
        f"/repos/{fake.repo}/issues/1/labels",
        {"labels": ["apimend"]},
    )


def test_open_issue_sends_label() -> None:
    fake = FakeGitHub()

    async def go() -> github.CreatedItem:
        async with _client(fake) as gh:
            return await gh.open_issue(title="t", body="b")

    created = asyncio.run(go())

    assert created.url.endswith("/issues/1")
    (call,) = fake.writes
    assert call.json == {"title": "t", "body": "b", "labels": ["apimend"]}


def test_default_branch() -> None:
    fake = FakeGitHub()

    async def go() -> str:
        async with _client(fake) as gh:
            return await gh.default_branch()

    assert asyncio.run(go()) == "main"


def test_requests_carry_auth_and_api_version_headers() -> None:
    seen: list[Mapping[str, str]] = []
    fake = FakeGitHub()
    inner = fake.transport

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        return inner.handle_request(request)

    async def go() -> None:
        async with GitHubClient(
            fake.repo, TOKEN, api_url=API_URL, transport=httpx.MockTransport(handler)
        ) as gh:
            await gh.default_branch()

    asyncio.run(go())
    assert seen[0]["authorization"] == f"Bearer {TOKEN}"
    assert seen[0]["x-github-api-version"] == "2022-11-28"


def test_http_error_becomes_github_error_without_token() -> None:
    fake = FakeGitHub()
    fake.fail_next(403, f"Resource not accessible by integration {TOKEN}")

    async def go() -> None:
        async with _client(fake) as gh:
            await gh.open_issue(title="t", body="b")

    with pytest.raises(GitHubError, match=r"POST .*/issues failed \(403\)") as info:
        asyncio.run(go())
    assert TOKEN not in str(info.value)


@pytest.mark.parametrize("repo", ["acme", "acme/shop/x", "../etc", "acme/sh op", ""])
def test_bad_repo_name_is_config_error(repo: str) -> None:
    with pytest.raises(ConfigError):
        GitHubClient(repo, TOKEN)


# --- push ----------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


@pytest.fixture
def local_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "work"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "init")
    _git(repo, "branch", "apimend/x")
    return repo


@pytest.fixture
def remote_root(tmp_path: Path) -> Path:
    root = tmp_path / "remote"
    (root / "acme").mkdir(parents=True)
    _git(root / "acme", "init", "-q", "--bare", "shop.git")
    return root


def test_push_branch_pushes_to_bare_remote(local_repo: Path, remote_root: Path) -> None:
    asyncio.run(
        push_branch(
            local_repo,
            repo="acme/shop",
            branch="apimend/x",
            token=TOKEN,
            server_url=remote_root.as_uri(),
        )
    )

    remote = remote_root / "acme" / "shop.git"
    assert _git(remote, "rev-parse", "refs/heads/apimend/x") == _git(
        local_repo, "rev-parse", "apimend/x"
    )


def test_push_failure_message_never_contains_the_token(
    local_repo: Path, remote_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()

    async def failing(
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float = 60.0,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        return CommandResult(
            argv=tuple(argv), returncode=1, stdout="", stderr=f"fatal: bad header {encoded} {TOKEN}"
        )

    monkeypatch.setattr(sandbox, "run_command", failing)

    with pytest.raises(GitHubError, match="push of apimend/x failed") as info:
        asyncio.run(push_branch(local_repo, repo="acme/shop", branch="apimend/x", token=TOKEN))
    assert TOKEN not in str(info.value)
    assert encoded not in str(info.value)


def test_push_rejects_an_existing_remote_branch(local_repo: Path, remote_root: Path) -> None:
    url = remote_root.as_uri()
    asyncio.run(
        push_branch(local_repo, repo="acme/shop", branch="apimend/x", token=TOKEN, server_url=url)
    )
    (local_repo / "a.txt").write_text("b\n")
    _git(local_repo, "checkout", "-q", "apimend/x")
    _git(local_repo, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "2")

    with pytest.raises(GitHubError, match="push of apimend/x failed"):
        asyncio.run(
            push_branch(
                local_repo, repo="acme/shop", branch="apimend/x", token=TOKEN, server_url=url
            )
        )


def test_push_token_is_not_in_argv(local_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []

    async def capture(
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float = 60.0,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        seen.append((tuple(argv), dict(env or {})))
        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sandbox, "run_command", capture)

    asyncio.run(push_branch(local_repo, repo="acme/shop", branch="apimend/x", token=TOKEN))

    ((argv, env),) = seen
    assert argv == (
        "git",
        "push",
        "--force-with-lease=refs/heads/apimend/x:",
        "https://github.com/acme/shop.git",
        "refs/heads/apimend/x:refs/heads/apimend/x",
    )
    assert not any(TOKEN in a for a in argv)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (
        env["GIT_CONFIG_KEY_0"] == env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    )
    assert env["GIT_CONFIG_VALUE_0"] == ""
    expected = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert env["GIT_CONFIG_VALUE_1"] == f"AUTHORIZATION: basic {expected}"


def test_pagination_outside_the_api_host_is_refused() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=[], headers={"Link": '<https://evil.test/steal?page=2>; rel="next"'}
        )

    async def go() -> None:
        async with GitHubClient(
            "acme/shop", TOKEN, api_url=API_URL, transport=httpx.MockTransport(handler)
        ) as gh:
            await gh.list_tracked()

    with pytest.raises(GitHubError, match="outside the API host"):
        asyncio.run(go())
