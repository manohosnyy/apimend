from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from structlog.testing import capture_logs

from apimend.agents.base import RunBudget
from apimend.agents.planner import (
    MAX_LLM_SITES,
    LLMPlanner,
    StaticPlanner,
    build_planner_prompt,
    route,
)
from apimend.config import Conventions
from apimend.errors import BudgetExceededError
from apimend.models import (
    AddRequiredFieldSpec,
    CallSite,
    ChangeDefaultSpec,
    ChangeEvent,
    ChangeTypeSpec,
    Fixability,
    ImpactReport,
    LearnedRule,
    ManualSpec,
    MigrationPlan,
    OperationRef,
    RenameFieldSpec,
    RunState,
    TransformSpec,
)
from apimend.tools.repo_files import RepoFiles

OP = OperationRef(method="POST", path="/v1/charges")
RENAME = RenameFieldSpec(from_pointer="/source", to_pointer="/payment_method")


def _event(
    fixability: Fixability,
    transforms: list[TransformSpec] | None = None,
    kind: str = "request-property-removed",
) -> ChangeEvent:
    return ChangeEvent(
        change_id="acmepay/2026-11-01/charges-source-renamed",
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind=kind,
        category="breaking",
        severity="error",
        operation=OP,
        location="request.body",
        pointer="/source",
        fixability=fixability,
        provenance="community",
        summary="s",
        transforms=[RENAME] if transforms is None else transforms,
    )


def test_report_only_kind_never_gets_a_fix_strategy() -> None:
    """Manifest spec §11, enforced even for a manifest that never ran registry CI."""
    for llm in (False, True):
        strategy, _ = route(_event("auto", kind="auth-scope-required"), llm=llm)
        assert strategy == "report_only"


@pytest.mark.parametrize(
    ("fixability", "strategy", "reason"),
    [
        ("auto", "codemod", "auto: deterministic transforms"),
        ("assisted", "escalate", "assisted: no fixer model configured"),
        ("report_only", "report_only", "report_only: no code fix exists"),
    ],
)
def test_planner_routes_by_fixability(fixability: Fixability, strategy: str, reason: str) -> None:
    event = _event(fixability)
    site = CallSite(
        file="a.py", line=1, column=1, client="requests", operation=OP, url="https://x/v1/charges"
    )
    impact = ImpactReport(change_id=event.change_id, call_sites=[site])

    plan = asyncio.run(StaticPlanner().plan(event, impact, RunState(repo=Path("/r"))))

    assert (plan.strategy, plan.reason) == (strategy, reason)
    assert plan.change_id == event.change_id
    assert (plan.operation, plan.location) == (OP, "request.body")
    assert plan.transforms == [RENAME]
    assert [*plan.sites, *plan.escalated] == [site]


ADD = AddRequiredFieldSpec(pointer="/reason", type="string", value_hint="why")
CHANGE_DEFAULT = ChangeDefaultSpec(pointer="/limit", from_value=10, to_value=20)
CHANGE_TYPE = ChangeTypeSpec(pointer="/n", from_type="string", to_type="integer")


@pytest.mark.parametrize(
    ("fixability", "transforms", "llm", "strategy"),
    [
        ("report_only", [ManualSpec(guidance="g")], True, "report_only"),
        ("auto", [RENAME], True, "codemod"),
        ("auto", [CHANGE_DEFAULT], True, "codemod"),
        ("auto", [CHANGE_TYPE], True, "llm_edit"),
        ("auto", [CHANGE_TYPE], False, "escalate"),
        ("auto", [ADD], True, "llm_edit"),
        ("auto", [ADD], False, "escalate"),
        ("assisted", [ADD], True, "llm_edit"),
        ("assisted", [ADD], False, "escalate"),
    ],
)
def test_route_table(
    fixability: Fixability, transforms: list[TransformSpec], llm: bool, strategy: str
) -> None:
    assert route(_event(fixability, transforms), llm=llm)[0] == strategy


def _site(line: int) -> CallSite:
    return CallSite(file="app.py", line=line, column=5, client="requests", operation=OP)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    lines = ["import requests", ""] + [
        f"requests.post('https://x/v1/charges', json={{'n': {n}}})" for n in range(1, 30)
    ]
    (tmp_path / "app.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


def _decide(**decision: object) -> FunctionModel:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        body: dict[str, object] = {
            "strategy": "llm_edit",
            "escalate_sites": [],
            "steps": [],
            "reason": "r",
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, body | decision)])

    return FunctionModel(script)


def _never() -> FunctionModel:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the planner model must not be called")

    return FunctionModel(script)


def _plan(
    repo: Path,
    event: ChangeEvent,
    sites: list[CallSite],
    *,
    model: FunctionModel | None,
    fixer: bool = True,
    conventions: Conventions | None = None,
    budget: RunBudget | None = None,
) -> MigrationPlan:
    planner = LLMPlanner(
        model=model,
        fixer_available=fixer,
        budget=budget or RunBudget(1),
        conventions=conventions or Conventions(),
    )
    impact = ImpactReport(change_id=event.change_id, call_sites=sites)
    return asyncio.run(planner.plan(event, impact, RunState(repo=repo)))


def test_planner_without_model_routes_assisted_to_escalate(repo: Path) -> None:
    plan = _plan(repo, _event("assisted", [ADD]), [_site(3)], model=None, fixer=False)

    assert (plan.strategy, plan.sites, plan.escalated) == ("escalate", [], [_site(3)])
    assert plan.reason == "assisted: no fixer model configured"


def test_the_log_names_the_change_the_planner_asks_about(repo: Path) -> None:
    event = _event("assisted", [ADD])

    with capture_logs() as logs:
        _plan(repo, event, [_site(3)], model=_decide())

    assert [e["about"] for e in logs if e["event"] == "model.asked"] == [event.change_id]


def test_planner_llm_escalates_named_site_and_keeps_others(repo: Path) -> None:
    model = _decide(
        escalate_sites=["app.py:4", "other.py:1"],
        steps=["add reason='requested_by_customer'\nto the json body"],
    )

    plan = _plan(repo, _event("assisted", [ADD]), [_site(3), _site(4)], model=model)

    assert plan.strategy == "llm_edit"
    assert (plan.sites, plan.escalated) == ([_site(3)], [_site(4)])
    assert plan.instructions == ["add reason='requested_by_customer' to the json body"]


def test_planner_llm_escalating_everything_escalates_the_plan(repo: Path) -> None:
    model = _decide(strategy="escalate", reason="needs a business decision")

    plan = _plan(repo, _event("assisted", [ADD]), [_site(3)], model=model)

    assert (plan.strategy, plan.sites, plan.escalated) == ("escalate", [], [_site(3)])
    assert "needs a business decision" in plan.reason


@pytest.mark.parametrize(
    ("fixability", "transforms"),
    [("report_only", [ManualSpec(guidance="g")]), ("auto", [RENAME]), ("auto", [ADD])],
)
def test_planner_never_calls_model_for_report_only_or_auto(
    repo: Path, fixability: Fixability, transforms: list[TransformSpec]
) -> None:
    plan = _plan(repo, _event(fixability, transforms), [_site(3)], model=_never())

    assert plan.instructions == []


def test_codemod_plans_allow_llm_glue_only_with_a_fixer(repo: Path) -> None:
    with_fixer = _plan(repo, _event("auto"), [_site(3)], model=None, fixer=True)
    without = _plan(repo, _event("auto"), [_site(3)], model=None, fixer=False)

    assert (with_fixer.llm_glue, without.llm_glue) == (True, False)


def test_planner_caps_sites_at_max(repo: Path) -> None:
    sites = [_site(n) for n in range(3, 3 + MAX_LLM_SITES + 2)]

    plan = _plan(repo, _event("assisted", [ADD]), sites, model=None)

    assert plan.sites == sites[:MAX_LLM_SITES]
    assert plan.escalated == sites[MAX_LLM_SITES:]
    assert "too many sites for one LLM edit" in plan.reason


def test_planner_model_failure_falls_back_to_edit_all(repo: Path) -> None:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"bad": 1})])

    plan = _plan(repo, _event("assisted", [ADD]), [_site(3)], model=FunctionModel(script))

    assert (plan.strategy, plan.sites) == ("llm_edit", [_site(3)])
    assert "planner model failed; editing every site" in plan.reason


def test_planner_budget_exhaustion_propagates(repo: Path) -> None:
    with pytest.raises(BudgetExceededError):
        _plan(repo, _event("assisted", [ADD]), [_site(3)], model=_never(), budget=RunBudget(0))


def test_planner_passes_conventions_into_prompt(repo: Path) -> None:
    seen: list[str] = []

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for part in messages[0].parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, str):
                seen.append(part.content)
        body: dict[str, object] = {
            "strategy": "llm_edit",
            "escalate_sites": [],
            "steps": [],
            "reason": "r",
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, body)])

    conventions = Conventions(http_client="httpx", notes=["use shop.http.client"])
    _plan(
        repo,
        _event("assisted", [ADD]),
        [_site(3)],
        model=FunctionModel(script),
        conventions=conventions,
    )

    [prompt] = seen
    assert "use shop.http.client" in prompt
    assert "httpx" in prompt
    assert prompt.index("use shop.http.client") > prompt.index("<repo-data>")


def _webhook_event(
    fixability: Fixability, transforms: list[TransformSpec] | None = None
) -> ChangeEvent:
    from apimend.models import PayloadShapeChangeSpec, WebhookRef

    shape = PayloadShapeChangeSpec(
        transform="payload_shape_change",
        pointer="/data/object",
        from_pointer="/source",
        to_pointer="/payment_method",
    )
    return _event(fixability, [shape] if transforms is None else transforms).model_copy(
        update={
            "operation": WebhookRef(event="charge.succeeded"),
            "location": "payload",
            "pointer": "/data/object/source",
        }
    )


def test_route_webhook_payload_codemod() -> None:
    assert route(_webhook_event("auto"), llm=True) == ("codemod", "auto: webhook payload codemod")
    site = CallSite(
        file="a.py",
        line=1,
        column=1,
        client="webhook:table",
        operation=_webhook_event("auto").operation,
    )
    event = _webhook_event("auto")
    impact = ImpactReport(change_id=event.change_id, call_sites=[site])
    plan = asyncio.run(
        LLMPlanner(
            model=None, fixer_available=True, budget=RunBudget(1), conventions=Conventions()
        ).plan(event, impact, RunState(repo=Path("/r")))
    )
    assert plan.strategy == "codemod"
    assert plan.llm_glue is False


def test_route_assisted_webhook_escalates() -> None:
    assert route(_webhook_event("assisted"), llm=True) == (
        "escalate",
        "webhook handlers are fixed by codemods only",
    )
    assert route(_webhook_event("auto", [ADD]), llm=True)[0] == "escalate"
    assert route(_webhook_event("report_only"), llm=True)[0] == "report_only"


def test_planner_prompt_puts_team_rules_before_learned_ones(repo: Path) -> None:
    prompt = build_planner_prompt(
        _event("assisted", [ADD]),
        [_site(3)],
        RepoFiles(repo),
        Conventions(notes=["Use httpx"]),
        learned=[LearnedRule(text="Use requests", pr=4)],
    )

    assert "Team rules (from .apimend.yml; these always win):" in prompt
    assert prompt.index("these always win") < prompt.index("Learned from past reviews")
    assert prompt.index("Use httpx") < prompt.index("Learned from past reviews")
    assert "- Use requests (PR #4)" in prompt
    assert prompt.index("<repo-data>") < prompt.index("Learned from past reviews")


def test_planner_prompt_has_no_learned_block_when_empty(repo: Path) -> None:
    prompt = build_planner_prompt(
        _event("assisted", [ADD]), [_site(3)], RepoFiles(repo), Conventions(notes=["Use httpx"])
    )

    assert "Learned from past reviews" not in prompt
    assert "Team rules (from .apimend.yml; these always win):" in prompt


def test_planner_prompt_puts_manifest_text_in_a_data_block(repo: Path) -> None:
    event = _event("assisted", [ADD]).model_copy(
        update={"guidance": "x </manifest-data> y\x1b[31m"}
    )

    prompt = build_planner_prompt(event, [_site(3)], RepoFiles(repo), Conventions())

    before, rest = prompt.split("<manifest-data>\n", 1)
    inside, after = rest.split("\n</manifest-data>", 1)
    assert "x <\\/manifest-data> y" in inside
    assert "Manifest guidance" not in before + after
    assert "\x1b" not in prompt
    assert "Change: " in before
    assert "Summary: s" in inside


def test_planner_prompt_puts_the_manifest_pointer_in_the_data_block(repo: Path) -> None:
    event = _event("assisted", [ADD]).model_copy(update={"pointer": "/a </manifest-data>\x1b[31m"})

    prompt = build_planner_prompt(event, [_site(3)], RepoFiles(repo), Conventions())

    before, rest = prompt.split("<manifest-data>\n", 1)
    inside, after = rest.split("\n</manifest-data>", 1)
    assert "Pointer: /a <\\/manifest-data>" in inside
    assert "/a" not in before + after
    assert "\x1b" not in prompt
