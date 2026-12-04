"""S3 acceptance, offline: GitHub mode on a git copy of the sample repo.

GitHub is `FakeGitHub` (in-memory REST API) and pushes go to a local bare repo.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from github_fake import API_URL, FakeGitHub

from apimend.config import ApimendConfig
from apimend.errors import GitHubError
from apimend.models import Autonomy, PRMeta
from apimend.orchestrator.github_run import GitHubTarget, RunResult, run_github
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.tools.github import parse_meta, render_meta
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"
WEBHOOK_CHANGE = "acmepay/2026-11-01/webhook-charge-source-renamed"
BRANCH = "apimend/acmepay-2026-11-01"
TOKEN = "ghs_FAKEtoken0123456789"


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    root = tmp_path / "remote"
    (root / "acme").mkdir(parents=True)
    _git(root / "acme", "init", "-q", "--bare", "shop.git")
    return root


def _run(
    repo: Path,
    python: Path,
    fake: FakeGitHub,
    remote: Path,
    *,
    autonomy: Autonomy = "draft_pr",
    manifest: Manifest | None = None,
    providers: list[str] | None = None,
) -> RunResult:
    target = GitHubTarget(
        repo=fake.repo,
        token=TOKEN,
        api_url=API_URL,
        server_url=remote.as_uri(),
        transport=fake.transport,
    )
    config = ApimendConfig(autonomy=autonomy, providers=providers or [])
    return asyncio.run(
        run_github(
            repo,
            manifest or load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=config,
            target=target,
            python=python,
        )
    )


def _wrong_manifest(tmp_path: Path) -> Manifest:
    path = tmp_path / "wrong.yaml"
    path.write_text(  # only the HTTP change's rename is wrong
        MANIFEST.read_text().replace(
            "rename_field: { from: /source, to: /payment_method }",
            "rename_field: { from: /source, to: /payment_methods }",
        )
    )
    return load_manifest(path)


def test_first_run_opens_exactly_one_draft_pr_and_pushes_the_branch(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote)

    pulls = [c for c in fake.writes if c.path.endswith("/pulls")]
    assert len(pulls) == 1
    assert pulls[0].json["draft"] is True
    assert pulls[0].json["head"] == BRANCH
    assert pulls[0].json["base"] == "main"
    assert not [c for c in fake.writes if c.path == f"/repos/{fake.repo}/issues"]
    meta = parse_meta(pulls[0].json["body"])
    assert meta is not None
    assert meta.change_ids == [CHANGE, WEBHOOK_CHANGE]
    assert result.branch == BRANCH
    assert [(d.kind, item.number) for d, item in result.opened] == [("pull_request", 1)]
    pushed = _git(remote / "acme" / "shop.git", "rev-parse", f"refs/heads/{BRANCH}")
    assert pushed == _git(sample_git_repo, "rev-parse", BRANCH)


def test_second_run_opens_nothing(sample_git_repo: Path, sample_python: Path, remote: Path) -> None:
    fake = FakeGitHub()
    _run(sample_git_repo, sample_python, fake, remote)
    writes = len(fake.writes)

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert len(fake.writes) == writes
    assert result.opened == []
    pull = f"https://github.test/{fake.repo}/pull/1"
    assert result.duplicates == {CHANGE: pull, WEBHOOK_CHANGE: pull}
    assert [(d.change_id, d.action) for d in result.state.decisions] == [
        (CHANGE, "skip"),
        (WEBHOOK_CHANGE, "skip"),
    ]


@pytest.mark.parametrize(
    ("kind", "state", "merged"),
    [("pull_request", "closed", False), ("pull_request", "closed", True), ("issue", "open", False)],
)
def test_closed_unmerged_pr_and_issues_also_dedup(
    sample_git_repo: Path, sample_python: Path, remote: Path, kind: str, state: str, merged: bool
) -> None:
    fake = FakeGitHub()
    meta = PRMeta(
        release="acmepay-2026-11-01",
        run_id="old",
        action="draft_pr",
        change_ids=[CHANGE, WEBHOOK_CHANGE],
    )
    fake.add_item(body=render_meta(meta), kind=kind, state=state, merged=merged)

    result = _run(sample_git_repo, sample_python, fake, remote)

    assert fake.writes == []
    assert result.opened == []
    assert CHANGE in result.duplicates


def test_autonomy_issue_opens_an_issue_and_pushes_nothing(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, autonomy="issue")

    assert [c.path for c in fake.writes] == [f"/repos/{fake.repo}/issues"]
    assert [d.kind for d, _ in result.opened] == ["issue"]
    assert result.branch is None
    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""


def test_autonomy_report_writes_nothing_to_github(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, autonomy="report")

    assert fake.writes == []
    assert result.opened == []
    assert [(d.change_id, d.action) for d in result.state.decisions] == [
        (CHANGE, "report"),
        (WEBHOOK_CHANGE, "report"),
    ]
    assert result.state.verification is not None
    assert result.state.verification.passed


def test_failed_verification_opens_an_issue_and_pushes_nothing(
    sample_git_repo: Path, sample_python: Path, remote: Path, tmp_path: Path
) -> None:
    fake = FakeGitHub()

    result = _run(
        sample_git_repo,
        sample_python,
        fake,
        remote,
        autonomy="pr",
        manifest=_wrong_manifest(tmp_path),
    )

    assert [d.kind for d, _ in result.opened] == ["issue"]
    assert not [c for c in fake.writes if c.path.endswith("/pulls")]
    assert result.branch is None
    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""
    body = fake.writes[0].json["body"]
    assert "| contract | failed |" in body
    assert "| webhooks | passed |" in body


def test_existing_remote_branch_fails_without_opening_anything(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    bare = remote / "acme" / "shop.git"
    _git(sample_git_repo, "push", "-q", str(bare), f"main:refs/heads/{BRANCH}")
    fake = FakeGitHub()

    with pytest.raises(GitHubError, match=f"push of {BRANCH} failed"):
        _run(sample_git_repo, sample_python, fake, remote)

    assert fake.writes == []


def test_provider_not_in_config_does_nothing(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()

    result = _run(sample_git_repo, sample_python, fake, remote, providers=["stripe"])

    assert fake.calls == []
    assert result.opened == []
    assert result.state.decisions == []


def test_target_repr_hides_the_token() -> None:
    target = GitHubTarget(repo="acme/shop", token=TOKEN)

    assert TOKEN not in repr(target)


def test_failed_pr_creation_deletes_the_pushed_branch(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    fake.fail_next(403, "GitHub Actions is not permitted to create pull requests", on="/pulls")

    with pytest.raises(GitHubError, match="not permitted to create pull requests"):
        _run(sample_git_repo, sample_python, fake, remote)

    assert _git(remote / "acme" / "shop.git", "for-each-ref") == ""
    assert not [c for c in fake.writes if c.path == f"/repos/{fake.repo}/issues"]
