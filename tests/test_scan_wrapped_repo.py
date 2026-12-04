"""S4 demo repo: wrapper clients, URLs built in helpers, env base URLs and SDK calls."""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from apimend.agents.analyst import LLMAnalyst
from apimend.agents.base import RunBudget
from apimend.models import RunState
from apimend.orchestrator.pipeline import scan
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import load_spec

ROOT = Path(__file__).resolve().parents[1]
WRAPPED = ROOT / "examples" / "sample-repo-wrapped"
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"

STATIC_SITES = [
    ("acme_ops/reporting.py", 20, "requests", "static"),
    ("acme_ops/sdk_billing.py", 12, "acmepay.Charge.create", "static"),
    ("acme_ops/sdk_billing.py", 16, "acmepay.Charge.create", "static"),
]


def _sites(state: RunState) -> list[tuple[str, int, str, str]]:
    report, webhook_report = state.impacts
    assert webhook_report.call_sites == []  # the wrapped repo has no webhook handlers
    return [(s.file, s.line, s.client, s.found_by) for s in report.call_sites]


def test_static_scan_finds_only_literal_and_sdk_sites() -> None:
    state = asyncio.run(scan(WRAPPED, load_manifest(MANIFEST), load_spec(OLD_SPEC)))

    assert _sites(state) == STATIC_SITES


def test_llm_scan_finds_wrapper_sites() -> None:
    claims = [
        ("acme_ops/payments.py", 14, "AcmeClient.post"),  # inside the multi-line call
        ("acme_ops/payments.py", 21, "AcmeClient.post"),
        ("acme_ops/subscriptions.py", 23, "httpx.post"),
        ("acme_ops/reporting.py", 3, "docstring"),  # decoy: no call there
    ]

    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        sites = [
            {"file": f, "line": n, "client": c, "confidence": 0.85, "reasoning": "traced"}
            for f, n, c in claims
        ]
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": sites})])

    spec = load_spec(OLD_SPEC)
    analyst = LLMAnalyst(spec, model=FunctionModel(script), budget=RunBudget(1))
    state = asyncio.run(scan(WRAPPED, load_manifest(MANIFEST), spec, analyst=analyst))

    assert _sites(state) == sorted(
        [
            *STATIC_SITES,
            ("acme_ops/payments.py", 13, "AcmeClient.post", "llm"),
            ("acme_ops/payments.py", 21, "AcmeClient.post", "llm"),
            ("acme_ops/subscriptions.py", 23, "httpx.post", "llm"),
        ]
    )
