"""Run the Analyst eval for one or more models and print a results table.

    uv run python -m evals.run --model openai:<model> --model anthropic:<model>

Needs the providers' API keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ...). The model
`test` runs offline (pydantic-ai's TestModel) to check the harness itself.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from apimend.agents.analyst import LLMAnalyst
from apimend.agents.base import ModelSpec, RunBudget, build_model
from apimend.errors import ApimendError
from apimend.log import configure_logging
from apimend.orchestrator.pipeline import scan
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import load_spec
from evals.cases import EvalCase, load_cases
from evals.scoring import PRECISION_TARGET, RECALL_TARGET, Score, score_case


@dataclass(frozen=True)
class ModelResult:
    model: str
    score: Score
    cost: Decimal
    unpriced_runs: int
    notes: list[str] = field(default_factory=list[str])


async def evaluate(
    model: ModelSpec, label: str, cases: Sequence[EvalCase], *, max_cost_usd: float
) -> ModelResult:
    """Scan every case with the LLM Analyst on `model`, sharing one budget."""
    budget = RunBudget(max_cost_usd)
    total = Score(expected=0, found=0, true_positives=0)
    notes: list[str] = []
    for case in cases:
        spec = load_spec(case.spec)
        analyst = LLMAnalyst(spec, model=model, budget=budget)
        state = await scan(case.repo, load_manifest(case.manifest), spec, analyst=analyst)
        total += score_case(case, state)
        notes += [f"{case.name}: {note}" for report in state.impacts for note in report.notes]
    return ModelResult(
        model=label,
        score=total,
        cost=budget.spent,
        unpriced_runs=budget.unpriced_runs,
        notes=notes,
    )


def render_table(results: Sequence[ModelResult]) -> str:
    lines = [
        "| model | expected | found | TP | precision | recall | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {s.expected} | {s.found} | {s.true_positives} "
            f"| {s.precision:.1%} | {s.recall:.1%} | {cost} | {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument("--model", action="append", required=True, help="provider:model")
    parser.add_argument("--case", action="append", default=None, help="only this case")
    parser.add_argument("--max-cost", type=float, default=2.0, help="USD per model")
    parser.add_argument("--out", type=Path, default=None, help="append the table here")
    args = parser.parse_args(argv)
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    try:
        configure_logging("warning")
        cases = load_cases()
        if args.case:
            unknown = sorted(set(args.case) - {c.name for c in cases})
            if unknown:
                raise ApimendError(f"unknown case: {', '.join(unknown)}")
            cases = [c for c in cases if c.name in args.case]
        results: list[ModelResult] = []
        for name in args.model:
            model = build_model(name)
            results.append(asyncio.run(evaluate(model, name, cases, max_cost_usd=args.max_cost)))
    except ApimendError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    table = render_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(f"targets: recall >= {RECALL_TARGET:.0%}, precision >= {PRECISION_TARGET:.0%}")
    if args.out is not None:
        with args.out.open("a", encoding="utf-8") as fh:
            fh.write(table + "\n\n")
    return 0 if all(r.score.passes for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
