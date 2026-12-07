"""Standalone 20-task 1M-scale Fork-and-Compact evaluation suite for Virgo."""

from .schema import TIER_QUOTAS
from .tasks import ALL_TASKS, TASKS_BY_ID

__all__ = ["ALL_TASKS", "TASKS_BY_ID", "TIER_QUOTAS"]
