"""The bundled Stripe release's version bump in repos that reach Stripe only through
stripe-python: scan, fix, verify and route, once per way to set the version."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.analyst import LLMAnalyst, StaticAnalyst
from apimend.agents.base import RunBudget
from apimend.agents.fixer import StaticFixer
from apimend.agents.liaison import StaticLiaison
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import StaticVerifier
from apimend.agents.watcher import StaticWatcher
from apimend.models import BumpVersionSpec, ChangeEvent, Decision, ImpactReport, RunState
from apimend.orchestrator.policy import UNCHECKED_REASON, route_all
from apimend.registry.loader import load_manifest
from apimend.registry.sdk_pins import load_sdk_pins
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


def _repo(
    tmp_path: Path,
    billing: str = API_VERSION,
    test: str | None = None,
    locked: str | None = None,
    other: tuple[str, str] | None = None,
) -> Path:
    """`other`: one more file, as (name, text)."""
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURES / "repos/stripe_sdk", repo)
    if other is not None:
        (repo / other[0]).write_text(other[1], encoding="utf-8")
    (repo / "billing.py").write_text(billing, encoding="utf-8")
    if locked is not None:
        (repo / "requirements.txt").write_text(f"stripe=={locked}\n", encoding="utf-8")
    if test is not None:
        (repo / "tests/test_billing.py").write_text(test, encoding="utf-8")

    async def init() -> None:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        await run_git([*identity, "commit", "-q", "-m", "init"], cwd=repo)

    asyncio.run(init())
    return repo


async def _events(state: RunState, manifest: Path = MANIFEST) -> list[ChangeEvent]:
    return await StaticWatcher(load_manifest(manifest)).watch(state)


async def _bump_event(state: RunState, manifest: Path = MANIFEST) -> ChangeEvent:
    events = await _events(state, manifest)
    [event] = [e for e in events if e.change_id.endswith("/api-version-bump")]
    return event


def _scan(repo: Path, manifest: Path = MANIFEST) -> ImpactReport:
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> ImpactReport:
        event = await _bump_event(state, manifest)
        return await StaticAnalyst(load_spec(SPEC)).analyze(event, state)

    return asyncio.run(scenario())


# The stand-in sends what stripe-python 15.6.0 does, where the code sets no version.
ENV = {"PYTHONPATH": str(STAND_IN), "STAND_IN_API_VERSION": OLD}


def _run(repo: Path, manifest: Path = MANIFEST) -> tuple[RunState, Decision]:
    """Scan, plan, fix and verify the bump, then route it with `autonomy: pr`."""
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> RunState:
        event = await _bump_event(state, manifest)
        watched = state.model_copy(update={"events": await _events(state, manifest)})
        impact = await StaticAnalyst(load_spec(SPEC)).analyze(event, watched)
        plan = await StaticPlanner().plan(event, impact, state)
        patch = await StaticFixer().fix([plan], state)
        fixed = state.model_copy(
            update={"events": [event], "impacts": [impact], "plans": [plan], "patch": patch}
        )
        verifier = StaticVerifier(
            load_spec_document(SPEC),
            python=Path(sys.executable),
            env=ENV,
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


def test_a_model_service_that_is_down_makes_the_bump_a_draft(tmp_path: Path) -> None:
    """As in the first live run: every other change was read by the static scan only."""

    def down(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=400, model_name="m", body="DEGRADED")

    state, decision = _run(repo := _repo(tmp_path))
    assert decision.action == "pr"
    analyst = LLMAnalyst(load_spec(SPEC), model=FunctionModel(down), budget=RunBudget(1))

    async def scenario() -> RunState:
        fresh = RunState(repo=repo, workspace=repo)
        events = await _events(fresh)
        impacts = [await analyst.analyze(e, fresh) for e in events if e.change_id != BUMP]
        return state.model_copy(update={"events": events, "impacts": [*state.impacts, *impacts]})

    state = asyncio.run(scenario())
    failed = [i.change_id for i in state.impacts if i.llm_failed]
    [bump] = [d for d in route_all(state, "pr") if d.change_id == BUMP]

    assert failed
    assert BUMP not in failed
    assert (bump.action, bump.reasons[-1]) == ("draft_pr", UNCHECKED_REASON + ", ".join(failed))


def test_a_slow_model_is_asked_until_the_time_is_up_and_the_bump_is_a_draft(
    tmp_path: Path,
) -> None:
    """As in the live run of 2026-12-23, which waited two hours and opened nothing."""
    calls = 0

    async def slow(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        await asyncio.sleep(30)
        raise AssertionError("the request was not cut")

    state, _ = _run(repo := _repo(tmp_path))
    analyst = LLMAnalyst(
        load_spec(SPEC), model=FunctionModel(slow), budget=RunBudget(1, max_minutes=0.001)
    )

    async def scenario() -> RunState:
        fresh = RunState(repo=repo, workspace=repo)
        events = await _events(fresh)
        impacts = [await analyst.analyze(e, fresh) for e in events if e.change_id != BUMP]
        return state.model_copy(update={"events": events, "impacts": [*state.impacts, *impacts]})

    state = asyncio.run(scenario())
    others = [e.change_id for e in state.events if e.change_id != BUMP]
    [bump] = [d for d in route_all(state, "pr") if d.change_id == BUMP]

    assert calls == 1
    assert len(others) > 1
    assert (bump.action, bump.reasons[-1]) == ("draft_pr", UNCHECKED_REASON + ", ".join(others))
    assert "did not finish checking" in bump.reasons[-1]


# --- no version in the code: the locked stripe-python's --------------------------------

SDK = "15.6.0"  # sends OLD
UNSET = API_VERSION.replace(f'stripe.api_version = "{OLD}"\n', "")
UNSET_CLIENT = CLIENT.replace(", stripe_version=VERSION", "").replace(f'VERSION = "{OLD}"\n', "")


def test_with_no_version_set_the_sites_are_where_the_key_is_given(tmp_path: Path) -> None:
    impact = _scan(_repo(tmp_path, UNSET, locked=SDK))

    [site] = impact.call_sites
    assert (site.client, site.file, site.line, site.column) == (
        "stripe.api_key",
        "billing.py",
        5,
        1,
    )
    [note] = impact.notes
    assert note.startswith(
        f"the code sets no API version, so requests send {OLD}, the one stripe 15.6.0 "
        "(requirements.txt:1) sends."
    )
    assert "upgrading stripe no longer changes it" in note
    assert impact.unmovable_version is None


@pytest.mark.parametrize("locked", [None, "14.4.1", "16.0.0", "99.0.0"])
def test_no_site_when_the_sdk_sends_another_version(tmp_path: Path, locked: str | None) -> None:
    impact = _scan(_repo(tmp_path, UNSET, locked=locked))

    assert (impact.call_sites, impact.notes, impact.unmovable_version) == ([], [], None)


@pytest.mark.parametrize(
    ("billing", "after"),
    [
        (UNSET, API_VERSION.replace(OLD, NEW)),
        (UNSET_CLIENT, UNSET_CLIENT.replace('("x")', f'("x", stripe_version="{NEW}")')),
    ],
)
def test_a_pr_sets_the_version_the_tests_then_send(
    tmp_path: Path, billing: str, after: str
) -> None:
    repo = _repo(tmp_path, billing, locked=SDK)

    state, decision = _run(repo)

    assert (repo / "billing.py").read_text(encoding="utf-8") == after
    assert (repo / "requirements.txt").read_text(encoding="utf-8") == f"stripe=={SDK}\n"
    assert state.patch is not None
    assert [(o.status, o.detail) for o in state.patch.outcomes] == [
        ("applied", f"Stripe-Version set to {NEW}")
    ]
    assert _contract(state) == ("passed", f"1 requests matched the {NEW} spec", [])
    assert decision.action == "pr"


def test_a_version_set_but_never_sent_is_a_draft(tmp_path: Path) -> None:
    state, decision = _run(_repo(tmp_path, UNSET, test=MOCKED_TEST, locked=SDK))

    assert _contract(state)[0] == "passed"
    assert decision.action == "draft_pr"
    assert "no test request sent the new version" in decision.reasons[-1]


def test_a_place_left_without_a_version_fails_the_contract_check(tmp_path: Path) -> None:
    """The Verifier reads the source itself; it doesn't take the Fixer's word."""
    repo = _repo(tmp_path, UNSET, test=MOCKED_TEST, locked=SDK)
    state, _ = _run(repo)
    (repo / "billing.py").write_text(UNSET, encoding="utf-8")
    assert state.patch is not None

    verifier = StaticVerifier(load_spec_document(SPEC), python=Path(sys.executable), env=ENV)
    report = asyncio.run(verifier.verify(state.patch, state))

    contract = report.check("contract")
    assert contract is not None
    assert contract.details == ["billing.py:5 still sets no version for stripe.api_key"]


def test_a_test_asserting_the_sdks_version_is_updated(tmp_path: Path) -> None:
    test = (FIXTURES / "repos/stripe_sdk/tests/test_billing.py").read_text(encoding="utf-8")
    test += f'    assert route.calls[0].request.headers["Stripe-Version"] == "{OLD}"\n'
    state, decision = _run(_repo(tmp_path, UNSET, test=test, locked=SDK))

    assert state.patch is not None
    assert state.patch.test_expectations == {BUMP: ["tests/test_billing.py"]}
    assert decision.action == "pr"


def test_with_nowhere_to_set_it_the_change_is_an_issue(tmp_path: Path) -> None:
    """Stripe gets its key some other way, so no PR may claim the version moved."""
    billing = UNSET.replace('stripe.api_key = "x"\n', 'setattr(stripe, "api_key", "x")\n')

    state, decision = _run(_repo(tmp_path, billing, locked=SDK))

    assert state.patch is not None
    assert state.patch.diff == ""
    assert decision.action == "issue"
    [reason] = decision.reasons
    assert reason.endswith(f'set `stripe.api_version = "{NEW}"` by hand with the other changes')


@pytest.mark.parametrize(
    ("other", "why"),
    [
        (
            "12.5.0",
            "the locked stripe releases send different API versions "
            "(12.5.0 at examples/pyproject.toml:2, 15.6.0 at requirements.txt:1)",
        ),
        ("99.0.0", "stripe 99.0.0 is newer than"),
    ],
)
def test_files_that_disagree_make_the_change_an_issue(tmp_path: Path, other: str, why: str) -> None:
    """No PR may fix the rest for a version the repo may not send, or drop the bump
    without a word."""
    repo = _repo(tmp_path, UNSET, locked=SDK)
    (repo / "examples").mkdir()
    (repo / "examples/pyproject.toml").write_text(
        f'[project]\ndependencies = ["stripe=={other}"]\n', encoding="utf-8"
    )

    state, decision = _run(repo)

    assert state.patch is not None
    assert state.patch.diff == ""
    assert decision.action == "issue"
    [reason] = decision.reasons
    assert why in reason
    assert "examples/pyproject.toml:2" in reason
    assert reason.endswith(f'set `stripe.api_version = "{NEW}"` by hand with the other changes')


def test_files_that_disagree_on_other_versions_are_no_concern(tmp_path: Path) -> None:
    repo = _repo(tmp_path, UNSET, locked="12.5.0")
    (repo / "pyproject.toml").write_text(
        '[project]\ndependencies = ["stripe==14.4.1"]\n', encoding="utf-8"
    )

    impact = _scan(repo)

    assert (impact.call_sites, impact.notes, impact.unmovable_version) == ([], [], None)


def test_a_lock_alone_is_no_use_of_stripe(tmp_path: Path) -> None:
    impact = _scan(_repo(tmp_path, "def refund(payment_intent):\n    return {}\n", locked=SDK))

    assert (impact.call_sites, impact.unmovable_version) == ([], None)


def test_the_model_is_not_asked_for_calls_when_the_sdk_sets_the_version(tmp_path: Path) -> None:
    def refuse(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the model was called")

    state = RunState(repo=(repo := _repo(tmp_path, UNSET, locked=SDK)), workspace=repo)
    analyst = LLMAnalyst(load_spec(SPEC), model=FunctionModel(refuse), budget=RunBudget(1))

    async def scenario() -> ImpactReport:
        return await analyst.analyze(await _bump_event(state), state)

    assert [s.client for s in asyncio.run(scenario()).call_sites] == ["stripe.api_key"]


# --- an older version of the named release the bump starts from ------------------------

TO_DAHLIA = MANIFEST.with_name("stripe-2026-03-25.dahlia.yaml")
CLOVER, DAHLIA = "2025-11-17.clover", "2026-03-25.dahlia"
RAW = f"""\
import httpx


def refund(payment_intent):
    return httpx.post(
        "https://api.stripe.com/v1/refunds",
        data={{"payment_intent": payment_intent}},
        headers={{"Authorization": "Bearer x", "Stripe-Version": "{OLD}"}},
    ).json()
"""
RAW_CONSTANT = RAW.replace("import httpx\n", f'import httpx\n\nVERSION = "{OLD}"\n').replace(
    f'"Stripe-Version": "{OLD}"', '"Stripe-Version": VERSION'
)


@pytest.mark.parametrize("billing", [RAW, RAW_CONSTANT, API_VERSION, PER_CALL, CLIENT, OPTIONS])
def test_an_older_version_of_the_starting_release_moves_too(tmp_path: Path, billing: str) -> None:
    repo = _repo(tmp_path, billing.replace(OLD, CLOVER))

    state, decision = _run(repo, TO_DAHLIA)

    assert (repo / "billing.py").read_text(encoding="utf-8") == billing.replace(OLD, DAHLIA)
    assert state.patch is not None
    assert [o.status for o in state.patch.outcomes] == ["applied"]
    assert _contract(state) == ("passed", f"1 requests matched the {DAHLIA} spec", [])
    assert decision.action == "pr"


def _body(state: RunState, decision: Decision) -> str:
    decided = state.model_copy(update={"decisions": [decision]})
    [delivery] = asyncio.run(StaticLiaison().compose(decided))
    return delivery.body


def _intro(state: RunState, decision: Decision) -> str:
    return _body(state, decision).splitlines()[0]


def test_the_pr_never_names_a_version_the_code_did_not_have(tmp_path: Path) -> None:
    """As in the live run of 2026-12-24, whose PR named the version the release starts from."""
    state, decision = _run(_repo(tmp_path, API_VERSION.replace(OLD, DAHLIA)))

    body = _body(state, decision)

    assert decision.action == "pr"
    assert f"(was `{DAHLIA}`)" in body
    assert OLD not in body


@pytest.mark.parametrize(
    ("more", "named"),
    [
        ("", CLOVER),
        ('OTHER = {"Stripe-Version": "2025-09-30.clover"}\n', f"2025-09-30.clover and {CLOVER}"),
    ],
)
def test_an_imported_constant_moves_and_the_pr_names_its_version(
    tmp_path: Path, more: str, named: str
) -> None:
    """The codemod follows the import, which `registry detect` doesn't read."""
    billing = RAW.replace("import httpx\n", "import httpx\n\nfrom settings import VERSION\n")
    billing = billing.replace(f'"Stripe-Version": "{OLD}"', '"Stripe-Version": VERSION') + more
    repo = _repo(tmp_path, billing, other=("settings.py", f'VERSION = "{CLOVER}"\n'))

    state, decision = _run(repo, TO_DAHLIA)

    assert (repo / "settings.py").read_text(encoding="utf-8") == f'VERSION = "{DAHLIA}"\n'
    assert decision.action == "pr"
    assert f"from stripe API {named} to {DAHLIA}." in _intro(state, decision)


def test_an_sdk_that_sends_an_older_version_of_it_gets_the_new_one_set(tmp_path: Path) -> None:
    repo = _repo(tmp_path, UNSET, locked="14.0.0")  # sends CLOVER

    state, decision = _run(repo, TO_DAHLIA)

    assert (repo / "billing.py").read_text(encoding="utf-8") == API_VERSION.replace(OLD, DAHLIA)
    [impact] = state.impacts
    assert impact.code_versions == [CLOVER]
    assert f"requests send {CLOVER}, the one stripe 14.0.0" in impact.notes[0]
    assert decision.action == "pr"
    assert f"from stripe API {CLOVER} to {DAHLIA}." in _intro(state, decision)


def test_files_on_two_of_the_versions_both_move(tmp_path: Path) -> None:
    other = 'from stripe import StripeClient\n\nclient = StripeClient("x", stripe_version="{}")\n'
    billing = API_VERSION.replace(OLD, CLOVER)
    repo = _repo(tmp_path, billing, other=("other.py", other.format("2026-02-25.clover")))

    state, _ = _run(repo, TO_DAHLIA)

    assert state.impacts[0].code_versions == [CLOVER, "2026-02-25.clover"]
    assert (repo / "billing.py").read_text(encoding="utf-8") == API_VERSION.replace(OLD, DAHLIA)
    assert (repo / "other.py").read_text(encoding="utf-8") == other.format(DAHLIA)
    assert state.patch is not None
    assert [(o.file, o.status) for o in state.patch.outcomes] == [
        ("billing.py", "applied"),
        ("other.py", "applied"),
    ]


@pytest.mark.parametrize("version", ["2025-02-24.acacia", "2025-08-27.basil", "2026-04-22.dahlia"])
def test_a_version_the_release_does_not_list_stays(tmp_path: Path, version: str) -> None:
    impact = _scan(_repo(tmp_path, API_VERSION.replace(OLD, version)), TO_DAHLIA)

    assert (impact.call_sites, impact.notes) == ([], [])
    assert impact.code_versions == [version]


def test_only_the_bumps_report_names_the_codes_versions(tmp_path: Path) -> None:
    repo = _repo(tmp_path, API_VERSION.replace(OLD, CLOVER))
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> list[ImpactReport]:
        analyst = StaticAnalyst(load_spec(SPEC))
        return [await analyst.analyze(e, state) for e in await _events(state, TO_DAHLIA)]

    named = [r.change_id for r in asyncio.run(scenario()) if r.code_versions]
    assert named == [f"stripe/{DAHLIA}/api-version-bump"]


def test_a_request_that_still_sends_an_older_version_fails_by_its_name(tmp_path: Path) -> None:
    billing = API_VERSION.replace(OLD, CLOVER) + (
        "\n\nold = '.'.join(['2025-11-17', 'clover'])\nstripe.api_version = old\n"
    )

    state, decision = _run(_repo(tmp_path, billing), TO_DAHLIA)

    status, _, details = _contract(state)
    assert status == "failed"
    assert any(f"still sends Stripe-Version {CLOVER}" in d for d in details)
    assert decision.action == "issue"


def test_an_older_version_left_behind_fails_the_contract_check(tmp_path: Path) -> None:
    billing = API_VERSION.replace(OLD, CLOVER)
    repo = _repo(tmp_path, billing, test=MOCKED_TEST)
    state, _ = _run(repo, TO_DAHLIA)
    (repo / "billing.py").write_text(billing, encoding="utf-8")
    assert state.patch is not None

    verifier = StaticVerifier(load_spec_document(SPEC), python=Path(sys.executable), env=ENV)
    report = asyncio.run(verifier.verify(state.patch, state))

    contract = report.check("contract")
    assert contract is not None
    assert contract.details == [f"billing.py:6 still sets stripe.api_version to {CLOVER}"]


@pytest.mark.parametrize(
    ("billing", "locked"), [(API_VERSION.replace(OLD, CLOVER), None), (UNSET, "14.0.0")]
)
def test_a_test_asserting_an_older_version_is_updated(
    tmp_path: Path, billing: str, locked: str | None
) -> None:
    test = (FIXTURES / "repos/stripe_sdk/tests/test_billing.py").read_text(encoding="utf-8")
    test += f'    assert route.calls[0].request.headers["Stripe-Version"] == "{CLOVER}"\n'
    repo = _repo(tmp_path, billing, test=test, locked=locked)

    state, decision = _run(repo, TO_DAHLIA)

    assert (repo / "tests/test_billing.py").read_text(encoding="utf-8") == test.replace(
        CLOVER, DAHLIA
    )
    assert state.patch is not None
    assert list(state.patch.test_expectations.values()) == [["tests/test_billing.py"]]
    assert decision.action == "pr"


def test_files_that_lock_an_older_version_and_another_make_an_issue(tmp_path: Path) -> None:
    repo = _repo(tmp_path, UNSET, locked="14.0.0")
    (repo / "pyproject.toml").write_text(
        '[project]\ndependencies = ["stripe==12.5.0"]\n', encoding="utf-8"
    )

    impact = _scan(repo, TO_DAHLIA)

    assert impact.call_sites == []
    assert impact.unmovable_version is not None
    assert "send different API versions" in impact.unmovable_version


def test_a_pin_the_codemod_leaves_is_named_by_its_own_version(tmp_path: Path) -> None:
    pin = f'stripe.api_version = "{OLD}"'
    billing = API_VERSION.replace(pin, f'VERSION = stripe.api_version = "{CLOVER}"')

    state, decision = _run(_repo(tmp_path, billing), TO_DAHLIA)

    assert state.patch is not None
    assert [(o.status, o.detail) for o in state.patch.outcomes] == [
        ("unresolved", f"still sets {CLOVER}; change it by hand")
    ]
    assert decision.action == "issue"


def test_a_call_with_no_version_says_which_ones_were_looked_for(tmp_path: Path) -> None:
    billing = RAW.replace(f', "Stripe-Version": "{OLD}"', "")

    state, _ = _run(_repo(tmp_path, billing), TO_DAHLIA)

    assert state.patch is not None
    assert [(o.status, o.detail) for o in state.patch.outcomes] == [
        (
            "not_present",
            "no Stripe-Version 2026-02-25.clover (or an older version this release can start "
            "from) pinned in the code; nothing to bump",
        )
    ]


# --- a release the repo is already past ------------------------------------------------

RELEASES = sorted(MANIFEST.parent.glob("stripe-*.yaml"))
[STRIPE_PINS] = load_sdk_pins()


def test_the_scan_of_a_repo_past_a_release_finds_no_version_to_move(tmp_path: Path) -> None:
    impact = _scan(_repo(tmp_path, UNSET, locked="17.1.0"))

    assert (impact.call_sites, impact.unmovable_version) == ([], None)
    assert impact.code_versions == ["2026-11-18.endive"]


@pytest.mark.parametrize("billing", [RAW, API_VERSION], ids=["header", "api_version"])
@pytest.mark.parametrize("manifest", RELEASES, ids=lambda path: path.stem)
def test_no_bump_lowers_a_version(tmp_path: Path, manifest: Path, billing: str) -> None:
    """One file for each version stripe-python ever sent. A version's date is its order."""
    versions = [pin.api_version for pin in STRIPE_PINS.pins]
    repo = _repo(tmp_path, billing)
    files = {version: repo / f"billing_{n}.py" for n, version in enumerate(versions)}
    for version, path in files.items():
        path.write_text(billing.replace(OLD, version), encoding="utf-8")
    asyncio.run(run_git(["add", "-A"], cwd=repo))
    state = RunState(repo=repo, workspace=repo)

    async def fix() -> ChangeEvent:
        event = await _bump_event(state, manifest)
        impact = await StaticAnalyst(load_spec(SPEC)).analyze(event, state)
        await StaticFixer().fix([await StaticPlanner().plan(event, impact, state)], state)
        return event

    event = asyncio.run(fix())
    [bump] = event.transforms
    assert isinstance(bump, BumpVersionSpec)
    after = {
        version: next(v for v in versions if v in path.read_text(encoding="utf-8"))
        for version, path in files.items()
    }

    assert {v: new for v, new in after.items() if new != v} == dict.fromkeys(
        bump.from_versions, event.to_version
    )
    assert all(new[:10] >= version[:10] for version, new in after.items())


def test_a_newer_sdk_is_never_given_an_older_version(tmp_path: Path) -> None:
    """With no version in the code, a bump would set one: never below what the SDK sends."""
    repo = _repo(tmp_path, UNSET)
    for pin in STRIPE_PINS.pins:
        (repo / "requirements.txt").write_text(f"stripe=={pin.since}\n", encoding="utf-8")
        for manifest in RELEASES:
            sites = _scan(repo, manifest).call_sites
            to_version = manifest.stem.removeprefix("stripe-")
            assert not sites or to_version[:10] > pin.api_version[:10], (pin.since, to_version)
