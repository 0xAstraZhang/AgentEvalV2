"""Run configuration and regression case import."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from agenteval._config import read_config, resolve_entrypoint
from agenteval.protocol.utp import TraceId, compute_task_digest

from .user_sim import UserSimConfig


class TargetSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    type: Literal["cli", "python", "http"]
    command: str | list[str] | None = None
    env: dict[str, str] = Field(default_factory=dict)
    use_proxy: bool = False
    proxy_upstream: str | None = None
    proxy_provider: Literal["auto", "openai", "anthropic"] = "auto"
    entrypoint: str | None = None
    url: str | None = None
    method: str = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    message_field: str = "message"
    session_id_field: str = "session_id"
    response_field: str = "response"
    timeout_seconds: float = Field(default=60.0, gt=0)

    @model_validator(mode="before")
    @classmethod
    def flatten_target(cls, value):
        if isinstance(value, dict) and value.get("type") in value:
            fields = dict(value)
            nested = fields.pop(fields["type"])
            return fields | nested
        return value

    @model_validator(mode="after")
    def check_target(self):
        key = {"cli": "command", "python": "entrypoint", "http": "url"}[self.type]
        if not getattr(self, key):
            raise ValueError(f"{self.type} target requires {key}")
        if self.use_proxy and not self.proxy_upstream:
            raise ValueError("use_proxy requires proxy_upstream")
        return self


class TaskSpec(BaseModel):
    model_config = ConfigDict(extra="allow")
    task_id: str
    trial_id: TraceId | None = None
    task_digest: str | None = None
    input_payload: Any = None
    pre_step_snapshot: dict[str, Any] | None = None
    user_sim: UserSimConfig | None = None

    @model_validator(mode="after")
    def defaults(self):
        if self.task_digest is None:
            self.task_digest = compute_task_digest(self.task_id, self.input_payload)
        if self.trial_id is None:
            candidate = getattr(self, "source_trial_id", None) or self.task_id
            self.trial_id = (
                candidate
                if re.fullmatch(r"[A-Za-z0-9._-]+", candidate)
                else ("trial-" + compute_task_digest(self.task_id, self.input_payload)[:24])
            )
        return self


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    concurrency: int = Field(default=4, gt=0)
    timeout_seconds: float = Field(default=120.0, gt=0)
    max_turns: int = Field(default=10, gt=0)
    isolated_workspace: bool = False
    resume: bool = False


class RunManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: TraceId | None = None
    sut_name: str | None = None
    sut_version: str | None = None
    git_commit: str | None = None
    target: TargetSpec
    tasks: list[TaskSpec] | str
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    user_sim: UserSimConfig | None = None
    graders: list[dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode="after")
    def resolve_files(self, info: ValidationInfo):
        base = (info.context or {}).get("base", Path.cwd())
        if isinstance(self.tasks, str):
            path = base / self.tasks
            if path.suffix.lower() == ".jsonl":
                with path.open(encoding="utf-8") as stream:
                    data = [json.loads(line) for line in stream if line.strip()]
            else:
                data = read_config(path)
            if isinstance(data, dict):
                data = data.get("cases")
            if not isinstance(data, list):
                raise ValueError("Expected a task list or an export with a cases array")
            self.tasks = [TaskSpec.model_validate(item) for item in data]
        if len({task.trial_id for task in self.tasks}) != len(self.tasks):
            raise ValueError("Duplicate trial IDs. Give each task a distinct trial_id.")
        if self.target.entrypoint:
            self.target.entrypoint = resolve_entrypoint(self.target.entrypoint, base)
        for spec in self.graders:
            if "entrypoint" in spec:
                spec["entrypoint"] = resolve_entrypoint(spec["entrypoint"], base)
            if isinstance(spec.get("rubric"), str):
                spec["rubric"] = str((base / spec["rubric"]).resolve())
        return self


def load_manifest(path: Path) -> RunManifest:
    return RunManifest.model_validate(read_config(path), context={"base": path.resolve().parent})
