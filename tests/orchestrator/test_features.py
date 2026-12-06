"""Feature routing helpers (`orchestrator/features.py`)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TypeVar

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.models import (
    CallSite,
    Decision,
    ImpactReport,
    OperationRef,
    Patch,
    RunState,
    SiteOutcome,
)
from apimend.orchestrator.features import (
    digest_entries,
    feature_branch,
    opportunities_for,
    split_manifest,
    to_digest,
)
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


# --- routing, digest entries and piggyback notes ------------------------------------

CHARGES = OperationRef(method="POST", path="/v1/charges")


def _impact(change_id: str, *lines: int) -> ImpactReport:
    sites = [
        CallSite(file="app.py", line=n, column=1, client="requests", operation=CHARGES)
        for n in lines
    ]
    return ImpactReport(change_id=change_id, call_sites=sites)


def test_to_digest_lists_issue_and_pr_candidates_in_the_digest() -> None:
    decisions = [
        Decision(change_id="a", action="pr", reasons=["adoption `pr`: feature pass"]),
        Decision(change_id="b", action="issue", reasons=["autonomy `issue`"]),
        Decision(change_id="c", action="skip", reasons=["feature not used here"]),
        Decision(change_id="d", action="report", reasons=["autonomy `report`"]),
    ]

    routed = to_digest(decisions)

    assert [(d.change_id, d.action) for d in routed] == [
        ("a", "digest"),
        ("b", "digest"),
        ("c", "skip"),
        ("d", "report"),
    ]
    assert routed[0].reasons == [
        "adoption `pr`: feature pass",
        "no feature PR: listed in the digest",
    ]


def test_digest_entries_fit_the_digest_caps(base: Change) -> None:
    long = "word " * 100 + "\nsecond line"
    plain = _change(base, "no-adoption").model_copy(update={"summary": long})
    manifest = _manifest(plain)
    state = RunState(repo=Path("."), impacts=[_impact(plain.id, *range(1, 15), 3)])

    [entry] = digest_entries(
        state, manifest, [Decision(change_id=plain.id, action="digest")], "run-1"
    )

    assert len(entry.summary) == 240
    assert "\n" not in entry.summary
    assert entry.benefit == entry.summary  # no adoption block: the summary
    assert entry.suggest_when == ""
    assert entry.sites == [f"app.py:{n}" for n in range(1, 11)]
    assert (entry.published, entry.first_seen_run) == ("2026-10-15", "run-1")


def test_opportunities_match_applied_sites_only_and_skip_skipped(base: Change) -> None:
    near = _change(base, "near", Adoption(suggest_when="w", benefit="faster"))
    far = _change(base, "far", Adoption(suggest_when="w", benefit="b"))
    off = _change(base, "off", Adoption(suggest_when="w", benefit="b"))
    manifest = _manifest(near, far, off)
    state = RunState(
        repo=Path("."),
        impacts=[_impact(near.id, 3), _impact(far.id, 9), _impact(off.id, 3)],
    )
    patch = Patch(
        diff="d",
        outcomes=[
            SiteOutcome(change_id="m", file="app.py", line=3, column=1, status="applied"),
            SiteOutcome(change_id="m", file="app.py", line=9, column=1, status="unresolved"),
        ],
    )
    decisions = [
        Decision(change_id=near.id, action="digest"),
        Decision(change_id=far.id, action="digest"),
        Decision(change_id=off.id, action="skip"),
    ]

    [note] = opportunities_for(patch, state, manifest, decisions)

    assert (note.change_id, note.benefit) == (near.id, "faster")
