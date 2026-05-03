# Autonomous PR Generation

A local-first agent loop that watches a failing pytest suite, triages the
failure, runs Claude Code inside an isolated Docker sandbox, and turns the
resulting diff into a pull request — or a clean dry-run summary when secrets
aren't available.

```text
              ┌──────────────────────────────────────────────────────────┐
   pytest ───▶│  orchestrator  ───▶  triage  ───▶  sandbox  ───▶  PR    │
              │  (host)            (LLM or         (docker     (gh CLI) │
              │                     deterministic)  worktree)           │
              └──────────────────────────────────────────────────────────┘
```

## Quick start

```bash
git clone <this-repo> autonomous-pr
cd autonomous-pr

# Optional: copy and edit secrets
cp .env.example .env

# 1) End-to-end demo, no Docker, no API key, never pushes:
./run.sh --local-sandbox --dry-run

# 2) Real Docker sandbox, dry-run only:
./build.sh
./run.sh --dry-run

# 3) Real PR creation (requires ANTHROPIC_API_KEY + GITHUB_TOKEN + a remote):
./run.sh
```

## What the demo does

The bundled `broken-calc/` project has a deliberately broken `multiply()`
that delegates to `subtract()`. Four pytest cases fail. The orchestrator:

1. Runs `pytest` in `broken-calc/` and captures the failure output.
2. Writes `runs/<ts>/fix_request.json`.
3. Invokes the triage agent → `runs/<ts>/scoped_prompt.json`. With an API
   key it asks Claude/GPT; without one it parses the traceback locally and
   produces a high-confidence prompt scoped to `src/calculator.py`.
4. Materializes a bare git clone of the target into `runs/<ts>/repo.git`.
5. Spawns the sandbox (Docker container or in-process), which:
   * `git worktree add /work` from the bare clone
   * runs `claude --dangerously-skip-permissions --print` on the prompt
     (or applies the deterministic demo patch if there's no API key)
   * runs pytest, captures the diff
   * writes `/out/result.json` and `/out/diff.patch`
6. Hands the diff to `pr_poster.py`, which creates a `fix/auto-<sha>` branch
   in an isolated temporary worktree and either pushes + opens a PR or
   prints a local summary.

Every stage emits one JSON line to stdout, so a full run is replayable with
`jq`.

## Repo layout

```
autonomous-pr/
├── run.sh                        # one-command entry point
├── build.sh                      # wraps sandbox/build.sh
├── orchestrator/
│   ├── orchestrator.py           # the loop driver
│   ├── triage_agent.py           # LLM + deterministic triage
│   └── pr_poster.py              # diff → branch → commit → (optional) PR
├── sandbox/
│   ├── Dockerfile                # python+node+claude image
│   ├── build.sh                  # `docker build`
│   └── entrypoint.sh             # in-container worktree + claude + pytest
├── broken-calc/                  # deliberately broken sample target
├── docs/
│   ├── architecture.md           # PRD-aligned architecture notes
│   └── comparison.md             # Phase 2 (Flue) port placeholder
├── phase2-flue/                  # Phase 2 placeholder
└── runs/                         # per-run artifacts (gitignored)
```

## Modes

| Mode                                      | Triage | Sandbox      | PR result            |
| ----------------------------------------- | ------ | ------------ | -------------------- |
| `./run.sh --local-sandbox --dry-run`      | local  | in-process   | local summary only   |
| `./run.sh --dry-run`                      | local  | docker       | local summary only   |
| `./run.sh` (with `ANTHROPIC_API_KEY`)     | LLM    | docker       | local summary only* |
| `./run.sh` (above + `GITHUB_TOKEN`+remote)| LLM    | docker       | real PR via `gh`     |

*Without `GITHUB_TOKEN` + a configured git remote, `pr_poster` always stops at
the "commit on isolated branch" stage and prints a summary — never pushes.

## Configuration

| Variable                  | Effect                                                          |
| ------------------------- | --------------------------------------------------------------- |
| `ANTHROPIC_API_KEY`       | Enables LLM triage and the in-container Claude Code fixer.       |
| `OPENAI_API_KEY`          | Fallback for triage when Anthropic key is absent.               |
| `GITHUB_TOKEN`            | Enables `git push` + `gh pr create` in pr_poster.                |
| `SANDBOX_IMAGE`           | Override the Docker image tag (default `claude-code-fix:latest`).|
| `TRIAGE_ANTHROPIC_MODEL`  | Override Anthropic model for triage.                             |
| `TRIAGE_OPENAI_MODEL`     | Override OpenAI model for triage.                                |

CLI flags (forwarded by `run.sh` to the orchestrator):

| Flag                         | Default        | Description                              |
| ---------------------------- | -------------- | ---------------------------------------- |
| `--repo-path`                | `broken-calc`  | Target repo to fix.                      |
| `--dry-run`                  | off            | Never push or open a PR.                 |
| `--confidence-threshold`     | `0.5`          | Reject triage below this confidence.     |
| `--timeout`                  | `300`          | Sandbox wall-clock timeout (seconds).    |
| `--skip-docker-build`        | off            | Don't auto-build the sandbox image.      |
| `--local-sandbox`            | off            | Run sandbox logic without Docker.        |

## Safety properties

* `pr_poster` works inside a `tempfile.mkdtemp()` git worktree and removes
  it on exit, so the user's working tree is never dirtied.
* When `--repo-path` is itself a git repo, the orchestrator `git clone`s it
  into `runs/<ts>/source/` and rewires the clone's `origin` to the
  *original* GitHub remote URL. All branch / commit / push activity happens
  inside that isolated copy — the user's `.git/` is never modified.
* The sandbox container is invoked with bind-mounted `/repo` (the bare
  clone, isolated to the run dir), `/in:ro`, `/out`. The user's source repo
  is never mounted directly.
* Without `GITHUB_TOKEN` + a remote, no network mutation happens. The PR
  flow short-circuits to a local summary.
* Without an API key, no outbound LLM call happens; the loop runs entirely
  on the deterministic fallback.

## Targeting a real GitHub repo

When `--repo-path` points at an existing git repo:

* Pre-commit state only — `git clone` reflects what's been committed; any
  uncommitted edits in the source tree are intentionally ignored.
* `origin` URL is preserved so `git push` + `gh pr create` reach the real
  remote. If the source has no `origin`, the clone is left remote-less and
  `pr_poster` prints a local summary instead of pushing.
* The PR's base branch defaults to the GitHub repo's default branch
  (gh auto-detects). The current branch detected from the source repo is
  emitted as `base_branch` in the `target_clone` JSONL event for audit;
  pass `--base-branch` directly to `pr_poster` if you need to override.
* The user's working tree and `.git/` are never touched.

## Caveats / limitations

* Phase 1 only. The deterministic fallback recognizes the calculator-style
  bug specifically. Real production triage demands the LLM path.
* The sandbox's `--network=none` is intentionally **not** set when the LLM
  fixer runs, because Claude Code needs network. Tighten this for adversarial
  targets.
* `gh pr create` requires `gh auth login` (or `GH_TOKEN`) to have been done
  for the repo's remote.
* Building the Docker image installs the Claude Code CLI from `npm`; first
  build is slow (~1-2 min) but cached after that.

## Phase 2

A second-pass port to the Flue framework lives in `phase2-flue/` (currently
a placeholder). The intended migration is documented in
[`docs/comparison.md`](docs/comparison.md).
