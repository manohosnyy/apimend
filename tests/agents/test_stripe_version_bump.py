"""The bundled Stripe release's version bump in repos that reach Stripe only through
stripe-python: scan, fix, verify and route, once per way to set the version."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.analyst import LLMAnalyst, StaticAnalyst
from apimend.agents.base import RunBudget
from apimend.agents.fixer import StaticFixer
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import StaticVerifier
from apimend.agents.watcher import StaticWatcher
from apimend.models import ChangeEvent, Decision, ImpactReport, RunState
from apimend.orchestrator.policy import route_all
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import load_spec, load_spec_document
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures"
MANIFEST = ROOT / "src/apimend/registry/providers/stripe/stripe-2026-09-30.endive.yaml"
SPEC = FIXTURES / "stripe/openapi.json"
STAND_IN = FIXTURES / "stripe/stand_in"
OLD, NEW = "2026-08-26.dahlia", "2026-09-30.endive"
BUMP = f"stripe/{NEW}/api-version-bump"

API_VERSION = (FIXTURES / "repos/stripe_sdk/billing.py").read_text(encoding="utf-8")
PER_CALL = f"""\
import stripe

stripe.api_key = "x"


def refund(payment_intent):
    return stripe.Refund.create(payment_intent=payment_intent, stripe_version="{OLD}")
"""
CLIENT = f"""\
from stripe import StripeClient

VERSION = "{OLD}"
client = StripeClient("x", stripe_version=VERSION)


def refund(payment_intent):
    return client.v1.refunds.create({{"payment_intent": payment_intent}})
"""
OPTIONS = f"""\
from stripe import StripeClient

client = StripeClient("x")


def refund(payment_intent):
    return client.v1.refunds.create(
        {{"payment_intent": payment_intent}}, options={{"stripe_version": "{OLD}"}}
    )
"""
# The SDK is mocked away: no request leaves the test.
MOCKED_TEST = """\
import billing


def test_refund(monkeypatch):
    monkeypatch.setattr("stripe.Refund.create", lambda **_: {"id": "re_1"})
    assert billing.refund("pi_1")["id"] == "re_1"
"""


def _repo(tmp_path: Path, billing: str = API_VERSION, test: str | None = None) -> Path:
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURES / "repos/stripe_sdk", repo)
    (repo / "billing.py").write_text(billing, encoding="utf-8")
    if test is not None:
        (repo / "tests/test_billing.py").write_text(test, encoding="utf-8")

    async def init() -> None:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        await run_git([*identity, "commit", "-q", "-m", "init"], cwd=repo)

    asyncio.run(init())
    return repo


async def _events(state: RunState) -> list[ChangeEvent]:
    return await StaticWatcher(load_manifest(MANIFEST)).watch(state)


async def _bump_event(state: RunState) -> ChangeEvent:
    [event] = [e for e in await _events(state) if e.change_id == BUMP]
    return event


def _scan(repo: Path) -> ImpactReport:
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> ImpactReport:
        return await StaticAnalyst(load_spec(SPEC)).analyze(await _bump_event(state), state)

    return asyncio.run(scenario())


def _run(repo: Path) -> tuple[RunState, Decision]:
    """Scan, plan, fix and verify the bump, then route it with `autonomy: pr`."""
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> RunState:
        event = await _bump_event(state)
        watched = state.model_copy(update={"events": await _events(state)})
        impact = await StaticAnalyst(load_spec(SPEC)).analyze(event, watched)
        plan = await StaticPlanner().plan(event, impact, state)
        patch = await StaticFixer().fix([plan], state)
        fixed = state.model_copy(
            update={"events": [event], "impacts": [impact], "plans": [plan], "patch": patch}
        )
        verifier = StaticVerifier(
            load_spec_document(SPEC),
            python=Path(sys.executable),
            env={"PYTHONPATH": str(STAND_IN)},
        )
        report = await verifier.verify(patch, fixed)
        return fixed.model_copy(update={"verification": report})

    done = asyncio.run(scenario())
    [decision] = route_all(done, "pr")
    return done, decision


def _contract(state: RunState) -> tuple[str, str, list[str]]:
    assert state.verification is not None
    check = state.verification.check("contract")
    assert check is not None
    return check.status, check.summary, check.details


@pytest.mark.parametrize(
    ("billing", "site"),
    [
        (API_VERSION, ("stripe.api_version", 6, 22)),
        (PER_CALL, ("stripe_version", 7, 79)),
        (CLIENT, ("stripe_version", 3, 1)),  # where the constant is assigned
        (OPTIONS, ("stripe_version", 8, 72)),
    ],
)
def test_the_pinned_version_is_the_bumps_site(
    tmp_path: Path, billing: str, site: tuple[str, int, int]
) -> None:
    impact = _scan(_repo(tmp_path, billing))

    [found] = impact.call_sites
    assert (found.client, found.line, found.column) == site
    assert (found.file, found.found_by, found.confidence) == ("billing.py", "static", 1.0)


@pytest.mark.parametrize("billing", [API_VERSION, CLIENT])
def test_another_version_is_no_site(tmp_path: Path, billing: str) -> None:
    impact = _scan(_repo(tmp_path, billing.replace(OLD, "2025-09-30.clover")))

    assert (impact.call_sites, impact.notes) == ([], [])


@pytest.mark.parametrize("billing", [API_VERSION, PER_CALL, CLIENT, OPTIONS])
def test_a_bump_the_tests_send_gets_a_pr(tmp_path: Path, billing: str) -> None:
    repo = _repo(tmp_path, billing)

    state, decision = _run(repo)

    assert (repo / "billing.py").read_text(encoding="utf-8") == billing.replace(OLD, NEW)
    assert state.patch is not None
    assert [o.status for o in state.patch.outcomes] == ["applied"]
    assert _contract(state) == ("passed", f"1 requests matched the {NEW} spec", [])
    assert decision.action == "pr"


CHECKOUT = "stripe.checkout.Session.create"


@pytest.mark.parametrize(
    ("body", "line"),
    [
        # `payment_method_types` is what the release removes from a checkout session.
        ("sc.v1.checkout.sessions.create({'payment_method_types': ['card']})", 12),
        ("sc.v1.checkout.sessions.create(params)", 12),  # may send it
        ("sc.v1.checkout.sessions.create({'mode': 'payment'})", None),  # can't
        ("sc.v1.customers.create({'email': 'a@example.com'})", None),  # not in the release
    ],
)
def test_a_call_on_a_client_that_is_not_followed_makes_a_draft(
    tmp_path: Path, body: str, line: int | None
) -> None:
    """The bump's PR can't claim a call is migrated when no site says it needs to be."""
    billing = CLIENT + f"\n\ndef checkout(sc, params):\n    return {body}\n"
    repo = _repo(tmp_path, billing)

    state, decision = _run(repo)

    assert (repo / "billing.py").read_text(encoding="utf-8") == billing.replace(OLD, NEW)
    [impact] = state.impacts
    if line is None:
        assert (impact.unscanned_calls, impact.notes, decision.action) == ([], [], "pr")
        return
    call = f"{CHECKOUT} (billing.py:{line})"
    assert impact.unscanned_calls == [call]
    assert impact.notes == [
        f"{call} may be called on a client or object the scan can't follow: check it against this "
        "release's changes"
    ]
    assert decision.action == "draft_pr"
    assert decision.reasons[-1].endswith(f"these calls are made on: {call}")


CONFIRM = "stripe.PaymentIntent.confirm"


@pytest.mark.parametrize(
    ("body", "listed"),
    [
        # `payment_method_types` is what the release removes from a confirmation.
        ("intent.confirm(payment_method_types=['card'])", True),
        ("get_intent().confirm(payment_method_types=['card'])", True),
        ("intent.confirm()", False),  # pretix: as often a database record's method
        ("intent.confirm(**params)", False),
        ("intent.confirm(return_url='u')", False),
        ("sub.resume(db)", False),  # robosystems
        ("customer.delete_discount(reason='x')", False),  # only the response changes
    ],
)
def test_a_call_on_an_object_of_an_unknown_class_is_listed_when_it_shows_the_field(
    tmp_path: Path, body: str, listed: bool
) -> None:
    billing = API_VERSION + f"\n\ndef act(intent, sub, customer, params, db):\n    return {body}\n"
    line = billing.count("\n")

    state, decision = _run(_repo(tmp_path, billing))

    calls = [f"{CONFIRM} (billing.py:{line})"] if listed else []
    assert state.impacts[0].unscanned_calls == calls
    assert decision.action == ("draft_pr" if listed else "pr")


SAVES = (FIXTURES / "repos/stripe_save/billing.py").read_text(encoding="utf-8")
MODIFY = "stripe.PaymentIntent.modify"


def test_a_save_is_a_site_of_the_change_to_a_field_it_sends(tmp_path: Path) -> None:
    """`card_only` sets the removed field, `describe` doesn't, `close` is no Stripe object."""
    repo = _repo(tmp_path, SAVES)
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> list[ImpactReport]:
        watched = state.model_copy(update={"events": await _events(state)})
        analyst = StaticAnalyst(load_spec(SPEC))
        return [await analyst.analyze(e, watched) for e in watched.events]

    reports = asyncio.run(scenario())
    sites = [(s.client, s.line) for r in reports for s in r.call_sites if r.change_id != BUMP]
    assert sites == [(MODIFY, 16)]
    assert [c for r in reports for c in r.unscanned_calls] == []


@pytest.mark.parametrize(
    ("body", "listed"),
    [
        ("intent.payment_method_types = ['card']\n    intent.save()", True),
        ("intent.amount = 1\n    intent.save()", False),  # not the changed field
        ("print(intent.payment_method_types)\n    intent.save()", False),  # only read
        ("intent.payment_method_types = []\n    intent.save(update_fields=['x'])", False),
    ],
)
def test_a_save_on_an_object_of_an_unknown_class_is_listed_when_it_sets_the_field(
    tmp_path: Path, body: str, listed: bool
) -> None:
    billing = API_VERSION + f"\n\ndef act(intent):\n    {body}\n"
    line = billing.count("\n")

    state, decision = _run(_repo(tmp_path, billing))

    # A `save()` doesn't show which of the two classes it is.
    symbols = [MODIFY, "stripe.SetupIntent.modify"]
    calls = [f"{s} (billing.py:{line})" for s in symbols] if listed else []
    assert state.impacts[0].unscanned_calls == calls
    assert decision.action == ("draft_pr" if listed else "pr")
    if listed:
        assert all(call in decision.reasons[-1] for call in calls)


def test_another_change_finds_its_call_on_a_returned_object(tmp_path: Path) -> None:
    billing = API_VERSION + (
        "\n\ndef act(pi):\n"
        "    intent = stripe.PaymentIntent.retrieve(pi)\n"
        "    intent.confirm(return_url='u')\n"
        "    intent.confirm(payment_method_types=['card'])\n"
    )
    repo = _repo(tmp_path, billing)
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> list[ImpactReport]:
        watched = state.model_copy(update={"events": await _events(state)})
        analyst = StaticAnalyst(load_spec(SPEC))
        return [await analyst.analyze(e, watched) for e in watched.events]

    reports = asyncio.run(scenario())
    sites = [(s.client, s.line) for r in reports for s in r.call_sites if r.change_id != BUMP]
    assert sites == [(CONFIRM, billing.count("\n"))]
    assert [c for r in reports for c in r.unscanned_calls] == []


def test_another_change_finds_its_call_on_a_client(tmp_path: Path) -> None:
    """The change itself has the call as a site, so the bump needs no note about it."""
    billing = CLIENT + (
        "\n\ndef checkout():\n"
        "    return client.v1.checkout.sessions.create({'payment_method_types': ['card']})\n"
    )
    repo = _repo(tmp_path, billing)
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> list[ImpactReport]:
        watched = state.model_copy(update={"events": await _events(state)})
        analyst = StaticAnalyst(load_spec(SPEC))
        return [await analyst.analyze(e, watched) for e in watched.events]

    reports = [r for r in asyncio.run(scenario()) if r.call_sites]
    sites = {r.change_id: [(s.client, s.line) for s in r.call_sites] for r in reports}
    assert sites.pop(BUMP) == [("stripe_version", 3)]
    assert list(sites.values()) == [[(CHECKOUT, 12)]]
    assert [c for r in reports for c in r.unscanned_calls] == []


def test_a_bump_no_test_sends_is_checked_from_source_and_a_draft(tmp_path: Path) -> None:
    state, decision = _run(_repo(tmp_path, test=MOCKED_TEST))

    status, summary, _ = _contract(state)
    assert status == "passed"
    assert summary.endswith(
        "version bump checked from source: no test request sent the new version"
    )
    assert state.verification is not None
    assert state.verification.bumps_from_source == [BUMP]
    assert decision.action == "draft_pr"
    assert "no test request sent the new version" in decision.reasons[-1]


def test_a_request_that_still_sends_the_old_version_fails(tmp_path: Path) -> None:
    """The version also comes from a place the codemod doesn't read."""
    billing = API_VERSION + (
        "\n\nold = '.'.join(['2026-08-26', 'dahlia'])\nstripe.api_version = old\n"
    )

    state, decision = _run(_repo(tmp_path, billing))

    status, _, details = _contract(state)
    assert status == "failed"
    assert any(f"still sends Stripe-Version {OLD}" in d for d in details)
    assert decision.action == "issue"


def test_a_pin_left_behind_fails_the_contract_check(tmp_path: Path) -> None:
    """The Verifier reads the source itself; it doesn't take the Fixer's word."""
    repo = _repo(tmp_path, test=MOCKED_TEST)
    state, _ = _run(repo)
    (repo / "billing.py").write_text(API_VERSION, encoding="utf-8")
    assert state.patch is not None

    verifier = StaticVerifier(
        load_spec_document(SPEC), python=Path(sys.executable), env={"PYTHONPATH": str(STAND_IN)}
    )
    report = asyncio.run(verifier.verify(state.patch, state))

    contract = report.check("contract")
    assert contract is not None
    assert contract.status == "failed"
    assert contract.details == [f"billing.py:6 still sets stripe.api_version to {OLD}"]


def test_the_model_is_not_asked_for_calls_when_the_version_is_found(tmp_path: Path) -> None:
    """It would claim each `stripe.*` call, and every one would be an unresolved site."""

    def refuse(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the model was called")

    state = RunState(repo=(repo := _repo(tmp_path)), workspace=repo)
    analyst = LLMAnalyst(load_spec(SPEC), model=FunctionModel(refuse), budget=RunBudget(1))

    async def scenario() -> ImpactReport:
        return await analyst.analyze(await _bump_event(state), state)

    assert [s.client for s in asyncio.run(scenario()).call_sites] == ["stripe.api_version"]
