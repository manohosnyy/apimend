"""Feature routing helpers (`orchestrator/features.py`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.orchestrator.features import feature_branch, split_manifest
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Adoption, Change, Manifest
from apimend.tools.github import GitHubClient
from apimend.tools.sandbox import run_git

PROVIDERS = Path(__file__).resolve().parents[2] / "src" / "apimend" / "registry" / "providers"
ACMEPAY = PROVIDERS / "acmepay" / "acmepay-2026-11-01.yaml"
RELEASE = "acmepay-2026-11-01"
T = TypeVar("T")


def _change(
    base: Change, slug: str, adoption: Adoption | None = None, feature: bool = True
) -> Change:
    return base.model_copy(
        update={
            "id": f"acmepay/2026-11-01/{slug}",
            "category": "feature" if feature else "breaking",
            "adoption": adoption,
        }
    )


def _manifest(*changes: Change) -> Manifest:
    return load_manifest(ACMEPAY).model_copy(update={"changes": list(changes)})


@pytest.fixture
def base() -> Change:
    return load_manifest(ACMEPAY).changes[0]


def test_split_keeps_replaces_features_with_migrations(base: Change) -> None:
    breaking = _change(base, "a-break", feature=False)
    replaces = _change(
        base,
        "b-replaces",
        Adoption(suggest_when="w", benefit="b", replaces="acmepay/2026-11-01/a-break"),
    )
    plain = _change(base, "c-plain", Adoption(suggest_when="w", benefit="b"))
    bare = _change(base, "d-bare")

    migrations, features = split_manifest(_manifest(breaking, replaces, plain, bare))

    assert migrations is not None
    assert features is not None
    assert [c.id.split("/")[-1] for c in migrations.changes] == ["a-break", "b-replaces"]
    assert [c.id.split("/")[-1] for c in features.changes] == ["c-plain", "d-bare"]
    assert features.release == migrations.release
    assert features.provider == migrations.provider


def test_split_without_features_returns_none(base: Change) -> None:
    migrations, features = split_manifest(_manifest(_change(base, "a-break", feature=False)))

    assert migrations is not None
    assert features is None


def test_split_with_only_features_has_no_migration_manifest(base: Change) -> None:
    migrations, features = split_manifest(_manifest(_change(base, "c-plain")))

    assert migrations is None
    assert features is not None


def _with_gh(fake: FakeGitHub, fn: Callable[[GitHubClient], Awaitable[T]]) -> T:
    async def go() -> T:
        async with GitHubClient(
            fake.repo, "ghs_FAKEtoken0123456789", api_url=API_URL, transport=fake.transport
        ) as gh:
            return await fn(gh)

    return asyncio.run(go())


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")

    async def init() -> None:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )

    asyncio.run(init())
    return repo


def test_feature_branch_is_the_plain_name_when_free(git_repo: Path) -> None:
    branch = _with_gh(FakeGitHub(), lambda gh: feature_branch(gh, git_repo, RELEASE))

    assert branch == f"apimend/{RELEASE}-features"


def test_feature_branch_takes_first_free_suffix(git_repo: Path) -> None:
    fake = FakeGitHub()
    asyncio.run(run_git(["branch", f"apimend/{RELEASE}-features"], cwd=git_repo))
    fake.refs[f"apimend/{RELEASE}-features-r2"] = "0" * 40

    branch = _with_gh(fake, lambda gh: feature_branch(gh, git_repo, RELEASE))

    assert branch == f"apimend/{RELEASE}-features-r3"


def test_feature_branch_skips_a_name_taken_only_on_github(git_repo: Path) -> None:
    fake = FakeGitHub()
    fake.refs[f"apimend/{RELEASE}-features"] = "0" * 40

    branch = _with_gh(fake, lambda gh: feature_branch(gh, git_repo, RELEASE))

    assert branch == f"apimend/{RELEASE}-features-r2"
