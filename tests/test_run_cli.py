"""`apimend run`: GitHub mode from the command line, against FakeGitHub."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Literal

import pytest
from github_fake import API_URL, FakeGitHub
from typer.testing import CliRunner, Result

from apimend import cli
from apimend.cli import app
from apimend.config import ApimendConfig
from apimend.errors import ConfigError
from apimend.models import DigestIssue, DigestState, RunState
from apimend.orchestrator.github_run import GitHubTarget, RunResult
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
