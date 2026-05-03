# phase2-flue (placeholder)

Planned home for the Phase 2 port of the autonomous PR loop onto the Flue
agent runtime. See [`../docs/comparison.md`](../docs/comparison.md) for the
migration plan and the dimensions we want to compare against Phase 1.

Nothing here ships yet — the directory exists so the eventual `phase2-flue`
package has a stable home in the repo and so newcomers can see where the
follow-up work is going to live.

Layout we expect to grow:

```
phase2-flue/
├── README.md
├── pyproject.toml          # the Flue-based orchestrator package
├── src/
│   └── phase2/
│       ├── __init__.py
│       ├── triage.py       # Flue agent replacing orchestrator/triage_agent.py
│       ├── fixer.py        # Flue agent invoking Claude Code in the sandbox
│       ├── judge.py        # Flue agent that votes pass/fail on the diff
│       └── pipeline.py     # the DAG that wires the three agents
└── agents/                 # any Flue agent prompts / configs
```
