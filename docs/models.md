# Tested models

apimend works with any `provider:model` string, but a model counts as **supported** for a role
only once it meets that role's targets in the eval suites ([evals/README.md](../evals/README.md)).
These are the models that have met them so far. Every run, with its full scores, is in
[evals/RESULTS.md](../evals/RESULTS.md).

| Role (`.apimend.yml` key) | Eval suite and target | Passed | Last run |
|---|---|---|---|
| Analyst (`analyst`) | 3 repos: call-site recall ≥ 95%, precision ≥ 90% | `groq:openai/gpt-oss-120b`, `groq:qwen/qwen3.8-27b` (both 100% / 100%) | 2026-12-03 |
| Planner, Fixer, Critic (`planner`, `fixer`, `critic`) | fix suite: ≥ 80% of expected fixes verified, 0 bad PRs | `openai-chat:nvidia/nemotron-3-ultra-550b-a55b` (17/18 expected fixes verified, 0 bad PRs) | 2026-12-16 |
| Comment classifier (`liaison`) | 8 comments: accuracy ≥ 85%, keyword recall ≥ 80%, 0 leaks | `groq:openai/gpt-oss-120b` (100%, 100%, 0 leaks) | 2026-12-05 |
| Outcome learner (`liaison`) | 7 closed PRs: rule recall and precision ≥ 80%, 0 leaks | `groq:openai/gpt-oss-120b` (100%, 100%, 0 leaks) | 2026-12-05 |
| Watcher (`watcher`) | none yet | not measured | |

What the table does not say:

- A model missing from a row has not been tested for that role. It may work; it is not
  supported until it passes.
- Results are for these suites, which use small demo repos. Larger repos can need a stronger
  model, more repair rounds or a bigger budget.
- On 2026-12-03 Groq stopped both Analyst models on one of the three repos: `gpt-oss-120b` with a
  rate limit (HTTP 429), `qwen3.8-27b` with HTTP 413. Static analysis finds all of that repo's
  calls, so the scores were not affected, but neither model was tested on it: both have to run
  the Analyst suite again.
- Free tiers change their models and limits. The dates say when each result was measured, not
  that the model is up today (see [the limits below](#limits-of-the-free-tiers)).
  `openai-chat:mistralai/mistral-large-4-1t-a52b` passed the fix suite until 2026-12-15, but
  NVIDIA has since retired it (requests return 410 Gone).

## A setup tested on free tiers

Each model here met its role's target on a free tier: Groq (`GROQ_API_KEY`) and NVIDIA's
OpenAI-compatible endpoint (`OPENAI_API_KEY` set to the NVIDIA key, `OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1`).

```yaml
models:
  default: openai-chat:nvidia/nemotron-3-ultra-550b-a55b   # planner, fixer, critic
  analyst: groq:openai/gpt-oss-120b
  liaison: groq:openai/gpt-oss-120b   # comment classifier and outcome learner
```

With the CLI, install both extras: `pipx install 'apimend[openai,groq]'`. In the GitHub Action,
pass all three variables through `model-env`. Free-tier prompts may be used by the provider:
use them on code you are allowed to share. For private code, use a paid key with a spend cap.

### Limits of the free tiers

- **There is no tested backup for the Fixer.** `nemotron-3-ultra-550b-a55b` is the only model that
  has passed the fix suite and that NVIDIA still lists. No model from another provider has been
  measured on the whole suite, so while NVIDIA is down, no supported model can fix `assisted`
  changes.
- **NVIDIA: the Fixer model can be down or slow.** On 2026-12-20 every request to it, however small,
  returned HTTP 400 (`DEGRADED function cannot be invoked`). On 2026-12-23 it answered again: one
  request for 20 tokens took 56 seconds, and in a real run each request took about 75. On 2026-12-24
  all 17 requests of a run returned HTTP 404, though NVIDIA still listed the model. A run stops
  waiting after 30 minutes by default (`budget.max_llm_minutes_per_run`).
- **Groq: 100 requests a day** for `gpt-oss-120b` on our free key, checked on 2026-12-20. Two scans
  and two runs of one small example with that model for every role used them up.

When a model is down, apimend still runs its deterministic analysis and fixes, but `assisted`
changes are not fixed: they become an issue for a human. To check that a model answers before you
rely on it, with its key and URL set:

```bash
curl -sS "$OPENAI_BASE_URL/chat/completions" \
  -H "Authorization: Bearer $OPENAI_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "nvidia/nemotron-3-ultra-550b-a55b", "max_tokens": 20,
       "messages": [{"role": "user", "content": "Say ok"}]}'
```

An answer with a `choices` list means the model is up, even if its `content` is `null`: the model
can spend all 20 tokens on reasoning.

Any other `provider:model` can be used meanwhile, but none has passed the fix suite. Its work is
still held to the same checks, and is never more than a draft PR.

## Adding a model

Run the suites for the role ([evals/README.md](../evals/README.md)), add the result to
`evals/RESULTS.md`, and add the model here only if it met every target. Never loosen a case or a
target to make a model pass.
