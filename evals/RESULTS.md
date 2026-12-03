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
