"""Universal Trace Protocol v2 single-layer trajectory wire types and addressing."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

_ID = r"[A-Za-z0-9._-]+"
_GROUP_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_GROUP_NAME_LENGTH = 128


def normalize_group_name(value: str | None) -> str | None:
    """Validate and trim a trajectory group name; empty strings normalize to None."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Group name must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_GROUP_NAME_LENGTH:
        raise ValueError(f"Group name exceeds maximum length ({MAX_GROUP_NAME_LENGTH})")
    if _GROUP_CONTROL.search(cleaned):
        raise ValueError("Group name cannot contain control characters")
    return cleaned
_URI = re.compile(
    rf"eval://(?P<trajectory_id>{_ID})"
    rf"(?:/turn/(?P<turn_idx>[0-9]+)(?:/span/(?P<span_id>{_ID}))?)?"
)
TraceId = Annotated[str, Field(pattern=rf"^{_ID}$")]
NonNegativeInt = Annotated[int, Field(ge=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]


@dataclass(frozen=True)
class ParsedUri:
    trajectory_id: str
    turn_idx: int | None = None
    span_id: str | None = None


def parse_eval_uri(uri: str) -> ParsedUri:
    match = _URI.fullmatch(uri) if isinstance(uri, str) else None
    if match is None:
        raise ValueError("Invalid eval URI")
    trajectory_id, turn, span = match.groups()
    return ParsedUri(trajectory_id, int(turn) if turn is not None else None, span)


def _checked_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(_ID, value):
        raise ValueError("Invalid trace ID")
    return value


def format_trajectory_uri(trajectory_id: str) -> str:
    return f"eval://{_checked_id(trajectory_id)}"


def format_turn_uri(trajectory_id: str, turn_idx: int) -> str:
    if type(turn_idx) is not int or turn_idx < 0:
        raise ValueError("turn_idx must be a non-negative integer")
    return f"{format_trajectory_uri(trajectory_id)}/turn/{turn_idx}"


def format_span_uri(trajectory_id: str, turn_idx: int, span_id: str) -> str:
    return f"{format_turn_uri(trajectory_id, turn_idx)}/span/{_checked_id(span_id)}"


class Outcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    TIMEOUT = "TIMEOUT"
    ERROR = "ERROR"
    UNSCORED = "UNSCORED"


class SpanType(StrEnum):
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    RETRIEVAL = "retrieval"
    SUBAGENT = "subagent"
    USER_SIM = "user_sim"
    GUARDRAIL = "guardrail"


class SpanStatus(StrEnum):
    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    INCOMPLETE = "incomplete"


class _Payload(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True, allow_inf_nan=False)


class LlmCallPayload(_Payload):
    system_prompt: str | None = None
    system_prompt_ref: str | None = None
    tools_schema: Any = None
    tools_schema_ref: str | None = None
    messages: list[dict[str, Any]] | None = None
    messages_blob_ref: str | None = None
    response_message: dict[str, Any] | None = None
    response_blob_ref: str | None = None
    sampling_params: dict[str, Any] = Field(default_factory=dict)
    model: str | None = None
    response_model: str | None = None
    endpoint: str | None = None
    http_status: int | None = None
    ttft_ms: NonNegativeFloat | None = None
    retry_attempt: NonNegativeInt | None = None
    response_received: bool | None = None
    raw_error: str | dict[str, Any] | None = None
    request_headers: dict[str, str] | None = None
    input_tokens: NonNegativeInt | None = None
    cached_input_tokens: NonNegativeInt | None = None
    cache_write_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    reasoning_tokens: NonNegativeInt | None = None
    provider_cost_usd: NonNegativeFloat | None = None


class ToolCallPayload(_Payload):
    tool_name: str
    call_id: str | None = None
    raw_arguments: Any = None
    raw_arguments_blob_ref: str | None = None
    raw_result: Any = None
    raw_result_blob_ref: str | None = None
    is_error: bool | None = None
    error_type: str | None = None
    error_traceback: str | None = None


class RetrievalDocument(_Payload):
    doc_id: str | None = None
    text: str | None = None
    text_blob_ref: str | None = None
    citation: str | None = None
    score: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetrievalPayload(_Payload):
    query: str
    source_id: str | None = None
    documents: list[RetrievalDocument] = Field(default_factory=list)
    is_error: bool | None = None
    raw_error: str | None = None


class SubagentPayload(_Payload):
    agent_name: str
    child_trajectory_id: TraceId | None = None
    task_summary: str | None = None
    result_summary: str | None = None
    is_error: bool | None = None
    raw_error: str | None = None


class UserSimPayload(_Payload):
    persona_id: str | None = None
    utterance: str
    goal_progress: str | None = None
    should_terminate: bool | None = None
    termination_reason: str | None = None
    sim_tokens: NonNegativeInt | None = None


class GuardrailPayload(_Payload):
    guardrail_name: str
    direction: Literal["input", "output", "tool"]
    triggered: bool
    action: Literal["allow", "block", "redact", "warn"]
    reason: str | None = None


_PAYLOADS: dict[SpanType, type[_Payload]] = {
    SpanType.LLM_CALL: LlmCallPayload,
    SpanType.TOOL_CALL: ToolCallPayload,
    SpanType.RETRIEVAL: RetrievalPayload,
    SpanType.SUBAGENT: SubagentPayload,
    SpanType.USER_SIM: UserSimPayload,
    SpanType.GUARDRAIL: GuardrailPayload,
}


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    schema_version: Literal["utp/2.0"] = "utp/2.0"


class TrajectoryStartRecord(_Record):
    record_type: Literal["trajectory_start"] = "trajectory_start"
    trajectory_id: TraceId
    title: str | None = None
    group_name: str | None = None
    task_id: str | None = None
    task_digest: str | None = None
    source_format: str | None = None
    sut_name: str | None = None
    started_at: str | None = None
    input_payload: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("group_name")
    @classmethod
    def _validate_group_name(cls, value: str | None) -> str | None:
        return normalize_group_name(value)


class BlobRecord(_Record):
    record_type: Literal["blob"] = "blob"
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    content_type: str = "text/plain"
    encoding: str = "utf-8"
    content: str


class SpanRecord(_Record):
    record_type: Literal["span"] = "span"
    trajectory_id: TraceId
    turn_idx: NonNegativeInt
    span_id: TraceId
    parent_span_id: TraceId | None = None
    span_type: SpanType = Field(strict=False)
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: NonNegativeFloat | None = None
    status: SpanStatus = Field(default=SpanStatus.OK, strict=False)
    payload: dict[str, Any]
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def normalize_payload(self) -> Self:
        self.payload = self.typed_payload().model_dump()
        return self

    def typed_payload(self) -> _Payload:
        return _PAYLOADS[self.span_type].model_validate(self.payload)

    @property
    def uri(self) -> str:
        return format_span_uri(self.trajectory_id, self.turn_idx, self.span_id)


class TrajectoryEndRecord(_Record):
    record_type: Literal["trajectory_end"] = "trajectory_end"
    trajectory_id: TraceId
    ended_at: str | None = None
    duration_ms: NonNegativeFloat | None = None
    outcome: Outcome = Field(strict=False)
    partial: bool = False
    final_output: Any = None
    error_summary: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class GradeDimension(_Payload):
    name: str
    passed: bool | None = None
    score: float | None = None
    max_score: float | None = None
    rationale: str | None = None
    evidence_span_uris: list[str] = Field(default_factory=list)


class JudgeAccounting(_Payload):
    model: str | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    duration_ms: NonNegativeFloat | None = None
    cost_usd: NonNegativeFloat | None = None


class GradeRecord(_Record):
    record_type: Literal["grade"] = "grade"
    grade_id: str
    trajectory_id: TraceId
    grader_name: str
    grader_type: Literal["deterministic", "llm_judge"]
    passed: bool | None = None
    score: float | None = None
    dimensions: list[GradeDimension] = Field(default_factory=list)
    evidence_span_uris: list[str] = Field(default_factory=list)
    judge_accounting: JudgeAccounting | None = None
    created_at: str | None = None


UtpRecord = Annotated[
    TrajectoryStartRecord | BlobRecord | SpanRecord | TrajectoryEndRecord | GradeRecord,
    Field(discriminator="record_type"),
]
_RECORD = TypeAdapter(UtpRecord)


def parse_utp_record(raw: dict[str, Any]) -> UtpRecord:
    return _RECORD.validate_python(raw)


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def compute_task_digest(task_id: str, input_payload: Any) -> str:
    data = canonical_json({"task_id": task_id, "input_payload": input_payload})
    return hashlib.sha256(data.encode()).hexdigest()


def compute_error_signature(span: SpanRecord) -> str | None:
    p = span.payload
    detail = None
    if span.span_type == SpanType.LLM_CALL:
        if p["http_status"] is not None and p["http_status"] >= 400:
            detail = p["http_status"]
        elif p["response_received"] is False:
            detail = "no_response"
        detail = detail or p["raw_error"]
    elif span.span_type == SpanType.TOOL_CALL:
        if p["is_error"] or span.status in (SpanStatus.ERROR, SpanStatus.TIMEOUT):
            detail = p["error_type"] or ("error" if p["is_error"] else span.status)
    elif span.span_type in (SpanType.RETRIEVAL, SpanType.SUBAGENT):
        detail = p["raw_error"] or ("error" if p["is_error"] else None)
    if not detail:
        if span.status not in (SpanStatus.ERROR, SpanStatus.TIMEOUT):
            return None
        detail = span.status
    if isinstance(detail, dict):
        detail = detail.get("type") or detail.get("code") or canonical_json(detail)
    parts = [span.span_type, str(detail)[:240]]
    if span.span_type == SpanType.TOOL_CALL:
        parts.insert(1, p["tool_name"][:240])
    return ":".join(parts)
