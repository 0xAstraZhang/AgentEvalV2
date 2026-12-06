"""Shared trajectory grader input and result envelope."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from uuid import uuid4

from agenteval.protocol import GradeRecord
from agenteval.storage import AgentEvalStore


@dataclass
class GraderContext:
    store: AgentEvalStore
    trajectory_id: str
    trajectory: dict[str, Any]
    spans: list[dict[str, Any]]

    @classmethod
    def from_store(cls, store: AgentEvalStore, trajectory_id: str):
        trajectory = store.get_trajectory(trajectory_id)
        if trajectory is None:
            raise KeyError(trajectory_id)
        for field in ("final_output", "input_payload"):
            trajectory[field] = json.loads(trajectory[field + "_json"] or "null")
        return cls(store, trajectory_id, trajectory, store.get_trajectory_spans(trajectory_id))

    @property
    def final_output(self):
        if "final_output" in self.trajectory:
            return self.trajectory["final_output"]
        return json.loads(self.trajectory.get("final_output_json") or "null")

    def payload(self, span):
        if "payload" not in span:
            span["payload"] = self.store.rehydrate_span_payload(span)
        return span["payload"]

    def result(self, grader, **fields):
        return GradeRecord(
            grade_id=uuid4().hex,
            trajectory_id=self.trajectory_id,
            grader_type=grader.grader_type,
            grader_name=grader.name,
            created_at=datetime.now(UTC).isoformat(),
            **fields,
        )


class Grader(Protocol):
    name: str
    grader_type: Literal["deterministic", "llm_judge"]

    async def grade(self, ctx: GraderContext) -> GradeRecord: ...
