# apimend evals

A model is "supported" for a role only if it meets that role's targets here (design doc §6).

## Analyst (S4)

Each case in `cases/*.yaml` names a consumer repo, a manifest, the `from_version` spec and the call sites every change is expected to hit (`file:line`, the line where the call starts). The runner scans each case with the LLM Analyst and scores the sites on `(change id, file, line)`, micro-averaged over all cases.

Targets: **recall ≥ 95%** and **precision ≥ 90%**.

```bash
export OPENAI_API_KEY=...  ANTHROPIC_API_KEY=...
uv run python -m evals.run --model openai:<model> --model anthropic:<model> --out evals/RESULTS.md
uv run python -m evals.run --model test        # offline harness check (finds no LLM sites)

# free tiers (no card): Google AI Studio and Groq
export GOOGLE_API_KEY=...  GROQ_API_KEY=...
uv run python -m evals.run --model google:<flash-model-id> --model groq:openai/gpt-oss-120b
uv run python -m evals.run --model <m> --case self-client
```

Free tiers report no price, so the table shows those runs as unpriced and `--max-cost` can't bound them; each case is still capped at 30 model requests. Groq's free tier allows about 200k tokens a day per model: if a full run hits it, run one `--case` at a time. Free-tier prompts may be used by the provider, so use them only on the demo repos.

Exit code: 0 when every model meets both targets, 1 otherwise, 2 for a setup error. `--max-cost` (USD, default 2.00) is the budget per model.

### Adding a case

1. Put the repo under `evals/repos/<name>/` (or reuse one in `examples/`).
2. Write `cases/<name>.yaml` with `repo`, `manifest`, `spec` and `expected`.
3. `uv run pytest tests/evals` checks that every expected line is where a call starts and that static analysis reports nothing outside the expected set.

Never loosen the expected sites or the scoring to make a model pass; fix the prompt or the tools instead.

Webhook handler sites (S7) are found by static analysis only: webhook events never reach the LLM Analyst (design-doc decision 8). They still count in `expected`, so they raise the LLM-free part of the score. Since S7, `sample-repo` expects `acme_shop/webhooks.py:12`, which moved the suite from 11 to 12 expected sites; the 2026-12-03 results in `RESULTS.md` predate it. Compare LLM-only recall across that change, not the totals.

## Fix (S5)

Each case in `fix_cases/*.yaml` names a consumer repo, a manifest, both specs (`spec` is the `from_version` one, `to_spec` the new one), an optional `python` for the repo's tests (default: the sample repo's `.venv`) and the outcome each change should get: `verified` or `issue`. The runner fixes each case on a temporary git copy of its repo with every LLM role on the model (Analyst, Planner, Fixer, Critic, plus the repair loop), routes the result with autonomy `pr`, and scores it:

- **verified**: routed to a (draft) PR, every check passed, and the Critic accepted.
- **issue**: routed to an issue.
- **bad PR**: any change routed to a PR whose verification did not pass. This must stay 0.

Target: **≥ 80% of the expected fixes verified, no bad PRs**, and every expected issue an issue.

| Case | Change | What makes it hard |
|---|---|---|
| `refund-desk` | `refunds-reason-required` | The tests assert the exact body, so they need updating too (usually one repair round) |
| `refund-wrapper` | `refunds-reason-required` | An httpx wrapper; the body comes from a helper. Only the LLM Analyst finds the site |
| `charge-lookup` | `charges-retrieve-moved` | The URL is built by a helper in another module, which the Fixer may not edit. Only the LLM Analyst finds the site |
| `charge-lookup-async` | `charges-retrieve-moved` | `httpx.AsyncClient(base_url=...)` with a relative f-string path. Only the LLM Analyst finds the site |
| `charge-export` | `list-charges-paginated` | `limit=100` is over the new cap of 50; the fix pages with `starting_after`. The URL uses a module constant, so only the LLM Analyst finds the site |

```bash
uv run python -m evals.run --suite fix --model groq:openai/gpt-oss-120b --out evals/RESULTS.md
uv run python -m evals.run --suite fix --model test     # offline harness check (verifies nothing)
uv run python -m evals.run --suite fix --model <m> --case refund-desk
```

Any OpenAI-compatible endpoint works through `openai-chat:<model>`, with its URL and key in a separate env file so they never redirect real OpenAI calls. The S5 target was measured this way on NVIDIA's free endpoint:

```bash
# ~/.config/apimend/eval-nvidia.env:  OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1  OPENAI_API_KEY=nvapi-...
set -a; . ~/.config/apimend/eval-nvidia.env; set +a
uv run python -m evals.run --suite fix --model openai-chat:mistralai/mistral-large-4-1t-a52b --reports /tmp/fix-reports
```

A fix case uses about 75–80K tokens, so Groq's free tier (200K tokens per model per day) finishes only two or three cases a day. Cases are independent: running each with `--case` in parallel cuts the wall time to one case's.

`--max-cost` is shared by all the cases of one model. Needs `uv sync --directory examples/sample-repo` (the repos' tests run on that interpreter).

`uv run pytest tests/evals` checks that every fix case's repo passes its own tests on the old API shape and fails the new spec's contract until it is fixed.
