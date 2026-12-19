"""Run an eval suite for one or more models and print a results table.

    uv run python -m evals.run --model openai:<model> --model anthropic:<model>
    uv run python -m evals.run --suite fix --model openai:<model>

`analyst` (the default) scores the call sites the LLM Analyst finds. `fix` runs the
whole fix pipeline (Analyst, Planner, Fixer, Critic, repair loop) on a git copy of each
fix case's repo and scores the routed outcome. `outcome` scores the OutcomeLearner's
reason and team rules for a closed PR's review thread. `classify` scores the
CommentClassifier: change request or not, and the keywords of its instruction.

Needs the providers' API keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ...). The model
`test` runs offline (pydantic-ai's TestModel) to check the harness itself.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

from apimend.agents.analyst import LLMAnalyst
from apimend.agents.base import ModelSpec, RunBudget, build_model
from apimend.agents.liaison import OutcomeLearner
from apimend.agents.responder import Classification, CommentClassifier
from apimend.config import ApimendConfig
from apimend.errors import ApimendError
from apimend.log import configure_logging
from apimend.models import Decision, RunState
from apimend.models.memory import Outcome
from apimend.orchestrator.pipeline import fix, scan
from apimend.orchestrator.policy import route_all
from apimend.orchestrator.stages import build_stages
from apimend.registry.loader import load_manifest
from apimend.report import render_report
from apimend.tools.openapi_spec import SpecIndex, load_spec, load_spec_document
from apimend.tools.sandbox import run_git
from evals.cases import EvalCase, load_cases
from evals.classify_cases import ClassifyCase, load_classify_cases
from evals.fix_cases import FixCase, load_fix_cases
from evals.outcome_cases import OutcomeCase, load_outcome_cases
from evals.scoring import (
    CLASSIFY_ACCURACY_TARGET,
    CLASSIFY_RECALL_TARGET,
    FIX_TARGET,
    OUTCOME_TARGET,
    PRECISION_TARGET,
    RECALL_TARGET,
    ClassifyScore,
    FixScore,
    OutcomeScore,
    Score,
    score_case,
    score_classify_case,
    score_fix_case,
    score_outcome_case,
)

_Case = TypeVar("_Case", EvalCase, FixCase, OutcomeCase, ClassifyCase)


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


@dataclass(frozen=True)
class FixModelResult:
    model: str
    cases: int
    score: FixScore
    repair_rounds: int
    cost: Decimal
    unpriced_runs: int
    notes: list[str] = field(default_factory=list[str])


async def _git_copy(source: Path, target: Path) -> Path:
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__"))
    await run_git(["init", "-q", "-b", "main"], cwd=target)
    await run_git(["add", "-A"], cwd=target)
    await run_git(
        ["-c", "user.name=evals", "-c", "user.email=evals@example.com", "commit", "-q", "-m", "i"],
        cwd=target,
    )
    return target


def _outcome_notes(case: FixCase, state: RunState, decisions: Sequence[Decision]) -> list[str]:
    """What happened to each expected change, and why, for reading a failed run."""
    notes = [
        f"{case.name}: {d.change_id} -> {d.action} ({'; '.join(d.reasons)})"
        for d in decisions
        if d.change_id in case.expect
    ]
    report = state.verification
    if report is not None and not report.passed:
        failed = [
            f"{c.name}: {c.summary}" for c in report.checks if c.status in ("failed", "error")
        ]
        notes.append(f"{case.name}: checks failed: {'; '.join(failed)}")
    notes += [f"{case.name}: {n}" for r in state.impacts for n in r.notes]
    return notes + [f"{case.name}: {note}" for note in state.notes]


async def evaluate_fix(
    model: ModelSpec,
    label: str,
    cases: Sequence[FixCase],
    *,
    max_cost_usd: float,
    reports: Path | None = None,
) -> FixModelResult:
    """Fix every case with every LLM role on `model`; the cases share `max_cost_usd`.
    With `reports`, each case's `apimend-report.md` is written there as `<case>.md`."""
    total = FixScore(expected_verified=0, verified=0, expected_issue=0, issues=0, bad_prs=0)
    spent, unpriced, rounds = Decimal(0), 0, 0
    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="apimend-evals-") as scratch:
        for case in cases:
            repo = await _git_copy(case.repo, Path(scratch) / case.name)
            from_document = load_spec_document(case.spec)
            from_spec = SpecIndex.from_document(from_document)
            to_spec = load_spec_document(case.to_spec)
            stages = build_stages(
                ApimendConfig(),
                from_spec=from_spec,
                to_spec=to_spec,
                python=case.python,
                test_env=case.test_env,
                from_document=from_document,
                max_cost=max(max_cost_usd - float(spent), 0.0),
                models={"default": model},
            )
            try:
                result = await fix(
                    repo,
                    load_manifest(case.manifest),
                    from_spec,
                    to_spec,
                    python=case.python,
                    from_document=from_document,
                    stages=stages,
                )
            except ApimendError as exc:
                notes.append(f"{case.name}: run failed: {exc}")
                total += score_fix_case(case, [], None)
                continue
            finally:
                if stages.budget is not None:
                    spent += stages.budget.spent
                    unpriced += stages.budget.unpriced_runs
            state = result.state
            decisions = route_all(state, "pr")
            total += score_fix_case(case, decisions, state.verification)
            rounds += len(state.repair_rounds)
            notes += _outcome_notes(case, state, decisions)
            if reports is not None:
                reports.mkdir(parents=True, exist_ok=True)
                (reports / f"{case.name}.md").write_text(render_report(result), encoding="utf-8")
    return FixModelResult(
        model=label,
        cases=len(cases),
        score=total,
        repair_rounds=rounds,
        cost=spent,
        unpriced_runs=unpriced,
        notes=notes,
    )


def render_fix_table(results: Sequence[FixModelResult]) -> str:
    lines = [
        "| model | cases | verified | issues | bad PRs | repair rounds | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {r.cases} | {s.verified}/{s.expected_verified} "
            f"| {s.issues}/{s.expected_issue} | {s.bad_prs} | {r.repair_rounds} | {cost} "
            f"| {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class OutcomeModelResult:
    model: str
    score: OutcomeScore
    cost: Decimal
    unpriced_runs: int
    notes: list[str] = field(default_factory=list[str])


async def evaluate_outcome(
    model: ModelSpec, label: str, cases: Sequence[OutcomeCase], *, max_cost_usd: float
) -> OutcomeModelResult:
    """Run the OutcomeLearner on every case's thread; the cases share one budget."""
    budget = RunBudget(max_cost_usd)
    learner = OutcomeLearner(model=model, budget=budget)
    total = OutcomeScore(0, 0, 0, 0, 0, 0, 0)
    notes: list[str] = []
    for case in cases:
        try:
            outcome, dropped = await learner.learn(
                merged=case.merged, title=case.title, comments=case.comments
            )
        except ApimendError as exc:
            notes.append(f"{case.name}: run failed: {exc}")
            outcome, dropped = (
                Outcome(status="merged" if case.merged else "closed", learned=False),
                0,
            )
        total += score_outcome_case(case, outcome)
        if dropped:
            notes.append(f"{case.name}: the scrubber dropped {dropped} item(s)")
        notes.append(f"{case.name}: reason={outcome.reason!r} rules={outcome.rules!r}")
    return OutcomeModelResult(
        model=label,
        score=total,
        cost=budget.spent,
        unpriced_runs=budget.unpriced_runs,
        notes=notes,
    )


def render_outcome_table(results: Sequence[OutcomeModelResult]) -> str:
    lines = [
        "| model | cases | reason accuracy | rule recall | rule precision | leaks | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {s.cases} | {s.reason_accuracy:.1%} | {s.rule_recall:.1%} "
            f"| {s.rule_precision:.1%} | {s.leaks} | {cost} | {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


def _run_outcome(args: argparse.Namespace) -> int:
    cases = _pick(load_outcome_cases(), args.case)
    results = [
        asyncio.run(evaluate_outcome(build_model(n), n, cases, max_cost_usd=args.max_cost))
        for n in args.model
    ]
    table = render_outcome_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(
        f"targets: rule recall >= {OUTCOME_TARGET:.0%}, "
        f"rule precision >= {OUTCOME_TARGET:.0%}, 0 leaks"
    )
    if args.out is not None:
        with args.out.open("a", encoding="utf-8") as fh:
            fh.write(table + "\n\n")
    return 0 if all(r.score.passes for r in results) else 1


@dataclass(frozen=True)
class ClassifyModelResult:
    model: str
    score: ClassifyScore
    cost: Decimal
    unpriced_runs: int
    notes: list[str] = field(default_factory=list[str])


async def evaluate_classify(
    model: ModelSpec, label: str, cases: Sequence[ClassifyCase], *, max_cost_usd: float
) -> ClassifyModelResult:
    """Run the CommentClassifier on every case's comment; the cases share one budget."""
    budget = RunBudget(max_cost_usd)
    classifier = CommentClassifier(model=model, budget=budget)
    total = ClassifyScore(0, 0, 0, 0, 0)
    notes: list[str] = []
    for case in cases:
        try:
            result = await classifier.classify(case.comment)
        except ApimendError as exc:
            notes.append(f"{case.name}: run failed: {exc}")
            result = Classification(kind="other", instruction="")
        total += score_classify_case(case, result)
        notes.append(f"{case.name}: kind={result.kind} instruction={result.instruction!r}")
    return ClassifyModelResult(
        model=label,
        score=total,
        cost=budget.spent,
        unpriced_runs=budget.unpriced_runs,
        notes=notes,
    )


def render_classify_table(results: Sequence[ClassifyModelResult]) -> str:
    lines = [
        "| model | cases | accuracy | keyword recall | leaks | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {s.cases} | {s.accuracy:.1%} | {s.keyword_recall:.1%} "
            f"| {s.leaks} | {cost} | {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


def _run_classify(args: argparse.Namespace) -> int:
    cases = _pick(load_classify_cases(), args.case)
    results = [
        asyncio.run(evaluate_classify(build_model(n), n, cases, max_cost_usd=args.max_cost))
        for n in args.model
    ]
    table = render_classify_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(
        f"targets: accuracy >= {CLASSIFY_ACCURACY_TARGET:.0%}, "
        f"keyword recall >= {CLASSIFY_RECALL_TARGET:.0%}, 0 leaks"
    )
    if args.out is not None:
        with args.out.open("a", encoding="utf-8") as fh:
            fh.write(table + "\n\n")
    return 0 if all(r.score.passes for r in results) else 1


def _pick(cases: list[_Case], names: list[str] | None) -> list[_Case]:
    if not names:
        return cases
    unknown = sorted(set(names) - {c.name for c in cases})
    if unknown:
        raise ApimendError(f"unknown case: {', '.join(unknown)}")
    return [c for c in cases if c.name in names]


def _run_fix(args: argparse.Namespace) -> int:
    cases = _pick(load_fix_cases(), args.case)
    results = [
        asyncio.run(
            evaluate_fix(build_model(n), n, cases, max_cost_usd=args.max_cost, reports=args.reports)
        )
        for n in args.model
    ]
    table = render_fix_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(f"target: >= {FIX_TARGET:.0%} of expected fixes verified, no bad PRs")
    if args.out is not None:
        with args.out.open("a", encoding="utf-8") as fh:
            fh.write(table + "\n\n")
    return 0 if all(r.score.passes for r in results) else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument(
        "--suite", choices=("analyst", "fix", "outcome", "classify"), default="analyst"
    )
    parser.add_argument("--model", action="append", required=True, help="provider:model")
    parser.add_argument("--case", action="append", default=None, help="only this case")
    parser.add_argument("--max-cost", type=float, default=2.0, help="USD per model")
    parser.add_argument("--out", type=Path, default=None, help="append the table here")
    parser.add_argument(
        "--reports", type=Path, default=None, help="fix suite: write each case's report here"
    )
    args = parser.parse_args(argv)
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    try:
        configure_logging("warning")
        if args.suite == "fix":
            return _run_fix(args)
        if args.suite == "outcome":
            return _run_outcome(args)
        if args.suite == "classify":
            return _run_classify(args)
        cases = _pick(load_cases(), args.case)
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
