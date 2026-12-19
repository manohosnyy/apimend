"""The deterministic Verifier on the sample repo: secret guard, tests, contract."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.fixer import StaticFixer
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import (
    StaticVerifier,
    renamed_symbols,
    required_operations,
    transform_violations,
)
from apimend.agents.watcher import StaticWatcher
from apimend.config import RepoTests
from apimend.models import (
    AddOptionalHeaderSpec,
    AddRequiredFieldSpec,
    AnyOperation,
    CallSite,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    ChangeTypeSpec,
    ErrorContractChangeSpec,
    MigrationPlan,
    MoveFieldSpec,
    OperationRef,
    Patch,
    RemoveFieldSpec,
    RenameFieldSpec,
    RenameSymbolSpec,
    ReplaceOperationSpec,
    RunState,
    SdkRef,
    SiteOutcome,
    TransformSpec,
    VerificationReport,
    WebhookRef,
)
from apimend.registry.loader import load_manifest
from apimend.tools.contract_check import RecordedRequest
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import changed_files, diff, run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"


def _new_spec() -> dict[str, Any]:
    return load_spec_document(NEW_SPEC)


def _spec_with_its_own_version() -> dict[str, Any]:
    """Like GitHub's OpenAPI file, whose `info.version` (1.1.4) is not the API version."""
    spec = _new_spec()
    spec["info"]["version"] = "1.1.4"
    return spec


async def _fixed_state(repo: Path, *, to_pointer: str = "/payment_method") -> RunState:
    state = RunState(repo=repo, workspace=repo)
    [event, _webhook] = await StaticWatcher(load_manifest(MANIFEST)).watch(state)
    impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
    plan = await StaticPlanner().plan(event, impact, state)
    rename = RenameFieldSpec(from_pointer="/source", to_pointer=to_pointer)
    plan = plan.model_copy(update={"transforms": [rename]})
    patch = await StaticFixer().fix([plan], state)
    return state.model_copy(update={"events": [event], "plans": [plan], "patch": patch})


def _verify(state: RunState, python: Path) -> VerificationReport:
    assert state.patch is not None
    verifier = StaticVerifier(_new_spec(), python=python)
    return asyncio.run(verifier.verify(state.patch, state))


def _status(report: VerificationReport, name: str) -> str:
    check = report.check(name)  # type: ignore[arg-type]
    assert check is not None, name
    return check.status


def test_verifier_passes_the_correct_fix(sample_git_repo: Path, sample_python: Path) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))

    report = _verify(state, sample_python)

    assert [(c.name, c.status) for c in report.checks] == [
        ("secret_guard", "passed"),
        ("tests", "passed"),
        ("contract", "passed"),
        ("lint", "skipped"),
        ("types", "skipped"),
    ]
    assert report.passed
    assert report.requests_checked >= 8
    assert report.contract_violations == []


def test_wrong_rename_passes_mocked_tests_but_fails_contract(
    sample_git_repo: Path, sample_python: Path
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo, to_pointer="/payment_methods"))

    report = _verify(state, sample_python)

    assert _status(report, "tests") == "passed"
    assert _status(report, "contract") == "failed"
    assert any("'payment_methods' was unexpected" in v.message for v in report.contract_violations)
    assert not report.passed


def test_unfixed_repo_fails_contract(sample_git_repo: Path, sample_python: Path) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))
    asyncio.run(_reset(sample_git_repo))
    state = state.model_copy(update={"patch": Patch(diff="", files=[], outcomes=[])})

    report = _verify(state, sample_python)

    assert _status(report, "contract") == "failed"
    assert any("'source' was unexpected" in v.message for v in report.contract_violations)


async def _reset(repo: Path) -> None:
    from apimend.tools.sandbox import run_git

    await run_git(["checkout", "--", "."], cwd=repo)


def test_secret_guard_blocks_api_key_reference_change(sample_git_repo: Path) -> None:
    acmepay = sample_git_repo / "acme_shop" / "acmepay.py"
    acmepay.write_text(
        acmepay.read_text().replace("ACMEPAY_API_KEY", "ACMEPAY_SECRET"), encoding="utf-8"
    )

    async def scenario() -> Patch:
        return Patch(
            diff=await diff(sample_git_repo),
            files=await changed_files(sample_git_repo),
            outcomes=[],
        )

    patch = asyncio.run(scenario())
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo, patch=patch)
    # An interpreter that doesn't exist: running any test would make the tests check error.
    verifier = StaticVerifier(_new_spec(), python=sample_git_repo / "no-such-python")

    report = asyncio.run(verifier.verify(patch, state))

    guard = report.check("secret_guard")
    assert guard is not None
    assert guard.status == "failed"
    assert any("ACMEPAY_API_KEY" in d for d in guard.details)
    for name in ("tests", "contract", "lint", "types"):
        check = report.check(name)  # type: ignore[arg-type]
        assert check is not None
        assert (check.status, check.summary) == ("skipped", "blocked by secret guard")
    assert not report.passed


def test_contract_fails_when_no_test_reaches_the_changed_operation(
    sample_git_repo: Path, sample_python: Path
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))
    (sample_git_repo / "tests" / "test_billing.py").unlink()
    (sample_git_repo / "tests" / "test_checkout.py").unlink()

    report = _verify(state, sample_python)

    contract = report.check("contract")
    assert contract is not None
    assert contract.status == "failed"
    assert any(
        "no test request reached POST /v1/charges" in line
        for line in [contract.summary, *contract.details]
    )


def test_contract_fails_when_a_request_still_sends_the_old_field_under_a_lenient_spec(
    sample_git_repo: Path, sample_python: Path
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))
    asyncio.run(run_git(["checkout", "--", "acme_shop/checkout.py"], cwd=sample_git_repo))
    spec = _spec_with_its_own_version()
    del spec["components"]["schemas"]["CreateChargeRequest"]["additionalProperties"]
    spec["components"]["schemas"]["CreateChargeRequest"]["required"].remove("payment_method")
    assert state.patch is not None

    report = asyncio.run(StaticVerifier(spec, python=sample_python).verify(state.patch, state))

    contract = report.check("contract")
    assert contract is not None
    assert contract.status == "failed"
    assert contract.summary.endswith(" violate the 2026-11-01 spec")
    assert any("still sends /source" in d for d in contract.details)
    assert not report.passed


def test_contract_fails_when_a_rewritten_call_site_is_never_reached(
    sample_git_repo: Path, sample_python: Path
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))
    tests = sample_git_repo / "tests" / "test_checkout.py"
    text = tests.read_text(encoding="utf-8")
    tests.write_text(text[: text.index("@respx.mock\ndef test_charge_async")], encoding="utf-8")

    report = _verify(state, sample_python)

    contract = report.check("contract")
    assert contract is not None
    assert contract.status == "failed"
    assert any(
        "no test request came from acme_shop/checkout.py:33:26" in line
        for line in [contract.summary, *contract.details]
    )


def test_verifier_blocks_multiline_env_rename_via_ast(tmp_path: Path) -> None:
    """The diff guard compares lines; a key renamed on the middle line of a call
    has no env access on its changed line. The AST comparison still sees it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        'import os\nKEY = os.environ.get(\n    "ACME_KEY",\n    "",\n)\n', encoding="utf-8"
    )

    async def setup() -> Patch:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )
        text = (repo / "app.py").read_text(encoding="utf-8")
        (repo / "app.py").write_text(text.replace('"ACME_KEY"', '"ACME_KEY_V2"'), "utf-8")
        return Patch(diff=await diff(repo), files=await changed_files(repo))

    patch = asyncio.run(setup())
    state = RunState(repo=repo, workspace=repo)
    verifier = StaticVerifier(_new_spec(), python=Path(sys.executable))

    report = asyncio.run(verifier.verify(patch, state))

    assert _status(report, "secret_guard") == "failed"
    assert _status(report, "tests") == "skipped"
    guard = report.check("secret_guard")
    assert guard is not None
    assert any("ACME_KEY_V2" in d for d in guard.details)


V1 = OperationRef(method="GET", path="/v1/charges/{charge_id}")
V2 = OperationRef(method="GET", path="/v2/charges/{charge_id}")
REFUNDS = OperationRef(method="POST", path="/v1/refunds")
SPEC_2027 = ROOT / "tests/fixtures/acmepay/openapi-2027-03-01.json"


def _plan(
    change_id: str, operation: OperationRef, transform: TransformSpec, strategy: str = "llm_edit"
) -> MigrationPlan:
    return MigrationPlan.model_validate(
        {
            "change_id": change_id,
            "strategy": strategy,
            "operation": operation.model_dump(),
            "location": "request.body",
            "transforms": [transform.model_dump()],
            "reason": "t",
        }
    )


def _applied(change_id: str) -> SiteOutcome:
    return SiteOutcome(change_id=change_id, file="a.py", line=1, column=1, status="applied")


def test_verifier_requires_the_replacement_operation_to_be_reached() -> None:
    moved = _plan("c/1/moved", V1, ReplaceOperationSpec(from_operation=V1, to_operation=V2))
    untouched = _plan(
        "c/1/reason",
        REFUNDS,
        AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="h"),
    )
    patch = Patch(diff="d", files=["a.py"], outcomes=[_applied("c/1/moved")])

    assert required_operations([moved, untouched], patch) == {V2}


def test_transform_violations_cover_every_new_transform() -> None:
    plans = [
        _plan("c/1/moved", V1, ReplaceOperationSpec(from_operation=V1, to_operation=V2)),
        _plan(
            "c/1/reason",
            REFUNDS,
            AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="h"),
        ),
    ]
    sent = [
        RecordedRequest(
            client="requests",
            method="GET",
            url="https://api.acmepay.example/v1/charges/ch_1",
            headers={},
            body=None,
            body_captured=True,
        ),
        RecordedRequest(
            client="requests",
            method="POST",
            url="https://api.acmepay.example/v1/refunds",
            headers={"Content-Type": "application/json"},
            body=b'{"charge": "ch_1"}',
            body_captured=True,
        ),
    ]

    found = transform_violations(
        sent, plans, to_spec=load_spec_document(SPEC_2027), from_spec=_new_spec()
    )

    assert sorted(v.message.split(",")[0] for v in found) == [
        "does not send /reason",
        "still calls GET /v1/charges/{charge_id}",
    ]


def test_moved_llm_site_is_checked_at_its_new_position(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        "import requests\nreason = 'x'\nrequests.post(\n    'u',\n)\n", encoding="utf-8"
    )
    outcome = SiteOutcome(
        change_id="c/1/x",
        file="app.py",
        line=2,
        column=1,
        status="applied",
        by="llm",
        after_line=3,
        after_column=1,
    )
    sent = RecordedRequest(
        client="requests",
        method="POST",
        url="u",
        headers={},
        body=None,
        body_captured=True,
        frames=[("app.py", 4)],
    )
    patch = Patch(diff="d", files=["app.py"], outcomes=[outcome])

    assert StaticVerifier._unreached([sent], patch, tmp_path) == []  # pyright: ignore[reportPrivateUsage]


def test_required_operations_ignore_webhook_plans() -> None:
    plan = MigrationPlan.model_validate(
        {
            "change_id": "c/1/hook",
            "strategy": "codemod",
            "operation": WebhookRef(event="charge.succeeded").model_dump(),
            "location": "payload",
            "transforms": [
                {
                    "transform": "payload_shape_change",
                    "pointer": "/data/object",
                    "from_pointer": "/source",
                    "to_pointer": "/payment_method",
                }
            ],
            "reason": "t",
        }
    )
    patch = Patch(diff="d", files=["a.py"], outcomes=[_applied("c/1/hook")])

    assert required_operations([plan], patch) == set()


# --- the webhooks check -----------------------------------------------------------------

HOOK = "charge.succeeded"
STALE = "/data/object/source"
TABLE_HOOKS = (
    "def on_succeeded(event):\n"
    '    charge = event["data"]["object"]\n'
    '    return charge["source"]\n'
    "\n\n"
    'TABLE = {"charge.succeeded": on_succeeded}\n'
)
BRANCH_HOOKS = (
    "def dispatch(event):\n"
    '    if event["type"] == "charge.succeeded":\n'
    '        return event["data"]["object"]["source"]\n'
    "    return None\n"
)
PASSING_TEST = "def test_ok():\n    assert True\n"


def _webhook_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "consumer"
    for name, source in {"tests/test_ok.py": PASSING_TEST, **files}.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    async def init() -> None:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )

    asyncio.run(init())
    return repo


def _webhook_plan(strategy: str = "codemod") -> MigrationPlan:
    from tests.agents.test_static_agents import webhook_event

    event = webhook_event()
    return MigrationPlan(
        change_id=event.change_id,
        strategy=strategy,  # type: ignore[arg-type]
        operation=event.operation,
        location="payload",
        transforms=event.transforms,
        reason="t",
    )


def _webhook_state(
    repo: Path, sites: list[tuple[str, int, int]], *, status: str = "applied"
) -> RunState:
    """A state whose webhook plan was applied at `sites` (the files are already edited)."""
    plan = _webhook_plan()
    outcomes = [
        SiteOutcome(
            change_id=plan.change_id,
            file=file,
            line=line,
            column=column,
            status=status,  # type: ignore[arg-type]
        )
        for file, line, column in sites
    ]
    patch = Patch(diff="", files=[], outcomes=outcomes)
    return RunState(repo=repo, workspace=repo, plans=[plan], patch=patch)


def _verify_webhooks(
    state: RunState, spec: dict[str, Any] | None = None, **kwargs: Any
) -> VerificationReport:
    assert state.patch is not None
    verifier = StaticVerifier(
        spec if spec is not None else _new_spec(), python=Path(sys.executable), **kwargs
    )
    return asyncio.run(verifier.verify(state.patch, state))


def _webhooks(report: VerificationReport) -> tuple[str, str, list[str]]:
    check = report.check("webhooks")
    assert check is not None
    return check.status, check.summary, check.details


def test_webhooks_check_passes_for_a_correct_rewrite(tmp_path: Path) -> None:
    from tests.agents.test_static_agents import webhook_event

    repo = _webhook_repo(
        tmp_path,
        {"shop/__init__.py": "", "shop/hooks.py": TABLE_HOOKS, "shop/router.py": BRANCH_HOOKS},
    )
    state = RunState(repo=repo, workspace=repo)
    event = webhook_event()

    async def scenario() -> RunState:
        impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
        plan = await StaticPlanner().plan(event, impact, state)
        patch = await StaticFixer().fix([plan], state)
        return state.model_copy(update={"events": [event], "plans": [plan], "patch": patch})

    fixed = asyncio.run(scenario())
    assert fixed.patch is not None
    assert [o.status for o in fixed.patch.outcomes] == ["applied", "applied"]

    report = _verify_webhooks(fixed, _spec_with_its_own_version())

    assert [c.name for c in report.checks] == [
        "secret_guard",
        "tests",
        "contract",
        "webhooks",
        "lint",
        "types",
    ]
    assert _webhooks(report)[:2] == (
        "passed",
        "2 webhook handlers ran against the 2026-11-01 fixtures",
    )
    # A handler sends no request: its site is not an unreached call site.
    assert _status(report, "contract") == "passed"


def test_without_a_manifest_version_the_summaries_name_the_specs_own(tmp_path: Path) -> None:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": TABLE_HOOKS})
    state = _webhook_state(repo, [("shop/hooks.py", 1, 1)])
    assert state.events == []

    report = _verify_webhooks(state, _spec_with_its_own_version())

    contract = report.check("contract")
    assert contract is not None
    assert contract.summary == "0 requests matched the 1.1.4 spec"
    assert _webhooks(report)[1] == "1 webhook handler does not match the 1.1.4 payload"


def test_webhooks_check_fails_for_a_stale_read(tmp_path: Path) -> None:
    hooks = (
        "def on_succeeded(event):\n"
        '    charge = event["data"]["object"]\n'
        '    return charge.get("source") or charge["payment_method"]\n'
        "\n\n"
        'TABLE = {"charge.succeeded": on_succeeded}\n'
    )
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": hooks})

    report = _verify_webhooks(_webhook_state(repo, [("shop/hooks.py", 1, 1)]))

    assert _webhooks(report) == (
        "failed",
        "1 webhook handler does not match the 2026-11-01 payload",
        [f"shop/hooks.py:1 {HOOK}: still reads {STALE}"],
    )
    assert not report.passed


def test_webhooks_check_reports_a_raising_handler_once(tmp_path: Path) -> None:
    hooks = TABLE_HOOKS.replace('charge["source"]', 'charge["payment_methods"]')
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": hooks})

    report = _verify_webhooks(_webhook_state(repo, [("shop/hooks.py", 1, 1)]))

    status, _, details = _webhooks(report)
    assert status == "failed"
    raised = [d for d in details if "raised" in d]
    assert raised == [f"shop/hooks.py:1 {HOOK}: raised KeyError: 'payment_methods'"]


def test_webhooks_check_errors_for_an_uncallable_handler(tmp_path: Path) -> None:
    flask_view = (
        "request = None\n"
        "\n\n"
        "def webhook():\n"
        "    event = request.get_json()\n"
        '    if event["type"] == "charge.succeeded":\n'
        '        return event["data"]["object"]["payment_method"]\n'
        "    return None\n"
    )
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/views.py": flask_view})

    report = _verify_webhooks(_webhook_state(repo, [("shop/views.py", 6, 8)]))

    status, _, details = _webhooks(report)
    assert status == "error"
    assert details == [f"shop/views.py:6 {HOOK}: the payload is not a parameter of webhook"]
    assert not report.passed


def test_webhooks_check_errors_on_import_failure(tmp_path: Path) -> None:
    hooks = "import no_such_dependency_3f9a\n\n\n" + TABLE_HOOKS.replace(
        'charge["source"]', 'charge["payment_method"]'
    )
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": hooks})

    report = _verify_webhooks(_webhook_state(repo, [("shop/hooks.py", 4, 1)]))

    status, _, details = _webhooks(report)
    assert status == "error"
    [detail] = details
    assert detail.startswith(f"shop/hooks.py:4 {HOOK}: cannot import shop.hooks: ")
    assert "no_such_dependency_3f9a" in detail
    assert not report.passed


def test_webhooks_check_errors_without_a_payload_shape_change(tmp_path: Path) -> None:
    hooks = TABLE_HOOKS.replace('charge["source"]', 'charge["payment_method"]')
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": hooks})
    state = _webhook_state(repo, [("shop/hooks.py", 1, 1)])
    plans = [plan.model_copy(update={"transforms": []}) for plan in state.plans]

    report = _verify_webhooks(state.model_copy(update={"plans": plans}))

    assert _webhooks(report) == (
        "error",
        "1 webhook handler could not be checked",
        [f"shop/hooks.py:1 {HOOK}: no payload_shape_change transform to check it against"],
    )
    assert not report.passed


def test_webhooks_check_errors_when_a_handler_never_returns(tmp_path: Path) -> None:
    hooks = TABLE_HOOKS.replace('    return charge["source"]\n', "    while True:\n        pass\n")
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": hooks})

    report = _verify_webhooks(_webhook_state(repo, [("shop/hooks.py", 1, 1)]), handler_timeout=2.0)

    status, _, details = _webhooks(report)
    assert status == "error"
    assert any("timed out" in d for d in details)


def test_webhooks_check_errors_when_no_fixture_can_be_built(tmp_path: Path) -> None:
    hooks = TABLE_HOOKS.replace('charge["source"]', 'charge["payment_method"]')
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": hooks})
    spec = _new_spec()
    body = spec["webhooks"][HOOK]["post"]["requestBody"]
    body["content"] = {"application/xml": body["content"]["application/json"]}

    report = _verify_webhooks(_webhook_state(repo, [("shop/hooks.py", 1, 1)]), spec)

    status, _, details = _webhooks(report)
    assert status == "error"
    assert details == [f"shop/hooks.py:1 {HOOK}: webhook {HOOK} has no JSON request body"]


def test_webhooks_check_skipped_without_a_webhook_schema(tmp_path: Path) -> None:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": TABLE_HOOKS})
    spec = _new_spec()
    del spec["webhooks"]

    report = _verify_webhooks(_webhook_state(repo, [("shop/hooks.py", 1, 1)]), spec)

    assert _webhooks(report)[:2] == (
        "skipped",
        f"no webhooks.{HOOK} schema in the to_version spec",
    )


def test_no_webhooks_check_for_operation_only_plans(tmp_path: Path) -> None:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/hooks.py": TABLE_HOOKS})
    operation_plan = _plan(
        "c/1/reason", REFUNDS, RenameFieldSpec(from_pointer="/a", to_pointer="/b")
    )
    unresolved_hook = _webhook_state(repo, [("shop/hooks.py", 1, 1)], status="unresolved")
    assert unresolved_hook.patch is not None
    patch = unresolved_hook.patch.model_copy(
        update={"outcomes": [*unresolved_hook.patch.outcomes, _applied("c/1/reason")]}
    )
    state = unresolved_hook.model_copy(
        update={"plans": [*unresolved_hook.plans, operation_plan], "patch": patch}
    )

    report = _verify_webhooks(state)

    assert report.check("webhooks") is None
    assert [c.name for c in report.checks] == ["secret_guard", "tests", "contract", "lint", "types"]


def test_webhook_outcomes_are_not_unreached(tmp_path: Path) -> None:
    (tmp_path / "hooks.py").write_text(TABLE_HOOKS, encoding="utf-8")
    plan = _webhook_plan()
    outcome = SiteOutcome(
        change_id=plan.change_id, file="hooks.py", line=1, column=1, status="applied"
    )
    patch = Patch(diff="d", files=["hooks.py"], outcomes=[outcome])

    unreached = StaticVerifier._unreached([], patch, tmp_path, plans=[plan])  # pyright: ignore[reportPrivateUsage]

    assert unreached == []


_CHARGES = OperationRef(method="POST", path="/v1/charges")


def _charge(
    body: dict[str, Any], *, query: str = "", headers: dict[str, str] | None = None
) -> RecordedRequest:
    return RecordedRequest(
        client="requests",
        method="POST",
        url=f"https://api.acmepay.example/v1/charges{query}",
        headers={"Content-Type": "application/json", **(headers or {})},
        body=json.dumps(body).encode(),
        body_captured=True,
    )


@pytest.mark.parametrize(
    ("transform", "location", "before", "after"),
    [
        (
            ChangeDefaultSpec(pointer="/capture", from_value=True, to_value=False),
            "request.body",
            _charge({"amount": 1}),
            _charge({"amount": 1, "capture": True}),
        ),
        (
            ChangeEnumSpec(pointer="/mode", mapping={"old": "new"}),
            "request.body",
            _charge({"mode": "old"}),
            _charge({"mode": "new"}),
        ),
        (
            RemoveFieldSpec(pointer="/legacy"),
            "request.body",
            _charge({"legacy": 1}),
            _charge({"amount": 1}),
        ),
        (
            MoveFieldSpec(
                from_location="request.body",
                from_pointer="/note",
                to_location="request.query",
                to_pointer="/note",
            ),
            "request.body",
            _charge({"note": "x"}),
            _charge({"amount": 1}, query="?note=x"),
        ),
        (
            AddOptionalHeaderSpec(name="X-Trace-Id", value_hint="uuid"),
            "request.header",
            _charge({"amount": 1}),
            _charge({"amount": 1}, headers={"x-trace-id": "t"}),
        ),
    ],
    ids=["change_default", "change_enum", "remove_field", "move_field", "add_optional_header"],
)
def test_transform_violations_covers_each_new_transform(
    transform: TransformSpec, location: str, before: RecordedRequest, after: RecordedRequest
) -> None:
    plan = _plan("c/1/x", _CHARGES, transform).model_copy(update={"location": location})
    spec = _new_spec()

    assert transform_violations([before], [plan], to_spec=spec, from_spec=None)
    assert transform_violations([after], [plan], to_spec=spec, from_spec=None) == []


@pytest.mark.parametrize(
    "transform",
    [
        ChangeTypeSpec(pointer="/amount", from_type="integer", to_type="string"),
        ErrorContractChangeSpec(status=402, added_codes=["x"]),
    ],
)
def test_transform_violations_adds_no_check_for_llm_only_transforms(
    transform: TransformSpec,
) -> None:
    plan = _plan("c/1/x", _CHARGES, transform)

    assert (
        transform_violations([_charge({"amount": 1})], [plan], to_spec=_new_spec(), from_spec=None)
        == []
    )


def _auth_plan(operation: OperationRef | AnyOperation, transform: TransformSpec) -> MigrationPlan:
    return MigrationPlan.model_validate(
        {
            "change_id": "c/1/auth",
            "strategy": "llm_edit",
            "operation": operation.model_dump(),
            "location": "request.header",
            "transforms": [transform.model_dump()],
            "reason": "t",
        }
    )


def _sent(auth: str) -> RecordedRequest:
    return RecordedRequest(
        client="requests",
        method="GET",
        url="https://api.acmepay.example/v2/charges/ch_1",
        headers={"Authorization": auth},
        body=None,
        body_captured=True,
    )


def test_transform_violations_checks_change_auth_header_on_any_operation() -> None:
    spec = ChangeAuthHeaderSpec(header="Authorization", from_scheme="token", to_scheme="Bearer")
    plans = [_auth_plan(AnyOperation(), spec)]
    kwargs: dict[str, Any] = {"to_spec": load_spec_document(SPEC_2027), "from_spec": None}

    before = transform_violations([_sent("token <redacted>")], plans, **kwargs)
    after = transform_violations([_sent("Bearer <redacted>")], plans, **kwargs)

    assert [v.message for v in before] == [
        "still sends Authorization: token \u2026, which this migration replaces"
    ]
    assert after == []


def test_transform_violations_still_skips_any_operation_for_other_transforms() -> None:
    plans = [
        _auth_plan(
            AnyOperation(), AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="h")
        )
    ]

    assert (
        transform_violations(
            [_sent("token <redacted>")],
            plans,
            to_spec=load_spec_document(SPEC_2027),
            from_spec=None,
        )
        == []
    )


def test_verifier_needs_no_recordings_for_an_sdk_plan() -> None:
    plan = MigrationPlan.model_validate(
        {
            "change_id": "c/1/sdk",
            "strategy": "codemod",
            "operation": SdkRef(symbols=("acmepay.Charge.create",)).model_dump(),
            "location": "sdk",
            "transforms": [
                {
                    "transform": "rename_symbol",
                    "from_symbol": "acmepay.Charge.create",
                    "to_symbol": "acmepay.Charge.make",
                }
            ],
            "reason": "t",
        }
    )
    patch = Patch(diff="d", files=["a.py"], outcomes=[_applied("c/1/sdk")])
    # A request that would break a payload transform: the SDK plan has none to check.
    recording = _charge({"amount": 1, "source": "tok"})

    assert required_operations([plan], patch) == set()
    assert transform_violations([recording], [plan], to_spec=_new_spec(), from_spec=None) == []


OLD_CALL = "acmepay.Charge.create"
NEW_CALL = "acmepay.Charges.create"
SDK_OLD = f"import acmepay\n\n\ndef pay() -> object:\n    return {OLD_CALL}(amount=1)\n"
SDK_NEW = SDK_OLD.replace(OLD_CALL, NEW_CALL)


def _rename_state(repo: Path) -> RunState:
    plan = MigrationPlan(
        change_id="acmepay/2027-03-01/charge-renamed",
        strategy="codemod",
        operation=SdkRef(symbols=(OLD_CALL,)),
        location="sdk",
        transforms=[RenameSymbolSpec(from_symbol=OLD_CALL, to_symbol=NEW_CALL)],
        reason="t",
    )
    patch = Patch(diff="", files=[], outcomes=[_applied(plan.change_id)])
    return RunState(repo=repo, workspace=repo, plans=[plan], patch=patch)


def test_stale_symbols_fails_when_an_old_call_remains(tmp_path: Path) -> None:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/pay.py": SDK_OLD})

    report = _verify_webhooks(_rename_state(repo))

    check = report.check("stale_symbols")
    assert check is not None
    assert check.status == "failed"
    assert check.details == [f"still calls {OLD_CALL} at shop/pay.py:5"]
    assert not report.passed


def test_sdk_outcomes_are_not_unreached(tmp_path: Path) -> None:
    """An SDK call sends no HTTP request, so no recording can be required from its site."""
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/pay.py": SDK_NEW})
    state = _rename_state(repo)
    outcome = SiteOutcome(
        change_id=state.plans[0].change_id,
        file="shop/pay.py",
        line=5,
        column=12,
        status="applied",
    )
    patch = Patch(diff="d", files=["shop/pay.py"], outcomes=[outcome])

    unreached = StaticVerifier._unreached([], patch, repo, plans=state.plans)  # pyright: ignore[reportPrivateUsage]

    assert unreached == []


def test_stale_symbols_passes_after_the_rename(tmp_path: Path) -> None:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/pay.py": SDK_NEW})

    report = _verify_webhooks(_rename_state(repo))

    check = report.check("stale_symbols")
    assert check is not None
    assert (check.status, check.details) == ("passed", [])


def test_stale_symbols_is_skipped_without_a_rename_plan(tmp_path: Path) -> None:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/pay.py": SDK_OLD})
    state = _rename_state(repo).model_copy(update={"plans": []})

    report = _verify_webhooks(state)

    assert report.check("stale_symbols") is None


def test_stale_symbols_ignores_a_rename_plan_nobody_tried_to_fix(
    sample_git_repo: Path, sample_python: Path
) -> None:
    """Only `codemod` / `llm_edit` rename plans are checked: an escalated one's calls
    are left to a human on purpose."""
    (sample_git_repo / "acme_shop" / "sdk_pay.py").write_text(SDK_OLD, encoding="utf-8")
    state = asyncio.run(_fixed_state(sample_git_repo))
    rename = _rename_state(sample_git_repo).plans[0]
    escalated = rename.model_copy(update={"strategy": "escalate"})

    report = _verify(state.model_copy(update={"plans": [*state.plans, escalated]}), sample_python)

    assert report.check("stale_symbols") is None
    assert report.passed

    report = _verify(state.model_copy(update={"plans": [*state.plans, rename]}), sample_python)

    assert _status(report, "stale_symbols") == "failed"
    assert not report.passed


def test_renamed_symbols_counts_only_edited_plans() -> None:
    plan = _rename_state(Path(".")).plans[0]

    assert renamed_symbols([plan]) == [OLD_CALL]
    assert renamed_symbols([plan.model_copy(update={"strategy": "llm_edit"})]) == [OLD_CALL]
    for strategy in ("escalate", "report_only"):
        assert renamed_symbols([plan.model_copy(update={"strategy": strategy})]) == []


@pytest.mark.parametrize(
    ("webhooks", "stale", "names"),
    [
        (False, True, ["tests", "contract", "stale_symbols", "lint", "types"]),
        (True, True, ["tests", "contract", "webhooks", "stale_symbols", "lint", "types"]),
        (True, False, ["tests", "contract", "webhooks", "lint", "types"]),
    ],
)
def test_a_blocked_report_skips_checks_in_report_order(
    webhooks: bool, stale: bool, names: list[str]
) -> None:
    report = StaticVerifier._blocked(["x"], webhooks=webhooks, stale=stale)  # pyright: ignore[reportPrivateUsage]

    assert [c.name for c in report.checks] == ["secret_guard", *names]
    assert all(c.status == "skipped" for c in report.checks[1:])


def test_only_the_http_site_of_a_mixed_run_is_unreached(tmp_path: Path) -> None:
    """An SDK plan's site needs no request; an HTTP plan's site without one is flagged."""
    (tmp_path / "pay.py").write_text(SDK_NEW, encoding="utf-8")
    (tmp_path / "refund.py").write_text("import requests\nrequests.post('u')\n", encoding="utf-8")
    sdk = _rename_state(tmp_path).plans[0]
    http = _plan("c/1/reason", REFUNDS, RenameFieldSpec(from_pointer="/a", to_pointer="/b"))
    outcomes = [
        SiteOutcome(change_id=sdk.change_id, file="pay.py", line=5, column=12, status="applied"),
        SiteOutcome(change_id=http.change_id, file="refund.py", line=2, column=1, status="applied"),
    ]
    patch = Patch(diff="d", files=["pay.py", "refund.py"], outcomes=outcomes)

    unreached = StaticVerifier._unreached([], patch, tmp_path, plans=[sdk, http])  # pyright: ignore[reportPrivateUsage]

    assert unreached == ["refund.py:2:1"]


def test_verifier_runs_the_configured_tests_and_names_them(
    sample_git_repo: Path, sample_python: Path
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))
    assert state.patch is not None
    tests = RepoTests(paths=["tests"], args=["-x"], timeout=120)
    verifier = StaticVerifier(_new_spec(), python=sample_python, tests=tests)

    report = asyncio.run(verifier.verify(state.patch, state))

    check = report.check("tests")
    assert check is not None
    assert check.status == "passed"
    assert check.summary.endswith(" passed (selected: tests; args: -x)")


def test_verifier_says_nothing_about_selection_by_default(
    sample_git_repo: Path, sample_python: Path
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))

    check = _verify(state, sample_python).check("tests")

    assert check is not None
    assert "selected" not in check.summary


def test_verifier_uses_the_configured_timeout(
    sample_git_repo: Path, sample_python: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    async def fake_record(*_a: object, timeout: float, **_k: object) -> object:
        seen.append(timeout)
        raise _Stop

    monkeypatch.setattr("apimend.agents.verifier.record_test_run", fake_record)
    state = asyncio.run(_fixed_state(sample_git_repo))
    assert state.patch is not None
    verifier = StaticVerifier(_new_spec(), python=sample_python, tests=RepoTests(timeout=900))

    with pytest.raises(_Stop):
        asyncio.run(verifier.verify(state.patch, state))
    assert seen == [900]


class _Stop(Exception):
    pass


def test_lint_problems_already_in_a_changed_file_do_not_fail_the_fix(
    sample_git_repo: Path,
) -> None:
    state = asyncio.run(_fixed_state(sample_git_repo))
    assert state.patch is not None
    [changed] = [f for f in state.patch.files if f.endswith(".py")][:1]
    asyncio.run(run_git(["stash", "-q"], cwd=sample_git_repo))
    (sample_git_repo / "ruff.toml").write_text("", encoding="utf-8")
    path = sample_git_repo / changed
    path.write_text("import os\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    commit = ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "lint"]
    asyncio.run(run_git(["add", "ruff.toml"], cwd=sample_git_repo))
    asyncio.run(run_git(commit, cwd=sample_git_repo))
    state = asyncio.run(_fixed_state(sample_git_repo))

    check = _verify(state, Path(sys.executable)).check("lint")  # this venv has ruff

    assert check is not None
    assert check.status == "passed"
    assert check.summary.startswith("ruff: no new problems (")


# The AcmePay change removes `source` from POST /v1/charges, which `acmepay.Charge.create`
# sends. The repo's tests mock the SDK, so no request is ever recorded (dogfood finding 10).
CHARGES_OP = OperationRef(method="POST", path="/v1/charges")


def _sdk_fix_state(repo: Path, call: str) -> RunState:
    state = RunState(repo=repo, workspace=repo)
    [event, _webhook] = asyncio.run(StaticWatcher(load_manifest(MANIFEST)).watch(state))
    site = CallSite(
        file="shop/pay.py", line=5, column=12, client="acmepay.Charge.create", operation=CHARGES_OP
    )
    plan = MigrationPlan(
        change_id=event.change_id,
        strategy="llm_edit",
        operation=CHARGES_OP,
        location="request.body",
        sites=[site],
        reason="t",
    )
    outcome = SiteOutcome(
        change_id=event.change_id, file="shop/pay.py", line=5, column=12, status="applied", by="llm"
    )
    (repo / "shop/pay.py").write_text(
        f"import acmepay\n\n\ndef pay(params: dict) -> object:\n    return {call}\n",
        encoding="utf-8",
    )
    patch = Patch(diff="d", files=["shop/pay.py"], outcomes=[outcome])
    return RunState(repo=repo, workspace=repo, events=[event], plans=[plan], patch=patch)


def _sdk_contract(tmp_path: Path, call: str) -> tuple[str, str, list[str]]:
    repo = _webhook_repo(tmp_path, {"shop/__init__.py": "", "shop/pay.py": ""})
    report = _verify_webhooks(_sdk_fix_state(repo, call), _spec_with_its_own_version())
    check = report.check("contract")
    assert check is not None
    return check.status, check.summary, check.details


def test_a_fixed_sdk_call_is_checked_from_source_without_a_test_request(tmp_path: Path) -> None:
    status, summary, details = _sdk_contract(
        tmp_path, 'acmepay.Charge.create(amount=1, payment_method="pm")'
    )

    assert (status, details) == ("passed", [])
    assert summary == "0 requests matched the 2026-11-01 spec; 1 SDK call checked from source"


def test_an_sdk_call_that_still_sends_the_removed_field_fails(tmp_path: Path) -> None:
    status, _summary, details = _sdk_contract(
        tmp_path, 'acmepay.Charge.create(amount=1, source="tok")'
    )

    assert status == "failed"
    assert details == [
        "no test request reached POST /v1/charges",
        "no test request came from shop/pay.py:5:12 (rewritten call site), and its call"
        " still may send /source",
    ]


def test_an_sdk_call_whose_arguments_are_unknown_keeps_the_old_requirement(
    tmp_path: Path,
) -> None:
    status, _summary, details = _sdk_contract(tmp_path, "acmepay.Charge.create(**params)")

    assert status == "failed"
    assert details == [
        "no test request reached POST /v1/charges",
        "no test request came from shop/pay.py:5:12 (rewritten call site), and its arguments"
        " can't be read from the source",
    ]
