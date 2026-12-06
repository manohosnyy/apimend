from __future__ import annotations

import asyncio
import base64
from typing import Any

import pytest
from github_fake import API_URL, FakeGitHub
from structlog.testing import capture_logs

from apimend.models import PRMeta, ReplyMeta, ReviewComment
from apimend.tools.github import (
    REPLY_MARKER,
    REPLY_PREFIX,
    GitHubClient,
    PullInfo,
    parse_event,
    parse_meta,
    parse_reply_meta,
    render_meta,
    render_reply_meta,
    scrub_token,
)

TOKEN = "ghs_FAKEtoken0123456789"
META = PRMeta(release="r", run_id="r1", action="draft_pr", change_ids=["p/r/x"])
BOT = "apimend[bot]"


def _client(fake: FakeGitHub) -> GitHubClient:
    return GitHubClient(fake.repo, TOKEN, api_url=API_URL, transport=fake.transport)


def _comment_payload(body: str = "/apimend fix do it") -> dict[str, Any]:
    return {
        "action": "created",
        "issue": {"number": 7, "pull_request": {"url": "x"}},
        "comment": {
            "id": 55,
            "body": body,
            "author_association": "COLLABORATOR",
            "user": {"login": "alice", "type": "User"},
        },
    }


def _unanswered(fake: FakeGitHub, number: int = 1, replier: str = BOT) -> list[ReviewComment]:
    async def go() -> list[ReviewComment]:
        async with _client(fake) as gh:
            return await gh.unanswered_comments(number, replier=replier)

    return asyncio.run(go())


def _reply(*answered: int, run_id: str = "r1") -> str:
    return f"Done.\n{render_reply_meta(ReplyMeta(run_id=run_id, answered=list(answered)))}"


def test_parse_event_issue_comment_on_pr() -> None:
    event = parse_event(_comment_payload())

    assert event is not None
    assert (event.pr, event.author, event.association, event.user_type) == (
        7,
        "alice",
        "COLLABORATOR",
        "User",
    )
    assert (event.comment_id, event.body) == (55, "/apimend fix do it")


def test_parse_event_ignores_issue_comment_on_issue() -> None:
    payload = _comment_payload()
    del payload["issue"]["pull_request"]

    assert parse_event(payload) is None


def test_parse_event_review_submitted() -> None:
    payload = {
        "action": "submitted",
        "pull_request": {"number": 9},
        "review": {
            "id": 12,
            "body": None,
            "author_association": "OWNER",
            "user": {"login": "bob", "type": "User"},
        },
    }

    event = parse_event(payload)

    assert event is not None
    assert (event.pr, event.author, event.comment_id, event.body) == (9, "bob", 12, "")


def test_parse_event_unknown_payload_is_none() -> None:
    assert parse_event({"action": "opened", "pull_request": {"number": 1}}) is None
    assert parse_event({}) is None
    assert (
        parse_event(
            {
                "action": "created",
                "issue": {"number": 1, "pull_request": {"url": "x"}},
                "comment": "nope",
            }
        )
        is None
    )


def test_get_pull_reads_head_and_base() -> None:
    fake = FakeGitHub()
    fake.add_item(body="text", labels=("apimend", "bug"))
    fake.set_pull(1, head_ref="apimend/r1", head_sha="a" * 40, head_repo="fork/shop")

    async def go() -> PullInfo:
        async with _client(fake) as gh:
            return await gh.get_pull(1)

    pull = asyncio.run(go())

    assert pull == PullInfo(
        number=1,
        state="open",
        head_ref="apimend/r1",
        head_sha="a" * 40,
        head_repo="fork/shop",
        base_ref="main",
        base_repo="acme/shop",
        labels=["apimend", "bug"],
        body="text",
        author=BOT,
    )


def test_get_pull_deleted_fork_has_empty_head_repo() -> None:
    fake = FakeGitHub()
    fake.add_item(body="")
    fake.set_pull(1, head_ref="b", head_sha="c" * 40)

    async def go() -> PullInfo:
        async with _client(fake) as gh:
            return await gh.get_pull(1)

    assert asyncio.run(go()).head_repo == ""


def test_unanswered_comments_excludes_answered_ids() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, "/apimend fix one")  # 1
    fake.add_comment(1, "/apimend fix two")  # 2
    fake.add_comment(1, _reply(1), bot=True, author=BOT)  # 3
    fake.add_comment(1, "/apimend fix three")  # 4

    got = _unanswered(fake)

    assert [c.id for c in got] == [2, 4]
    assert all(c.created_at for c in got)


def test_answered_ids_are_excluded_even_if_newer() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, _reply(3), bot=True, author=BOT)  # 1
    fake.add_comment(1, "/apimend fix early")  # 2
    fake.add_comment(1, "/apimend fix late", created_at="2026-12-01T00:00:00Z")  # 3

    assert [c.id for c in _unanswered(fake)] == [2]


def test_human_comment_with_marker_does_not_hide_requests() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, "/apimend fix one")  # 1
    fake.add_comment(1, _reply(1))  # 2: a COLLABORATOR (alice) quoting the marker

    assert [c.id for c in _unanswered(fake)] == [1]


def test_marker_from_another_bot_is_not_a_reply() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, "/apimend fix one")  # 1
    fake.add_comment(1, _reply(1), bot=True)  # 2: ci-bot[bot], not the PR author

    assert [c.id for c in _unanswered(fake)] == [1]


def test_post_reply_ends_with_marker() -> None:
    fake = FakeGitHub()
    fake.add_item(body="x")
    meta = ReplyMeta(run_id="r9", answered=[4, 5])

    async def go() -> int:
        async with _client(fake) as gh:
            return await gh.post_reply(1, "Pushed a fix.", meta)

    comment_id = asyncio.run(go())

    sent = fake.writes[-1]
    assert sent.path == "/repos/acme/shop/issues/1/comments"
    body = sent.json["body"]
    assert body.startswith("Pushed a fix.")
    assert body.splitlines()[-1] == render_reply_meta(meta)
    assert comment_id == 1
    assert fake.comments[0]["user"]["login"] == BOT
    assert parse_reply_meta(body) == meta


def test_reply_meta_round_trip_and_bare_marker() -> None:
    meta = ReplyMeta(run_id="a-->b<c>", answered=[1, 2])

    rendered = render_reply_meta(meta)

    assert rendered.startswith(REPLY_PREFIX)
    assert rendered.count("-->") == 1
    assert parse_reply_meta(f"text\n{rendered}") == meta
    assert parse_reply_meta(REPLY_MARKER) == ReplyMeta(run_id="", answered=[])
    assert parse_reply_meta("no marker") is None


def test_parse_reply_meta_treats_text_as_untrusted() -> None:
    assert parse_reply_meta(f"{REPLY_PREFIX} {{not json}} -->") is None
    assert parse_reply_meta(f'{REPLY_PREFIX} {{"run_id": 1, "answered": "x"}} -->') is None
    # A marker apimend would never write (render refuses it), as anyone could post it.
    big = f'{REPLY_PREFIX} {{"run_id":"{"x" * 500}","answered":{list(range(500))}}} -->'

    got = parse_reply_meta(big)

    assert got is not None
    assert len(got.run_id) == 64
    assert got.answered == list(range(100))
    nested = f'{REPLY_PREFIX} {{"run_id":"","answered":' + "[" * 30000 + "]" * 30000 + "} -->"
    assert parse_reply_meta(nested) is None
    assert parse_reply_meta(f'{REPLY_PREFIX} {{"run_id":"{"x" * 5000}","answered":[]}} -->') is None
    last_wins = f"{render_reply_meta(ReplyMeta(run_id='a', answered=[1]))}\n{REPLY_MARKER}"
    assert parse_reply_meta(last_wins) == ReplyMeta(run_id="", answered=[])


def test_render_reply_meta_refuses_what_parse_would_cut() -> None:
    fits = ReplyMeta(run_id="r" * 64, answered=list(range(10**11, 10**11 + 100)))
    assert parse_reply_meta(render_reply_meta(fits)) == fits
    with pytest.raises(ValueError, match="reply marker"):
        render_reply_meta(ReplyMeta(run_id="r", answered=list(range(101))))
    with pytest.raises(ValueError, match="reply marker"):
        render_reply_meta(ReplyMeta(run_id="r" * 65, answered=[]))


def test_list_pr_comments_still_skips_json_reply_markers() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, "real feedback")
    fake.add_comment(1, _reply(1))

    async def go() -> list[ReviewComment]:
        async with _client(fake) as gh:
            return await gh.list_pr_comments(1)

    assert [c.id for c in asyncio.run(go())] == [1]


def test_parse_meta_survives_nested_and_oversized_json() -> None:
    nested = '<!-- apimend:meta {"a":' + "[" * 30000 + "]" * 30000 + "} -->"
    huge = '<!-- apimend:meta {"release":"' + "x" * 70000 + '"} -->'

    assert parse_meta(nested) is None
    assert parse_meta(huge) is None


def test_deep_nesting_under_the_length_guard_hits_the_recursion_limit() -> None:
    # About 4 KB: under both size guards, so json.loads itself must give up.
    deep = "[" * 2000 + "]" * 2000
    meta = f'<!-- apimend:meta {{"a":{deep}}} -->'
    reply = f'{REPLY_PREFIX} {{"run_id":"","answered":{deep}}} -->'
    assert len(reply) < 4096

    assert parse_meta(meta) is None
    assert parse_reply_meta(reply) is None


def test_parse_meta_reads_a_pr_with_hundreds_of_changes() -> None:
    ids = [f"acmepay/acmepay-2026-11-01/change-number-{n:04d}" for n in range(400)]
    meta = PRMeta(release="r", run_id="r1", action="draft_pr", change_ids=ids)
    rendered = render_meta(meta)
    assert len(rendered) > 16384

    assert parse_meta(f"Body.\n\n{rendered}") == meta


def test_parse_event_only_created_comments_and_submitted_reviews() -> None:
    edited = _comment_payload()
    edited["action"] = "edited"
    dismissed = {
        "action": "dismissed",
        "pull_request": {"number": 9},
        "review": {"id": 1, "user": {"login": "b", "type": "User"}},
    }

    assert parse_event(edited) is None
    assert parse_event(dismissed) is None


def test_parse_event_ignores_pull_request_review_comment() -> None:
    payload = {
        "action": "created",
        "pull_request": {"number": 3},
        "comment": {"id": 1, "body": "x", "user": {"login": "a", "type": "User"}},
    }

    assert parse_event(payload) is None


def test_empty_replier_never_matches_a_reply() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_meta(META))
    fake.add_comment(1, "/apimend fix one")  # 1
    fake.add_comment(1, _reply(1), author="")  # 2: no usable login

    assert [c.id for c in _unanswered(fake, replier="")] == [1]


# --- write access (the commenter's permission, not their association) ---------------


def _has_write(fake: FakeGitHub, *logins: str) -> list[bool]:
    async def go() -> list[bool]:
        async with _client(fake) as gh:
            return [await gh.has_write_access(login) for login in logins]

    return asyncio.run(go())


def _permission_gets(fake: FakeGitHub) -> list[str]:
    return [c.path for c in fake.calls if c.path.endswith("/permission")]


def test_has_write_access_reads_the_permission_field() -> None:
    fake = FakeGitHub()
    fake.set_permission("reader", "read")
    fake.set_permission("nobody", "none")
    fake.set_permission("admin", "admin")
    fake.set_permission("maintainer", "write", role_name="maintain")

    got = _has_write(fake, "alice", "reader", "nobody", "admin", "maintainer")

    assert got == [True, False, False, True, True]
    assert _permission_gets(fake)[0] == "/repos/acme/shop/collaborators/alice/permission"


def test_has_write_access_ignores_role_name() -> None:
    fake = FakeGitHub()
    fake.set_permission("triager", "read", role_name="write")

    assert _has_write(fake, "triager") == [False]


def test_has_write_access_asks_once_per_login() -> None:
    fake = FakeGitHub()

    assert _has_write(fake, "alice", "alice", "bob", "alice") == [True, True, True, True]
    assert len(_permission_gets(fake)) == 2


def test_has_write_access_quotes_the_login() -> None:
    fake = FakeGitHub()

    assert _has_write(fake, "dependabot[bot]") == [True]
    assert fake.raw_paths[-1].endswith("/collaborators/dependabot%5Bbot%5D/permission")


def test_has_write_access_fails_closed() -> None:
    fake = FakeGitHub()
    fake.set_permission("gone", 404)
    fake.set_permission("blocked", 403)
    fake.set_permission("odd", {"permission": 7})
    fake.set_permission("list", ["write"])

    with capture_logs() as logs:
        got = _has_write(fake, "", "ghost", "gone", "blocked", "odd", "list")

    assert got == [False] * 6
    assert len(_permission_gets(fake)) == 4  # no request for an empty login or ghost
    warnings = [log for log in logs if log["log_level"] == "warning"]
    assert len(warnings) == 6
    assert TOKEN not in repr(logs)


def test_write_access_tells_unknown_from_no_access() -> None:
    """F2: None when GitHub could not answer (an error or a malformed answer), False for
    a known non-writer, an empty login or ghost; cached per login like has_write_access."""
    fake = FakeGitHub()
    fake.set_permission("reader", "read")
    fake.set_permission("gone", 404)
    fake.set_permission("blocked", 403)
    fake.set_permission("odd", {"permission": 7})

    async def go() -> list[bool | None]:
        async with _client(fake) as gh:
            logins = ["alice", "reader", "", "ghost", "gone", "blocked", "odd", "blocked"]
            return [await gh.write_access(login) for login in logins]

    with capture_logs() as logs:
        got = asyncio.run(go())

    assert got == [True, False, False, False, None, None, None, None]
    assert len(_permission_gets(fake)) == 5
    assert TOKEN not in repr(logs)


def test_scrub_token_removes_the_raw_and_basic_auth_forms() -> None:
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()

    assert scrub_token(f"a {TOKEN} b {encoded} c", TOKEN) == "a *** b *** c"
    assert scrub_token("nothing here", "") == "nothing here"
