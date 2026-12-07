"""Task, fork-and-compact, and evaluation contracts for the Virgo Compaction suite."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from benchmarks.virgo_50.schema import (
    CheckResult,
    EvalContext,
    GradeOutcome,
    StepExecution,
    StepSpec,
    TaskSpec,
    TaskWorkspace,
)

TierName = Literal["controlled", "medium", "native_1m", "endurance_1m"]
BranchName = Literal["single", "control", "compacted"]

TIER_QUOTAS: dict[str, int] = {
    "controlled": 5,
    "medium": 7,
    "native_1m": 6,
    "endurance_1m": 3,
}


@dataclass
class CompactionEvalContext(EvalContext):
    """EvalContext extended with subagent transcripts and active fork branch."""

    subagent_session_records: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    branch: BranchName = "single"


@dataclass(frozen=True)
class ForkSpec:
    """Causal Fork-and-Compact configuration attached to a compaction task.

    When ``run_control`` is True, the runner executes ``steps[:fork_after_step]`` once
    with compaction disabled, snapshots workspace + eval_artifacts, runs the uncompacted
    Control suffix, restores the exact snapshot path, enables compaction with
    ``compaction_settings``, and runs ``(*fork_inject_steps, *steps[fork_after_step:])``.
    """

    fork_after_step: int
    compaction_settings: dict[str, Any] = field(default_factory=dict)
    fork_inject_steps: tuple[StepSpec, ...] = ()
    compaction_checks: Callable[[CompactionEvalContext], list[CheckResult]] | None = None
    run_control: bool = True


@dataclass
class CompactionTaskSpec(TaskSpec):
    """Task specification for benchmarks/virgo_compaction."""

    fork: ForkSpec | None = None


__all__ = [
    "BranchName",
    "CheckResult",
    "CompactionEvalContext",
    "CompactionTaskSpec",
    "EvalContext",
    "ForkSpec",
    "GradeOutcome",
    "StepExecution",
    "StepSpec",
    "TIER_QUOTAS",
    "TaskSpec",
    "TaskWorkspace",
    "TierName",
]
