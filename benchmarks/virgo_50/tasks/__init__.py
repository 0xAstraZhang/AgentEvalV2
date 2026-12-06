"""Virgo-50 task registry and category quotas."""

import re
from collections import Counter
from collections.abc import Sequence

from ..schema import CATEGORY_QUOTAS, TaskSpec
from .cat_ctx import CTX_TASKS
from .cat_eng import ENG_TASKS
from .cat_ext import EXT_TASKS
from .cat_fs import FS_TASKS
from .cat_guard import GUARD_TASKS
from .cat_orch import ORCH_TASKS
from .cat_web_edge import WEB_EDGE_TASKS

ALL_TASKS: tuple[TaskSpec, ...] = (
    *FS_TASKS,
    *ENG_TASKS,
    *GUARD_TASKS,
    *CTX_TASKS,
    *ORCH_TASKS,
    *EXT_TASKS,
    *WEB_EDGE_TASKS,
)
TASKS_BY_ID: dict[str, TaskSpec] = {task.id: task for task in ALL_TASKS}


def validate_registry(
    tasks: Sequence[TaskSpec] | None = None, *, strict_quotas: bool = True
) -> None:
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    for task in ALL_TASKS if tasks is None else tasks:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", task.id):
            raise ValueError(f"Invalid task ID: {task.id!r}")
        if task.id in seen:
            raise ValueError(f"Duplicate task ID: {task.id}")
        if task.category not in CATEGORY_QUOTAS:
            raise ValueError(f"Unknown category: {task.category}")
        seen.add(task.id)
        counts[task.category] += 1
    if strict_quotas and counts != CATEGORY_QUOTAS:
        raise ValueError(f"Expected category quotas {CATEGORY_QUOTAS}, got {dict(counts)}")


validate_registry(ALL_TASKS, strict_quotas=True)
