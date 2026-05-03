# Architecture

The system is a five-stage pipeline that consumes a failing pytest run and
emits either a real GitHub pull request or a clean local summary. The
boundary between every stage is a JSON file under `runs/<timestamp>/`, which
makes the pipeline:

* **Inspectable** — every artifact is plain JSON or a unified diff.
* **Resumable** — any stage can be re-driven from its inputs without
  re-running the previous one.
* **Replayable** — `runs/` is the audit log; `jq` over the orchestrator's
  stdout reconstructs the full timeline.

## Diagram

```
┌─────────────┐    ┌─────────────────┐    ┌──────────────┐    ┌─────────────┐    ┌──────────────┐
│   pytest    │───▶│ build_fix_req   │───▶│   triage     │───▶│   sandbox   │───▶│  pr_poster   │
│  (target)   │    │ fix_request.json│    │ scoped_*.json│    │ result+diff │    │ branch + PR  │
└─────────────┘    └─────────────────┘    └──────────────┘    └─────────────┘    └──────────────┘
                                                  │                  │
                                                  ▼                  ▼
                                          LLM (Anthropic /     Docker container
                                          OpenAI) OR           OR in-process
                                          deterministic        (--local-sandbox)
                                          fallback             demo path
```

## Stage contracts

### 1. pytest capture

The orchestrator runs `python -m pytest -v --tb=long` inside the target repo
and parses every `FAILED <test_id> - <message>` line. Output:

```json
{
  "repo_path": "/abs/path/to/repo",
  "exit_code": 1,
  "failing_tests": ["tests/test_calculator.py::test_multiply[2-3-6]"],
  "failing_test_details": [{"test_id": "...", "error_detail": "assert -1 == 6"}],
  "stdout": "...",
  "stderr": "..."
}
```

### 2. triage

`triage_agent.py` consumes `fix_request.json` and emits `scoped_prompt.json`:

```json
{
  "prompt": "imperative instructions for the fixer ...",
  "confidence": 0.85,
  "allowed_files": ["src/calculator.py"],
  "reasoning": "single source file in the traceback ..."
}
```

Order of attempts:
1. Anthropic Messages API (preferred) using only `urllib`.
2. OpenAI Chat Completions API as a fallback.
3. **Deterministic local fallback** that parses traceback frames out of the
   pytest stdout, deduplicates source files, drops test/std-lib paths, and
   uses heuristics on the file count + identified symbols to score
   confidence. This is what guarantees the demo always works offline.

The orchestrator rejects the run if `confidence` is below
`--confidence-threshold` (default `0.5`).

### 3. bare-clone provisioning

The sandbox needs a writable bare repo so it can `git worktree add` from
inside the container. The orchestrator always materializes a working copy
into `runs/<ts>/source/` first — the user's source tree is never mutated:

1. If `--repo-path` is its own git repo, the orchestrator
   `git clone`s it into `runs/<ts>/source/`, then rewrites the clone's
   `origin` URL to the user's *original* `origin` (read from the source
   repo). When the source has no `origin`, the clone's local origin is
   removed so `pr_poster` cleanly falls back to a local summary. The
   detected base branch is emitted on the `target_clone` event for audit.
2. Otherwise (the demo case for `broken-calc/`, which lives inside this
   monorepo), it copies the files into `runs/<ts>/source/`, then runs
   `git init` + initial commit there.
3. Runs `git clone --bare runs/<ts>/source runs/<ts>/repo.git`.

The bare clone is what gets bind-mounted as `/repo` in the container.

This two-step (clone, then bare-clone-of-clone) keeps the user's `.git/`
read-only from the orchestrator's perspective: every branch ref, worktree,
or commit `pr_poster` later creates lives inside `runs/<ts>/source/.git/`,
not the user's repo.

### 4. sandbox

Two execution modes share the same input/output contract:

| Mode             | Trigger                | Runs in                         |
| ---------------- | ---------------------- | ------------------------------- |
| `docker`         | default                | `claude-code-fix:latest` image  |
| `local`          | `--local-sandbox` flag | host Python (no Docker)         |

Both:

1. Create `/work` (or `runs/<ts>/work`) as a worktree off `/repo` HEAD.
2. `pip install -r requirements.txt` if present (best effort).
3. Run **either**:
   * `claude --dangerously-skip-permissions --print < prompt.txt`
     when `ANTHROPIC_API_KEY` is set, **or**
   * the deterministic demo fallback (replace the broken `multiply`
     in `calculator.py`) when `DEMO_FALLBACK=1`.
4. Capture `git diff HEAD` → `/out/diff.patch`.
5. Run pytest → `/out/result.json` with `{success, test_output, diff}`.
6. Worktree is removed on exit, even on failure (signal trap), so the bare
   repo stays clean for re-runs.

### 5. pr_poster

`pr_poster.py` takes the diff and the target repo's filesystem path, then:

1. `git worktree add -b fix/auto-<sha8> /tmp/autopr-<sha>-XXXX HEAD`
   on the target — the user's main working tree is never touched.
2. `git apply` (with `--3way` fallback for context drift) the diff.
3. `git add -A && git commit -m <message>` with a structured commit body.
4. **Stops here** if any of:
   * `--dry-run`
   * `GITHUB_TOKEN` not set
   * no git remote configured

   In any of those cases it prints a local summary block (branch, commit
   sha, file/line counts) and returns.
5. Otherwise: `git push -u <remote> <branch>` + `gh pr create`.
6. `worktree remove --force` runs unconditionally in `finally`.

## Local → production mapping

The current local-first surface maps cleanly onto a production deployment:

| Local                           | Production                                |
| ------------------------------- | ----------------------------------------- |
| `pytest` failure on host        | CI failure event from GitHub Actions      |
| `runs/<ts>/`                    | Object storage (S3) + Postgres index      |
| `triage_agent.py` subprocess    | Stateless triage worker (Lambda / Cloud Run)|
| `claude-code-fix` Docker image  | Same image, scheduled on a sandboxed pool |
| `pr_poster.py` invocation       | Webhook handler creating the PR via gh API |
| stdout JSONL events             | Structured logs ingested by Datadog/Loki  |
| `--confidence-threshold`        | Per-team policy in a config service       |

The big wins from the local design are:
* Every stage is a process boundary you can swap independently.
* The bare-clone-+-worktree pattern means concurrent sandbox runs against
  the same repo never interfere.
* The deterministic fallback gives you a meaningful integration test of
  the loop that doesn't require API credit.

## Failure modes & guardrails

* **Triage rejects (low confidence)** — exit 0 with `done.status=rejected`.
* **Sandbox times out** — `docker kill` the named container; result.json
  records `success=false`.
* **Diff is empty** — orchestrator refuses to call pr_poster.
* **`git apply` fails** — pr_poster retries with `--3way` then errors out.
* **`gh pr create` fails after push** — the branch stays pushed; a clear
  error is returned so the user can open the PR manually.

## Why a bare clone instead of a bind-mount?

Bind-mounting the user's working tree as `/repo:rw` would let the container
mutate it directly — bad for safety and impossible to run two sandboxes
concurrently. Mounting the bare clone gives each run its own writable
worktree namespace; no run can dirty the user's source.
