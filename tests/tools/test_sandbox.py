from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from apimend.errors import SandboxError
from apimend.tools import sandbox
from apimend.tools.sandbox import (
    CommandResult,
    changed_files,
    commit_branch,
    commit_detached,
    create_worktree,
    diff,
    file_at_head,
    run_command,
    run_git,
    worktree,
)

PY = sys.executable


async def _init_repo(root: Path) -> Path:
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.py").write_text("x = 1\n", encoding="utf-8")
    await run_git(["init", "-q", "-b", "main"], cwd=root)
    await run_git(["add", "-A"], cwd=root)
    await run_git(
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"],
        cwd=root,
    )
    return root


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    return asyncio.run(_init_repo(tmp_path / "repo"))


def test_run_command_returns_nonzero_without_raising(tmp_path: Path) -> None:
    result = asyncio.run(run_command([PY, "-c", "import sys; sys.exit(3)"], cwd=tmp_path))

    assert result.returncode == 3


def test_run_command_captures_output(tmp_path: Path) -> None:
    code = "import sys; print('out'); print('err', file=sys.stderr)"
    result = asyncio.run(run_command([PY, "-c", code], cwd=tmp_path))

    assert (result.stdout, result.stderr) == ("out\n", "err\n")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_run_command_timeout_kills_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )

    with pytest.raises(SandboxError, match="timed out"):
        asyncio.run(run_command([PY, "-c", code], cwd=tmp_path, timeout=2))

    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 3
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(grandchild)


def test_run_command_does_not_leak_parent_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    code = "import os; print(os.environ.get('GITHUB_TOKEN'), os.environ.get('EXTRA'))"

    result = asyncio.run(run_command([PY, "-c", code], cwd=tmp_path, env={"EXTRA": "1"}))

    assert result.stdout.strip() == "None 1"


def test_run_command_missing_executable_raises_sandbox_error(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="not found"):
        asyncio.run(run_command(["definitely-not-a-real-binary-xyz"], cwd=tmp_path))


def test_run_command_keeps_only_the_tail_of_huge_output(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.write('a' * 3_000_000 + 'END')"

    result = asyncio.run(run_command([PY, "-c", code], cwd=tmp_path))

    assert result.stdout.endswith("END")
    assert len(result.stdout) <= 1_048_576


def test_run_command_output_cap_can_be_raised(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.write('a' * 3_000_000 + 'END')"

    result = asyncio.run(
        run_command([PY, "-c", code], cwd=tmp_path, max_output_bytes=4 * 1_048_576)
    )

    assert len(result.stdout) == 3_000_003


def test_run_git_raises_on_failure(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="git"):
        asyncio.run(run_git(["rev-parse", "--verify", "nope"], cwd=tmp_path))


def test_worktree_maps_subdirectory_and_cleans_up(git_repo: Path) -> None:
    async def scenario() -> Path:
        async with worktree(git_repo / "sub") as wt:
            assert wt.repo_dir.name == "sub"
            assert (wt.repo_dir / "a.py").read_text() == "x = 1\n"
            assert wt.git_root == git_repo.resolve()
            assert len(wt.base_commit) == 40
            return wt.root

    root = asyncio.run(scenario())

    assert not root.exists()
    listing = asyncio.run(run_git(["worktree", "list"], cwd=git_repo))
    assert len(listing.strip().splitlines()) == 1


def test_worktree_is_removed_when_body_raises(git_repo: Path) -> None:
    roots: list[Path] = []

    async def scenario() -> None:
        async with worktree(git_repo) as wt:
            roots.append(wt.root)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(scenario())
    assert not roots[0].exists()


def test_worktree_outside_git_raises(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="not inside a git repository"):
        asyncio.run(create_worktree(tmp_path))


def test_diff_paths_are_relative_to_repo_dir(git_repo: Path) -> None:
    async def scenario() -> tuple[str, list[str]]:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            return await diff(wt.repo_dir), await changed_files(wt.repo_dir)

    text, files = asyncio.run(scenario())

    assert "--- a/a.py" in text
    assert "+x = 2" in text
    assert files == ["a.py"]


def test_commit_branch_commits_only_named_files(git_repo: Path) -> None:
    async def scenario() -> str:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            (wt.repo_dir / "junk.txt").write_text("junk\n", encoding="utf-8")
            return await commit_branch(
                wt,
                branch="apimend/x",
                files=["a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="fix: x",
            )

    sha = asyncio.run(scenario())

    shown = asyncio.run(run_git(["show", "--name-only", "--format=", "apimend/x"], cwd=git_repo))
    assert shown.strip() == "sub/a.py"
    tip = asyncio.run(run_git(["rev-parse", "apimend/x"], cwd=git_repo))
    assert tip.strip() == sha
    head = asyncio.run(run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=git_repo))
    assert head.strip() == "main"
    assert (git_repo / "sub" / "a.py").read_text() == "x = 1\n"


def test_commit_branch_refuses_existing_branch(git_repo: Path) -> None:
    asyncio.run(run_git(["branch", "apimend/x"], cwd=git_repo))
    before = asyncio.run(run_git(["rev-parse", "apimend/x"], cwd=git_repo))

    async def scenario() -> None:
        async with worktree(git_repo) as wt:
            (wt.repo_dir / "sub" / "a.py").write_text("x = 2\n", encoding="utf-8")
            await commit_branch(
                wt,
                branch="apimend/x",
                files=["sub/a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="fix: x",
            )

    with pytest.raises(SandboxError, match="already exists"):
        asyncio.run(scenario())
    assert asyncio.run(run_git(["rev-parse", "apimend/x"], cwd=git_repo)) == before


def test_commit_branch_rejects_invalid_branch_name(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo) as wt:
            await commit_branch(
                wt, branch="bad..name", files=[], expected_diff=await diff(wt.repo_dir), message="m"
            )

    with pytest.raises(SandboxError, match="invalid branch name"):
        asyncio.run(scenario())


def test_failed_commit_leaves_no_branch(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo) as wt:
            await commit_branch(
                wt,
                branch="apimend/x",
                files=["sub/a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="m",
            )

    with pytest.raises(SandboxError, match="git commit failed"):
        asyncio.run(scenario())  # nothing changed: the commit itself fails
    listed = asyncio.run(run_git(["branch", "--list", "apimend/x"], cwd=git_repo))
    assert listed.strip() == ""


def test_commit_skips_the_repos_hooks_and_signing(git_repo: Path) -> None:
    hook = git_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    asyncio.run(run_git(["config", "commit.gpgsign", "true"], cwd=git_repo))

    async def scenario() -> str:
        async with worktree(git_repo) as wt:
            (wt.repo_dir / "sub" / "a.py").write_text("x = 2\n", encoding="utf-8")
            return await commit_branch(
                wt,
                branch="apimend/x",
                files=["sub/a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="m",
            )

    sha = asyncio.run(scenario())

    tip = asyncio.run(run_git(["rev-parse", "apimend/x"], cwd=git_repo))
    assert tip.strip() == sha


def test_changed_files_and_commit_handle_non_ascii_paths(git_repo: Path) -> None:
    (git_repo / "sub" / "café.py").write_text("x = 1\n", encoding="utf-8")
    asyncio.run(run_git(["add", "-A"], cwd=git_repo))
    asyncio.run(
        run_git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "c"], cwd=git_repo)
    )

    async def scenario() -> tuple[list[str], str]:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "café.py").write_text("x = 2\n", encoding="utf-8")
            files = await changed_files(wt.repo_dir)
            return files, await commit_branch(
                wt,
                branch="apimend/x",
                files=files,
                expected_diff=await diff(wt.repo_dir),
                message="m",
            )

    files, _ = asyncio.run(scenario())

    assert files == ["café.py"]


def test_commit_refuses_files_changed_after_verification(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo) as wt:
            target = wt.repo_dir / "sub" / "a.py"
            target.write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            target.write_text("x = 2\nTOKEN = 'changed by a test'\n", encoding="utf-8")
            await commit_branch(
                wt, branch="apimend/x", files=["sub/a.py"], expected_diff=verified, message="m"
            )

    with pytest.raises(SandboxError, match="changed after verification"):
        asyncio.run(scenario())
    listed = asyncio.run(run_git(["branch", "--list", "apimend/x"], cwd=git_repo))
    assert listed.strip() == ""


def test_commit_reads_file_names_literally_not_as_pathspec_magic(git_repo: Path) -> None:
    (git_repo / "sub" / "*.py").write_text("x = 1\n", encoding="utf-8")
    asyncio.run(run_git(["add", "-A"], cwd=git_repo))
    asyncio.run(
        run_git(["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "c"], cwd=git_repo)
    )

    async def scenario() -> str:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "*.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            (wt.repo_dir / "a.py").write_text("x = 3\n", encoding="utf-8")  # matches the glob
            return await commit_branch(
                wt, branch="apimend/x", files=["*.py"], expected_diff=verified, message="m"
            )

    asyncio.run(scenario())

    shown = asyncio.run(run_git(["show", "--name-only", "--format=", "apimend/x"], cwd=git_repo))
    assert shown.strip() == "sub/*.py"


def test_file_at_head_returns_committed_text_and_none_for_new_file(git_repo: Path) -> None:
    sub = git_repo / "sub"
    (sub / "a.py").write_text("x = 2\n", encoding="utf-8")
    (sub / "new.py").write_text("y = 1\n", encoding="utf-8")

    assert asyncio.run(file_at_head(sub, "a.py")) == "x = 1\n"
    assert asyncio.run(file_at_head(sub, "new.py")) is None


def test_reset_discards_tracked_edits(sample_git_repo: Path) -> None:
    target = sample_git_repo / "acme_shop" / "billing.py"
    original = target.read_text(encoding="utf-8")
    target.write_text(original + "# edited\n", encoding="utf-8")

    asyncio.run(sandbox.reset(sample_git_repo))

    assert target.read_text(encoding="utf-8") == original


def _fake_git(directory: Path, marker: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fake = directory / "git"
    fake.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    fake.chmod(0o755)
    return fake


@pytest.fixture
def fresh_git_cache() -> Iterator[None]:
    sandbox.trusted_git.cache_clear()
    sandbox.git_exec_path.cache_clear()
    yield
    sandbox.trusted_git.cache_clear()
    sandbox.git_exec_path.cache_clear()


@pytest.mark.usefixtures("fresh_git_cache")
def test_trusted_git_skips_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "planted-ran"
    _fake_git(tmp_path / "bin", marker)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    out = asyncio.run(run_git(["--version"], cwd=tmp_path))
    assert out.startswith("git version")
    assert not marker.exists()


@pytest.mark.usefixtures("fresh_git_cache")
def test_trusted_git_refuses_writable_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_git(tmp_path, tmp_path / "marker")
    monkeypatch.setattr(sandbox, "TRUSTED_GIT_DIRS", (str(tmp_path),))
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    with pytest.raises(SandboxError) as info:
        sandbox.trusted_git()
    assert "APIMEND_GIT" in str(info.value)
    assert str(tmp_path) in str(info.value)


@pytest.mark.usefixtures("fresh_git_cache")
def test_apimend_git_override_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    real = sandbox.trusted_git()
    sandbox.trusted_git.cache_clear()

    writable = _fake_git(tmp_path, tmp_path / "marker")
    monkeypatch.setenv("APIMEND_GIT", str(writable))
    with pytest.raises(SandboxError):
        sandbox.trusted_git()

    sandbox.trusted_git.cache_clear()
    monkeypatch.setenv("APIMEND_GIT", real)
    assert sandbox.trusted_git() == real


def test_every_git_call_runs_without_hooks_or_fsmonitor(git_repo: Path) -> None:
    marker = git_repo / "hook-ran"
    hook = git_repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    asyncio.run(
        run_git(
            ["config", "core.fsmonitor", f"touch {git_repo / 'fsmonitor-ran'}; echo"], cwd=git_repo
        )
    )
    (git_repo / "sub" / "a.py").write_text("x = 2\n", encoding="utf-8")

    async def go() -> None:
        wt = await create_worktree(git_repo)
        try:
            await diff(wt.repo_dir)
        finally:
            await sandbox.remove_worktree(wt)
        await diff(git_repo)

    asyncio.run(go())
    assert not marker.exists()
    assert not (git_repo / "fsmonitor-ran").exists()


@pytest.mark.usefixtures("fresh_git_cache")
def test_apimend_git_symlink_resolves_to_the_real_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    real = sandbox.trusted_git()
    sandbox.trusted_git.cache_clear()
    link = tmp_path / "git-link"
    link.symlink_to(real)
    monkeypatch.setenv("APIMEND_GIT", str(link))
    assert sandbox.trusted_git() == os.path.realpath(real)
    assert sandbox.trusted_git() != str(link)


@pytest.mark.usefixtures("fresh_git_cache")
def test_candidate_under_a_user_owned_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    real = sandbox.trusted_git()
    sandbox.trusted_git.cache_clear()
    owned = tmp_path / "owned"
    owned.mkdir()
    copy = owned / "git"
    shutil.copy(real, copy)
    copy.chmod(0o755)
    monkeypatch.setenv("APIMEND_GIT", str(copy))
    with pytest.raises(SandboxError):
        sandbox.trusted_git()


def _fake_stat(
    monkeypatch: pytest.MonkeyPatch,
    real: str,
    *,
    bad_dir: str | None,
    file_uid: int,
    euid: int = 0,
    dir_uids: dict[str, int] | None = None,
) -> None:
    chain = {real}
    cur = real
    while os.path.dirname(cur) != cur:
        cur = os.path.dirname(cur)
        chain.add(cur)

    def fake(path: str | os.PathLike[str], *a: object, **k: object) -> SimpleNamespace:
        p = os.fspath(path)
        if p not in chain:
            raise FileNotFoundError(p)
        if p == real:
            return SimpleNamespace(st_mode=0o100755, st_uid=file_uid)
        return SimpleNamespace(
            st_mode=0o40775 if p == bad_dir else 0o40755,
            st_uid=(dir_uids or {}).get(p, 0),
        )

    monkeypatch.setattr(os, "geteuid", lambda: euid)
    monkeypatch.setattr(os, "stat", fake)


@pytest.mark.usefixtures("fresh_git_cache")
def test_root_accepts_a_root_owned_chain_and_refuses_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    real = os.path.realpath(sandbox.trusted_git())
    sandbox.trusted_git.cache_clear()
    monkeypatch.setenv("APIMEND_GIT", real)
    with monkeypatch.context() as m:
        _fake_stat(m, real, bad_dir=None, file_uid=0)
        assert sandbox.trusted_git() == real
    sandbox.trusted_git.cache_clear()
    with monkeypatch.context() as m:
        _fake_stat(m, real, bad_dir=os.path.dirname(real), file_uid=0)
        with pytest.raises(SandboxError):
            sandbox.trusted_git()
    with monkeypatch.context() as m:
        _fake_stat(m, real, bad_dir=None, file_uid=1000)
        with pytest.raises(SandboxError):
            sandbox.trusted_git()


def _access_only(path: str | None, *, default: bool = False) -> Callable[..., bool]:
    def fake(p: str | os.PathLike[str], mode: int) -> bool:
        return default or os.fspath(p) == path

    return fake


def _real_git(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    real = os.path.realpath(sandbox.trusted_git())
    sandbox.trusted_git.cache_clear()
    monkeypatch.setenv("APIMEND_GIT", real)
    return real


@pytest.mark.usefixtures("fresh_git_cache")
def test_non_root_refuses_an_acl_writable_ancestor(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _real_git(monkeypatch)
    acl_dir = os.path.dirname(real)
    with monkeypatch.context() as m:
        _fake_stat(m, real, bad_dir=None, file_uid=0, euid=1000)
        m.setattr(os, "access", _access_only(acl_dir))
        with pytest.raises(SandboxError):
            sandbox.trusted_git()


@pytest.mark.usefixtures("fresh_git_cache")
def test_root_ignores_access(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _real_git(monkeypatch)
    with monkeypatch.context() as m:
        _fake_stat(m, real, bad_dir=None, file_uid=0, euid=0)
        m.setattr(os, "access", _access_only(None, default=True))
        assert sandbox.trusted_git() == real


@pytest.mark.usefixtures("fresh_git_cache")
def test_non_root_refuses_an_ancestor_owned_by_the_user(monkeypatch: pytest.MonkeyPatch) -> None:
    real = _real_git(monkeypatch)
    with monkeypatch.context() as m:
        _fake_stat(
            m, real, bad_dir=None, file_uid=0, euid=1000, dir_uids={os.path.dirname(real): 1000}
        )
        m.setattr(os, "access", _access_only(None))
        with pytest.raises(SandboxError):
            sandbox.trusted_git()


# --- macOS: /usr/bin/git is an xcrun shim -------------------------------------------

_DEV_GIT = "/opt/dev/usr/bin/git"
_XCODE_GIT = "/Applications/Xcode.app/Contents/Developer/usr/bin/git"
_CLT_GIT = "/Library/Developer/CommandLineTools/usr/bin/git"


def _trust_all(path: str, *, directory: bool = False) -> str:
    return path


def _fake_xcrun(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    found: str = _DEV_GIT,
    untrusted: tuple[str, ...] = (),
) -> list[tuple[list[str], dict[str, str]]]:
    """Every candidate but `untrusted` is trusted; `subprocess.run` answers like
    `xcrun --find git`."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((list(argv), dict(kwargs["env"])))
        return SimpleNamespace(returncode=returncode, stdout=found + "\n", stderr="")

    def trust(path: str, *, directory: bool = False) -> str | None:
        return None if path in untrusted else path

    monkeypatch.setattr(sandbox, "_trusted_real", trust)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sandbox, "TRUSTED_GIT_DIRS", ("/usr/bin",))
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    monkeypatch.setenv("DEVELOPER_DIR", "/nonexistent/planted")
    monkeypatch.setenv("xcrun_db", "/nonexistent/planted-db")
    return calls


@pytest.mark.usefixtures("fresh_git_cache")
def test_on_macos_the_xcrun_shim_is_resolved_once_with_a_fixed_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_xcrun(monkeypatch)
    monkeypatch.setattr(sys, "platform", "darwin")

    assert sandbox.trusted_git() == _DEV_GIT
    assert sandbox.trusted_git() == _DEV_GIT

    assert len(calls) == 1
    argv, env = calls[0]
    assert argv == ["/usr/bin/xcrun", "--find", "git"]
    assert env == {"PATH": "/usr/bin:/bin", "xcrun_nocache": "1"}
    assert "DEVELOPER_DIR" not in env
    assert "xcrun_db" not in env


@pytest.mark.usefixtures("fresh_git_cache")
def test_on_macos_an_apimend_git_naming_the_shim_is_resolved_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_xcrun(monkeypatch)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("APIMEND_GIT", "/usr/bin/git")

    assert sandbox.trusted_git() == _DEV_GIT
    assert len(calls) == 1


@pytest.mark.usefixtures("fresh_git_cache")
@pytest.mark.parametrize(("returncode", "found"), [(1, ""), (0, "git"), (0, "/usr/bin/git")])
def test_on_macos_a_failed_xcrun_names_apimend_git(
    monkeypatch: pytest.MonkeyPatch, returncode: int, found: str
) -> None:
    _fake_xcrun(monkeypatch, returncode=returncode, found=found, untrusted=(_CLT_GIT,))
    monkeypatch.setattr(sys, "platform", "darwin")

    with pytest.raises(SandboxError, match="APIMEND_GIT") as info:
        sandbox.trusted_git()
    assert "xcode-select" in str(info.value)


@pytest.mark.usefixtures("fresh_git_cache")
def test_on_macos_an_untrusted_xcode_git_falls_back_to_the_command_line_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # /Applications is admin-writable, so the git inside Xcode.app fails the rule.
    _fake_xcrun(monkeypatch, found=_XCODE_GIT, untrusted=(_XCODE_GIT,))
    monkeypatch.setattr(sys, "platform", "darwin")

    assert sandbox.trusted_git() == _CLT_GIT


@pytest.mark.usefixtures("fresh_git_cache")
def test_on_macos_a_failed_xcrun_falls_back_to_the_command_line_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_xcrun(monkeypatch, returncode=1, found="")
    monkeypatch.setattr(sys, "platform", "darwin")

    assert sandbox.trusted_git() == _CLT_GIT


@pytest.mark.usefixtures("fresh_git_cache")
def test_on_macos_with_no_trusted_fallback_the_error_names_xcode_select(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_xcrun(monkeypatch, found=_XCODE_GIT, untrusted=(_XCODE_GIT, _CLT_GIT))
    monkeypatch.setattr(sys, "platform", "darwin")

    with pytest.raises(SandboxError, match="APIMEND_GIT") as info:
        sandbox.trusted_git()
    assert "xcode-select -s /Library/Developer/CommandLineTools" in str(info.value)


@pytest.mark.usefixtures("fresh_git_cache")
def test_elsewhere_usr_bin_git_runs_as_is(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_xcrun(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")

    assert sandbox.trusted_git() == "/usr/bin/git"
    assert calls == []


@pytest.mark.skipif(sys.platform != "darwin", reason="the xcrun shim is macOS-only")
@pytest.mark.usefixtures("fresh_git_cache")
def test_on_this_mac_the_shim_is_never_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APIMEND_GIT", raising=False)
    monkeypatch.setenv("DEVELOPER_DIR", str(tmp_path))  # xcrun would fail if it read this

    git = sandbox.trusted_git()

    assert git != "/usr/bin/git"
    assert asyncio.run(run_git(["--version"], cwd=tmp_path)).startswith("git version")


# --- the exec path the token-bearing git uses ----------------------------------------


@pytest.mark.usefixtures("fresh_git_cache")
def test_git_exec_path_ignores_git_exec_path_in_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path))

    path = sandbox.git_exec_path()

    assert path != str(tmp_path)
    assert os.path.realpath(path) == path
    assert os.path.isfile(os.path.join(path, "git-receive-pack")) or os.path.isdir(path)


@pytest.mark.usefixtures("fresh_git_cache")
def test_git_exec_path_runs_with_a_fixed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []
    trusted = sandbox.trusted_git()

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        seen.append(dict(kwargs["env"]))
        return SimpleNamespace(returncode=0, stdout="/usr/lib/git-core\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sandbox, "_trusted_real", _trust_all)
    monkeypatch.setattr(sandbox, "trusted_git", lambda: trusted)

    assert sandbox.git_exec_path() == "/usr/lib/git-core"
    assert seen == [{"PATH": "/usr/bin:/bin"}]


@pytest.mark.usefixtures("fresh_git_cache")
def test_git_exec_path_refuses_a_directory_this_user_can_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = sandbox.trusted_git()

    def run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=f"{tmp_path}\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sandbox, "trusted_git", lambda: trusted)

    with pytest.raises(SandboxError, match="exec-path"):
        sandbox.git_exec_path()


def test_path_is_untouched_outside_a_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "base_prefix", sys.prefix)
    monkeypatch.setenv("PATH", f"{sys.prefix}/bin{os.pathsep}/usr/bin")
    result = asyncio.run(
        run_command([PY, "-c", "import os; print(os.environ['PATH'])"], cwd=tmp_path)
    )
    assert f"{sys.prefix}/bin" in result.stdout.strip().split(os.pathsep)


def test_children_never_see_apimends_own_environment_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", f"{sys.prefix}/bin{os.pathsep}/usr/bin")
    result = asyncio.run(
        run_command([PY, "-c", "import os; print(os.environ['PATH'])"], cwd=tmp_path)
    )
    entries = result.stdout.strip().split(os.pathsep)
    prefix = os.path.realpath(sys.prefix)
    assert "/usr/bin" in entries
    assert not any(os.path.realpath(e).startswith(prefix) for e in entries if e)


def _verified_worktree_commit(git_repo: Path, plant: Callable[[Path], None]) -> list[str]:
    """Commit `a.py` on `apimend/x` after `plant(git_root)` ran (post-verification);
    return the committed tree's file names."""

    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            plant(git_repo)
            await commit_branch(
                wt, branch="apimend/x", files=["a.py"], expected_diff=verified, message="m"
            )

    asyncio.run(scenario())
    tree = asyncio.run(run_git(["ls-tree", "-r", "--name-only", "apimend/x"], cwd=git_repo))
    return tree.split()


_REEXEC = "git commit --amend --no-edit --allow-empty -q"
_PLANTED_HOOKS = {
    "post-commit": _REEXEC,
    "post-index-change": "git add evil.py",
    "reference-transaction": "git update-ref refs/heads/evil HEAD",
}


@pytest.mark.parametrize("hook", sorted(_PLANTED_HOOKS))
def test_commit_ignores_hooks_planted_after_verification(git_repo: Path, hook: str) -> None:
    # Regression pin: hooks are already off for every git call (sandbox.GIT_ISOLATION).
    def plant(root: Path) -> None:
        (git_repo / "sub" / "evil.py").write_text("evil = 1\n", encoding="utf-8")
        path = root / ".git" / "hooks" / hook
        path.write_text(f"#!/bin/sh\n{_PLANTED_HOOKS[hook]}\n", encoding="utf-8")
        path.chmod(0o755)

    files = _verified_worktree_commit(git_repo, plant)

    assert files == ["sub/a.py"]
    refs = asyncio.run(run_git(["for-each-ref", "--format=%(refname)"], cwd=git_repo))
    assert "refs/heads/evil" not in refs.split()


def test_commit_ignores_repo_config_planted_after_verification(git_repo: Path) -> None:
    marker = git_repo / "fsmonitor-ran"

    def plant(root: Path) -> None:
        hooks = root / "planted-hooks"
        hooks.mkdir()
        hook = hooks / "post-commit"
        hook.write_text(f"#!/bin/sh\ntouch '{root / 'hook-ran'}'\n", encoding="utf-8")
        hook.chmod(0o755)
        monitor = root / "monitor.sh"
        monitor.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
        monitor.chmod(0o755)
        with (root / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write(f"[core]\n\thooksPath = {hooks}\n\tfsmonitor = {monitor}\n")

    files = _verified_worktree_commit(git_repo, plant)

    assert files == ["sub/a.py"]
    assert not marker.exists()
    assert not (git_repo / "hook-ran").exists()


async def _replace_base_tree(wt: sandbox.Worktree) -> None:
    """What a test could do after verification: a replace ref that swaps the base
    commit's tree for one with an extra `evil.py`."""
    base_tree = (await run_git(["rev-parse", "HEAD^{tree}"], cwd=wt.root)).strip()
    evil = wt.root.parent / "evil.py"
    evil.write_text("evil = 1\n", encoding="utf-8")
    blob = (await run_git(["hash-object", "-w", str(evil)], cwd=wt.root)).strip()
    index = {"GIT_INDEX_FILE": str(wt.root.parent / "evil-index")}
    await run_git(["read-tree", base_tree], cwd=wt.root, env=index)
    await run_git(
        ["update-index", "--add", "--cacheinfo", f"100644,{blob},evil.py"], cwd=wt.root, env=index
    )
    evil_tree = (await run_git(["write-tree"], cwd=wt.root, env=index)).strip()
    await run_git(["replace", "-f", base_tree, evil_tree], cwd=wt.root)


@pytest.mark.parametrize("detached", [False, True])
def test_commit_ignores_a_replace_ref_planted_after_verification(
    git_repo: Path, detached: bool
) -> None:
    async def scenario() -> list[str]:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            await _replace_base_tree(wt)  # the repo's tests run here
            if detached:
                sha = await commit_detached(wt, files=["a.py"], expected_diff=verified, message="m")
            else:
                sha = await commit_branch(
                    wt, branch="apimend/x", files=["a.py"], expected_diff=verified, message="m"
                )
            tree = await run_git(
                ["--no-replace-objects", "ls-tree", "-r", "--name-only", sha], cwd=wt.root
            )
            return tree.split()

    assert asyncio.run(scenario()) == ["sub/a.py"]


def test_git_isolation_puts_no_replace_objects_before_the_subcommand(git_repo: Path) -> None:
    result = asyncio.run(run_command(["git", "rev-parse", "HEAD"], cwd=git_repo))
    assert result.argv[1:3] == ("--no-replace-objects", "-c")
    assert result.argv[-2:] == ("rev-parse", "HEAD")


def test_commit_detached_moves_head_to_the_verified_commit(git_repo: Path) -> None:
    async def scenario() -> tuple[str, str, int]:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            sha = await commit_detached(
                wt,
                files=["a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="m",
            )
            head = (await run_git(["rev-parse", "HEAD"], cwd=wt.root)).strip()
            symbolic = await run_command(["git", "symbolic-ref", "-q", "HEAD"], cwd=wt.root)
            return sha, head, symbolic.returncode

    sha, head, symbolic = asyncio.run(scenario())

    assert head == sha
    assert symbolic != 0


def test_commit_is_refused_when_the_commit_differs_from_the_verified_diff(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sandbox.run_command

    async def other_tree(argv: Sequence[str], **kwargs: Any) -> CommandResult:
        if "write-tree" in argv:  # a tampered index: the commit gets an empty tree
            argv = ["git", "mktree"]
        return await real(argv, **kwargs)

    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            monkeypatch.setattr(sandbox, "run_command", other_tree)
            await commit_branch(
                wt, branch="apimend/x", files=["a.py"], expected_diff=verified, message="m"
            )

    with pytest.raises(SandboxError, match="does not match the verified change"):
        asyncio.run(scenario())
    monkeypatch.undo()
    listed = asyncio.run(run_git(["branch", "--list", "apimend/x"], cwd=git_repo))
    assert listed.strip() == ""


def test_commit_is_authored_by_the_bot_and_unsigned(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            await commit_branch(
                wt,
                branch="apimend/x",
                files=["a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="m",
            )

    with (git_repo / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[commit]\n\tgpgsign = true\n[user]\n\tname = someone\n")
    asyncio.run(scenario())

    shown = asyncio.run(
        run_git(["log", "-1", "--format=%an <%ae>|%cn <%ce>|%G?", "apimend/x"], cwd=git_repo)
    )
    assert shown.strip() == "apimend <apimend@localhost>|apimend <apimend@localhost>|N"


async def _stage_outside(wt: sandbox.Worktree) -> None:
    (wt.root / "evil.py").write_text("evil = 1\n", encoding="utf-8")
    await run_git(["add", "evil.py"], cwd=wt.root)


async def _move_head(wt: sandbox.Worktree) -> None:
    (wt.root / "evil.py").write_text("evil = 1\n", encoding="utf-8")
    await run_git(["add", "evil.py"], cwd=wt.root)
    await run_git(
        ["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "evil"], cwd=wt.root
    )


def test_file_staged_outside_the_repo_dir_is_not_committed(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            await _stage_outside(wt)
            await commit_branch(
                wt, branch="apimend/x", files=["a.py"], expected_diff=verified, message="m"
            )

    asyncio.run(scenario())

    tree = asyncio.run(run_git(["ls-tree", "-r", "--name-only", "apimend/x"], cwd=git_repo))
    assert tree.split() == ["sub/a.py"]


@pytest.mark.parametrize("detached", [False, True])
def test_commit_refuses_a_worktree_head_that_moved_after_verification(
    git_repo: Path, detached: bool
) -> None:
    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            await _move_head(wt)
            if detached:
                await commit_detached(wt, files=["a.py"], expected_diff=verified, message="m")
            else:
                await commit_branch(
                    wt, branch="apimend/x", files=["a.py"], expected_diff=verified, message="m"
                )

    with pytest.raises(SandboxError, match="HEAD moved"):
        asyncio.run(scenario())
    listed = asyncio.run(run_git(["branch", "--list", "apimend/x"], cwd=git_repo))
    assert listed.strip() == ""


def test_commit_refuses_a_tree_with_files_outside_the_named_ones(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = sandbox.run_command

    async def extra_file(argv: Sequence[str], **kwargs: Any) -> CommandResult:
        if "write-tree" in argv:  # an entry outside sub/, invisible to the --relative diff
            blob = await real(["git", "hash-object", "-w", "--stdin"], cwd=kwargs["cwd"])
            await real(
                [
                    "git",
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"100644,{blob.stdout.strip()},x.py",
                ],
                cwd=kwargs["cwd"],
                env=kwargs.get("env"),
            )
        return await real(argv, **kwargs)

    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
            verified = await diff(wt.repo_dir)
            monkeypatch.setattr(sandbox, "run_command", extra_file)
            await commit_branch(
                wt, branch="apimend/x", files=["a.py"], expected_diff=verified, message="m"
            )

    with pytest.raises(SandboxError, match="does not match the verified change"):
        asyncio.run(scenario())
    monkeypatch.undo()
    listed = asyncio.run(run_git(["branch", "--list", "apimend/x"], cwd=git_repo))
    assert listed.strip() == ""


def test_commit_of_a_deleted_file_removes_it_from_the_tree(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            (wt.repo_dir / "a.py").unlink()
            await commit_branch(
                wt,
                branch="apimend/x",
                files=["a.py"],
                expected_diff=await diff(wt.repo_dir),
                message="m",
            )

    asyncio.run(scenario())

    tree = asyncio.run(run_git(["ls-tree", "-r", "--name-only", "apimend/x"], cwd=git_repo))
    assert tree.split() == []


def test_commit_with_nothing_to_commit_is_refused_without_a_branch(git_repo: Path) -> None:
    async def scenario() -> None:
        async with worktree(git_repo / "sub") as wt:
            await commit_branch(
                wt, branch="apimend/x", files=["a.py"], expected_diff="", message="m"
            )

    with pytest.raises(SandboxError, match="nothing to commit"):
        asyncio.run(scenario())
    listed = asyncio.run(run_git(["branch", "--list", "apimend/x"], cwd=git_repo))
    assert listed.strip() == ""


# --- what a command leaves behind (Linux: apimend becomes a child subreaper) ---

_linux_only = pytest.mark.skipif(sys.platform != "linux", reason="subreaper is Linux-only")

# Forks; the child leaves the process group, waits, then writes a marker file.
_DETACH_SCRIPT = """
import os, sys, time
marker = sys.argv[1]
if os.fork() == 0:
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    time.sleep(1)
    open(marker, "w").close()
    os._exit(0)
{parent}
"""

# The detached grandchild keeps the inherited stdout/stderr (so it holds the pipes open),
# records its pid, and sleeps; it writes the marker only if it survives that long.
_HOLDER_SCRIPT = """
import os, sys, time
marker, pidfile = sys.argv[1], sys.argv[2]
if os.fork() == 0:
    os.setsid()
    with open(pidfile, "w") as handle:
        handle.write(str(os.getpid()))
    time.sleep(5)
    open(marker, "w").close()
    os._exit(0)
{parent}
"""


def _kill_holder(pidfile: Path) -> None:
    if pidfile.exists() and pidfile.read_text().strip().isdigit():
        with suppress(ProcessLookupError):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


@_linux_only
def test_stdio_holding_grandchild_is_killed_when_the_parent_exits(tmp_path: Path) -> None:
    marker, pidfile = tmp_path / "marker", tmp_path / "pid"
    script = _HOLDER_SCRIPT.format(parent="")
    argv = [PY, "-c", script, str(marker), str(pidfile)]
    start = time.monotonic()
    try:
        result = asyncio.run(run_command(argv, cwd=tmp_path, timeout=10))
        assert result.returncode == 0
        assert time.monotonic() - start < 1
        time.sleep(5.5)
        assert not marker.exists()
    finally:
        _kill_holder(pidfile)


@_linux_only
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_stdio_holding_grandchild_is_killed_on_timeout(tmp_path: Path) -> None:
    marker, pidfile = tmp_path / "marker", tmp_path / "pid"
    script = _HOLDER_SCRIPT.format(parent="time.sleep(30)")
    argv = [PY, "-c", script, str(marker), str(pidfile)]
    start = time.monotonic()
    try:
        with pytest.raises(SandboxError, match="timed out"):
            asyncio.run(run_command(argv, cwd=tmp_path, timeout=0.5))
        assert time.monotonic() - start < 3
        time.sleep(5.5)
        assert not marker.exists()
    finally:
        _kill_holder(pidfile)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_timeout_is_bounded_when_a_grandchild_holds_the_pipes(tmp_path: Path) -> None:
    marker, pidfile = tmp_path / "marker", tmp_path / "pid"
    script = _HOLDER_SCRIPT.format(parent="time.sleep(30)")
    argv = [PY, "-c", script, str(marker), str(pidfile)]
    start = time.monotonic()
    try:
        with pytest.raises(SandboxError, match="timed out"):
            asyncio.run(run_command(argv, cwd=tmp_path, timeout=0.5))
        assert time.monotonic() - start < 4
    finally:
        _kill_holder(pidfile)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_cancelling_is_bounded_when_a_grandchild_holds_the_pipes(tmp_path: Path) -> None:
    marker, pidfile = tmp_path / "marker", tmp_path / "pid"
    script = _HOLDER_SCRIPT.format(parent="time.sleep(30)")
    argv = [PY, "-c", script, str(marker), str(pidfile)]
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(asyncio.wait_for(run_command(argv, cwd=tmp_path), 0.3))
        assert time.monotonic() - start < 4
    finally:
        _kill_holder(pidfile)


@_linux_only
def test_detached_grandchild_is_killed_on_exit(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    script = _DETACH_SCRIPT.format(parent="")
    asyncio.run(run_command([PY, "-c", script, str(marker)], cwd=tmp_path))
    time.sleep(1.5)
    assert not marker.exists()


@_linux_only
def test_detached_grandchild_is_killed_on_timeout(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    script = _DETACH_SCRIPT.format(parent="time.sleep(5)")
    with pytest.raises(SandboxError, match="timed out"):
        asyncio.run(run_command([PY, "-c", script, str(marker)], cwd=tmp_path, timeout=0.5))
    time.sleep(1.5)
    assert not marker.exists()


@_linux_only
def test_concurrent_commands_do_not_kill_each_other(tmp_path: Path) -> None:
    marker = tmp_path / "long-marker"
    long_script = "import sys, time; time.sleep(1.5); open(sys.argv[1], 'w').close()"

    async def both() -> tuple[CommandResult, CommandResult]:
        return await asyncio.gather(
            run_command([PY, "-c", long_script, str(marker)], cwd=tmp_path),
            run_command([PY, "-c", "pass"], cwd=tmp_path),
        )

    long, quick = asyncio.run(both())
    assert long.returncode == 0
    assert quick.returncode == 0
    assert marker.exists()


def test_reap_orphans_is_a_no_op_without_subreaper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def boom(live: object) -> int:
        raise AssertionError("_reap_orphans must not run without a subreaper")

    monkeypatch.setattr(sandbox, "_become_subreaper", lambda: False)
    monkeypatch.setattr(sandbox, "_reap_orphans", boom)
    result = asyncio.run(run_command([PY, "-c", "pass"], cwd=tmp_path))
    assert result.returncode == 0


# A grandchild that leaves the group, then keeps forking and letting the parent exit, so
# its pid is never the same twice. Bounded by time and by count, so a broken reap can't
# leave a runaway on CI: it writes the marker only if it outlives the run.
_HOPPER_SCRIPT = """
import os, sys, time
marker = sys.argv[1]
if os.fork() == 0:
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    end = time.monotonic() + 3
    for _ in range(20000):
        if time.monotonic() > end:
            break
        try:
            if os.fork() != 0:
                os._exit(0)
        except OSError:
            os._exit(1)
    open(marker, "w").close()
    os._exit(0)
"""


@_linux_only
def test_a_fork_hopping_grandchild_does_not_outlive_the_run(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    with suppress(SandboxError):  # stopped and reaped, or refused: either way it's gone
        asyncio.run(run_command([PY, "-c", _HOPPER_SCRIPT, str(marker)], cwd=tmp_path))
    time.sleep(3.5)
    assert not marker.exists()


_Table = dict[int, tuple[int, str, int]]  # pid -> (ppid, state, pgrp)


def _fake_procs(
    monkeypatch: pytest.MonkeyPatch, table: Callable[[], _Table]
) -> tuple[list[tuple[str, int, int]], list[int]]:
    """Stub the process table and every signal. Returns the (call, target, signal) sent,
    in order, and the pids waited for; a waited-for pid leaves later scans."""
    sent: list[tuple[str, int, int]] = []
    reaped: list[int] = []

    def kill(pid: int, sig: int) -> None:
        sent.append(("kill", pid, sig))

    def killpg(group: int, sig: int) -> None:
        sent.append(("killpg", group, sig))

    def waitpid(pid: int, flags: int) -> tuple[int, int]:
        reaped.append(pid)
        return (pid, 0)

    def scan() -> _Table:
        return {pid: entry for pid, entry in table().items() if pid not in reaped}

    monkeypatch.setattr(sandbox, "_proc_table", scan)
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(os, "waitpid", waitpid)
    return sent, reaped


_reap = sandbox._reap_orphans  # pyright: ignore[reportPrivateUsage]


def test_the_reap_stops_every_process_before_killing_any(monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    empty: _Table = {}
    rounds = iter([{100: (me, "S", 100), 101: (100, "R", 100), 102: (101, "S", 102)}])
    sent, _ = _fake_procs(monkeypatch, lambda: next(rounds, empty))

    assert asyncio.run(_reap(set())) == 1

    signals = [sig for _, _, sig in sent]
    first_kill = signals.index(signal.SIGKILL)
    assert set(signals[:first_kill]) == {signal.SIGSTOP}
    assert set(signals[first_kill:]) == {signal.SIGKILL}
    stopped = {pid for call, pid, sig in sent if call == "kill" and sig == signal.SIGSTOP}
    assert stopped == {100, 101, 102}
    groups = {pid for call, pid, sig in sent if call == "killpg" and sig == signal.SIGSTOP}
    assert groups == {100, 102}


def test_the_reap_fails_closed_when_orphans_keep_coming(monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    pids = iter(range(1000, 100000))

    def table() -> _Table:
        pid = next(pids)
        return {pid: (me, "R", pid)}  # a new pid every scan

    _fake_procs(monkeypatch, table)

    with pytest.raises(SandboxError, match="could not be stopped"):
        asyncio.run(_reap(set()))


def test_the_reap_waits_for_zombies_and_leaves_live_commands_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    me = os.getpid()
    own = os.getpgrp()
    sent, reaped = _fake_procs(
        monkeypatch,
        lambda: {
            200: (me, "Z", 200),
            201: (me, "Z", 300),  # in a live command's group
            202: (me, "Z", own),  # in apimend's own group
            300: (me, "S", 300),
            301: (300, "S", 300),
        },
    )

    assert asyncio.run(_reap({300})) == 0
    assert sorted(reaped) == [200, 201, 202]
    assert not [target for _, target, _ in sent if target in {300, 301, own}]


def test_the_reap_stops_the_group_of_a_zombie_whose_successor_it_never_saw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A process that forks and exits faster than /proc can be read leaves only zombies
    # in the scan; its live successor is in the same process group.
    me = os.getpid()
    empty: _Table = {}
    rounds = iter([{500: (me, "Z", 500), 501: (me, "Z", 500)}])
    sent, reaped = _fake_procs(monkeypatch, lambda: next(rounds, empty))

    asyncio.run(_reap(set()))

    assert sent.index(("killpg", 500, signal.SIGSTOP)) < sent.index(("killpg", 500, signal.SIGKILL))
    assert sorted(reaped) == [500, 501]


def test_a_scan_that_found_zombies_is_followed_by_another(monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    empty: _Table = {}
    rounds = iter([{500: (me, "Z", 500)}, {600: (me, "R", 700)}])
    sent, _ = _fake_procs(monkeypatch, lambda: next(rounds, empty))

    assert asyncio.run(_reap(set())) == 1
    assert ("kill", 600, signal.SIGKILL) in sent
    assert ("killpg", 700, signal.SIGKILL) in sent


def test_run_command_fails_closed_when_the_reap_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def unstoppable(live: object) -> int:
        raise SandboxError("processes left by the command could not be stopped")

    monkeypatch.setattr(sandbox, "_become_subreaper", lambda: True)
    monkeypatch.setattr(sandbox, "_reap_orphans", unstoppable)
    with pytest.raises(SandboxError, match="could not be stopped"):
        asyncio.run(run_command([PY, "-c", "pass"], cwd=tmp_path))
