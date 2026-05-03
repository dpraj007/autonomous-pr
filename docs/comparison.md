# Phase 2: Flue Port (Placeholder)

> Status: planned. Not yet implemented.

Phase 1 (the contents of this repo) is a hand-rolled orchestration loop that
calls the Anthropic / OpenAI APIs directly and shells out to `claude` inside
a Docker sandbox. That's the right shape for a portfolio-grade demo — every
boundary is visible and inspectable — but it deliberately re-implements
plumbing (retry, JSON-schema validation, model routing, telemetry) that a
mature agent framework would give us for free.

Phase 2 ports the same pipeline to [Flue](https://github.com/flueai/flue)
(the agent runtime referenced in the PRD) so we can compare:

| Concern              | Phase 1 (this repo)                       | Phase 2 (Flue)                              |
| -------------------- | ----------------------------------------- | ------------------------------------------- |
| Triage transport     | `urllib` against Anthropic/OpenAI         | Flue agent with built-in providers          |
| Output coercion      | Hand-written JSON salvager                | Flue's typed signature / pydantic schema    |
| Retries              | None (single pass + deterministic fallback) | Flue's automatic retry policy             |
| Sandbox isolation    | Docker container per run                  | Flue's sandbox executor (or Docker still)   |
| Multi-agent routing  | N/A (single triage agent)                 | Flue DAG: triage → planner → fixer → judge  |
| Observability        | One JSON line per stage to stdout         | Flue traces + spans                         |
| Cost controls        | Manual model env vars                     | Per-step budget + model routing             |

## Migration plan

1. **Re-implement triage as a Flue agent.** Replace the bespoke prompt /
   schema / fallback in `orchestrator/triage_agent.py` with a Flue agent
   that uses a typed signature (`fix_request → ScopedPrompt`). Keep the
   deterministic fallback as a Flue tool for offline runs.
2. **Decompose the fixer.** The current sandbox runs Claude Code as a single
   shot. Phase 2 splits this into:
   * a `planner` agent that proposes the patch in pseudocode
   * a `fixer` agent that turns the plan into a real diff
   * a `judge` agent that re-reads tests + diff and votes pass/fail
3. **Replace the bespoke event log.** Phase 1 emits JSONL to stdout; Flue
   has first-class tracing, so `runs/<ts>/trace.json` becomes the canonical
   record and the JSONL stream becomes a thin tail of the trace.
4. **Keep the same external surface.** `./run.sh` and `./run.sh --dry-run`
   continue to work, dispatching to either the Phase 1 orchestrator or the
   Flue runtime via `--engine=phase1|flue`.

## What we expect to learn

* How much of the hand-rolled validation / fallback / retry code can be
  deleted once Flue's primitives take over.
* Whether multi-agent decomposition (planner / fixer / judge) raises the
  successful-fix rate enough to justify the extra latency vs a single Claude
  Code shot.
* Whether Flue's tracing surfaces failure modes the JSONL log misses (e.g.
  sub-tool retries, partial cache hits, token-budget pressure).

## Acceptance criteria for Phase 2

* `./run.sh --engine=flue --dry-run` produces an equivalent diff for the
  `broken-calc` demo.
* All Phase 1 events have a 1:1 Flue trace counterpart.
* Total latency on the demo is within 1.5x of Phase 1.
* The deterministic offline path still works (no API key, no Flue cloud).
