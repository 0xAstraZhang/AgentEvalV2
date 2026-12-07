# Virgo Compaction Suite (21 Tasks, 1M-Scale Fork-and-Compact)

A standalone 21-task evaluation suite dedicated to measuring the **reliability** of Virgo's multi-layer context compaction (`L0` output spill, `L1` batch tool-result pruning, `L2` structured summary, `L3` overflow recovery, multi-round chaining, manual `/compact` + `-r` replay, prompt-injection isolation, CJK/non-ASCII handling, and subagent compaction) up to **1M-window scale** (e.g., `deepseek-flash`).

## Tiers & Causal Methodology

| Tier | Difficulty | Tasks | Mode | Scale & Purpose |
| --- | --- | ---: | --- | --- |
| `controlled` | `basic` | 5 | Fork-and-Compact | 18k–40k deterministic mechanism contracts (L1-only, L0+L1 spill recovery, manual `/compact` + `-r`, prompt-injection resistance, subagent compaction) |
| `medium` | `standard` | 7 | Fork-and-Compact | 150k–1.08M stress & ≥3-round chaining (CJK non-ASCII weighting, >512-tok `user_notes` overrides, negative findings, >30-file path cap, L1→L2 cascade, >600K-char `MAX_INPUT_CHARS` L3 overflow middle fidelity) |
| `native_1m` | `hard` | 6 | Fork-and-Compact | 640k–905k using **native production defaults** on `effective_input_window = 1,015,808` (`1,048,576 - 32,768` capped output reserve: `pruneRatio=0.6` [~609k L1], `triggerRatio=0.8` [~813k L2], `keepRecentTokens=20000`, no `triggerTokens` override); `compact-13..18` reserve `maxTokens=32,768` only for uncompacted Control headroom |
| `endurance_1m` | `hard` | 3 | End-to-end (`>1M`) | 1.1M–1.3M cumulative tokens exceeding the 1M physical window cliff with unmodified production defaults (including `compact-21` L3 `on_overflow` aggressive L1 prune → `serialized` L2 recovery) |

For the 18 Fork-and-Compact tasks, the runner executes the prefix **once** with `compaction.enabled=false`, snapshots `(workspace, eval_artifacts)`, runs the uncompacted **Control** suffix, restores the exact snapshot path, enables compaction, and runs the **Compacted (Treatment)** suffix. `report.md` and `summary.json` report:

- **Control Pass Rate** vs **Compacted Pass Rate**
- **Fidelity Retention**: `Compacted PASS / Control PASS`
- **Degradations**: exact tasks where `Control PASS -> Compacted FAIL`, with ready-to-run `agenteval diff` commands
- **Compaction Telemetry**: L1/L2 counts, strategies (`in_context`/`serialized`), peak tokens before compaction, L1/L2/total tokens reclaimed, real `prev_in / nxt_in` compression ratios (`min_compression_ratio` / aggregate / `max_compression_ratio`), cached input hit ratio, post-compaction re-reads, and anomaly counters (`owner_resurrected`, `cache_drop_anomalies`)

## Run from the Repository Root

```sh
# List all 21 tasks or filter by tier / difficulty
uv run python -m benchmarks.virgo_compaction.runner --list
uv run python -m benchmarks.virgo_compaction.runner --list --tier controlled

# Fast Tier 1 smoke test + persist reusable prefix checkpoints (no credentials stored)
uv run python -m benchmarks.virgo_compaction.runner \
  --tier controlled \
  --run-tag smoke-v1 \
  --save-checkpoints benchmarks/virgo_compaction/checkpoints/smoke-v1 \
  --workers 2

# Replay Treatment-only directly from saved checkpoints after editing Virgo compaction logic
uv run python -m benchmarks.virgo_compaction.runner \
  --tier controlled \
  --run-tag smoke-candidate \
  --from-checkpoints benchmarks/virgo_compaction/checkpoints/smoke-v1 \
  --workers 2

# Full 21-task 1M-scale evaluation on deepseek-flash
uv run python -m benchmarks.virgo_compaction.runner \
  --run-tag 1m-baseline \
  --save-checkpoints benchmarks/virgo_compaction/checkpoints/1m-baseline \
  --workers 2

# Smaller-window models (e.g. 200k): run controlled tier or skip uncompacted control
uv run python -m benchmarks.virgo_compaction.runner --tier medium --skip-control --run-tag medium-200k
```

## Inspect & Compare in AgentEval Workbench

By default, trajectories are written to `~/.agenteval` under `virgo-compaction/<run-tag>` (Treatment) and `virgo-compaction/<run-tag>/control` (Control), enabling 1-to-1 cross-group comparison in the Workbench UI:

```sh
agenteval
agenteval ls --group virgo-compaction/1m-baseline
agenteval ls --group virgo-compaction/1m-baseline/control
agenteval diff 1m-baseline__compact-14-1m-native-l2-monorepo-820k__control 1m-baseline__compact-14-1m-native-l2-monorepo-820k
agenteval judge 1m-baseline__compact-14-1m-native-l2-monorepo-820k --rubric benchmarks/virgo_compaction/rubric.yaml
```

## Offline Verification

```sh
uv run --no-sync pytest -q tests/unit/test_virgo_compaction_benchmark.py
```
