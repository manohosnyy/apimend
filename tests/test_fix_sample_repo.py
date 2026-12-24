"""S2 acceptance: `apimend fix --local` on a git copy of the sample repo."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from typer.testing import CliRunner, Result

from apimend import cli
from apimend.agents.liaison import StaticLiaison
from apimend.cli import app
from apimend.models import Delivery, RunState
from apimend.orchestrator import stages as stages_module
from apimend.orchestrator.pipeline import fix as run_pipeline_fix
from apimend.orchestrator.policy import route_all
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import SpecIndex, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
BRANCH = "apimend/acmepay-2026-11-01"

runner = CliRunner()


def _fix(
    repo: Path,
    python: Path,
    report: Path,
    *,
    manifest: Path = MANIFEST,
    to_spec: Path = NEW_SPEC,
    more: Sequence[str] = (),
) -> Result:
    return runner.invoke(
        app,
        [
            "fix",
            str(repo),
            "--local",
            "--manifest",
            str(manifest),
            "--spec",
            str(OLD_SPEC),
            "--to-spec",
            str(to_spec),
            "--python",
            str(python),
            "--report",
            str(report),
            *more,
        ],
    )


STAR_BUMP = ROOT / "tests/fixtures/manifests/acmepay-star-version-bump.yaml"


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


def test_fix_rewrites_all_sites_and_verifies_against_the_new_spec(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report)

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.startswith("Verified: 4 call sites rewritten in 3 files.")
    assert BRANCH in result.stdout
    changed = _git(sample_git_repo, "diff", "--name-only", "main", BRANCH).split()
    assert changed == ["acme_shop/billing.py", "acme_shop/checkout.py", "acme_shop/webhooks.py"]
    diff = _git(sample_git_repo, "diff", "main", BRANCH)
    assert diff.count('+            "payment_method": source,') == 1
    assert '"source":' not in "".join(ln for ln in diff.splitlines() if ln.startswith("+"))
    text = report.read_text(encoding="utf-8")
    assert "| tests | passed |" in text
    assert "| contract | passed |" in text
    worktrees = _git(sample_git_repo, "worktree", "list").strip().splitlines()
    assert len(worktrees) == 1


def test_fix_with_a_wrong_rename_is_not_verified(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    manifest = tmp_path / "wrong.yaml"
    manifest.write_text(  # only the HTTP change's rename is wrong
        MANIFEST.read_text().replace(
            "rename_field: { from: /source, to: /payment_method }",
            "rename_field: { from: /source, to: /payment_methods }",
        ),
        encoding="utf-8",
    )
    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report, manifest=manifest)

    assert result.exit_code == 1
    assert result.stdout.startswith("Not verified: contract. No branch created.")
    assert _git(sample_git_repo, "branch", "--list", BRANCH).strip() == ""
    text = report.read_text(encoding="utf-8")
    assert "'payment_methods' was unexpected" in text
    assert "| tests | passed |" in text


def test_fix_leaves_the_users_working_tree_alone(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    readme = sample_git_repo / "README.md"
    readme.write_text(readme.read_text() + "\nlocal edit\n", encoding="utf-8")

    result = _fix(sample_git_repo, sample_python, tmp_path / "r.md")

    assert result.exit_code == 0, result.stderr + result.stdout
    assert readme.read_text().endswith("\nlocal edit\n")
    assert _git(sample_git_repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert '"source": source' in (sample_git_repo / "acme_shop" / "billing.py").read_text()
    assert "README.md" not in _git(sample_git_repo, "diff", "--name-only", "main", BRANCH)


def test_fix_refuses_to_overwrite_an_existing_branch(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    _git(sample_git_repo, "branch", BRANCH)
    before = _git(sample_git_repo, "rev-parse", BRANCH)

    result = _fix(sample_git_repo, sample_python, tmp_path / "r.md")

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert _git(sample_git_repo, "rev-parse", BRANCH) == before


def test_fix_with_no_affected_sites_does_nothing(tmp_path: Path, sample_python: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    report = tmp_path / "r.md"

    result = _fix(repo, sample_python, report)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.startswith("No affected call sites; nothing to fix.")
    assert "Nothing to fix" in report.read_text(encoding="utf-8")


# --- a model that doesn't finish checking ----------------------------------------------

NOT_CHECKED = "The model did not finish checking 1 change, so an affected call may be missing."


def _analyst_down(monkeypatch: pytest.MonkeyPatch, about: str = "") -> list[str]:
    """The arguments that give `fix` an Analyst model which answers every request about the
    change `about` (default: about any) with HTTP 404, as NVIDIA did on 2026-12-24, and finds
    nothing in the others. No other role has a model."""

    def down(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if about in str(messages):
            raise ModelHTTPError(status_code=404, model_name="m", body="not found")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": []})])

    def scripted(config: object, **kwargs: object) -> stages_module.Stages:
        models = {"analyst": FunctionModel(down)}
        return stages_module.build_stages(config, **{**kwargs, "models": models})  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "build_stages", scripted)
    return ["--model", "test:scripted"]


@pytest.fixture
def analyst_down(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    return _analyst_down(monkeypatch)


def test_fix_says_which_part_the_model_did_not_check(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path, analyst_down: list[str]
) -> None:
    report = tmp_path / "r.md"

    result = _fix(sample_git_repo, sample_python, report, more=analyst_down)

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.startswith(
        f"Verified: 4 call sites rewritten in 3 files. {NOT_CHECKED} Branch {BRANCH} ("
    )
    text = report.read_text(encoding="utf-8")
    assert "**Verified**, but the model did not finish checking 1 change" in text
    assert text.count("LLM analysis stopped: ") == 1


def test_a_verified_fix_without_a_branch_says_it_too(
    sample_git_repo: Path,
    sample_python: Path,
    tmp_path: Path,
    analyst_down: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apimend.errors import SandboxError
    from apimend.tools import sandbox

    async def failing_commit(*args: object, **kwargs: object) -> str:
        raise SandboxError("git commit failed: boom")

    monkeypatch.setattr(sandbox, "commit_branch", failing_commit)

    result = _fix(sample_git_repo, sample_python, tmp_path / "r.md", more=analyst_down)

    assert result.exit_code == 1
    assert result.stdout.startswith(
        f"Verified, but the branch was not created: git commit failed: boom. {NOT_CHECKED} Report: "
    )


def _small_repo(repo: Path, name: str, text: str) -> Path:
    repo.mkdir()
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    return repo


@pytest.mark.parametrize(
    ("code", "why"),
    [
        ("X = 1\n", "the model did not finish checking 1 change"),
        (
            'from acme_handlers import on_charge\n\nHANDLERS = {"charge.succeeded": on_charge}\n',
            "1 handler reference could not be followed and the model did not finish checking "
            "1 change",
        ),
    ],
)
def test_fix_is_no_all_clear_when_the_model_did_not_finish(
    tmp_path: Path, sample_python: Path, analyst_down: list[str], code: str, why: str
) -> None:
    repo = _small_repo(tmp_path / "small", "app.py", code)
    report = tmp_path / "r.md"

    result = _fix(repo, sample_python, report, more=analyst_down)

    assert result.exit_code == 1, result.stderr + result.stdout
    assert result.stdout.startswith(
        f"Not fixed: no call sites found, but {why}. No branch created. Report: {report}"
    )
    assert "**Not fixed**: " in report.read_text(encoding="utf-8")
    assert _git(repo, "branch", "--list", BRANCH).strip() == ""


def test_an_unchecked_version_bump_with_no_site_is_no_all_clear(
    tmp_path: Path, sample_python: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release's bump is its last change, so it is the one a time limit hits."""
    more = _analyst_down(monkeypatch, about="acmepay/2026-11-01/api-version-bump")
    repo = _small_repo(tmp_path / "small", "app.py", "X = 1\n")
    report = tmp_path / "r.md"

    result = _fix(repo, sample_python, report, manifest=STAR_BUMP, more=more)

    assert report.read_text(encoding="utf-8").count("LLM analysis stopped: ") == 1
    assert result.exit_code == 1, result.stderr + result.stdout
    assert result.stdout.startswith(
        "Not fixed: no call sites found, but the model did not finish checking 1 change."
    )


def test_a_fix_that_is_not_verified_says_it_too(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path, analyst_down: list[str]
) -> None:
    manifest = tmp_path / "wrong.yaml"
    manifest.write_text(
        MANIFEST.read_text().replace(
            "rename_field: { from: /source, to: /payment_method }",
            "rename_field: { from: /source, to: /payment_methods }",
        ),
        encoding="utf-8",
    )

    result = _fix(
        sample_git_repo, sample_python, tmp_path / "r.md", manifest=manifest, more=analyst_down
    )

    assert result.exit_code == 1
    assert result.stdout.startswith(
        f"Not verified: contract. {NOT_CHECKED} No branch created. Report: "
    )


def test_a_fix_with_nothing_to_rewrite_says_it_too(
    tmp_path: Path, sample_python: Path, analyst_down: list[str]
) -> None:
    """The bump's site is a call that sends no version: nothing to move."""
    code = (
        "import requests\n\n\ndef charge(cid):\n"
        '    return requests.get(f"https://api.acmepay.example/v1/charges/{cid}", timeout=5)\n'
    )
    repo = _small_repo(tmp_path / "small", "app.py", code)

    result = _fix(repo, sample_python, tmp_path / "r.md", manifest=STAR_BUMP, more=analyst_down)

    assert result.exit_code == 1, result.stderr + result.stdout
    assert result.stdout.startswith(
        "Not fixed: no call site could be rewritten automatically. The model did not finish "
        "checking "
    ), result.stdout
    assert "so an affected call may be missing. No branch created. Report: " in result.stdout


def _spy_python(tmp_path: Path, real: Path) -> tuple[Path, Path]:
    """An interpreter wrapper that leaves a marker when the repo's tests are started."""
    marker = tmp_path / "tests-started"
    spy = tmp_path / "spy-python"
    spy.write_text(f'#!/bin/sh\ntouch "{marker}"\nexec "{real}" "$@"\n', encoding="utf-8")
    spy.chmod(0o755)
    return spy, marker


def test_existing_branch_is_refused_before_any_test_runs(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    _git(sample_git_repo, "branch", BRANCH)
    spy, marker = _spy_python(tmp_path, sample_python)

    result = _fix(sample_git_repo, spy, tmp_path / "r.md")

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert not marker.exists()


def test_invalid_to_spec_is_a_user_error_before_any_test_runs(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(
        NEW_SPEC.read_text().replace('"version": "2026-11-01"', '"versio": "x"'), encoding="utf-8"
    )
    spy, marker = _spy_python(tmp_path, sample_python)

    result = runner.invoke(
        app,
        [
            "fix",
            str(sample_git_repo),
            "--local",
            "--manifest",
            str(MANIFEST),
            "--spec",
            str(OLD_SPEC),
            "--to-spec",
            str(bad),
            "--python",
            str(spy),
            "--report",
            str(tmp_path / "r.md"),
        ],
    )

    assert result.exit_code == 1
    assert "not a valid OpenAPI document" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert not marker.exists()


def test_commit_failure_after_verification_still_writes_the_report(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apimend.errors import SandboxError
    from apimend.tools import sandbox

    async def failing_commit(*args: object, **kwargs: object) -> str:
        raise SandboxError("git commit failed: boom")

    monkeypatch.setattr(sandbox, "commit_branch", failing_commit)
    report = tmp_path / "r.md"

    result = _fix(sample_git_repo, sample_python, report)

    assert result.exit_code == 1
    assert result.stdout.startswith("Verified, but the branch was not created: git commit failed")
    text = report.read_text(encoding="utf-8")
    assert "Branch not created: git commit failed: boom" in text
    assert _git(sample_git_repo, "branch", "--list", BRANCH).strip() == ""


def test_pass_env_reaches_the_repos_tests(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (sample_git_repo / "tests" / "test_env_needed.py").write_text(
        "import os\n\ndef test_needs_env():\n    assert os.environ['SHOP_MODE'] == 'test'\n",
        encoding="utf-8",
    )
    _git(sample_git_repo, "add", "-A")
    _git(sample_git_repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "env")
    monkeypatch.setenv("SHOP_MODE", "test")

    without = _fix(sample_git_repo, sample_python, tmp_path / "a.md")
    _git(sample_git_repo, "worktree", "prune")
    with_env = runner.invoke(
        app,
        [
            "fix",
            str(sample_git_repo),
            "--local",
            "--manifest",
            str(MANIFEST),
            "--spec",
            str(OLD_SPEC),
            "--to-spec",
            str(NEW_SPEC),
            "--python",
            str(sample_python),
            "--report",
            str(tmp_path / "b.md"),
            "--pass-env",
            "SHOP_MODE",
        ],
    )

    assert without.exit_code == 1
    assert with_env.exit_code == 0, with_env.stdout + with_env.stderr


def test_fix_rewrites_the_webhook_handler_and_verifies_it_against_the_spec_fixture(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report)

    assert result.exit_code == 0, result.stderr + result.stdout
    changed = _git(sample_git_repo, "diff", "--name-only", "main", BRANCH).split()
    assert "acme_shop/webhooks.py" in changed
    diff = _git(sample_git_repo, "diff", "main", BRANCH)
    assert '"paid_with": charge["payment_method"]' in diff
    assert "| webhooks | passed |" in report.read_text(encoding="utf-8")


def test_fix_with_a_wrong_webhook_rename_is_not_verified(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    manifest = tmp_path / "wrong.yaml"
    manifest.write_text(
        MANIFEST.read_text().replace(
            "from: /source, to: /payment_method }\n    verification: { contract: true, fixture",
            "from: /source, to: /payment_methods }\n    verification: { contract: true, fixture",
        ),
        encoding="utf-8",
    )
    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report, manifest=manifest)

    assert result.exit_code == 1
    assert result.stdout.startswith("Not verified: webhooks. No branch created.")
    assert _git(sample_git_repo, "branch", "--list", BRANCH).strip() == ""
    assert "raised KeyError: 'payment_methods'" in report.read_text(encoding="utf-8")


def test_fix_with_only_an_unfollowed_webhook_handler_needs_a_person(
    tmp_path: Path, sample_python: Path
) -> None:
    repo = tmp_path / "hooks"
    repo.mkdir()
    (repo / "hooks.py").write_text(
        'from acme_handlers import on_charge\n\nHANDLERS = {"charge.succeeded": on_charge}\n',
        encoding="utf-8",
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    report = tmp_path / "r.md"

    result = _fix(repo, sample_python, report)

    note = (
        "hooks.py:3: routing table maps charge.succeeded to imported name on_charge; not followed"
    )
    assert result.exit_code == 1, result.stderr + result.stdout
    assert result.stdout.startswith(
        "Not fixed: no call sites found, but 1 handler reference could not be followed."
        " No branch created."
    )
    assert f"note: acmepay/2026-11-01/webhook-charge-source-renamed: {note}" in result.stdout
    text = report.read_text(encoding="utf-8")
    assert "**Not fixed**" in text
    assert f"- acmepay/2026-11-01/webhook-charge-source-renamed: {note}" in text
    assert _git(repo, "branch", "--list", BRANCH).strip() == ""


def test_fix_pins_the_old_default_and_verifies(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    report = tmp_path / "apimend-report.md"
    manifest = ROOT / "tests/fixtures/manifests/acmepay-default-limit.yaml"
    # The manifest covers only the `limit` default, so the new spec is the old one with
    # just that default moved. (The full 2026-11-01 spec also renames `source`, which
    # this manifest does not migrate, so the contract check would rightly fail on it.)
    new_spec = json.loads(OLD_SPEC.read_text(encoding="utf-8"))
    new_spec["info"]["version"] = "2026-11-01"
    limit = next(
        p for p in new_spec["paths"]["/v1/charges"]["get"]["parameters"] if p.get("name") == "limit"
    )
    limit["schema"]["default"] = 100
    to_spec = tmp_path / "openapi-limit-default.json"
    to_spec.write_text(json.dumps(new_spec), encoding="utf-8")

    result = _fix(sample_git_repo, sample_python, report, manifest=manifest, to_spec=to_spec)

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.startswith("Verified:")
    diff = _git(sample_git_repo, "diff", "main", BRANCH, "--", "acme_shop/billing.py")
    assert '{"customer": customer, "limit": 10} if customer else {"limit": 10}' in diff
    assert "| contract | passed |" in report.read_text(encoding="utf-8")


AUTH_MANIFEST = ROOT / "tests/fixtures/manifests/acmepay-auth.yaml"
AUTH = "acmepay/2026-11-01/auth-bearer"
SCOPE = "acmepay/2026-11-01/refunds-scope"


def _auth_spec(tmp_path: Path) -> tuple[dict[str, object], Path]:
    """The auth manifest changes no payload, so the new spec is the old one at the new
    version."""
    new_spec = json.loads(OLD_SPEC.read_text(encoding="utf-8"))
    new_spec["info"]["version"] = "2026-11-01"
    to_spec = tmp_path / "openapi-auth.json"
    to_spec.write_text(json.dumps(new_spec), encoding="utf-8")
    return new_spec, to_spec


def _auth_deliveries(
    repo: Path, python: Path, new_spec: dict[str, object]
) -> tuple[RunState, dict[str, Delivery]]:
    """`fix --local` renders no deliveries, so run the same pipeline, route it with
    autonomy `pr` and compose; one delivery per kind."""
    old_doc = load_spec_document(OLD_SPEC)
    state = asyncio.run(
        run_pipeline_fix(
            repo,
            load_manifest(AUTH_MANIFEST),
            SpecIndex.from_document(old_doc),
            new_spec,
            python=python,
            branch="apimend/auth-deliveries",
            from_document=old_doc,
        )
    ).state
    routed = state.model_copy(update={"decisions": route_all(state, "pr")})
    deliveries = asyncio.run(StaticLiaison().compose(routed))
    by_kind = {d.kind: d for d in deliveries}
    assert len(by_kind) == len(deliveries)
    return routed, by_kind


def _changed_lines(diff: str) -> tuple[list[str], list[str]]:
    added = [ln for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    removed = [ln for ln in diff.splitlines() if ln.startswith("-") and not ln.startswith("---")]
    return added, removed


def test_fix_leaves_tests_alone_when_they_do_not_pin_the_old_scheme(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    report = tmp_path / "apimend-report.md"
    new_spec, to_spec = _auth_spec(tmp_path)
    # A repo whose tests already expect the new scheme: only the source file changes and
    # no test-expectation line is reported. (The unmodified repo is the next test.)
    pinned = sample_git_repo / "tests" / "test_billing.py"
    pinned.write_text(
        pinned.read_text(encoding="utf-8").replace('== "token test-key', '== "Bearer test-key'),
        encoding="utf-8",
    )
    _git(sample_git_repo, "add", "-A")
    _git(sample_git_repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "bearer")

    result = _fix(sample_git_repo, sample_python, report, manifest=AUTH_MANIFEST, to_spec=to_spec)

    assert result.exit_code == 0, result.stderr + result.stdout
    changed = _git(sample_git_repo, "diff", "--name-only", "main", BRANCH).split()
    assert changed == ["acme_shop/acmepay.py"]
    added, removed = _changed_lines(_git(sample_git_repo, "diff", "main", BRANCH))
    assert len(added) == 1
    assert len(removed) == 1
    assert "f\"token {os.environ['ACMEPAY_API_KEY']}\"" in removed[0]
    assert "f\"Bearer {os.environ['ACMEPAY_API_KEY']}\"" in added[0]
    text = report.read_text(encoding="utf-8")
    assert "| contract | passed |" in text
    assert "refunds:write" in text
    _state, by_kind = _auth_deliveries(sample_git_repo, sample_python, new_spec)
    assert set(by_kind) == {"pull_request", "issue"}
    assert by_kind["pull_request"].change_ids == [AUTH]
    assert "**Auth header:** `Authorization` now uses the `Bearer` scheme" in (
        by_kind["pull_request"].body
    )
    assert "Test expectations updated" not in by_kind["pull_request"].body
    issue = by_kind["issue"]
    assert issue.change_ids == [SCOPE]
    assert "**Admin action needed:**" in issue.body
    assert "refunds:write" in issue.body
    assert issue.body.startswith("1 change in acmepay API 2026-11-01 needs action outside")


def test_fix_auth_scheme_on_the_unmodified_sample_repo_is_verified(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    """The repo's own test pins `token test-key-...`: the auth fix updates that
    expectation too, `secret_guard` sees the test key only moved within its file, and
    the run is verified. The auth change gets a PR, the scope change an issue."""
    report = tmp_path / "apimend-report.md"
    new_spec, to_spec = _auth_spec(tmp_path)

    result = _fix(sample_git_repo, sample_python, report, manifest=AUTH_MANIFEST, to_spec=to_spec)

    assert result.exit_code == 0, result.stderr + result.stdout
    changed = _git(sample_git_repo, "diff", "--name-only", "main", BRANCH).split()
    assert changed == ["acme_shop/acmepay.py", "tests/test_billing.py"]
    added, removed = _changed_lines(_git(sample_git_repo, "diff", "main", BRANCH))
    assert removed == [
        '-        "Authorization": f"token {os.environ[\'ACMEPAY_API_KEY\']}",',
        '-    assert sent.headers["Authorization"] == "token test-key-not-a-secret"',
    ]
    assert added == [
        '+        "Authorization": f"Bearer {os.environ[\'ACMEPAY_API_KEY\']}",',
        '+    assert sent.headers["Authorization"] == "Bearer test-key-not-a-secret"',
    ]
    text = report.read_text(encoding="utf-8")
    assert "| secret_guard | passed |" in text
    assert "| tests | passed |" in text
    assert "| contract | passed |" in text
    state, by_kind = _auth_deliveries(sample_git_repo, sample_python, new_spec)
    decisions = {d.change_id: d for d in state.decisions}
    assert decisions[AUTH].action == "pr"
    assert set(by_kind) == {"pull_request", "issue"}
    pull = by_kind["pull_request"]
    assert pull.change_ids == [AUTH]
    assert (
        "**Auth header:** `Authorization` now uses the `Bearer` scheme  \n"
        "Test expectations updated in: `tests/test_billing.py`\n"
    ) in pull.body
    issue = by_kind["issue"]
    assert issue.change_ids == [SCOPE]
    assert "**Admin action needed:**" in issue.body
    assert "refunds:write" in issue.body


S9_MANIFEST = ROOT / "tests/fixtures/manifests/acmepay-s9-demo.yaml"
DEFAULT_LIMIT = "acmepay/2026-11-01/list-charges-default-limit"


def test_s9_demo_one_release_three_outcomes(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    """One release, three changes, on the unmodified sample repo: the auth format change
    is migrated (test expectation included) and the old `limit` default is pinned in the
    same PR; the new required scope becomes an issue."""
    report = tmp_path / "apimend-report.md"
    new_spec: dict[str, Any] = json.loads(OLD_SPEC.read_text(encoding="utf-8"))
    new_spec["info"]["version"] = "2026-11-01"
    for param in new_spec["paths"]["/v1/charges"]["get"]["parameters"]:
        if param.get("name") == "limit":
            param["schema"]["default"] = 100
    to_spec = tmp_path / "openapi-s9.json"
    to_spec.write_text(json.dumps(new_spec), encoding="utf-8")

    result = _fix(sample_git_repo, sample_python, report, manifest=S9_MANIFEST, to_spec=to_spec)

    assert result.exit_code == 0, result.stderr + result.stdout
    changed = _git(sample_git_repo, "diff", "--name-only", "main", BRANCH).split()
    assert changed == ["acme_shop/acmepay.py", "acme_shop/billing.py", "tests/test_billing.py"]
    key = "{os.environ['ACMEPAY_API_KEY']}"
    expected = {
        "acme_shop/acmepay.py": (
            [f'-        "Authorization": f"token {key}",'],
            [f'+        "Authorization": f"Bearer {key}",'],
        ),
        "acme_shop/billing.py": (
            ['-    params = {"customer": customer} if customer else {}'],
            ['+    params = {"customer": customer, "limit": 10} if customer else {"limit": 10}'],
        ),
        "tests/test_billing.py": (
            ['-    assert sent.headers["Authorization"] == "token test-key-not-a-secret"'],
            ['+    assert sent.headers["Authorization"] == "Bearer test-key-not-a-secret"'],
        ),
    }
    for path, (want_removed, want_added) in expected.items():
        added, removed = _changed_lines(_git(sample_git_repo, "diff", "main", BRANCH, "--", path))
        assert (path, removed, added) == (path, want_removed, want_added)
    # The pin sits inside list_charges, the GET /v1/charges call.
    billing_hunk = _git(sample_git_repo, "diff", "main", BRANCH, "--", "acme_shop/billing.py")
    assert "def list_charges(" in billing_hunk
    text = report.read_text(encoding="utf-8")
    assert "| tests | passed" in text
    assert "| contract | passed |" in text

    old_doc = load_spec_document(OLD_SPEC)
    state = asyncio.run(
        run_pipeline_fix(
            sample_git_repo,
            load_manifest(S9_MANIFEST),
            SpecIndex.from_document(old_doc),
            new_spec,
            python=sample_python,
            branch="apimend/s9-demo",
            from_document=old_doc,
        )
    ).state
    routed = state.model_copy(update={"decisions": route_all(state, "pr")})
    deliveries = asyncio.run(StaticLiaison().compose(routed))
    by_kind = {d.kind: d for d in deliveries}
    assert len(by_kind) == len(deliveries) == 2
    assert all(d.action == "pr" for d in routed.decisions if d.change_id != SCOPE)
    pull = by_kind["pull_request"]
    assert pull.draft is False
    assert sorted(pull.change_ids) == sorted([AUTH, DEFAULT_LIMIT])
    assert "**Auth header:** `Authorization` now uses the `Bearer` scheme" in pull.body
    assert "Test expectations updated in: `tests/test_billing.py`" in pull.body
    assert "this PR sends `10` explicitly" in pull.body
    issue = by_kind["issue"]
    assert issue.change_ids == [SCOPE]
    assert "**Admin action needed:**" in issue.body
    assert "refunds:write" in issue.body


def test_release_wide_version_bump_moves_the_pin_and_its_test_and_verifies(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    """A manifest's `"*"` bump next to its other changes: the pinned version and the test
    that asserts it move with the fixes, and the run verifies with no model."""
    from apimend.tools.pinned_versions import find_pinned_versions

    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report, manifest=STAR_BUMP)

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.startswith("Verified:"), result.stdout
    diff = _git(sample_git_repo, "diff", "main", BRANCH)
    assert '+ACME_VERSION = "2026-11-01"' in diff
    assert '+    assert sent.headers["Acme-Version"] == "2026-11-01"' in diff
    text = report.read_text(encoding="utf-8")
    assert "| tests | passed |" in text
    assert "| contract | passed |" in text
    # What `registry detect` reads next: the pin moved to the release's to_version.
    _git(sample_git_repo, "checkout", "-q", BRANCH)
    pins = find_pinned_versions(sample_git_repo, {"Acme-Version": "acmepay"})
    assert {p.version for p in pins} == {"2026-11-01"}
