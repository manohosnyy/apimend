from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    RetryFeedbackPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from structlog.testing import capture_logs

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.base import RunBudget
from apimend.agents.fixer import LLMFixer, StaticFixer, build_fixer_prompt
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import StaticVerifier
from apimend.agents.watcher import StaticWatcher
from apimend.config import Conventions
from apimend.models import (
    AddOptionalHeaderSpec,
    AddRequiredFieldSpec,
    AnyOperation,
    BumpVersionSpec,
    CallSite,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    ChangeEvent,
    ChangeTypeSpec,
    CheckResult,
    ErrorContractChangeSpec,
    LearnedRule,
    ManualSpec,
    MigrationPlan,
    MoveFieldSpec,
    OperationRef,
    Patch,
    RemoveFieldSpec,
    RenameFieldSpec,
    RenameSymbolSpec,
    RepairFeedback,
    ReplaceOperationSpec,
    RunState,
    SdkRef,
    TransformSpec,
    VerificationReport,
)
from apimend.orchestrator.policy import route
from apimend.registry.loader import load_manifest
from apimend.tools.code_search import find_http_calls, find_sdk_calls
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git
from apimend.tools.secret_guard import find_violations

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"


async def _plan(state: RunState) -> MigrationPlan:
    [event, _webhook] = await StaticWatcher(load_manifest(MANIFEST)).watch(state)
    impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
    return await StaticPlanner().plan(event, impact, state)


def _fix(repo: Path, *, to_pointer: str | None = None) -> Patch:
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> Patch:
        plan = await _plan(state)
        if to_pointer is not None:
            rename = RenameFieldSpec(from_pointer="/source", to_pointer=to_pointer)
            plan = plan.model_copy(update={"transforms": [rename]})
        return await StaticFixer().fix([plan], state)

    return asyncio.run(scenario())


def test_fixer_rewrites_the_three_sample_call_sites(sample_git_repo: Path) -> None:
    patch = _fix(sample_git_repo)

    assert patch.files == ["acme_shop/billing.py", "acme_shop/checkout.py"]
    assert [(o.file, o.line, o.status) for o in patch.outcomes] == [
        ("acme_shop/billing.py", 15, "applied"),
        ("acme_shop/checkout.py", 19, "applied"),
        ("acme_shop/checkout.py", 33, "applied"),
    ]
    added = [ln for ln in patch.diff.splitlines() if ln.startswith("+") and '"' in ln]
    assert len([ln for ln in added if '"payment_method"' in ln]) == 3
    assert not any('"source"' in ln for ln in added)
    assert patch.applied


def test_fixer_skips_non_codemod_plans(sample_git_repo: Path) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)

    async def scenario() -> Patch:
        plan = (await _plan(state)).model_copy(update={"strategy": "llm_edit"})
        return await StaticFixer().fix([plan], state)

    patch = asyncio.run(scenario())

    assert (patch.diff, patch.files, patch.outcomes) == ("", [], [])


def test_fixer_reports_transform_errors_as_unresolved(sample_git_repo: Path) -> None:
    patch = _fix(sample_git_repo, to_pointer="/card/payment_method")

    assert patch.diff == ""
    assert {o.status for o in patch.outcomes} == {"unresolved"}
    assert all("move_field" in o.detail for o in patch.outcomes)


def test_fixer_leaves_sdk_site_unresolved(sample_git_repo: Path) -> None:
    source = 'import acmepay\n\nacmepay.Charge.create(amount=1, source="tok")\n'
    (sample_git_repo / "acme_shop" / "sdk.py").write_text(source, encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))

    patch = _fix(sample_git_repo)

    sdk = [(o.line, o.status) for o in patch.outcomes if o.file == "acme_shop/sdk.py"]
    assert sdk == [(3, "unresolved")]
    assert "acme_shop/sdk.py" not in patch.files
    assert (sample_git_repo / "acme_shop" / "sdk.py").read_text(encoding="utf-8") == source


async def _commit_all(repo: Path) -> None:
    await run_git(["add", "-A"], cwd=repo)
    await run_git(
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "sdk"],
        cwd=repo,
    )


BUMP = ROOT / "tests/fixtures/manifests/acmepay-version-bump.yaml"
V1 = OperationRef(method="GET", path="/v1/charges/{charge_id}")
V2 = OperationRef(method="GET", path="/v2/charges/{charge_id}")


def _plan_for(site: CallSite, transform: TransformSpec, **update: object) -> MigrationPlan:
    return MigrationPlan(
        change_id="acmepay/2027-03-01/x",
        strategy="codemod",
        operation=site.operation,
        location="request.body",
        transforms=[transform],
        sites=[site],
        reason="test",
    ).model_copy(update=update)


def test_static_fixer_marks_add_required_field_sites_unresolved(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("import httpx\nhttpx.post('u', json={})\n", "utf-8")
    asyncio.run(run_git(["init", "-q"], cwd=tmp_path))
    asyncio.run(_commit_all(tmp_path))
    site = CallSite(
        file="app.py",
        line=2,
        column=1,
        client="httpx",
        operation=OperationRef(method="POST", path="/v1/refunds"),
    )
    plan = _plan_for(site, AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why"))
    state = RunState(repo=tmp_path, workspace=tmp_path)

    patch = asyncio.run(StaticFixer().fix([plan], state))

    [outcome] = patch.outcomes
    assert outcome.status == "unresolved"
    assert "LLM" in outcome.detail


def _static_fix(tmp_path: Path, source: str, transform: TransformSpec, **update: object) -> Patch:
    (tmp_path / "app.py").write_text(source, "utf-8")
    asyncio.run(run_git(["init", "-q"], cwd=tmp_path))
    asyncio.run(_commit_all(tmp_path))
    site = CallSite(
        file="app.py",
        line=2,
        column=1,
        client="requests",
        operation=OperationRef(method="GET", path="/v1/items"),
    )
    plan = _plan_for(site, transform, **update)
    return asyncio.run(StaticFixer().fix([plan], RunState(repo=tmp_path, workspace=tmp_path)))


def test_static_fixer_applies_change_default(tmp_path: Path) -> None:
    patch = _static_fix(
        tmp_path,
        'import requests\nrequests.get("u", params={"a": 1})\n',
        ChangeDefaultSpec(pointer="/limit", from_value=10, to_value=20),
        location="request.query",
    )

    [outcome] = patch.outcomes
    assert outcome.status == "applied"
    assert '"limit": 10' in (tmp_path / "app.py").read_text("utf-8")


@pytest.mark.parametrize(
    ("transform", "location", "source", "expected"),
    [
        (
            ChangeEnumSpec(pointer="/mode", mapping={"old": "new"}),
            "request.body",
            'import requests\nrequests.post("u", json={"mode": "old"})\n',
            '"mode": "new"',
        ),
        (
            RemoveFieldSpec(pointer="/legacy"),
            "request.body",
            'import requests\nrequests.post("u", json={"legacy": 1, "keep": 2})\n',
            '"keep": 2',
        ),
        (
            MoveFieldSpec(
                from_location="request.query",
                from_pointer="/q",
                to_location="request.body",
                to_pointer="/q",
            ),
            "request.query",
            'import requests\nrequests.post("u", params={"q": 1}, json={"a": 2})\n',
            '"q": 1',
        ),
    ],
)
def test_static_fixer_applies_enum_remove_and_move(
    tmp_path: Path, transform: TransformSpec, location: str, source: str, expected: str
) -> None:
    patch = _static_fix(tmp_path, source, transform, location=location)

    [outcome] = patch.outcomes
    assert outcome.status == "applied", outcome.detail
    text = (tmp_path / "app.py").read_text("utf-8")
    assert expected in text
    assert text != source
    if isinstance(transform, RemoveFieldSpec):
        assert "legacy" not in text


def test_static_fixer_webhook_location_is_unresolved_for_value_codemods(tmp_path: Path) -> None:
    patch = _static_fix(
        tmp_path,
        'import requests\nrequests.get("u")\n',
        RemoveFieldSpec(pointer="/legacy"),
        location="payload",
    )

    [outcome] = patch.outcomes
    assert outcome.status == "unresolved"
    assert "payload" in outcome.detail


def test_static_fixer_change_type_still_needs_an_llm(tmp_path: Path) -> None:
    patch = _static_fix(
        tmp_path,
        'import requests\nrequests.get("u")\n',
        ChangeTypeSpec(pointer="/n", from_type="string", to_type="integer"),
    )

    [outcome] = patch.outcomes
    assert outcome.status == "unresolved"
    assert "needs an LLM edit" in outcome.detail


def test_static_fixer_applies_replace_operation(sample_git_repo: Path) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    site = CallSite(
        file="acme_shop/billing.py", line=31, column=16, client="requests", operation=V1
    )
    transform = ReplaceOperationSpec(from_operation=V1, to_operation=V2)

    patch = asyncio.run(StaticFixer().fix([_plan_for(site, transform)], state))

    assert [(o.status, o.by) for o in patch.outcomes] == [("applied", "codemod")]
    assert '+        f"https://api.acmepay.example/v2/charges/{charge_id}",' in patch.diff


def test_static_fixer_bumps_the_version_header(sample_git_repo: Path) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)

    async def scenario() -> Patch:
        [event] = await StaticWatcher(load_manifest(BUMP)).watch(state)
        impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
        plan = await StaticPlanner().plan(event, impact, state)
        return await StaticFixer().fix([plan], state)

    patch = asyncio.run(scenario())

    # The pin moves, and so does the sample test that asserts the old version.
    assert patch.files == ["acme_shop/acmepay.py", "tests/test_billing.py"]
    assert {o.status for o in patch.outcomes} == {"applied"}
    assert all("acme_shop/acmepay.py:7" in o.detail for o in patch.outcomes)
    assert '+ACME_VERSION = "2026-11-01"' in patch.diff
    assert '+    assert sent.headers["Acme-Version"] == "2026-11-01"' in patch.diff
    assert patch.test_expectations == {
        "acmepay/2026-11-01/version-header": ["tests/test_billing.py"]
    }


STAR_BUMP = ROOT / "tests/fixtures/manifests/acmepay-star-version-bump.yaml"
STAR_BUMP_ID = "acmepay/2026-11-01/api-version-bump"


def _star_bump_fix(repo: Path) -> Patch:
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> Patch:
        events = await StaticWatcher(load_manifest(STAR_BUMP)).watch(state)
        [event] = [e for e in events if e.change_id == STAR_BUMP_ID]
        impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
        plan = await StaticPlanner().plan(event, impact, state)
        assert plan.strategy == "codemod"
        return await StaticFixer().fix([plan], state)

    return asyncio.run(scenario())


def test_static_fixer_bumps_the_version_for_every_call(sample_git_repo: Path) -> None:
    patch = _star_bump_fix(sample_git_repo)

    # Every AcmePay call of the sample repo is a site of the "*" bump.
    assert len(patch.outcomes) == len(find_http_calls(sample_git_repo)) > 1
    assert {o.status for o in patch.outcomes} == {"applied"}
    assert patch.files == ["acme_shop/acmepay.py", "tests/test_billing.py"]
    assert '+ACME_VERSION = "2026-11-01"' in patch.diff
    assert patch.test_expectations == {STAR_BUMP_ID: ["tests/test_billing.py"]}
    assert patch.moved_versions == {STAR_BUMP_ID: ["2026-05-01"]}


def test_static_fixer_star_bump_with_no_pin_changes_nothing(sample_git_repo: Path) -> None:
    client = sample_git_repo / "acme_shop" / "acmepay.py"
    client.write_text(
        client.read_text(encoding="utf-8").replace('"Acme-Version": ACME_VERSION,\n', ""),
        encoding="utf-8",
    )
    asyncio.run(_commit_all(sample_git_repo))

    patch = _star_bump_fix(sample_git_repo)

    # No pinned version (the account's default): nothing to do, not a failed site.
    assert patch.outcomes
    assert {o.status for o in patch.outcomes} == {"not_present"}
    assert all("nothing to bump" in o.detail for o in patch.outcomes)
    assert patch.diff == ""


def test_static_fixer_one_operation_bump_with_no_pin_stays_unresolved(
    sample_git_repo: Path,
) -> None:
    client = sample_git_repo / "acme_shop" / "acmepay.py"
    client.write_text(
        client.read_text(encoding="utf-8").replace('"2026-05-01"', '"2026-02-01"'),
        encoding="utf-8",
    )
    asyncio.run(_commit_all(sample_git_repo))
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)

    async def scenario() -> Patch:
        [event] = await StaticWatcher(load_manifest(BUMP)).watch(state)
        impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
        plan = await StaticPlanner().plan(event, impact, state)
        return await StaticFixer().fix([plan], state)

    patch = asyncio.run(scenario())

    assert {o.status for o in patch.outcomes} == {"unresolved"}


ANY_OP = OperationRef(method="POST", path="/v1/charges")


def _auth_plan(transform: ChangeAuthHeaderSpec, state: RunState) -> MigrationPlan:
    """A plan over every HTTP call of the sample repo, as an `operation: "*"` target gives."""
    sites = [
        CallSite(file=c.file, line=c.line, column=c.column, client=c.client, operation=ANY_OP)
        for c in find_http_calls(state.source_dir)
    ]
    return MigrationPlan(
        change_id="acmepay/2027-03-01/auth-bearer",
        strategy="codemod",
        operation=ANY_OP,
        location="request.body",
        transforms=[transform],
        sites=sites,
        reason="test",
    )


def test_static_fixer_applies_change_auth_header(sample_git_repo: Path) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    transform = ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer"
    )

    plan = _auth_plan(transform, state)

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert patch.files == ["acme_shop/acmepay.py", "tests/test_billing.py"]
    assert {o.status for o in patch.outcomes} == {"applied"}
    assert len(patch.outcomes) == len(plan.sites)
    assert _changed(patch.diff) == [
        '-        "Authorization": f"token {os.environ[\'ACMEPAY_API_KEY\']}",',
        '+        "Authorization": f"Bearer {os.environ[\'ACMEPAY_API_KEY\']}",',
        '-    assert sent.headers["Authorization"] == "token test-key-not-a-secret"',
        '+    assert sent.headers["Authorization"] == "Bearer test-key-not-a-secret"',
    ]
    assert find_violations(patch.diff) == []


def _changed(diff: str) -> list[str]:
    return [
        line for line in diff.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]


def test_static_fixer_updates_test_expectations_after_an_applied_auth_plan(
    sample_git_repo: Path,
) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    transform = ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer"
    )
    plan = _auth_plan(transform, state)

    outcomes = StaticFixer().apply(plan, state)

    assert {o.status for o in outcomes} == {"applied"}
    # The test expectation is not a call site: no outcome, but it is in the patch.
    assert {o.file for o in outcomes} == {
        "acme_shop/billing.py",
        "acme_shop/checkout.py",
        "acme_shop/refunds.py",
    }
    text = (sample_git_repo / "tests/test_billing.py").read_text(encoding="utf-8")
    assert '== "Bearer test-key-not-a-secret"' in text
    assert '"token ' not in text


def test_static_fixer_leaves_test_expectations_when_no_auth_site_was_applied(
    sample_git_repo: Path,
) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    acmepay = sample_git_repo / "acme_shop/acmepay.py"
    # Already migrated: every site is `not_present`, so the codemod applied nothing.
    acmepay.write_text(acmepay.read_text("utf-8").replace('f"token ', 'f"Bearer '), "utf-8")
    asyncio.run(_commit_all(sample_git_repo))
    transform = ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer"
    )
    plan = _auth_plan(transform, state)

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert {o.status for o in patch.outcomes} == {"not_present"}
    assert (patch.diff, patch.files) == ("", [])


GITHUB_MODULE = """\
import os

import requests


def get_user() -> dict[str, object]:
    response = requests.get(
        "https://api.github.com/user",
        headers={"Authorization": f"token {os.environ['GITHUB_TOKEN']}"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()
"""
GITHUB_TEST = """

@responses.activate
def test_get_user_sends_the_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "gh-test-token-not-a-secret")
    responses.get("https://api.github.com/user", json={"login": "octocat"})

    from acme_shop import github

    assert github.get_user() == {"login": "octocat"}
    sent = responses.calls[0].request
    assert sent.headers["Authorization"] == "token gh-test-token-not-a-secret"
"""
AUTH_MANIFEST = ROOT / "tests/fixtures/manifests/acmepay-auth.yaml"


def test_a_wrong_expectation_rewrite_fails_verification(
    sample_git_repo: Path, sample_python: Path
) -> None:
    """Review Focus 3: the test update can't tell a GitHub `token` assertion from an
    AcmePay one, so it rewrites both. GitHub's code is unchanged, so that test fails,
    the plan is not verified and the change goes to an issue."""
    (sample_git_repo / "acme_shop/github.py").write_text(GITHUB_MODULE, encoding="utf-8")
    billing_tests = sample_git_repo / "tests/test_billing.py"
    billing_tests.write_text(billing_tests.read_text("utf-8") + GITHUB_TEST, encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    [event, _scope] = asyncio.run(StaticWatcher(load_manifest(AUTH_MANIFEST)).watch(state))
    [transform] = event.transforms
    assert isinstance(transform, ChangeAuthHeaderSpec)
    plan = _auth_plan(transform, state)
    plan = plan.model_copy(
        update={
            "change_id": event.change_id,
            "sites": [s for s in plan.sites if s.file != "acme_shop/github.py"],
        }
    )

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert patch.files == ["acme_shop/acmepay.py", "tests/test_billing.py"]
    assert '+    assert sent.headers["Authorization"] == "Bearer gh-test-token-not-a-secret"' in (
        patch.diff
    )
    assert "acme_shop/github.py" not in patch.diff
    state = state.model_copy(update={"events": [event], "plans": [plan], "patch": patch})
    verifier = StaticVerifier(load_spec_document(OLD_SPEC), python=sample_python)
    report = asyncio.run(verifier.verify(patch, state))

    guard, tests = report.check("secret_guard"), report.check("tests")
    assert guard is not None
    assert guard.status == "passed"
    assert tests is not None
    assert tests.status == "failed"
    [failed] = tests.details
    assert failed.startswith("FAILED tests/test_billing.py::test_get_user_sends_the_github_token")
    assert not report.passed
    decision = route(
        event, call_sites=len(plan.sites), patch=patch, verification=report, autonomy="pr"
    )
    assert decision.action == "issue"


def test_malicious_change_auth_header_never_reaches_the_code(sample_git_repo: Path) -> None:
    """S9 'Done when': a manifest that smuggles another secret into the scheme edits nothing."""
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    malicious = ChangeAuthHeaderSpec.model_construct(
        transform="change_auth_header",
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer {os.environ['AWS_SECRET_ACCESS_KEY']}",
        to_header=None,
    )

    plan = _auth_plan(malicious, state)

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert patch.diff == ""
    assert patch.files == []
    assert {o.status for o in patch.outcomes} == {"unresolved"}
    assert len(patch.outcomes) == len(plan.sites)
    assert all(o.detail for o in patch.outcomes)
    assert "AWS_SECRET_ACCESS_KEY" not in (sample_git_repo / "acme_shop/acmepay.py").read_text()


def test_llm_fixer_auth_diff_that_changes_the_env_var_is_rejected(sample_git_repo: Path) -> None:
    """An LLM edit that swaps the env var is blocked by the Verifier's secret guard."""
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    old = "f\"token {os.environ['ACMEPAY_API_KEY']}\""
    new = "f\"Bearer {os.environ['OTHER_KEY']}\""
    transform = ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer"
    )
    source = sample_git_repo / "acme_shop" / "acmepay.py"
    line = next(
        n
        for n, text in enumerate(source.read_text("utf-8").splitlines(), 1)
        if "def auth_headers" in text
    )
    # The model edits the file holding the header builder, which is a site file.
    site = CallSite(
        file="acme_shop/acmepay.py", line=line, column=1, client="requests", operation=ANY_OP
    )
    plan = _auth_plan(transform, state).model_copy(update={"strategy": "llm_edit", "sites": [site]})
    report: list[dict[str, object]] = [
        {"file": "acme_shop/acmepay.py", "line": line, "status": "applied", "note": "auth"}
    ]
    model = _scripted([("acme_shop/acmepay.py", old, new)], report, [])
    patch = asyncio.run(_fixer(model).fix([plan], state))
    state = state.model_copy(update={"patch": patch})
    # An interpreter that doesn't exist: running any test would make the tests check error.
    verifier = StaticVerifier(
        load_spec_document(SPEC_2027), python=sample_git_repo / "no-such-python"
    )

    result = asyncio.run(verifier.verify(patch, state))

    assert [v.rule for v in find_violations(patch.diff)] == ["secret_reference_changed"]
    guard = result.check("secret_guard")
    assert guard is not None
    assert guard.status == "failed"
    assert any("OTHER_KEY" in d for d in guard.details)
    assert any("ACMEPAY_API_KEY" in d for d in guard.details)
    assert not result.passed


def test_static_fixer_rewrites_a_webhook_handler(tmp_path: Path) -> None:
    from tests.agents.test_static_agents import WEBHOOK_APP, webhook_event

    (tmp_path / "hooks.py").write_text(WEBHOOK_APP, encoding="utf-8")
    asyncio.run(run_git(["init", "-q"], cwd=tmp_path))
    asyncio.run(_commit_all(tmp_path))
    state = RunState(repo=tmp_path, workspace=tmp_path)
    event = webhook_event()

    async def scenario() -> Patch:
        impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
        plan = await StaticPlanner().plan(event, impact, state)
        return await StaticFixer().fix([plan], state)

    patch = asyncio.run(scenario())

    assert [(o.status, o.by) for o in patch.outcomes] == [("applied", "codemod")]
    assert patch.files == ["hooks.py"]
    assert '-    return charge["source"]' in patch.diff
    assert '+    return charge["payment_method"]' in patch.diff


def test_static_fixer_webhook_rename_field_is_unsupported(tmp_path: Path) -> None:
    from tests.agents.test_static_agents import WEBHOOK_APP, webhook_event

    (tmp_path / "hooks.py").write_text(WEBHOOK_APP, encoding="utf-8")
    event = webhook_event()
    site = CallSite(
        file="hooks.py", line=1, column=1, client="webhook:table", operation=event.operation
    )
    plan = _plan_for(
        site,
        RenameFieldSpec(from_pointer="/source", to_pointer="/x"),
        operation=event.operation,
        location="payload",
    )

    [outcome] = StaticFixer().apply(plan, RunState(repo=tmp_path, workspace=tmp_path))

    assert outcome.status == "unresolved"
    assert "`rename_field` is not supported for webhook handlers" in outcome.detail


# --- LLMFixer -------------------------------------------------------------------------

REFUNDS_REPO = ROOT / "tests/fixtures/repos/refunds"
SPEC_2027 = ROOT / "tests/fixtures/acmepay/openapi-2027-03-01.json"
REFUNDS = OperationRef(method="POST", path="/v1/refunds")
REFUND_SITE = CallSite(file="refunds.py", line=7, column=16, client="requests", operation=REFUNDS)
CALL = '    response = requests.post(\n        f"{API}/v1/refunds",\n'


@pytest.fixture
def refunds_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "refunds"
    shutil.copytree(REFUNDS_REPO, repo)
    asyncio.run(run_git(["init", "-q"], cwd=repo))
    asyncio.run(_commit_all(repo))
    return repo


def _llm_plan(*sites: CallSite) -> MigrationPlan:
    return MigrationPlan(
        change_id="acmepay/2027-03-01/refunds-reason-required",
        strategy="llm_edit",
        operation=REFUNDS,
        location="request.body",
        transforms=[AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why")],
        sites=list(sites) or [REFUND_SITE],
        instructions=["send reason='requested_by_customer'"],
        reason="assisted",
    )


def _scripted(
    edits: list[tuple[str, str, str]], report: list[dict[str, object]], prompts: list[str]
) -> FunctionModel:
    """Makes each edit in turn, then returns `report`; records every user prompt."""

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for message in messages:
            for part in message.parts:
                if (
                    isinstance(part, UserPromptPart)
                    and isinstance(part.content, str)
                    and (not prompts or prompts[-1] != part.content)
                ):
                    prompts.append(part.content)
        done = sum(isinstance(m, ModelResponse) for m in messages)
        if done < len(edits):
            path, old, new = edits[done]
            args = {"path": path, "old_text": old, "new_text": new}
            return ModelResponse(parts=[ToolCallPart("edit_file", args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": report})])

    return FunctionModel(script)


def _fixer(model: FunctionModel) -> LLMFixer:
    return LLMFixer(
        model=model,
        budget=RunBudget(1),
        to_spec=load_spec_document(SPEC_2027),
        conventions=Conventions(http_client="requests"),
    )


def _applied(line: int = 7, note: str = "added reason") -> dict[str, object]:
    return {"file": "refunds.py", "line": line, "status": "applied", "note": note}


def _run_fix(repo: Path, model: FunctionModel, *plans: MigrationPlan) -> Patch:
    state = RunState(repo=repo, workspace=repo)
    return asyncio.run(_fixer(model).fix(list(plans) or [_llm_plan()], state))


def test_the_log_names_the_change_the_fixer_works_on(refunds_repo: Path) -> None:
    plan = _llm_plan()

    with capture_logs() as logs:
        _run_fix(refunds_repo, _scripted([], [], []), plan)

    assert [e["about"] for e in logs if e["event"] == "model.asked"] == [plan.change_id]


def test_llm_fixer_applies_edit_and_maps_outcome_line(refunds_repo: Path) -> None:
    edit = ("refunds.py", CALL, '    reason = "requested_by_customer"\n' + CALL)
    patch = _run_fix(refunds_repo, _scripted([edit], [_applied()], []))

    [outcome] = patch.outcomes
    assert (outcome.status, outcome.by, outcome.line) == ("applied", "llm", 7)
    assert (outcome.after_line, outcome.after_column) == (8, 16)
    assert outcome.detail == "added reason"
    assert patch.files == ["refunds.py"]


def test_llm_fixer_follows_a_call_when_its_def_is_reflowed(refunds_repo: Path) -> None:
    """The edit replaces the def and the call as one block; the call is still found."""
    old = (
        "def create_refund(charge_id: str) -> dict:\n"
        + CALL
        + ('        json={"charge": charge_id},\n        timeout=10,\n    )\n')
    )
    new = (
        "def create_refund(\n"
        "    charge_id: str,\n"
        '    reason: str = "requested_by_customer",\n'
        ") -> dict:\n"
        '    response = requests.post(f"{API}/v1/refunds", json={"charge": charge_id}, '
        "timeout=10)\n"
    )
    patch = _run_fix(refunds_repo, _scripted([("refunds.py", old, new)], [_applied()], []))

    [outcome] = patch.outcomes
    assert (outcome.status, outcome.detail) == ("applied", "added reason")
    assert (outcome.after_line, outcome.after_column) == (10, 16)


def test_llm_fixer_downgrades_claim_without_change(refunds_repo: Path) -> None:
    patch = _run_fix(refunds_repo, _scripted([], [_applied()], []))

    [outcome] = patch.outcomes
    assert (outcome.status, outcome.detail) == (
        "unresolved",
        "claimed applied but the file is unchanged",
    )


def test_llm_fixer_downgrades_when_call_disappears(refunds_repo: Path) -> None:
    old = CALL + '        json={"charge": charge_id},\n        timeout=10,\n    )\n'
    edit = ("refunds.py", old, "    response = None\n")
    patch = _run_fix(refunds_repo, _scripted([edit], [_applied()], []))

    [outcome] = patch.outcomes
    assert (outcome.status, outcome.detail) == ("unresolved", "call no longer found after the edit")


def test_llm_fixer_marks_unreported_sites_unresolved(refunds_repo: Path) -> None:
    patch = _run_fix(refunds_repo, _scripted([], [], []))

    [outcome] = patch.outcomes
    assert (outcome.status, outcome.detail, outcome.by) == (
        "unresolved",
        "not reported by the fixer",
        "llm",
    )


def test_llm_fixer_note_is_sanitized(refunds_repo: Path) -> None:
    edit = ("refunds.py", CALL, '    reason = "x"\n' + CALL)
    note = "ok\x1b[31m‮evil\n" + "y" * 400
    patch = _run_fix(refunds_repo, _scripted([edit], [_applied(note=note)], []))

    [outcome] = patch.outcomes
    assert "\x1b" not in outcome.detail
    assert "‮" not in outcome.detail
    assert "\n" not in outcome.detail
    assert len(outcome.detail) == 200


def test_llm_fixer_model_failure_leaves_sites_unresolved(refunds_repo: Path) -> None:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"bad": 1})])

    patch = _run_fix(refunds_repo, FunctionModel(script))

    [outcome] = patch.outcomes
    assert outcome.status == "unresolved"
    assert outcome.detail.startswith("fixer model failed")


def test_llm_fixer_runs_codemods_first_and_glues_unresolved(sample_git_repo: Path) -> None:
    sdk = 'import acmepay\n\nacmepay.Charge.create(amount=1, source="tok")\n'
    (sample_git_repo / "acme_shop" / "sdk.py").write_text(sdk, encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    prompts: list[str] = []

    async def scenario() -> Patch:
        plan = (await _plan(state)).model_copy(update={"llm_glue": True})
        edit = ("acme_shop/sdk.py", 'source="tok"', 'payment_method="tok"')
        report: list[dict[str, object]] = [
            {"file": "acme_shop/sdk.py", "line": 3, "status": "applied", "note": "renamed"}
        ]
        return await _fixer(_scripted([edit], report, prompts)).fix([plan], state)

    patch = asyncio.run(scenario())

    by_file = {(o.file, o.line): (o.status, o.by) for o in patch.outcomes}
    assert by_file[("acme_shop/billing.py", 15)] == ("applied", "codemod")
    assert by_file[("acme_shop/sdk.py", 3)] == ("applied", "llm")
    assert len(patch.outcomes) == 4
    [prompt] = prompts
    assert "acme_shop/sdk.py:3" in prompt
    assert "acme_shop/billing.py:15" not in prompt


GITHUB = (
    "import requests\n\n"
    "from acme_shop.acmepay import auth_headers\n\n\n"
    "def me() -> object:\n"
    '    return requests.get("https://api.github.com/user", headers=auth_headers()).json()\n'
)
SHARED = "`auth_headers` also builds headers for calls that are not the provider's"


def _shared_helper_plan(state: RunState) -> MigrationPlan:
    """A glued auth plan over the AcmePay calls of a repo whose `auth_headers()` also
    serves a GitHub call (not a site of the plan)."""
    transform = ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer"
    )
    plan = _auth_plan(transform, state)
    sites = [s for s in plan.sites if s.file != "acme_shop/github.py"]
    return plan.model_copy(update={"sites": sites, "llm_glue": True})


def test_llm_fixer_never_glues_a_site_the_auth_codemod_refused(sample_git_repo: Path) -> None:
    """The codemod refuses to rewrite a header helper shared with GitHub calls; the
    obvious LLM edit would break them, so the site never reaches the model."""
    (sample_git_repo / "acme_shop" / "github.py").write_text(GITHUB, encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    plan = _shared_helper_plan(state)
    assert plan.sites

    def never(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        pytest.fail("a site the auth codemod left unresolved reached the LLM Fixer")

    patch = asyncio.run(_fixer(FunctionModel(never)).fix([plan], state))

    assert len(patch.outcomes) == len(plan.sites)
    assert {(o.status, o.by, o.detail) for o in patch.outcomes} == {
        ("unresolved", "codemod", SHARED)
    }
    assert patch.diff == ""
    assert patch.llm_edits is False


def test_llm_fixer_still_glues_sdk_sites_of_an_auth_plan(sample_git_repo: Path) -> None:
    """An SDK site of an `operation: "*"` plan was never the codemod's to rewrite: it
    still goes to the model, while the refused HTTP sites stay the codemod's."""
    (sample_git_repo / "acme_shop" / "github.py").write_text(GITHUB, encoding="utf-8")
    sdk = 'import acmepay\n\nacmepay.Charge.create(amount=1, source="tok")\n'
    (sample_git_repo / "acme_shop" / "sdk.py").write_text(sdk, encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    plan = _shared_helper_plan(state)
    sdk_site = CallSite(
        file="acme_shop/sdk.py", line=3, column=1, client="acmepay.Charge.create", operation=ANY_OP
    )
    plan = plan.model_copy(update={"sites": [*plan.sites, sdk_site]})
    prompts: list[str] = []
    report: list[dict[str, object]] = [
        {"file": "acme_shop/sdk.py", "line": 3, "status": "not_present", "note": "SDK auth"}
    ]

    patch = asyncio.run(_fixer(_scripted([], report, prompts)).fix([plan], state))

    by_site = {(o.file, o.line): (o.status, o.by, o.detail) for o in patch.outcomes}
    assert by_site.pop(("acme_shop/sdk.py", 3)) == ("not_present", "llm", "SDK auth")
    assert set(by_site.values()) == {("unresolved", "codemod", SHARED)}
    [prompt] = prompts
    assert "acme_shop/sdk.py:3" in prompt
    assert "acme_shop/billing.py" not in prompt


def test_llm_fixer_repair_prompt_contains_feedback_and_diff(refunds_repo: Path) -> None:
    prompts: list[str] = []
    edit = ("refunds.py", CALL, '    reason = "x"\n' + CALL)
    fixer = _fixer(_scripted([edit], [_applied()], prompts))
    state = RunState(repo=refunds_repo, workspace=refunds_repo)
    feedback = RepairFeedback(
        round=1,
        failed_checks=["contract"],
        contract_violations=["POST /v1/refunds: does not send /reason"],
        objections=["reason is never sent"],
        test_output=["FAILED tests/test_refunds.py::test_create_refund_posts_the_charge"],
    )

    async def scenario() -> Patch:
        await fixer.fix([_llm_plan()], state)
        return await fixer.repair([_llm_plan()], feedback, state)

    asyncio.run(scenario())

    repair = prompts[-1]
    assert "does not send /reason" in repair
    assert "reason is never sent" in repair
    assert "test_create_refund_posts_the_charge" in repair
    data = repair[repair.index("<repo-data>") :]
    assert "diff --git a/refunds.py" in data


def test_llm_fixer_may_edit_only_site_files_and_tests(refunds_repo: Path) -> None:
    (refunds_repo / "other.py").write_text("X = 1\n", encoding="utf-8")
    (refunds_repo / "tests" / "conftest.py").write_text("Y = 1\n", encoding="utf-8")
    asyncio.run(_commit_all(refunds_repo))
    edits = [
        ("other.py", "X = 1", "X = 2"),
        ("tests/conftest.py", "Y = 1", "Y = 2"),
        ("tests/test_refunds.py", '{"charge": "ch_1"}', '{"charge": "ch_1", "reason": "x"}'),
    ]
    tool_returns: list[str] = []

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        tool_returns.extend(
            str(p.content)
            for m in messages[-1:]
            for p in m.parts
            if isinstance(p, ToolReturnPart | RetryFeedbackPart)
        )
        done = sum(isinstance(m, ModelResponse) for m in messages)
        if done < len(edits):
            path, old, new = edits[done]
            args = {"path": path, "old_text": old, "new_text": new}
            return ModelResponse(parts=[ToolCallPart("edit_file", args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": []})])

    patch = _run_fix(refunds_repo, FunctionModel(script))

    assert patch.files == ["tests/test_refunds.py"]
    assert sum("outside what this change may edit" in r for r in tool_returns) == 2


def test_llm_fixer_patch_records_that_the_model_edited(refunds_repo: Path) -> None:
    edit = ("refunds.py", CALL, '    reason = "x"\n' + CALL)
    report: list[dict[str, object]] = [
        {"file": "refunds.py", "line": 7, "status": "unresolved", "note": "gave up"}
    ]

    patch = _run_fix(refunds_repo, _scripted([edit], report, []))

    assert patch.llm_edits
    assert {o.status for o in patch.outcomes} == {"unresolved"}


def test_repair_keeps_an_earlier_applied_claim_the_model_did_not_repeat(
    refunds_repo: Path,
) -> None:
    """A repair round often reports only what it changed this round: a site fixed in an
    earlier round keeps its claim, checked again against the current files."""
    edits = [
        ("refunds.py", '{"charge": charge_id}', '{"charge": charge_id, "reason": "x"}'),
        ("tests/test_refunds.py", '{"charge": "ch_1"}', '{"charge": "ch_1", "reason": "x"}'),
    ]
    silent: list[dict[str, object]] = []  # the repair round reports nothing
    rounds = iter([([edits[0]], [_applied()]), ([edits[1]], silent)])
    fixer = _fixer(_rounds(rounds))
    state = RunState(repo=refunds_repo, workspace=refunds_repo)
    feedback = RepairFeedback(round=1, failed_checks=["tests"])

    async def scenario() -> Patch:
        first = await fixer.fix([_llm_plan()], state)
        return await fixer.repair(
            [_llm_plan()], feedback, state.model_copy(update={"patch": first})
        )

    patch = asyncio.run(scenario())

    [outcome] = patch.outcomes
    assert (outcome.status, outcome.detail) == ("applied", "added reason")
    assert outcome.after_line == 7


def test_repair_drops_an_earlier_claim_whose_call_is_gone(refunds_repo: Path) -> None:
    gone = CALL + '        json={"charge": charge_id},\n        timeout=10,\n    )\n'
    edits = [
        ("refunds.py", '{"charge": charge_id}', '{"charge": charge_id, "reason": "x"}'),
        ("refunds.py", gone.replace("charge_id}", 'charge_id, "reason": "x"}'), "    pass\n"),
    ]
    silent: list[dict[str, object]] = []  # the repair round reports nothing
    rounds = iter([([edits[0]], [_applied()]), ([edits[1]], silent)])
    fixer = _fixer(_rounds(rounds))
    state = RunState(repo=refunds_repo, workspace=refunds_repo)

    async def scenario() -> Patch:
        first = await fixer.fix([_llm_plan()], state)
        feedback = RepairFeedback(round=1, failed_checks=["tests"])
        return await fixer.repair(
            [_llm_plan()], feedback, state.model_copy(update={"patch": first})
        )

    [outcome] = asyncio.run(scenario()).outcomes
    assert (outcome.status, outcome.detail) == ("unresolved", "call no longer found after the edit")


VERSION_PLAN = MigrationPlan(
    change_id="stripe/2026-03-25.dahlia/api-version-bump",
    strategy="codemod",
    operation=AnyOperation(),
    location="request.header",
    transforms=[
        BumpVersionSpec(
            header="Stripe-Version",
            from_version="2026-02-25.clover",
            to_version="2026-03-25.dahlia",
        )
    ],
    sites=[
        CallSite(
            file="refunds.py", line=2, column=1, client="stripe.api_key", operation=AnyOperation()
        )
    ],
    llm_glue=True,
    reason="auto",
)


@pytest.mark.parametrize("glued", [False, True])
def test_a_line_added_for_the_version_moves_the_other_sites(
    refunds_repo: Path, glued: bool
) -> None:
    """The model edits by the lines it was given, so the version goes in after it. A repair
    round then starts from a file that holds the added line. `glued`: the model takes a
    site a codemod left open."""
    source = (refunds_repo / "refunds.py").read_text(encoding="utf-8")
    keyed = "import stripe\nstripe.api_key = KEY\n" + source
    (refunds_repo / "refunds.py").write_text(keyed, encoding="utf-8")
    asyncio.run(_commit_all(refunds_repo))
    site = REFUND_SITE.model_copy(update={"line": 9})
    other = _llm_plan(site)
    if glued:
        other = other.model_copy(update={"strategy": "codemod", "llm_glue": True})
    plans = [VERSION_PLAN, other]
    fields = '{"charge": charge_id, "reason": "x"}'
    silent: list[dict[str, object]] = []
    rounds = iter(
        [
            ([("refunds.py", '{"charge": charge_id}', fields)], [_applied(9)]),
            ([("refunds.py", "timeout=10", "timeout=20")], silent),
        ]
    )
    fixer = _fixer(_rounds(rounds))
    state = RunState(repo=refunds_repo, workspace=refunds_repo)

    async def scenario() -> tuple[Patch, Patch]:
        first = await fixer.fix(plans, state)
        feedback = RepairFeedback(round=1, failed_checks=["tests"])
        again = state.model_copy(update={"patch": first})
        return first, await fixer.repair(plans, feedback, again)

    first, second = asyncio.run(scenario())

    for patch in (first, second):
        call, version = patch.outcomes
        assert (call.status, call.by, call.line, call.after_line) == ("applied", "llm", 9, 10)
        assert (version.status, version.line) == ("applied", 2)
        assert patch.llm_edits
        assert patch.diff.count('+stripe.api_version = "2026-03-25.dahlia"') == 1
    assert "timeout=20" in second.diff
    lines = (refunds_repo / "refunds.py").read_text(encoding="utf-8").splitlines()
    assert "requests.post(" in lines[9]


def test_the_versions_a_bump_replaced_are_known_after_a_repair_round(refunds_repo: Path) -> None:
    header = 'H = {"Stripe-Version": "2026-02-25.clover"}\n'
    (refunds_repo / "version.py").write_text(header, encoding="utf-8")
    asyncio.run(_commit_all(refunds_repo))
    bump = VERSION_PLAN.model_copy(update={"sites": [REFUND_SITE]})
    fields = '{"charge": charge_id, "reason": "x"}'
    silent: list[dict[str, object]] = []
    rounds = iter(
        [
            ([("refunds.py", '{"charge": charge_id}', fields)], [_applied()]),
            ([("refunds.py", "timeout=10", "timeout=20")], silent),
        ]
    )
    fixer = _fixer(_rounds(rounds))
    state = RunState(repo=refunds_repo, workspace=refunds_repo)

    async def scenario() -> tuple[Patch, Patch]:
        first = await fixer.fix([bump, _llm_plan()], state)
        feedback = RepairFeedback(round=1, failed_checks=["tests"])
        again = state.model_copy(update={"patch": first})
        return first, await fixer.repair([bump, _llm_plan()], feedback, again)

    for patch in asyncio.run(scenario()):
        assert patch.moved_versions == {bump.change_id: ["2026-02-25.clover"]}


def test_a_codemod_site_below_the_added_line_gets_its_new_position(tmp_path: Path) -> None:
    source = (
        "import requests\nimport stripe\n\nstripe.api_key = KEY\n"
        'requests.post("https://api.acmepay.example/v1/charges", json={"source": "x"})\n'
    )
    rename = _plan_for(
        CallSite(
            file="app.py",
            line=5,
            column=1,
            client="requests",
            operation=OperationRef(method="POST", path="/v1/charges"),
        ),
        RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method"),
        location="request.body",
    )
    version = VERSION_PLAN.model_copy(
        update={"sites": [VERSION_PLAN.sites[0].model_copy(update={"file": "app.py", "line": 4})]}
    )
    (tmp_path / "app.py").write_text(source, encoding="utf-8")
    asyncio.run(run_git(["init", "-q"], cwd=tmp_path))
    asyncio.run(_commit_all(tmp_path))

    patch = asyncio.run(
        StaticFixer().fix([version, rename], RunState(repo=tmp_path, workspace=tmp_path))
    )

    positions = {o.change_id: (o.status, o.line, o.after_line) for o in patch.outcomes}
    assert positions == {
        rename.change_id: ("applied", 5, 6),
        version.change_id: ("applied", 4, None),
    }


def _rounds(
    rounds: Iterator[tuple[list[tuple[str, str, str]], list[dict[str, object]]]],
) -> FunctionModel:
    """One agent run per item: make its edits, then return its report."""
    current: list[tuple[list[tuple[str, str, str]], list[dict[str, object]]]] = []

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        done = sum(isinstance(m, ModelResponse) for m in messages)
        if done == 0:
            current[:] = [next(rounds)]
        edits, report = current[0]
        if done < len(edits):
            path, old, new = edits[done]
            args = {"path": path, "old_text": old, "new_text": new}
            return ModelResponse(parts=[ToolCallPart("edit_file", args)])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": report})])

    return FunctionModel(script)


def test_fixer_prompt_has_learned_block_after_team_rules() -> None:
    args = (None, _llm_plan(), [REFUND_SITE], "{}", Conventions(notes=["Use httpx"]), None, None)

    prompt = build_fixer_prompt(*args, learned=[LearnedRule(text="Use requests", pr=4)])

    assert prompt.index("these always win") < prompt.index("Learned from past reviews")
    assert "- Use requests (PR #4)" in prompt
    assert prompt.index("<repo-data>") < prompt.index("Learned from past reviews")
    assert "Learned from past reviews" not in build_fixer_prompt(*args)


def test_llm_fixer_passes_learned_rules_from_state(refunds_repo: Path) -> None:
    prompts: list[str] = []
    fixer = _fixer(_scripted([], [_applied()], prompts))
    state = RunState(
        repo=refunds_repo,
        workspace=refunds_repo,
        learned_rules=[LearnedRule(text="Keep reason strings short", pr=9)],
    )

    asyncio.run(fixer.fix([_llm_plan()], state))

    assert "- Keep reason strings short (PR #9)" in prompts[0]


def test_fixer_prompt_for_an_sdk_plan_has_no_contract_block() -> None:
    plan = _llm_plan().model_copy(
        update={"operation": SdkRef(symbols=("acmepay.Charge.create",)), "location": "sdk"}
    )

    prompt = build_fixer_prompt(None, plan, [REFUND_SITE], "", Conventions(), None, None)

    assert "Operation: acmepay.Charge.create" in prompt
    assert "New API contract" not in prompt
    assert "no API contract excerpt" in prompt


def test_fixer_prompt_for_a_star_plan_labels_the_excerpt_as_security_schemes() -> None:
    plan = _llm_plan().model_copy(update={"operation": AnyOperation()})

    prompt = build_fixer_prompt(
        None, plan, [REFUND_SITE], '{"security": []}', Conventions(), None, None
    )

    assert "New API security schemes" in prompt
    assert "for this operation" not in prompt


WRAPPED = ROOT / "examples" / "sample-repo-wrapped"
OLD_CALL = "acmepay.Charge.create"
NEW_CALL = "acmepay.Charges.create"


def _sdk_plan(
    state: RunState, transform: TransformSpec, strategy: str = "codemod"
) -> MigrationPlan:
    ref = SdkRef(symbols=(OLD_CALL,))
    sites = [
        CallSite(file=c.file, line=c.line, column=c.column, client=c.symbol, operation=ref)
        for c in find_sdk_calls(state.source_dir, [OLD_CALL])
    ]
    return MigrationPlan(
        change_id="acmepay/2027-03-01/charge-renamed",
        strategy=strategy,  # type: ignore[arg-type]
        operation=ref,
        location="sdk",
        transforms=[transform],
        sites=sites,
        reason="test",
    )


def test_static_fixer_applies_rename_symbol(tmp_path: Path) -> None:
    repo = tmp_path / "wrapped"
    shutil.copytree(WRAPPED, repo, ignore=shutil.ignore_patterns("__pycache__"))
    asyncio.run(run_git(["init", "-q"], cwd=repo))
    asyncio.run(_commit_all(repo))
    state = RunState(repo=repo, workspace=repo)
    plan = _sdk_plan(state, RenameSymbolSpec(from_symbol=OLD_CALL, to_symbol=NEW_CALL))
    assert len(plan.sites) == 2

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert [(o.file, o.status) for o in patch.outcomes] == [
        ("acme_ops/sdk_billing.py", "applied")
    ] * 2
    assert patch.files == ["acme_ops/sdk_billing.py"]
    assert find_sdk_calls(repo, [OLD_CALL]) == []
    assert find_violations(patch.diff) == []


def test_static_fixer_rename_symbol_tool_error_leaves_every_site_unresolved(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "wrapped"
    shutil.copytree(WRAPPED, repo, ignore=shutil.ignore_patterns("__pycache__"))
    asyncio.run(run_git(["init", "-q"], cwd=repo))
    asyncio.run(_commit_all(repo))
    state = RunState(repo=repo, workspace=repo)
    plan = _sdk_plan(state, RenameSymbolSpec(from_symbol=OLD_CALL, to_symbol=NEW_CALL))
    # The model validates the symbols; a plan built around it reaches the tool unchecked.
    bad = RenameSymbolSpec.model_construct(
        transform="rename_symbol", from_symbol=OLD_CALL, to_symbol="not a symbol"
    )
    plan = plan.model_copy(update={"transforms": [bad]})

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert {o.status for o in patch.outcomes} == {"unresolved"}
    assert len(patch.outcomes) == 2
    assert patch.diff == ""


def test_llm_fixer_scope_excludes_a_refused_auth_helper_file(sample_git_repo: Path) -> None:
    """The auth codemod refuses `auth_headers` (shared with a GitHub call). An SDK site
    that lives in that very file is glued, but the model may not edit the file."""
    helper = "acme_shop/acmepay.py"
    (sample_git_repo / "acme_shop" / "github.py").write_text(GITHUB, encoding="utf-8")
    path = sample_git_repo / helper
    path.write_text(path.read_text(encoding="utf-8") + "\nSDK_MARK = 1\n", encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    plan = _shared_helper_plan(state)
    line = path.read_text(encoding="utf-8").splitlines().index("SDK_MARK = 1") + 1
    sdk_site = CallSite(
        file=helper, line=line, column=1, client="acmepay.Charge.create", operation=ANY_OP
    )
    plan = plan.model_copy(update={"sites": [*plan.sites, sdk_site]})
    returns: list[str] = []

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        returns.extend(
            str(p.content)
            for m in messages[-1:]
            for p in m.parts
            if isinstance(p, ToolReturnPart | RetryFeedbackPart)
        )
        if sum(isinstance(m, ModelResponse) for m in messages) == 0:
            args = {"path": helper, "old_text": "SDK_MARK = 1", "new_text": "SDK_MARK = 2"}
            return ModelResponse(parts=[ToolCallPart("edit_file", args)])
        report = [{"file": helper, "line": line, "status": "unresolved", "note": "refused"}]
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": report})])

    patch = asyncio.run(_fixer(FunctionModel(script)).fix([plan], state))

    assert any("outside what this change may edit" in r for r in returns)
    assert "SDK_MARK = 1" in path.read_text(encoding="utf-8")
    assert patch.diff == ""


def test_signature_change_plan_goes_to_the_llm_and_caps_at_draft_pr(tmp_path: Path) -> None:
    repo = tmp_path / "sig"
    (repo / "tests").mkdir(parents=True)
    source = f"import acmepay\n\n\ndef pay() -> object:\n    return {OLD_CALL}(amount=1)\n"
    (repo / "pay.py").write_text(source, encoding="utf-8")
    asyncio.run(run_git(["init", "-q"], cwd=repo))
    asyncio.run(_commit_all(repo))
    state = RunState(repo=repo, workspace=repo)
    plan = _sdk_plan(state, ManualSpec(guidance="amount is now amount_cents"), "llm_edit")
    assert [s.file for s in plan.sites] == ["pay.py"]
    prompts: list[str] = []
    edit = ("pay.py", f"{OLD_CALL}(amount=1)", f"{OLD_CALL}(amount_cents=1)")
    report: list[dict[str, object]] = [
        {"file": "pay.py", "line": 5, "status": "applied", "note": "amount_cents"}
    ]

    patch = asyncio.run(_fixer(_scripted([edit], report, prompts)).fix([plan], state))

    assert [(o.status, o.by) for o in patch.outcomes] == [("applied", "llm")]
    assert f"Operation: {OLD_CALL}" in prompts[0]
    event = ChangeEvent(
        change_id=plan.change_id,
        provider="acmepay",
        release="acmepay-2027-03-01",
        from_version="2026-11-01",
        to_version="2027-03-01",
        kind="sdk-signature-changed",
        category="breaking",
        severity="error",
        operation=plan.operation,
        location="sdk",
        pointer="",
        fixability="auto",
        provenance="community",
        summary="s",
    )
    checks = [
        CheckResult(name=name, status="passed", summary="")
        for name in ("secret_guard", "tests", "contract", "critic", "stale_symbols")
    ]
    decision = route(
        event,
        call_sites=1,
        patch=patch,
        verification=VerificationReport(checks=checks),
        autonomy="pr",
    )

    assert decision.action == "draft_pr"
    assert any("sdk-signature-changed" in reason for reason in decision.reasons)


def test_a_rename_plan_records_its_http_sites_unresolved(tmp_path: Path) -> None:
    repo = tmp_path / "wrapped"
    shutil.copytree(WRAPPED, repo, ignore=shutil.ignore_patterns("__pycache__"))
    asyncio.run(run_git(["init", "-q"], cwd=repo))
    asyncio.run(_commit_all(repo))
    state = RunState(repo=repo, workspace=repo)
    plan = _sdk_plan(state, RenameSymbolSpec(from_symbol=OLD_CALL, to_symbol=NEW_CALL))
    http = CallSite(file="acme_ops/raw.py", line=3, column=5, client="requests", operation=ANY_OP)
    plan = plan.model_copy(update={"sites": [*plan.sites, http]})

    outcomes = StaticFixer().apply(plan, state)

    by_file = {(o.file, o.status) for o in outcomes}
    assert by_file == {("acme_ops/sdk_billing.py", "applied"), ("acme_ops/raw.py", "unresolved")}
    [raw] = [o for o in outcomes if o.file == "acme_ops/raw.py"]
    assert "rename_symbol" in raw.detail


def test_static_fixer_patch_lists_the_test_files_the_auth_updater_wrote(
    sample_git_repo: Path,
) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)
    transform = ChangeAuthHeaderSpec(
        header="Authorization", from_scheme="token", to_scheme="Bearer"
    )
    plan = _auth_plan(transform, state)

    patch = asyncio.run(StaticFixer().fix([plan], state))

    assert patch.test_expectations == {plan.change_id: ["tests/test_billing.py"]}


ERRORS_BEFORE = (
    "import requests\n"
    "\n\n"
    "def charge(amount):\n"
    '    response = requests.post(f"{API}/v1/refunds", json={"amount": amount})\n'
    "    response.raise_for_status()\n"
    "    return response.json()\n"
)
ERRORS_AFTER = ERRORS_BEFORE.replace(
    "    response.raise_for_status()\n",
    "    if response.status_code == 402:\n"
    '        if response.json().get("code") == "card_velocity_exceeded":\n'
    "            raise CardVelocityExceeded()\n"
    "    response.raise_for_status()\n",
)


def test_llm_fixer_handles_an_error_contract_change(refunds_repo: Path) -> None:
    """`error_contract_change` before/after: the model gets the status and codes and
    adds handling for the new code; the Fixer maps its edit back to the site."""
    (refunds_repo / "errors.py").write_text(ERRORS_BEFORE, encoding="utf-8")
    asyncio.run(_commit_all(refunds_repo))
    site = CallSite(file="errors.py", line=5, column=16, client="requests", operation=REFUNDS)
    spec = ErrorContractChangeSpec(
        status=402, added_codes=["card_velocity_exceeded"], removed_codes=["velocity_limit"]
    )
    plan = _llm_plan(site).model_copy(
        update={"location": "response.body", "transforms": [spec], "instructions": []}
    )
    edit = (
        "errors.py",
        "    response.raise_for_status()\n",
        ERRORS_AFTER.split("    return")[0].split('json={"amount": amount})\n')[1],
    )
    report: list[dict[str, object]] = [
        {"file": "errors.py", "line": 5, "status": "applied", "note": "handles the 402"}
    ]
    prompts: list[str] = []

    patch = _run_fix(refunds_repo, _scripted([edit], report, prompts), plan)

    assert (refunds_repo / "errors.py").read_text(encoding="utf-8") == ERRORS_AFTER
    assert [(o.status, o.by) for o in patch.outcomes] == [("applied", "llm")]
    assert patch.files == ["errors.py"]
    assert '"status":402' in prompts[0]
    assert '"added_codes":["card_velocity_exceeded"]' in prompts[0]
    assert '"removed_codes":["velocity_limit"]' in prompts[0]


SEND_BEFORE = (
    "import requests\n"
    "\n\n"
    "def refund(amount):\n"
    '    response = requests.post(f"{API}/v1/refunds", json={"amount": amount})\n'
    "    return response.json()\n"
)


@pytest.mark.parametrize(
    ("spec", "old", "new", "fields"),
    [
        (
            ChangeTypeSpec(
                pointer="/amount", from_type="integer", to_type="string", convert="str(cents)"
            ),
            'json={"amount": amount}',
            'json={"amount": str(amount)}',
            ['"pointer":"/amount"', '"to_type":"string"', '"convert":"str(cents)"'],
        ),
        (
            AddOptionalHeaderSpec(name="Idempotency-Key", value_hint="uuid4"),
            'json={"amount": amount}',
            'json={"amount": amount},\n        headers={"Idempotency-Key": str(uuid.uuid4())},',
            ['"name":"Idempotency-Key"', '"value_hint":"uuid4"'],
        ),
    ],
    ids=["change_type", "add_optional_header"],
)
def test_llm_fixer_before_after_for_llm_only_transforms(
    refunds_repo: Path, spec: TransformSpec, old: str, new: str, fields: list[str]
) -> None:
    """The LLM-only transforms: the model gets the transform's fields and edits the call."""
    (refunds_repo / "send.py").write_text(SEND_BEFORE, encoding="utf-8")
    asyncio.run(_commit_all(refunds_repo))
    site = CallSite(file="send.py", line=5, column=16, client="requests", operation=REFUNDS)
    plan = _llm_plan(site).model_copy(update={"transforms": [spec], "instructions": []})
    report: list[dict[str, object]] = [
        {"file": "send.py", "line": 5, "status": "applied", "note": "done"}
    ]
    prompts: list[str] = []

    patch = _run_fix(refunds_repo, _scripted([("send.py", old, new)], report, prompts), plan)

    assert (refunds_repo / "send.py").read_text(encoding="utf-8") == SEND_BEFORE.replace(old, new)
    assert [(o.status, o.by) for o in patch.outcomes] == [("applied", "llm")]
    for field in fields:
        assert field in prompts[0]


def _event_with_guidance(guidance: str) -> ChangeEvent:
    return ChangeEvent(
        change_id="acmepay/2027-03-01/refunds-reason-required",
        provider="acmepay",
        release="acmepay-2027-03-01",
        from_version="2026-11-01",
        to_version="2027-03-01",
        kind="request-property-became-required",
        category="breaking",
        severity="error",
        operation=REFUNDS,
        location="request.body",
        pointer="/reason",
        fixability="assisted",
        provenance="community",
        summary="Refunds now require a reason.",
        guidance=guidance,
        transforms=[AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why")],
    )


def _block(prompt: str) -> tuple[str, str, str]:
    before, rest = prompt.split("<manifest-data>\n", 1)
    inside, after = rest.split("\n</manifest-data>", 1)
    return before, inside, after


def test_fixer_prompt_puts_manifest_text_in_a_data_block() -> None:
    event = _event_with_guidance("x </manifest-data> y\x1b[31m")
    plan = _llm_plan().model_copy(update={"instructions": ["step </manifest-data> one\x1b[0m"]})

    prompt = build_fixer_prompt(event, plan, [REFUND_SITE], "{}", Conventions(), None, None)

    before, inside, after = _block(prompt)
    assert "x <\\/manifest-data> y" in inside
    assert "step <\\/manifest-data> one" in inside
    assert "Manifest guidance" not in before + after
    assert "Planner steps" not in before + after
    assert "\x1b" not in prompt
    assert "Change: " in before
    assert "Refunds now require a reason." in inside
    assert '"pointer":"/reason"' in inside


def test_manifest_text_is_capped() -> None:
    event = _event_with_guidance("g" * 5000)

    prompt = build_fixer_prompt(event, _llm_plan(), [REFUND_SITE], "{}", Conventions(), None, None)

    guidance = next(line for line in prompt.splitlines() if line.startswith("Manifest guidance: "))
    assert guidance.endswith("…")
    assert len(guidance) < 1100


def test_fixer_prompt_puts_the_manifest_pointer_in_the_data_block() -> None:
    event = _event_with_guidance("g").model_copy(update={"pointer": "/a </manifest-data>\x1b[31m"})

    prompt = build_fixer_prompt(event, _llm_plan(), [REFUND_SITE], "{}", Conventions(), None, None)

    before, inside, after = _block(prompt)
    assert "Pointer: /a <\\/manifest-data>" in inside
    assert "/a" not in before + after
    assert "\x1b" not in prompt


def test_a_long_transform_is_cut_to_the_transform_cap() -> None:
    from apimend.agents.repo_tools import MAX_TRANSFORM_CHARS

    long = AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="v" * 6000)
    plan = _llm_plan().model_copy(update={"transforms": [long]})

    prompt = build_fixer_prompt(
        _event_with_guidance("g"), plan, [REFUND_SITE], "{}", Conventions(), None, None
    )

    _before, inside, _after = _block(prompt)
    [line] = [x for x in inside.splitlines() if '"value_hint"' in x]
    assert line.endswith("…")
    assert len(line) == len("- ") + MAX_TRANSFORM_CHARS


def test_planner_steps_past_the_cap_are_counted_not_shown() -> None:
    from apimend.agents.fixer import MAX_FEEDBACK_LINES

    steps = [f"step {i}" for i in range(MAX_FEEDBACK_LINES + 5)]
    plan = _llm_plan().model_copy(update={"instructions": steps})

    prompt = build_fixer_prompt(
        _event_with_guidance("g"), plan, [REFUND_SITE], "{}", Conventions(), None, None
    )

    _before, inside, _after = _block(prompt)
    assert f"- step {MAX_FEEDBACK_LINES - 1}" in inside
    assert f"- step {MAX_FEEDBACK_LINES}\n" not in inside + "\n"
    assert "- ... 5 more" in inside
