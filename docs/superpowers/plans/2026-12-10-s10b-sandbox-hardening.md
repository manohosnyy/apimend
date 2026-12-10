# S10 PR 2: Sandbox and Action hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** close the cheap exploits from the S10 security review before launch.
- The repo's tests can no longer capture the push token through a planted `git`.
- The repo's git hooks and config can no longer change what apimend commits or pushes.
- Test processes that detach are killed on Linux.
- The Action's cache can't be poisoned.
- Outsiders can't start or cancel respond runs.
- `model-env` can't redirect the token or model traffic.

The architectural fix (a read-only verification job and a separate publish job) is the next PR.

**Architecture:**
- All git goes through one choke point in `tools/sandbox.py`. It runs a `git` binary resolved once from trusted system directories, never from `PATH`. Every git call gets `core.hooksPath=/dev/null` and `core.fsmonitor=false`. Children never see apimend's own venv on `PATH`.
- Commits are built with plumbing (`write-tree`, `commit-tree`), which runs no hooks. The result is re-checked against the verified diff, and pushes go by sha.
- On Linux, apimend becomes a child subreaper, so it can kill everything a command left behind.

**Tech Stack:** Python 3.11+, asyncio subprocesses (only in `tools/sandbox.py`), git plumbing, `ctypes` for `prctl` (Linux), GitHub Actions YAML, pytest.

**Spec:**
- The S10 security review (git-ignored; read it at `.superpowers/security/s10-security-review.md`): findings F1, F3, F4, F7, F8, I1 and the "Guarantees that hold" table G1–G18.
- `CLAUDE.md` hard rules 3 and 7, and "Shell out via `tools/sandbox.py` only".
- `docs/design-doc.md` §13 rows "Sandbox environment", "Token in the Action", "Model keys in the Action" and "Local fix delivery".

## Global Constraints

- **Subprocesses.** Only `tools/sandbox.py` starts processes, never through a shell (`tests/test_architecture.py`). No new runtime dependency.
- **Trusted git.**
  - Search `("/usr/bin", "/bin", "/usr/local/bin")` in that order.
  - A candidate qualifies only if neither its real path (`os.path.realpath`) nor the parent directory of that real path is writable by the current user (`os.access(..., os.W_OK)`).
  - `APIMEND_GIT` may name an absolute path instead (for unusual hosts). It is checked the same way.
  - No qualifying git is a `SandboxError` that names the directories searched and `APIMEND_GIT`.
- **Git isolation options.** Every git invocation starts with `-c core.hooksPath=/dev/null -c core.fsmonitor=false`.
- **Token-bearing git.** It runs with `PATH=/usr/bin:/bin` and `GIT_EXEC_PATH=<trusted git's --exec-path>`, in addition to the existing `_token_env` keys.
- **Children's PATH.** Every child's `PATH` drops entries equal to, or inside, `sys.prefix` (apimend's own environment). Compare `os.path.realpath`'d entries.
- **No regressions.** Every test listed in the review's G6, G7, G8 and G10 rows keeps passing unchanged.
- **Error messages** never contain the token (existing `_scrub`).
- **Repo rules.**
  - pyright strict, `ruff check` and `ruff format` pass.
  - Conventional Commits; each message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
  - Don't commit the security review or its probes.

## Review Focus

1. **A host whose only git is user-writable**, such as Homebrew git on macOS in `/opt/homebrew/bin` or a self-hosted runner. apimend must fail with a clear message that says how to set `APIMEND_GIT`. It must never silently fall back to `PATH`. Pinned in Task 1 (`test_trusted_git_refuses_writable_candidates`).
2. **A test that rewrites history after verification.** A `post-commit`, `reference-transaction` or `post-index-change` hook, or `core.hooksPath` / `core.fsmonitor` in `.git/config`, planted during the test run. The pushed commit must equal the verified diff, or nothing is committed. Pinned in Task 2.
3. **A detached grandchild** (`setsid` then `sleep`), on normal exit and on timeout. It must be gone when `run_command` returns. Concurrent `run_command` calls must not kill each other's live children. Pinned in Task 3 (Linux only).
4. **Local `apimend fix` on macOS** keeps working with the system git (`/usr/bin/git`) and the repo's own interpreter. Pinned by the existing `tests/test_fix_sample_repo.py`, which must pass locally.
5. **A respond comment from an outsider** never starts the job, and a skipped run never enters the concurrency group. Pinned in Task 4.

---

### Task 1: Git choke point and a clean PATH for children (F1)

**Files:**
- Modify: `src/apimend/tools/sandbox.py`
- Modify: `src/apimend/tools/github.py` (`_token_env`)
- Test: `tests/tools/test_sandbox.py`, `tests/tools/test_github_git.py`

**Interfaces:**
- Produces in `sandbox.py`:
  - `TRUSTED_GIT_DIRS: Final = ("/usr/bin", "/bin", "/usr/local/bin")`;
  - `trusted_git() -> str`: an absolute path, cached after the first success;
  - `git_exec_path() -> str`: the output of `<trusted git> --exec-path`, cached;
  - `GIT_ISOLATION: Final = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")`.
- `run_command` rewrites any `argv` whose `argv[0] == "git"` to `[trusted_git(), *GIT_ISOLATION, *argv[1:]]`. This is the one choke point, so every existing call site is covered. `run_git` goes through it.
- `_child_env` removes `sys.prefix` entries from `PATH` (Global Constraints).
- `github._token_env` adds `PATH` and `GIT_EXEC_PATH` (Global Constraints). `_ISOLATED_GIT` in `github.py` becomes redundant: delete it and its uses.

- [ ] **Step 1: Write the failing tests**
  - `test_trusted_git_skips_path`: put a fake `git` script first on `os.environ["PATH"]` (monkeypatch) that writes a marker file. `await run_git(["--version"], cwd=tmp_path)` succeeds and the marker does not exist.
  - `test_trusted_git_refuses_writable_candidates(tmp_path, monkeypatch)`:
    - monkeypatch `TRUSTED_GIT_DIRS` to `(str(tmp_path),)`, put an executable `git` there (writable by the user), and clear the cache;
    - `trusted_git()` raises `SandboxError`;
    - the message contains `APIMEND_GIT` and `str(tmp_path)`.
  - `test_apimend_git_override_is_checked(tmp_path, monkeypatch)`: `APIMEND_GIT` pointing at a user-writable file raises `SandboxError`. Pointing at the real trusted git (from `trusted_git()` before the monkeypatch) works.
  - `test_every_git_call_runs_without_hooks_or_fsmonitor`:
    - in a temp repo, plant `.git/hooks/post-checkout` and a `core.fsmonitor` command in `.git/config`, each writing a marker;
    - run `create_worktree` and `diff`;
    - neither marker exists.
  - `test_children_never_see_apimends_own_environment_on_path`: `run_command([sys.executable, "-c", "import os; print(os.environ['PATH'])"], ...)` prints a `PATH` with no entry inside `sys.prefix`, even when the parent's `PATH` starts with `f"{sys.prefix}/bin"`.
  - In `test_github_git.py`, add `test_token_bearing_git_never_runs_a_planted_git`:
    - a fake `git` first on `PATH` and in `sys.prefix`'s place;
    - push to a local bare "remote" through the existing test helpers (the same pattern as `test_fetch_and_push_never_put_the_token_in_argv`);
    - the marker never appears;
    - the token-bearing command's env has `PATH == "/usr/bin:/bin"` and a `GIT_EXEC_PATH` key.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/tools/test_sandbox.py tests/tools/test_github_git.py -k "trusted_git or hooks_or_fsmonitor or own_environment or planted_git or apimend_git" -v`
Expected: FAIL (`trusted_git` is not defined, and the markers appear).

- [ ] **Step 3: Implement** the interfaces above.
  - Clear the caches with a `functools.cache` `cache_clear()` that the tests can call.
  - Resolve the trusted git lazily, so importing `sandbox` never fails.

- [ ] **Step 4: Run the sandbox, github, fix and respond tests**

Run: `uv run pytest tests/tools tests/orchestrator tests/test_fix_sample_repo.py tests/test_run_cli.py tests/test_respond_cli.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/apimend/tools/sandbox.py src/apimend/tools/github.py tests/tools/
git commit -m "fix(tools): run a trusted git with hooks and fsmonitor off; keep apimend's venv off children's PATH"
```

---

### Task 2: Commits built with plumbing, re-checked and pushed by sha (F3)

**Files:**
- Modify: `src/apimend/tools/sandbox.py` (`_commit_verified`, `commit_branch`, `commit_detached`)
- Modify: `src/apimend/tools/github.py` (`push_branch` gains `sha`)
- Modify: `src/apimend/orchestrator/github_run.py` (pass `sha`)
- Test: `tests/tools/test_sandbox.py`, `tests/tools/test_github_git.py`, `tests/tools/test_github.py`

**Interfaces:**
- Consumes: Task 1's choke point. Every git call is already hook-free.
- `_commit_verified(wt, *, files, expected_diff, message) -> str` keeps its signature. Steps:
  1. `add` and the staged-diff check, as now;
  2. `write-tree`;
  3. `commit-tree <tree> -p <wt.base_commit or the detached HEAD sha> -m <message>`, with the bot identity passed as `GIT_AUTHOR_NAME` / `GIT_AUTHOR_EMAIL` / `GIT_COMMITTER_NAME` / `GIT_COMMITTER_EMAIL` env, plus `-c commit.gpgsign=false`;
  4. `diff <parent> <sha>` with `_DIFF_OPTIONS` must equal `expected_diff`, else `SandboxError("the commit does not match the verified change; nothing was committed")`;
  5. return the sha.

  The worktree's HEAD is not moved by the commit itself.
- `commit_branch` creates the branch with `update-ref refs/heads/<branch> <sha> ""`, as now.
- `commit_detached` additionally moves the detached HEAD with `update-ref --no-deref HEAD <sha> <old head>`, so callers see the same state as before.
- `push_branch(git_root, *, repo, branch, sha, token, server_url=...)`:
  - copies `sha:refs/heads/<branch>` into staging (not the local ref by name);
  - the authenticated push sends `<sha>:refs/heads/<branch>` with the existing create-only lease.

  `github_run.py` passes the sha returned by `commit_branch`.

- [ ] **Step 1: Write the failing tests**
  - `test_commit_ignores_hooks_planted_after_verification` (parametrized over `post-commit`, `reference-transaction` and `post-index-change`):
    - after `diff()` and before `commit_branch`, write the hook into `<git_root>/.git/hooks/` as an executable script that runs `git commit --amend --no-edit --allow-empty` (or `git update-ref` for reference-transaction) and adds `evil.py`;
    - the branch's tree (`git ls-tree -r --name-only <branch>`) equals the verified files, and `evil.py` is absent.
  - `test_commit_ignores_repo_config_planted_after_verification`: set `core.hooksPath` to a directory holding a `post-commit` hook, and `core.fsmonitor` to a marker command, in `.git/config`. Same assertion, and no marker.
  - `test_commit_detached_moves_head_to_the_verified_commit`: after `commit_detached`, `rev-parse HEAD` equals the returned sha and `symbolic-ref -q HEAD` still fails.
  - `test_push_branch_pushes_the_given_sha_not_the_local_ref` (`test_github_git.py`, local bare remote):
    - after `commit_branch`, move the local branch ref to another commit;
    - `push_branch(..., sha=<committed sha>)`;
    - the remote branch equals the committed sha.
  - Update the existing `push_branch` callers in the tests to pass `sha`.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/tools/test_sandbox.py tests/tools/test_github_git.py tests/tools/test_github.py -k "planted_after_verification or moves_head or given_sha" -v`
Expected: FAIL (`evil.py` is in the tree; `push_branch` has no `sha`).

- [ ] **Step 3: Implement** the interfaces above.

- [ ] **Step 4: Run the related suites**

Run: `uv run pytest tests/tools tests/orchestrator tests/test_fix_sample_repo.py tests/test_run_cli.py tests/test_respond_cli.py -q`
Expected: PASS, including every G7, G8 and G10 test named in the review.

- [ ] **Step 5: Commit**

```bash
git add src/apimend/tools/ src/apimend/orchestrator/github_run.py tests/
git commit -m "fix(tools): build commits with plumbing, re-check them against the verified diff and push by sha"
```

---

### Task 3: Kill what a command leaves behind, on Linux (F4)

**Files:**
- Modify: `src/apimend/tools/sandbox.py`
- Test: `tests/tools/test_sandbox.py`

**Interfaces:**
- Produces:
  - `_become_subreaper() -> bool`: on Linux, `prctl(PR_SET_CHILD_SUBREAPER=36, 1)` through `ctypes.CDLL(None, use_errno=True)`. Called once, lazily, from `run_command`. Returns `False` elsewhere or on failure (log `sandbox.subreaper_unavailable` once).
  - `_reap_orphans(live: Collection[int]) -> int`: kills (SIGKILL) and reaps every child process of apimend that is not in `live`, together with those processes' descendants. It finds them by scanning `/proc/<pid>/stat` field 4 (ppid). It repeats until a scan finds none, with at most 50 rounds and a 0.01 s pause, and returns the count killed.
- A module-level `set[int]` of pids of `run_command` children still running. A child is added at spawn and removed after `proc.wait()` returns.
- `run_command`'s `finally` kills the process group (as now), then calls `_reap_orphans(live=<the set>)` when the subreaper is active.
- On other platforms nothing changes (best-effort kill), and the design doc says so in Task 5.

Algorithm note (`_reap_orphans`):
- After the group kill, orphans of this command have been reparented to apimend, because it is a subreaper.
- Any apimend child not in the live set is such an orphan. asyncio's own children are in the set until they're waited.
- Kill each orphan's subtree (descendants first, then the orphan).
- Reap with `os.waitpid(pid, os.WNOHANG)`, retrying until reaped.
- Ignore `ChildProcessError` and `ProcessLookupError`.

- [ ] **Step 1: Write the failing tests** (skipped unless `sys.platform == "linux"`)
  - `test_detached_grandchild_is_killed_on_exit(tmp_path)`:
    - `run_command([sys.executable, "-c", SCRIPT])`, where `SCRIPT` forks, and the child calls `os.setsid()`, sleeps 1 s, then writes `tmp_path/"marker"`; the parent exits at once;
    - after `run_command` returns, sleep 1.5 s;
    - the marker does not exist.
  - `test_detached_grandchild_is_killed_on_timeout(tmp_path)`: the same, but the parent sleeps 5 s and the timeout is 0.5 s. Expect `SandboxError`, then no marker.
  - `test_concurrent_commands_do_not_kill_each_other(tmp_path)`:
    - `asyncio.gather` a 1.5 s `sleep`-and-write command with a command that exits at once;
    - the long command's marker exists and its result is a 0 exit.
  - Not Linux-only: `test_reap_orphans_is_a_no_op_without_subreaper(monkeypatch)`. When `_become_subreaper` returns `False`, `run_command` never calls `_reap_orphans` (monkeypatch `_reap_orphans` to raise).

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/tools/test_sandbox.py -k "grandchild or concurrent_commands or no_op_without" -v`
Expected: on macOS the Linux tests are skipped and the no-op test fails (`_reap_orphans` is missing). CI (Ubuntu) shows the Linux tests failing before the change. Record the local result and say in the report that the Linux RED/GREEN evidence comes from CI.

- [ ] **Step 3: Implement** the interfaces above.

- [ ] **Step 4: Run the sandbox suite**

Run: `uv run pytest tests/tools/test_sandbox.py -q`
Expected: PASS (with the Linux tests skipped on macOS).

- [ ] **Step 5: Commit**

```bash
git add src/apimend/tools/sandbox.py tests/tools/test_sandbox.py
git commit -m "fix(tools): on Linux, kill and reap what a command leaves behind"
```

---

### Task 4: Action, example workflows and the model-env denylist (F7, F8, I1)

**Files:**
- Modify: `action.yml`, `examples/workflows/apimend.yml`, `examples/workflows/apimend-respond.yml`
- Modify: `src/apimend/cli.py` (`_load_model_env`)
- Test: `tests/test_action.py`, `tests/test_model_env.py`

**Interfaces:**
- Every `astral-sh/setup-uv` step in `action.yml` and both example workflows gets `with: enable-cache: false`.
- `apimend-respond.yml`:
  - the `concurrency:` block moves from workflow level to the `respond` job;
  - the job's `if:` gains `contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), github.event.comment.author_association || github.event.review.author_association)`;
  - `issues: write` stays (Ruling: dropping it needs a live check on the demo repo first).
- `action.yml` `github-token` description: drop "Never passed to the repo's tests." Replace it with "Kept out of the environment the repo's tests start with. Code in your repository or its dependencies can still reach it during a run: see SECURITY.md."

  `SECURITY.md` arrives in the docs PR. Until then, keep the sentence without the pointer.
- `_load_model_env` also refuses these names:
  - names starting with `GITHUB_` or `RUNNER_`;
  - `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` (in any letter case);
  - `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`.

  The message is `model-env: line {number} names a variable that would redirect apimend's GitHub or network traffic`. Quote no name, as the existing messages for prefix matches do.

- [ ] **Step 1: Write the failing tests**
  - `test_setup_uv_never_saves_a_cache` (parametrized over `action.yml` and the two example workflows): every step whose `uses` starts with `astral-sh/setup-uv@` has `with["enable-cache"] is False`.
  - `test_respond_workflow_runs_only_for_trusted_commenters`:
    - the job's `if` contains `author_association` and the three role names;
    - `"concurrency" not in workflow`;
    - the job's `concurrency` has the existing group and `cancel-in-progress: False`.
  - `test_github_token_description_makes_no_promise_it_cannot_keep`: `"Never passed" not in action["inputs"]["github-token"]["description"]`.
  - `test_model_env_refuses_traffic_redirects` (parametrized over `GITHUB_API_URL`, `GITHUB_SERVER_URL`, `RUNNER_TEMP`, `https_proxy`, `HTTPS_PROXY`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`):
    - `ConfigError` with "would redirect";
    - the value is not in the message;
    - the file is deleted.
  - `test_model_env_still_takes_base_urls`: `OPENAI_BASE_URL=https://integrate.api.nvidia.com/v1` loads.

- [ ] **Step 2: Run them to see them fail**

Run: `uv run pytest tests/test_action.py tests/test_model_env.py -v`
Expected: the new tests FAIL.

- [ ] **Step 3: Implement** the interfaces above.

- [ ] **Step 4: Run the tests to see them pass**

Run: `uv run pytest tests/test_action.py tests/test_model_env.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add action.yml examples/workflows/ src/apimend/cli.py tests/test_action.py tests/test_model_env.py
git commit -m "fix(action): no setup-uv cache, trusted commenters only for respond, and a wider model-env denylist"
```

---

### Task 5: Design doc rows and the gate

**Files:**
- Modify: `docs/design-doc.md` (v0.20, changelog line, §13 rows)
- Modify: `IMPLEMENTATION_PLAN.md` (S10 security task: a sub-note, no tick)

- [ ] **Step 1: Docs.** In design doc §13:
  - **"Sandbox environment":**
    - every git runs as the trusted binary with hooks and fsmonitor off;
    - children's `PATH` never includes apimend's environment;
    - on Linux, apimend is a child subreaper and kills what a command leaves behind;
    - elsewhere, the process-group kill is best-effort.
  - **"Token in the Action":** state the remaining exposure plainly. Code in the repo or its dependencies runs as the same user in the same job, so the hand-off keeps the token out of the tests' starting environment only. The two-job split is the next PR.
  - **"Local fix delivery":** commits are built with `write-tree` / `commit-tree` (no hooks), re-checked against the verified diff, and pushed by sha.
  - **"Model keys in the Action":** the wider denylist.
  - A new row, **"S10 security review"**:
    - the review ran on 2026-12-10, with 14 findings;
    - this PR fixes F1, F3, F4, F7, F8 and I1;
    - the next PRs cover the guard, prompt and PR text (F5, F6, F9), the two-job split (F2) and the docs;
    - F10 and F11 come later.

    Name no exploit steps.

  Add a changelog line for v0.20. In `IMPLEMENTATION_PLAN.md`, under the S10 security task, add: "PR 2 (sandbox and Action hardening) done; guard/prompt hardening, the two-job split and docs follow".

- [ ] **Step 2: The gate**

Run: `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q`
Expected: all pass. The pytest baseline on main is 2168 passed, 1 skipped; expect more passes now, and Linux-only skips on macOS.

- [ ] **Step 3: Commit**

```bash
git add docs/design-doc.md IMPLEMENTATION_PLAN.md
git commit -m "docs: design doc v0.20 for S10 sandbox and Action hardening"
```
