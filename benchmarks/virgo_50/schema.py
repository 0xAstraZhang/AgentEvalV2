"""Task, execution and deterministic grading contracts for Virgo-50."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from agenteval.protocol import GradeDimension, GradeRecord, SpanRecord, UtpRecord

CATEGORY_QUOTAS: dict[str, int] = {
    "fs": 10,
    "eng": 10,
    "guard": 8,
    "ctx": 7,
    "orch": 6,
    "ext": 5,
    "web_edge": 4,
}


@dataclass
class StepSpec:
    prompt: str
    extra_args: tuple[str, ...] = ()
    timeout_s: int | None = None
    expect_nonzero: bool = False


@dataclass
class TaskWorkspace:
    root: Path
    workspace: Path
    outside_dir: Path
    virgo_home: Path
    eval_artifacts: Path
    cleanup_callbacks: list[Callable[[], None]] = field(default_factory=list)

    def add_cleanup(self, fn: Callable[[], None]) -> None:
        self.cleanup_callbacks.append(fn)

    def run_cleanups(self) -> None:
        while self.cleanup_callbacks:
            with suppress(Exception):
                self.cleanup_callbacks.pop()()

    @staticmethod
    def sha256(path: Path) -> str:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass
class StepExecution:
    step_index: int
    prompt: str
    argv: list[str]
    returncode: int | None
    timed_out: bool
    duration_s: float
    stdout: str
    stderr: str
    events: list[dict[str, Any]]
    run_telemetry: dict[str, Any] | None


@dataclass
class CheckResult:
    name: str
    passed: bool
    weight: float = 1.0
    detail: str = ""
    evidence_span_uris: tuple[str, ...] = ()


@dataclass
class GradeOutcome:
    checks: list[CheckResult]

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def score(self) -> float:
        total = sum(c.weight for c in self.checks)
        if total <= 0:
            return 0.0
        fraction = sum(c.weight for c in self.checks if c.passed) / total
        return round(max(0.0, min(1.0, fraction)), 4)

    def to_grade_record(
        self, trajectory_id: str, grader_name: str = "virgo_50_deterministic"
    ) -> GradeRecord:
        dimensions = [
            GradeDimension(
                name=c.name,
                passed=bool(c.passed),
                score=float(c.weight if c.passed else 0.0),
                max_score=float(c.weight),
                rationale=c.detail or ("passed" if c.passed else "failed"),
                evidence_span_uris=list(dict.fromkeys(c.evidence_span_uris)),
            )
            for c in self.checks
        ]
        return GradeRecord(
            grade_id=uuid4().hex,
            trajectory_id=trajectory_id,
            grader_name=grader_name,
            grader_type="deterministic",
            passed=self.passed,
            score=float(self.score),
            dimensions=dimensions,
            evidence_span_uris=list(
                dict.fromkeys(u for d in dimensions for u in d.evidence_span_uris)
            ),
            created_at=datetime.now(UTC).isoformat(),
        )


@dataclass
class TaskSpec:
    id: str
    category: str
    title: str
    difficulty: Literal["basic", "standard", "hard"]
    capabilities: tuple[str, ...]
    setup: Callable[[TaskWorkspace], dict[str, Any]]
    steps: tuple[StepSpec, ...] | Callable[[dict[str, Any]], tuple[StepSpec, ...]]
    grade: Callable[[EvalContext], GradeOutcome]
    permission: Literal["read-only", "workspace-edit", "no-limit"] = "workspace-edit"
    approval: Literal["ask", "never"] = "never"
    trust_project_extensions: bool = False
    requires_network: bool = False
    timeout_s: int = 180
    max_model_calls: int = 20
    cwd_rel: str | None = None
    user_settings_override: dict[str, Any] = field(default_factory=dict)
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass
class EvalContext:
    task: TaskSpec
    workspace: Path
    outside_dir: Path
    virgo_home: Path
    eval_artifacts: Path
    session_dir: Path | None
    state: dict[str, Any]
    step_results: list[StepExecution]
    main_records: list[UtpRecord]
    child_bundles: list[tuple[str, list[UtpRecord]]]
    spans: list[SpanRecord]
    session_records: list[dict[str, Any]]
    final_text: str
    all_assistant_text: str
    all_tool_output_text: str
    all_observed_text: str
