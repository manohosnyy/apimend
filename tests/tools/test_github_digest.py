from __future__ import annotations

import asyncio

from github_fake import API_URL, FakeGitHub

from apimend.models import DigestEntry, DigestIssue, DigestState, PRMeta
from apimend.tools.github import (
    DIGEST_PREFIX,
    DIGEST_TITLE,
    GitHubClient,
    parse_digest_meta,
    render_digest_meta,
    render_meta,
)

TOKEN = "ghs_FAKEtoken0123456789"
META = PRMeta(release="r", run_id="r1", action="draft_pr", change_ids=["p/r/x"])


def _entry(summary: str = "adds a thing") -> DigestEntry:
    return DigestEntry(
        change_id="p/r/x",
        provider="p",
        release="r",
        published="2026-11-01",
        change_digest="d1",
        summary=summary,
        benefit="faster",
        suggest_when="you list items",
        first_seen_run="r1",
    )


STATE = DigestState(number=3, entries=[_entry()])


def _client(fake: FakeGitHub) -> GitHubClient:
    return GitHubClient(fake.repo, TOKEN, api_url=API_URL, transport=fake.transport)


def test_digest_meta_round_trips_and_escapes() -> None:
    state = DigestState(entries=[_entry("a <b> & --> c")])
    block = render_digest_meta(state)
    assert block.startswith(DIGEST_PREFIX)
    assert DIGEST_TITLE == "API opportunities (apimend)"
    inner = block.removeprefix(DIGEST_PREFIX).removesuffix(" -->")
    assert not any(ch in inner for ch in "<>&")
    assert parse_digest_meta(f"human text\n{block}\n") == state


def test_parse_digest_meta_last_block_wins() -> None:
    first = render_digest_meta(DigestState(entries=[]))
    assert parse_digest_meta(f"{first}\n{render_digest_meta(STATE)}") == STATE
    assert parse_digest_meta(None) is None
    assert parse_digest_meta("no block") is None


def test_parse_digest_meta_untrusted() -> None:
    assert parse_digest_meta(f"{DIGEST_PREFIX}{{not json}} -->") is None
    assert parse_digest_meta(f'{DIGEST_PREFIX}{{"entries":"x"}} -->') is None
    deep = '{"a":' * 2000 + "1" + "}" * 2000
    assert parse_digest_meta(f"{DIGEST_PREFIX}{deep} -->") is None
    big = '{"entries":[],"x":"' + "a" * 130_000 + '"}'
    assert parse_digest_meta(f"{DIGEST_PREFIX}{big} -->") is None


def test_tracked_and_digest_reads_both_from_one_listing() -> None:
    fake = FakeGitHub()
    fake.add_item(body=f"pr\n{render_meta(META)}")
    fake.add_item(body=f"digest\n{render_digest_meta(STATE)}", kind="issue")
    fake.add_item(body=f"a PR with a digest block\n{render_digest_meta(STATE)}")

    async def go() -> None:
        async with _client(fake) as gh:
            tracked, digests = await gh.tracked_and_digest()
        assert [t.number for t in tracked] == [1]
        assert [d.number for d in digests] == [2]
        d = digests[0]
        assert d.digest == STATE
        assert d.state == "open"
        assert d.url == "https://github.test/acme/shop/issues/2"
        assert d.body == fake.items[1]["body"]

    asyncio.run(go())
    assert len([c for c in fake.calls if c.method == "GET"]) == 1


def test_list_tracked_ignores_digest_issues() -> None:
    fake = FakeGitHub()
    fake.add_item(body=render_digest_meta(STATE), kind="issue")
    fake.add_item(body=render_meta(META), kind="issue", state="closed")

    async def go() -> list[int]:
        async with _client(fake) as gh:
            return [t.number for t in await gh.list_tracked()]

    assert asyncio.run(go()) == [2]


def test_update_issue_body_patches_only_the_body() -> None:
    fake = FakeGitHub()
    fake.add_item(body="old", kind="issue")

    async def go() -> None:
        async with _client(fake) as gh:
            await gh.update_issue_body(1, "new body")

    asyncio.run(go())
    assert fake.items[0]["body"] == "new body"
    (call,) = fake.writes
    assert (call.method, call.path) == ("PATCH", "/repos/acme/shop/issues/1")
    assert call.json == {"body": "new body"}


def test_unreadable_digest_issue_is_listed_with_no_state() -> None:
    fake = FakeGitHub()
    fake.add_item(body=f"junk\n{DIGEST_PREFIX}{{not json}} -->", kind="issue")
    fake.add_item(body=f"junk\n{DIGEST_PREFIX}{{not json}} -->", kind="issue", state="closed")
    fake.add_item(body="a plain labelled issue", kind="issue")
    fake.add_item(body=f"{DIGEST_PREFIX}{{x}} -->")  # a PR is never a digest issue

    async def go() -> list[DigestIssue]:
        async with _client(fake) as gh:
            return (await gh.tracked_and_digest())[1]

    digests = asyncio.run(go())
    assert [(d.number, d.state, d.digest) for d in digests] == [
        (1, "open", None),
        (2, "closed", None),
    ]


def test_titled_digest_issue_without_block_is_listed_unreadable() -> None:
    """F1: a person deleted the block. The labelled issue with the digest title is still
    the digest issue (digest None); another title without the prefix is not."""
    fake = FakeGitHub()
    fake.add_item(body="A human removed the block.", kind="issue")["title"] = DIGEST_TITLE
    fake.add_item(body="plain text", kind="issue")["title"] = "Something else"
    fake.add_item(body="plain text")["title"] = DIGEST_TITLE  # a PR is never one
    quoting = fake.add_item(body=f"see {DIGEST_PREFIX}{{x}} -->", kind="issue")
    quoting["title"] = "Docs"

    async def go() -> list[DigestIssue]:
        async with _client(fake) as gh:
            return (await gh.tracked_and_digest())[1]

    digests = asyncio.run(go())
    assert [(d.number, d.title, d.digest) for d in digests] == [
        (1, DIGEST_TITLE, None),
        (4, "Docs", None),
    ]
