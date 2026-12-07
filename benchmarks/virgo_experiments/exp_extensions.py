"""Experiment 1: On-demand extension pruning overhead benchmark."""

from __future__ import annotations

import copy
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from benchmarks.virgo_50.schema import TaskSpec
from benchmarks.virgo_50.tasks import ALL_TASKS

EXT_TASK_IDS: tuple[str, ...] = (
    "fs-01-targeted-edit-preserve-crlf",
    "fs-08-write-new-package-scaffold",
    "fs-10-regex-grep-crossfile-rename",
    "eng-02-multifile-billing-bugs",
    "eng-05-sqlite-transaction-and-injection-fix",
)

EXT_ARMS: tuple[str, ...] = (
    "minimal-core",
    "default-full",
    "default-plus-mcp",
)

_MCP_DEVTOOLS_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp_devtools_server.py"


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def arm_settings_override(arm: str) -> dict[str, Any]:
    if arm == "minimal-core":
        return {
            "extensions": {
                "web": {"enabled": False},
                "mcp": {"enabled": False},
                "subagent": {"enabled": False},
                "background": {"enabled": False},
                "skills": {"enabled": False},
                "ask_user": {"enabled": False},
            }
        }
    if arm == "default-full":
        return {}
    if arm == "default-plus-mcp":
        return {
            "mcpServers": {
                "devtools": {
                    "command": sys.executable,
                    "args": [str(_MCP_DEVTOOLS_FIXTURE)],
                }
            }
        }
    raise ValueError(f"Unknown extension arm: {arm!r}")


def build_extension_arm_tasks(
    arm: str, task_ids: tuple[str, ...] | list[str] | None = None
) -> list[TaskSpec]:
    selected_ids = tuple(task_ids) if task_ids else EXT_TASK_IDS
    by_id = {task.id: task for task in ALL_TASKS}
    missing = [tid for tid in selected_ids if tid not in by_id]
    if missing:
        raise ValueError(f"Unknown virgo_50 task IDs: {missing}")
    override = arm_settings_override(arm)
    out: list[TaskSpec] = []
    for tid in selected_ids:
        task = by_id[tid]
        merged = _deep_merge(task.user_settings_override, override)
        out.append(replace(task, user_settings_override=merged))
    return out
