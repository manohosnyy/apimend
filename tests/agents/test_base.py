from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import cast

import pytest
from pydantic import BaseModel, Field
from pydantic_ai import (
    Agent,
    ModelAPIError,
    ModelHTTPError,
    ModelRetry,
    Tool,
    UsageLimitExceeded,
)
from pydantic_ai.exceptions import ModelEmptyResponseError, ModelInvalidResponseError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from structlog.testing import capture_logs

from apimend.agents.base import (
    OUTPUT_RETRIES,
    TOOL_RETRIES,
    RunBudget,
    build_model,
    make_agent,
    model_facing_schema,
    resolve_model,
    run_structured,
)
from apimend.config import ApimendConfig
from apimend.errors import (
    AgentError,
    BudgetExceededError,
    ConfigError,
    ModelUnavailableError,
    TimeLimitExceededError,
)


class Answer(BaseModel):
    value: int


def _output(info: AgentInfo, args: dict[str, object]) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])


def _config(**models: str) -> ApimendConfig:
    return ApimendConfig.model_validate({"models": models})


def test_resolve_model_precedence() -> None:
    both = _config(default="openai:a", analyst="anthropic:b")
    assert resolve_model("analyst", both, override="openai:c") == "openai:c"
    assert resolve_model("analyst", both) == "anthropic:b"
    assert resolve_model("fixer", both) == "openai:a"
    assert resolve_model("analyst", ApimendConfig()) is None


def test_resolve_model_rejects_malformed_override() -> None:
    with pytest.raises(ConfigError, match="provider:model"):
        resolve_model("analyst", ApimendConfig(), override="gpt-5")


def test_build_model_passes_models_through() -> None:
    model = TestModel()
    assert build_model(model) is model


def test_build_model_unknown_provider_is_a_config_error() -> None:
    with pytest.raises(ConfigError, match="nope:x"):
        build_model("nope:x")


@pytest.mark.parametrize(
    ("model", "env"),
    [
        ("openai:gpt-5.2", "OPENAI_API_KEY"),
        ("anthropic:claude-x", "ANTHROPIC_API_KEY"),
        ("google:gemini-flash", "GOOGLE_API_KEY"),
        ("groq:openai/gpt-oss-120b", "GROQ_API_KEY"),
    ],
)
def test_build_model_without_api_key_is_a_config_error(
    monkeypatch: pytest.MonkeyPatch, model: str, env: str
) -> None:
    """Every provider extra apimend ships is installed in dev and names its key."""
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match=env):
        build_model(model)


def test_make_agent_sets_name_and_retries() -> None:
    calls = 0

    def invalid(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        return _output(info, {"value": "not a number"})

    agent = make_agent(
        role="analyst",
        model=FunctionModel(invalid),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
    )
    assert agent.name == "apimend-analyst"
    with pytest.raises(AgentError):
        asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(1)))
    assert calls == 1 + OUTPUT_RETRIES


def test_run_structured_returns_output_and_records_usage() -> None:
    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return _output(info, {"value": 7})

    agent = make_agent(
        role="analyst",
        model=FunctionModel(answer),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
    )
    budget = RunBudget(1)
    assert asyncio.run(run_structured(agent, "q", deps=None, budget=budget)) == Answer(value=7)
    assert budget.unpriced_runs == 1  # FunctionModel reports no cost


def test_budget_records_known_cost() -> None:
    budget = RunBudget(Decimal("1.00"))
    usage = RunUsage(requests=1)
    usage.cost = Decimal("0.75")
    budget.record(usage)
    assert budget.spent == Decimal("0.75")
    assert budget.remaining() == Decimal("0.25")
    assert budget.limits(5).cost_limit == Decimal("0.25")


def test_budget_counts_unpriced_runs() -> None:
    budget = RunBudget(1)
    with capture_logs() as logs:
        budget.record(RunUsage(requests=2))
        budget.record(RunUsage(requests=1))
        budget.record(RunUsage())  # no requests: nothing to price
    assert budget.unpriced_runs == 2
    assert budget.spent == 0
    assert [e["event"] for e in logs].count("budget.cost_unknown") == 1


def test_budget_exhausted_before_run_raises() -> None:
    calls = 0

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        return _output(info, {"value": 1})

    agent = make_agent(
        role="analyst",
        model=FunctionModel(answer),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
    )
    with pytest.raises(BudgetExceededError):
        asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(0)))
    assert calls == 0


def test_request_limit_is_an_agent_error() -> None:
    def ping() -> str:
        """Ping."""
        return "pong"

    def loop(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("ping", {})])

    agent = make_agent(
        role="analyst",
        model=FunctionModel(loop),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
        tools=[Tool(ping, takes_ctx=False)],
    )
    with pytest.raises(AgentError, match="request limit"):
        asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(1), request_limit=3))


def test_a_tool_that_keeps_failing_is_named_in_the_error() -> None:
    """Found on the charge-lookup eval: an edit refused three times in a row was
    reported as "no valid structured output", hiding the cause."""

    def edit_file() -> str:
        """Edit."""
        raise ModelRetry("outside what this change may edit")

    def call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("edit_file", {})])

    agent = make_agent(
        role="fixer",
        model=FunctionModel(call),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
        tools=[Tool(edit_file, takes_ctx=False)],
    )
    with pytest.raises(AgentError) as info:
        asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(1)))
    assert str(info.value) == (
        f"apimend-fixer: tool edit_file failed {TOOL_RETRIES + 1} times in a row"
    )


def test_model_http_error_message_has_no_body() -> None:
    def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=500, model_name="m", body="sk-live-secret")

    agent = make_agent(
        role="analyst",
        model=FunctionModel(fail),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
    )
    with capture_logs() as logs, pytest.raises(AgentError) as info:
        asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(1)))
    assert "500" in str(info.value)
    assert "sk-live-secret" not in str(info.value)
    assert "sk-live-secret" not in repr(logs)


def _raising(error: Exception) -> FunctionModel:
    def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise error

    return FunctionModel(fail)


@pytest.mark.parametrize("status", [401, 402, 403, 404, 408, 410, 429, 500, 502, 503, 529])
def test_a_provider_error_is_not_the_models_failure(status: int) -> None:
    error = ModelHTTPError(status_code=status, model_name="m", body="sk-live-secret")
    budget = RunBudget(1)

    with pytest.raises(ModelUnavailableError) as info:
        asyncio.run(run_structured(_agent_for(_raising(error)), "q", deps=None, budget=budget))

    assert str(info.value) == f"apimend-analyst: model request failed: HTTP {status}"
    assert budget.interruptions == [str(info.value)]


def test_a_connection_error_is_not_the_models_failure() -> None:
    error = ModelAPIError(model_name="m", message="Connection error to sk-live-secret")
    budget = RunBudget(1)

    with pytest.raises(ModelUnavailableError) as info:
        asyncio.run(run_structured(_agent_for(_raising(error)), "q", deps=None, budget=budget))

    assert str(info.value) == "apimend-analyst: model request failed: ModelAPIError"
    assert budget.interruptions == [str(info.value)]


@pytest.mark.parametrize("error", [ModelEmptyResponseError, ModelInvalidResponseError])
def test_a_200_without_an_answer_in_it_is_not_the_models_failure(
    error: type[ModelEmptyResponseError | ModelInvalidResponseError],
) -> None:
    """A gateway can report its own error with HTTP 200, or send a completion with no
    choices. pydantic-ai also calls these unexpected model behavior."""
    budget = RunBudget(1)
    broken = error("m", "no choices", body={"error": "sk-live-secret"})

    with pytest.raises(ModelUnavailableError) as info:
        asyncio.run(run_structured(_agent_for(_raising(broken)), "q", deps=None, budget=budget))

    assert str(info.value) == f"apimend-analyst: model request failed: {error.__name__}"
    assert budget.interruptions == [str(info.value)]


def test_groqs_token_limit_is_not_the_models_failure() -> None:
    """Groq answers 413, not 429, when one request is over the account's tokens a minute."""
    error = ModelHTTPError(
        status_code=413,
        model_name="m",
        body={"error": {"message": "Request too large", "code": "rate_limit_exceeded"}},
    )
    budget = RunBudget(1)

    with pytest.raises(ModelUnavailableError) as info:
        asyncio.run(run_structured(_agent_for(_raising(error)), "q", deps=None, budget=budget))

    assert str(info.value) == (
        "apimend-analyst: model request failed: HTTP 413 (over the account's token limit)"
    )
    assert budget.interruptions == [str(info.value)]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        # NVIDIA, 2026-12-20: every request to a model that was down
        ({"detail": "Function id 'x': DEGRADED function cannot be invoked"}, "the model is down"),
        ("DEGRADED function cannot be invoked", "the model is down"),
        # Anthropic: an empty balance, then a spend limit the account's owner set
        (
            {"error": {"message": "Your credit balance is too low to access the Anthropic API."}},
            "no credit left",
        ),
        (
            {"error": {"message": "You have reached your specified API usage limits."}},
            "the account's spend limit is reached",
        ),
        # Google: a wrong key
        ([{"error": {"details": [{"reason": "API_KEY_INVALID"}]}}], "the API key is not valid"),
    ],
)
def test_a_bad_request_that_the_provider_blames_on_itself_or_the_account(
    body: object, reason: str
) -> None:
    error = ModelHTTPError(status_code=400, model_name="m", body=body)
    budget = RunBudget(1)

    with pytest.raises(ModelUnavailableError) as info:
        asyncio.run(run_structured(_agent_for(_raising(error)), "q", deps=None, budget=budget))

    assert str(info.value) == f"apimend-analyst: model request failed: HTTP 400 ({reason})"
    assert budget.interruptions == [str(info.value)]


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_request_the_provider_rejects_stays_the_models_failure(status: int) -> None:
    error = ModelHTTPError(status_code=status, model_name="m", body={"error": "sk-live-secret"})
    budget = RunBudget(1)

    with pytest.raises(AgentError) as info:
        asyncio.run(run_structured(_agent_for(_raising(error)), "q", deps=None, budget=budget))

    assert not isinstance(info.value, ModelUnavailableError)
    assert str(info.value) == f"apimend-analyst: model request failed: HTTP {status}"
    assert budget.interruptions == []


def test_a_run_the_budget_stops_is_recorded_as_interrupted() -> None:
    over = UsageLimitExceeded("Exceeded the `cost_limit` of 1 (`usage.cost`=2)")
    stopped, refused = RunBudget(1), RunBudget(0)

    for budget in (stopped, refused):
        with pytest.raises(BudgetExceededError) as info:
            asyncio.run(run_structured(_agent_for(_raising(over)), "q", deps=None, budget=budget))
        assert budget.interruptions == [str(info.value)]


def test_a_request_is_cut_when_the_time_is_up_and_no_other_is_sent() -> None:
    calls = 0

    async def hang(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        await asyncio.sleep(30)
        raise AssertionError("the request was not cut")

    budget = RunBudget(1, max_minutes=0.001)
    for _ in range(2):  # the second run is refused before it asks
        with pytest.raises(TimeLimitExceededError) as info:
            asyncio.run(
                run_structured(_agent_for(FunctionModel(hang)), "q", deps=None, budget=budget)
            )
        assert str(info.value) == "LLM time limit for this run is used up (0.001 min)"

    assert calls == 1
    assert budget.seconds_left() == 0
    assert budget.interruptions == ["LLM time limit for this run is used up (0.001 min)"] * 2


def test_waiting_for_the_model_adds_up_over_a_run() -> None:
    async def slow(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(0.05)
        return _output(info, {"value": 1})

    budget = RunBudget(1, max_minutes=1)
    assert budget.seconds_left() == 60
    left: list[float] = []
    for _ in range(2):
        asyncio.run(run_structured(_agent_for(FunctionModel(slow)), "q", deps=None, budget=budget))
        seconds = budget.seconds_left()
        assert seconds is not None
        left.append(seconds)

    assert left[0] <= 59.96
    assert left[1] <= left[0] - 0.04


def test_time_in_a_tool_does_not_count_and_a_tool_is_never_cut() -> None:
    """Only a request is: a Fixer tool stopped half-way would leave half an edit."""
    finished: list[bool] = []

    def edit() -> str:
        """Edit."""
        time.sleep(0.3)
        finished.append(True)
        return "done"

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("edit", {})])
        return _output(info, {"value": 4})

    agent = make_agent(
        role="fixer",
        model=FunctionModel(script),
        output_type=Answer,
        deps_type=type(None),
        instructions="a",
        tools=[Tool(edit, takes_ctx=False)],
    )
    budget = RunBudget(1, max_minutes=0.2 / 60)

    assert asyncio.run(run_structured(agent, "q", deps=None, budget=budget)) == Answer(value=4)
    assert finished == [True]
    assert budget.interruptions == []


def test_a_timeout_of_the_providers_own_is_not_the_time_limit() -> None:
    budget = RunBudget(1, max_minutes=1)

    with pytest.raises(TimeoutError):
        asyncio.run(
            run_structured(_agent_for(_raising(TimeoutError())), "q", deps=None, budget=budget)
        )

    assert budget.interruptions == []


def test_without_max_minutes_a_run_has_no_time_limit() -> None:
    budget = RunBudget(1)

    asyncio.run(run_structured(_agent_for(_failing_first([])[0]), "q", deps=None, budget=budget))

    assert budget.seconds_left() is None


def test_each_question_is_logged_with_its_subject_and_the_time_left() -> None:
    budget = RunBudget(1, max_minutes=30)
    agent = _agent_for(_failing_first([])[0])

    with capture_logs() as logs:
        asyncio.run(
            run_structured(agent, "PROMPT-7c1", deps=None, budget=budget, about="stripe/x/y")
        )

    asked = [e for e in logs if e["event"] == "model.asked"]
    assert asked == [
        {
            "event": "model.asked",
            "log_level": "info",
            "logger": "apimend.agents.base",
            "agent": "apimend-analyst",
            "about": "stripe/x/y",
            "minutes_left": 30.0,
        }
    ]
    assert "PROMPT-7c1" not in repr(logs)


def test_a_question_without_a_subject_or_a_time_limit_logs_neither() -> None:
    with capture_logs() as logs:
        asyncio.run(
            run_structured(_agent_for(_failing_first([])[0]), "q", deps=None, budget=RunBudget(1))
        )

    [asked] = [e for e in logs if e["event"] == "model.asked"]
    assert set(asked) == {"event", "log_level", "logger", "agent"}


@pytest.mark.parametrize(
    "budget", [RunBudget(0), RunBudget(1, max_minutes=0)], ids=["money", "time"]
)
def test_a_question_the_budget_refuses_is_not_logged_as_asked(budget: RunBudget) -> None:
    with capture_logs() as logs, pytest.raises(BudgetExceededError):
        asyncio.run(
            run_structured(_agent_for(_failing_first([])[0]), "q", deps=None, budget=budget)
        )

    assert "model.asked" not in [e["event"] for e in logs]


def test_an_answer_the_model_gets_wrong_is_not_an_interruption() -> None:
    def text(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("value is 3")])

    budget = RunBudget(1)
    with pytest.raises(AgentError) as info:
        asyncio.run(run_structured(_agent_for(FunctionModel(text)), "q", deps=None, budget=budget))

    assert not isinstance(info.value, ModelUnavailableError)
    assert budget.interruptions == []


def test_plain_text_answer_is_retried_not_accepted() -> None:
    def text(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("value is 3")])

    agent = make_agent(
        role="analyst",
        model=FunctionModel(text),
        output_type=Answer,
        deps_type=type(None),
        instructions="answer",
    )
    with pytest.raises(AgentError):
        asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(1)))


def _parse_failed(text: str = "I think it is five") -> ModelHTTPError:
    """Groq's 400 when a model answers in prose instead of calling the output tool."""
    return ModelHTTPError(
        status_code=400,
        model_name="m",
        body={
            "error": {
                "message": "Parsing failed. The model generated output that could not be parsed.",
                "type": "invalid_request_error",
                "code": "output_parse_failed",
                "failed_generation": text,
            }
        },
    )


def _failing_first(errors: list[ModelHTTPError]) -> tuple[FunctionModel, list[int]]:
    """Raises `errors` in order, then answers; also counts requests."""
    pending = list(errors)
    calls = [0]

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls[0] += 1
        if pending:
            raise pending.pop(0)
        return _output(info, {"value": 5})

    return FunctionModel(script), calls


def _agent_for(model: FunctionModel) -> Agent[None, Answer]:
    return make_agent(
        role="analyst", model=model, output_type=Answer, deps_type=type(None), instructions="a"
    )


def test_output_parse_failure_is_retried_as_invalid_output() -> None:
    model, calls = _failing_first([_parse_failed()])

    result = asyncio.run(run_structured(_agent_for(model), "q", deps=None, budget=RunBudget(1)))

    assert result == Answer(value=5)
    assert calls[0] == 2


def test_repeated_output_parse_failures_use_up_output_retries() -> None:
    model, calls = _failing_first([_parse_failed()] * 10)

    with pytest.raises(AgentError, match="no valid structured output"):
        asyncio.run(run_structured(_agent_for(model), "q", deps=None, budget=RunBudget(1)))
    assert calls[0] == 1 + OUTPUT_RETRIES


def test_other_bad_requests_are_not_retried() -> None:
    other = ModelHTTPError(
        status_code=400,
        model_name="m",
        body={"error": {"type": "invalid_request_error", "code": "context_length_exceeded"}},
    )
    model, calls = _failing_first([other])

    with pytest.raises(AgentError, match="HTTP 400"):
        asyncio.run(run_structured(_agent_for(model), "q", deps=None, budget=RunBudget(1)))
    assert calls[0] == 1


class Symbol(BaseModel):
    path: str = Field(pattern=r"^[a-z]+(\.[a-z]+)+$", max_length=20)
    note: str = Field(max_length=30)


def _strings(schema: object) -> list[dict[str, object]]:
    """Every node of a JSON schema that constrains a string."""
    found: list[dict[str, object]] = []
    if isinstance(schema, dict):
        node = cast("dict[str, object]", schema)
        if node.get("type") == "string":
            found.append(node)
        for value in node.values():
            found += _strings(value)
    elif isinstance(schema, list):
        for value in cast("list[object]", schema):
            found += _strings(value)
    return found


def test_model_facing_schema_drops_length_limits_beside_a_pattern() -> None:
    # NVIDIA's guided decoding cannot compile a regex and a length limit on one string
    # ("Unable to determine if regex is empty"), so neither may reach a model together.
    schema = Symbol.model_json_schema()

    sent = model_facing_schema(schema)

    path, note = (sent["properties"][k] for k in ("path", "note"))  # type: ignore[index]
    assert path == {"pattern": r"^[a-z]+(\.[a-z]+)+$", "title": "Path", "type": "string"}
    assert note["maxLength"] == 30  # a limit without a pattern stays
    assert schema["properties"]["path"]["maxLength"] == 20  # the input is not changed


def test_the_model_never_sees_a_pattern_with_a_length_limit_but_the_answer_is_checked() -> None:
    seen: list[dict[str, object]] = []
    answers: list[dict[str, object]] = [
        {"path": "a." + "b" * 30, "note": "x"},
        {"path": "a.b", "note": "x"},
    ]

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(info.output_tools[0].parameters_json_schema)
        return _output(info, answers.pop(0))

    agent = make_agent(
        role="watcher",
        model=FunctionModel(answer),
        output_type=Symbol,
        deps_type=type(None),
        instructions="a",
    )
    result = asyncio.run(run_structured(agent, "q", deps=None, budget=RunBudget(1)))

    assert result == Symbol(path="a.b", note="x")  # the 32-character path was retried
    assert len(seen) == 2
    for schema in seen:
        assert not [s for s in _strings(schema) if "pattern" in s and "maxLength" in s]


def test_watcher_output_schema_reaches_models_without_a_pattern_and_length_pair() -> None:
    from apimend.agents.watcher import WatcherOutput

    original = _strings(WatcherOutput.model_json_schema())
    assert [s for s in original if "pattern" in s and "maxLength" in s]  # RenameSymbol, headers

    sent = _strings(model_facing_schema(WatcherOutput.model_json_schema()))
    assert not [s for s in sent if "pattern" in s and ("maxLength" in s or "minLength" in s)]
    assert sum("pattern" in s for s in sent) == sum("pattern" in s for s in original)
