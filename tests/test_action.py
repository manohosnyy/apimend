"""The composite GitHub Action (`action.yml`) and the example workflows that use it."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from github_fake import API_URL, FakeGitHub
from typer.testing import CliRunner

from apimend import cli
from apimend.registry.loader import load_manifest, resolve_manifest
from apimend.tools.sandbox import run_command

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "action.yml"
ENTRYPOINT = ROOT / "action" / "entrypoint.sh"
# The step that runs prepare and respond (publish has its own steps).
MAIN_STEP = "apimend prepare or respond"
REFUSE_MODEL_KEYS = "Refuse model keys in publish and detect"
PLAN_NAME = ROOT / "action" / "plan-name.sh"
AUTO_WORKFLOW = ROOT / "examples/workflows/apimend-auto.yml"
WORKFLOW = ROOT / "examples/workflows/apimend.yml"
RESPOND_WORKFLOW = ROOT / "examples/workflows/apimend-respond.yml"


_APIMEND_USES = re.compile(r"^manohosnyy/apimend@v\d+\.\d+\.\d+$")


def _yaml(path: Path) -> dict[Any, Any]:
    return cast(dict[Any, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def test_action_is_composite_with_required_inputs() -> None:
    action = _yaml(ACTION)

    assert action["runs"]["using"] == "composite"
    inputs = action["inputs"]
    # prepare, respond and publish refuse an empty one (the entrypoint); detect takes none.
    assert inputs["manifest"]["required"] is False
    assert inputs["manifest"]["default"] == ""
    assert inputs["command"]["required"] is True
    for name in ("spec", "to-spec"):  # optional when the manifest pins its specs
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == ""
    assert inputs["github-token"]["default"] == "${{ github.token }}"
    assert {"config", "python", "working-directory", "pass-env"} <= set(inputs)


def test_action_run_scripts_never_interpolate_inputs() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    run_steps = [s for s in steps if "run" in s]

    assert run_steps
    for step in run_steps:
        assert "${{" not in step["run"], step["run"]
    main = next(s for s in run_steps if s.get("name") == MAIN_STEP)
    assert main["env"]["INPUT_MANIFEST"] == "${{ inputs.manifest }}"


def test_token_reaches_apimend_only_through_a_file_it_deletes() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    names = [s.get("name") for s in steps]
    stash = steps[names.index("Hand the token to apimend")]
    main = steps[names.index(MAIN_STEP)]
    cleanup = steps[names.index("Remove the token file")]

    assert stash["env"] == {"APIMEND_TOKEN": "${{ inputs.github-token }}"}
    assert "umask 077" in stash["run"]
    # The process that starts the repo's tests never has the token in its environment.
    assert all(
        "token" not in str(v) for k, v in main["env"].items() if k != "APIMEND_GITHUB_TOKEN_FILE"
    )
    assert "GITHUB_TOKEN" not in main["env"]
    assert main["env"]["APIMEND_GITHUB_TOKEN_FILE"] == "${{ runner.temp }}/apimend-token"
    assert cleanup["if"] == "always()"
    assert 'rm -f "$RUNNER_TEMP/apimend-token"' in cleanup["run"]


def test_model_keys_reach_apimend_only_through_a_file_it_deletes() -> None:
    action = _yaml(ACTION)
    assert action["inputs"]["model-env"]["required"] is False
    assert action["inputs"]["model-env"]["default"] == ""
    steps = action["runs"]["steps"]
    names = [s.get("name") for s in steps]
    stash = steps[names.index("Hand the model keys to apimend")]
    main = steps[names.index(MAIN_STEP)]
    cleanup = steps[names.index("Remove the token file")]

    assert stash["env"] == {"APIMEND_MODEL_ENV": "${{ inputs.model-env }}"}
    assert "umask 077" in stash["run"]
    assert '"$RUNNER_TEMP/apimend-model-env"' in stash["run"]
    # Only the stash step sees the input; the process that starts the tests gets a path.
    refuse = steps[names.index(REFUSE_MODEL_KEYS)]
    others = [s for s in steps if s is not stash and s is not refuse]
    assert all("inputs.model-env" not in str(s) for s in others)
    assert main["env"]["APIMEND_MODEL_ENV_FILE"] == "${{ runner.temp }}/apimend-model-env"
    assert cleanup["if"] == "always()"
    assert cleanup["run"].startswith("rm -f ")
    assert '"$RUNNER_TEMP/apimend-model-env"' in cleanup["run"]


def test_example_workflows_pass_model_keys_through_model_env_not_env() -> None:
    for path in (WORKFLOW, RESPOND_WORKFLOW, AUTO_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        assert "model-env: |" in text, path
        for job in _yaml(path)["jobs"].values():
            for step in job["steps"]:
                if str(step.get("uses", "")).startswith("manohosnyy/apimend@"):
                    assert "env" not in step, path


@pytest.mark.parametrize("workflow", [WORKFLOW, RESPOND_WORKFLOW], ids=lambda p: p.name)
def test_example_workflow_manifests_resolve_in_a_repo_without_apimend_files(
    workflow: Path, tmp_path: Path
) -> None:
    # A copied workflow runs in a repo that has none of apimend's sample files: every
    # `manifest:` must resolve from an empty directory (a bundled id), and since the
    # examples set no spec inputs, it must pin both specs.
    steps = [
        step
        for job in _yaml(workflow)["jobs"].values()
        for step in job["steps"]
        if _APIMEND_USES.match(str(step.get("uses", "")))
    ]
    assert steps
    for step in steps:
        with_ = step["with"]
        assert "spec" not in with_
        assert "to-spec" not in with_
        manifest = load_manifest(resolve_manifest(with_["manifest"], cwd=tmp_path))
        assert manifest.release.from_spec is not None, with_["manifest"]
        assert manifest.release.to_spec is not None, with_["manifest"]


def test_entrypoint_is_strict_and_has_no_eval() -> None:
    text = ENTRYPOINT.read_text(encoding="utf-8")

    assert "set -euo pipefail" in text
    assert "eval" not in text
    assert os.stat(ENTRYPOINT).st_mode & stat.S_IXUSR


def test_example_workflow_is_least_privilege_with_concurrency() -> None:
    workflow = _yaml(WORKFLOW)
    triggers = workflow[True] if True in workflow else workflow["on"]  # YAML 1.1: on → True

    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    assert workflow["permissions"] == {}  # each job states its own
    assert workflow["concurrency"] == {"group": "apimend", "cancel-in-progress": False}
    assert set(workflow["jobs"]) == {"prepare", "publish"}
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "prepare"
    assert publish["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
    }
    steps = workflow["jobs"]["prepare"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False
    action = next(s for s in steps if _APIMEND_USES.match(str(s.get("uses", ""))))
    assert action["with"]["command"] == "prepare"


def test_example_workflow_prepare_job_has_read_only_permissions() -> None:
    prepare = _yaml(WORKFLOW)["jobs"]["prepare"]

    assert prepare["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "issues": "read",
    }


def test_example_workflow_publish_job_runs_no_repo_code() -> None:
    steps = _yaml(WORKFLOW)["jobs"]["publish"]["steps"]

    assert len(steps) == 1
    assert _APIMEND_USES.match(str(steps[0]["uses"]))
    assert steps[0]["with"]["command"] == "publish"
    assert "run" not in steps[0]
    assert "model-env" not in steps[0]["with"]
    prepare = _yaml(WORKFLOW)["jobs"]["prepare"]["steps"][-1]["with"]
    assert steps[0]["with"]["manifest"] == prepare["manifest"]  # publish refuses another


def _run_entrypoint(tmp_path: Path, **inputs: str) -> list[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "uv"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
    stub.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_ACTION_PATH": str(ROOT),
        "RUNNER_TEMP": "/rt",
        "INPUT_COMMAND": "prepare",
        "INPUT_MANIFEST": "m.yaml",
        "INPUT_SPEC": "old.json",
        "INPUT_TO_SPEC": "new.json",
        "INPUT_CONFIG": "",
        "INPUT_PYTHON": "",
        "INPUT_WORKING_DIRECTORY": ".",
        "INPUT_PASS_ENV": "",
        **inputs,
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def test_entrypoint_builds_the_expected_argv(tmp_path: Path) -> None:
    argv = _run_entrypoint(tmp_path)

    assert argv == [
        "run",
        "--locked",
        "--project",
        str(ROOT),
        "apimend",
        "--log-level",
        "info",
        "prepare",
        ".",
        "--manifest",
        "m.yaml",
        "--plan-out",
        "/rt/apimend-plan.json",
        "--spec",
        "old.json",
        "--to-spec",
        "new.json",
    ]


def test_action_omits_empty_spec_inputs(tmp_path: Path) -> None:
    argv = _run_entrypoint(tmp_path, INPUT_SPEC="", INPUT_TO_SPEC="")

    assert argv[-2:] == ["--plan-out", "/rt/apimend-plan.json"]
    assert "--spec" not in argv
    assert "--to-spec" not in argv


def test_action_passes_one_spec_input(tmp_path: Path) -> None:
    argv = _run_entrypoint(tmp_path, INPUT_SPEC="", INPUT_TO_SPEC="new.json")

    assert argv[-2:] == ["--to-spec", "new.json"]
    assert "--spec" not in argv


def test_entrypoint_passes_the_analysis_to_prepare_only(tmp_path: Path) -> None:
    assert _run_entrypoint(tmp_path, INPUT_ANALYSIS="static")[-2:] == ["--analysis", "static"]
    assert "--analysis" not in _run_entrypoint(tmp_path, INPUT_ANALYSIS="")
    respond = _run_entrypoint(
        tmp_path, INPUT_COMMAND="respond", INPUT_ANALYSIS="static", GITHUB_EVENT_PATH="e.json"
    )
    assert "--analysis" not in respond


def test_action_has_an_analysis_input_that_defaults_to_full() -> None:
    action = _yaml(ACTION)
    main = next(s for s in action["runs"]["steps"] if s.get("name") == MAIN_STEP)

    assert action["inputs"]["analysis"]["required"] is False
    assert action["inputs"]["analysis"]["default"] == "full"
    assert main["env"]["INPUT_ANALYSIS"] == "${{ inputs.analysis }}"


def test_entrypoint_passes_optional_inputs_as_separate_arguments(tmp_path: Path) -> None:
    argv = _run_entrypoint(
        tmp_path,
        INPUT_CONFIG="cfg dir/.apimend.yml",
        INPUT_PYTHON=".venv/bin/python",
        INPUT_PASS_ENV="DATABASE_URL  OTHER_VAR",
        INPUT_WORKING_DIRECTORY="svc; rm -rf /",
    )

    assert argv[5:] == [
        "--log-level",
        "info",
        "prepare",
        "svc; rm -rf /",
        "--manifest",
        "m.yaml",
        "--plan-out",
        "/rt/apimend-plan.json",
        "--spec",
        "old.json",
        "--to-spec",
        "new.json",
        "--config",
        "cfg dir/.apimend.yml",
        "--python",
        ".venv/bin/python",
        "--pass-env",
        "DATABASE_URL",
        "--pass-env",
        "OTHER_VAR",
    ]


@pytest.mark.parametrize("names", ["BAD-NAME", "*", "$(id)"])
def test_entrypoint_rejects_invalid_pass_env_names(tmp_path: Path, names: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env = {
        "GITHUB_ACTION_PATH": str(ROOT),
        "RUNNER_TEMP": "/rt",
        "INPUT_COMMAND": "prepare",
        "INPUT_MANIFEST": "m",
        "INPUT_SPEC": "s",
        "INPUT_TO_SPEC": "t",
        "INPUT_CONFIG": "",
        "INPUT_PYTHON": "",
        "INPUT_WORKING_DIRECTORY": ".",
        "INPUT_PASS_ENV": names,
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode != 0
    assert "invalid pass-env name" in result.stderr


_SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _uses(steps: list[dict[str, Any]]) -> list[str]:
    return [str(s["uses"]) for s in steps if "uses" in s]


@pytest.mark.parametrize(
    ("workflow", "job"),
    [
        (WORKFLOW, "prepare"),
        (WORKFLOW, "publish"),
        (RESPOND_WORKFLOW, "respond"),
        (RESPOND_WORKFLOW, "publish"),
        (AUTO_WORKFLOW, "detect"),
        (AUTO_WORKFLOW, "prepare"),
        (AUTO_WORKFLOW, "publish"),
    ],
)
def test_third_party_actions_are_pinned_to_commit_shas(workflow: Path, job: str) -> None:
    action_steps = _yaml(ACTION)["runs"]["steps"]
    workflow_steps = _yaml(workflow)["jobs"][job]["steps"]
    third_party = [
        u
        for u in _uses(action_steps) + _uses(workflow_steps)
        if not u.startswith("manohosnyy/apimend@")
    ]

    assert _uses(workflow_steps)
    assert [u for u in third_party if not _SHA_PIN.match(u)] == []


def test_entrypoint_builds_respond_argv(tmp_path: Path) -> None:
    argv = _run_entrypoint(
        tmp_path, INPUT_COMMAND="respond", GITHUB_EVENT_PATH="runner/ev ent.json"
    )

    assert argv[5:] == [
        "--log-level",
        "info",
        "respond",
        ".",
        "--manifest",
        "m.yaml",
        "--plan-out",
        "/rt/apimend-plan.json",
        "--spec",
        "old.json",
        "--to-spec",
        "new.json",
        "--event",
        "runner/ev ent.json",
    ]


@pytest.mark.parametrize("command", ["run", ""], ids=["run", "empty"])
def test_action_refuses_the_run_command(tmp_path: Path, command: str) -> None:
    env = {
        "GITHUB_ACTION_PATH": str(ROOT),
        "INPUT_COMMAND": command,
        "INPUT_MANIFEST": "m",
        "INPUT_WORKING_DIRECTORY": ".",
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 2
    assert (
        "the Action now runs as two jobs (prepare, publish); see examples/workflows/apimend.yml"
        in result.stderr
    )


@pytest.mark.parametrize("command", ["prepare", "respond"])
def test_entrypoint_refuses_an_absolute_working_directory_for_prepare(
    tmp_path: Path, command: str
) -> None:
    """Publish reads working-directory relative to its checkout at the workspace root:
    prepare (and respond, its prepare job) refuses an absolute one before any work."""
    env = {
        "GITHUB_ACTION_PATH": str(ROOT),
        "RUNNER_TEMP": "/rt",
        "INPUT_COMMAND": command,
        "INPUT_MANIFEST": "m",
        "INPUT_WORKING_DIRECTORY": str(tmp_path),
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 2
    assert (
        "apimend prepare in the Action needs the repository checked out at the workspace "
        "root, with working-directory and config relative to it"
    ) in result.stderr


@pytest.mark.parametrize("command", ["prepare", "respond"])
def test_entrypoint_refuses_an_empty_manifest(tmp_path: Path, command: str) -> None:
    env = {
        "GITHUB_ACTION_PATH": str(ROOT),
        "RUNNER_TEMP": "/rt",
        "INPUT_COMMAND": command,
        "INPUT_MANIFEST": "",
        "INPUT_WORKING_DIRECTORY": ".",
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 2
    assert "manifest input is required" in result.stderr


def test_entrypoint_builds_prepare_argv(tmp_path: Path) -> None:
    argv = _run_entrypoint(
        tmp_path, INPUT_COMMAND="prepare", INPUT_CONFIG="cfg/.apimend.yml", INPUT_PASS_ENV="DB"
    )

    assert argv[5:] == [
        "--log-level",
        "info",
        "prepare",
        ".",
        "--manifest",
        "m.yaml",
        "--plan-out",
        "/rt/apimend-plan.json",
        "--spec",
        "old.json",
        "--to-spec",
        "new.json",
        "--config",
        "cfg/.apimend.yml",
        "--pass-env",
        "DB",
    ]


def test_entrypoint_builds_publish_argv(tmp_path: Path) -> None:
    base = _run_entrypoint(
        tmp_path,
        INPUT_COMMAND="publish",
        APIMEND_PUBLISH_STEP="base",
        INPUT_MANIFEST="ops/m.yaml",
        INPUT_SPEC="",
        INPUT_TO_SPEC="",
        INPUT_WORKING_DIRECTORY="svc dir",
    )
    plan = "/rt/apimend-plan/apimend-plan.json"
    assert base[5:] == ["publish", plan, "--working-directory", "svc dir", "--base-only"]

    send = _run_entrypoint(
        tmp_path,
        INPUT_COMMAND="publish",
        APIMEND_PUBLISH_STEP="send",
        INPUT_MANIFEST="ops/m.yaml",
        INPUT_CONFIG="cfg/.apimend.yml",
        INPUT_WORKING_DIRECTORY="svc dir",
    )
    assert send[5:] == [
        "publish",
        plan,
        "--working-directory",
        "svc dir",
        "--config",
        "cfg/.apimend.yml",
        "--manifest",
        "ops/m.yaml",
        "--checkout",
        ".apimend-publish",
    ]


def test_publish_and_prepare_name_the_same_working_directory_and_config(tmp_path: Path) -> None:
    inputs = {"INPUT_CONFIG": "svc/conf dir/a.yml", "INPUT_WORKING_DIRECTORY": "svc"}
    prepare = _run_entrypoint(tmp_path, INPUT_COMMAND="prepare", **inputs)
    publish = _run_entrypoint(
        tmp_path, INPUT_COMMAND="publish", APIMEND_PUBLISH_STEP="send", **inputs
    )

    prepare_dir = prepare[prepare.index("prepare") + 1]
    assert prepare_dir == publish[publish.index("--working-directory") + 1]
    assert prepare[prepare.index("--config") + 1] == publish[publish.index("--config") + 1]


def test_publish_refuses_to_run_outside_the_action_steps(tmp_path: Path) -> None:
    env = {
        "GITHUB_ACTION_PATH": str(ROOT),
        "RUNNER_TEMP": "/rt",
        "INPUT_COMMAND": "publish",
        "INPUT_MANIFEST": "ops/m.yaml",
        "INPUT_WORKING_DIRECTORY": ".",
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 2
    assert "apimend: publish runs inside the Action only" in result.stderr

    unnamed = asyncio.run(
        run_command([str(ENTRYPOINT)], cwd=tmp_path, env={**env, "INPUT_MANIFEST": ""})
    )

    assert unnamed.returncode == 2
    assert "apimend: the manifest input is required for publish" in unnamed.stderr


_EXPRESSION = re.compile(r"\$\{\{\s*(runner\.temp|inputs\.[A-Za-z0-9_-]+)\s*\}\}")


def _step_env(name: str, runner_temp: Path, inputs: dict[str, str]) -> dict[str, str]:
    """The `env:` the action gives step `name`, its `${{ }}` expressions filled in."""
    step = next(s for s in _yaml(ACTION)["runs"]["steps"] if s.get("name") == name)

    def value(match: re.Match[str]) -> str:
        expr = match.group(1)
        return str(runner_temp) if expr == "runner.temp" else inputs[expr.removeprefix("inputs.")]

    return {str(k): _EXPRESSION.sub(value, str(v)) for k, v in step["env"].items()}


def test_publish_argvs_from_the_entrypoint_parse_in_the_real_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "b" * 40
    runner_temp = tmp_path / "rt"
    (runner_temp / "apimend-plan").mkdir(parents=True)
    plan: dict[str, object] = {
        "version": 1,
        "repo": "acme/shop",
        "workflow_run_id": "4242",
        "workflow_run_attempt": "2",
        "run_id": "a" * 32,
        "release_id": "acmepay-2026-11-01",
        "base_sha": sha,
        "manifest_ref": "acmepay/acmepay-2026-11-01",
        "manifest_digest": "sha256:" + "0" * 64,
        "config_path": None,
        "working_directory": ".",
        "autonomy": "pr",
        "pull_requests": [],
        "issues": [],
        "outcome_patches": [],
        "digest": None,
        "memory_write": False,
        "notes": [],
    }
    (runner_temp / "apimend-plan" / "apimend-plan.json").write_text(json.dumps(plan))
    inputs = {
        "command": "publish",
        "manifest": "acmepay/acmepay-2026-11-01",
        "config": "",
        "working-directory": ".",
    }
    # The runner's own variables, which the entrypoint passes through untouched.
    runner_env: dict[str, str | None] = {
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SHA": sha,
        "GITHUB_EVENT_NAME": "schedule",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_TOKEN": None,
        "APIMEND_GITHUB_TOKEN_FILE": None,
        "APIMEND_MODEL_ENV_FILE": None,
        "GITHUB_STEP_SUMMARY": None,
        "APIMEND_GITHUB_API_URL": API_URL,
    }
    fake = FakeGitHub()
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    base_env = _step_env("Check the plan's base commit", runner_temp, inputs)
    base_argv = _run_entrypoint(tmp_path, RUNNER_TEMP=str(runner_temp), **base_env)[5:]
    base = runner.invoke(cli.app, base_argv, env={**runner_env, **base_env})

    assert "--checkout" not in base_argv
    assert "APIMEND_GITHUB_TOKEN_FILE" not in base_env  # and no GITHUB_TOKEN either
    assert base.exit_code == 0, base.stderr
    assert base.stdout.strip() == f"base={sha}\nkind=run"
    assert fake.calls == []

    (runner_temp / "apimend-token").write_text("ghs_FAKEtoken0123456789")
    send_env = _step_env("apimend publish", runner_temp, inputs)
    send_argv = _run_entrypoint(tmp_path, RUNNER_TEMP=str(runner_temp), **send_env)[5:]
    send = runner.invoke(cli.app, send_argv, env={**runner_env, **send_env})

    # It gets past option parsing; the fake environment (no checkout) may fail it later.
    assert send.exit_code != 2, send.stderr
    assert "Missing option" not in send.stderr
    assert "needs --checkout" not in send.stderr
    assert "needs --manifest" not in send.stderr
    assert send_argv[send_argv.index("--manifest") + 1] == "acmepay/acmepay-2026-11-01"


def test_publish_writes_the_token_file_only_right_before_the_send_step() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    names = [s.get("name") for s in steps]
    general = steps[names.index("Hand the token to apimend")]
    stash = steps[names.index("Hand the token to apimend publish")]
    send = names.index("apimend publish")

    # Prepare and respond: the token file is written first, as before. Detect gets none.
    assert general["if"] == "inputs.command != 'publish' && inputs.command != 'detect'"
    assert names.index("Hand the token to apimend") < names.index(MAIN_STEP)
    # Publish: written by the step just before the send step, and given to nothing else.
    assert names.index("Hand the token to apimend publish") == send - 1
    assert stash["if"] == "inputs.command == 'publish'"
    assert stash["env"] == {"APIMEND_TOKEN": "${{ inputs.github-token }}"}
    assert "umask 077" in stash["run"]
    holders = [s.get("name") for s in steps if "APIMEND_GITHUB_TOKEN_FILE" in s.get("env", {})]
    assert holders == ["apimend publish", MAIN_STEP]


def test_prepare_uploads_the_plan_and_publish_downloads_it() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    upload = next(s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact"))
    download = next(
        s for s in steps if str(s.get("uses", "")).startswith("actions/download-artifact")
    )
    name = "${{ steps.plan.outputs.name }}"

    assert upload["if"] == "inputs.command == 'prepare' || inputs.command == 'respond'"
    assert upload["with"] == {
        "name": name,
        "path": "${{ runner.temp }}/apimend-plan.json",
        "retention-days": 1,
        "if-no-files-found": "error",
    }
    assert download["if"] == "inputs.command == 'publish'"
    assert download["with"] == {"name": name, "path": "${{ runner.temp }}/apimend-plan"}


def test_publish_checks_out_the_base_without_credentials() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))

    # A respond plan names no base commit: publish fetches the PR itself.
    assert checkout["if"] == "inputs.command == 'publish' && steps.base.outputs.kind == 'run'"
    assert checkout["with"]["ref"] == "${{ steps.base.outputs.base }}"
    assert checkout["with"]["path"] == ".apimend-publish"
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 1


def test_publish_refuses_model_keys() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    refuse = next(s for s in steps if s.get("name") == REFUSE_MODEL_KEYS)
    stash = next(s for s in steps if s.get("name") == "Hand the model keys to apimend")

    assert refuse["if"] == (
        "(inputs.command == 'publish' || inputs.command == 'detect') && inputs.model-env != ''"
    )
    assert "publish and detect take no model keys" in refuse["run"]
    assert "exit 2" in refuse["run"]
    assert stash["if"] == "inputs.command != 'publish' && inputs.command != 'detect'"


def test_action_pins_every_third_party_action_to_a_sha() -> None:
    uses = _uses(_yaml(ACTION)["runs"]["steps"])
    for path in (WORKFLOW, RESPOND_WORKFLOW, AUTO_WORKFLOW):
        for job in _yaml(path)["jobs"].values():
            uses += _uses(job["steps"])

    third_party = [u for u in uses if not u.startswith("manohosnyy/apimend@")]
    assert third_party
    assert [u for u in third_party if not _SHA_PIN.match(u)] == []


def test_entrypoint_rejects_unknown_command(tmp_path: Path) -> None:
    env = {
        "GITHUB_ACTION_PATH": str(ROOT),
        "INPUT_COMMAND": "fix",
        "INPUT_MANIFEST": "m",
        "INPUT_WORKING_DIRECTORY": ".",
    }
    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 2
    assert "unknown command" in result.stderr


def test_action_has_command_input_passed_as_env() -> None:
    action = _yaml(ACTION)
    main = next(s for s in action["runs"]["steps"] if s.get("name") == MAIN_STEP)

    assert "default" not in action["inputs"]["command"]
    assert main["env"]["INPUT_COMMAND"] == "${{ inputs.command }}"


def test_respond_workflow_has_per_pr_concurrency_and_no_persisted_credentials() -> None:
    workflow = _yaml(RESPOND_WORKFLOW)
    triggers = workflow[True] if True in workflow else workflow["on"]

    assert triggers == {
        "issue_comment": {"types": ["created"]},
        "pull_request_review": {"types": ["submitted"]},
    }
    assert workflow["permissions"] == {}  # each job states its own
    job = workflow["jobs"]["respond"]
    assert "Bot" in job["if"]
    assert "issue.pull_request" in job["if"]
    assert "contains(github.event.issue.labels.*.name, 'apimend')" in job["if"]
    assert "contains(github.event.pull_request.labels.*.name, 'apimend')" in job["if"]
    steps = job["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    action = next(s for s in steps if _APIMEND_USES.match(str(s.get("uses", ""))))
    assert action["with"]["command"] == "respond"


def test_action_metadata_meets_marketplace_rules() -> None:
    assert ACTION.exists()
    assert not (ROOT / "action" / "action.yml").exists()
    assert not (ROOT / "action.yaml").exists()
    action = _yaml(ACTION)

    assert action["name"] == "apimend"
    description = str(action["description"])
    assert "\n" not in description.strip()
    assert len(description) <= 125
    assert action["branding"]["icon"]
    assert action["branding"]["color"]


def test_action_runs_the_entrypoint_from_its_own_path() -> None:
    main = next(s for s in _yaml(ACTION)["runs"]["steps"] if s.get("name") == MAIN_STEP)

    assert main["run"] == '"$GITHUB_ACTION_PATH/action/entrypoint.sh"'


def test_action_entrypoint_target_exists_and_is_executable() -> None:
    main = next(s for s in _yaml(ACTION)["runs"]["steps"] if s.get("name") == MAIN_STEP)
    prefix = '"$GITHUB_ACTION_PATH/'
    assert main["run"].startswith(prefix)
    assert main["run"].endswith('"')
    target = ROOT / main["run"][len(prefix) : -1]

    assert target == ENTRYPOINT
    assert target.is_file()
    assert os.access(target, os.X_OK)


@pytest.mark.parametrize("path", [ACTION, WORKFLOW, RESPOND_WORKFLOW, AUTO_WORKFLOW])
def test_setup_uv_never_saves_a_cache(path: Path) -> None:
    document = _yaml(path)
    steps = (
        document["runs"]["steps"]
        if path == ACTION
        else [s for job in document["jobs"].values() for s in job["steps"]]
    )
    uv_steps = [s for s in steps if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")]

    assert uv_steps
    assert all(s["with"]["enable-cache"] is False for s in uv_steps)


def test_respond_workflow_runs_only_for_trusted_commenters() -> None:
    workflow = _yaml(RESPOND_WORKFLOW)
    job = workflow["jobs"]["respond"]

    assert "author_association" in job["if"]
    assert all(role in job["if"] for role in ("OWNER", "MEMBER", "COLLABORATOR"))
    # One respond → publish run per PR at a time (a later comment's run plans after the
    # earlier reply is posted). Only a run that passes the job's `if:` joins the PR's
    # group; any other run gets its own, so an outsider's comment never displaces one.
    group = workflow["concurrency"]["group"]
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert group.startswith("${{ (" + job["if"] + ") && format('apimend-pr-{0}', ")
    assert "github.event.issue.number || github.event.pull_request.number" in group
    assert group.endswith("|| format('apimend-run-{0}', github.run_id) }}")
    assert all("concurrency" not in j for j in workflow["jobs"].values())


def test_github_token_description_makes_no_promise_it_cannot_keep() -> None:
    description = _yaml(ACTION)["inputs"]["github-token"]["description"]

    assert "Never passed" not in description


def test_respond_workflow_has_two_jobs() -> None:
    """The comment's code runs with a read-only token and the model keys; only publish,
    which runs no repo code, holds the write token (S10 PR 3b)."""
    jobs = _yaml(RESPOND_WORKFLOW)["jobs"]
    assert set(jobs) == {"respond", "publish"}
    assert jobs["respond"]["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "issues": "read",
    }
    publish = jobs["publish"]
    assert publish["needs"] == "respond"
    assert publish["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
    }
    [step] = publish["steps"]
    assert _APIMEND_USES.match(str(step["uses"]))
    assert step["with"]["command"] == "publish"
    assert "model-env" not in step["with"]
    respond = next(
        s for s in jobs["respond"]["steps"] if _APIMEND_USES.match(str(s.get("uses", "")))
    )
    assert step["with"]["manifest"] == respond["with"]["manifest"]


# --- detect, plan-name and the auto workflow -------------------------------------------


def _run_plan_name(tmp_path: Path, value: str) -> tuple[int, str, str]:
    env = {"PATH": os.environ["PATH"], "APIMEND_PLAN_NAME": value}
    result = asyncio.run(run_command([str(PLAN_NAME)], cwd=tmp_path, env=env))
    return result.returncode, result.stdout, result.stderr


@pytest.mark.parametrize(
    ("value", "name"),
    [
        ("apimend-plan-12-1", "apimend-plan-12-1"),
        (
            "apimend-plan-12-1-stripe/stripe-2026-09-30.endive",
            "apimend-plan-12-1-stripe-stripe-2026-09-30.endive",
        ),
        ("a_b.c-D9", "a_b.c-D9"),
    ],
)
def test_plan_name_replaces_slashes(tmp_path: Path, value: str, name: str) -> None:
    code, stdout, stderr = _run_plan_name(tmp_path, value)

    assert code == 0, stderr
    assert stdout == f"name={name}\n"


@pytest.mark.parametrize(
    "value",
    ["", "a b", "a\nname=evil", "a$b", "a:b", "a\\b", "plan*", "pl\u00e4n", "x" * 201],
    ids=["empty", "space", "newline", "dollar", "colon", "backslash", "star", "non-ascii", "long"],
)
def test_plan_name_refuses_other_characters(tmp_path: Path, value: str) -> None:
    code, stdout, stderr = _run_plan_name(tmp_path, value)

    assert code == 2
    assert stdout == ""
    assert "plan-name may hold only letters, digits" in stderr


def test_plan_name_script_is_strict_and_executable() -> None:
    text = PLAN_NAME.read_text(encoding="utf-8")

    assert "set -euo pipefail" in text
    assert "eval" not in text
    assert os.access(PLAN_NAME, os.X_OK)


def test_plan_name_input_defaults_to_the_one_plan_name() -> None:
    action = _yaml(ACTION)
    steps = action["runs"]["steps"]
    names = [s.get("name") for s in steps]
    plan = steps[names.index("Name the plan")]

    assert action["inputs"]["plan-name"] == {
        "description": action["inputs"]["plan-name"]["description"],
        "required": False,
        "default": "apimend-plan-${{ github.run_id }}-${{ github.run_attempt }}",
    }
    assert plan["id"] == "plan"
    assert plan["if"] == "inputs.command != 'detect'"
    assert plan["env"] == {"APIMEND_PLAN_NAME": "${{ inputs.plan-name }}"}
    assert plan["run"] == '"$GITHUB_ACTION_PATH/action/plan-name.sh" >> "$GITHUB_OUTPUT"'
    # Named (and checked) before the plan is downloaded or prepare spends anything.
    assert names.index("Name the plan") < names.index("Download the plan")
    assert names.index("Name the plan") < names.index(MAIN_STEP)


def test_detect_step_gets_no_token_and_no_model_keys() -> None:
    action = _yaml(ACTION)
    steps = action["runs"]["steps"]
    detect = next(s for s in steps if s.get("name") == "apimend detect")

    assert detect["id"] == "detect"
    assert detect["if"] == "inputs.command == 'detect'"
    assert detect["run"] == '"$GITHUB_ACTION_PATH/action/entrypoint.sh" >> "$GITHUB_OUTPUT"'
    assert detect["env"] == {
        "INPUT_COMMAND": "${{ inputs.command }}",
        "INPUT_WORKING_DIRECTORY": "${{ inputs.working-directory }}",
    }
    assert {name: output["value"] for name, output in action["outputs"].items()} == {
        "manifests": "${{ steps.detect.outputs.manifests }}",
        "static": "${{ steps.detect.outputs.static }}",
    }
    # Every step that holds the token, the model keys or a token file skips detect.
    secret = ("inputs.github-token", "inputs.model-env", "APIMEND_GITHUB_TOKEN_FILE")
    holders = [s for s in steps if any(m in str(s.get("env", {})) for m in secret)]
    assert len(holders) == 5
    for step in holders:
        condition = step["if"]
        assert (
            condition.endswith("inputs.command != 'detect'")
            or condition == "inputs.command == 'publish'"
        ), step


def _detect_stub(tmp_path: Path, output: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "uv"
    # Echoes its argv to stderr; answers --github-output with the given text.
    stub.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do printf "arg:%s\\n" "$a" >&2; done\n'
        'for a in "$@"; do [ "$a" = --github-output ] && printf "%s\\n" "$STUB_OUT"; done\n'
        'exit "${STUB_EXIT:-0}"\n'
    )
    stub.chmod(0o755)
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_ACTION_PATH": str(ROOT),
        "INPUT_COMMAND": "detect",
        "INPUT_WORKING_DIRECTORY": "sub dir",
        "STUB_OUT": output,
    }


def test_entrypoint_detect_prints_both_outputs_of_one_run(tmp_path: Path) -> None:
    output = (
        'manifests=["stripe/stripe-2025-09-30.clover", "stripe/stripe-2026-03-25.dahlia"]\n'
        'static=["stripe/stripe-2025-09-30.clover"]'
    )
    env = _detect_stub(tmp_path, output)

    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{output}\n"
    args = [line[4:] for line in result.stderr.splitlines() if line.startswith("arg:")]
    detect = ["run", "--locked", "--project", str(ROOT), "apimend", "registry", "detect"]
    # One run (each release it checks is a scan), with its report in the log; no manifest.
    assert args == [*detect, "sub dir", "--check", "--github-output"]


def test_entrypoint_detect_prints_empty_arrays(tmp_path: Path) -> None:
    env = _detect_stub(tmp_path, "manifests=[]\nstatic=[]")

    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 0, result.stderr
    assert result.stdout == "manifests=[]\nstatic=[]\n"


@pytest.mark.parametrize(
    "output",
    [
        "",
        "not json",
        'manifests=["a b"]\nstatic=[]',
        'manifests=["a/b"]\nstatic=["a b"]',
        'manifests=["x"]\nstatic=[]\nname=evil',
        'name=evil\nmanifests=["x"]\nstatic=[]',
        'manifests=["a/b",]\nstatic=[]',
        'manifests={"a": 1}\nstatic=[]',
        'manifests=["a/b"]',
        'static=[]\nmanifests=["a/b"]',
        'manifests=["a/b"] static=[]',
    ],
    ids=[
        "empty",
        "text",
        "space",
        "space-in-static",
        "extra-line",
        "line-before",
        "trailing-comma",
        "object",
        "no-static",
        "wrong-order",
        "one-line",
    ],
)
def test_entrypoint_detect_refuses_anything_but_two_arrays_of_ids(
    tmp_path: Path, output: str
) -> None:
    env = _detect_stub(tmp_path, output)

    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert result.returncode == 1
    assert result.stdout == ""
    assert "detect did not print two JSON arrays of manifest ids" in result.stderr


def test_entrypoint_detect_fails_when_the_cli_does(tmp_path: Path) -> None:
    env = {**_detect_stub(tmp_path, "manifests=[]\nstatic=[]"), "STUB_EXIT": "1"}

    result = asyncio.run(run_command([str(ENTRYPOINT)], cwd=tmp_path, env=env))

    assert (result.returncode, result.stdout) == (1, "")


def test_auto_workflow_jobs_and_permissions() -> None:
    workflow = _yaml(AUTO_WORKFLOW)
    triggers = workflow[True] if True in workflow else workflow["on"]
    jobs = workflow["jobs"]

    assert "schedule" in triggers
    assert workflow["permissions"] == {}
    assert workflow["concurrency"] == {"group": "apimend", "cancel-in-progress": False}
    assert set(jobs) == {"detect", "prepare", "publish"}
    # Same split as apimend.yml, plus a detect job that only reads the checkout.
    assert jobs["detect"]["permissions"] == {"contents": "read"}
    assert jobs["prepare"]["permissions"] == _yaml(WORKFLOW)["jobs"]["prepare"]["permissions"]
    assert jobs["publish"]["permissions"] == _yaml(WORKFLOW)["jobs"]["publish"]["permissions"]
    assert jobs["detect"]["outputs"] == {
        "manifests": "${{ steps.detect.outputs.manifests }}",
        "static": "${{ steps.detect.outputs.static }}",
    }
    [checkout, detect] = jobs["detect"]["steps"]
    assert checkout["with"]["persist-credentials"] is False
    assert detect["id"] == "detect"
    assert _APIMEND_USES.match(str(detect["uses"]))
    assert detect["with"] == {"command": "detect"}  # no manifest, token or model keys


def test_auto_workflow_runs_one_manifest_per_leg() -> None:
    jobs = _yaml(AUTO_WORKFLOW)["jobs"]
    matrix = "${{ fromJSON(needs.detect.outputs.manifests) }}"

    assert jobs["prepare"]["needs"] == "detect"
    assert jobs["publish"]["needs"] == ["detect", "prepare"]
    for name in ("prepare", "publish"):
        job = jobs[name]
        assert job["if"] == "needs.detect.outputs.manifests != '[]'"
        assert job["strategy"] == {
            "fail-fast": False,
            "max-parallel": 1,  # one apimend/state writer and digest issue at a time
            "matrix": {"manifest": matrix},
        }
    prepare = next(
        s for s in jobs["prepare"]["steps"] if _APIMEND_USES.match(str(s.get("uses", "")))
    )
    [publish] = jobs["publish"]["steps"]
    assert prepare["with"]["command"] == "prepare"
    assert publish["with"]["command"] == "publish"
    # An Action version without a `static` output gives '', which fromJSON would refuse.
    assert prepare["with"]["analysis"] == (
        "${{ contains(fromJSON(needs.detect.outputs.static || '[]'), matrix.manifest) "
        "&& 'static' || 'full' }}"
    )
    assert "analysis" not in publish["with"]
    assert "model-env" not in publish["with"]
    assert "run" not in publish
    for step in (prepare, publish):
        assert step["with"]["manifest"] == "${{ matrix.manifest }}"
        assert step["with"]["plan-name"] == (
            "apimend-plan-${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.manifest }}"
        )
    checkout = next(
        s for s in jobs["prepare"]["steps"] if str(s.get("uses", "")).startswith("actions/checkout")
    )
    assert checkout["with"]["persist-credentials"] is False


def test_auto_workflow_explains_max_parallel() -> None:
    text = AUTO_WORKFLOW.read_text(encoding="utf-8")

    assert "apimend/state" in text
    assert text.count("max-parallel: 1") == 2


def test_plain_workflow_is_unchanged_by_auto() -> None:
    """apimend.yml keeps one manifest and the default plan name."""
    for job in _yaml(WORKFLOW)["jobs"].values():
        for step in job["steps"]:
            if _APIMEND_USES.match(str(step.get("uses", ""))):
                assert "plan-name" not in step["with"]
                assert "strategy" not in job
