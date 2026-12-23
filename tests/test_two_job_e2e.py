"""The two-job Action end to end, strict publish included (spec: "Prepare (job 1)",
"Publish (job 2)").

Each step's argv comes from `action/entrypoint.sh` (a stub `uv` prints it) with the
`env:` `action.yml` gives the step, and runs in the real CLI. Between the jobs only the
plan file crosses, as the artifact does; publish runs in its own workspace, on a fresh
`git clone --depth 1` of the run's commit. GitHub is `FakeGitHub`; pushes go to a local
bare repo seeded with `main`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from github_fake import API_URL, FakeGitHub
from respond_world import (
    ASK,
    CHECKOUT,
    DOC_EDIT,
    NEW_DOC,
    add_comment,
    build_world,
    event_for,
    models_for,
)
from typer.testing import CliRunner

from apimend import cli
from apimend.memory.store import parse_memory
from apimend.models import WritePlan
from apimend.models.write_plan import RespondPlan, parse_plan
from apimend.orchestrator.stages import build_stages
from apimend.tools.github import parse_meta
from apimend.tools.sandbox import run_command, run_git

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "action.yml"
ENTRYPOINT = ROOT / "action" / "entrypoint.sh"
TOKEN = "ghs_FAKEtoken0123456789"
RELEASE = "acmepay-2026-11-01"
BRANCH = f"apimend/{RELEASE}"
INPUTS = {
    "command": "",
    "manifest": f"acmepay/{RELEASE}",
    "spec": str(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"),
    "to-spec": str(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"),
    "config": "",
    "python": "",
    "working-directory": ".",
    "pass-env": "",
    "analysis": "full",
}
_EXPRESSION = re.compile(r"\$\{\{\s*(runner\.temp|inputs\.[A-Za-z0-9_-]+)\s*\}\}")


def _git(cwd: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=cwd)).strip()


def _step_env(name: str, runner_temp: Path, inputs: dict[str, str]) -> dict[str, str]:
    """The `env:` `action.yml` gives step `name`, its expressions filled in."""
    steps: list[dict[str, Any]] = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
    step = next(s for s in steps if s.get("name") == name)

    def value(match: re.Match[str]) -> str:
        expr = match.group(1)
        return str(runner_temp) if expr == "runner.temp" else inputs[expr.removeprefix("inputs.")]

    return {str(k): _EXPRESSION.sub(value, str(v)) for k, v in step["env"].items()}


def _argv(tmp_path: Path, env: dict[str, str]) -> list[str]:
    """The apimend argv the entrypoint builds from `env` (after `uv run ... apimend`)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "uv"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
    stub.chmod(0o755)
    path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    full = {"PATH": path, "GITHUB_ACTION_PATH": str(ROOT), **env}
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=full))
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    assert out[:5] == ["run", "--locked", "--project", str(ROOT), "apimend"]
    return out[5:]


def _private(path: Path, text: str) -> None:
    """What the Action's hand-off steps write (`umask 077 && printf ...`)."""
    path.write_text(text)
    path.chmod(0o600)


def test_prepare_then_strict_publish_opens_one_draft_pr_and_writes_memory(
    sample_git_repo: Path,
    sample_python: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = sample_git_repo  # prepare's job: the repo checked out at the workspace root
    head = _git(workspace, "rev-parse", "HEAD")
    remote = tmp_path / "remote"
    bare = remote / "acme" / "shop.git"
    bare.parent.mkdir(parents=True)
    _git(bare.parent, "init", "-q", "--bare", "shop.git")
    _git(workspace, "push", "-q", str(bare), "main")
    fake = FakeGitHub()
    fake.refs["main"] = head
    fake.set_compare(head, "main", "identical")
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    runner = CliRunner()
    # The runner's own variables, the same in both jobs of one run attempt.
    run_env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": head,
        "GITHUB_EVENT_NAME": "schedule",
        "GITHUB_STEP_SUMMARY": "",
        "GITHUB_TOKEN": "",
        "APIMEND_GITHUB_API_URL": API_URL,
        "APIMEND_GITHUB_SERVER_URL": remote.as_uri(),
    }

    # --- job 1: prepare ---------------------------------------------------------------
    prepare_temp = tmp_path / "prepare-temp"
    prepare_temp.mkdir()
    _private(prepare_temp / "apimend-token", TOKEN)
    _private(prepare_temp / "apimend-model-env", "")
    inputs = {**INPUTS, "command": "prepare", "python": str(sample_python)}
    step = _step_env("apimend prepare or respond", prepare_temp, inputs)
    env = {**run_env, **step, "RUNNER_TEMP": str(prepare_temp), "GITHUB_WORKSPACE": str(workspace)}
    argv = _argv(tmp_path, env)
    monkeypatch.chdir(workspace)

    prepared = runner.invoke(cli.app, argv, env=env)

    assert prepared.exit_code == 0, prepared.stderr + prepared.stdout
    assert {c.method for c in fake.calls} == {"GET"}
    assert not (prepare_temp / "apimend-token").exists()  # read, then deleted
    plan_file = prepare_temp / "apimend-plan.json"
    plan = WritePlan.model_validate_json(plan_file.read_text())
    assert (plan.base_sha, plan.workflow_run_id, plan.workflow_run_attempt) == (head, "4242", "1")
    [planned] = plan.pull_requests
    assert planned.branch == BRANCH

    # --- the artifact: only the plan file crosses to job 2 ----------------------------
    publish_temp = tmp_path / "publish-temp"
    (publish_temp / "apimend-plan").mkdir(parents=True)
    shutil.copy(plan_file, publish_temp / "apimend-plan" / "apimend-plan.json")
    publish_workspace = tmp_path / "publish-workspace"  # a fresh machine: no repo checkout
    publish_workspace.mkdir()
    monkeypatch.chdir(publish_workspace)
    inputs = {**INPUTS, "command": "publish"}
    publish_env = {
        **run_env,
        "RUNNER_TEMP": str(publish_temp),
        "GITHUB_WORKSPACE": str(publish_workspace),
    }

    # --- job 2, step "Check the plan's base commit": no token -------------------------
    step = _step_env("Check the plan's base commit", publish_temp, inputs)
    env = {**publish_env, **step}
    base_argv = _argv(tmp_path, env)
    calls = len(fake.calls)

    base = runner.invoke(cli.app, base_argv, env=env)

    assert "--base-only" in base_argv
    assert base.exit_code == 0, base.stderr
    assert base.stdout.strip() == f"base={head}\nkind=run"
    assert len(fake.calls) == calls

    # --- job 2, step "Check out the base commit": fresh, depth 1, no credentials ------
    _git(
        publish_workspace,
        "clone",
        "-q",
        "--depth",
        "1",
        "--branch",
        "main",
        bare.as_uri(),
        ".apimend-publish",
    )
    assert _git(publish_workspace / ".apimend-publish", "rev-parse", "HEAD") == head

    # --- job 2, step "apimend publish": the write token, strict re-checks --------------
    _private(publish_temp / "apimend-token", TOKEN)
    _private(publish_temp / "apimend-model-env", "")
    step = _step_env("apimend publish", publish_temp, inputs)
    env = {**publish_env, **step}
    send_argv = _argv(tmp_path, env)

    sent = runner.invoke(cli.app, send_argv, env=env)

    assert send_argv[send_argv.index("--checkout") + 1] == ".apimend-publish"
    assert sent.exit_code == 0, sent.stderr + sent.stdout
    assert "plan refused" not in sent.stderr
    assert sent.stdout.strip() == "Opened draft PR https://github.test/acme/shop/pull/1"
    [pull] = [c for c in fake.writes if c.path == f"/repos/{fake.repo}/pulls"]
    assert pull.json["draft"] is True
    assert pull.json["head"] == BRANCH
    meta = parse_meta(pull.json["body"])
    assert meta is not None
    assert (meta.release, meta.branch, meta.action) == (RELEASE, BRANCH, "draft_pr")
    pushed = _git(bare, "rev-parse", f"refs/heads/{BRANCH}")
    assert _git(bare, "rev-parse", f"{pushed}^") == head
    text = fake.memory_json()
    assert text is not None
    record = parse_memory(text).items["1"]
    assert (record.branch, record.action, record.change_ids) == (
        BRANCH,
        "draft_pr",
        planned.change_ids,
    )
    assert TOKEN not in prepared.stdout + prepared.stderr + sent.stdout + sent.stderr


def test_respond_two_jobs_end_to_end(
    sample_python: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`apimend respond` in the read-only job writes a plan; publish, in its own
    workspace with no checkout, re-checks it against its own event and pushes and replies
    (S10 PR 3b)."""
    world = build_world(tmp_path / "world", sample_python)
    comment = add_comment(world, f"/apimend fix {ASK}")
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event_for(comment)))

    def stages(*args: Any, **kwargs: Any) -> Any:
        return build_stages(*args, **{**kwargs, "models": models_for([DOC_EDIT]), "use_llm": True})

    monkeypatch.setattr("apimend.orchestrator.respond.build_stages", stages)
    monkeypatch.setattr(cli, "_github_transport", lambda: world.fake.transport)
    runner = CliRunner()
    run_env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": world.fake.repo,
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": _git(world.root, "rev-parse", "main"),
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_EVENT_NAME": "issue_comment",
        "GITHUB_STEP_SUMMARY": "",
        "GITHUB_TOKEN": "",
        "APIMEND_GITHUB_API_URL": API_URL,
        "APIMEND_GITHUB_SERVER_URL": world.remote.as_uri(),
    }

    # --- job 1: respond (prepare only), read-only token -------------------------------
    respond_temp = tmp_path / "respond-temp"
    respond_temp.mkdir()
    _private(respond_temp / "apimend-token", TOKEN)
    _private(respond_temp / "apimend-model-env", "")
    inputs = {**INPUTS, "command": "respond", "python": str(sample_python)}
    step = _step_env("apimend prepare or respond", respond_temp, inputs)
    env = {**run_env, **step, "RUNNER_TEMP": str(respond_temp), "GITHUB_WORKSPACE": str(world.root)}
    argv = _argv(tmp_path, env)
    monkeypatch.chdir(world.root)
    writes = len(world.fake.writes)

    prepared = runner.invoke(cli.app, argv, env=env)

    assert prepared.exit_code == 0, prepared.stderr + prepared.stdout
    assert prepared.stdout.startswith("planned: revision")
    # The Action's log shows what a model is asked about, never what the comment says.
    assert "model.asked" in prepared.stderr
    assert ASK not in prepared.stderr
    assert len(world.fake.writes) == writes  # no GitHub write in the read-only job
    assert world.remote_head() == world.head
    plan_file = respond_temp / "apimend-plan.json"
    plan = parse_plan(plan_file.read_text())
    assert isinstance(plan, RespondPlan)
    assert plan.revision is not None

    # --- the artifact: only the plan file crosses to job 2 ----------------------------
    publish_temp = tmp_path / "publish-temp"
    (publish_temp / "apimend-plan").mkdir(parents=True)
    shutil.copy(plan_file, publish_temp / "apimend-plan" / "apimend-plan.json")
    publish_workspace = tmp_path / "publish-workspace"
    publish_workspace.mkdir()
    monkeypatch.chdir(publish_workspace)
    inputs = {**INPUTS, "command": "publish"}
    publish_env = {
        **run_env,
        "RUNNER_TEMP": str(publish_temp),
        "GITHUB_WORKSPACE": str(publish_workspace),
    }

    # --- job 2, step "Check the plan's base commit": kind=respond, so no checkout ------
    step = _step_env("Check the plan's base commit", publish_temp, inputs)
    env = {**publish_env, **step}
    base = runner.invoke(cli.app, _argv(tmp_path, env), env=env)

    assert base.exit_code == 0, base.stderr
    assert base.stdout.strip() == "kind=respond"

    # --- job 2, step "apimend publish": the write token, strict re-checks --------------
    _private(publish_temp / "apimend-token", TOKEN)
    _private(publish_temp / "apimend-model-env", "")
    step = _step_env("apimend publish", publish_temp, inputs)
    env = {**publish_env, **step}

    sent = runner.invoke(cli.app, _argv(tmp_path, env), env=env)

    assert sent.exit_code == 0, sent.stderr + sent.stdout
    assert sent.stdout.strip() == "replied: revision"
    new = world.remote_head()
    assert _git(world.bare, "rev-parse", f"{new}^") == world.head
    assert NEW_DOC in _git(world.bare, "show", f"{new}:{CHECKOUT}")
    [reply] = world.replies
    assert f"Pushed {new[:7]}: changed `{CHECKOUT}`" in reply["body"]
    assert TOKEN not in prepared.stdout + prepared.stderr + sent.stdout + sent.stderr
