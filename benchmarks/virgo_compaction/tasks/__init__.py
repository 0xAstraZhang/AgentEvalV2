"""Virgo Compaction 20-task registry and tier quotas."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

from ..schema import TIER_QUOTAS, CompactionTaskSpec
from .tier_controlled import CONTROLLED_TASKS
from .tier_medium import MEDIUM_TASKS
from .tier_native_1m import ENDURANCE_1M_TASKS, NATIVE_1M_TASKS

ALL_TASKS: tuple[CompactionTaskSpec, ...] = (
    *CONTROLLED_TASKS,
    *MEDIUM_TASKS,
    *NATIVE_1M_TASKS,
    *ENDURANCE_1M_TASKS,
)
TASKS_BY_ID: dict[str, CompactionTaskSpec] = {task.id: task for task in ALL_TASKS}


def validate_registry(
    tasks: Sequence[CompactionTaskSpec] | None = None, *, strict_quotas: bool = True
) -> None:
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    for task in ALL_TASKS if tasks is None else tasks:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", task.id):
            raise ValueError(f"Invalid task ID: {task.id!r}")
        if task.id in seen:
            raise ValueError(f"Duplicate task ID: {task.id}")
        if task.category not in TIER_QUOTAS:
            raise ValueError(f"Unknown tier: {task.category}")
        seen.add(task.id)
        counts[task.category] += 1
    if strict_quotas and counts != TIER_QUOTAS:
        raise ValueError(f"Expected tier quotas {TIER_QUOTAS}, got {dict(counts)}")


validate_registry(ALL_TASKS, strict_quotas=True)
