from __future__ import annotations

import asyncio
import base64
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx
import pytest
from github_fake import API_URL, FakeGitHub

from apimend.errors import ConfigError, GitHubContentError, GitHubError, MemoryConflictError
from apimend.models import Outcome, PRMeta, ReviewComment
from apimend.tools import github, sandbox
from apimend.tools.github import (
    REPLY_MARKER,
    TRUSTED_ASSOCIATIONS,
    GitHubClient,
    parse_meta,
    push_branch,
    render_meta,
    replace_meta,
)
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


# --- body updates ---------------------------------------------------------------


def test_replace_meta_keeps_human_text_and_replaces_only_the_last_block() -> None:
    old = render_meta(PRMeta(version=1, release="r", run_id="1", action="pr", change_ids=["a/b/c"]))
    body = f"Intro by a human\n\n{old}\n\nNote added later by a reviewer\n"
    new = PRMeta(
        release="r",
        run_id="1",
        action="pr",
        change_ids=["a/b/c"],
        outcome=Outcome(status="closed", reason="Not now", learned=True),
    )

    out = replace_meta(body, new)

    assert out.startswith("Intro by a human\n\n")
    assert out.endswith("Note added later by a reviewer\n")
    assert parse_meta(out) == new


def test_replace_meta_leaves_earlier_blocks_alone() -> None:
    first = render_meta(META.model_copy(update={"run_id": "quoted"}))
    body = f"A human quoted {first} here\n\n{render_meta(META)}\n"
    new = META.model_copy(update={"run_id": "r9"})

    out = replace_meta(body, new)

    assert out == f"A human quoted {first} here\n\n{render_meta(new)}\n"


@pytest.mark.parametrize(
    ("body", "expected_prefix"),
    [("", ""), ("Text", "Text\n\n"), ("Text\n", "Text\n\n"), ("Text\n\n", "Text\n\n")],
)
def test_replace_meta_appends_a_block_after_a_blank_line(body: str, expected_prefix: str) -> None:
    assert replace_meta(body, META) == expected_prefix + render_meta(META)


def test_list_tracked_reads_body_and_closed_at() -> None:
    fake = FakeGitHub()
    body = f"Human text\n\n{render_meta(META)}\n"
    fake.add_item(body=body)
    fake.close(1, merged=False)

    async def go() -> tuple[str, str | None, str, bool]:
        async with _client(fake) as gh:
            (item,) = await gh.list_tracked()
        return item.body, item.closed_at, item.state, item.merged

    assert asyncio.run(go()) == (body, fake.items[0]["closed_at"], "closed", False)
    assert fake.items[0]["closed_at"] is not None


def test_update_meta_patches_the_body_keeping_human_text() -> None:
    fake = FakeGitHub()
    body = f"Intro\n\n{render_meta(META)}\n\nA reviewer's note\n"
    fake.add_item(body=body)
    new = META.model_copy(update={"outcome": Outcome(status="merged", learned=False)})

    async def go() -> None:
        async with _client(fake) as gh:
            await gh.update_meta(1, body, new)

    asyncio.run(go())

    (call,) = fake.writes
    assert (call.method, call.path) == ("PATCH", f"/repos/{fake.repo}/issues/1")
    assert call.json == {"body": f"Intro\n\n{render_meta(new)}\n\nA reviewer's note\n"}
    assert parse_meta(fake.items[0]["body"]) == new
    assert fake.delivery_writes == []


# --- Git Data API ---------------------------------------------------------------

STATE = "apimend/state"


def test_get_ref_missing_is_none() -> None:
    fake = FakeGitHub()

    async def go() -> str | None:
        async with _client(fake) as gh:
            return await gh.get_ref(STATE)

    assert asyncio.run(go()) is None


def test_read_file_round_trips_committed_content() -> None:
    fake = FakeGitHub()
    content = '{"version": 1, "items": {}, "note": "café ✓"}\n' * 40

    async def go() -> tuple[str | None, str | None, str | None]:
        async with _client(fake) as gh:
            sha = await gh.commit_file(
                path="memory.json", content=content, message="m", parent=None
            )
            await gh.create_ref(STATE, sha)
            ref = await gh.get_ref(STATE)
            assert ref is not None
            return ref, await gh.read_file("memory.json", ref), await gh.read_file("nope", ref)

    ref, read, missing = asyncio.run(go())

    assert read == content
    assert missing is None
    assert fake.memory_json() == content
    assert ref is not None
    assert fake.commit_parents(ref) == []


def test_commit_file_sends_one_inline_entry_and_the_parent() -> None:
    fake = FakeGitHub()

    async def go() -> tuple[str, str]:
        async with _client(fake) as gh:
            first = await gh.commit_file(path="memory.json", content="a", message="m1", parent=None)
            second = await gh.commit_file(
                path="memory.json", content="b", message="m2", parent=first
            )
        return first, second

    first, second = asyncio.run(go())

    tree = fake.writes[0]
    assert tree.path == f"/repos/{fake.repo}/git/trees"
    assert tree.json == {
        "tree": [{"path": "memory.json", "mode": "100644", "type": "blob", "content": "a"}]
    }
    commits = [c.json for c in fake.writes if c.path.endswith("/git/commits")]
    assert [c["parents"] for c in commits] == [[], [first]]
    assert [c["message"] for c in commits] == ["m1", "m2"]
    assert fake.commit_parents(second) == [first]


def test_update_ref_conflict_when_not_fast_forward() -> None:
    fake = FakeGitHub()

    async def go() -> None:
        async with _client(fake) as gh:
            c1 = await gh.commit_file(path="memory.json", content="1", message="m", parent=None)
            await gh.create_ref(STATE, c1)
            c2 = await gh.commit_file(path="memory.json", content="2", message="m", parent=c1)
            c3 = await gh.commit_file(path="memory.json", content="3", message="m", parent=c1)
            await gh.update_ref(STATE, c2)
            assert await gh.get_ref(STATE) == c2
            await gh.update_ref(STATE, c3)

    with pytest.raises(MemoryConflictError):
        asyncio.run(go())
    assert fake.memory_json() == "2"
    patch = next(c for c in fake.writes if c.method == "PATCH")
    assert patch.path == f"/repos/{fake.repo}/git/refs/heads/{STATE}"
    assert patch.json is not None
    assert patch.json["force"] is False


def test_create_ref_conflict_when_the_ref_exists() -> None:
    fake = FakeGitHub()

    async def go() -> None:
        async with _client(fake) as gh:
            c1 = await gh.commit_file(path="memory.json", content="1", message="m", parent=None)
            await gh.create_ref(STATE, c1)
            c2 = await gh.commit_file(path="memory.json", content="2", message="m", parent=None)
            await gh.create_ref(STATE, c2)

    with pytest.raises(MemoryConflictError):
        asyncio.run(go())
    assert fake.memory_json() == "1"


def test_deleted_state_branch_reads_as_missing() -> None:
    fake = FakeGitHub()

    async def go() -> str | None:
        async with _client(fake) as gh:
            c1 = await gh.commit_file(path="memory.json", content="1", message="m", parent=None)
            await gh.create_ref(STATE, c1)
            fake.delete_branch_ref(STATE)
            return await gh.get_ref(STATE)

    assert asyncio.run(go()) is None
    assert fake.memory_json() is None


def _contents_response(payload: object) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    "payload",
    [
        {"encoding": "base64", "content": "abc"},
        {"encoding": "none", "content": ""},
        ["not", "a", "file"],
    ],
)
def test_read_file_malformed_response_is_github_error(payload: object) -> None:
    async def go() -> str | None:
        async with GitHubClient(
            "acme/shop", TOKEN, api_url=API_URL, transport=_contents_response(payload)
        ) as gh:
            return await gh.read_file("memory.json", "abc123")

    with pytest.raises(GitHubContentError, match=r"memory\.json") as info:
        asyncio.run(go())
    assert TOKEN not in str(info.value)


def test_update_ref_conflict_message_never_contains_the_token() -> None:
    fake = FakeGitHub()

    async def go() -> None:
        async with _client(fake) as gh:
            c1 = await gh.commit_file(path="memory.json", content="1", message="m", parent=None)
            await gh.create_ref(STATE, c1)
            fake.fail_next(422, f"not a fast forward {TOKEN}", on=f"/git/refs/heads/{STATE}")
            await gh.update_ref(STATE, c1)

    with pytest.raises(MemoryConflictError) as info:
        asyncio.run(go())
    assert TOKEN not in str(info.value)
    assert "not a fast forward" in str(info.value)


def test_update_ref_on_a_missing_ref_is_a_conflict() -> None:
    fake = FakeGitHub()

    async def go() -> None:
        async with _client(fake) as gh:
            c1 = await gh.commit_file(path="memory.json", content="1", message="m", parent=None)
            await gh.update_ref(STATE, c1)

    with pytest.raises(MemoryConflictError):
        asyncio.run(go())
    assert fake.memory_json() is None


@pytest.mark.parametrize(
    "on", ["/git/trees", "/git/commits", "/git/refs", f"/git/refs/heads/{STATE}"]
)
def test_token_never_in_git_data_error_messages(on: str) -> None:
    fake = FakeGitHub()

    async def go() -> None:
        async with _client(fake) as gh:
            c1 = await gh.commit_file(path="memory.json", content="1", message="m", parent=None)
            await gh.create_ref(STATE, c1)
            fake.fail_next(500, f"boom {TOKEN}", on=on)
            c2 = await gh.commit_file(path="memory.json", content="2", message="m", parent=c1)
            await gh.create_ref("other", c2)
            await gh.update_ref(STATE, c2)

    with pytest.raises(GitHubError, match=r"failed \(500\)") as info:
        asyncio.run(go())
    assert TOKEN not in str(info.value)


# --- PR comments ----------------------------------------------------------------


def test_list_pr_comments_drops_bots_and_apimend_replies_and_sorts_by_time() -> None:
    fake = FakeGitHub(page_size=1)
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, "Approach looks off", kind="review", created_at="2026-11-21T03:00:00Z")
    fake.add_comment(
        1,
        "Use the helper here",
        kind="inline",
        path="app.py",
        line=4,
        created_at="2026-11-21T01:00:00Z",
    )
    fake.add_comment(1, "We're moving off AcmePay", created_at="2026-11-21T02:00:00Z")
    fake.add_comment(1, "Same time, later id", created_at="2026-11-21T01:00:00Z")
    fake.add_comment(1, "CI passed", bot=True)
    fake.add_comment(1, f"{REPLY_MARKER}\nUpdated as asked")
    fake.add_comment(1, "", kind="review")
    fake.add_comment(2, "another PR")

    async def go() -> list[ReviewComment]:
        async with _client(fake) as gh:
            return await gh.list_pr_comments(1)

    comments = asyncio.run(go())

    assert [(c.id, c.kind) for c in comments] == [
        (2, "inline"),
        (4, "comment"),
        (3, "comment"),
        (1, "review"),
    ]
    assert (comments[0].path, comments[0].line) == ("app.py", 4)
    assert comments[2].body == "We're moving off AcmePay"
    assert comments[2].author == "alice"
    assert comments[2].association == "COLLABORATOR"
    paths = {c.path for c in fake.calls}
    assert paths == {
        f"/repos/{fake.repo}/issues/1/comments",
        f"/repos/{fake.repo}/pulls/1/reviews",
        f"/repos/{fake.repo}/pulls/1/comments",
    }
    assert len(fake.calls) > 3  # followed pagination


def test_list_pr_comments_keeps_only_people_with_write_access() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    for association in ("OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE"):
        fake.add_comment(1, f"from {association}", association=association)
    fake.add_comment(1, "drive-by inline", kind="inline", path="a.py", line=1, association="NONE")
    fake.add_comment(1, "drive-by review", kind="review", association="CONTRIBUTOR")

    async def go() -> list[ReviewComment]:
        async with _client(fake) as gh:
            return await gh.list_pr_comments(1)

    comments = asyncio.run(go())

    assert [c.body for c in comments] == ["from OWNER", "from MEMBER", "from COLLABORATOR"]
    assert {"OWNER", "MEMBER", "COLLABORATOR"} == TRUSTED_ASSOCIATIONS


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


def _tip(repo: Path, ref: str = "apimend/x") -> str:
    return _git(repo, "rev-parse", ref).strip()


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
            sha=_tip(local_repo),
            token=TOKEN,
            server_url=remote_root.as_uri(),
        )
    )

    remote = remote_root / "acme" / "shop.git"
    assert _git(remote, "rev-parse", "refs/heads/apimend/x") == _git(
        local_repo, "rev-parse", "apimend/x"
    )


def test_push_branch_works_from_a_shallow_clone(tmp_path: Path, remote_root: Path) -> None:
    """actions/checkout clones with depth 1 by default; the remote already has the history."""
    remote = remote_root / "acme" / "shop.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    for n in ("1", "2"):
        (seed / "a.txt").write_text(n)
        _git(seed, "add", "a.txt")
        _git(seed, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", n)
    _git(seed, "push", "-q", str(remote), "main")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", "-b", "main", remote.as_uri(), str(clone))
    assert _git(clone, "rev-parse", "--is-shallow-repository").strip() == "true"
    (clone / "a.txt").write_text("fixed")
    _git(clone, "checkout", "-q", "-b", "apimend/x")
    _git(clone, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "fix")

    asyncio.run(
        push_branch(
            clone,
            repo="acme/shop",
            branch="apimend/x",
            sha=_tip(clone),
            token=TOKEN,
            server_url=remote_root.as_uri(),
        )
    )

    assert _git(remote, "rev-parse", "refs/heads/apimend/x") == _git(clone, "rev-parse", "HEAD")


def test_push_failure_message_never_contains_the_token(
    local_repo: Path, remote_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    tip = _tip(local_repo)

    async def failing(
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float = 60.0,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        failed = any(a.startswith("--force-with-lease") for a in argv)
        return CommandResult(
            argv=tuple(argv),
            returncode=1 if failed else 0,
            stdout="",
            stderr=f"fatal: bad header {encoded} {TOKEN}" if failed else "",
        )

    monkeypatch.setattr(sandbox, "run_command", failing)

    with pytest.raises(GitHubError, match="push of apimend/x failed") as info:
        asyncio.run(
            push_branch(local_repo, repo="acme/shop", branch="apimend/x", sha=tip, token=TOKEN)
        )
    assert TOKEN not in str(info.value)
    assert encoded not in str(info.value)


def test_push_rejects_an_existing_remote_branch(local_repo: Path, remote_root: Path) -> None:
    url = remote_root.as_uri()
    asyncio.run(
        push_branch(
            local_repo,
            repo="acme/shop",
            branch="apimend/x",
            sha=_tip(local_repo),
            token=TOKEN,
            server_url=url,
        )
    )
    (local_repo / "a.txt").write_text("b\n")
    _git(local_repo, "checkout", "-q", "apimend/x")
    _git(local_repo, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qam", "2")

    with pytest.raises(GitHubError, match="apimend/x already exists on acme/shop"):
        asyncio.run(
            push_branch(
                local_repo,
                repo="acme/shop",
                branch="apimend/x",
                sha=_tip(local_repo),
                token=TOKEN,
                server_url=url,
            )
        )


def test_push_token_is_not_in_argv(local_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[tuple[str, ...], dict[str, str]]] = []
    tip = _tip(local_repo)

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

    asyncio.run(push_branch(local_repo, repo="acme/shop", branch="apimend/x", sha=tip, token=TOKEN))

    # init + copy into the staging repo carry no token; only the last push does.
    assert all(not any(k.startswith("GIT_CONFIG_VALUE") for k in e) for _, e in seen[:-1])
    argv, env = seen[-1]
    assert argv == (
        "git",
        "push",
        "--no-verify",
        "--force-with-lease=refs/heads/apimend/x:",
        "https://github.com/acme/shop.git",
        f"{tip}:refs/heads/apimend/x",
    )
    assert not any(TOKEN in a for a in argv)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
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


def _env_dump_hook(hooks_dir: Path, dump: Path) -> None:
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook = hooks_dir / "pre-push"
    hook.write_text(f'#!/bin/sh\nenv > "{dump}"\n')
    hook.chmod(0o755)


def test_push_never_runs_the_repos_hooks_with_the_token(
    local_repo: Path, remote_root: Path, tmp_path: Path
) -> None:
    dump = tmp_path / "hook-env.txt"
    _env_dump_hook(local_repo / ".git" / "hooks", dump)

    asyncio.run(
        push_branch(
            local_repo,
            repo="acme/shop",
            branch="apimend/x",
            sha=_tip(local_repo),
            token=TOKEN,
            server_url=remote_root.as_uri(),
        )
    )

    assert not dump.exists() or TOKEN not in dump.read_text()
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert not dump.exists() or encoded not in dump.read_text()


def test_push_ignores_global_git_config(
    local_repo: Path, remote_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    dump = tmp_path / "hook-env.txt"
    _env_dump_hook(home / "hooks", dump)
    (home / ".gitconfig").write_text(f"[core]\n\thooksPath = {home / 'hooks'}\n")
    monkeypatch.setenv("HOME", str(home))

    asyncio.run(
        push_branch(
            local_repo,
            repo="acme/shop",
            branch="apimend/x",
            sha=_tip(local_repo),
            token=TOKEN,
            server_url=remote_root.as_uri(),
        )
    )

    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert not dump.exists() or encoded not in dump.read_text()
