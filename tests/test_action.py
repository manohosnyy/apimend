"""The composite GitHub Action (`action.yml`) and the example workflows that use it."""

from __future__ import annotations

import asyncio
import os
import re
import stat
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from apimend.tools.sandbox import run_command

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "action.yml"
ENTRYPOINT = ROOT / "action" / "entrypoint.sh"
WORKFLOW = ROOT / "examples/workflows/apimend.yml"
RESPOND_WORKFLOW = ROOT / "examples/workflows/apimend-respond.yml"


_APIMEND_USES = re.compile(r"^manohosnyy/apimend@v\d+\.\d+\.\d+$")


def _yaml(path: Path) -> dict[Any, Any]:
    return cast(dict[Any, Any], yaml.safe_load(path.read_text(encoding="utf-8")))


def test_action_is_composite_with_required_inputs() -> None:
    action = _yaml(ACTION)

    assert action["runs"]["using"] == "composite"
    inputs = action["inputs"]
    assert inputs["manifest"]["required"] is True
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
    main = next(s for s in run_steps if s.get("name") == "apimend run")
    assert main["env"]["INPUT_MANIFEST"] == "${{ inputs.manifest }}"


def test_token_reaches_apimend_only_through_a_file_it_deletes() -> None:
    steps = _yaml(ACTION)["runs"]["steps"]
    names = [s.get("name") for s in steps]
    stash = steps[names.index("Hand the token to apimend")]
    main = steps[names.index("apimend run")]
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
    main = steps[names.index("apimend run")]
    cleanup = steps[names.index("Remove the token file")]

    assert stash["env"] == {"APIMEND_MODEL_ENV": "${{ inputs.model-env }}"}
    assert "umask 077" in stash["run"]
    assert '"$RUNNER_TEMP/apimend-model-env"' in stash["run"]
    # Only the stash step sees the input; the process that starts the tests gets a path.
    others = [s for s in steps if s is not stash]
    assert all("inputs.model-env" not in str(s) for s in others)
    assert main["env"]["APIMEND_MODEL_ENV_FILE"] == "${{ runner.temp }}/apimend-model-env"
    assert cleanup["if"] == "always()"
    assert cleanup["run"].startswith("rm -f ")
    assert '"$RUNNER_TEMP/apimend-model-env"' in cleanup["run"]


def test_example_workflows_pass_model_keys_through_model_env_not_env() -> None:
    for path in (WORKFLOW, RESPOND_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        assert "model-env: |" in text, path
        for job in _yaml(path)["jobs"].values():
            for step in job["steps"]:
                if str(step.get("uses", "")).startswith("manohosnyy/apimend@"):
                    assert "env" not in step, path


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
    assert workflow["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
    }
    assert workflow["concurrency"] == {"group": "apimend", "cancel-in-progress": False}
    steps = workflow["jobs"]["apimend"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False
    assert any(_APIMEND_USES.match(str(s.get("uses", ""))) for s in steps)


def _run_entrypoint(tmp_path: Path, **inputs: str) -> list[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "uv"
    stub.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
    stub.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_ACTION_PATH": str(ROOT),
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
        "run",
        ".",
        "--manifest",
        "m.yaml",
        "--spec",
        "old.json",
        "--to-spec",
        "new.json",
    ]


def test_action_omits_empty_spec_inputs(tmp_path: Path) -> None:
    argv = _run_entrypoint(tmp_path, INPUT_SPEC="", INPUT_TO_SPEC="")

    assert argv[-4:] == ["run", ".", "--manifest", "m.yaml"]
    assert "--spec" not in argv
    assert "--to-spec" not in argv


def test_action_passes_one_spec_input(tmp_path: Path) -> None:
    argv = _run_entrypoint(tmp_path, INPUT_SPEC="", INPUT_TO_SPEC="new.json")

    assert argv[-2:] == ["--to-spec", "new.json"]
    assert "--spec" not in argv


def test_entrypoint_passes_optional_inputs_as_separate_arguments(tmp_path: Path) -> None:
    argv = _run_entrypoint(
        tmp_path,
        INPUT_CONFIG="cfg dir/.apimend.yml",
        INPUT_PYTHON=".venv/bin/python",
        INPUT_PASS_ENV="DATABASE_URL  OTHER_VAR",
        INPUT_WORKING_DIRECTORY="svc; rm -rf /",
    )

    assert argv[5:] == [
        "run",
        "svc; rm -rf /",
        "--manifest",
        "m.yaml",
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
    ("workflow", "job"), [(WORKFLOW, "apimend"), (RESPOND_WORKFLOW, "respond")]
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


def test_entrypoint_respond_builds_args(tmp_path: Path) -> None:
    argv = _run_entrypoint(
        tmp_path, INPUT_COMMAND="respond", GITHUB_EVENT_PATH="runner/ev ent.json"
    )

    assert argv[5:] == [
        "respond",
        ".",
        "--manifest",
        "m.yaml",
        "--spec",
        "old.json",
        "--to-spec",
        "new.json",
        "--event",
        "runner/ev ent.json",
    ]


def test_entrypoint_command_defaults_to_run(tmp_path: Path) -> None:
    assert _run_entrypoint(tmp_path, INPUT_COMMAND="")[5] == "run"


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
    main = next(s for s in action["runs"]["steps"] if s.get("name") == "apimend run")

    assert action["inputs"]["command"]["default"] == "run"
    assert main["env"]["INPUT_COMMAND"] == "${{ inputs.command }}"


def test_respond_workflow_has_per_pr_concurrency_and_no_persisted_credentials() -> None:
    workflow = _yaml(RESPOND_WORKFLOW)
    triggers = workflow[True] if True in workflow else workflow["on"]

    assert triggers == {
        "issue_comment": {"types": ["created"]},
        "pull_request_review": {"types": ["submitted"]},
    }
    assert workflow["permissions"] == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
    }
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
    main = next(s for s in _yaml(ACTION)["runs"]["steps"] if s.get("name") == "apimend run")

    assert main["run"] == '"$GITHUB_ACTION_PATH/action/entrypoint.sh"'


def test_action_entrypoint_target_exists_and_is_executable() -> None:
    main = next(s for s in _yaml(ACTION)["runs"]["steps"] if s.get("name") == "apimend run")
    prefix = '"$GITHUB_ACTION_PATH/'
    assert main["run"].startswith(prefix)
    assert main["run"].endswith('"')
    target = ROOT / main["run"][len(prefix) : -1]

    assert target == ENTRYPOINT
    assert target.is_file()
    assert os.access(target, os.X_OK)


@pytest.mark.parametrize("path", [ACTION, WORKFLOW, RESPOND_WORKFLOW])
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
    assert "concurrency" not in workflow
    assert job["concurrency"] == {
        "group": "apimend-pr-${{ github.event.issue.number || github.event.pull_request.number }}",
        "cancel-in-progress": False,
    }


def test_github_token_description_makes_no_promise_it_cannot_keep() -> None:
    description = _yaml(ACTION)["inputs"]["github-token"]["description"]

    assert "Never passed" not in description
