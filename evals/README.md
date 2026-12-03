# apimend evals

A model is "supported" for a role only if it meets that role's targets here (design doc §6).

## Analyst (S4)

Each case in `cases/*.yaml` names a consumer repo, a manifest, the `from_version` spec and the call sites every change is expected to hit (`file:line`, the line where the call starts). The runner scans each case with the LLM Analyst and scores the sites on `(change id, file, line)`, micro-averaged over all cases.

Targets: **recall ≥ 95%** and **precision ≥ 90%**.

```bash
export OPENAI_API_KEY=...  ANTHROPIC_API_KEY=...
uv run python -m evals.run --model openai:<model> --model anthropic:<model> --out evals/RESULTS.md
uv run python -m evals.run --model test        # offline harness check (finds no LLM sites)
uv run python -m evals.run --model <m> --case self-client
```

Exit code: 0 when every model meets both targets, 1 otherwise, 2 for a setup error. `--max-cost` (USD, default 2.00) is the budget per model.

### Adding a case

1. Put the repo under `evals/repos/<name>/` (or reuse one in `examples/`).
2. Write `cases/<name>.yaml` with `repo`, `manifest`, `spec` and `expected`.
3. `uv run pytest tests/evals` checks that every expected line is where a call starts and that static analysis reports nothing outside the expected set.

Never loosen the expected sites or the scoring to make a model pass; fix the prompt or the tools instead.
