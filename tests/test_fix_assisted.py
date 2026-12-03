"""S5 demo: an assisted `add_required_field` change fixed end to end with one repair round.

Scripted models stand in for the Planner, Fixer and Critic. The Fixer's first edit
adds `reason` to the refund calls but not to the tests' expected bodies, so the repo's
exact-JSON tests fail; the repair round (its prompt carries that feedback) fixes the
tests, the Critic accepts, and the branch is committed.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from typer.testing import CliRunner

from apimend import cli
from apimend.cli import app
from apimend.orchestrator import stages as stages_module
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "evals/repos/refund-desk"
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2027-03-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2027-03-01.json"
BRANCH = "apimend/acmepay-2027-03-01"
SOURCE = "refund_desk/refunds.py"
TESTS = "tests/test_refunds.py"
REASON = '"reason": "requested_by_customer"'

runner = CliRunner()


def _prompt(messages: list[ModelMessage]) -> str:
    return "\n".join(
        str(part.content)
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
        if part.part_kind == "user-prompt"
    )


def _edit(path: str, old: str, new: str) -> ToolCallPart:
    return ToolCallPart("edit_file", {"path": path, "old_text": old, "new_text": new})


ROUND_1 = [
    _edit(
        SOURCE,
        'json={"charge": charge_id},',
        f'json={{"charge": charge_id, {REASON}}},',
    ),
    _edit(
        SOURCE,
        'json={"charge": charge_id, "amount": amount_cents},',
        f'json={{"charge": charge_id, "amount": amount_cents, {REASON}}},',
    ),
]
ROUND_2 = [
    _edit(
        TESTS,
        '== {"charge": "ch_123"}',
        f'== {{"charge": "ch_123", {REASON}}}',
    ),
    _edit(
        TESTS,
        '== {"charge": "ch_123", "amount": 500}',
        f'== {{"charge": "ch_123", "amount": 500, {REASON}}}',
    ),
]


def _fixer(prompts: list[str]) -> FunctionModel:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = _prompt(messages)
        if not any(isinstance(m, ModelResponse) for m in messages):
            prompts.append(prompt)
        edits = ROUND_2 if "Repair round 1" in prompt else ROUND_1
        done = sum(isinstance(m, ModelResponse) for m in messages)
        if done < len(edits):
            return ModelResponse(parts=[edits[done]])
        sites = [
            {"file": SOURCE, "line": line, "status": "applied", "note": "added reason"}
            for line in (19, 31)
        ]
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"sites": sites})])

    return FunctionModel(script)


def _answer(body: dict[str, object]) -> FunctionModel:
    def script(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, body)])

    return FunctionModel(script)


@pytest.fixture
def refund_desk(tmp_path: Path) -> Path:
    repo = tmp_path / "refund-desk"
    shutil.copytree(REPO, repo, ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__"))

    async def init() -> None:
        await run_git(["init", "-q", "-b", "main"], cwd=repo)
        await run_git(["add", "-A"], cwd=repo)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i"],
            cwd=repo,
        )

    asyncio.run(init())
    return repo


def test_add_required_field_fixed_after_one_repair_round(
    refund_desk: Path, sample_python: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []
    models = {
        "planner": _answer(
            {"strategy": "llm_edit", "steps": ["Add reason to both refund bodies"], "reason": "ok"}
        ),
        "fixer": _fixer(prompts),
        "critic": _answer({"accept": True, "objections": []}),
    }

    def scripted(config: object, **kwargs: object) -> stages_module.Stages:
        return stages_module.build_stages(config, **{**kwargs, "models": models})  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "build_stages", scripted)
    report = tmp_path / "report.md"

    result = runner.invoke(
        app,
        [
            "fix", str(refund_desk), "--local", "--model", "test:scripted",
            "--manifest", str(MANIFEST), "--spec", str(OLD_SPEC), "--to-spec", str(NEW_SPEC),
            "--python", str(sample_python), "--report", str(report),
        ],
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr + result.stdout
    assert BRANCH in result.stdout
    text = report.read_text(encoding="utf-8")
    assert "| critic | passed |" in text
    rounds = text.split("## Repair rounds", 1)[1].splitlines()
    [row] = [line for line in rounds if line.startswith("| 1 |")]
    assert row.startswith("| 1 | tests: ")
    assert row.endswith("| yes |")
    assert len(prompts) == 2
    assert "Repair round 1" in prompts[1]
    diff = asyncio.run(run_git(["diff", "main", BRANCH], cwd=refund_desk))
    changed = asyncio.run(run_git(["diff", "--name-only", "main", BRANCH], cwd=refund_desk))
    assert changed.split() == [SOURCE, TESTS]
    assert diff.count("+        json={") == 2
    assert diff.count(REASON) >= 4
