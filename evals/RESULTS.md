# Analyst eval results

Run on 2026-12-03 with `uv run python -m evals.run --model groq:openai/gpt-oss-120b --model groq:qwen/qwen3.8-27b`, on Groq's free tier. Three cases, 11 expected call sites, 5 of which only the LLM can find.

| model | expected | found | TP | precision | recall | cost | pass |
|---|---:|---:|---:|---:|---:|---:|---|
| groq:openai/gpt-oss-120b | 11 | 11 | 11 | 100.0% | 100.0% | $0.0097 | yes |
| groq:qwen/qwen3.8-27b | 11 | 11 | 11 | 100.0% | 100.0% | $0.0448 | yes |


Notes:
- Both models are served by Groq, so this is two model families from one provider, not two providers. The project owner accepted this for S4.
- On `sample-repo`, the LLM step stopped early for both models (HTTP 429 for gpt-oss, a rate limit; HTTP 413 for qwen, request too large). All 3 of that case's sites are found by static analysis, so recall was unaffected, but neither model's LLM step was tested on that case.
- Costs are pydantic-ai's list-price estimates. The free tier doesn't charge them.
- Earlier attempts: `google:gemini-3.8-flash` returned HTTP 503 (overloaded) on every case. `google:gemini-4-hydrogen` reached 81.8% recall, then hit Google's rate limit. Before the `output_parse_failed` fix, gpt-oss-120b's LLM runs failed with HTTP 400 on `sample-repo-wrapped` and `self-client`. In this run that error didn't occur, so the fix is proven by unit tests, not by this run.

# Fix eval results (S5)

Run on 2026-12-03 with `uv run python -m evals.run --suite fix --model <m> [--case <c>]` on free tiers. Five cases, each expecting a verified fix. **The 80% target is not demonstrated yet:** every free-tier quota ran out before the suite could finish on any model.

| model | case | outcome | repair rounds | cost |
|---|---|---|---:|---:|
| groq:qwen/qwen3.8-27b | refund-desk | **verified** (draft PR, Critic accepted) | 1 | $0.0686 |
| groq:openai/gpt-oss-20b | refund-desk | **verified** (draft PR, Critic accepted) | 0 | $0.0099 |
| groq:openai/gpt-oss-20b | refund-wrapper | issue: the Critic's request got HTTP 429 | 0 | $0.0095 |
| groq:qwen/qwen3.8-27b | charge-export | issue: the Fixer's and the Critic's requests got HTTP 429 | 0 | $0.0520 |
| groq:openai/gpt-oss-120b | all five | not verified: HTTP 429 from about the second case on (daily token limit) | 0 | $0.0350 |
| all three Groq models, google:gemini-3.7-flash | charge-lookup, charge-lookup-async (and the rest on Gemini) | skip: the LLM Analyst's requests got HTTP 429 / 503, and static analysis finds no site in these repos | 0 | — |

Bad PRs: **0** in every run. Every rate-limited LLM step ended as an issue or a skip, never as a PR.

Notes:
- The S5 demo shape happened with a real model: on `refund-desk`, qwen's first edit added `reason` to both calls but not to the tests' exact-JSON expectations (`tests: 1 failed, 1 passed`); the repair round updated the tests, the Critic accepted, and the branch was committed. The scripted end-to-end test (`tests/test_fix_assisted.py`) is the guaranteed proof.
- That run also showed a bug, now fixed: the repair round's report listed only the site it touched, so a site fixed in round 1 was shown as `unresolved: not reported by the fixer`. An earlier round's checked claim now stands unless the model revises it.
- Four of the five repos need the LLM Analyst to find their sites, and the Analyst explores every change of the release (3 per case), which is where most of the free-tier tokens go.
- To finish the measurement, re-run when the daily quotas reset, one case at a time, or with a paid key: `uv run python -m evals.run --suite fix --model <m> --reports <dir> --out evals/RESULTS.md`.
