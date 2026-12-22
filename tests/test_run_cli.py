"""`apimend run`: GitHub mode from the command line, against FakeGitHub."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from github_fake import API_URL, FakeGitHub
from typer.testing import CliRunner, Result

from apimend import cli
from apimend.cli import app
from apimend.config import ApimendConfig
from apimend.errors import ConfigError
from apimend.models import DigestEntry, DigestIssue, DigestState, RunState, WritePlan
from apimend.models.write_plan import PlannedDigest, RespondPlan
from apimend.orchestrator.github_run import GitHubTarget, RunResult
from apimend.orchestrator.respond_checks import RespondResult
from apimend.orchestrator.respond_publish import RespondContext
from apimend.tools import sandbox
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[1]
OPTIONS = [
    "--manifest",
    str(ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"),
    "--spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"),
    "--to-spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"),
]
TOKEN = "ghs_FAKEtoken0123456789"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"

runner = CliRunner()


def _invoke(repo: Path, env: dict[str, str | None], *extra: str) -> Result:
    return runner.invoke(app, ["run", str(repo), *OPTIONS, *extra], env=env)


def test_run_requires_github_token(tmp_path: Path) -> None:
    result = _invoke(tmp_path, {"GITHUB_TOKEN": None, "GITHUB_REPOSITORY": "acme/shop"})

    assert result.exit_code == 1
    assert "GITHUB_TOKEN is not set" in result.stderr


def test_run_requires_github_repo(tmp_path: Path) -> None:
    result = _invoke(tmp_path, {"GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": None})

    assert result.exit_code == 1
    assert "--github-repo" in result.stderr


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    root = tmp_path / "remote"
    (root / "acme").mkdir(parents=True)
    asyncio.run(run_git(["init", "-q", "--bare", "shop.git"], cwd=root / "acme"))
    return root


def test_run_opens_draft_pr_and_writes_summary(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n")
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_STEP_SUMMARY": str(summary),
        "APIMEND_GITHUB_API_URL": API_URL,
        "APIMEND_GITHUB_SERVER_URL": remote.as_uri(),
    }

    result = _invoke(sample_git_repo, env, "--python", str(sample_python))

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.strip() == "Opened draft PR https://github.test/acme/shop/pull/1"
    text = summary.read_text()
    assert text.startswith("earlier step\n")
    assert "## apimend: acmepay-2026-11-01" in text
    assert f"| `{CHANGE}` | draft_pr |" in text
    assert "https://github.test/acme/shop/pull/1" in text
    assert "| contract | passed |" in text
    assert TOKEN not in result.stdout + result.stderr + text

    again = _invoke(sample_git_repo, env, "--python", str(sample_python))

    assert again.exit_code == 0, again.stderr
    assert again.stdout.strip() == "Nothing opened: 2 already handled."
    assert f"| `{CHANGE}` | skip |" in summary.read_text()


@pytest.mark.parametrize(
    "name", ["GITHUB_TOKEN", "GH_TOKEN", "ACTIONS_RUNTIME_TOKEN", "APIMEND_GITHUB_API_URL"]
)
def test_pass_env_refuses_credentials(tmp_path: Path, name: str) -> None:
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        name: "v",
    }

    result = _invoke(tmp_path, env, "--pass-env", name)

    assert result.exit_code == 1
    assert f"--pass-env: {name} holds apimend's own credentials" in result.stderr


def test_run_reads_the_token_file_and_deletes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    seen: list[str] = []

    async def fake_run_github(*args: object, target: GitHubTarget, **kwargs: object) -> None:
        seen.append(target.token)
        assert not token_file.exists()  # gone before any test of the repo runs
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "run_github", fake_run_github)
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": None,
        "GITHUB_REPOSITORY": "acme/shop",
        "APIMEND_GITHUB_TOKEN_FILE": str(token_file),
    }

    result = _invoke(tmp_path, env)

    assert seen == [TOKEN]
    assert "stop here" in result.stderr


def test_unreadable_token_file_is_a_config_error(tmp_path: Path) -> None:
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": None,
        "GITHUB_REPOSITORY": "acme/shop",
        "APIMEND_GITHUB_TOKEN_FILE": str(tmp_path / "missing"),
    }

    result = _invoke(tmp_path, env)

    assert result.exit_code == 1
    assert "APIMEND_GITHUB_TOKEN_FILE" in result.stderr
    assert TOKEN not in result.stderr


def test_run_uses_the_runner_github_urls_on_enterprise_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[GitHubTarget] = []

    async def fake_run_github(*args: object, target: GitHubTarget, **kwargs: object) -> None:
        seen.append(target)
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "run_github", fake_run_github)
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_API_URL": "https://ghe.example/api/v3",
        "GITHUB_SERVER_URL": "https://ghe.example",
        "APIMEND_GITHUB_API_URL": None,
        "APIMEND_GITHUB_SERVER_URL": None,
    }

    _invoke(tmp_path, env)

    assert [(t.api_url, t.server_url) for t in seen] == [
        ("https://ghe.example/api/v3", "https://ghe.example")
    ]


def test_run_uses_repo_config_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai.models.test import TestModel

    from apimend.agents.fixer import LLMFixer
    from apimend.orchestrator import github_run
    from apimend.orchestrator import stages as stages_module

    built: list[object] = []

    def spy(config: ApimendConfig, **kwargs: object) -> object:
        built.append(config)
        real = stages_module.build_stages(
            config,
            **{**kwargs, "models": {"default": TestModel()}},  # type: ignore[arg-type]
        )
        built.append(real.fixer)
        raise ConfigError("spy: stop before the run")

    monkeypatch.setattr(github_run, "build_stages", spy)
    monkeypatch.setattr(github_run, "find_python", _this_python)
    monkeypatch.setattr(sandbox, "check_new_branch", _no_check)
    monkeypatch.setattr(cli, "_github_transport", lambda: FakeGitHub().transport)
    (tmp_path / ".apimend.yml").write_text(
        "providers: [acmepay]\nmodels:\n  default: test:x\n", encoding="utf-8"
    )

    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "APIMEND_GITHUB_API_URL": API_URL,
    }
    result = _invoke(tmp_path, env)

    assert "spy: stop" in result.stderr, result.stderr
    config, fixer = built
    assert isinstance(config, ApimendConfig)
    assert config.models == {"default": "test:x"}
    assert isinstance(fixer, LLMFixer)


async def _no_check(repo: Path, branch: str) -> None:
    return None


def _this_python(repo: Path, python: Path | None) -> Path:
    return Path(sys.executable)


def test_run_accepts_pinned_specs(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from watcher_fakes import github_routes, pinned_acmepay_manifest

    fake = FakeGitHub()
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    handler, _ = github_routes()
    monkeypatch.setattr(cli, "_sources_transport", lambda: httpx.MockTransport(handler))
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(tmp_path / "cache"))
    manifest = pinned_acmepay_manifest(tmp_path / "registry")
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "APIMEND_GITHUB_API_URL": API_URL,
        "APIMEND_GITHUB_SERVER_URL": remote.as_uri(),
        "APIMEND_CACHE_DIR": str(tmp_path / "cache"),
    }

    result = runner.invoke(
        app,
        ["run", str(sample_git_repo), "--manifest", str(manifest), "--python", str(sample_python)],
        env=env,
    )

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.strip() == "Opened draft PR https://github.test/acme/shop/pull/1"


def test_run_summary_shows_memory_notes(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    summary = tmp_path / "summary.md"
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_STEP_SUMMARY": str(summary),
        "APIMEND_GITHUB_API_URL": API_URL,
        "APIMEND_GITHUB_SERVER_URL": remote.as_uri(),
    }

    first = _invoke(sample_git_repo, env, "--python", str(sample_python))

    assert first.exit_code == 0, first.stderr
    from apimend.orchestrator.github_run import run_github as real

    async def with_notes(*args: object, **kwargs: object) -> object:
        result = await real(*args, **kwargs)  # type: ignore[arg-type]
        result.notes[:] = ["learned from PR 7", "memory rebuilt: state was unreadable"]
        return result

    monkeypatch.setattr(cli, "run_github", with_notes)
    summary.write_text("")

    again = _invoke(sample_git_repo, env, "--python", str(sample_python))

    assert again.exit_code == 0, again.stderr
    text = summary.read_text()
    assert "### Memory\n\n- learned from PR 7\n- memory rebuilt: state was unreadable" in text
    assert "memory rebuilt: state was unreadable" in again.stdout


def _digest_result(state: Literal["open", "closed"] | None) -> RunResult:
    digest = None
    if state is not None:
        url = "https://github.test/acme/shop/issues/2"
        digest = DigestIssue(
            number=2, state=state, url=url, body="", digest=DigestState(entries=[])
        )
    return RunResult(state=RunState(repo=Path("/repo")), release_id="r", digest=digest)


def test_run_summary_names_the_digest_issue_of_a_feature_only_run() -> None:
    """F5: a run that opened nothing but opened or updated the digest issue says so."""
    summary = cli._run_summary  # pyright: ignore[reportPrivateUsage]

    text = summary(_digest_result("open"))

    assert text == "Digest issue https://github.test/acme/shop/issues/2"
    nothing = "Nothing opened: no changes for this repository."
    assert summary(_digest_result("closed")) == nothing
    assert summary(_digest_result(None)) == nothing


def _entry(n: int) -> DigestEntry:
    return DigestEntry(
        change_id=f"acmepay/2026-11-01/feature-{n}",
        provider="acmepay",
        release="acmepay-2026-11-01",
        published="2026-11-01",
        change_digest="sha256:" + "0" * 64,
        summary="A new field",
        benefit="Less code",
        suggest_when="Always",
        first_seen_run="run",
    )


@pytest.mark.parametrize(("entries", "line"), [(0, None), (1, "1 entry"), (2, "2 entries")])
def test_prepare_summary_names_a_digest_update_only_when_it_lists_something(
    entries: int, line: str | None
) -> None:
    summary = cli._prepare_summary  # pyright: ignore[reportPrivateUsage]
    digest = PlannedDigest(
        entries=[_entry(n) for n in range(entries)], released=[], fallback_entries=None
    )
    plan = WritePlan.model_construct(pull_requests=[], issues=[], digest=digest)
    result = RunResult(state=RunState(repo=Path("/repo")), release_id="r")

    text = summary(plan, result)

    first = "Nothing to open: no changes for this repository."
    assert text == (first if line is None else f"{first}\nPlanned digest issue update ({line})")


# --- prepare and publish: the two-job Action -----------------------------------------


def _head(repo: Path) -> str:
    return asyncio.run(sandbox.resolve_commit(repo, "HEAD"))


def _prepare_env(remote: Path, summary: Path | None = None) -> dict[str, str | None]:
    return {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_STEP_SUMMARY": str(summary) if summary else None,
        "APIMEND_GITHUB_API_URL": API_URL,
        "APIMEND_GITHUB_SERVER_URL": remote.as_uri(),
    }


def _prepare(
    repo: Path,
    env: dict[str, str | None],
    plan: Path,
    *extra: str,
    options: list[str] | None = None,
) -> Result:
    args = ["prepare", str(repo), *(options or OPTIONS), "--plan-out", str(plan), *extra]
    return runner.invoke(app, args, env=env)


def test_prepare_writes_a_plan_and_opens_nothing(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.refs["main"] = _head(sample_git_repo)
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    summary = tmp_path / "summary.md"
    plan_path = tmp_path / "plan.json"

    by_id = [*OPTIONS]
    by_id[1] = "acmepay/acmepay-2026-11-01"

    result = _prepare(
        sample_git_repo,
        _prepare_env(remote, summary),
        plan_path,
        "--python",
        str(sample_python),
        options=by_id,
    )

    assert result.exit_code == 0, result.stderr + result.stdout
    assert fake.writes == []
    plan = WritePlan.model_validate_json(plan_path.read_text())
    assert plan.base_sha == fake.refs["main"]
    assert (plan.workflow_run_id, plan.workflow_run_attempt) == ("4242", "2")
    assert plan.working_directory == "."
    assert plan.config_path is None
    assert plan.manifest_ref == "acmepay/acmepay-2026-11-01"
    assert (plan_path.stat().st_mode & 0o777) == 0o600
    assert len(plan.pull_requests) == 1
    assert "Planned PR" in result.stdout
    assert f"| `{CHANGE}` | draft_pr |" in summary.read_text()
    assert "(planned)" in summary.read_text()
    assert "https://github.test" not in summary.read_text()
    assert TOKEN not in result.stdout + result.stderr + summary.read_text()


def test_prepare_names_changes_an_open_pr_already_handles(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Dogfood finding 12: with PR #1 still open, prepare printed only "Planned digest issue
    # update" for a digest with nothing in it, and never said the changes were handled.
    fake = FakeGitHub()
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    env = _prepare_env(remote)
    opened = _invoke(sample_git_repo, env, "--python", str(sample_python))
    assert opened.exit_code == 0, opened.stderr + opened.stdout
    fake.refs["main"] = _head(sample_git_repo)
    plan_path = tmp_path / "plan.json"
    by_id = [*OPTIONS]
    by_id[1] = "acmepay/acmepay-2026-11-01"

    result = _prepare(
        sample_git_repo, env, plan_path, "--python", str(sample_python), options=by_id
    )

    assert result.exit_code == 0, result.stderr + result.stdout
    plan = WritePlan.model_validate_json(plan_path.read_text())
    assert (plan.pull_requests, plan.issues) == ([], [])
    assert result.stdout.strip() == "Nothing to open: 2 already handled."


@pytest.mark.parametrize(
    ("extra", "analysis"), [([], "full"), (["--analysis", "static"], "static")]
)
def test_prepare_passes_the_analysis_on(
    sample_git_repo: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: list[str],
    analysis: str,
) -> None:
    from apimend.orchestrator import github_run

    seen: list[object] = []

    def spy(config: ApimendConfig, **kwargs: object) -> object:
        seen.append(kwargs["analysis"])
        raise ConfigError("spy: stop before the run")

    fake = FakeGitHub()
    fake.refs["main"] = _head(sample_git_repo)
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    monkeypatch.setattr(github_run, "build_stages", spy)
    monkeypatch.setattr(github_run, "find_python", _this_python)

    by_id = [OPTIONS[0], "acmepay/acmepay-2026-11-01", *OPTIONS[2:]]

    result = _prepare(
        sample_git_repo, _prepare_env(remote), tmp_path / "plan.json", *extra, options=by_id
    )

    assert "spy: stop" in result.stderr, result.stderr
    assert seen == [analysis]


def test_prepare_refuses_an_unknown_analysis(
    sample_git_repo: Path, remote: Path, tmp_path: Path
) -> None:
    plan = tmp_path / "plan.json"

    result = _prepare(sample_git_repo, _prepare_env(remote), plan, "--analysis", "some")

    assert result.exit_code == 2
    assert not plan.exists()


def test_prepare_in_a_subdirectory_records_paths_from_the_top_level(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    top = tmp_path / "mono"
    top.mkdir()
    asyncio.run(run_git(["init", "-q", "-b", "main"], cwd=top))
    inner = top / "services" / "shop"
    shutil.copytree(sample_git_repo, inner, ignore=shutil.ignore_patterns(".git"))
    (inner / "local.yaml").write_text(Path(OPTIONS[1]).read_text())
    (inner / ".apimend.yml").write_text("autonomy: pr\n")
    asyncio.run(run_git(["add", "-A"], cwd=top))
    asyncio.run(
        run_git(
            ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"], cwd=top
        )
    )
    fake = FakeGitHub()
    fake.refs["main"] = _head(top)
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    plan_path = tmp_path / "plan.json"
    options = [*OPTIONS]
    options[1] = str(inner / "local.yaml")

    result = _prepare(
        inner,
        _prepare_env(remote),
        plan_path,
        "--python",
        str(sample_python),
        "--config",
        str(inner / ".apimend.yml"),
        options=options,
    )

    assert result.exit_code == 0, result.stderr + result.stdout
    plan = WritePlan.model_validate_json(plan_path.read_text())
    assert plan.working_directory == "services/shop"
    assert plan.config_path == "services/shop/.apimend.yml"
    assert plan.manifest_ref == "local.yaml"
    assert fake.writes == []


def test_prepare_refuses_a_head_that_is_not_the_default_tip(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    fake.refs["main"] = "0" * 40
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    plan_path = tmp_path / "plan.json"

    result = _prepare(sample_git_repo, _prepare_env(remote), plan_path)

    assert result.exit_code == 1
    head = _head(sample_git_repo)
    assert (
        f"apimend prepare runs on the default branch's latest commit; this run is on {head}"
        in result.stderr
    )
    assert not plan_path.exists()
    assert fake.writes == []


WORKSPACE_ROOT = (
    "apimend prepare in the Action needs the repository checked out at the workspace root, "
    "with working-directory and config relative to it"
)


@pytest.mark.parametrize("case", ["absolute-config", "other-top-level"])
def test_prepare_in_actions_refuses_paths_publish_would_read_differently(
    sample_git_repo: Path,
    remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Publish takes working-directory and config relative to its own checkout at the
    workspace root; prepare refuses, before any GitHub request, what it would read
    differently."""
    fake = FakeGitHub()
    fake.refs["main"] = _head(sample_git_repo)
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    (sample_git_repo / ".apimend.yml").write_text("autonomy: draft_pr\n")
    workspace, extra = sample_git_repo, ["--config", ".apimend.yml"]
    if case == "absolute-config":
        extra = ["--config", str(sample_git_repo / ".apimend.yml")]
    else:
        workspace = tmp_path  # `actions/checkout path: repo` with working-directory: repo
    monkeypatch.chdir(sample_git_repo)
    plan_path = tmp_path / "plan.json"
    env = {**_prepare_env(remote), "GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": str(workspace)}

    result = _prepare(Path("."), env, plan_path, *extra)

    assert result.exit_code == 1
    assert WORKSPACE_ROOT in result.stderr
    assert fake.calls == []
    assert not plan_path.exists()


def test_prepare_in_actions_at_the_workspace_root_gets_past_the_check(
    sample_git_repo: Path, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeGitHub()
    fake.refs["main"] = "0" * 40  # stops prepare at the next check, the default tip
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    (sample_git_repo / ".apimend.yml").write_text("autonomy: draft_pr\n")
    monkeypatch.chdir(sample_git_repo)
    env = {
        **_prepare_env(remote),
        "GITHUB_ACTIONS": "true",
        "GITHUB_WORKSPACE": str(sample_git_repo),
    }

    result = _prepare(Path("."), env, tmp_path / "plan.json", "--config", ".apimend.yml")

    assert result.exit_code == 1
    assert WORKSPACE_ROOT not in result.stderr
    assert "default branch's latest commit" in result.stderr


def _plan_text(tmp_path: Path) -> str:
    return json.dumps(
        {
            "version": 1,
            "repo": "acme/shop",
            "workflow_run_id": "4242",
            "workflow_run_attempt": "2",
            "run_id": "a" * 32,
            "release_id": "acmepay-2026-11-01",
            "base_sha": "b" * 40,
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
    )


def _publish_env(**overrides: str | None) -> dict[str, str | None]:
    env: dict[str, str | None] = {
        "GITHUB_TOKEN": TOKEN,
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SHA": "b" * 40,
        "GITHUB_EVENT_NAME": "schedule",
        "APIMEND_MODEL_ENV_FILE": None,
        "GITHUB_STEP_SUMMARY": None,
        "APIMEND_GITHUB_API_URL": API_URL,
    }
    env.update(overrides)
    return env


def _publish(plan: Path, tmp_path: Path, env: dict[str, str | None], *extra: str) -> Result:
    return runner.invoke(app, ["publish", str(plan), "--checkout", str(tmp_path), *extra], env=env)


@pytest.fixture
def traffic(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(cli, "_github_transport", lambda: fake.transport)
    return fake


def test_publish_refuses_outside_actions(tmp_path: Path, traffic: FakeGitHub) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(_plan_text(tmp_path))

    for missing in (
        "GITHUB_REPOSITORY",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_SHA",
        "GITHUB_EVENT_NAME",
    ):
        result = _publish(plan, tmp_path, _publish_env(**{missing: None}))

        assert result.exit_code == 1
        assert "apimend publish runs in GitHub Actions; use apimend run locally" in result.stderr
    assert traffic.calls == []


def test_publish_refuses_model_keys(tmp_path: Path, traffic: FakeGitHub) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(_plan_text(tmp_path))
    keys = tmp_path / "model.env"
    keys.write_text("NVIDIA_API_KEY=nvapi-SECRETVALUE\n")

    result = _publish(plan, tmp_path, _publish_env(APIMEND_MODEL_ENV_FILE=str(keys)))

    assert result.exit_code == 1
    assert "publish takes no model keys" in result.stderr
    assert "SECRETVALUE" not in result.stdout + result.stderr
    assert keys.exists()
    assert traffic.calls == []


def test_publish_base_only_prints_the_sha_and_sends_nothing(
    tmp_path: Path, traffic: FakeGitHub
) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(_plan_text(tmp_path))

    result = _publish(plan, tmp_path, _publish_env(GITHUB_TOKEN=None), "--base-only")

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == f"base={'b' * 40}\nkind=run"
    assert traffic.calls == []

    other = _publish(plan, tmp_path, _publish_env(GITHUB_SHA="c" * 40), "--base-only")

    assert other.exit_code == 1
    assert "base commit" in other.stderr
    assert traffic.calls == []


def test_publish_needs_checkout_unless_base_only(tmp_path: Path, traffic: FakeGitHub) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(_plan_text(tmp_path))

    base = runner.invoke(
        app, ["publish", str(plan), "--base-only"], env=_publish_env(GITHUB_TOKEN=None)
    )

    assert base.exit_code == 0, base.stderr
    assert base.stdout.strip() == f"base={'b' * 40}\nkind=run"

    send = runner.invoke(app, ["publish", str(plan)], env=_publish_env())

    assert send.exit_code == 1
    assert "apimend publish needs --checkout (the base commit's checkout)" in send.stderr
    assert traffic.calls == []

    unnamed = _publish(plan, tmp_path, _publish_env())

    assert unnamed.exit_code == 1
    assert "apimend publish needs --manifest (the manifest prepare used)" in unnamed.stderr
    assert traffic.calls == []


def _three_prs(text: str) -> str:
    data = json.loads(text)
    pr: dict[str, object] = {
        "kind": "migration",
        "branch": "apimend/x",
        "title": "t",
        "body": "b",
        "draft": True,
        "commit_message": "m",
        "files": [],
        "diff": "",
        "change_ids": [],
        "actions": {},
    }
    data["pull_requests"] = [pr, pr, pr]
    return json.dumps(data)


def _bad_json(text: str) -> str:
    return "{not json"


def _unknown_field(text: str) -> str:
    data = json.loads(text)
    data["surprise"] = 1
    return json.dumps(data)


@pytest.mark.parametrize(
    ("mutate", "named"),
    [
        (_bad_json, "JSON"),
        (_unknown_field, "surprise"),
        (_three_prs, "pull_requests"),
    ],
    ids=["bad-json", "unknown-field", "three-prs"],
)
def test_publish_refuses_a_malformed_plan(
    tmp_path: Path, traffic: FakeGitHub, mutate: Callable[[str], str], named: str
) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(mutate(_plan_text(tmp_path)))

    result = _publish(plan, tmp_path, _publish_env())

    assert result.exit_code == 1
    assert "plan refused (plan file)" in result.stderr
    assert named in result.stderr
    assert traffic.calls == []


# --- S10 PR 3b: publish for a respond plan --------------------------------------------

RESPOND_EVENT: dict[str, Any] = {
    "action": "created",
    "issue": {"number": 1, "pull_request": {"url": "https://api.github.test/pulls/1"}},
    "comment": {
        "id": 5,
        "body": "/apimend fix x",
        "author_association": "COLLABORATOR",
        "user": {"login": "alice", "type": "User"},
    },
}


def _respond_plan(tmp_path: Path, *, reply: bool) -> Path:
    plan: dict[str, Any] = {
        "version": 1,
        "kind": "respond",
        "repo": "acme/shop",
        "workflow_run_id": "4242",
        "workflow_run_attempt": "2",
        "run_id": "a" * 32,
        "pr": 1 if reply else 0,
        "head_ref": "apimend/acmepay-2026-11-01" if reply else "",
        "head_sha": "d" * 40 if reply else "",
        "working_directory": ".",
        "answered": [5] if reply else [],
        "requests": 1 if reply else 0,
        "revision": None,
        "reply": {"verification": None, "notes": ["n"], "cost": None} if reply else None,
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    return path


def _event_file(tmp_path: Path) -> Path:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(RESPOND_EVENT))
    return path


def test_publish_cli_base_only_respond_plan(tmp_path: Path, traffic: FakeGitHub) -> None:
    plan = _respond_plan(tmp_path, reply=True)
    env = _publish_env(GITHUB_TOKEN=None, GITHUB_SHA="c" * 40, GITHUB_EVENT_NAME="issue_comment")

    result = runner.invoke(app, ["publish", str(plan), "--base-only"], env=env)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "kind=respond"
    assert traffic.calls == []


def test_publish_cli_respond_plan(
    tmp_path: Path, traffic: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _respond_plan(tmp_path, reply=True)
    seen: dict[str, Any] = {}

    async def fake(
        given: RespondPlan, *, target: GitHubTarget, ctx: RespondContext
    ) -> RespondResult:
        seen.update(plan=given, target=target, ctx=ctx)
        return RespondResult(action="replied", reason="revision", reply_id=9)

    monkeypatch.setattr(cli, "publish_respond", fake)
    env = _publish_env(
        GITHUB_EVENT_PATH=str(_event_file(tmp_path)), GITHUB_EVENT_NAME="issue_comment"
    )

    result = runner.invoke(app, ["publish", str(plan), "--working-directory", "svc"], env=env)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "replied: revision"
    ctx = seen["ctx"]
    assert ctx.strict
    assert ctx.event == RESPOND_EVENT
    assert ctx.working_directory == "svc"
    assert (ctx.repo, ctx.workflow_run_id, ctx.workflow_run_attempt) == ("acme/shop", "4242", "2")
    assert seen["plan"].pr == 1
    assert seen["target"].token == TOKEN


def test_publish_cli_empty_respond_plan(tmp_path: Path, traffic: FakeGitHub) -> None:
    plan = _respond_plan(tmp_path, reply=False)
    env = _publish_env(
        GITHUB_EVENT_PATH=str(_event_file(tmp_path)), GITHUB_EVENT_NAME="issue_comment"
    )

    result = runner.invoke(app, ["publish", str(plan)], env=env)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "nothing_to_do: nothing to publish"
    assert traffic.calls == []


@pytest.mark.parametrize("event_name", ["issue_comment", "pull_request_review"])
def test_publish_refuses_a_run_plan_in_a_comment_run(
    tmp_path: Path, traffic: FakeGitHub, event_name: str
) -> None:
    # The plan's kind is the plan's own claim: a comment run publishes only a respond
    # plan, whatever the plan says, before --base-only prints anything.
    plan = tmp_path / "plan.json"
    plan.write_text(_plan_text(tmp_path))
    env = _publish_env(GITHUB_TOKEN=None, GITHUB_EVENT_NAME=event_name)

    for extra in (("--base-only",), ()):
        result = _publish(plan, tmp_path, env, *extra)

        assert result.exit_code == 1
        assert "plan refused (kind)" in result.stderr
        assert "base=" not in result.stdout
    assert traffic.calls == []


@pytest.mark.parametrize("event_name", ["schedule", "workflow_dispatch"])
def test_publish_refuses_a_respond_plan_outside_a_comment_run(
    tmp_path: Path, traffic: FakeGitHub, event_name: str
) -> None:
    plan = _respond_plan(tmp_path, reply=True)
    env = _publish_env(GITHUB_EVENT_PATH=str(_event_file(tmp_path)), GITHUB_EVENT_NAME=event_name)

    for extra in (("--base-only",), ()):
        result = runner.invoke(app, ["publish", str(plan), *extra], env=env)

        assert result.exit_code == 1
        assert "plan refused (kind)" in result.stderr
        assert "kind=respond" not in result.stdout
    assert traffic.calls == []
