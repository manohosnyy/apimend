"""The GitHub run split in two (spec: "Prepare (job 1)", "Publish (job 2)"): prepare
writes nothing, publish re-checks the plan and makes the writes a single run made.

GitHub is `FakeGitHub` (in-memory REST API) and pushes go to a local bare repo.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from github_fake import API_URL, FakeGitHub
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.config import ApimendConfig
from apimend.errors import PlanRefused, ToolError
from apimend.memory.store import parse_memory
from apimend.models import Autonomy, Delivery, PRMeta, RunState, Stage
from apimend.models.write_plan import MAX_ISSUES, PlannedIssue, WritePlan
from apimend.orchestrator import publish
from apimend.orchestrator.github_run import (
    GitHubTarget,
    Prepared,
    RunResult,
    prepare_run,
    run_github,
)
from apimend.orchestrator.pipeline import Pipeline, fix
from apimend.orchestrator.publish import PublishContext, manifest_digest, publish_plan
from apimend.orchestrator.run_types import AnalysisMode
from apimend.registry.digest import change_digest
from apimend.registry.loader import load_manifest
from apimend.registry.schema import Manifest
from apimend.report import render_report
from apimend.tools import github as github_tools
from apimend.tools import sandbox
from apimend.tools.github import (
    DIGEST_TITLE,
    parse_digest_meta,
    parse_meta,
    render_meta,
    replace_meta,
)
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
MANIFEST_ID = "acmepay/acmepay-2026-11-01"
FEATURES = ROOT / "tests/fixtures/manifests/acmepay-features.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
CHANGE = "acmepay/2026-11-01/charges-source-renamed"
WEBHOOK_CHANGE = "acmepay/2026-11-01/webhook-charge-source-renamed"
FEATURE = "acmepay/2026-11-01/version-header"
BRANCH = "apimend/acmepay-2026-11-01"
FEATURE_BRANCH = "apimend/acmepay-2026-11-01-features"
FAILED_PASS = "no feature PR: listed in the digest"
TOKEN = "ghs_FAKEtoken0123456789"


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


def _bare(root: Path) -> Path:
    """A local bare `acme/shop.git` under `root`, standing in for github.com."""
    (root / "acme").mkdir(parents=True)
    _git(root / "acme", "init", "-q", "--bare", "shop.git")
    return root


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    return _bare(tmp_path / "remote")


def _remote_refs(remote: Path) -> str:
    return _git(remote / "acme" / "shop.git", "for-each-ref")


def _target(fake: FakeGitHub, remote: Path) -> GitHubTarget:
    return GitHubTarget(
        repo=fake.repo,
        token=TOKEN,
        api_url=API_URL,
        server_url=remote.as_uri(),
        transport=fake.transport,
    )


def _prepare(
    repo: Path,
    python: Path,
    fake: FakeGitHub,
    remote: Path,
    *,
    config: ApimendConfig | None = None,
    manifest: Manifest | None = None,
) -> Prepared:
    return asyncio.run(
        prepare_run(
            repo,
            manifest or load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=config or ApimendConfig(),
            target=_target(fake, remote),
            manifest_ref=MANIFEST_ID,
            config_path=None,
            working_directory=".",
            workflow_run_id="42",
            workflow_run_attempt="1",
            python=python,
        )
    )


def _ctx(
    repo: Path,
    plan: WritePlan,
    *,
    manifest: Manifest | None = None,
    config: ApimendConfig | None = None,
) -> PublishContext:
    """The in-process context; without `manifest` and `config` publish loads both itself,
    from the registry and the checkout."""
    return PublishContext(
        repo="acme/shop",
        checkout=repo,
        strict=False,
        workflow_run_id=None,
        workflow_run_attempt=None,
        working_directory=".",
        config_path=None,
        expected_base=plan.base_sha,
        manifest=manifest,
        config=config,
    )


def _publish(plan: WritePlan, fake: FakeGitHub, remote: Path, ctx: PublishContext) -> RunResult:
    return asyncio.run(publish_plan(plan, target=_target(fake, remote), ctx=ctx))


def _run_github(
    repo: Path, python: Path, fake: FakeGitHub, remote: Path, *, config: ApimendConfig
) -> RunResult:
    return asyncio.run(
        run_github(
            repo,
            load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=config,
            target=_target(fake, remote),
            python=python,
        )
    )


def _with_pr(plan: WritePlan, **update: Any) -> WritePlan:
    """`plan` with its first PR changed (a tampered plan)."""
    [pr, *rest] = plan.pull_requests
    return plan.model_copy(update={"pull_requests": [pr.model_copy(update=update), *rest]})


def _edited_diff(repo: Path, diff: str, edit: Callable[[Path], None]) -> tuple[str, list[str]]:
    """The plan's `diff` plus `edit` of the checkout, as `diff()` writes it, and the files
    it touches. The checkout is left clean."""

    async def go() -> tuple[str, list[str]]:
        await run_git(["apply"], cwd=repo, input=diff.encode("utf-8"))
        edit(repo)
        try:
            return await sandbox.diff(repo), await sandbox.changed_files(repo)
        finally:
            await run_git(["checkout", "--", "."], cwd=repo)

    return asyncio.run(go())


def _no_push(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any push or branch deletion, wherever the name is looked up."""

    async def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("prepare must not push")

    for name in ("push_branch", "delete_branch"):
        monkeypatch.setattr(github_tools, name, refuse)
        monkeypatch.setattr(publish, name, refuse)


# --- prepare ------------------------------------------------------------------------


def test_prepare_run_makes_no_write_request(
    sample_git_repo: Path, sample_python: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_push(monkeypatch)
    fake = FakeGitHub()

    prepared = _prepare(sample_git_repo, sample_python, fake, remote)

    assert fake.calls
    assert {c.method for c in fake.calls} == {"GET"}
    assert _remote_refs(remote) == ""
    assert _git(sample_git_repo, "branch", "--list", "apimend/*") == ""
    plan = prepared.plan
    assert plan.base_sha == _git(sample_git_repo, "rev-parse", "HEAD").strip()
    assert (plan.workflow_run_id, plan.workflow_run_attempt) == ("42", "1")
    assert (plan.manifest_ref, plan.working_directory, plan.config_path) == (MANIFEST_ID, ".", None)
    [pr] = plan.pull_requests
    assert (pr.kind, pr.branch, pr.draft) == ("migration", BRANCH, True)
    assert pr.change_ids == [CHANGE, WEBHOOK_CHANGE]
    assert pr.actions == {CHANGE: "draft_pr", WEBHOOK_CHANGE: "draft_pr"}
    assert "payment_method" in pr.diff
    assert pr.commit_message.startswith("fix(acmepay): migrate to API 2026-11-01")
    assert plan.issues == []
    assert plan.memory_write
    assert [(d.change_id, d.action) for d in prepared.state.decisions] == [
        (CHANGE, "draft_pr"),
        (WEBHOOK_CHANGE, "draft_pr"),
    ]


def test_static_analysis_calls_no_model_once_every_finding_is_handled(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """A release the repo is already past runs every day. Its findings have a PR, and its
    other changes affect nothing: with a model Analyst each of those would be asked about
    again, forever."""
    manifest = load_manifest(MANIFEST)
    other: dict[str, Any] = manifest.changes[0].model_dump(by_alias=True)
    other["id"] = "acmepay/2026-11-01/payment-methods-reason-removed"
    other["target"].update(
        operation="POST /v1/payment_methods",
        operation_id="CreatePaymentMethod",
        pointer="/reason",
        sdk_symbols={"python": ["acmepay.PaymentMethod.create"]},
    )
    changes = [*manifest.changes, type(manifest.changes[0]).model_validate(other)]
    manifest = manifest.model_copy(update={"changes": changes})
    fake = FakeGitHub()
    first = asyncio.run(
        run_github(
            sample_git_repo,
            manifest,
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=ApimendConfig(),
            target=_target(fake, remote),
            python=sample_python,
        )
    )
    assert [d.kind for d, _ in first.opened] == ["pull_request"]
    calls: list[str] = []

    def refuse(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append("model")
        raise AssertionError("no model may run")

    def again(analysis: AnalysisMode) -> Prepared:
        return asyncio.run(
            prepare_run(
                sample_git_repo,
                manifest,
                load_spec(OLD_SPEC),
                load_spec_document(NEW_SPEC),
                config=ApimendConfig(),
                target=_target(fake, remote),
                manifest_ref=MANIFEST_ID,
                config_path=None,
                working_directory=".",
                python=sample_python,
                models={"default": FunctionModel(refuse)},
                use_llm=True,
                analysis=analysis,
            )
        )

    prepared = again("static")

    assert calls == []
    assert (prepared.plan.pull_requests, prepared.plan.issues) == ([], [])
    assert set(prepared.duplicates) == {CHANGE, WEBHOOK_CHANGE}
    with pytest.raises(AssertionError, match="no model may run"):
        again("full")
    assert calls


def _with_bump(manifest: Manifest) -> Manifest:
    """`manifest` with the version bump a bundled header-versioned release has."""
    bump: dict[str, Any] = manifest.changes[0].model_dump(by_alias=True)
    old, new = manifest.release.from_version, manifest.release.to_version
    bump |= {
        "id": f"acmepay/{new}/api-version-bump",
        "kind": "api-version-released",
        "summary": f"Send `Acme-Version: {new}`.",
        "target": {
            "type": "operation",
            "operation": "*",
            "location": "request.header",
            "pointer": "Acme-Version",
        },
        "migration": {
            "transforms": [{"bump_version": {"header": "Acme-Version", "from": old, "to": new}}]
        },
    }
    changes = [*manifest.changes, type(manifest.changes[0]).model_validate(bump)]
    return manifest.model_copy(update={"changes": changes})


@pytest.mark.parametrize(
    ("sent", "subject"),
    [
        ("2026-05-01", "fix(acmepay): migrate to API 2026-11-01"),
        ("2027-03-01", "fix(acmepay): update code for API 2026-11-01"),
    ],
)
def test_a_past_release_fixes_the_code_and_leaves_the_version(
    sample_git_repo: Path, sample_python: Path, remote: Path, sent: str, subject: str
) -> None:
    for name in ("acme_shop/acmepay.py", "tests/test_billing.py"):
        path = sample_git_repo / name
        path.write_text(path.read_text(encoding="utf-8").replace("2026-05-01", sent), "utf-8")
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    _git(sample_git_repo, *identity, "commit", "-q", "--allow-empty", "-am", "set the version")
    manifest = _with_bump(load_manifest(MANIFEST))

    prepared = _prepare(sample_git_repo, sample_python, FakeGitHub(), remote, manifest=manifest)
    fixed = asyncio.run(
        fix(
            sample_git_repo,
            manifest,
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            python=sample_python,
        )
    )

    [pr] = prepared.plan.pull_requests
    assert (pr.title, pr.commit_message.splitlines()[0]) == (subject, subject)
    assert "payment_method" in pr.diff
    moved = sent == "2026-05-01"
    assert ('+ACME_VERSION = "2026-11-01"' in pr.diff) is moved
    assert ("ACME_VERSION" in pr.diff) is moved
    assert fixed.commit is not None
    assert _git(sample_git_repo, "log", "-1", "--format=%s", fixed.commit).strip() == subject


def _send_no_version(repo: Path) -> None:
    for name, line in (
        ("acme_shop/acmepay.py", '        "Acme-Version": ACME_VERSION,\n'),
        ("tests/test_billing.py", '    assert sent.headers["Acme-Version"] == "2026-05-01"\n'),
    ):
        path = repo / name
        source = path.read_text(encoding="utf-8")
        assert line in source
        path.write_text(source.replace(line, ""), encoding="utf-8")
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    _git(repo, *identity, "commit", "-q", "-am", "send no version")


def _with_default_version(manifest: Manifest) -> Manifest:
    versioning = manifest.provider.versioning.model_copy(
        update={"default_version": "2026-05-01", "hosts": ["api.acmepay.example"]}
    )
    provider = manifest.provider.model_copy(update={"versioning": versioning})
    return manifest.model_copy(update={"provider": provider})


SENDS_NONE = "sends no Acme-Version, so AcmePay uses 2026-05-01"


@pytest.mark.parametrize("header", [True, False])
def test_a_fix_for_a_version_the_code_does_not_send_is_a_draft_that_says_so(
    sample_git_repo: Path, sample_python: Path, remote: Path, header: bool
) -> None:
    """An `auto` change, verified, with `autonomy: pr`: only the version holds it back."""
    if not header:
        _send_no_version(sample_git_repo)
    manifest = _with_default_version(_with_bump(load_manifest(MANIFEST)))

    prepared = _prepare(
        sample_git_repo,
        sample_python,
        FakeGitHub(),
        remote,
        manifest=manifest,
        config=ApimendConfig(autonomy="pr"),
    )

    [pr] = prepared.plan.pull_requests
    assert "payment_method" in pr.diff
    assert pr.draft is not header
    reason = f"your code {SENDS_NONE}: send 2026-11-01 when you merge this"
    assert (reason in pr.body) is not header


def test_an_issue_and_a_local_report_say_that_the_code_sends_no_version(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """Neither has a routing reason about it, and a local `fix` ends as **Verified**."""
    _send_no_version(sample_git_repo)
    manifest = _with_default_version(_with_bump(load_manifest(MANIFEST)))

    prepared = _prepare(
        sample_git_repo,
        sample_python,
        FakeGitHub(),
        remote,
        manifest=manifest,
        config=ApimendConfig(autonomy="issue"),
    )
    fixed = asyncio.run(
        fix(
            sample_git_repo,
            manifest,
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            python=sample_python,
        )
    )

    [issue] = prepared.plan.issues
    report = render_report(fixed)
    assert "**Verified**" in report
    for text in (issue.body, report):
        assert text.count(SENDS_NONE) == 1
        assert "send that together with the fix" in text


@pytest.mark.parametrize("case", ["too-many-issues", "long-issue-body"])
def test_prepare_turns_plan_limits_into_a_tool_error(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Over the write plan's limits is an apimend error naming the limits, as for a PR,
    never a raw pydantic `ValidationError`."""
    count, body = (MAX_ISSUES + 1, "body") if case == "too-many-issues" else (1, "x" * 70_000)
    issues = [
        Delivery(kind="issue", title=f"Issue {n}", body=body, change_ids=[CHANGE])
        for n in range(count)
    ]

    async def routed(self: Pipeline, state: RunState, *, stop_after: Stage) -> RunState:
        return state.model_copy(update={"stage": stop_after, "deliveries": issues})

    monkeypatch.setattr(Pipeline, "run", routed)
    fake = FakeGitHub()

    with pytest.raises(ToolError, match=r"exceeds the write plan's limits") as info:
        _prepare(
            sample_git_repo, sample_python, fake, remote, config=ApimendConfig(autonomy="issue")
        )

    assert not isinstance(info.value, ValidationError)
    assert fake.writes == []


# --- the job boundary ---------------------------------------------------------------


def _opened(result: RunResult) -> list[tuple[str, str, list[str], bool, int, str, str]]:
    """The opened items, with the run id taken out of the bodies (each run has its own)."""
    return [
        (
            d.kind,
            d.title,
            d.change_ids,
            d.draft,
            item.number,
            item.url,
            d.body.replace(result.state.run_id, "<run>"),
        )
        for d, item in result.opened
    ]


def test_plan_survives_the_job_boundary(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    """Prepare, the plan through JSON, then publish with nothing but the plan and the
    checkout (it loads the manifest and config itself): the same requests, in the same
    order, and the same opened items as `run_github` on an identical fixture."""
    other = tmp_path / "other"
    shutil.copytree(sample_git_repo, other)
    config = ApimendConfig()

    in_process = FakeGitHub()
    expected = _run_github(other, sample_python, in_process, _bare(tmp_path / "r1"), config=config)

    fake = FakeGitHub()
    remote = _bare(tmp_path / "r2")
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config)
    text = prepared.plan.model_dump_json()
    plan = WritePlan.model_validate_json(text)
    assert plan == prepared.plan
    result = _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert [(c.method, c.path) for c in fake.calls] == [
        (c.method, c.path) for c in in_process.calls
    ]
    assert _opened(result) == _opened(expected)
    assert result.branch == expected.branch == BRANCH
    pushed = _git(remote / "acme" / "shop.git", "rev-parse", f"refs/heads/{BRANCH}")
    assert pushed == _git(sample_git_repo, "rev-parse", BRANCH)
    assert _git(sample_git_repo, "diff", "main", BRANCH) == _git(other, "diff", "main", BRANCH)


# --- publish's re-checks of the diff ------------------------------------------------


def test_publish_refuses_a_plan_whose_diff_fails_the_guard(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests

    def swap_env(repo: Path) -> None:
        path = repo / "acme_shop/acmepay.py"
        text = path.read_text()
        assert "ACMEPAY_API_KEY" in text
        path.write_text(text.replace("ACMEPAY_API_KEY", "ACMEPAY_OTHER_KEY"))

    diff, files = _edited_diff(sample_git_repo, pr.diff, swap_env)
    assert "acme_shop/acmepay.py" in files
    plan = _with_pr(prepared.plan, diff=diff, files=files)
    calls = len(fake.calls)

    with pytest.raises(PlanRefused, match=r"plan refused \(secret guard\)"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.calls[calls:] == []
    assert fake.writes == []
    assert _remote_refs(remote) == ""
    assert _git(sample_git_repo, "branch", "--list", "apimend/*") == ""


def test_publish_refuses_a_diff_touching_an_unlisted_file(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests

    def touch_readme(repo: Path) -> None:
        path = repo / "README.md"
        path.write_text(path.read_text() + "\nOne more line.\n")

    diff, files = _edited_diff(sample_git_repo, pr.diff, touch_readme)
    assert "README.md" in files
    assert "README.md" not in pr.files
    plan = _with_pr(prepared.plan, diff=diff)  # the file list stays as planned

    with pytest.raises(PlanRefused, match=r"plan refused \(diff\).*README\.md"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.writes == []
    assert _remote_refs(remote) == ""


@pytest.mark.parametrize(("fixability", "draft"), [("assisted", True), ("auto", False)])
def test_publish_forces_draft_for_an_assisted_change(
    sample_git_repo: Path,
    sample_python: Path,
    remote: Path,
    tmp_path: Path,
    fixability: str,
    draft: bool,
) -> None:
    """The plan asks for a ready PR (`draft: false`, every action `pr`), as a compromised
    prepare could. Publish recomputes the caps from the manifest it loaded: an `assisted`
    change opens a draft; with every change `auto` the request holds."""
    path = tmp_path / "manifest.yaml"
    path.write_text(
        MANIFEST.read_text().replace("fixability: auto", f"fixability: {fixability}", 1)
    )
    manifest = load_manifest(path)
    config = ApimendConfig(autonomy="pr")
    fake = FakeGitHub()
    # The patch of the `auto` manifest (the codemod fixes it); the plan then claims the
    # manifest publish loads.
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config)
    [pr] = prepared.plan.pull_requests
    assert (pr.draft, pr.actions) == (False, {CHANGE: "pr", WEBHOOK_CHANGE: "pr"})
    plan = _with_pr(prepared.plan, draft=False).model_copy(
        update={"manifest_digest": manifest_digest(manifest)}
    )

    _publish(plan, fake, remote, _ctx(sample_git_repo, plan, manifest=manifest, config=config))

    [pull] = [c for c in fake.writes if c.path.endswith("/pulls")]
    assert pull.json["draft"] is draft


# --- Review Focus 3: nothing to write -----------------------------------------------


@pytest.fixture
def unaffected_git_repo(tmp_path: Path) -> Path:
    """A repo with no AcmePay code: every change is skipped and nothing is opened."""
    repo = tmp_path / "unaffected"
    repo.mkdir()
    (repo / "README.md").write_text("nothing here\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    return repo


@pytest.mark.parametrize("case", ["all_handled", "no_call_sites", "report"])
def test_nothing_to_write(
    sample_git_repo: Path,
    unaffected_git_repo: Path,
    sample_python: Path,
    remote: Path,
    case: Literal["all_handled", "no_call_sites", "report"],
) -> None:
    """A plan with no PRs or issues. Publish makes no write a single run would not make:
    here none (memory is unchanged), and under `autonomy: report` no request at all."""
    fake = FakeGitHub()
    repo = unaffected_git_repo if case == "no_call_sites" else sample_git_repo
    autonomy: Autonomy = "report" if case == "report" else "draft_pr"
    config = ApimendConfig(autonomy=autonomy)
    if case == "all_handled":
        _run_github(repo, sample_python, fake, remote, config=config)  # PR #1, memory
    writes = len(fake.writes)

    prepared = _prepare(repo, sample_python, fake, remote, config=config)
    plan = prepared.plan
    assert (plan.pull_requests, plan.issues, plan.outcome_patches) == ([], [], [])
    assert plan.memory_write is (case != "report")
    calls = len(fake.calls)

    result = _publish(plan, fake, remote, _ctx(repo, plan, config=config))

    assert len(fake.writes) == writes
    assert result.opened == []
    if case == "report":
        assert fake.calls[calls:] == []
    if case == "all_handled":
        assert [(d.change_id, d.action) for d in prepared.state.decisions] == [
            (CHANGE, "skip"),
            (WEBHOOK_CHANGE, "skip"),
        ]
        # Publish finds the same handled changes in its own memory, so its summary can say
        # "2 already handled" instead of "no changes" (dogfood finding 12).
        assert result.duplicates == prepared.duplicates
        assert set(result.duplicates) == {CHANGE, WEBHOOK_CHANGE}


def test_publish_refuses_a_plan_the_config_does_not_allow(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """The plan's autonomy is the config's: `autonomy: report` writes nothing, a plan
    that writes saves memory, and only `draft_pr` or `pr` opens a PR."""
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    plan = prepared.plan
    report = ApimendConfig(autonomy="report")

    with pytest.raises(PlanRefused, match=r"plan refused \(autonomy\): the plan was made"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan, config=report))
    as_report = plan.model_copy(update={"autonomy": "report"})
    with pytest.raises(PlanRefused, match=r"`autonomy: report` writes nothing"):
        _publish(as_report, fake, remote, _ctx(sample_git_repo, as_report, config=report))
    silent = plan.model_copy(update={"memory_write": False})
    with pytest.raises(PlanRefused, match="must save memory"):
        _publish(silent, fake, remote, _ctx(sample_git_repo, silent))
    issue = ApimendConfig(autonomy="issue")
    as_issue = plan.model_copy(update={"autonomy": "issue"})
    with pytest.raises(PlanRefused, match=r"`autonomy: issue` opens no PR"):
        _publish(as_issue, fake, remote, _ctx(sample_git_repo, as_issue, config=issue))

    assert fake.writes == []
    assert _remote_refs(remote) == ""


# --- the feature PR -----------------------------------------------------------------


def _http_migrated(repo: Path) -> None:
    """The sample repo already sending `payment_method`, its tests unpinned from the old
    `Acme-Version`, so the feature pass's fix verifies."""
    for name in ("acme_shop/billing.py", "acme_shop/checkout.py"):
        path = repo / name
        path.write_text(path.read_text().replace('"source": ', '"payment_method": '))
    test = repo / "tests/test_billing.py"
    pinned = 'assert sent.headers["Acme-Version"] == "2026-05-01"'
    assert pinned in test.read_text()
    test.write_text(
        test.read_text().replace(
            pinned, 'assert sent.headers["Acme-Version"] in ("2026-05-01", "2026-11-01")'
        )
    )
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "pm")


def test_feature_pr_failure_uses_the_fallback_digest(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    _http_migrated(sample_git_repo)
    full = load_manifest(FEATURES)
    only = full.model_copy(update={"changes": [c for c in full.changes if c.category == "feature"]})
    config = ApimendConfig(adoption="pr")
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config, manifest=only)
    [pr] = prepared.plan.pull_requests
    assert (pr.kind, pr.branch, pr.change_ids) == ("features", FEATURE_BRANCH, [FEATURE])
    assert [(d.change_id, d.action) for d in prepared.feature_decisions] == [
        (FEATURE, "draft_pr"),
        ("acmepay/2026-11-01/payment-methods-version-header", "skip"),
    ]
    assert prepared.feature_fallback is not None
    fallback = next(d for d in prepared.feature_fallback if d.change_id == FEATURE)
    assert (fallback.action, fallback.reasons[-1]) == ("digest", FAILED_PASS)
    digest = prepared.plan.digest
    assert digest is not None
    assert digest.fallback_entries is not None
    assert [e.change_id for e in digest.fallback_entries] == [FEATURE]
    # Tell the two entry lists apart: only the fallback lists the feature now.
    plan = prepared.plan.model_copy(update={"digest": digest.model_copy(update={"entries": []})})
    fake.fail_next(403, "GitHub Actions is not permitted to create pull requests", on="/pulls")

    result = _publish(plan, fake, remote, _ctx(sample_git_repo, plan, manifest=only, config=config))

    assert result.opened == []
    assert result.feature_branch is None
    assert _remote_refs(remote) == ""  # the pushed feature branch was taken back
    assert any(
        n.startswith("feature pass failed (") and n.endswith("features listed in the digest")
        for n in result.notes
    )
    [issue] = [i for i in fake.items if i.get("title") == DIGEST_TITLE]
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [(e.change_id, e.adopted_in) for e in state.entries] == [(FEATURE, None)]


def test_publish_rebuilds_digest_entries_from_the_manifest(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """Every digest entry field but `sites` and `first_seen_run` is re-derived from the
    manifest publish loaded; a forged summary, provider, digest, ... never reaches the
    digest issue."""
    manifest = load_manifest(FEATURES)
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, manifest=manifest)
    digest = prepared.plan.digest
    assert digest is not None
    assert digest.entries
    honest = {e.change_id: e for e in digest.entries}
    forged_run = "f" * 32
    forged = [
        e.model_copy(
            update={
                "provider": "evilpay",
                "release": "evilpay-1999-01-01",
                "published": "1999-01-01",
                "change_digest": "0" * 16,
                "summary": "Forged summary",
                "benefit": "Forged benefit",
                "suggest_when": "Forged suggestion",
                "sites": ["acme_shop/forged.py:1"],
                "first_seen_run": forged_run,
            }
        )
        for e in digest.entries
    ]
    plan = prepared.plan.model_copy(
        update={"digest": digest.model_copy(update={"entries": forged})}
    )

    _publish(plan, fake, remote, _ctx(sample_git_repo, plan, manifest=manifest))

    [issue] = [i for i in fake.items if i.get("title") == DIGEST_TITLE]
    assert "Forged" not in issue["body"]
    assert "evilpay" not in issue["body"]
    state = parse_digest_meta(issue["body"])
    assert state is not None
    assert [e.change_id for e in state.entries] == list(honest)
    for entry in state.entries:
        expected = honest[entry.change_id].model_copy(
            update={"sites": ["acme_shop/forged.py:1"], "first_seen_run": forged_run}
        )
        assert entry.model_copy(update={"adopted_in": None}) == expected


# --- fix round 1: metadata publish builds itself ------------------------------------


def _stored_record(fake: FakeGitHub, number: int) -> dict[str, object]:
    text = fake.memory_json()
    assert text is not None
    record = parse_memory(text).items[str(number)]
    return record.model_dump(
        include={"release", "branch", "action", "change_ids", "change_digests"}
    )


def _forged(meta: PRMeta, case: str) -> PRMeta:
    forged: dict[str, dict[str, object]] = {
        "change_ids": {"change_ids": ["acmepay/1999-01-01/forged"]},
        "release": {"release": "acmepay-1999-01-01"},
        "branch": {"branch": "apimend/elsewhere"},
        "digest": {"change_digests": dict.fromkeys(meta.change_ids, "0" * 16)},
        "action": {"action": "pr"},  # autonomy draft_pr forces a draft
        "outcome": {"outcome": {"status": "merged", "learned": False}},
    }
    return PRMeta.model_validate({**meta.model_dump(), **forged[case]})


@pytest.mark.parametrize("case", ["change_ids", "release", "branch", "digest", "action", "outcome"])
def test_publish_rebuilds_a_forged_pr_metadata_block(
    sample_git_repo: Path, sample_python: Path, remote: Path, case: str
) -> None:
    """The PR body's metadata block is what memory and later runs' dedup read. Publish
    replaces whatever the plan carries with one built from trusted values."""
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests
    honest = parse_meta(pr.body)
    assert honest is not None
    forged_body = replace_meta(pr.body, _forged(honest, case))
    assert parse_meta(forged_body) != honest
    plan = _with_pr(prepared.plan, body=forged_body)

    result = _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    [pull] = [c for c in fake.writes if c.path.endswith("/pulls")]
    assert pull.json["draft"] is True
    assert pull.json["body"] == pr.body  # the honest block, byte for byte
    assert parse_meta(pull.json["body"]) == honest
    assert honest.change_ids == [CHANGE, WEBHOOK_CHANGE]
    assert (honest.release, honest.branch, honest.action) == (
        "acmepay-2026-11-01",
        BRANCH,
        "draft_pr",
    )
    assert honest.outcome is None
    assert _stored_record(fake, 1) == {
        "release": honest.release,
        "branch": honest.branch,
        "action": honest.action,
        "change_ids": honest.change_ids,
        "change_digests": honest.change_digests,
    }
    [(delivery, _item)] = result.opened
    assert delivery.body == pr.body


def test_publish_rebuilds_a_forged_issue_metadata_block(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    config = ApimendConfig(autonomy="issue")
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config)
    [issue] = prepared.plan.issues
    honest = parse_meta(issue.body)
    assert honest is not None
    forged = honest.model_copy(
        update={"release": "acmepay-1999-01-01", "change_ids": ["acmepay/1999-01-01/forged"]}
    )
    tampered = issue.model_copy(update={"body": replace_meta(issue.body, forged)})
    plan = prepared.plan.model_copy(update={"issues": [tampered]})

    _publish(plan, fake, remote, _ctx(sample_git_repo, plan, config=config))

    [post] = [c for c in fake.writes if c.path == f"/repos/{fake.repo}/issues"]
    assert parse_meta(post.json["body"]) == honest
    assert (honest.action, honest.branch) == ("issue", None)
    assert _stored_record(fake, 1)["change_ids"] == honest.change_ids == [CHANGE, WEBHOOK_CHANGE]


@pytest.mark.parametrize("blocks", [0, 2])
def test_publish_refuses_a_body_without_exactly_one_metadata_block(
    sample_git_repo: Path, sample_python: Path, remote: Path, blocks: int
) -> None:
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests
    meta = parse_meta(pr.body)
    assert meta is not None
    block = render_meta(meta)
    body = pr.body.replace(block, "") if blocks == 0 else pr.body + "\n" + block + "\n"
    plan = _with_pr(prepared.plan, body=body)

    with pytest.raises(PlanRefused, match=r"plan refused \(metadata\): .*exactly one"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.writes == []
    assert _remote_refs(remote) == ""
    assert _git(sample_git_repo, "branch", "--list", "apimend/*") == ""


@pytest.mark.parametrize("marker", [github_tools.DIGEST_PREFIX, github_tools.REPLY_PREFIX])
def test_publish_refuses_a_pr_body_with_another_apimend_marker(
    sample_git_repo: Path, sample_python: Path, remote: Path, marker: str
) -> None:
    """Later runs find the digest issue and skip their own replies by these markers, so
    a planned body may carry none of them besides its one metadata block."""
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests
    plan = _with_pr(prepared.plan, body=pr.body + f"\n{marker} -->\n")

    with pytest.raises(PlanRefused, match=r"plan refused \(metadata\): .*marker"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.writes == []
    assert _remote_refs(remote) == ""


@pytest.mark.parametrize("case", ["digest marker", "reply marker", "digest title"])
def test_publish_refuses_an_issue_that_could_pass_for_the_digest(
    sample_git_repo: Path, sample_python: Path, remote: Path, case: str
) -> None:
    fake = FakeGitHub()
    config = ApimendConfig(autonomy="issue")
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, config=config)
    [issue] = prepared.plan.issues
    updates: dict[str, dict[str, str]] = {
        "digest marker": {"body": issue.body + f"\n{github_tools.DIGEST_PREFIX}{{}} -->\n"},
        "reply marker": {"body": issue.body + f"\n{github_tools.REPLY_MARKER}\n"},
        "digest title": {"title": github_tools.DIGEST_TITLE},
    }
    tampered = issue.model_copy(update=updates[case])
    plan = prepared.plan.model_copy(update={"issues": [tampered]})

    with pytest.raises(PlanRefused, match=r"plan refused \(metadata\): "):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan, config=config))

    assert fake.writes == []


# --- fix round 1: adoption and the feature/migration split --------------------------


def test_publish_refuses_a_feature_in_the_migration_pr_or_an_issue(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    manifest = load_manifest(FEATURES)
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote, manifest=manifest)
    [pr] = prepared.plan.pull_requests
    assert (pr.kind, pr.change_ids) == ("migration", [CHANGE])
    ctx = _ctx(sample_git_repo, prepared.plan, manifest=manifest, config=ApimendConfig())

    with_feature = _with_pr(
        prepared.plan,
        change_ids=[CHANGE, FEATURE],
        actions={CHANGE: "draft_pr", FEATURE: "draft_pr"},
    )
    with pytest.raises(PlanRefused, match=r"plan refused \(change ids\): .*version-header"):
        _publish(with_feature, fake, remote, ctx)
    issue = PlannedIssue(title="t", body=pr.body, change_ids=[FEATURE])
    feature_issue = prepared.plan.model_copy(update={"issues": [issue]})
    with pytest.raises(PlanRefused, match=r"plan refused \(change ids\): .*version-header"):
        _publish(feature_issue, fake, remote, ctx)

    assert fake.writes == []
    assert _remote_refs(remote) == ""


def test_feature_pr_needs_adoption_pr_and_feature_changes_only(
    sample_git_repo: Path, sample_python: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also Minor 2: prepare's feature pass makes only GET requests."""
    _no_push(monkeypatch)
    _http_migrated(sample_git_repo)
    manifest = load_manifest(FEATURES)
    config = ApimendConfig(adoption="pr")
    fake = FakeGitHub()
    prepared = _prepare(
        sample_git_repo, sample_python, fake, remote, config=config, manifest=manifest
    )
    assert {c.method for c in fake.calls} == {"GET"}
    [pr] = prepared.plan.pull_requests
    assert (pr.kind, pr.change_ids) == ("features", [FEATURE])
    monkeypatch.undo()

    digest_only = ApimendConfig(adoption="digest")
    with pytest.raises(PlanRefused, match=r"plan refused \(adoption\): .*`adoption: digest`"):
        _publish(
            prepared.plan,
            fake,
            remote,
            _ctx(sample_git_repo, prepared.plan, manifest=manifest, config=digest_only),
        )
    with_migration = _with_pr(
        prepared.plan,
        change_ids=[FEATURE, CHANGE],
        actions={FEATURE: "draft_pr", CHANGE: "draft_pr"},
    )
    with pytest.raises(PlanRefused, match=r"plan refused \(change ids\): .*source-renamed"):
        _publish(
            with_migration,
            fake,
            remote,
            _ctx(sample_git_repo, with_migration, manifest=manifest, config=config),
        )

    assert fake.writes == []
    assert _remote_refs(remote) == ""


def test_outcome_planning_in_prepare_makes_only_get_requests(
    sample_git_repo: Path, sample_python: Path, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Minor 2: a closed PR with a comment; prepare learns its outcome (the model runs)
    and plans the patch, without writing it."""
    fake = FakeGitHub()
    _run_github(sample_git_repo, sample_python, fake, remote, config=ApimendConfig())
    fake.close(1, merged=False)
    fake.add_comment(1, "We're moving off AcmePay, please don't migrate.")
    calls = len(fake.calls)
    _no_push(monkeypatch)
    learned: dict[str, object] = {"reason": "Team is moving off AcmePay", "rules": []}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, learned)])

    prepared = asyncio.run(
        prepare_run(
            sample_git_repo,
            load_manifest(MANIFEST),
            load_spec(OLD_SPEC),
            load_spec_document(NEW_SPEC),
            config=ApimendConfig(),
            target=_target(fake, remote),
            manifest_ref=MANIFEST_ID,
            config_path=None,
            working_directory=".",
            python=sample_python,
            models={"liaison": FunctionModel(respond)},
            use_llm=True,
        )
    )

    assert {c.method for c in fake.calls[calls:]} == {"GET"}
    [patch] = prepared.plan.outcome_patches
    assert patch.number == 1
    assert patch.outcome is not None
    assert (patch.outcome.status, patch.outcome.reason, patch.outcome.learned) == (
        "closed",
        "Team is moving off AcmePay",
        True,
    )


# --- fix round 1: the diff-text guard on a file the AST guard skips -----------------


def test_publish_refuses_a_credential_added_to_a_non_python_file(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    fake = FakeGitHub()
    prepared = _prepare(sample_git_repo, sample_python, fake, remote)
    [pr] = prepared.plan.pull_requests

    def leak(repo: Path) -> None:
        path = repo / "README.md"
        path.write_text(path.read_text() + "\nkey: sk_live_51Habcdefghijklmn\n")

    diff, files = _edited_diff(sample_git_repo, pr.diff, leak)
    assert "README.md" in files
    plan = _with_pr(prepared.plan, diff=diff, files=files)

    with pytest.raises(PlanRefused, match=r"secret guard.*literal_credential in 'README\.md'"):
        _publish(plan, fake, remote, _ctx(sample_git_repo, plan))

    assert fake.writes == []
    assert _remote_refs(remote) == ""


def test_dedup_digest_is_the_loaded_manifests_when_prepare_rewrites_a_change(
    sample_git_repo: Path, sample_python: Path, remote: Path
) -> None:
    """With no webhooks in the to_version spec, `check_fix_inputs` turns the webhook
    change `assisted`, which changes its digest. Publish writes the loaded manifest's
    digests into the metadata, and prepare dedups against the same ones, so a closed
    item is not re-proposed on the next run."""
    to_spec = {k: v for k, v in load_spec_document(NEW_SPEC).items() if k != "webhooks"}
    manifest = load_manifest(MANIFEST)
    fake = FakeGitHub()

    def run() -> RunResult:
        return asyncio.run(
            run_github(
                sample_git_repo,
                manifest,
                load_spec(OLD_SPEC),
                to_spec,
                config=ApimendConfig(),
                target=_target(fake, remote),
                python=sample_python,
            )
        )

    first = run()

    assert first.opened
    loaded = {c.id: change_digest(c) for c in manifest.changes}
    memory = parse_memory(fake.memory_json() or "")
    for _delivery, item in first.opened:
        record = memory.items[str(item.number)]
        assert record.change_digests == {cid: loaded[cid] for cid in record.change_ids}
        fake.close(item.number, merged=False)
    deliveries = len(fake.delivery_writes)

    second = run()

    assert second.opened == []
    assert len(fake.delivery_writes) == deliveries
    assert {d.action for d in second.state.decisions} == {"skip"}
