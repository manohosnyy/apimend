"""The deterministic Verifier on the sample repo: secret guard, tests, contract."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.fixer import StaticFixer
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import StaticVerifier, required_operations, transform_violations
from apimend.agents.watcher import StaticWatcher
from apimend.models import (
    AddRequiredFieldSpec,
    MigrationPlan,
    OperationRef,
    Patch,
    RenameFieldSpec,
    ReplaceOperationSpec,
    RunState,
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


async def _fixed_state(repo: Path, *, to_pointer: str = "/payment_method") -> RunState:
    state = RunState(repo=repo, workspace=repo)
    [event] = await StaticWatcher(load_manifest(MANIFEST)).watch(state)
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
    spec = _new_spec()
    del spec["components"]["schemas"]["CreateChargeRequest"]["additionalProperties"]
    spec["components"]["schemas"]["CreateChargeRequest"]["required"].remove("payment_method")
    assert state.patch is not None

    report = asyncio.run(StaticVerifier(spec, python=sample_python).verify(state.patch, state))

    contract = report.check("contract")
    assert contract is not None
    assert contract.status == "failed"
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
