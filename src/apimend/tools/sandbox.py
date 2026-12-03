"""The only place apimend shells out: isolated subprocesses and git worktrees.

Commands never go through a shell, run in their own process group (killed whole on
timeout), and see only an allowlisted environment, so apimend's own credentials
(`GITHUB_TOKEN`, model keys) never reach the consumer code being tested.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import tempfile
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from apimend.errors import SandboxError
from apimend.log import get_logger

_log = get_logger("apimend.tools.sandbox")

ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "USERPROFILE",
)
MAX_OUTPUT_BYTES = 1_048_576  # keep the last 1 MiB of each stream
DEFAULT_TIMEOUT = 60.0
_CHUNK = 65_536
_BOT_IDENTITY = ("-c", "user.name=apimend", "-c", "user.email=apimend@localhost")


class CommandResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


def _child_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOWLIST}
    env.update(extra or {})
    return env


async def _tail(stream: asyncio.StreamReader | None, limit: int) -> str:
    if stream is None:
        return ""
    buf = bytearray()
    while chunk := await stream.read(_CHUNK):
        buf += chunk
        if len(buf) > limit:
            del buf[: len(buf) - limit]
    return buf.decode("utf-8", errors="replace")


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


async def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: float = DEFAULT_TIMEOUT,
    env: Mapping[str, str] | None = None,
    max_output_bytes: int = MAX_OUTPUT_BYTES,
) -> CommandResult:
    """Run `argv` (no shell). A non-zero exit is returned; a timeout or a missing
    executable raises `SandboxError`. Each stream keeps its last `max_output_bytes`."""
    args = tuple(argv)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            env=_child_env(env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise SandboxError(f"executable not found: {args[0]}") from exc
    except OSError as exc:
        raise SandboxError(f"cannot start {args[0]}: {exc}") from exc

    async def collect() -> tuple[str, str, int]:
        out, err = await asyncio.gather(
            _tail(proc.stdout, max_output_bytes), _tail(proc.stderr, max_output_bytes)
        )
        return out, err, await proc.wait()

    try:
        stdout, stderr, code = await asyncio.wait_for(collect(), timeout)
    except TimeoutError as exc:
        _kill_group(proc)
        await proc.wait()
        _log.warning("sandbox.timeout", executable=args[0], timeout=timeout)
        raise SandboxError(f"{args[0]} timed out after {timeout:.0f}s") from exc
    finally:
        # The direct child exited; descendants it left behind must not outlive the run.
        _kill_group(proc)
    return CommandResult(argv=args, returncode=code, stdout=stdout, stderr=stderr)


async def run_git(args: Sequence[str], *, cwd: Path, timeout: float = DEFAULT_TIMEOUT) -> str:
    """Run git; raise `SandboxError` with git's stderr on failure. Returns stdout."""
    result = await run_command(["git", *args], cwd=cwd, timeout=timeout)
    if result.returncode != 0:
        command = next((a for a in args if not a.startswith("-") and "=" not in a), "")
        raise SandboxError(f"git {command} failed: {result.stderr.strip()}".replace("  ", " "))
    return result.stdout


@dataclass(frozen=True)
class Worktree:
    git_root: Path  # top level of the user's repository
    root: Path  # top level of the worktree
    repo_dir: Path  # the scanned repo inside the worktree (may be a subdirectory)
    base_commit: str


async def create_worktree(repo: Path) -> Worktree:
    """A detached worktree of `repo`'s HEAD in a fresh temp dir."""
    repo = repo.resolve()
    probe = await run_command(["git", "rev-parse", "--show-toplevel"], cwd=repo)
    if probe.returncode != 0:
        raise SandboxError(f"{repo} is not inside a git repository")
    git_root = Path(probe.stdout.strip()).resolve()
    base = (await run_git(["rev-parse", "HEAD"], cwd=git_root)).strip()
    root = Path(tempfile.mkdtemp(prefix="apimend-")).resolve() / "worktree"
    try:
        await run_git(["worktree", "add", "--quiet", "--detach", str(root), "HEAD"], cwd=git_root)
    except SandboxError:
        shutil.rmtree(root.parent, ignore_errors=True)
        raise
    _log.info("sandbox.worktree_created", base_commit=base)
    return Worktree(
        git_root=git_root,
        root=root,
        repo_dir=root / repo.relative_to(git_root),
        base_commit=base,
    )


async def remove_worktree(wt: Worktree) -> None:
    try:
        await run_git(["worktree", "remove", "--force", str(wt.root)], cwd=wt.git_root)
    finally:
        shutil.rmtree(wt.root.parent, ignore_errors=True)
        with suppress(SandboxError):
            await run_git(["worktree", "prune"], cwd=wt.git_root)


@asynccontextmanager
async def worktree(repo: Path) -> AsyncGenerator[Worktree, None]:
    wt = await create_worktree(repo)
    try:
        yield wt
    finally:
        await remove_worktree(wt)


# Fixed prefixes and no textconv: the output must not depend on the user's git config,
# so the working-tree diff and the staged diff of the same change compare equal.
_DIFF_OPTIONS = (
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--relative",
)


async def diff(repo_dir: Path) -> str:
    """Unified diff of uncommitted changes, paths relative to `repo_dir`."""
    return await run_git(["diff", *_DIFF_OPTIONS], cwd=repo_dir)


async def file_at_head(repo_dir: Path, file: str) -> str | None:
    """`file` (relative to `repo_dir`) as committed at `HEAD`; None if it isn't there.

    Read as UTF-8 with replacement: callers compare sources, they never write them."""
    result = await run_command(
        ["git", "--literal-pathspecs", "show", f"HEAD:./{file}"], cwd=repo_dir
    )
    if result.returncode != 0:
        return None
    return result.stdout


async def reset(repo_dir: Path) -> None:
    """Discard every uncommitted edit to tracked files under `repo_dir`."""
    await run_git(["checkout", "--", "."], cwd=repo_dir)


async def changed_files(repo_dir: Path) -> list[str]:
    # -z: raw paths, not C-quoted (which `git add` would not understand).
    out = await run_git(["diff", "--name-only", "--relative", "-z"], cwd=repo_dir)
    return sorted(name for name in out.split("\0") if name)


async def _check_branch(git_root: Path, branch: str) -> None:
    check = await run_command(["git", "check-ref-format", "--branch", branch], cwd=git_root)
    if check.returncode != 0:
        raise SandboxError(f"invalid branch name: {branch!r}")
    exists = await run_command(
        ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=git_root
    )
    if exists.returncode == 0:
        raise SandboxError(f"branch {branch} already exists; delete it or choose another name")


async def check_new_branch(repo: Path, branch: str) -> None:
    """Fail early if `branch` is not a valid, unused branch name in `repo`'s repository."""
    git_root = Path((await run_git(["rev-parse", "--show-toplevel"], cwd=repo)).strip())
    await _check_branch(git_root, branch)


async def commit_branch(
    wt: Worktree, *, branch: str, files: Sequence[str], expected_diff: str, message: str
) -> str:
    """Commit exactly `files` (relative to `repo_dir`) on a new local branch; return its sha.

    The staged change must equal `expected_diff` (the verified `diff()` output): the
    repo's tests ran in this worktree and could have changed the files since, and the
    commit must hold what was verified and passed the secret guard, nothing else.
    Paths are literal, so a file name is never read as pathspec magic.

    The commit is made on the detached worktree HEAD and the branch is created only
    afterwards, atomically (`update-ref` with an empty old value refuses an existing
    ref), so a failed commit leaves no branch behind. The repo's commit hooks and
    signing are skipped: hooks could change the verified files, and signing needs
    agents the sandbox does not pass through. The user reviews the branch anyway.
    """
    await _check_branch(wt.root, branch)
    await run_git(["--literal-pathspecs", "add", "--", *files], cwd=wt.repo_dir)
    staged = await run_git(["diff", "--cached", *_DIFF_OPTIONS], cwd=wt.repo_dir)
    if staged != expected_diff:
        await run_git(["reset", "--quiet"], cwd=wt.root)
        raise SandboxError("the fixed files changed after verification; nothing was committed")
    await run_git(
        [
            *_BOT_IDENTITY,
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--no-verify",
            "-m",
            message,
        ],
        cwd=wt.root,
    )
    sha = (await run_git(["rev-parse", "HEAD"], cwd=wt.root)).strip()
    try:
        await run_git(["update-ref", f"refs/heads/{branch}", sha, ""], cwd=wt.root)
    except SandboxError as exc:
        raise SandboxError(
            f"branch {branch} already exists; delete it or choose another name"
        ) from exc
    _log.info("sandbox.branch_committed", branch=branch, files=len(files))
    return sha
