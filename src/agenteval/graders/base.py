"""Shared grader input, result envelope and configuration dispatch."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

import httpx

from agenteval.protocol import GradeRecord
from agenteval.storage import AgentEvalStore


@dataclass
class GraderContext:
    store: AgentEvalStore
    run_id: str
    trial_id: str
    trial: dict[str, Any]
    spans: list[dict[str, Any]]
    task: dict[str, Any] | None = None

    @classmethod
    def from_store(cls, store, run_id, trial_id, task=None):
        trial = store.get_trial(run_id, trial_id)
        if trial is None:
            raise KeyError(trial_id)
        for field in ("final_output", "input_payload"):
            trial[field] = json.loads(trial[field + "_json"] or "null")
        return cls(store, run_id, trial_id, trial, store.get_trial_spans(run_id, trial_id), task)

    @property
    def final_output(self):
        if "final_output" in self.trial:
            return self.trial["final_output"]
        return json.loads(self.trial.get("final_output_json") or "null")

    def payload(self, span):
        if "payload" not in span:
            span["payload"] = self.store.rehydrate_span_payload(span)
        return span["payload"]

    def result(self, grader, **fields):
        return GradeRecord(
            grade_id=uuid4().hex,
            run_id=self.run_id,
            trial_id=self.trial_id,
            grader_type=grader.grader_type,
            grader_name=grader.name,
            created_at=datetime.now(UTC).isoformat(),
            **fields,
        )


class Grader(Protocol):
    name: str
    grader_type: Literal["deterministic", "llm_judge"]

    async def grade(self, ctx: GraderContext) -> GradeRecord: ...


def build_grader(
    spec: dict[str, Any], *, http_transport: httpx.AsyncBaseTransport | None = None
) -> Grader:
    from .deterministic import DeterministicGrader
    from .llm_judge import LLMJudge, RubricConfig, load_rubric

    kind = spec.get("type") or spec.get("name")
    if kind == "llm_judge":
        rubric = spec.get("rubric", {k: v for k, v in spec.items() if k != "type"})
        config = (
            load_rubric(Path(rubric))
            if isinstance(rubric, (str, Path))
            else RubricConfig.model_validate(rubric)
        )
        return LLMJudge(config, http_transport=http_transport)
    return DeterministicGrader(kind, spec)
