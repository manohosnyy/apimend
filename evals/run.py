"""Run an eval suite for one or more models and print a results table.

    uv run python -m evals.run --model openai:<model> --model anthropic:<model>
    uv run python -m evals.run --suite fix --model openai:<model>

`analyst` (the default) scores the call sites the LLM Analyst finds. `fix` runs the
whole fix pipeline (Analyst, Planner, Fixer, Critic, repair loop) on a git copy of each
fix case's repo and scores the routed outcome. `outcome` scores the OutcomeLearner's
reason and team rules for a closed PR's review thread. `classify` scores the
CommentClassifier: change request or not, and the keywords of its instruction.

A case that a provider error (a rate limit, a model that is down) or `--max-cost` stops is
not measured: it counts neither for nor against the model, and the suite can't pass without
it. `--repeat N` runs the fix suite's cases N times, to show how much a model's score varies.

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
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

from apimend.agents.analyst import LLMAnalyst
from apimend.agents.base import ModelSpec, RunBudget, build_model
from apimend.agents.liaison import OutcomeLearner
from apimend.agents.responder import Classification, CommentClassifier
from apimend.config import ApimendConfig, Budget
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


def _not_measured(case: str, interruptions: Sequence[str]) -> list[str]:
    """One note for each different thing that stopped `case`."""
    return [f"{case}: not measured: {reason}" for reason in dict.fromkeys(interruptions)]


# A day for each fix case: the suite measures whether a model is right, not how fast it is.
_CONFIG = ApimendConfig(budget=Budget(max_llm_minutes_per_run=24 * 60))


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
        before = len(budget.interruptions)
        spec = load_spec(case.spec)
        analyst = LLMAnalyst(spec, model=model, budget=budget)
        state = await scan(case.repo, load_manifest(case.manifest), spec, analyst=analyst)
        if stopped := budget.interruptions[before:]:
            total += Score(0, 0, 0, unmeasured=1)
            notes += _not_measured(case.name, stopped)
            continue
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
        "| model | expected | found | TP | precision | recall | not measured | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {s.expected} | {s.found} | {s.true_positives} "
            f"| {s.precision:.1%} | {s.recall:.1%} | {s.unmeasured} | {cost} "
            f"| {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


@dataclass
class FixRun:
    """Every case once, filled in as the cases finish. It starts with every case not measured,
    so a run that is stopped keeps what it has and never passes."""

    score: FixScore
    repair_rounds: int = 0
    cost: Decimal = Decimal(0)
    unpriced_runs: int = 0
    notes: list[str] = field(default_factory=list[str])

    def measured(self, case: FixScore) -> None:
        total = self.score + case
        self.score = replace(total, unmeasured=total.unmeasured - 1)


@dataclass(frozen=True)
class FixModelResult:
    model: str
    cases: int
    repeat: int
    runs: list[FixRun] = field(default_factory=list[FixRun])

    @property
    def passes(self) -> bool:
        return len(self.runs) == self.repeat and all(run.score.passes for run in self.runs)

    def labelled(self) -> list[tuple[str, FixRun]]:
        """Each run with the name it has in the table and the notes."""
        if self.repeat == 1:
            return [(self.model, run) for run in self.runs]
        return [
            (f"{self.model}, run {number} of {self.repeat}", run)
            for number, run in enumerate(self.runs, start=1)
        ]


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
    repeat: int = 1,
    into: list[FixModelResult] | None = None,
) -> FixModelResult:
    """Fix every case `repeat` times with every LLM role on `model`; all of it shares
    `max_cost_usd`. With `reports`, each case's `apimend-report.md` is written there as
    `<case>.md`, in a folder `run-<number>` for each run when there are several. The result
    is added to `into` before the first run, so a caller keeps it when a run is stopped."""
    result = FixModelResult(model=label, cases=len(cases), repeat=repeat)
    if into is not None:
        into.append(result)
    for number in range(1, repeat + 1):
        left = max_cost_usd - float(sum((run.cost for run in result.runs), Decimal(0)))
        run = FixRun(FixScore(0, 0, 0, 0, 0, unmeasured=len(cases)))
        result.runs.append(run)
        folder = reports / f"run-{number}" if reports is not None and repeat > 1 else reports
        await _fix_run(run, model, cases, max_cost_usd=left, reports=folder)
    return result


async def _fix_run(
    run: FixRun,
    model: ModelSpec,
    cases: Sequence[FixCase],
    *,
    max_cost_usd: float,
    reports: Path | None,
) -> None:
    """Fix every case once, each on its own git copy of its repo, and fill in `run`."""
    with tempfile.TemporaryDirectory(prefix="apimend-evals-") as scratch:
        for case in cases:
            repo = await _git_copy(case.repo, Path(scratch) / case.name)
            from_document = load_spec_document(case.spec)
            from_spec = SpecIndex.from_document(from_document)
            to_spec = load_spec_document(case.to_spec)
            stages = build_stages(
                _CONFIG,
                from_spec=from_spec,
                to_spec=to_spec,
                python=case.python,
                test_env=case.test_env,
                from_document=from_document,
                max_cost=max(max_cost_usd - float(run.cost), 0.0),
                models={"default": model},
            )
            # The budget adds to this list while the case runs.
            stopped = stages.budget.interruptions if stages.budget is not None else []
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
                run.notes += _not_measured(case.name, stopped)
                run.notes.append(f"{case.name}: run failed: {exc}")
                if not stopped:
                    run.measured(score_fix_case(case, [], None))
                continue
            finally:
                if stages.budget is not None:
                    run.cost += stages.budget.spent
                    run.unpriced_runs += stages.budget.unpriced_runs
            state = result.state
            decisions = route_all(state, "pr")
            run.notes += _not_measured(case.name, stopped)
            if not stopped:
                run.measured(score_fix_case(case, decisions, state.verification))
            run.repair_rounds += len(state.repair_rounds)
            run.notes += _outcome_notes(case, state, decisions)
            if reports is not None:
                reports.mkdir(parents=True, exist_ok=True)
                (reports / f"{case.name}.md").write_text(render_report(result), encoding="utf-8")


def render_fix_table(results: Sequence[FixModelResult]) -> str:
    lines = [
        "| model | cases | verified | issues | bad PRs | not measured | repair rounds | cost "
        "| pass |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        for label, run in r.labelled():
            unpriced = f" ({run.unpriced_runs} unpriced)" if run.unpriced_runs else ""
            s = run.score
            lines.append(
                f"| {label} | {r.cases} | {s.verified}/{s.expected_verified} "
                f"| {s.issues}/{s.expected_issue} | {s.bad_prs} | {s.unmeasured} "
                f"| {run.repair_rounds} | ${run.cost:.4f}{unpriced} "
                f"| {'yes' if s.passes else 'no'} |"
            )
    return "\n".join(lines)


def render_fix_ranges(results: Sequence[FixModelResult]) -> str:
    """The lowest and highest score of each model that ran more than once, a line each. A run
    that didn't measure every case is left out: its lower count says nothing about the model."""
    lines: list[str] = []
    for r in results:
        if r.repeat == 1:
            continue
        line = f"{r.model}: {len(r.runs)} runs"
        whole = sorted(
            (run.score for run in r.runs if run.score.unmeasured == 0), key=lambda s: s.verified
        )
        if not whole:
            lines.append(f"{line}, none measured every case")
            continue
        low, high = whole[0], whole[-1]
        line += (
            f", verified lowest {low.verified}/{low.expected_verified}, "
            f"highest {high.verified}/{high.expected_verified}"
        )
        if partial := len(r.runs) - len(whole):
            runs = "1 run" if partial == 1 else f"{partial} runs"
            line += f" (without {runs} that didn't measure every case)"
        lines.append(line)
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
        before = len(budget.interruptions)
        try:
            outcome, dropped = await learner.learn(
                merged=case.merged, title=case.title, comments=case.comments
            )
        except ApimendError as exc:
            if stopped := budget.interruptions[before:]:
                total += OutcomeScore(0, 0, 0, 0, 0, 0, 0, unmeasured=1)
                notes += _not_measured(case.name, stopped)
                continue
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
        "| model | cases | reason accuracy | rule recall | rule precision | leaks "
        "| not measured | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {s.cases + s.unmeasured} | {s.reason_accuracy:.1%} "
            f"| {s.rule_recall:.1%} | {s.rule_precision:.1%} | {s.leaks} | {s.unmeasured} "
            f"| {cost} | {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


def _build_models(names: Sequence[str]) -> list[tuple[str, ModelSpec]]:
    """All of them before the first one runs: a missing key must not cost another's results."""
    return [(name, build_model(name)) for name in names]


def _run_outcome(args: argparse.Namespace) -> int:
    cases = _pick(load_outcome_cases(), args.case)
    results = [
        asyncio.run(evaluate_outcome(model, name, cases, max_cost_usd=args.max_cost))
        for name, model in _build_models(args.model)
    ]
    table = render_outcome_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(
        f"targets: rule recall >= {OUTCOME_TARGET:.0%}, "
        f"rule precision >= {OUTCOME_TARGET:.0%}, 0 leaks, every case measured"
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
        before = len(budget.interruptions)
        try:
            result = await classifier.classify(case.comment)
        except ApimendError as exc:
            if stopped := budget.interruptions[before:]:
                total += ClassifyScore(0, 0, 0, 0, 0, unmeasured=1)
                notes += _not_measured(case.name, stopped)
                continue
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
        "| model | cases | accuracy | keyword recall | leaks | not measured | cost | pass |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in results:
        cost = f"${r.cost:.4f}" + (f" ({r.unpriced_runs} unpriced)" if r.unpriced_runs else "")
        s = r.score
        lines.append(
            f"| {r.model} | {s.cases + s.unmeasured} | {s.accuracy:.1%} "
            f"| {s.keyword_recall:.1%} | {s.leaks} | {s.unmeasured} | {cost} "
            f"| {'yes' if s.passes else 'no'} |"
        )
    return "\n".join(lines)


def _run_classify(args: argparse.Namespace) -> int:
    cases = _pick(load_classify_cases(), args.case)
    results = [
        asyncio.run(evaluate_classify(model, name, cases, max_cost_usd=args.max_cost))
        for name, model in _build_models(args.model)
    ]
    table = render_classify_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(
        f"targets: accuracy >= {CLASSIFY_ACCURACY_TARGET:.0%}, "
        f"keyword recall >= {CLASSIFY_RECALL_TARGET:.0%}, 0 leaks, every case measured"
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
    models = _build_models(args.model)
    results: list[FixModelResult] = []
    finished = False
    try:
        for name, model in models:
            asyncio.run(
                evaluate_fix(
                    model,
                    name,
                    cases,
                    max_cost_usd=args.max_cost,
                    reports=args.reports,
                    repeat=args.repeat or 1,
                    into=results,
                )
            )
        finished = True
    finally:  # hours of paid runs are kept, whatever stops the last one
        _report_fix(results, args.out, finished=finished)
    return 0 if all(r.passes for r in results) else 1


def _report_fix(results: Sequence[FixModelResult], out: Path | None, *, finished: bool) -> None:
    parts = [render_fix_table(results), render_fix_ranges(results)]
    if not finished:
        parts.append("stopped early: a case that didn't finish counts as not measured")
    text = "\n\n".join(part for part in parts if part)
    print(text)
    for r in results:
        for label, run in r.labelled():
            for note in run.notes:
                print(f"note: {label}: {note}")
    print(
        f"target: >= {FIX_TARGET:.0%} of expected fixes verified, no bad PRs, every case measured"
    )
    if out is not None:
        with out.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n\n")


def _times(text: str) -> int:
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return int(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument(
        "--suite", choices=("analyst", "fix", "outcome", "classify"), default="analyst"
    )
    parser.add_argument("--model", action="append", required=True, help="provider:model")
    parser.add_argument("--case", action="append", default=None, help="only this case")
    parser.add_argument(
        "--repeat", type=_times, default=None, help="fix suite: run every case this often"
    )
    parser.add_argument(
        "--max-cost", type=float, default=2.0, help="USD per model, for all its runs together"
    )
    parser.add_argument("--out", type=Path, default=None, help="append the table here")
    parser.add_argument(
        "--reports", type=Path, default=None, help="fix suite: write each case's report here"
    )
    args = parser.parse_args(argv)
    if args.repeat is not None and args.suite != "fix":
        parser.error("--repeat needs --suite fix")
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
        results = [
            asyncio.run(evaluate(model, name, cases, max_cost_usd=args.max_cost))
            for name, model in _build_models(args.model)
        ]
    except ApimendError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    table = render_table(results)
    print(table)
    for r in results:
        for note in r.notes:
            print(f"note: {r.model}: {note}")
    print(
        f"targets: recall >= {RECALL_TARGET:.0%}, precision >= {PRECISION_TARGET:.0%}, "
        "every case measured"
    )
    if args.out is not None:
        with args.out.open("a", encoding="utf-8") as fh:
            fh.write(table + "\n\n")
    return 0 if all(r.score.passes for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
