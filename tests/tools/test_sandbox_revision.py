"""Sandbox git pieces for `apimend respond`: worktree at a ref, merge base, diffs since a
base and a commit on the detached HEAD."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from apimend.errors import SandboxError
from apimend.tools.sandbox import (
    commit_detached,
    create_worktree,
    diff,
    diff_since,
    files_since,
    merge_base,
    remove_worktree,
    run_command,
    run_git,
    worktree,
)

_ID = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo)).strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, *_ID, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def two_commits(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo with `sub/a.py` at `x = 1` (first commit) then `x = 2` (second, on main)."""
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (repo / "sub" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    first = _commit(repo, "one")
    (repo / "sub" / "a.py").write_text("x = 2\n", encoding="utf-8")
    second = _commit(repo, "two")
    return repo, first, second


def test_worktree_at_ref_checks_out_that_commit(two_commits: tuple[Path, str, str]) -> None:
    repo, first, _ = two_commits

    async def scenario() -> tuple[str, str, str]:
        async with worktree(repo / "sub", ref="main~1") as wt:
            head = (await run_git(["rev-parse", "HEAD"], cwd=wt.root)).strip()
            return wt.base_commit, head, (wt.repo_dir / "a.py").read_text()

    base, head, text = asyncio.run(scenario())

    assert base == head == first
    assert text == "x = 1\n"


def test_worktree_default_ref_is_head(two_commits: tuple[Path, str, str]) -> None:
    repo, _, second = two_commits

    async def scenario() -> str:
        wt = await create_worktree(repo)
        try:
            return wt.base_commit
        finally:
            await remove_worktree(wt)

    assert asyncio.run(scenario()) == second


@pytest.mark.parametrize("ref", ["--orphan", "-b", "no-such-ref", ""])
def test_worktree_at_a_bad_ref_raises(two_commits: tuple[Path, str, str], ref: str) -> None:
    repo, _, _ = two_commits

    with pytest.raises(SandboxError):
        asyncio.run(create_worktree(repo, ref))


def test_merge_base_of_diverged_commits(two_commits: tuple[Path, str, str]) -> None:
    repo, first, second = two_commits
    _git(repo, "checkout", "-q", "-b", "side", first)
    (repo / "sub" / "b.py").write_text("y = 1\n", encoding="utf-8")
    side = _commit(repo, "side")

    assert asyncio.run(merge_base(repo, second, side)) == first
    assert asyncio.run(merge_base(repo, "main", "side")) == first


@pytest.mark.parametrize("bad", ["--all", "no-such-ref"])
def test_merge_base_refuses_options_and_unknown_refs(
    two_commits: tuple[Path, str, str], bad: str
) -> None:
    repo, first, _ = two_commits

    with pytest.raises(SandboxError):
        asyncio.run(merge_base(repo, first, bad))


def test_diff_since_includes_committed_and_uncommitted_changes(
    two_commits: tuple[Path, str, str],
) -> None:
    repo, first, _ = two_commits

    async def scenario() -> tuple[str, list[str]]:
        async with worktree(repo / "sub") as wt:
            (wt.repo_dir / "b.py").write_text("y = 1\n", encoding="utf-8")
            await run_git(["add", "--intent-to-add", "b.py"], cwd=wt.repo_dir)
            (wt.repo_dir / "a.py").write_text("x = 3\n", encoding="utf-8")
            return await diff_since(wt.repo_dir, first), await files_since(wt.repo_dir, first)

    text, files = asyncio.run(scenario())

    # first → worktree: the committed x = 1 → 2 and the uncommitted 2 → 3 fold into one hunk.
    assert "diff --git a/a.py b/a.py" in text
    assert "-x = 1\n+x = 3\n" in text
    assert "diff --git a/b.py b/b.py" in text
    assert files == ["a.py", "b.py"]


def test_diff_since_head_equals_diff(two_commits: tuple[Path, str, str]) -> None:
    repo, _, second = two_commits

    async def scenario() -> tuple[str, str]:
        async with worktree(repo) as wt:
            (wt.repo_dir / "sub" / "a.py").write_text("x = 3\n", encoding="utf-8")
            return await diff_since(wt.repo_dir, second), await diff(wt.repo_dir)

    since, plain = asyncio.run(scenario())

    assert since == plain != ""


def test_diff_since_refuses_an_option_as_base(two_commits: tuple[Path, str, str]) -> None:
    repo, _, _ = two_commits

    with pytest.raises(SandboxError):
        asyncio.run(diff_since(repo, "--output=/tmp/x"))
    with pytest.raises(SandboxError):
        asyncio.run(files_since(repo, "--output=/tmp/x"))


def test_commit_detached_refuses_a_changed_tree(two_commits: tuple[Path, str, str]) -> None:
    repo, _, second = two_commits

    async def scenario() -> tuple[str, str]:
        async with worktree(repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 3\n", encoding="utf-8")
            expected = await diff(wt.repo_dir)
            (wt.repo_dir / "a.py").write_text("x = 4\n", encoding="utf-8")
            with pytest.raises(SandboxError, match="changed after verification"):
                await commit_detached(wt, files=["a.py"], expected_diff=expected, message="fix: x")
            head = (await run_git(["rev-parse", "HEAD"], cwd=wt.root)).strip()
            staged = await run_git(["diff", "--cached", "--name-only"], cwd=wt.root)
            return head, staged

    head, staged = asyncio.run(scenario())

    assert head == second
    assert staged == ""


def test_commit_detached_makes_no_branch(two_commits: tuple[Path, str, str]) -> None:
    repo, first, _ = two_commits
    branches_before = _git(repo, "for-each-ref", "refs/heads")

    async def scenario() -> tuple[str, str, int, str, str]:
        async with worktree(repo / "sub", ref=first) as wt:
            (wt.repo_dir / "a.py").write_text("x = 9\n", encoding="utf-8")
            (wt.repo_dir / "junk.txt").write_text("junk\n", encoding="utf-8")
            sha = await commit_detached(
                wt, files=["a.py"], expected_diff=await diff(wt.repo_dir), message="fix: x"
            )
            head = (await run_git(["rev-parse", "HEAD"], cwd=wt.root)).strip()
            symbolic = await run_command(["git", "symbolic-ref", "-q", "HEAD"], cwd=wt.root)
            parent = (await run_git(["rev-parse", "HEAD~1"], cwd=wt.root)).strip()
            author = (await run_git(["log", "-1", "--format=%an <%ae>"], cwd=wt.root)).strip()
            return sha, head, symbolic.returncode, parent, author

    sha, head, symbolic_code, parent, author = asyncio.run(scenario())

    assert sha == head
    assert symbolic_code != 0  # still detached
    assert parent == first
    assert author == "apimend <apimend@localhost>"
    assert _git(repo, "for-each-ref", "refs/heads") == branches_before
    assert _git(repo, "show", "--name-only", "--format=", sha) == "sub/a.py"


def test_commit_detached_refuses_a_worktree_on_a_branch(
    two_commits: tuple[Path, str, str],
) -> None:
    repo, _, second = two_commits

    async def scenario() -> None:
        async with worktree(repo) as wt:
            await run_git(["checkout", "-q", "-b", "someone"], cwd=wt.root)
            (wt.repo_dir / "sub" / "a.py").write_text("x = 3\n", encoding="utf-8")
            await commit_detached(
                wt,
                files=["sub/a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="fix: x",
            )

    with pytest.raises(SandboxError, match="detached"):
        asyncio.run(scenario())
    assert _git(repo, "rev-parse", "someone") == second


@pytest.mark.parametrize("base", ["main~1..main", "main~1...main", "^main"])
def test_diff_since_refuses_a_range(two_commits: tuple[Path, str, str], base: str) -> None:
    repo, _, _ = two_commits

    with pytest.raises(SandboxError):
        asyncio.run(diff_since(repo, base))
    with pytest.raises(SandboxError):
        asyncio.run(files_since(repo, base))


def test_diff_since_accepts_a_ref_name(two_commits: tuple[Path, str, str]) -> None:
    repo, first, _ = two_commits
    (repo / "sub" / "a.py").write_text("x = 3\n", encoding="utf-8")

    assert asyncio.run(diff_since(repo, "main~1")) == asyncio.run(diff_since(repo, first))
    assert asyncio.run(files_since(repo, "main~1")) == ["sub/a.py"]


def test_merge_base_without_a_common_ancestor(two_commits: tuple[Path, str, str]) -> None:
    repo, _, second = two_commits
    _git(repo, "checkout", "-q", "--orphan", "lonely")
    (repo / "c.py").write_text("z = 1\n", encoding="utf-8")
    _git(repo, "rm", "-rq", "--cached", "sub")
    lonely = _commit(repo, "lonely")

    with pytest.raises(SandboxError, match="no common ancestor"):
        asyncio.run(merge_base(repo, second, lonely))
