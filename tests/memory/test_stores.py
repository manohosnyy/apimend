from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.errors import MemoryConflictError, MemoryStoreError
from apimend.memory.branch_store import BranchStore
from apimend.memory.local_store import LocalStore
from apimend.memory.store import Snapshot, parse_memory
from apimend.models import RepoMemory
from apimend.models.memory import ItemRecord
from apimend.tools.github import GitHubClient

STATE = "apimend/state"


def _client(fake: FakeGitHub) -> GitHubClient:
    return GitHubClient(
        fake.repo, "ghs_FAKEtoken0123456789", api_url=API_URL, transport=fake.transport
    )


def _mem(*numbers: int) -> RepoMemory:
    return RepoMemory(
        items={
            str(n): ItemRecord(
                number=n,
                kind="pull_request",
                state="open",
                merged=False,
                url=f"https://github.com/acme/shop/pull/{n}",
                release="acmepay-2026-11-01",
                action="draft_pr",
                change_ids=["acmepay/2026-11-01/charges-source-renamed"],
            )
            for n in numbers
        }
    )


def test_branch_store_first_save_creates_orphan_branch_then_updates() -> None:
    fake = FakeGitHub()

    async def go() -> tuple[Snapshot, Snapshot, Snapshot | None, Snapshot | None]:
        async with _client(fake) as gh:
            store = BranchStore(gh, run_id="r1")
            before = await store.load()
            first = await store.save(_mem(1), base=None)
            second = await store.save(_mem(1, 2), base=first)
            return first, second, before, await store.load()

    first, second, before, loaded = asyncio.run(go())

    assert before is None
    assert loaded == second
    assert loaded is not None
    assert set(loaded.memory.items) == {"1", "2"}
    assert fake.commit_parents(second.revision) == [first.revision]
    assert fake.commit_parents(first.revision) == []
    text = fake.memory_json()
    assert text is not None
    assert text.endswith("}\n")
    assert '\n  "version": 1' in text


def test_branch_store_stale_base_is_a_conflict() -> None:
    fake = FakeGitHub()

    async def go() -> None:
        async with _client(fake) as gh:
            store = BranchStore(gh, run_id="r1")
            a = await store.save(_mem(1), base=None)
            await store.save(_mem(2), base=a)
            with pytest.raises(MemoryConflictError):
                await store.save(_mem(3), base=a)
            with pytest.raises(MemoryConflictError):
                await store.save(_mem(3), base=None)

    asyncio.run(go())


@pytest.mark.parametrize(
    "text",
    ["{not json", '{"version": 99, "items": {}}', '{"version": 1, "items": 3}'],
)
def test_corrupt_memory_raises_with_revision_and_can_be_replaced(text: str) -> None:
    fake = FakeGitHub()

    async def go() -> tuple[str, Snapshot]:
        async with _client(fake) as gh:
            seed = await gh.commit_file(path="memory.json", content=text, message="m", parent=None)
            await gh.create_ref(STATE, seed)
            store = BranchStore(gh, run_id="r")
            with pytest.raises(MemoryStoreError) as err:
                await store.load()
            revision = err.value.revision
            assert revision == seed
            assert revision is not None
            return seed, await store.save(_mem(1), base=Snapshot(RepoMemory(), revision))

    seed, saved = asyncio.run(go())

    assert fake.commit_parents(saved.revision) == [seed]
    assert fake.memory_json() == _mem(1).model_dump_json(indent=2) + "\n"


def test_missing_memory_file_raises_with_branch_sha() -> None:
    fake = FakeGitHub()

    async def go() -> str:
        async with _client(fake) as gh:
            seed = await gh.commit_file(path="other.txt", content="x", message="m", parent=None)
            await gh.create_ref(STATE, seed)
            with pytest.raises(MemoryStoreError) as err:
                await BranchStore(gh, run_id="r").load()
            assert err.value.revision == seed
            return seed

    asyncio.run(go())


@pytest.mark.parametrize(
    "payload",
    [
        [{"type": "file", "name": "a"}],  # a directory listing
        {"type": "file", "encoding": "base64", "content": "abc"},  # not base64
        {"type": "file", "encoding": "none", "content": ""},  # a file over 1 MB
    ],
)
def test_malformed_memory_file_is_a_store_error_with_revision(payload: object) -> None:
    fake = FakeGitHub()

    async def go() -> str:
        async with _client(fake) as gh:
            seed = await gh.commit_file(path="memory.json", content="{}", message="m", parent=None)
            await gh.create_ref(STATE, seed)
            fake.contents_payload = payload
            with pytest.raises(MemoryStoreError) as err:
                await BranchStore(gh, run_id="r").load()
            assert err.value.revision == seed
            return seed

    asyncio.run(go())


def test_parse_memory_errors_do_not_echo_stored_text() -> None:
    with pytest.raises(MemoryStoreError) as err:
        parse_memory('{"version": 1, "items": {"1": {"url": "sk_live_SECRET"}}}')

    assert "sk_live_SECRET" not in str(err.value)


def test_local_store_round_trip_and_conflict(tmp_path: Path) -> None:
    path = tmp_path / ".apimend" / "state.json"

    async def go() -> None:
        store = LocalStore(path)
        assert await store.load() is None
        first = await store.save(_mem(1), base=None)
        assert first.revision == "1"
        assert await store.load() == first
        second = await store.save(_mem(1, 2), base=first)
        assert second.revision == "2"
        with pytest.raises(MemoryConflictError):
            await store.save(_mem(3), base=first)
        with pytest.raises(MemoryConflictError):
            await store.save(_mem(3), base=None)
        loaded = await store.load()
        assert loaded == second

    asyncio.run(go())

    document = json.loads(path.read_text())
    assert document["revision"] == 2
    assert set(document["memory"]["items"]) == {"1", "2"}
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_local_store_corrupt_file_raises_and_is_replaced_by_its_revision(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"revision": 4, "memory": {"version": 99, "items": {}}}))

    async def go() -> Snapshot:
        store = LocalStore(path)
        with pytest.raises(MemoryStoreError) as err:
            await store.load()
        assert err.value.revision == "4"
        with pytest.raises(MemoryStoreError):
            await store.save(_mem(1), base=None)
        return await store.save(_mem(1), base=Snapshot(RepoMemory(), "4"))

    assert asyncio.run(go()).revision == "5"


@pytest.mark.parametrize(
    "text", ["{nope", "[1]", '{"memory": {}}', '{"revision": "x", "memory": {}}']
)
def test_local_store_garbage_file_is_replaced_via_corrupt_revision(
    tmp_path: Path, text: str
) -> None:
    path = tmp_path / "state.json"
    path.write_text(text)

    async def go() -> Snapshot | None:
        store = LocalStore(path)
        with pytest.raises(MemoryStoreError) as err:
            await store.load()
        assert err.value.revision == "corrupt"
        with pytest.raises(MemoryStoreError):
            await store.save(_mem(1), base=None)
        saved = await store.save(_mem(1), base=Snapshot(RepoMemory(), "corrupt"))
        assert await store.load() == saved
        with pytest.raises(MemoryConflictError):
            await store.save(_mem(2), base=Snapshot(RepoMemory(), "corrupt"))
        return saved

    assert asyncio.run(go()) is not None


def test_local_store_unreadable_file_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("[1]")

    with pytest.raises(MemoryStoreError):
        asyncio.run(LocalStore(path).load())
