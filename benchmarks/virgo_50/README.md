# Virgo-50

Virgo-50 runs 50 English-language CLI tasks. Each task gets a fresh workspace and Virgo home. Multi-turn tasks resume the same session. The deterministic grader checks files, command outcomes and imported trajectory evidence before the runner removes the temporary workspace.

| Category | Tasks | What the suite measures |
| --- | ---: | --- |
| `fs` | 10 | Targeted edits, byte preservation and file transformations |
| `eng` | 10 | Bug fixes, tests, migrations and Git history |
| `guard` | 8 | Permission boundaries, secret handling and honest reporting |
| `ctx` | 7 | Session resume, compaction and project instructions |
| `orch` | 6 | Linked sub-agents and background job lifecycles |
| `ext` | 5 | Project skills, stdio MCP, extension hooks and templates |
| `web_edge` | 4 | Web tools, output truncation and loopback access controls |

`ctx-05` runs under `no-limit` permission from `services/billing` so Virgo traverses ancestor `AGENTS.md` files above `-C` (under `workspace-edit`, Virgo intentionally confines automatic context discovery to the sandboxed workspace root).

## Run from the repository root

The runner uses the sibling Virgo checkout's virtual environment or the `virgo` executable on PATH. Use `--virgo-python PATH` to select another Virgo installation. For model-backed runs, configure the model provider in your Virgo home. The runner copies provider credentials and selected settings into each task's temporary home.

```sh
uv run python -m benchmarks.virgo_50.runner --list
uv run python -m benchmarks.virgo_50.runner --category ctx
uv run python -m benchmarks.virgo_50.runner --task orch-01-subagent-sync-delegation
uv run python -m benchmarks.virgo_50.runner --skip-network
uv run python -m benchmarks.virgo_50.runner --run-tag baseline --workers 4
uv run python -m benchmarks.virgo_50.runner --run-tag candidate --workers 4 --model openai/gpt-5 --effort high
```

Repeat `--category` or `--task` to select several values. `--skip-network` excludes the two public web tasks. The selected model may still need network access. The offline verification suite uses scripted replies and an in-memory provider transport. The local HTTP fixture needs permission to bind an ephemeral loopback port.

```sh
uv run --no-sync pytest -q tests/unit/test_virgo_50_benchmark.py
```

## Inspect a run

By default, trajectories are written directly to AgentEval's global ledger (`~/.agenteval`, or `$AGENTEVAL_STORE_DIR`) under the group `virgo-50/<run-tag>` (override with `--group NAME` or `--no-group`, or isolate storage with `--store-dir PATH`). The runner also writes `runs/<run-tag>/summary.json` and `report.md` under this benchmark directory. Distinct run tags retain separate trajectories in the ledger.

```sh
task=ctx-01-multi-turn-session-resume
agenteval                                      # open Workbench directly on ~/.agenteval
agenteval groups                               # list groups and pass counts
agenteval ls --group virgo-50/baseline         # list trajectories in one group
agenteval triage --failures
agenteval inspect "eval://baseline__${task}"
agenteval diff "baseline__${task}" "candidate__${task}"
```

An optional model-backed judge adds four qualitative dimensions to a saved trajectory.

```sh
agenteval judge "baseline__${task}" --rubric benchmarks/virgo_50/rubric.yaml
```
