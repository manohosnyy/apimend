# S8 PR 3: Feature adoption (digest issue, piggyback notes, `adoption: pr`) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `category: feature` changes stop going into migration PRs. `apimend run` lists them in one "API opportunities" issue per repo, updated in place. It adds them as notes on migration PRs that edit the same call site, and opens a standalone feature PR only with `adoption: pr`. Outcome learning reads only commenters with write access, and the default workflow token's access to the permission endpoint is checked on live GitHub.

**Architecture:**
- `run_github` splits the manifest in two:
  - migration changes: every non-feature change, plus features with `adoption.replaces`;
  - feature changes: the rest.
- The migration pass runs as today, on the migration changes only.
- Before it, the feature changes go through the Watcher and Analyst on the same worktree (read-only, `stop_after=ANALYZED`) to find their call sites. `policy.route_feature` then routes each one: `skip`, `report`, `digest`, or a candidate for the feature pass.
- A pure `memory/digest.py` merges this run's entries into `RepoMemory.digest`. The orchestrator opens or PATCHes the digest issue, whose body ends with a `<!-- apimend:digest {...} -->` block holding the full state, so rebuild restores it exactly.
- Piggyback notes match feature call sites to the migration patch's applied site outcomes, by file and line.
- `adoption: pr` runs a second `Pipeline` on a fresh worktree with only the feature changes, on `apimend/<release>-features`.

**Tech Stack:** Python 3.11, pydantic v2, pydantic-ai (`FunctionModel`/`TestModel` in tests), httpx. No new runtime dependency.

**Spec:** `docs/superpowers/specs/2026-12-04-s8-memory-reviewers-design.md` §7 (this PR), §5.1 (`DigestMeta`, `RepoMemory.digest`, feature branch names), §2, §3, §8, §10. Feature policy: `docs/manifest-spec.md` §8. Architecture: `docs/design-doc.md` §4, §9, §13.

## Global Constraints

- `uv run ruff check . && uv run ruff format --check .`, `uv run pyright` (strict) and `uv run pytest` pass. Unit tests make no network or model calls. GitHub is `tests/github_fake.FakeGitHub`; git remotes are local bare repos.
- Hard rules:
  - `models/` imports nothing from the package.
  - `tools/` never imports `pydantic_ai`, `apimend.agents` or `apimend.orchestrator`.
  - `memory/` imports only `models/`, `tools/`, `errors`, `log`.
  - Only `orchestrator/` sequences agents.
- `Action` order (spec §7.1): `skip < report < digest < issue < draft_pr < pr`.
- Feature routing (spec §7.1):
  - `adoption.replaces` set → normal migration routing.
  - No call sites → `skip`, reason `feature not used here`.
  - `adoption: off` → `skip`. `digest` → `digest`. `pr` → a feature-pass candidate.
  - In the feature pass, anything that would be `issue` becomes `digest`.
  - Every result is capped by `autonomy`, so `autonomy: report` gives at most `report` and writes nothing.
- Features never go in the migration PR, except `replaces` features.
- Digest issue:
  - Title `API opportunities (apimend)`, label `apimend`, at most 50 entries, newest release first.
  - The body is regenerated each run and updated by PATCH (body only).
  - A closed digest issue is left closed, never updated, and never replaced by a new one; the run summary says so.
  - Dedup ignores the digest.
- Digest block: `<!-- apimend:digest {...} -->`. Its JSON is escaped like the meta block (`<`, `>`, `&` as `<`, `>`, `&`). The parser treats it as untrusted, as `parse_meta` does: length-bound before `json.loads`, `RecursionError` caught, never raises.
- Digest text caps (validated in `models/memory.py`):
  - `summary`, `benefit` and `suggest_when` ≤ 240 chars each, single line.
  - ≤ 10 sites per entry, each `file:line` ≤ 200 chars.
  - A rendered digest body over 60,000 chars drops its oldest entries until it fits.
- Feature branch: `apimend/<release>-features`, then `apimend/<release>-features-r<N>` (N from 2), the first name free locally and on GitHub. Old branches are never deleted.
- Manifest text (summary, benefit, suggest_when) rendered into an issue or PR body is escaped like other manifest text in `agents/liaison.py`, with `@`, `#N` and `GH-N` neutralised.
- Outcome learning reads a comment only when its author passes `GitHubClient.has_write_access`, the same check `respond` uses.
- Token rules unchanged.
- Commits: Conventional Commits ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Branch `feat/s8-adoption`. Don't push or open a PR unless the owner asks.

## Decisions this plan adds (design-doc §13 rows in Task 8)

1. **Feature call sites come from the run's own Analyst**, run once per run over the feature changes, read-only on the migration worktree, before the migration pass.
2. **Digest entries are keyed by change id and persist across releases.** An entry for a change in this run's manifest is refreshed (summary, benefit, `suggest_when`, sites). It is removed when this run finds no call sites for it, since the feature is no longer used here. Entries from other releases stay. `first_seen_run` never changes.
3. **"Adopted in #N"** marks an entry whose change is in an open or merged apimend PR (a feature PR or a `replaces` migration). Piggyback notes don't count.
4. **Which digest issue counts:** the one numbered in `RepoMemory.digest`, else the highest-numbered issue with a valid digest block. Others are ignored.
5. **Piggyback match:** a feature call site (file, line) equal to an applied migration `SiteOutcome` (file, line). Both are pre-edit coordinates.
6. **The feature pass reuses the migration stages and budget**, so the run's LLM budget covers both passes.
7. **Local `apimend fix` keeps fixing every change in the manifest.** Feature routing is a GitHub-mode policy, and `fix` is an explicit request on a local branch.

## Review Focus

1. **The digest issue was closed by the team:** nothing is written to it, no new digest issue is opened on this run or any later one, and the summary says so. Test in Task 6.
2. **The digest block in the issue body was edited into garbage, or grew past the bound:** the run rebuilds digest state from this run's entries alone, with a note, and the next PATCH replaces the block. Tests in Tasks 3 and 6.
3. **A feature summary contains `@team`, `#12` or a Markdown link** (manifest text from a community registry): it is neutralised in the digest body and in piggyback notes. Test in Task 5.
4. **`autonomy: report` with feature changes:** no issue is opened or PATCHed and memory isn't saved; the summary still lists the opportunities. Test in Task 6.
5. **`adoption: pr` where the feature fix fails verification:** no feature PR and no issue; the feature goes to the digest instead. Test in Task 7.

---

### Task 1: Models for digest and the `digest` action

**Files:**
- Modify: `src/apimend/models/delivery.py`, `src/apimend/models/memory.py`, `src/apimend/models/__init__.py`
- Test: `tests/models/test_digest_models.py`

**Interfaces:**
- Produces:
  - `Action = Literal["skip", "report", "digest", "issue", "draft_pr", "pr"]`.
  - In `models/memory.py`: `DIGEST_TEXT_LIMIT = 240`, `MAX_DIGEST_SITES = 10`, `DIGEST_SITE_LIMIT = 200`, `MAX_DIGEST_ENTRIES = 50`.
  - `DigestEntry(BaseModel, frozen, extra="forbid")` with fields:
    - `change_id`, `provider`, `release`, `published: str` (ISO date), `change_digest: str`;
    - `summary`, `benefit`, `suggest_when: str` (each ≤ `DIGEST_TEXT_LIMIT`, no newline);
    - `sites: list[str]` (≤ `MAX_DIGEST_SITES`, each ≤ `DIGEST_SITE_LIMIT`);
    - `first_seen_run: str`, `adopted_in: int | None = None`.
  - `DigestState(BaseModel, frozen, extra="forbid")`: `number: int | None = None`, `state: Literal["open", "closed"] = "open"`, `entries: list[DigestEntry]` (≤ `MAX_DIGEST_ENTRIES`).
  - `RepoMemory.digest: DigestState | None = None`. `version` stays `1`, and a `memory.json` without `digest` still parses.
  - `DigestIssue(BaseModel, frozen, extra="forbid")`: `number`, `state: Literal["open", "closed"]`, `url`, `body`, `digest: DigestState`.

- [ ] **Step 1: Write failing tests**:
  - `test_action_order_includes_digest_between_report_and_issue`: checks `get_args(Action)`.
  - `test_digest_entry_rejects_long_or_multiline_text`
  - `test_digest_entry_caps_sites`
  - `test_digest_state_caps_entries_at_50`
  - `test_repo_memory_without_digest_still_parses`: a PR 1 `memory.json` string.
  - `test_repo_memory_round_trips_digest`
- [ ] **Step 2: Run** `uv run pytest tests/models/test_digest_models.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Update `orchestrator/policy.py`'s `ACTION_ORDER` to `("skip", "report", "digest", "issue", "draft_pr", "pr")` in the same commit, so `most_conservative` stays total.
- [ ] **Step 4: Run** the same command plus `uv run pytest tests/models tests/orchestrator/test_policy.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(models): digest state and the digest action`

---

### Task 2: Feature routing policy and the manifest split

**Files:**
- Modify: `src/apimend/orchestrator/policy.py`
- Create: `src/apimend/orchestrator/features.py`
- Test: `tests/orchestrator/test_policy.py`, `tests/orchestrator/test_features.py`

**Interfaces:**
- Consumes: `Action` (Task 1), `registry.schema.Manifest`, `Change`, `Adoption`, `config.ApimendConfig.adoption: Literal["off", "digest", "pr"]`.
- Produces:
  - `policy.route_feature(event: ChangeEvent, *, call_sites: int, adoption: Literal["off", "digest", "pr"], autonomy: Autonomy) -> Decision`. It gives:
    - `skip` with reason `feature not used here` when there are no sites;
    - `skip` with reason "adoption `off`";
    - `digest` with reason "adoption `digest`";
    - `pr` with reason "adoption `pr`: feature pass", meaning a candidate.
    - The result is always capped by `autonomy` through `most_conservative`.
  - `features.split_manifest(manifest: Manifest) -> tuple[Manifest, Manifest | None]`. The first manifest holds the migration changes: non-feature, or feature with `adoption.replaces`. The second holds the remaining features, or is `None` when there are none. Both keep the release and provider. A manifest with no migration changes returns a first manifest with an empty `changes` list. If `Manifest` forbids an empty list, return `None` for it too, with the type `tuple[Manifest | None, Manifest | None]`, and say so in the report.
  - `features.feature_branch(gh: GitHubClient, repo: Path, release: str) -> str`: `apimend/<release>-features`, else `-features-r<N>` from 2, the first name free locally and on GitHub. Generalise `memory_run.free_branch` with a `base` parameter rather than copying it.

- [ ] **Step 1: Write failing tests**:
  - `test_route_feature_without_sites_is_skip_not_used_here`
  - `test_route_feature_adoption_off_digest_pr`, parametrized.
  - `test_route_feature_is_capped_by_report_autonomy`: `autonomy="report"` with `adoption="digest"` gives `report`.
  - `test_split_keeps_replaces_features_with_migrations`
  - `test_split_without_features_returns_none`
  - `test_feature_branch_takes_first_free_suffix`
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_policy.py tests/orchestrator/test_features.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(orchestrator): route feature changes and split them from migrations`

---

### Task 3: Digest block and digest issue on GitHub

**Files:**
- Modify: `src/apimend/tools/github.py`, `tests/github_fake.py`
- Test: `tests/tools/test_github_digest.py`

**Interfaces:**
- Consumes: `DigestState`, `DigestIssue` (Task 1).
- Produces, in `tools/github.py`:
  - `DIGEST_PREFIX = "<!-- apimend:digest "` and `DIGEST_TITLE = "API opportunities (apimend)"`.
  - `render_digest_meta(state: DigestState) -> str`: escaped like `render_meta`.
  - `parse_digest_meta(body: str | None) -> DigestState | None`: reads the last block. It is bounded at 120,000 chars before `json.loads` (a valid block fits the 60,000-char body rule, so this only stops abuse), catches `ValueError`, `ValidationError` and `RecursionError`, and never raises.
  - `GitHubClient.tracked_and_digest() -> tuple[list[TrackedItem], list[DigestIssue]]`. One listing feeds both: items with a valid meta block, and issues (not PRs) with a valid digest block. `list_tracked()` returns `tracked_and_digest()[0]`, with unchanged behaviour.
  - `GitHubClient.update_issue_body(number: int, body: str) -> None`: `PATCH /issues/{n}` with `{"body": body}` only.
- In the fake: digest issues come back from the issue listing like any labelled issue, and `PATCH /issues/{n}` with only a body updates it.

- [ ] **Step 1: Write failing tests**:
  - `test_digest_meta_round_trips_and_escapes`
  - `test_parse_digest_meta_untrusted`: invalid JSON, a wrong schema, 2,000-deep nesting and an oversize payload all return `None`.
  - `test_tracked_and_digest_reads_both_from_one_listing`: assert exactly one listing request.
  - `test_list_tracked_ignores_digest_issues`
  - `test_update_issue_body_patches_only_the_body`
- [ ] **Step 2: Run** `uv run pytest tests/tools/test_github_digest.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command plus `uv run pytest tests/tools -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tools): digest block and digest issue listing`

---

### Task 4: Digest state in memory, and writers-only outcome learning

**Files:**
- Create: `src/apimend/memory/digest.py`
- Modify: `src/apimend/memory/rebuild.py`, `src/apimend/memory/sync.py`, `src/apimend/orchestrator/memory_run.py`
- Test: `tests/memory/test_digest.py`, `tests/memory/test_rebuild.py`, `tests/orchestrator/test_memory_run.py`

**Interfaces:**
- Consumes: Tasks 1 and 3.
- Produces:
  - `memory.digest.choose_digest(issues: Sequence[DigestIssue], memory: RepoMemory) -> DigestIssue | None` (Decision 4).
  - `memory.digest.merge_digest(state: DigestState | None, fresh: Sequence[DigestEntry], *, release: str, released: Collection[str], adopted: Mapping[str, int]) -> DigestState`. It applies Decision 2: `released` is this run's feature change ids; a change in `released` but missing from `fresh` loses its entry. It applies Decision 3 through `adopted` (change id → PR number). It sorts by `published` descending, then `change_id`, and caps at 50 entries, dropping the oldest. It keeps `number` and `state` from `state`.
  - `memory.digest.adopted_changes(memory: RepoMemory) -> dict[str, int]`: change id → number of an open or merged apimend PR that lists it.
  - `rebuild(tracked, digest: DigestIssue | None = None)` and `apply_tracked(memory, tracked, digest: DigestIssue | None = None)` set `memory.digest` from the digest issue: its block, plus `number` and `state` from GitHub.
  - `memory_run.reapply(memory, numbers, *, digest: DigestState | None = None)`: on a CAS retry, also re-applies the digest state this run wrote.
  - Outcome learning: `memory_run._outcome` drops every comment whose author fails `gh.has_write_access`, before the learner sees the thread. It logs `memory.comment_ignored` with reason "no write access".

- [ ] **Step 1: Write failing tests**:
  - `test_merge_digest_refreshes_keeps_first_seen_and_drops_unused`
  - `test_merge_digest_keeps_other_releases_entries`
  - `test_merge_digest_marks_adopted`
  - `test_merge_digest_sorts_newest_release_first_and_caps_50`
  - `test_choose_digest_prefers_memory_number_then_highest`
  - `test_rebuild_restores_digest_exactly`: rebuild from a digest issue equals the state that was written.
  - `test_cas_retry_reapplies_digest`
  - `test_outcome_learning_ignores_read_only_commenters`: the fake's `set_permission(login, "read")`, and the learner's prompt doesn't contain that comment.
- [ ] **Step 2: Run** `uv run pytest tests/memory tests/orchestrator/test_memory_run.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command plus `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(memory): digest state, rebuild and writers-only outcome learning`

---

### Task 5: Rendering the digest body and piggyback notes

**Files:**
- Modify: `src/apimend/agents/liaison.py`
- Test: `tests/agents/test_liaison_adoption.py`

**Interfaces:**
- Consumes: `DigestState`, `DigestEntry`, `render_digest_meta`, `DIGEST_TITLE`.
- Produces:
  - `MAX_DIGEST_BODY = 60_000`.
  - `render_digest(state: DigestState) -> tuple[str, DigestState]`: the issue body and the state actually rendered.
    - The body has an intro line, then one section per entry: provider and release, summary, benefit, "Suggested when: …", sites as `` `file:line` `` bullets, "Adopted in #N" when set, and "First seen in run `…`".
    - Then `---`, the never-merges line, and `render_digest_meta(rendered_state)`.
    - When the body exceeds `MAX_DIGEST_BODY`, the oldest entries are dropped until it fits. The returned state is what was rendered, so the block and the visible text always agree.
  - `Opportunity(BaseModel, frozen)`: `change_id`, `summary`, `benefit`.
  - `with_opportunities(body: str, opportunities: Sequence[Opportunity]) -> str`: inserts a `## Related API opportunities` section (summary and benefit per bullet) before the PR body's closing `---` footer. The meta block stays last. An empty list returns `body` unchanged.
  - `StaticLiaison(*, features: bool = False)`: with `features=True`, a PR title is `feat(<provider>): adopt API <new> features`, and the intro says it is an opt-in feature PR (`adoption: pr`).
- All manifest text goes through the same escaping as other manifest text in this module, plus `_inert_refs`.

- [ ] **Step 1: Write failing tests**:
  - `test_render_digest_lists_entries_newest_release_first_with_block_last`
  - `test_render_digest_drops_oldest_to_fit_60000`: the returned state equals the parsed block.
  - `test_digest_neutralises_mentions_refs_and_links` (Review Focus 3): `@team`, `#12`, `GH-3` and `[x](http://e)` in the summary come out inert.
  - `test_with_opportunities_inserts_before_footer_and_keeps_meta_last`
  - `test_with_no_opportunities_is_identity`
  - `test_feature_liaison_title_and_intro`
- [ ] **Step 2: Run** `uv run pytest tests/agents/test_liaison_adoption.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command plus `uv run pytest tests/agents -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(agents): digest issue body and related-opportunity notes`

---

### Task 6: Digest and piggyback in `run_github`

**Files:**
- Modify: `src/apimend/orchestrator/github_run.py`, `src/apimend/orchestrator/features.py`, `src/apimend/report.py` (summary lines)
- Create: `tests/fixtures/manifests/acmepay-features.yaml`
- Test: `tests/orchestrator/test_github_run_adoption.py`

**Interfaces:**
- Consumes: Tasks 1–5.
- Produces:
  - `features.analyze_features(manifest: Manifest, stages: Stages, workspace: Path, repo: Path) -> RunState`: Watcher plus Analyst only (`stop_after=Stage.ANALYZED`), read-only.
  - `features.digest_entries(state: RunState, manifest: Manifest, decisions: Sequence[Decision], run_id: str) -> list[DigestEntry]`: one entry per `digest` decision. `benefit` and `suggest_when` come from the change's `adoption` block; a feature without one uses `summary` and `""`. `published` is `manifest.release.published`. Sites are `file:line` from the impact report.
  - `features.opportunities_for(patch: Patch, state: RunState, manifest: Manifest, decisions: Sequence[Decision]) -> list[Opportunity]` (Decision 5). Skipped under `adoption: off`.
  - `RunResult.digest: DigestIssue | None` and `RunResult.feature_decisions: list[Decision]`. The summary lists each feature's decision and the digest issue URL, or says "digest issue #N is closed; not updated".
- Behaviour in `run_github`:
  1. Split the manifest (Task 2). The migration pass and dedup digests use only migration changes. Dedup of feature changes uses the same `handled_changes`, so a feature already in an open or merged feature PR is skipped.
  2. Analyse and route the features before the migration pass, in the migration worktree (Decision 1).
  3. After the migration pass, add the opportunities to the migration PR body with `with_opportunities` before opening it.
  4. When `write` is on and there are digest entries or an existing digest:
     - choose the digest issue;
     - merge;
     - if the digest is closed, add the note and write nothing to the issue;
     - if there is no digest issue and the merged state has entries, open one with `DIGEST_TITLE`;
     - if it is open and the body differs, call `update_issue_body`;
     - then save `memory.digest` with the memory save, and give `reapply` the digest.
  5. A digest block that won't parse rebuilds from this run's entries, with a note (Review Focus 2).
  6. Features are handled even when the migration pass has nothing to do: every migration change already handled (today's early return), or a manifest with only feature changes. The early return moves after the feature analysis and digest update.
- Fixture `acmepay-features.yaml` (release `acmepay-2026-11-01`) holds:
  - the existing `charges-source-renamed` breaking change;
  - a feature `acmepay/2026-11-01/version-header` on `POST /v1/charges` (`bump_version` transform, `adoption: {suggest_when: …, benefit: …}`) with the same call site as the rename, so it gets a piggyback note;
  - a feature on an operation `examples/sample-repo` never calls, which is skipped as "feature not used here".

- [ ] **Step 1: Write failing tests** with `FakeGitHub` and a local bare remote, following `tests/orchestrator/test_github_run.py`'s `_run` helper:
  - `test_feature_goes_to_digest_not_into_the_migration_pr`: the PR diff has no `Acme-Version` change; one digest issue is titled `API opportunities (apimend)`.
  - `test_migration_pr_gets_related_opportunity_note`
  - `test_unused_feature_is_skipped_not_listed`
  - `test_second_run_patches_digest_in_place`: still one digest issue, PATCHed only if the body changed, and `first_seen_run` unchanged.
  - `test_closed_digest_is_left_closed_and_not_replaced` (Review Focus 1)
  - `test_garbage_digest_block_is_rebuilt_with_note` (Review Focus 2)
  - `test_report_autonomy_writes_no_digest` (Review Focus 4)
  - `test_adoption_off_skips_features_and_adds_no_note`
  - `test_deleting_state_branch_rebuilds_digest_equal`
  - `test_features_still_digested_when_all_migrations_are_handled`
  - `test_feature_only_manifest_opens_no_migration_pr`
  - `test_memory_scan_still_finds_no_code_or_secrets`: extend the done-when 3 scan to the digest block.
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_github_run_adoption.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command plus `uv run pytest -q`. Expected: PASS, and every existing `test_github_run.py` test unchanged.
- [ ] **Step 5: Commit** `feat(orchestrator): digest issue and piggyback notes in GitHub mode`

---

### Task 7: `adoption: pr` feature pass

**Files:**
- Modify: `src/apimend/orchestrator/github_run.py`, `src/apimend/orchestrator/features.py`
- Test: `tests/orchestrator/test_github_run_adoption.py`

**Interfaces:**
- Consumes: Tasks 2, 5 and 6.
- Produces:
  - `features.run_feature_pass(...) -> FeaturePassResult`. The implementer picks the exact parameters; reuse `run_github`'s locals instead of rebuilding stages. It:
    - runs `Pipeline` on a fresh `sandbox.worktree(repo)` with the feature-pass candidates only, using the same stages and budget (Decision 6) and `StaticLiaison(features=True)`;
    - routes with `policy.route_all`, then maps every `issue` to `digest`;
    - for a verified PR delivery, commits and pushes to `features.feature_branch(...)` and opens the PR, with the same refuse-unverified check and delete-branch-on-failure as the migration PR;
    - records the PR in memory like the migration PR.
  - `FeaturePassResult`: `opened: tuple[Delivery, CreatedItem] | None`, `branch: str | None`, `to_digest: list[Decision]`, `notes: list[str]`.
  - The candidates routed to `digest` join the digest entries (Task 6, step 4) on the same run.

- [ ] **Step 1: Write failing tests**:
  - `test_adoption_pr_opens_a_standalone_feature_pr_on_features_branch`: the branch is `apimend/acmepay-2026-11-01-features`, the title starts `feat(acmepay)`, and the migration PR is separate and has no `Acme-Version` change.
  - `test_feature_pr_branch_takes_r2_when_features_branch_exists`
  - `test_failed_feature_verification_goes_to_digest_not_issue` (Review Focus 5): use a FunctionModel fixer that breaks the tests, or a fixture whose feature transform fails the contract.
  - `test_feature_pr_dedups_next_run`: the second run opens no feature PR, and the digest entry shows "Adopted in #N".
- [ ] **Step 2: Run** `uv run pytest tests/orchestrator/test_github_run_adoption.py -v`. Expected: FAIL on the new tests.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command plus `uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(orchestrator): opt-in standalone feature PRs (adoption: pr)`

---

### Task 8: Docs, plan ticks and the live permission check

**Files:**
- Modify:
  - `docs/design-doc.md` (v0.13 line; §9 adoption; §13 rows)
  - `docs/manifest-spec.md` §8: say a feature without an `adoption` block is digested with its summary as the benefit
  - `README.md`: an "Feature suggestions" section covering `adoption: off | digest | pr`, the digest issue and closing it to turn it off
  - `IMPLEMENTATION_PLAN.md`: tick the S8 adoption task
  - `docs/runbooks/live-checks.md` (create)

**Interfaces:**
- §13 rows:
  - spec §8's two PR 3 rows ("`digest` action and feature routing", "digest issue lifecycle");
  - Decisions 1–7 above;
  - writers-only outcome learning.
- `docs/runbooks/live-checks.md` (the live permission check, done by the owner since it needs a real workflow run):
  1. In `manohosnyy/apimend-demo`, copy `examples/workflows/apimend-respond.yml` with the default `github-token`.
  2. As a collaborator with write access, comment `/apimend fix re-run` on an open apimend PR. Expected: a reply, and in the log no `github.permission_unknown` warning.
  3. As a read-only collaborator, if one is available, comment the same. Expected: ignored with "the commenter has no write access".
  4. If step 2 logs `github.permission_unknown` with a 403, the default token can't read permissions. Record it in the runbook and design-doc §13. The fix is then a follow-up, to be decided by the owner: give the workflow a token that can, or a different check.

- [ ] **Step 1: Update the docs and ticks.**
- [ ] **Step 2: Run** `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run pyright`. Expected: all pass.
- [ ] **Step 3: Commit** `docs: S8 adoption decisions, feature setup, live permission check runbook`
- [ ] **Step 4: Hand the runbook to the owner.** The final report names the steps and asks the owner to run them on the demo repo. The result is recorded in a follow-up commit, or in the next PR if the PR has already merged.
