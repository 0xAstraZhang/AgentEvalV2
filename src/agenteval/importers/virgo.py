"""Convert Virgo session transcripts into Universal Trace Protocol v2 trajectory records."""

from __future__ import annotations

import gzip
import json
import math
import re
import zlib
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agenteval.protocol import (
    Outcome,
    SpanRecord,
    SpanStatus,
    SpanType,
    TrajectoryEndRecord,
    TrajectoryStartRecord,
    UtpRecord,
)
from agenteval.protocol.utp import canonical_json
from agenteval.proxy.parsers import (
    Protocol,
    ResponseCapture,
    json_body,
    request_fields,
    response_fields,
)

_BAD_ID_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_PEEK_BYTES = 64 * 1024
_TOKEN_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)


@dataclass
class _AttemptState:
    attempt_id: str
    model_call_id: str | None
    start_index: int
    attempt: int = 1
    turn_idx: int = 0
    agent: str = "main"
    purpose: str = "agent"
    model: str | None = None
    provider: str | None = None
    api: str | None = None
    start_record_time: str | None = None
    end_record_time: str | None = None
    started_at_iso: str | None = None
    ended_at_iso: str | None = None
    duration_s: float | None = None
    ttft_s: float | None = None
    http_status: int | None = None
    endpoint: str | None = None
    request_headers: dict[str, str] | None = None
    response_received: bool | None = None
    request_count: int | None = None
    response_count: int | None = None
    end_usage: dict[str, int] = field(default_factory=dict)
    provider_reported_cost_usd: float | None = None
    sampling_params: dict[str, Any] = field(default_factory=dict)
    messages: list[dict[str, Any]] | None = None
    end_index: int | None = None
    stop_reason: str | None = None
    error_kind: str | None = None
    assistant_msg: dict[str, Any] | None = None

    @property
    def failed(self) -> bool:
        return self.stop_reason == "error" or self.error_kind is not None


def sanitize_trace_id(value: str, fallback: str = "trace") -> str:
    """Coerce an arbitrary label into a valid UTP TraceId (`[A-Za-z0-9._-]+`)."""
    cleaned = _BAD_ID_CHARS.sub("-", value.strip()).strip("-")
    return cleaned or fallback


def _read_virgo_header(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            for _ in range(10):
                raw = stream.readline(_MAX_PEEK_BYTES + 1)
                if not raw or len(raw) > _MAX_PEEK_BYTES:
                    return None
                stripped = raw.strip()
                if not stripped:
                    continue
                obj = json.loads(stripped.decode("utf-8"))
                if (
                    isinstance(obj, dict)
                    and obj.get("type") == "session"
                    and "record_type" not in obj
                ):
                    return obj
                return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return None


def is_virgo_session_file(path: Path) -> bool:
    """Return True when `path` begins with a Virgo session header record."""
    return _read_virgo_header(path) is not None


def read_virgo_session_id(path: Path) -> str | None:
    """Read the session `id` from a Virgo session header if present."""
    header = _read_virgo_header(path)
    if header is None:
        return None
    raw_id = header.get("id")
    return raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None


def is_virgo_path(path: Path) -> bool:
    """Detect whether a file or directory holds Virgo session traces."""
    if path.is_file():
        return path.suffix == ".jsonl" and is_virgo_session_file(path)
    if not path.is_dir():
        return False
    if is_virgo_session_file(path / "session.jsonl"):
        return True
    jsonl_files = sorted(p for p in path.rglob("*.jsonl") if p.is_file())
    return any(p.name == "session.jsonl" for p in jsonl_files) and all(
        (
            p.name == "session.jsonl"
            or (p.parent.name == "subagents" and (p.parent.parent / "session.jsonl").is_file())
        )
        and is_virgo_session_file(p)
        for p in jsonl_files
    )


def discover_virgo_sessions(path: Path) -> list[Path]:
    """Find Virgo `session.jsonl` files under a file, session dir, or workspace dir."""
    if path.is_file():
        if not is_virgo_session_file(path):
            raise ValueError(f"Not a Virgo session file: {path}")
        return [path]
    if not path.is_dir():
        raise ValueError(f"Path does not exist: {path}")
    direct = path / "session.jsonl"
    if direct.is_file():
        if not is_virgo_session_file(direct):
            raise ValueError(f"Not a Virgo session file: {direct}")
        return [direct]
    sessions = sorted(
        p for p in path.rglob("session.jsonl") if p.is_file() and is_virgo_session_file(p)
    )
    if not sessions:
        raise ValueError(f"No Virgo session.jsonl files found under {path}")
    return sessions


def _parse_iso(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _infer_tz_offset(records: list[dict[str, Any]]) -> timedelta | None:
    """Infer naive-timestamp offset against UTC epoch from any paired message record."""
    for rec in records:
        if rec.get("type") != "message":
            continue
        iso_dt = _parse_iso(rec.get("timestamp"))
        msg_ts = (rec.get("message") or {}).get("timestamp")
        if iso_dt is None or not isinstance(msg_ts, (int, float)):
            continue
        if iso_dt.tzinfo is not None:
            return iso_dt.utcoffset()
        utc_naive = datetime.fromtimestamp(float(msg_ts), UTC).replace(tzinfo=None)
        delta_minutes = round((iso_dt - utc_naive).total_seconds() / 60)
        return timedelta(minutes=delta_minutes)
    return None


def _to_utc(iso_str: str | None, offset: timedelta | None) -> datetime | None:
    dt = _parse_iso(iso_str)
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(UTC)
    if offset is not None:
        return (dt - offset).replace(tzinfo=UTC)
    return dt.astimezone().astimezone(UTC)


def _epoch_to_utc(value: Any) -> datetime | None:
    if not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(float(value), UTC)


def _extract_text_blocks(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = [
        b["text"]
        for b in content
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]
    return "\n\n".join(parts) if parts else None


def _assistant_to_message(msg: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Convert a Virgo assistant message into UTP message + raw tool call list."""
    content = msg.get("content")
    texts: list[str] = []
    thoughts: list[str] = []
    raw_calls: list[dict[str, Any]] = []
    utp_calls: list[dict[str, Any]] = []

    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif kind == "thinking" and isinstance(block.get("thinking"), str):
                thoughts.append(block["thinking"])
            elif kind == "tool_call":
                call_id = block.get("id")
                name = block.get("name")
                args = block.get("arguments")
                raw_calls.append({"id": call_id, "name": name, "arguments": args})
                utp_calls.append(
                    {
                        "type": "function",
                        "id": call_id,
                        "function": {"name": name, "arguments": args},
                    }
                )

    out: dict[str, Any] = {"role": "assistant"}
    if texts:
        out["content"] = "".join(texts)
    if thoughts:
        out["reasoning_content"] = "".join(thoughts)
    if utp_calls:
        out["tool_calls"] = utp_calls
    return out, raw_calls


def _to_history_message(assistant_utp: dict[str, Any]) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant"}
    if "content" in assistant_utp:
        msg["content"] = assistant_utp["content"]
    if "reasoning_content" in assistant_utp:
        msg["thinking"] = assistant_utp["reasoning_content"]
    if "tool_calls" in assistant_utp:
        msg["tool_calls"] = assistant_utp["tool_calls"]
    return msg


def _virgo_protocol(api: str | None) -> Protocol:
    if api == "anthropic":
        return "anthropic"
    if api in ("responses", "openai-responses", "openai-codex"):
        return "responses"
    return "chat"


def _locate_numbered_artifact(
    directory: Path, attempt_id: str, suffixes: tuple[str, ...], preferred_index: int | None = None
) -> Path | None:
    if (
        not isinstance(attempt_id, str)
        or not attempt_id
        or Path(attempt_id).name != attempt_id
        or "\x00" in attempt_id
        or "\\" in attempt_id
    ):
        return None
    try:
        if directory.is_symlink() or not directory.is_dir():
            return None
        if type(preferred_index) is int and preferred_index >= 0:
            for suffix in suffixes:
                path = directory / f"{attempt_id}.{preferred_index}{suffix}"
                if not path.is_symlink() and path.is_file():
                    return path
        prefix = attempt_id + "."
        best = None
        for path in directory.iterdir():
            if not path.name.startswith(prefix):
                continue
            for rank, suffix in enumerate(suffixes):
                if path.name.endswith(suffix):
                    index = path.name[len(prefix) : -len(suffix)]
                    if (
                        index.isascii()
                        and index.isdigit()
                        and not path.is_symlink()
                        and path.is_file()
                    ):
                        candidate = (int(index), -rank, path)
                        if best is None or candidate > best:
                            best = candidate
                    break
        return best[-1] if best else None
    except (OSError, ValueError):
        return None


def _read_json_artifact(path: Path, max_bytes: int = 64 * 1024 * 1024) -> dict[str, Any] | None:
    if max_bytes < 0:
        return None
    try:
        with gzip.open(path, "rb") if path.name.endswith(".json.gz") else path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        parsed = json_body(raw) if len(raw) <= max_bytes else None
        return parsed if isinstance(parsed, dict) else None
    except (OSError, EOFError, zlib.error):
        return None


def _parse_request_body(
    session_dir: Path, attempt_id: str, api: str | None, preferred_index: int | None = None
) -> dict[str, Any]:
    path = _locate_numbered_artifact(
        session_dir / "requests", attempt_id, (".json.gz", ".json"), preferred_index
    )
    data = _read_json_artifact(path) if path else None
    return request_fields(_virgo_protocol(api), data) if data is not None else {}


def _parse_response_body(
    session_dir: Path, attempt_id: str, api: str | None, preferred_index: int | None = None
) -> dict[str, Any]:
    """Extract observed telemetry and error payloads from the final response."""
    path = _locate_numbered_artifact(
        session_dir / "responses", attempt_id, (".body",), preferred_index
    )
    if path is None:
        return {}
    try:
        raw = path.read_bytes()
    except OSError:
        return {}
    protocol = _virgo_protocol(api)
    parsed_json = json_body(raw)
    if isinstance(parsed_json, dict):
        fields = response_fields(protocol, parsed_json)
        fields["response_received"] = True
        return fields

    if b"data:" in raw:
        capture = ResponseCapture(protocol, "text/event-stream", 200, 0.0)
        capture.feed(raw, 0.0)
        fields = capture.finish(True)
        # Replaying static SSE bytes has no wire clock; never fabricate 0 ms TTFT.
        fields.pop("ttft_ms", None)
        fields["response_received"] = True
        return fields
    return {}


def _usage_from_assistant(msg: dict[str, Any]) -> dict[str, int]:
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return {}
    raw_in = usage.get("input")
    raw_out = usage.get("output")
    cache_read = usage.get("cache_read")
    cache_write = usage.get("cache_write")
    if msg.get("stop_reason") == "error" and not any(
        isinstance(v, int) and v > 0 for v in (raw_in, raw_out, cache_read, cache_write)
    ):
        return {}
    fields: dict[str, int] = {}
    if isinstance(raw_in, int) and raw_in >= 0:
        total_in = raw_in + (cache_read if isinstance(cache_read, int) and cache_read >= 0 else 0)
        fields["input_tokens"] = total_in
    if isinstance(cache_read, int) and cache_read >= 0:
        fields["cached_input_tokens"] = cache_read
    if isinstance(cache_write, int) and cache_write >= 0:
        fields["cache_write_tokens"] = cache_write
    if isinstance(raw_out, int) and raw_out >= 0:
        fields["output_tokens"] = raw_out
    return fields


def _tool_result_value(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            b["text"]
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]
        if len(texts) == len(content):
            return "\n".join(texts)
    return content


def _tool_error_type(msg: dict[str, Any]) -> str:
    details = msg.get("details")
    if isinstance(details, dict):
        exit_code = details.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            return f"exit_{exit_code}"
        execution = details.get("execution")
        if isinstance(execution, dict) and isinstance(execution.get("outcome"), str):
            return execution["outcome"]
    return "tool_error"


def _unique_id(base: str, used: set[str]) -> str:
    candidate = sanitize_trace_id(base, "span")
    if candidate not in used:
        used.add(candidate)
        return candidate
    idx = 2
    while f"{candidate}-{idx}" in used:
        idx += 1
    unique = f"{candidate}-{idx}"
    used.add(unique)
    return unique


def _sampling_from_header(data: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "max_tokens",
        "requested_max_tokens",
        "requested_effort",
        "wire_effort",
        "effective_effort",
    )
    return {k: data[k] for k in keys if data.get(k) is not None}


def _read_session_lines(session_path: Path) -> tuple[list[dict[str, Any]], bool]:
    records: list[dict[str, Any]] = []
    malformed = False
    with session_path.open("rb") as stream:
        for raw in stream:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                malformed = True
                continue
            if isinstance(obj, dict):
                records.append(obj)
            else:
                malformed = True
    return records, malformed


def _build_llm_span(
    trajectory_id: str,
    attempt: _AttemptState,
    session_dir: Path,
    offset: timedelta | None,
    used_ids: set[str],
) -> tuple[SpanRecord, list[dict[str, Any]]]:
    span_id = _unique_id(attempt.attempt_id, used_ids)
    msg = attempt.assistant_msg or {}
    error_details = msg.get("error_details") if isinstance(msg.get("error_details"), dict) else {}
    ctx = error_details.get("context") if isinstance(error_details.get("context"), dict) else {}
    http_info = ctx.get("http") if isinstance(ctx.get("http"), dict) else {}

    start_dt = (
        _to_utc(attempt.started_at_iso, timedelta(0))
        or _epoch_to_utc(msg.get("timestamp"))
        or _to_utc(attempt.start_record_time, offset)
    )
    duration = attempt.duration_s
    if duration is None:
        duration = _nonnegative_number(ctx.get("duration"))
    end_dt = _to_utc(attempt.ended_at_iso, timedelta(0))
    if end_dt is None:
        end_dt = (
            start_dt + timedelta(seconds=duration)
            if start_dt and duration is not None
            else _to_utc(attempt.end_record_time, offset)
        )
    duration_ms = duration * 1000 if duration is not None else None
    if duration_ms is None and start_dt and end_dt:
        end_dt = max(end_dt, start_dt)
        duration_ms = (end_dt - start_dt).total_seconds() * 1000

    api = attempt.api or msg.get("api")
    req_fields = _parse_request_body(session_dir, attempt.attempt_id, api, attempt.request_count)
    body_fields = _parse_response_body(session_dir, attempt.attempt_id, api, attempt.response_count)

    response_msg: dict[str, Any] | None = None
    raw_calls: list[dict[str, Any]] = []
    if msg:
        response_msg, raw_calls = _assistant_to_message(msg)
    elif "response_message" in body_fields:
        response_msg = body_fields["response_message"]

    is_error = (
        attempt.failed or msg.get("stop_reason") == "error" or msg.get("error_kind") is not None
    )
    status = (
        SpanStatus.INCOMPLETE
        if attempt.end_index is None
        else (SpanStatus.ERROR if is_error else SpanStatus.OK)
    )

    http_status = attempt.http_status
    if http_status is None:
        http_status = http_info.get("status_code")
    response_received = attempt.response_received
    if response_received is None:
        response_received = bool(
            body_fields.get("response_received")
            or http_status is not None
            or (attempt.end_index is not None and (not is_error or bool(msg.get("content"))))
        )

    payload: dict[str, Any] = {
        "model": req_fields.get("model") or attempt.model or msg.get("model"),
        "response_model": body_fields.get("response_model") or msg.get("model"),
        "endpoint": attempt.endpoint or http_info.get("endpoint"),
        "http_status": http_status,
        "request_headers": attempt.request_headers,
        "ttft_ms": attempt.ttft_s * 1000 if attempt.ttft_s is not None else None,
        "provider_cost_usd": attempt.provider_reported_cost_usd,
        "retry_attempt": max(0, attempt.attempt - 1),
        "response_received": response_received,
        "sampling_params": {**attempt.sampling_params, **req_fields.get("sampling_params", {})},
        "messages": req_fields["messages"]
        if req_fields.get("messages") is not None
        else attempt.messages,
        "tools_schema": req_fields.get("tools_schema"),
        "system_prompt": req_fields.get("system_prompt"),
        "response_message": response_msg,
    }
    if not is_error:
        payload.update(_usage_from_assistant(msg))
    if (
        not is_error
        or any(attempt.end_usage.values())
        or any(body_fields.get(k) for k in _TOKEN_KEYS)
    ):
        payload.update(attempt.end_usage)
    payload.update({key: body_fields[key] for key in _TOKEN_KEYS if key in body_fields})

    if is_error:
        payload["raw_error"] = (
            body_fields.get("raw_error")
            or msg.get("error_message")
            or error_details.get("message")
            or attempt.error_kind
        )

    metadata: dict[str, Any] = {
        "model_call_id": attempt.model_call_id,
        "attempt_id": attempt.attempt_id,
        "provider": attempt.provider or msg.get("provider"),
        "api": api,
        "purpose": attempt.purpose,
        "agent": attempt.agent,
        "stop_reason": attempt.stop_reason or msg.get("stop_reason"),
    }

    span = SpanRecord(
        trajectory_id=trajectory_id,
        turn_idx=attempt.turn_idx,
        span_id=span_id,
        span_type=SpanType.LLM_CALL,
        status=status,
        started_at=start_dt.isoformat() if start_dt else None,
        ended_at=end_dt.isoformat() if end_dt else None,
        duration_ms=duration_ms,
        payload=payload,
        metadata={k: v for k, v in metadata.items() if v is not None},
    )
    return span, raw_calls


def _build_tool_span(
    trajectory_id: str,
    turn_idx: int,
    parent_span_id: str | None,
    call_id: str | None,
    tool_name: str,
    raw_args: Any,
    msg: dict[str, Any],
    used_ids: set[str],
    child_trajectory_ids: dict[str, str],
) -> SpanRecord:
    span_id = _unique_id(call_id or f"tool-{tool_name}", used_ids)
    details = msg.get("details") if isinstance(msg.get("details"), dict) else {}
    raw_dur = details.get("duration")
    duration_ms = (
        float(raw_dur) * 1000.0 if isinstance(raw_dur, (int, float)) and raw_dur >= 0 else None
    )
    end_dt = _epoch_to_utc(msg.get("timestamp"))
    start_dt = (
        end_dt - timedelta(seconds=float(raw_dur))
        if end_dt is not None and duration_ms is not None
        else end_dt
    )
    is_error = bool(msg.get("is_error"))
    result = _tool_result_value(msg.get("content"))
    agent_id = details.get("agent_id")
    if tool_name == "agent" and isinstance(agent_id, str) and agent_id in child_trajectory_ids:
        span_type = SpanType.SUBAGENT
        args = raw_args if isinstance(raw_args, dict) else {}
        summaries = (args.get("description"), args.get("prompt"), details.get("description"))
        summary = next((s for s in summaries if isinstance(s, str) and s.strip()), None)
        result_summary = result if isinstance(result, str) else canonical_json(result)
        if result is None:
            result_summary = ""
        payload = {
            "agent_name": agent_id,
            "child_trajectory_id": child_trajectory_ids[agent_id],
            "task_summary": summary,
            "result_summary": result_summary,
            "is_error": is_error,
            "raw_error": (result_summary or _tool_error_type(msg)) if is_error else None,
        }
        metadata = {
            "tool_name": tool_name,
            "call_id": call_id,
            "raw_arguments": raw_args,
            "details": details,
        }
    else:
        span_type = SpanType.TOOL_CALL
        payload = {
            "tool_name": tool_name,
            "call_id": call_id,
            "raw_arguments": raw_args,
            "raw_result": result,
            "is_error": is_error,
        }
        if is_error:
            payload["error_type"] = _tool_error_type(msg)
        metadata = {"details": details} if details else {}
    return SpanRecord(
        trajectory_id=trajectory_id,
        turn_idx=turn_idx,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_type=span_type,
        status=SpanStatus.ERROR if is_error else SpanStatus.OK,
        started_at=start_dt.isoformat() if start_dt else None,
        ended_at=end_dt.isoformat() if end_dt else None,
        duration_ms=duration_ms,
        payload=payload,
        metadata={k: v for k, v in metadata.items() if v is not None},
    )


def _nonnegative_number(value: Any) -> float | None:
    if type(value) in (float, int) and value >= 0 and math.isfinite(value):
        return float(value)
    return None


def _collect_attempts(records: list[dict]) -> dict[str, dict[str, _AttemptState]]:
    attempts_by_id: dict[str, _AttemptState] = {}
    by_agent: dict[str, dict[str, _AttemptState]] = defaultdict(dict)
    turns: dict[str, dict[str, int]] = defaultdict(dict)
    latest_by_agent: dict[str, _AttemptState] = {}
    for idx, rec in enumerate(records):
        data = rec.get("data")
        if rec.get("type") != "custom" or not isinstance(data, dict):
            continue
        kind = rec.get("kind")
        attempt_id = data.get("attempt_id")
        agent = data.get("agent") or "main"
        if kind == "model_attempt_start":
            attempt_id = str(attempt_id or f"llm-{idx}")
            call_id = str(data.get("model_call_id") or attempt_id)
            turn = turns[agent].setdefault(call_id, len(turns[agent]))
            attempt = _AttemptState(
                attempt_id,
                call_id,
                start_index=idx,
                attempt=int(data.get("attempt") or 1),
                agent=agent,
                purpose=data.get("purpose") or "agent",
                turn_idx=turn,
                model=data.get("model"),
                provider=data.get("provider"),
                api=data.get("api"),
                start_record_time=rec.get("timestamp"),
                started_at_iso=data.get("started_at"),
            )
            attempts_by_id[attempt_id] = by_agent[agent][attempt_id] = attempt
            latest_by_agent[agent] = attempt
        elif kind == "request_header":
            attempt = attempts_by_id.get(attempt_id) if attempt_id else latest_by_agent.get(agent)
            if attempt is not None and (attempt_id or attempt.end_index is None):
                attempt.sampling_params.update(_sampling_from_header(data))
        elif kind == "model_attempt_end":
            attempt = attempts_by_id.get(attempt_id)
            if attempt is None:
                continue
            attempt.end_index = idx
            attempt.end_record_time = rec.get("timestamp")
            attempt.stop_reason = data.get("stop_reason")
            attempt.error_kind = data.get("error_kind")
            attempt.started_at_iso = data.get("started_at") or attempt.started_at_iso
            attempt.ended_at_iso = data.get("ended_at")
            attempt.duration_s = _nonnegative_number(data.get("duration_s"))
            attempt.ttft_s = _nonnegative_number(data.get("ttft_s"))
            if type(data.get("http_status")) is int:
                attempt.http_status = data["http_status"]
            if isinstance(data.get("endpoint"), str):
                attempt.endpoint = data["endpoint"]
            headers = data.get("request_headers")
            if (
                isinstance(headers, dict)
                and headers
                and all(isinstance(v, str) for v in headers.values())
            ):
                attempt.request_headers = headers
            if isinstance(data.get("response_received"), bool):
                attempt.response_received = data["response_received"]
            attempt.request_count = data.get("request_count")
            attempt.response_count = data.get("response_count")
            usage = data.get("usage")
            if isinstance(usage, dict):
                attempt.end_usage = {
                    k: usage[k] for k in _TOKEN_KEYS if type(usage.get(k)) is int and usage[k] >= 0
                }
            attempt.provider_reported_cost_usd = _nonnegative_number(
                data.get("provider_reported_cost_usd")
            )
    return by_agent


def _bind_assistants(
    records: list[dict],
    attempts: dict[str, _AttemptState],
    agent: str,
) -> dict[str, int]:
    """Reserve explicit bindings before matching older transcripts by position."""
    bound = {}
    unmatched = {}
    for idx, rec in enumerate(records):
        msg = rec.get("message")
        if (
            rec.get("type") != "message"
            or not isinstance(msg, dict)
            or msg.get("role") != "assistant"
        ):
            continue
        attempt = attempts.get(rec.get("attempt_id"))
        if attempt is None:
            unmatched[idx] = msg
        elif attempt.purpose == "agent" and attempt.assistant_msg is None:
            attempt.assistant_msg = msg
            bound[attempt.attempt_id] = idx

    conversation = [a for a in attempts.values() if a.purpose == "agent"]
    if agent != "main":
        # A legacy child writes one reply per logical call, even after several retries.
        calls = {a.model_call_id: a for a in conversation}
        pending = deque(a for a in calls.values() if a.assistant_msg is None)
        next_turn = max((a.turn_idx for a in attempts.values()), default=-1) + 1
        for idx, msg in unmatched.items():
            failed = msg.get("stop_reason") == "error" or msg.get("error_kind") is not None
            while len(pending) > 1 and pending[0].failed and not failed:
                pending.popleft()
            if pending:
                attempt = pending.popleft()
            else:
                # Older children can contain observed replies without attempt events.
                sid = str(
                    records[idx].get("attempt_id") or records[idx].get("id") or f"assistant-{idx}"
                )
                if sid in attempts:
                    continue
                attempt = _AttemptState(
                    sid,
                    None,
                    idx,
                    turn_idx=next_turn,
                    agent=agent,
                    end_index=idx,
                    end_record_time=records[idx].get("timestamp"),
                )
                next_turn += 1
                attempts[sid] = attempt
            attempt.assistant_msg = msg
            bound[attempt.attempt_id] = idx
        return bound

    remaining = iter(a for a in conversation if a.assistant_msg is None)
    upcoming = next(remaining, None)
    available = {}
    for idx, msg in unmatched.items():
        while upcoming and upcoming.start_index <= idx:
            available[upcoming.attempt_id] = upcoming
            upcoming = next(remaining, None)
        if not available:
            continue
        failed = msg.get("stop_reason") == "error" or msg.get("error_kind") is not None
        attempt = next(
            (
                a
                for a in reversed(available.values())
                if a.failed == failed or a.end_index is None or a.end_index > idx
            ),
            next(reversed(available.values())),
        )
        available.pop(attempt.attempt_id)
        attempt.assistant_msg = msg
        bound[attempt.attempt_id] = idx
    return bound


def _attempt_timeline(
    records: list[dict],
    attempts: dict[str, _AttemptState],
    agent: str,
    offset: timedelta | None,
) -> tuple[dict[int, list[_AttemptState]], dict[int, list[_AttemptState]]]:
    """Index history snapshots and completed spans against this agent's transcript."""
    bound = _bind_assistants(records, attempts, agent)
    starts, finishes = defaultdict(list), defaultdict(list)
    if agent == "main":
        for sid, attempt in attempts.items():
            starts[attempt.start_index].append(attempt)
            index = bound.get(sid, attempt.end_index)
            finishes[index if index is not None else len(records)].append(attempt)
    else:
        # Child JSONLs have independent record indices. Use their record clocks
        # where available, and the next bound reply to break ties or bridge missing clocks.
        clock = sorted(
            (dt, i)
            for i, rec in enumerate(records)
            if (dt := _to_utc(rec.get("timestamp"), offset)) is not None
        )

        def position(dt, fallback):
            if dt is not None and clock:
                pos = bisect_right(clock, (dt, len(records)))
                if pos < len(clock):
                    return min(clock[pos][1], fallback)
            return fallback

        ordered = sorted(
            attempts.values(),
            key=lambda a: a.end_index if a.end_index is not None else a.start_index,
        )
        next_reply = len(records)
        for attempt in reversed(ordered):
            if attempt.attempt_id in bound:
                next_reply = finish = bound[attempt.attempt_id]
            else:
                end = _to_utc(attempt.ended_at_iso, timedelta(0)) or _to_utc(
                    attempt.end_record_time, offset
                )
                finish = position(end, next_reply)
            start = _to_utc(attempt.started_at_iso, timedelta(0)) or _to_utc(
                attempt.start_record_time, offset
            )
            starts[position(start, finish)].append(attempt)
            finishes[finish].append(attempt)
        for batch in finishes.values():
            batch.reverse()
    return starts, finishes


def _convert_transcript(
    records: list[dict],
    malformed: bool,
    trajectory_id: str,
    session_dir: Path,
    attempts: dict[str, _AttemptState],
    child_trajectory_ids: dict[str, str],
    *,
    agent: str = "main",
    parent_trajectory_id: str | None = None,
    source_label: str | None,
    workspace_cwd: str | None,
) -> list[UtpRecord]:
    header = records[0]
    offset = _infer_tz_offset(records)
    session_id = str(header.get("id") or trajectory_id)
    cwd = header.get("cwd") or workspace_cwd

    user_texts: list[str] = []
    all_times: list[datetime] = []
    history: list[dict[str, Any]] = []
    spans: list[SpanRecord] = []
    used_span_ids: set[str] = set()
    active_run_depth = 0
    starts, finishes = _attempt_timeline(records, attempts, agent, offset)
    last_turn = 0
    child_meta: dict[str, Any] = {}
    parent_call_ids: list[str] = []
    pending_tool_calls: dict[str, tuple[int, str, Any]] = {}
    transcript_tool_args: dict[str, Any] = {}
    last_assistant_text: str | None = None
    last_assistant_error: str | None = None
    last_ended_in_error = False

    def emit_attempt(attempt: _AttemptState) -> None:
        nonlocal last_assistant_text, last_assistant_error, last_ended_in_error, last_turn
        span, raw_calls = _build_llm_span(
            trajectory_id, attempt, session_dir, offset, used_span_ids
        )
        spans.append(span)
        attempt.messages = None
        for time in (span.started_at, span.ended_at):
            if dt := _parse_iso(time):
                all_times.append(dt)
        if attempt.purpose != "agent":
            return
        last_turn = attempt.turn_idx
        msg = attempt.assistant_msg or {}
        if span.status == SpanStatus.ERROR:
            last_ended_in_error = True
            last_assistant_error = msg.get("error_message") or (
                span.payload.get("raw_error")
                if isinstance(span.payload.get("raw_error"), str)
                else canonical_json(span.payload.get("raw_error"))
            )
        else:
            last_ended_in_error = False
            last_assistant_error = None
            resp_msg = span.payload.get("response_message") or {}
            if isinstance(resp_msg.get("content"), str) and resp_msg["content"]:
                last_assistant_text = resp_msg["content"]
            if resp_msg and any(
                k in resp_msg for k in ("content", "reasoning_content", "tool_calls")
            ):
                history.append(_to_history_message(resp_msg))
        for call in raw_calls:
            cid = call.get("id")
            if isinstance(cid, str) and cid:
                pending_tool_calls[cid] = (
                    attempt.turn_idx,
                    span.span_id,
                    call.get("arguments"),
                )

    for idx in range(len(records) + 1):
        for attempt in starts.get(idx, ()):
            if attempt.purpose == "agent":
                attempt.messages = list(history)
        for attempt in finishes.get(idx, ()):
            emit_attempt(attempt)
        if idx == len(records):
            break
        rec = records[idx]
        if dt := _to_utc(rec.get("timestamp"), offset):
            all_times.append(dt)
        rtype = rec.get("type")
        kind = rec.get("kind")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}

        if rtype == "custom":
            if kind == "transcript_run_start" and data.get("agent", agent) == agent:
                active_run_depth += 1
            elif kind == "transcript_run_end" and data.get("agent", agent) == agent:
                active_run_depth = max(0, active_run_depth - 1)
            elif parent_trajectory_id and kind in ("subagent_run", "subagent_identity"):
                for key in ("description", "model", "read_only"):
                    if data.get(key) is not None and data[key] != "":
                        child_meta[key] = data[key]
                cid = data.get("parent_tool_call_id")
                if isinstance(cid, str) and cid.strip() and cid not in parent_call_ids:
                    parent_call_ids.append(cid)
            elif parent_trajectory_id and kind == "subagent_status":
                child_meta["status"] = data.get("status")
            elif kind == "transcript_tool_result":
                cid = data.get("tool_call_id")
                if isinstance(cid, str) and cid and "args" in data:
                    transcript_tool_args[cid] = data.get("args")
        elif rtype == "message":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            if dt := _epoch_to_utc(msg.get("timestamp")):
                all_times.append(dt)
            role = msg.get("role")
            if role == "user":
                text = _extract_text_blocks(msg.get("content"))
                if text is not None:
                    user_texts.append(text)
                    history.append({"role": "user", "content": text})
            elif role == "toolResult":
                cid = msg.get("tool_call_id")
                tool_name = str(msg.get("tool_name") or "tool")
                turn_idx, parent_span_id, call_args = pending_tool_calls.pop(
                    cid, (last_turn, None, None)
                )
                raw_args = call_args if call_args is not None else transcript_tool_args.get(cid)
                tool_span = _build_tool_span(
                    trajectory_id,
                    turn_idx,
                    parent_span_id,
                    cid,
                    tool_name,
                    raw_args,
                    msg,
                    used_span_ids,
                    child_trajectory_ids,
                )
                spans.append(tool_span)
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": _tool_result_value(msg.get("content")),
                    }
                )

    has_unclosed_attempt = any(a.end_index is None for a in attempts.values())

    start_dt = min(all_times) if all_times else None
    end_dt = max(all_times) if all_times else None
    duration_ms = (
        (end_dt - start_dt).total_seconds() * 1000.0
        if start_dt is not None and end_dt is not None and end_dt >= start_dt
        else None
    )

    first_prompt = " ".join(user_texts[0].split()) if user_texts else ""
    title = first_prompt[:120] if first_prompt else session_id
    task_id = first_prompt.replace("/", " ")[:80] if first_prompt else session_id
    partial = malformed or active_run_depth > 0 or has_unclosed_attempt or bool(pending_tool_calls)
    outcome = Outcome.ERROR if last_ended_in_error else Outcome.UNSCORED

    source_format = "virgo_subagent_session" if parent_trajectory_id else "virgo_session"
    if parent_trajectory_id:
        title = f"[{agent}] {child_meta.get('description') or first_prompt}"[:120]
        child_meta.update(
            parent_trajectory_id=parent_trajectory_id,
            agent_id=agent,
            parent_tool_call_ids=parent_call_ids,
        )
        if child_meta.get("status") == "error":
            outcome = Outcome.ERROR
        if child_meta.get("status") in ("running", "incomplete", "aborted"):
            partial = True
    base_meta = {
        k: v
        for k, v in {
            **child_meta,
            "source_format": source_format,
            "session_id": session_id,
            "cwd": cwd,
            "source_path": source_label,
        }.items()
        if v is not None
    }
    start_record = TrajectoryStartRecord(
        trajectory_id=trajectory_id,
        title=title,
        task_id=task_id,
        source_format=source_format,
        sut_name="virgo",
        started_at=start_dt.isoformat() if start_dt else None,
        input_payload={
            "prompt": user_texts[0] if user_texts else None,
            "user_messages": user_texts,
            "cwd": cwd,
            "session_id": session_id,
        },
        metadata=base_meta,
    )
    end_record = TrajectoryEndRecord(
        trajectory_id=trajectory_id,
        ended_at=end_dt.isoformat() if end_dt else None,
        duration_ms=duration_ms,
        outcome=outcome,
        partial=partial,
        final_output=None if last_ended_in_error else last_assistant_text,
        error_summary=last_assistant_error if last_ended_in_error else None,
        metadata={"source_format": source_format, "session_id": session_id},
    )
    return [start_record, *spans, end_record]


def convert_virgo_session_bundle(
    session_path: Path,
    trajectory_id: str,
    *,
    source_label: str | None = None,
    workspace_cwd: str | None = None,
    used_ids: set[str] | None = None,
) -> list[tuple[str, list[UtpRecord]]]:
    """Convert a session and its child transcripts, resolving links before emission."""
    records, malformed = _read_session_lines(session_path)
    if not records or records[0].get("type") != "session":
        raise ValueError(f"Invalid Virgo session header in {session_path}")

    session_dir = session_path.parent
    subagents = session_dir / "subagents"
    candidates = () if subagents.is_symlink() else subagents.glob("subagent-*.jsonl")
    children = sorted(
        (p for p in candidates if not p.is_symlink() and is_virgo_session_file(p)),
        key=lambda p: [int(s) if i % 2 else s for i, s in enumerate(re.split(r"([0-9]+)", p.name))],
    )
    ids = used_ids if used_ids is not None else set()
    ids.add(trajectory_id)
    child_ids = {p.stem: _unique_id(f"{trajectory_id}--{p.stem}", ids) for p in children}
    by_agent = _collect_attempts(records)
    main = _convert_transcript(
        records,
        malformed,
        trajectory_id,
        session_dir,
        by_agent["main"],
        child_ids,
        source_label=source_label,
        workspace_cwd=workspace_cwd,
    )
    bundle = [(trajectory_id, main)]
    for path in children:
        child_records, child_malformed = _read_session_lines(path)
        child_id = child_ids[path.stem]
        child = _convert_transcript(
            child_records,
            child_malformed,
            child_id,
            session_dir,
            by_agent[path.stem],
            {},
            agent=path.stem,
            parent_trajectory_id=trajectory_id,
            source_label=source_label or str(path),
            workspace_cwd=records[0].get("cwd") or workspace_cwd,
        )
        bundle.append((child_id, child))
    return bundle


def convert_virgo_session(
    session_path: Path,
    trajectory_id: str,
    *,
    source_label: str | None = None,
    workspace_cwd: str | None = None,
) -> list[UtpRecord]:
    """Return the main trajectory for callers importing one Virgo session."""
    return convert_virgo_session_bundle(
        session_path, trajectory_id, source_label=source_label, workspace_cwd=workspace_cwd
    )[0][1]


def _read_workspace_meta(path: Path) -> dict[str, Any]:
    meta_file = (path.parent if path.is_file() else path) / ".workspace.json"
    if not meta_file.is_file():
        return {}
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _trajectory_id_for_session(session_path: Path) -> str:
    if session_path.name == "session.jsonl":
        return session_path.parent.name
    session_id = read_virgo_session_id(session_path)
    return session_path.stem or session_id or "virgo-session"


def write_virgo_as_utp_dir(
    source: Path,
    dest_dir: Path,
    *,
    source_label: str | None = None,
) -> list[Path]:
    """Convert Virgo session(s) under `source` into per-trajectory UTP v2 JSONL files."""
    sessions = discover_virgo_sessions(source)
    ws_meta = _read_workspace_meta(source)
    workspace_cwd = ws_meta.get("cwd") if isinstance(ws_meta.get("cwd"), str) else None
    resolved_source_label = source_label if source_label is not None else str(source.resolve())

    dest_dir.mkdir(parents=True, exist_ok=True)
    used_ids: set[str] = set()
    written: list[Path] = []
    session_ids = {
        path: _unique_id(_trajectory_id_for_session(path), used_ids) for path in sessions
    }
    for session_path, trajectory_id in session_ids.items():
        bundle = convert_virgo_session_bundle(
            session_path,
            trajectory_id,
            source_label=resolved_source_label,
            workspace_cwd=workspace_cwd,
            used_ids=used_ids,
        )
        for tid, records in bundle:
            out_path = dest_dir / f"{tid}.jsonl"
            with out_path.open("w", encoding="utf-8") as stream:
                for record in records:
                    stream.write(record.model_dump_json() + "\n")
            written.append(out_path)
    return written
