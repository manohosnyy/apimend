"""Webhook check: run rewritten handlers on a spec fixture and record what they read.

A handler that reads the old key with `.get()` raises nothing on the new payload, so
running it is not enough: the harness (`_webhook_harness.py`, stdlib only) runs in the
repo's own interpreter and records every payload key each handler reads, as JSON
pointers, never the values. `handler_problems` compares the reads with the migration.
"""

from __future__ import annotations

import keyword
import os
import tempfile
from collections.abc import Mapping, Sequence
from importlib.resources import files
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from apimend.errors import SandboxError, ToolError
from apimend.tools.checks import pythonpath_for
from apimend.tools.sandbox import run_command

HARNESS_MODULE = "apimend_webhook_harness"
HANDLER_TIMEOUT = 120.0
_MAX_STDERR_LINES = 5


class WebhookJob(BaseModel):
    """Call `module.function(fixture)` once."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    module: str
    function: str
    fixture: dict[str, Any]


class WebhookRun(BaseModel):
    """What one job read (JSON pointers, first-read order) and how it ended."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    reads: list[str]
    error: str | None = None  # "<Type>: <message>"
    phase: Literal["import", "call"] | None = None


_RUNS = TypeAdapter(list[WebhookRun])
_JOBS = TypeAdapter(list[WebhookJob])


def install_harness(directory: Path) -> Path:
    """Write the harness script into `directory`; return its path."""
    directory.mkdir(parents=True, exist_ok=True)
    source = files("apimend.tools").joinpath("_webhook_harness.py").read_text(encoding="utf-8")
    script = directory / f"{HARNESS_MODULE}.py"
    script.write_text(source, encoding="utf-8")
    return script


def _read_runs(results: Path, jobs: Sequence[WebhookJob]) -> list[WebhookRun]:
    if not results.exists():
        raise ToolError("the webhook handler harness wrote no results")
    try:
        runs = _RUNS.validate_json(results.read_bytes())
    except ValidationError as exc:
        raise ToolError(
            f"the webhook handler harness wrote invalid results ({exc.error_count()} errors)"
        ) from exc
    if [run.id for run in runs] != [job.id for job in jobs]:
        raise ToolError("the webhook handler harness results do not match its jobs")
    return runs


async def run_webhook_handlers(
    python: Path,
    repo_dir: Path,
    jobs: Sequence[WebhookJob],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = HANDLER_TIMEOUT,
) -> list[WebhookRun]:
    """Run each job's handler in the repo's interpreter, in one process, in job order.

    `env` adds variables the user chose to pass through (`--pass-env`). A timeout, a
    non-zero exit or missing results raise `ToolError`: verification fails closed."""
    if not jobs:
        return []
    ids = [job.id for job in jobs]
    if len(set(ids)) != len(ids):
        raise ToolError("duplicate webhook job ids")
    with tempfile.TemporaryDirectory(prefix="apimend-webhooks-") as tmp:
        harness = install_harness(Path(tmp) / "harness")
        jobs_file = Path(tmp) / "jobs.json"
        jobs_file.write_bytes(_JOBS.dump_json(list(jobs)))
        results = Path(tmp) / "results.json"
        child_env = dict(env or {})
        path = pythonpath_for(repo_dir)
        if caller_path := child_env.get("PYTHONPATH"):
            path = os.pathsep.join([path, caller_path])
        child_env.update(PYTHONPATH=path, PYTHONDONTWRITEBYTECODE="1")
        argv = [str(python), str(harness), str(jobs_file), str(results)]
        try:
            result = await run_command(argv, cwd=repo_dir, timeout=timeout, env=child_env)
        except SandboxError as exc:
            if "timed out" in str(exc):
                raise ToolError(
                    f"the webhook handler harness timed out after {timeout:.0f}s"
                ) from exc
            raise ToolError(f"cannot run the webhook handler harness: {exc}") from exc
        if result.returncode != 0:
            tail = " | ".join(result.stderr.strip().splitlines()[-_MAX_STDERR_LINES:])
            raise ToolError(
                f"the webhook handler harness exited with {result.returncode}"
                + (f": {tail}" if tail else "")
            )
        return _read_runs(results, jobs)


def module_for(file: str) -> str | None:
    """The import name of a repo-relative Python file (`src/` layout aware), or None."""
    path = PurePosixPath(file)
    if path.suffix != ".py":
        return None
    parts = [*path.parent.parts, path.stem]
    if len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(p.isidentifier() and not keyword.iskeyword(p) for p in parts):
        return None
    return ".".join(parts)


# The harness records enumerating a dict at `<pointer>` as `<pointer>/~*`. A real key's
# segment never contains an unescaped `~`, so no key read can equal or fake the marker.
ENUMERATED = "/~*"


def _reads_at(run: WebhookRun, pointer: str) -> bool:
    """Whether the handler read `pointer` or below it. Enumeration markers don't count."""
    return any(
        not read.endswith(ENUMERATED) and (read == pointer or read.startswith(pointer + "/"))
        for read in run.reads
    )


def _parent(pointer: str) -> str:
    return pointer.rsplit("/", 1)[0]


def handler_problems(run: WebhookRun, *, old_path: str, new_path: str) -> list[str]:
    """Why a handler run fails the `webhooks` check; empty when it passes.

    An import-phase error is not listed: the handler was never called, so the check
    is `error` rather than `failed`, and the caller reports it as such.

    Enumerating the old field's parent (`dict(charge)`, `{**charge}`, a loop over its
    keys or items) is a problem: a stale read on that unwatched copy cannot be ruled
    out. Only the direct parent counts, so `json.dumps(event)` at the root still passes;
    copies of higher levels hold watched values, whose reads are recorded."""
    if run.phase == "import":
        return []
    problems: list[str] = []
    if run.error is not None:
        problems.append(f"raised {run.error}")
    if _reads_at(run, old_path):
        problems.append(f"still reads {old_path}")
    parent = _parent(old_path)
    if parent + ENUMERATED in run.reads:
        shown = parent or "the payload root"
        problems.append(f"enumerates {shown}; a stale read on a copy cannot be ruled out")
    if not _reads_at(run, new_path):
        problems.append(f"never read {new_path}")
    return problems
