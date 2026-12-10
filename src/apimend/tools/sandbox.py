"""The only place apimend shells out: isolated subprocesses and git worktrees.

Commands never go through a shell, run in their own process group (killed whole on
timeout), and see only an allowlisted environment, so apimend's own credentials
(`GITHUB_TOKEN`, model keys) never reach the consumer code being tested.
"""

from __future__ import annotations

import asyncio
import ctypes
import functools
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import AsyncGenerator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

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
_OBJECT_ID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # SHA-1 or SHA-256
# Git is found here, never through PATH (a writable directory early on PATH could plant
# a `git` that receives the push token), and never from a directory the user can write.
TRUSTED_GIT_DIRS: Final = ("/usr/bin", "/bin", "/usr/local/bin")
# No repo hook and no repo-configured fsmonitor command runs for any git invocation.
# Git's own background maintenance must not detach: the reap after a command would kill it.
# Replace refs are ignored: they would make git read a different object than the one an
# id names, while push sends the real one. A top-level option, so it comes first.
GIT_ISOLATION: Final = (
    "--no-replace-objects",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "gc.autoDetach=false",
    "-c",
    "maintenance.autoDetach=false",
)
_BOT_ENV = {
    "GIT_AUTHOR_NAME": "apimend",
    "GIT_AUTHOR_EMAIL": "apimend@localhost",
    "GIT_COMMITTER_NAME": "apimend",
    "GIT_COMMITTER_EMAIL": "apimend@localhost",
}


class CommandResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


def _trusted_real(path: str, *, directory: bool = False) -> str | None:
    """`path` resolved, if the resolved file is a regular executable (or, with
    `directory`, a directory) and neither it nor any ancestor directory can be replaced
    by this user: no group/world write, and owned by root (or, for a non-root user, by
    anyone but that user)."""
    real = os.path.realpath(path)
    euid = os.geteuid()
    current = real
    while True:
        try:
            st = os.stat(current)
        except OSError:
            return None
        if current == real and (
            not stat.S_ISDIR(st.st_mode)
            if directory
            else not stat.S_ISREG(st.st_mode) or not st.st_mode & 0o111
        ):
            return None
        if st.st_mode & 0o022:
            return None
        if not (st.st_uid == 0 or (euid != 0 and st.st_uid != euid)):
            return None
        # access(2) honours ACLs, which owner and mode bits do not show. Root passes it
        # for everything, so it only means something for a non-root user.
        if euid != 0 and os.access(current, os.W_OK):
            return None
        parent = os.path.dirname(current)
        if parent == current:
            return real
        current = parent


# The only environment the two helpers below give the programs they run: nothing the
# repo's tests could have set for this process reaches them.
_FIXED_ENV: Final = {"PATH": "/usr/bin:/bin"}
_XCRUN_SHIM: Final = "/usr/bin/git"
_XCRUN: Final = "/usr/bin/xcrun"
# Root-owned, unlike a git inside Xcode.app: /Applications is writable by admin users.
_CLT_GIT: Final = "/Library/Developer/CommandLineTools/usr/bin/git"


def _past_xcrun(real: str) -> str:
    """On macOS `/usr/bin/git` is a shim that asks xcrun which git to run, and xcrun
    reads a per-user cache and environment variables (`DEVELOPER_DIR`, `xcrun_db`) the
    repo's tests could set or write. The shim is resolved once, with a fixed
    environment and no cache, and the git it names is run directly. When that git fails
    the rule (one inside Xcode.app does), the Command Line Tools git is used if it
    passes."""
    if sys.platform != "darwin" or real != _XCRUN_SHIM:
        return real
    advice = (
        "; set APIMEND_GIT to an absolute path to a git this user cannot write, "
        "or install the Command Line Tools and run "
        "`sudo xcode-select -s /Library/Developer/CommandLineTools`"
    )
    xcrun = _trusted_real(_XCRUN)
    if xcrun is None:
        raise SandboxError(f"{_XCRUN_SHIM} is an xcrun shim but {_XCRUN} is not trusted{advice}")
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [xcrun, "--find", "git"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**_FIXED_ENV, "xcrun_nocache": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxError(f"cannot run {xcrun} --find git: {exc}{advice}") from exc
    found = done.stdout.strip()
    resolved = _trusted_real(found) if done.returncode == 0 and os.path.isabs(found) else None
    if resolved is not None and resolved != _XCRUN_SHIM:
        return resolved
    fallback = _trusted_real(_CLT_GIT)
    if fallback is not None and fallback != _XCRUN_SHIM:
        return fallback
    named = repr(found) if found else "nothing"
    raise SandboxError(
        f"xcrun named {named} behind {_XCRUN_SHIM}, which is not a trusted git, "
        f"and {_CLT_GIT} is not trusted either{advice}"
    )


@functools.cache
def trusted_git() -> str:
    """Resolved absolute path of a git the current user cannot replace.

    Searched in `TRUSTED_GIT_DIRS`, or `APIMEND_GIT` if set. The resolved path is
    returned (and cached), never a symlink that could be re-pointed, and on macOS never
    the xcrun shim (`_past_xcrun`). Resolved on first use."""
    override = os.environ.get("APIMEND_GIT")
    if override:
        real = _trusted_real(override) if os.path.isabs(override) else None
        if real is None:
            raise SandboxError(
                f"APIMEND_GIT={override!r} must be an absolute path to an executable git "
                "whose file and directories this user cannot write"
            )
        return _past_xcrun(real)
    for directory in TRUSTED_GIT_DIRS:
        real = _trusted_real(os.path.join(directory, "git"))
        if real is not None:
            return _past_xcrun(real)
    raise SandboxError(
        "no trusted git found (it must be in a directory this user cannot write); "
        f"searched {', '.join(TRUSTED_GIT_DIRS)}; set APIMEND_GIT to an absolute path"
    )


@functools.cache
def git_exec_path() -> str:
    """The trusted git's `--exec-path`, so token-bearing git finds its helpers without
    PATH. Asked with a fixed environment (a `GIT_EXEC_PATH` in apimend's own would be
    echoed back), and held to the same rule as the git itself."""
    git = trusted_git()
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [git, "--exec-path"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=dict(_FIXED_ENV),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxError(f"cannot run {git} --exec-path: {exc}") from exc
    path = done.stdout.strip()
    if done.returncode != 0 or not path:
        raise SandboxError(f"{git} --exec-path failed")
    real = _trusted_real(path, directory=True) if os.path.isabs(path) else None
    if real is None:
        raise SandboxError(
            f"{git} --exec-path names {path!r}, a directory this user could write; "
            "set APIMEND_GIT to a git installed outside this user's reach"
        )
    return real


def _own_environment_paths(path: str) -> str:
    prefix = os.path.realpath(sys.prefix)
    kept: list[str] = []
    for entry in path.split(os.pathsep):
        real = os.path.realpath(entry) if entry else entry
        if real and (real == prefix or real.startswith(prefix + os.sep)):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def _child_env(extra: Mapping[str, str] | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOWLIST}
    if "PATH" in env and sys.prefix != sys.base_prefix:  # only inside a venv
        env["PATH"] = _own_environment_paths(env["PATH"])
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


# Linux only: a child that leaves its process group (setsid) escapes `_kill_group`. As a
# child subreaper apimend inherits such orphans, so it can find, kill and reap them. Other
# platforms keep the best-effort group kill.
_PR_SET_CHILD_SUBREAPER: Final = 36
_REAP_ROUNDS: Final = 50
_REAP_PAUSE: Final = 0.01
_POLL: Final = 0.01
_KILL_WAIT: Final = 2.0  # how long to wait for a SIGKILLed child to be collected
_TAIL_GRACE: Final = 1.0
_subreaper: bool | None = None
# Pids of `run_command` children still running. asyncio owns their wait status, so
# `_reap_orphans` must never touch them. A pid leaves the set once the child watcher
# has set `returncode` (so asyncio no longer needs its wait status).
_live_pids: set[int] = set()
_spawning = 0  # spawns in flight: a forked child is not yet in `_live_pids`


def _become_subreaper() -> bool:
    """Make orphaned descendants of apimend's children reparent to apimend (Linux).
    Done once; False on other platforms or if the kernel refuses."""
    global _subreaper
    if _subreaper is not None:
        return _subreaper
    ok = False
    errno = 0
    if sys.platform == "linux":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl.argtypes = [
                ctypes.c_int,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
            ]
            libc.prctl.restype = ctypes.c_int
            ok = int(libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)) == 0
            errno = ctypes.get_errno()
        except (OSError, AttributeError):
            ok = False
    if not ok:
        if sys.platform == "linux":
            _log.warning("sandbox.subreaper_unavailable", errno=errno)
        else:
            _log.debug("sandbox.subreaper_unavailable", platform=sys.platform)
    _subreaper = ok
    return ok


def _proc_table() -> dict[int, tuple[int, str, int]]:
    """pid -> (ppid, state, pgrp) for every process in /proc (fields 4, 3 and 5 of
    /proc/<pid>/stat)."""
    table: dict[int, tuple[int, str, int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return table
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue  # exited while scanning
        # The comm field is parenthesised and may hold spaces or ")": split after the last.
        rest = text[text.rfind(")") + 2 :].split()
        if len(rest) < 3 or not all(field.lstrip("-").isdigit() for field in rest[1:3]):
            continue
        table[int(name)] = (int(rest[1]), rest[0], int(rest[2]))
    return table


_DEAD: Final = frozenset({"Z", "X"})  # a zombie can do nothing; waitpid collects it


def _signal_all(pids: Sequence[int], groups: Collection[int], sig: int) -> None:
    for group in groups:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(group, sig)
    for pid in pids:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)


async def _reap_orphans(live: Collection[int]) -> int:
    """Stop, then kill and reap, every child of apimend not in `live`, with its
    descendants and their process groups. Returns how many running (non-zombie) such
    children were killed.

    Each round stops everything it finds before it kills anything: a stopped process
    cannot fork, so one that keeps forking and exiting to change its pid is held still.
    The scan of /proc is not atomic, so such a process can be read only as the zombies it
    left: a zombie's process group is stopped and killed too (its successor is in it),
    and a round that found zombies is followed by another. Only a scan that finds no
    child outside `live` ends the reap. If orphans still appear after `_REAP_ROUNDS`
    rounds, `SandboxError`: the run stops rather than going on with something of the
    repo's still running."""
    me = os.getpid()
    own_group = os.getpgrp()
    killed: set[int] = set()
    rounds = 0
    while True:
        while _spawning:  # a child being spawned is not in `live` yet; scan only when none is
            await asyncio.sleep(_REAP_PAUSE)
        table = _proc_table()
        children: dict[int, list[int]] = {}
        for pid, (ppid, _, _) in table.items():
            children.setdefault(ppid, []).append(pid)
        mine = [pid for pid in children.get(me, []) if pid not in live]
        if not mine:
            return len(killed)
        if rounds == _REAP_ROUNDS:
            _log.warning("sandbox.reap_failed", left=len(mine))
            raise SandboxError("processes left by the command could not be stopped")
        orphans = [pid for pid in mine if table[pid][1] not in _DEAD]
        order: list[int] = []  # parents before children
        stack = list(orphans)
        while stack:
            pid = stack.pop()
            order.append(pid)
            stack.extend(children.get(pid, []))
        # A live command's group is its leader's pid (`start_new_session`): never signalled.
        groups = {
            table[pid][2]
            for pid in (*mine, *order)
            if pid in table and table[pid][2] not in live and table[pid][2] != own_group
        }
        _signal_all(order, groups, signal.SIGSTOP)
        _signal_all(order[::-1], groups, signal.SIGKILL)
        killed.update(orphans)
        for pid in mine:
            with suppress(ChildProcessError, ProcessLookupError):
                os.waitpid(pid, os.WNOHANG)
        rounds += 1
        await asyncio.sleep(_REAP_PAUSE)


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
    global _spawning
    args = tuple(argv)
    if args and args[0] == "git":
        args = (trusted_git(), *GIT_ISOLATION, *args[1:])
    reaping = _become_subreaper()
    _spawning += 1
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
    else:
        _live_pids.add(proc.pid)
    finally:
        _spawning -= 1

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    tails = [
        asyncio.ensure_future(_tail(proc.stdout, max_output_bytes)),
        asyncio.ensure_future(_tail(proc.stderr, max_output_bytes)),
    ]

    async def abort() -> None:
        # Nothing here waits without a bound: a descendant that escaped the group and
        # holds the pipes open must not hold us.
        _kill_group(proc)
        unstoppable: SandboxError | None = None
        # A child still unkillable after `_KILL_WAIT` stays in `_live_pids` (rare: D state).
        try:
            end = loop.time() + _KILL_WAIT
            while proc.returncode is None and loop.time() < end:
                await asyncio.sleep(_POLL)
        finally:
            if proc.returncode is not None:
                _live_pids.discard(proc.pid)
            if reaping:
                try:
                    await _reap_orphans(_live_pids)
                except SandboxError as exc:  # raised once the pipes are dealt with
                    unstoppable = exc
        await asyncio.wait(tails, timeout=_TAIL_GRACE)
        for task in tails:
            task.cancel()
        await asyncio.gather(*tails, return_exceptions=True)
        if unstoppable is not None:
            raise unstoppable

    try:
        # The child watcher sets `returncode` whether or not the pipes are still open.
        # Waiting on the pipes returns the moment both hit EOF (the common case); the poll
        # bound keeps a pipe-holding escapee from hiding an exited child.
        while proc.returncode is None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, _ = await asyncio.wait(tails, timeout=min(_POLL, remaining))
            if len(done) == len(tails):
                with suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), max(deadline - loop.time(), 0))
                break
        if proc.returncode is not None:
            # The direct child exited; descendants it left behind must not outlive the run.
            # Same-group background writers are cut off on purpose: nothing outlives the run.
            _kill_group(proc)
            _live_pids.discard(proc.pid)
            if reaping:
                await _reap_orphans(_live_pids)
            _, pending = await asyncio.wait(tails, timeout=max(deadline - loop.time(), 0))
            if not pending:
                return CommandResult(
                    argv=args,
                    returncode=proc.returncode,
                    stdout=tails[0].result(),
                    stderr=tails[1].result(),
                )
    except BaseException:  # includes cancellation
        await abort()
        raise
    await abort()
    _log.warning("sandbox.timeout", executable=args[0], timeout=timeout)
    raise SandboxError(f"{args[0]} timed out after {timeout:g}s")


async def run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: float = DEFAULT_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> str:
    """Run git; raise `SandboxError` with git's stderr on failure. Returns stdout."""
    result = await run_command(["git", *args], cwd=cwd, timeout=timeout, env=env)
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


def _check_rev(rev: str) -> str:
    """One revision, never an option (`--output=...`), a negation (`^a`) or a range
    (`a..b`, `a...b`)."""
    if not rev or rev.startswith(("-", "^")) or ".." in rev:
        raise SandboxError(f"invalid revision: {rev!r}")
    return rev


async def resolve_commit(git_root: Path, ref: str) -> str:
    """The full sha of the commit `ref` names; `SandboxError` if it names none."""
    result = await run_command(
        ["git", "rev-parse", "--verify", "--quiet", f"{_check_rev(ref)}^{{commit}}"],
        cwd=git_root,
    )
    sha = result.stdout.strip()
    if result.returncode != 0 or not _OBJECT_ID_RE.fullmatch(sha):
        raise SandboxError(f"unknown revision: {ref!r}")
    return sha


async def create_worktree(repo: Path, ref: str = "HEAD") -> Worktree:
    """A detached worktree of `repo` at `ref` (default HEAD) in a fresh temp dir."""
    repo = repo.resolve()
    probe = await run_command(["git", "rev-parse", "--show-toplevel"], cwd=repo)
    if probe.returncode != 0:
        raise SandboxError(f"{repo} is not inside a git repository")
    git_root = Path(probe.stdout.strip()).resolve()
    base = await resolve_commit(git_root, ref)
    root = Path(tempfile.mkdtemp(prefix="apimend-")).resolve() / "worktree"
    try:
        await run_git(["worktree", "add", "--quiet", "--detach", str(root), base], cwd=git_root)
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
async def worktree(repo: Path, ref: str = "HEAD") -> AsyncGenerator[Worktree, None]:
    wt = await create_worktree(repo, ref)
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


async def diff_since(repo_dir: Path, base: str) -> str:
    """Unified diff of the working tree against commit `base` (committed and uncommitted
    changes together), paths relative to `repo_dir`; same options as `diff`.

    `base` is resolved to one commit first: a range or a negation would make git
    compare two commits and silently leave the working tree out."""
    sha = await resolve_commit(repo_dir, base)
    return await run_git(["diff", *_DIFF_OPTIONS, sha, "--"], cwd=repo_dir)


async def files_since(repo_dir: Path, base: str) -> list[str]:
    """Files (relative to `repo_dir`) whose working-tree content differs from `base`."""
    sha = await resolve_commit(repo_dir, base)
    out = await run_git(["diff", "--name-only", "--relative", "-z", sha, "--"], cwd=repo_dir)
    return sorted(name for name in out.split("\0") if name)


async def merge_base(git_root: Path, a: str, b: str) -> str:
    """The best common ancestor of commits `a` and `b`."""
    result = await run_command(["git", "merge-base", _check_rev(a), _check_rev(b)], cwd=git_root)
    base = result.stdout.strip()
    if result.returncode == 1 and not base and not result.stderr.strip():
        raise SandboxError(f"no common ancestor of {a} and {b}")
    if result.returncode != 0 or not base:
        raise SandboxError(f"git merge-base failed: {result.stderr.strip()}")
    return base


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


async def _commit_verified(
    wt: Worktree, *, files: Sequence[str], expected_diff: str, message: str
) -> str:
    """Commit exactly `files` on `wt.base_commit` if their change equals `expected_diff`;
    return the new commit's sha. The worktree's HEAD and index are not touched.

    The repo's tests ran in this worktree, so its HEAD and index are not trusted: the
    parent is always `wt.base_commit` (a moved HEAD is refused), and the tree is built
    from a private index seeded from that commit, holding only `files`.
    """
    head = (await run_git(["rev-parse", "HEAD"], cwd=wt.root)).strip()
    if head != wt.base_commit:
        raise SandboxError("the worktree HEAD moved after verification; nothing was committed")
    base = wt.base_commit
    scratch = Path(tempfile.mkdtemp(prefix="apimend-index-"))
    try:
        index_env = {"GIT_INDEX_FILE": str(scratch / "index")}
        await run_git(["read-tree", base], cwd=wt.root, env=index_env)
        await run_git(
            ["update-index", "--add", "--remove", "--", *files], cwd=wt.repo_dir, env=index_env
        )
        staged = await run_git(
            ["diff", "--cached", *_DIFF_OPTIONS, base], cwd=wt.repo_dir, env=index_env
        )
        if staged != expected_diff:
            raise SandboxError("the fixed files changed after verification; nothing was committed")
        tree = (await run_git(["write-tree"], cwd=wt.root, env=index_env)).strip()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if tree == (await run_git(["rev-parse", f"{base}^{{tree}}"], cwd=wt.root)).strip():
        raise SandboxError("git commit failed: nothing to commit")
    # Plumbing, not `git commit`: no commit machinery (hooks, signing, config) runs, and
    # the commit is checked against the verified change before any ref points at it.
    sha = (
        await run_git(
            ["-c", "commit.gpgsign=false", "commit-tree", tree, "-p", base, "-m", message],
            cwd=wt.root,
            env=_BOT_ENV,
        )
    ).strip()
    committed = await run_git(["diff", *_DIFF_OPTIONS, base, sha], cwd=wt.repo_dir)
    names = await run_git(
        ["diff-tree", "-r", "-z", "--name-only", "--no-renames", base, sha], cwd=wt.root
    )
    prefix = wt.repo_dir.relative_to(wt.root).as_posix()
    allowed = {posixpath.normpath(posixpath.join(prefix, f)) for f in files}
    if committed != expected_diff or not {n for n in names.split("\0") if n} <= allowed:
        raise SandboxError("the commit does not match the verified change; nothing was committed")
    return sha


async def commit_branch(
    wt: Worktree, *, branch: str, files: Sequence[str], expected_diff: str, message: str
) -> str:
    """Commit exactly `files` (relative to `repo_dir`) on a new local branch; return its sha.

    The staged change must equal `expected_diff` (the verified `diff()` output): the
    repo's tests ran in this worktree and could have changed the files since, and the
    commit must hold what was verified and passed the secret guard, nothing else.
    Paths are literal, so a file name is never read as pathspec magic.

    The commit is a child of `wt.base_commit` holding only `files`, built with
    plumbing from a private index and checked against `expected_diff` and the file list
    before the branch is created (atomically: `update-ref` with an empty old value
    refuses an existing ref), so a failed commit leaves no branch behind. The user
    reviews the branch anyway.
    """
    await _check_branch(wt.root, branch)
    sha = await _commit_verified(wt, files=files, expected_diff=expected_diff, message=message)
    try:
        await run_git(["update-ref", f"refs/heads/{branch}", sha, ""], cwd=wt.root)
    except SandboxError as exc:
        raise SandboxError(
            f"branch {branch} already exists; delete it or choose another name"
        ) from exc
    _log.info("sandbox.branch_committed", branch=branch, files=len(files))
    return sha


async def commit_detached(
    wt: Worktree, *, files: Sequence[str], expected_diff: str, message: str
) -> str:
    """Commit exactly `files` (relative to `repo_dir`) on the worktree's detached HEAD and
    return the sha; no branch is created or moved (a revision is pushed by sha).

    Same checks as `commit_branch`: `expected_diff` is the verified HEAD → worktree diff,
    and the staged change must equal it; hooks and signing are skipped. A worktree whose
    HEAD is on a branch is refused, so the commit can never move a branch.
    """
    attached = await run_command(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=wt.root)
    if attached.returncode == 0:
        raise SandboxError("the worktree HEAD is not detached; nothing was committed")
    sha = await _commit_verified(wt, files=files, expected_diff=expected_diff, message=message)
    await run_git(["update-ref", "--no-deref", "HEAD", sha, wt.base_commit], cwd=wt.root)
    _log.info("sandbox.detached_committed", files=len(files))
    return sha
