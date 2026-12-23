"""Agent factory: per-role model resolution, structured-output retries, run budget.

The only module that turns a `provider:model` string into a model (design doc §6,
CLAUDE.md hard rule 5). Other modules type model parameters as `ModelSpec` and never
import `pydantic_ai.models` or a provider SDK.
"""

from __future__ import annotations

import asyncio
import re
import time
import warnings
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from importlib import resources
from typing import TypeVar, cast

from pydantic_ai import (
    Agent,
    CostNotFoundWarning,
    ModelAPIError,
    ModelHTTPError,
    Tool,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UserError,
)
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models import Model, ModelRequestParameters, infer_model
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage, UsageLimits

from apimend.config import ApimendConfig, ModelRole
from apimend.errors import (
    AgentError,
    ApimendError,
    BudgetExceededError,
    ConfigError,
    ModelUnavailableError,
    TimeLimitExceededError,
)
from apimend.log import get_logger

_log = get_logger("apimend.agents.base")

ModelSpec = Model | str
DepsT = TypeVar("DepsT")
OutputT = TypeVar("OutputT")
ErrorT = TypeVar("ErrorT", bound=ApimendError)

OUTPUT_RETRIES = 2
TOOL_RETRIES = 2
DEFAULT_REQUEST_LIMIT = 30
# pydantic-ai's message when one tool raised ModelRetry more often than its retries
# allow. Only a plain identifier is taken from it.
_TOOL_RETRIES_USED = re.compile(r"Tool '([a-z_]{1,40})' exceeded max retries count")
# The cost limit is checked before each request against the cost so far, so a single
# request must stay bounded too (repo content flows into it).
MAX_REQUEST_INPUT_TOKENS = 150_000
# HTTP statuses that say the provider didn't serve the request: the account or its key was
# refused, the model is gone, a limit was hit. Every 5xx counts too. A 400, 413 or 422 is
# about the request itself, so it stays the model's failure, unless its body says otherwise.
_NOT_SERVED = frozenset({401, 402, 403, 404, 408, 410, 429})
# NVIDIA says so for a model that is down, Anthropic for an empty balance or a spend limit,
# Google for a wrong key, and Groq for a request over the account's tokens a minute.
_NOT_SERVED_BODIES = {
    (400, "DEGRADED"): "the model is down",
    (400, "credit balance is too low"): "no credit left",
    (400, "You have reached your specified"): "the account's spend limit is reached",
    (400, "API_KEY_INVALID"): "the API key is not valid",
    (413, "rate_limit_exceeded"): "over the account's token limit",
}
_MODEL_STRING = re.compile(r"^[A-Za-z0-9_-]+:\S+$")
_PROMPT_NAME = re.compile(r"^[a-z_]+$")


def resolve_model(
    role: ModelRole, config: ApimendConfig, override: str | None = None
) -> str | None:
    """`override`, else `models.<role>`, else `models.default`, else None (no LLM)."""
    if override is not None:
        if not _MODEL_STRING.match(override):
            raise ConfigError(f"model {override!r} must be written as provider:model")
        return override
    return config.models.get(role) or config.models.get("default")


def build_model(spec: ModelSpec) -> Model:
    """A `Model` for `spec`. Every reason a model can't be built is a `ConfigError`."""
    if isinstance(spec, Model):
        return spec
    provider = spec.split(":", 1)[0]
    try:
        return infer_model(spec)
    except ImportError as exc:
        raise ConfigError(
            f"model {spec}: the {provider} provider is not installed; install apimend[{provider}]"
        ) from exc
    except UserError as exc:  # unknown provider or model, missing API key
        raise ConfigError(f"model {spec}: {exc}") from exc


def _http_failure(agent: str | None, exc: ModelHTTPError) -> AgentError:
    """The error for a provider's HTTP error. The body only picks one of our own texts."""
    message = f"{agent}: model request failed: HTTP {exc.status_code}"
    if exc.status_code in _NOT_SERVED or exc.status_code >= 500:
        return ModelUnavailableError(message)
    for (status, said), reason in _NOT_SERVED_BODIES.items():
        if exc.status_code == status and said in str(exc.body):
            return ModelUnavailableError(f"{message} ({reason})")
    return AgentError(message)


def _unparsed_output(exc: ModelHTTPError) -> str | None:
    """The model's text when a provider rejected it as unparseable output, else None.

    Groq answers 400 `output_parse_failed` when a model (e.g. gpt-oss) writes prose
    instead of calling the output tool. pydantic-ai recovers Groq's `tool_use_failed`
    this way but not this code, so the run would end on a model's formatting slip.
    """
    body = exc.body
    if exc.status_code != 400 or not isinstance(body, dict):
        return None
    error = cast("dict[str, object]", body).get("error")
    if not isinstance(error, dict):
        return None
    fields = cast("dict[str, object]", error)
    text = fields.get("failed_generation")
    if fields.get("code") != "output_parse_failed" or not isinstance(text, str):
        return None
    return text


_LENGTH_KEYS = ("maxLength", "minLength")


def model_facing_schema(schema: dict[str, object]) -> dict[str, object]:
    """`schema` as a model gets it: a string with a `pattern` loses its length limits.

    Providers that constrain decoding to the schema compile a pattern and a length limit
    on one string into the intersection of two regexes, which NVIDIA's engine refuses
    ("Unable to determine if regex is empty", HTTP 400). The pattern stays to guide the
    model; the full model still validates the answer, so a too-long value is retried.
    Returns a new schema; `schema` is not changed.
    """
    return cast("dict[str, object]", _without_length_beside_pattern(schema))


def _without_length_beside_pattern(node: object) -> object:
    if isinstance(node, list):
        return [_without_length_beside_pattern(item) for item in cast("list[object]", node)]
    if not isinstance(node, dict):
        return node
    fields = cast("dict[str, object]", node)
    drop = _LENGTH_KEYS if "pattern" in fields else ()
    return {k: _without_length_beside_pattern(v) for k, v in fields.items() if k not in drop}


def _model_facing_tool(tool: ToolDefinition) -> ToolDefinition:
    schema = model_facing_schema(cast("dict[str, object]", tool.parameters_json_schema))
    return replace(tool, parameters_json_schema=schema)


def _model_facing_parameters(params: ModelRequestParameters) -> ModelRequestParameters:
    return replace(
        params,
        function_tools=[_model_facing_tool(t) for t in params.function_tools],
        output_tools=[_model_facing_tool(t) for t in params.output_tools],
    )


class _OutputRecoveringModel(WrapperModel):
    """Sends tool schemas as `model_facing_schema` makes them, and turns a provider's
    "unparseable output" error into a plain-text answer, which the agent treats as
    invalid output and retries within OUTPUT_RETRIES."""

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        params = _model_facing_parameters(model_request_parameters)
        try:
            return await self.wrapped.request(messages, model_settings, params)
        except ModelHTTPError as exc:
            text = _unparsed_output(exc)
            if text is None:
                raise
            _log.warning("model.output_unparsed", model=exc.model_name)
            return ModelResponse(
                parts=[TextPart(content=text)], model_name=exc.model_name, finish_reason="error"
            )


def load_prompt(name: str) -> str:
    """The system prompt `agents/prompts/<name>.md`."""
    if not _PROMPT_NAME.match(name):
        raise ValueError(f"invalid prompt name {name!r}")
    return (resources.files("apimend.agents") / "prompts" / f"{name}.md").read_text(
        encoding="utf-8"
    )


def make_agent(
    *,
    role: str,
    model: ModelSpec,
    output_type: type[OutputT],
    deps_type: type[DepsT],
    instructions: str,
    tools: Sequence[Tool[DepsT]] = (),
) -> Agent[DepsT, OutputT]:
    """An agent whose output is validated against `output_type`, retried on failure."""
    return Agent(
        _OutputRecoveringModel(build_model(model)),
        output_type=output_type,
        deps_type=deps_type,
        instructions=instructions,
        name=f"apimend-{role}",
        retries={"output": OUTPUT_RETRIES, "tools": TOOL_RETRIES},
        tools=list(tools),
    )


class RunBudget:
    """What one apimend run may use of its models: USD (`budget.max_llm_cost_per_run`) and
    minutes of waiting for their answers (`budget.max_llm_minutes_per_run`; None: no limit).

    Costs come from the model library's price table. A model it can't price (a local
    model, say) adds nothing: it is counted in `unpriced_runs` and bounded only by the
    minutes and the per-run request limit.
    """

    def __init__(self, max_cost_usd: float | Decimal, max_minutes: float | None = None) -> None:
        self._max = Decimal(str(max_cost_usd))
        self._spent = Decimal(0)
        self._unpriced = 0
        self._max_minutes = max_minutes
        self._waited = 0.0  # seconds
        # Why agent runs stopped for a reason outside the model: a provider error, or this
        # budget's limit. The agents handle these like any failure, so an eval reads here
        # whether a case measured the model at all.
        self.interruptions: list[str] = []

    @property
    def spent(self) -> Decimal:
        return self._spent

    @property
    def unpriced_runs(self) -> int:
        return self._unpriced

    def remaining(self) -> Decimal:
        return self._max - self._spent

    def seconds_left(self) -> float | None:
        """How long this run may still wait for models. None: no limit."""
        if self._max_minutes is None:
            return None
        return max(self._max_minutes * 60 - self._waited, 0.0)

    @asynccontextmanager
    async def waiting(self) -> AsyncGenerator[None]:
        """Counts the time spent inside, and stops it once the run's time is up."""
        left = self.seconds_left()
        if left is None:
            yield
            return
        if left == 0:
            raise self._time_is_up()
        limit = asyncio.timeout(left)
        start = time.monotonic()
        try:
            async with limit:
                yield
        except TimeoutError:
            if not limit.expired():
                raise  # the provider's own
            self._waited += left  # the clocks may differ by a tick: nothing is left
            raise self._time_is_up() from None
        finally:
            self._waited += time.monotonic() - start

    def _time_is_up(self) -> TimeLimitExceededError:
        return self.interrupted(
            TimeLimitExceededError(
                f"LLM time limit for this run is used up ({self._max_minutes:g} min)"
            )
        )

    def limits(self, request_limit: int) -> UsageLimits:
        if self.seconds_left() == 0:
            raise self._time_is_up()
        remaining = self.remaining()
        if remaining <= 0:
            raise self.interrupted(
                BudgetExceededError(
                    f"LLM budget of ${self._max} for this run is used up (spent ${self._spent})"
                )
            )
        return UsageLimits(
            cost_limit=remaining,
            request_limit=request_limit,
            per_request_input_tokens_limit=MAX_REQUEST_INPUT_TOKENS,
        )

    def interrupted(self, error: ErrorT) -> ErrorT:
        """Notes `error` in `interruptions` and returns it, to be raised."""
        self.interruptions.append(str(error))
        return error

    def record(self, usage: RunUsage) -> None:
        if usage.cost is not None:
            self._spent += usage.cost
        elif usage.requests > 0:
            if self._unpriced == 0:
                _log.warning("budget.cost_unknown", requests=usage.requests)
            self._unpriced += 1


def _log_question(agent: str | None, about: str, budget: RunBudget) -> None:
    """One line before each agent run: a slow model must not look like a stuck job."""
    fields: dict[str, object] = {"agent": agent}
    if about:
        fields["about"] = about
    if (left := budget.seconds_left()) is not None:
        fields["minutes_left"] = round(left / 60, 1)
    _log.info("model.asked", **fields)


class _TimeLimitedModel(WrapperModel):
    """Counts the time each request takes against the run's budget. Only requests: a tool
    is never stopped half-way, and what it takes doesn't count."""

    def __init__(self, wrapped: Model, budget: RunBudget) -> None:
        super().__init__(wrapped)
        self._budget = budget

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        async with self._budget.waiting():
            return await self.wrapped.request(messages, model_settings, model_request_parameters)


async def run_structured(
    agent: Agent[DepsT, OutputT],
    prompt: str,
    *,
    deps: DepsT,
    budget: RunBudget,
    request_limit: int = DEFAULT_REQUEST_LIMIT,
    about: str = "",
) -> OutputT:
    """Run `agent` within `budget`. Failures are `AgentError` / `BudgetExceededError`,
    with messages that never carry a prompt or a response body. `about`: what the log says
    the model is asked about, ids only."""
    limits = budget.limits(request_limit)
    _log_question(agent.name, about, budget)
    usage = RunUsage()
    model = _TimeLimitedModel(cast(Model, agent.model), budget)  # `make_agent` gave it one
    try:
        with warnings.catch_warnings():
            # `RunBudget.record` reports an unpriced model once per run; the library
            # would warn again on stderr for every agent run. Runs are sequential.
            warnings.simplefilter("ignore", CostNotFoundWarning)
            result = await agent.run(
                prompt, deps=deps, model=model, usage_limits=limits, usage=usage
            )
    except UsageLimitExceeded as exc:
        if "cost_limit" in str(exc):
            raise budget.interrupted(
                BudgetExceededError(f"LLM budget used up during {agent.name}")
            ) from None
        raise AgentError(
            f"{agent.name}: request limit reached (or one request grew too large)"
        ) from None
    # Before `UnexpectedModelBehavior`: a 200 with no usable completion in it is both.
    except ModelHTTPError as exc:
        failure = _http_failure(agent.name, exc)
        if isinstance(failure, ModelUnavailableError):
            budget.interrupted(failure)
        raise failure from None
    except ModelAPIError as exc:  # no connection, a timeout, a response that isn't an answer
        raise budget.interrupted(
            ModelUnavailableError(f"{agent.name}: model request failed: {type(exc).__name__}")
        ) from None
    except UnexpectedModelBehavior as exc:
        tool = _TOOL_RETRIES_USED.match(exc.message)
        if tool is not None:
            raise AgentError(
                f"{agent.name}: tool {tool[1]} failed {TOOL_RETRIES + 1} times in a row"
            ) from None
        raise AgentError(f"{agent.name}: no valid structured output after retries") from None
    finally:
        budget.record(usage)
    return result.output
