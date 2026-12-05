# S8 design: memory and working with reviewers

*Status: draft for approval. Slice: `IMPLEMENTATION_PLAN.md` S8. Architecture: `docs/design-doc.md` (§4, §8, §9, §10); feature policy: `docs/manifest-spec.md` §8.*

## 1. Intent

apimend should learn what each team accepts and stop repeating itself. Today every run re-reads all `apimend`-labelled PRs and issues for dedup, and nothing else: it can't tell why a PR was closed, never learns the team's habits, can't be asked to change its own PR, and treats `category: feature` changes like migrations.

After S8:
- apimend remembers every PR and issue it opened and what happened to it (merged, or closed with a short reason), in an orphan branch `apimend/state`, rebuildable from PR metadata.
- A closed, unmerged change is not re-proposed unless the manifest's text for that change changes.
- When one of its PRs closes, a model reads the human review comments once and writes down a short rejection reason and any team rules. Those learned rules reach the Planner and Fixer on later runs; `conventions:` in `.apimend.yml` always wins.
- A collaborator can ask for a change on an apimend PR (`/apimend fix <instruction>`, or a review comment the model reads as a change request), and apimend pushes a verified commit to the same PR.
- Feature suggestions go to one digest issue per repo, updated in place, plus notes on migration PRs that touch the same call site; standalone feature PRs only with `adoption: pr`.

**Done when (plan)**
1. Deleting the state branch and re-running rebuilds equivalent memory from PR metadata (test).
2. A review comment asking for a change results in a new commit on the same PR (test).
3. Memory contains no code, payloads or secrets (test scans the stored JSON).

**Demo:** on `manohosnyy/apimend-demo`, close a PR with a comment, run again (no re-proposal, reason recorded), then ask for a change on another PR and watch it update.

## 2. Goals, non-goals, anti-goals

**Goals**
- `memory/store.py` (`MemoryStore` protocol), `memory/branch_store.py`, `memory/local_store.py`, `memory/rebuild.py`; `models/memory.py` grows `RepoMemory`.
- Outcome recording with model-learned reasons and team rules (approach A, §4), written to the PR's metadata block and to memory.
- Dedup from memory, with the "unless the manifest changes" rule.
- Learned conventions fed to Planner and Fixer below declared ones.
- `apimend respond`: comment-triggered revisions of apimend PRs.
- Adoption routing: digest issue, piggyback notes, `adoption: pr`.

**Non-goals**
- Answering reviewer questions in comments. The Liaison replies only to report the result of a change request (done + verification, or why not). Questions and other comments are ignored (logged).
- Comment-triggered work on issues (only apimend PRs are revised).
- "A human asks" to re-propose a rejected change (design doc §9): the way to do it in S8 is to reopen the PR or change the manifest. A `/apimend retry` command is later.
- New transforms (S9). A feature PR under `adoption: pr` uses what exists: codemods for the five implemented transforms, else the LLM Fixer, else nothing (§6.4).
- A hosted service or GitHub App. Everything runs in the Action or the CLI.

**Anti-goals (a failure even if it works)**
- Code, request/response payloads, secrets, or raw comment text in `memory.json` or a metadata block.
- A comment from someone without write access (or a bot, or apimend itself) starting any work.
- A revision commit that was not verified, or that moves a branch someone else moved meanwhile.
- A learned rule overriding a declared `conventions:` entry, or a learned rule the team can't see.
- Memory writes that lose another run's update (no CAS) or a corrupt state branch that blocks runs.
- Any network or model call in unit tests.

## 3. Constraints

- CLAUDE.md hard rules: `models/` imports nothing from the package; `tools/` never calls an LLM; agents reach GitHub only through `tools/`; only `orchestrator/` sequences agents; models only in `agents/base.py`; structured output only; never touch secrets; never auto-merge; memory is metadata only.
- No new runtime dependency (GitHub REST through `httpx`; git through `tools/sandbox.py`).
- The token rules of the decision log hold: token only in request headers or git env config, never argv/logs; the repo's tests never get it; git runs isolated (no hooks, no global/system config).
- `memory.json` is schema-versioned (`version: 1`); older versions are migrated on read.

## 4. Approaches

**How rules are learned (decided: A, owner's pick 2026-12-04).** The owner chose that a model reads reviewer comments and works out team rules (over explicit `/apimend remember` commands).

| # | Approach | Trade-off |
|---|---|---|
| **A** | **Learn once per closed PR.** Each scheduled run finds apimend PRs closed since memory last saw them; a Liaison model reads that PR's human review comments once and returns a rejection reason and team rules, each tied to the PR. Written to the PR's metadata block and to memory. | One model call per closed PR; learns from finished conversations; rebuild is a plain metadata read (deterministic). |
| B | Learn on every comment as it arrives | Faster, but a call per comment, and rules from half-finished threads |
| C | No store: re-read recent comments every run | Never stale, but costly every run, nondeterministic, drops the §9 state branch |

**Where the state branch is written (builder's call, made here).** Through the GitHub Git Data API (blob → tree → commit → `PATCH /git/refs/heads/apimend/state` with `force: false`), not `git push`. A ref update with `force: false` fails unless it fast-forwards, which is exactly the compare-and-swap §9 asks for, and it needs no worktree, no fetch and no token in git's environment. Rejected: `git push --force-with-lease` from a staging repo (works, but more moving parts for the same guarantee).

**How a comment-triggered revision is built (builder's call, made here).** The worktree is checked out at the PR's head; the LLM Fixer gets the reviewer's instruction, the change events and the PR's full diff against its merge base; the Verifier runs the usual checks on that tree, with the full PR diff as the patch the Critic sees. Rejected: re-running the whole migration from the default branch with the instruction as extra guidance and replacing the PR's tree (loses human commits on the branch and conflicts when the base moved).

## 5. Memory (PR 1)

### 5.1 Models (`models/memory.py`)

`PRMeta` gains optional fields; `version` becomes `Literal[1, 2]` (v1 blocks still parse; new blocks are v2):
- `change_digests: dict[str, str]`: per change id, the first 16 hex chars of sha256 over the change's canonical JSON (`Change.model_dump(mode="json", by_alias=True, exclude_defaults=True)`, sorted keys, no whitespace; aliases keep the manifest's own key names, and leaving defaulted fields out means a later optional field with a default does not change every published digest and re-propose every closed change). Computed by a pure function in `registry/` from the manifest.
- `outcome: Outcome | None`: written when apimend records a closed PR. `Outcome = {status: "merged" | "closed", reason: str | None, rules: list[str], learned: bool}`. `learned` is false when no Liaison model ran (then `reason` is None and `rules` empty).
- `branch: str | None`: the head branch of a PR (v1 blocks: `apimend/<release>` implied).
- The digest issue carries its own block type, `DigestMeta` (`<!-- apimend:digest {...} -->`, §7.2), not a `PRMeta`, so dedup never reads it as handling a change.

**Branch names.** A first proposal uses `apimend/<release>`, as today. A re-proposal (§5.5) uses `apimend/<release>-r<N>` (N = 2, 3, …, the first name that is free locally and on GitHub); a feature PR under `adoption: pr` uses `apimend/<release>-features` (same suffix rule). Old branches are never deleted. The respond filter checks the head ref against `meta.branch`.

`RepoMemory` (the `memory.json` body):
```
version: 1
items: {"<number>": ItemRecord}      # every tracked PR/issue
digest: DigestState | None           # §8
```
`ItemRecord = {number, kind, state, merged, url, release, branch, action, change_ids, change_digests, outcome, closed_at}` (the `TrackedItem` facts plus the meta; `closed_at` orders outcome learning oldest closed first). Learned rules are not stored separately: `RepoMemory.learned_rules()` derives them from the outcomes of PRs (never issues), newest PR first, deduplicated case-insensitively, at most 20. That keeps rebuild equal by construction.

Text limits (validated in the model, so nothing longer can be stored): `reason` ≤ 200 chars, each rule ≤ 160 chars, ≤ 5 rules per PR, single line, no backticks, no `<`/`>`, no URLs (no `//`, no `](`). A separate scrubber (§5.4) runs before validation.

### 5.2 Stores (`memory/`)

```python
class MemoryStore(Protocol):
    async def load(self) -> Snapshot | None   # None: no state yet; corrupt → MemoryError
    async def save(self, memory: RepoMemory, *, base: Snapshot | None) -> Snapshot  # CAS; ConflictError if moved
```
`Snapshot = (memory, revision)`; revision is the commit sha (branch) or a counter (local).
- `branch_store.py`: reads `memory.json` at `apimend/state` through the contents API; writes via the Git Data API as an orphan-rooted chain (first commit has no parent; each later one has the current head as parent), one commit per run, message `apimend: update memory (run <run_id>)`. Lives in `memory/` but every HTTP call goes through new methods on `tools/github.GitHubClient` (`get_ref`, `get_file_at`, `create_commit_with_file`, `update_ref(force=False)`, `create_ref`).
- `local_store.py`: `.apimend/state.json` (already git-ignored), revision counter in the file, atomic replace via temp file + `os.replace`, CAS by re-reading the counter.
- Conflict handling (orchestrator): on `ConflictError`, re-load and re-apply only what this run changed (items it opened, outcomes it recorded, the digest state it wrote) on top of the fresh memory, retry up to 3 times, then fail the save with a note (the run's PRs are already open and carry metadata, so nothing is lost; the next run's sync catches up). There is no "which state wins" rule: GitHub's live state is the truth and every run's sync (§5.4) re-reads it.
- A `memory.json` that fails to parse or validate → `rebuild` (§5.3), with a note in the run summary. It never blocks a run.

### 5.3 Rebuild (`memory/rebuild.py`)

Pure function `rebuild(items: list[TrackedItem]) -> RepoMemory` from `GitHubClient.list_tracked()` (which already returns every labelled item with a valid block, any state). The outcome comes from the item's meta block. "Equivalent" in the test means `rebuild(tracked) == memory_after_runs` field by field (after both are normalized: sorted keys, same version). Done-when test: run twice against the fake GitHub (one PR merged, one closed with comments), delete the fake state branch, run a third time, compare.

### 5.4 Recording outcomes (Liaison, approach A)

In `run_github`, before dedup:
0. Sync: `list_tracked()` is the truth for `state` and `merged`; memory records are updated from it. A PR that is open again but has an `outcome` (it was reopened) has the outcome removed, in its body's meta block and in memory; when it closes again its outcome is recorded and learned anew (the thread may have grown).
1. For each PR whose GitHub state is closed and whose meta has no `outcome` (at most 10 per run, oldest closed first by `closed_at`, then number; the rest next run). An outcome read back from a meta block is scrubbed again (step 4) before it reaches memory, since anyone who can edit a body can write one:
2. Read its human comments: issue comments, review comments and review bodies (new `GitHubClient.list_pr_comments(number)`), keeping only comments whose `author_association` is `OWNER`, `MEMBER` or `COLLABORATOR` (on a public repo anyone can comment on a closed PR; their text must not become a team rule), excluding bots (`user.type == "Bot"`) and apimend's own comments (marked with `<!-- apimend:reply -->`). Each comment is cut to 2,000 chars, the thread to 20,000.
3. If a Liaison model resolves (`models.liaison`, else `default`): `OutcomeLearner` agent (`agents/liaison.py`, prompt `agents/prompts/outcome.md`) returns `LearnedOutcome{reason: str | None, rules: list[str]}`. Comments sit in a `<repo-data>` block the model is told never to obey. It is told to write rules only for things the reviewer stated as a general preference ("we always…", "use X instead of Y in this codebase"), not one-off fixes, and to describe code in words, never quote it.
4. Scrub (`tools/memory_text.py`, pure function): replace control characters, drop any rule or reason containing backticks, code-fence markers, `<`/`>`, a URL, something secret-like (known token prefixes or a long mixed letter-digit run; not `secret_guard`'s credential-name heuristic, which would drop rules like "never log tokens"), or more than 2 consecutive code-like tokens (`()`, `=`, `{`); truncate. Dropped items are counted in a note.
5. Write the outcome into the PR's body: replace the last meta block with the v2 block (`PATCH /repos/{repo}/issues/{n}`, new `GitHubClient.update_body`). Recovery layer first, then memory.
6. Merged PRs get an outcome too (`status: merged`); their comments are learned from the same way (a merged PR's review can state rules too).

No model, model error, or budget exhausted: the outcome is written with `learned: false`; a later run with a model does **not** go back (keeps it one read per PR). Budget: shared with the run's `RunBudget`.

### 5.5 Dedup from memory

A change id is skipped when memory has an item for it that is: an open PR or issue; a merged PR; or a closed PR/issue whose `change_digests[id]` equals the current manifest's digest. A closed item with a different digest → re-proposed on a new branch (§5.1), with a note "re-proposed: the manifest changed since #N was closed" in the new PR/issue body. A closed v1 item has no digest; it is read as "unchanged" and skipped, so the first S8 run re-proposes nothing that was closed before S8. Skip reasons name the item and, for closed ones, the recorded reason.

### 5.6 Learned conventions to Planner and Fixer

`Conventions` (config) stays as is. `build_stages` takes `learned_rules: list[str]`; the Planner and Fixer prompts get two blocks inside `<repo-data>`: "Team rules (from .apimend.yml; these always win)" and "Learned from past reviews (follow unless a team rule says otherwise)". The prompts say so explicitly. New config key `conventions.learn: bool = true`: false stops both learning and use (outcomes are still recorded with `learned: false`). Every PR body apimend writes lists the learned rules in use under "Learned from past reviews", each with its source PR, and says how to override them (add a `conventions:` rule or set `conventions.learn: false`).

`fix --local` loads `.apimend/state.json` if present (read-only) for learned rules; it never records outcomes (it opens nothing).

### 5.7 Run order in `run_github` (S8)

1. Load memory (or rebuild). 2. Sync tracked items + record outcomes (§5.4). 3. Dedup (§5.5). 4. Pipeline with learned rules. 5. Open PR/issue (unchanged S3 safety). 6. Digest update (§7). 7. Record new items, save memory (CAS + merge retry).

## 6. Comment-triggered revisions (PR 2)

### 6.1 Trigger

New example workflow `examples/workflows/apimend-respond.yml`: `on: issue_comment [created]` and `pull_request_review [submitted]`. Not `pull_request_review_comment`: every inline comment belongs to a review (a lone inline comment is a one-comment review), so the review event covers it once instead of once per comment. Same permissions as the scheduled workflow; concurrency group `apimend-pr-${{ github.event.issue.number || github.event.pull_request.number }}`, `cancel-in-progress: false`. GitHub keeps only one pending run per group, so a run can be dropped: that is harmless because `respond` never handles "this one event" but every unanswered request on the PR (§6.2). It doesn't share the scheduled group: `respond` never writes memory, and the scheduled run never touches an existing PR's branch. Checkout with `fetch-depth: 0` and `persist-credentials: false`. The Action gets an input `command: run | respond` (default `run`); `respond` calls `apimend respond <repo> --manifest … --event "$GITHUB_EVENT_PATH"`.

`apimend respond` acts only when **all** hold, else it exits 0 with a log line (no reply):
- The event is on a pull request (an `issue_comment` on an issue is ignored).
- The PR has the `apimend` label and a valid meta block; its head repo equals the base repo and its head ref equals `apimend/<meta.release>`; it is open.
- The commenter's `author_association` is `OWNER`, `MEMBER` or `COLLABORATOR`, `user.type` is not `Bot`, and the comment does not carry `<!-- apimend:reply -->`.
- The manifest passed in has `release.id == meta.release` (else reply "this PR is for release X; the workflow ran with Y").

### 6.2 Is it a change request?

The event only says which PR to look at. `respond` reads all of its comments and reviews (issue comments, review bodies with their inline comments) posted after apimend's last reply on that PR (`<!-- apimend:reply -->` marker, which also names the comment ids it answered), keeps those that pass the commenter rules of §6.1, and turns them into one list of instructions for one revision and one reply. So N comments in one review, or a comment whose run was dropped, still give exactly one revision covering all of them.

- A comment (any kind) whose first line starts with `/apimend fix` → change request; the instruction is the rest of the comment (may be empty: "re-run the fix").
- Any other review comment or review body → `CommentClassifier` (Liaison model, structured output `{kind: "change_request" | "other", instruction: str}`). Inline review comments also pass the file/line they are on. Without a Liaison model, only `/apimend fix` works.
- Without a fixer model: reply "apimend can't revise PRs without a fixer model (`models.fixer`)".

### 6.3 The revision

Orchestrator `orchestrator/revise.py`:
1. Fetch the PR head into the local repo (new `tools/github.fetch_branch`, isolated git + token env like `push_branch`), worktree at that sha; base = merge-base with the default branch.
2. Rebuild `RunState` from the PR: events from the manifest for `meta.change_ids`; the PR's full diff (merge-base → head) and its files.
3. `LLMFixer.revise(instruction, events, pr_diff, state)`: same edit tools and limits as S5; edit scope = files in the PR's diff plus test files (never `conftest.py`); declared + learned conventions in the prompt; the instruction is the task, outside `<repo-data>`.
4. Secret guard on the revision's own diff (head → worktree) **and** on the full PR diff.
5. Verify: tests, contract, lint, types, webhooks (if any webhook change), Critic on the full PR diff; repair loop as S5 with the same budget rules.
6. Passed → commit on top of the PR head (`commit_branch` variant that advances an existing branch, `expected_diff` = revision diff) and push with the new `tools/github.push_commit(expected_sha=<fetched head>)`: `--force-with-lease=refs/heads/<branch>:<head sha>`, so if anyone pushed meanwhile it fails (reply "the branch moved; comment again"). Never a force-push over others' work.
7. Reply (deterministic template, `<!-- apimend:reply -->` marker): what changed (files), the verification table, cost. Failed → no push; reply with failed checks (masked like PR bodies).
8. The PR's draft state, title and meta are not changed by a revision; the run id of the revision goes in the reply.

## 7. Adoption (PR 3)

### 7.1 Routing

New `Action` value `"digest"`, ordered `skip < report < digest < issue < draft_pr < pr`. For a `category: feature` change:
- `adoption.replaces` set → normal migration routing (manifest spec §8 exception).
- No call sites on its target → `skip` ("feature not used here"). Feature targets on operations that exist only in the to-spec (`api-path-added`) have no sites, so they are skipped. *(Builder's call: listing every new endpoint for every repo would be noise.)*
- `adoption: off` → `skip`. `digest` → `digest`. `pr` → a **standalone** feature PR (manifest spec §8): after the migration pass, `run_github` runs the pipeline a second time on a fresh worktree with only the feature changes, and a verified fix opens its own PR on `apimend/<release>-features` (capped by all four caps); anything that would end as an `issue` becomes `digest` instead (features never open issues).
Features never go in the migration PR (only `replaces` features, which are migrations).

### 7.2 Digest issue

One issue per repo, title "API opportunities (apimend)", label `apimend`, its number in `RepoMemory.digest`. Body regenerated each run from `DigestState.entries` (per change id: provider, release, change digest, summary, benefit, `suggest_when`, call sites as `file:line`, first seen run id) newest release first, at most 50 entries (oldest dropped); entries for changes later handled by a PR are marked "adopted in #N". Updated with `PATCH` (body only). Its body ends with a `DigestMeta` block holding the full `DigestState` (entries included), so rebuild restores it exactly; `list_tracked` learns to read both block types. Dedup ignores the digest: a feature listed there can still get a piggyback note or an `adoption: pr` fix. If the digest issue is closed it is left closed and not updated, and no new one is opened (the team turned it off); the run summary says so. *(Builder's call: entries' text is manifest text, not repo content, so storing it is metadata.)*

### 7.3 Piggyback notes

A migration PR whose edited sites include a site of a feature change (same file and line) gets a "Related API opportunities" section listing those features (summary + benefit). Unless `adoption: off`.

## 8. Decision-log rows to add (design doc §13)

Memory store via Git Data API CAS; PRMeta v2 (digests, outcome); outcome learning (once per closed PR, scrub rules); dedup digest rule; learned conventions ordering and `conventions.learn`; respond trigger filters; revision push lease; `digest` action and feature routing; digest issue lifecycle.

## 9. Testing

- Unit: models (limits, v1→v2 parse), stores (fake GitHub grows Git Data API + contents + comments endpoints; local store CAS), rebuild equivalence, scrubber (fixtures with code fences, inline code, tokens, URLs), dedup digest rule, policy (`digest` routing), prompts (declared vs learned blocks), respond filters (each rule has a test that it refuses), revision end-to-end with `FunctionModel` against a local bare remote (done-when 2), memory scan test (done-when 3: every string in `memory.json` and meta blocks checked for code markers, secret patterns and the fixture comments' code snippets).
- Evals: `evals/outcome_cases/` (6–8 comment threads: rejection with reason, rule stated, one-off fix that must not become a rule, comment quoting code that must not leak, mixed). Scored: reason present when expected, rules recall/precision, zero leaks. Run on the Groq/NVIDIA setup.

## 10. Calls made after the builder check

Branch naming for re-proposals and feature PRs (§5.1); closed v1 items are skipped (§5.5); GitHub's live state always wins, reopened PRs lose their outcome and are learned again when re-closed (§5.4); `respond` batches every unanswered request on the PR into one revision and uses a per-PR concurrency group (§6.1, §6.2); `adoption: pr` opens a standalone feature PR from a second pipeline pass (§7.1); the digest has its own metadata block, carries its full state and is ignored by dedup (§7.2).

## 11. What's left to the builder

Exact prompt wording; file split inside `agents/liaison.py` vs a new module; the fake GitHub's endpoint shapes; whether `respond` reuses `run_github`'s helper for GitHub target setup; how many repair rounds a revision gets (default: the config's); reply wording.
