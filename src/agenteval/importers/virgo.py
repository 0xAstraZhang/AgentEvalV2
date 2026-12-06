"""Convert Virgo session transcripts into Universal Trace Protocol v1 records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agenteval.protocol import (
    Outcome,
    RunMetaRecord,
    SpanRecord,
    SpanStatus,
    SpanType,
    TrialEndRecord,
    TrialStartRecord,
    UtpRecord,
)
from agenteval.protocol.utp import canonical_json
from agenteval.proxy.parsers import ResponseCapture, json_body, response_fields

_BAD_ID_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_PEEK_BYTES = 64 * 1024


@dataclass
class _AttemptState:
    attempt_id: str
    model_call_id: str
    attempt: int
    turn_idx: int
    model: str | None
    provider: str | None
    api: str | None
    started_iso: str | None
    sampling_params: dict[str, Any]
    messages: list[dict[str, Any]]
    ended_iso: str | None = None
    stop_reason: str | None = None
    error_kind: str | None = None
    assistant_msg: dict[str, Any] | None = None
    closed: bool = False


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
    return bool(jsonl_files) and all(
        p.name == "session.jsonl" and is_virgo_session_file(p) for p in jsonl_files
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


def default_virgo_run_id(path: Path) -> str:
    """Derive a default UTP run_id from a Virgo file or directory path."""
    name = path.parent.name if path.is_file() else path.name
    return sanitize_trace_id(name, "virgo-run")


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


def _parse_response_body(body_path: Path, api: str | None) -> dict[str, Any]:
    """Extract observed telemetry and error payloads from `responses/<attempt>.body`."""
    if not body_path.is_file():
        return {}
    raw = body_path.read_bytes()
    if not raw.strip():
        return {}
    protocol = "anthropic" if api == "anthropic" else ("responses" if api == "responses" else "chat")
    parsed_json = json_body(raw)
    if isinstance(parsed_json, dict):
        if parsed_json.get("error") is not None:
            return {"raw_error": parsed_json["error"], "response_received": True}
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
    run_id: str,
    trial_id: str,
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

    start_dt = _epoch_to_utc(msg.get("timestamp")) or _to_utc(attempt.started_iso, offset)
    end_dt = _to_utc(attempt.ended_iso, offset)
    duration_ms: float | None = None
    if isinstance(ctx.get("duration"), (int, float)) and ctx["duration"] >= 0:
        duration_ms = float(ctx["duration"]) * 1000.0
        if start_dt is not None:
            end_dt = start_dt + timedelta(seconds=float(ctx["duration"]))
    elif start_dt is not None and end_dt is not None:
        if end_dt < start_dt:
            end_dt = start_dt
        duration_ms = (end_dt - start_dt).total_seconds() * 1000.0

    body_path = session_dir / "responses" / f"{attempt.attempt_id}.{attempt.attempt}.body"
    body_fields = _parse_response_body(body_path, attempt.api)

    response_msg: dict[str, Any] | None = None
    raw_calls: list[dict[str, Any]] = []
    if msg:
        response_msg, raw_calls = _assistant_to_message(msg)
    elif "response_message" in body_fields:
        response_msg = body_fields["response_message"]

    is_error = (
        attempt.stop_reason == "error"
        or attempt.error_kind is not None
        or msg.get("stop_reason") == "error"
        or msg.get("error_kind") is not None
    )
    status = (
        SpanStatus.INCOMPLETE
        if not attempt.closed
        else (SpanStatus.ERROR if is_error else SpanStatus.OK)
    )

    has_http_error = http_info.get("status_code") is not None
    response_received = bool(
        body_fields.get("response_received")
        or has_http_error
        or (attempt.closed and (not is_error or bool(msg.get("content"))))
    )

    payload: dict[str, Any] = {
        "model": attempt.model or msg.get("model"),
        "response_model": body_fields.get("response_model") or msg.get("model"),
        "endpoint": http_info.get("endpoint"),
        "http_status": http_info.get("status_code"),
        "retry_attempt": max(0, attempt.attempt - 1),
        "response_received": response_received,
        "sampling_params": attempt.sampling_params,
        "messages": attempt.messages,
        "response_message": response_msg,
    }
    for token_key in (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_tokens",
        "output_tokens",
        "reasoning_tokens",
    ):
        if token_key in body_fields:
            payload[token_key] = body_fields[token_key]

    if not is_error and "input_tokens" not in payload:
        payload.update(_usage_from_assistant(msg))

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
        "api": attempt.api or msg.get("api"),
    }
    if attempt.stop_reason:
        metadata["stop_reason"] = attempt.stop_reason

    span = SpanRecord(
        run_id=run_id,
        trial_id=trial_id,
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
    run_id: str,
    trial_id: str,
    turn_idx: int,
    parent_span_id: str | None,
    call_id: str | None,
    tool_name: str,
    raw_args: Any,
    msg: dict[str, Any],
    used_ids: set[str],
) -> SpanRecord:
    span_id = _unique_id(call_id or f"tool-{tool_name}", used_ids)
    details = msg.get("details") if isinstance(msg.get("details"), dict) else {}
    raw_dur = details.get("duration")
    duration_ms = float(raw_dur) * 1000.0 if isinstance(raw_dur, (int, float)) and raw_dur >= 0 else None
    end_dt = _epoch_to_utc(msg.get("timestamp"))
    start_dt = (
        end_dt - timedelta(seconds=float(raw_dur))
        if end_dt is not None and duration_ms is not None
        else end_dt
    )
    is_error = bool(msg.get("is_error"))
    payload: dict[str, Any] = {
        "tool_name": tool_name,
        "call_id": call_id,
        "raw_arguments": raw_args,
        "raw_result": _tool_result_value(msg.get("content")),
        "is_error": is_error,
    }
    if is_error:
        payload["error_type"] = _tool_error_type(msg)

    metadata = {"details": details} if details else {}
    return SpanRecord(
        run_id=run_id,
        trial_id=trial_id,
        turn_idx=turn_idx,
        span_id=span_id,
        parent_span_id=parent_span_id,
        span_type=SpanType.TOOL_CALL,
        status=SpanStatus.ERROR if is_error else SpanStatus.OK,
        started_at=start_dt.isoformat() if start_dt else None,
        ended_at=end_dt.isoformat() if end_dt else None,
        duration_ms=duration_ms,
        payload=payload,
        metadata=metadata,
    )


def convert_virgo_session(
    session_path: Path, run_id: str, trial_id: str
) -> list[UtpRecord]:
    """Convert one Virgo `session.jsonl` + `responses/*.body` into UTP v1 records."""
    records, malformed = _read_session_lines(session_path)
    if not records or records[0].get("type") != "session":
        raise ValueError(f"Invalid Virgo session header in {session_path}")

    header = records[0]
    session_dir = session_path.parent
    offset = _infer_tz_offset(records)
    session_id = str(header.get("id") or trial_id)
    cwd = header.get("cwd")

    user_texts: list[str] = []
    all_times: list[datetime] = []
    if dt := _to_utc(header.get("timestamp"), offset):
        all_times.append(dt)

    history: list[dict[str, Any]] = []
    spans: list[SpanRecord] = []
    used_span_ids: set[str] = set()
    active_run_depth = 0
    current_attempt: _AttemptState | None = None
    last_attempt: _AttemptState | None = None
    seen_model_calls: dict[str, int] = {}
    next_turn = 0
    pending_tool_calls: dict[str, tuple[int, str, Any]] = {}
    transcript_tool_args: dict[str, Any] = {}
    last_assistant_text: str | None = None
    last_assistant_error: str | None = None
    last_ended_in_error = False

    def flush_attempt() -> None:
        nonlocal current_attempt, last_assistant_text, last_assistant_error, last_ended_in_error
        if current_attempt is None:
            return
        span, raw_calls = _build_llm_span(
            run_id, trial_id, current_attempt, session_dir, offset, used_span_ids
        )
        spans.append(span)
        msg = current_attempt.assistant_msg or {}
        if span.status == SpanStatus.ERROR:
            last_ended_in_error = True
            last_assistant_error = (
                msg.get("error_message")
                or (
                    span.payload.get("raw_error")
                    if isinstance(span.payload.get("raw_error"), str)
                    else canonical_json(span.payload.get("raw_error"))
                )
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
                    current_attempt.turn_idx,
                    span.span_id,
                    call.get("arguments"),
                )
        current_attempt = None

    for rec in records[1:]:
        if dt := _to_utc(rec.get("timestamp"), offset):
            all_times.append(dt)
        rtype = rec.get("type")
        kind = rec.get("kind")
        data = rec.get("data") if isinstance(rec.get("data"), dict) else {}

        if rtype == "custom":
            if kind == "transcript_run_start":
                active_run_depth += 1
            elif kind == "transcript_run_end":
                flush_attempt()
                active_run_depth = max(0, active_run_depth - 1)
            elif kind == "model_attempt_start":
                flush_attempt()
                call_id = str(data.get("model_call_id") or data.get("attempt_id") or len(spans))
                if call_id in seen_model_calls:
                    turn_idx = seen_model_calls[call_id]
                else:
                    turn_idx = next_turn
                    seen_model_calls[call_id] = turn_idx
                    next_turn += 1
                attempt_id = str(data.get("attempt_id") or f"llm-{len(spans)}")
                current_attempt = _AttemptState(
                    attempt_id=attempt_id,
                    model_call_id=call_id,
                    attempt=int(data.get("attempt") or 1),
                    turn_idx=turn_idx,
                    model=data.get("model"),
                    provider=data.get("provider"),
                    api=data.get("api"),
                    started_iso=rec.get("timestamp"),
                    sampling_params={},
                    messages=list(history),
                )
                last_attempt = current_attempt
            elif kind == "request_header" and current_attempt is not None:
                current_attempt.sampling_params = _sampling_from_header(data)
            elif kind == "model_attempt_end" and current_attempt is not None:
                current_attempt.ended_iso = rec.get("timestamp")
                current_attempt.stop_reason = data.get("stop_reason")
                current_attempt.error_kind = data.get("error_kind")
                current_attempt.closed = True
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
            elif role == "assistant":
                if current_attempt is not None:
                    current_attempt.assistant_msg = msg
                    flush_attempt()
            elif role == "toolResult":
                flush_attempt()
                cid = msg.get("tool_call_id")
                tool_name = str(msg.get("tool_name") or "tool")
                turn_idx, parent_span_id, call_args = pending_tool_calls.pop(
                    cid, (last_attempt.turn_idx if last_attempt else 0, None, None)
                )
                raw_args = (
                    call_args
                    if call_args is not None
                    else transcript_tool_args.get(cid)
                )
                tool_span = _build_tool_span(
                    run_id,
                    trial_id,
                    turn_idx,
                    parent_span_id,
                    cid,
                    tool_name,
                    raw_args,
                    msg,
                    used_span_ids,
                )
                spans.append(tool_span)
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": cid,
                        "content": _tool_result_value(msg.get("content")),
                    }
                )

    has_unclosed_attempt = current_attempt is not None and not current_attempt.closed
    flush_attempt()

    start_dt = min(all_times) if all_times else None
    end_dt = max(all_times) if all_times else None
    duration_ms = (
        (end_dt - start_dt).total_seconds() * 1000.0
        if start_dt is not None and end_dt is not None and end_dt >= start_dt
        else None
    )

    first_prompt = " ".join(user_texts[0].split()).replace("/", " ") if user_texts else ""
    task_id = f"{session_id} · {first_prompt[:48]}" if first_prompt else session_id
    partial = malformed or active_run_depth > 0 or has_unclosed_attempt or bool(pending_tool_calls)
    outcome = Outcome.ERROR if last_ended_in_error else Outcome.UNSCORED

    start_record = TrialStartRecord(
        run_id=run_id,
        trial_id=trial_id,
        task_id=task_id,
        started_at=start_dt.isoformat() if start_dt else None,
        input_payload={
            "prompt": user_texts[0] if user_texts else None,
            "user_messages": user_texts,
            "cwd": cwd,
            "session_id": session_id,
        },
        metadata={"source_format": "virgo_session", "session_id": session_id},
    )
    end_record = TrialEndRecord(
        run_id=run_id,
        trial_id=trial_id,
        ended_at=end_dt.isoformat() if end_dt else None,
        duration_ms=duration_ms,
        outcome=outcome,
        partial=partial,
        final_output=None if last_ended_in_error else last_assistant_text,
        error_summary=last_assistant_error if last_ended_in_error else None,
        metadata={"source_format": "virgo_session", "session_id": session_id},
    )
    return [start_record, *spans, end_record]


def _read_workspace_meta(path: Path) -> dict[str, Any]:
    meta_file = (path.parent if path.is_file() else path) / ".workspace.json"
    if not meta_file.is_file():
        return {}
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_virgo_as_utp_dir(
    source: Path,
    dest_dir: Path,
    *,
    run_id: str | None = None,
    source_label: str | None = None,
) -> tuple[str, list[Path]]:
    """Convert Virgo session(s) under `source` into per-trial UTP JSONL files in `dest_dir`."""
    sessions = discover_virgo_sessions(source)
    resolved_run = run_id or default_virgo_run_id(source)
    ws_meta = _read_workspace_meta(source)
    created_dt = _epoch_to_utc(ws_meta.get("created_at"))
    meta_record = RunMetaRecord(
        run_id=resolved_run,
        created_at=created_dt.isoformat() if created_dt else None,
        sut_name="virgo",
        metadata={
            k: v
            for k, v in {
                "source_format": "virgo_session",
                "cwd": ws_meta.get("cwd"),
                "source_path": source_label if source_label is not None else str(source.resolve()),
            }.items()
            if v is not None
        },
    )

    dest_dir.mkdir(parents=True, exist_ok=True)
    used_trials: set[str] = set()
    written: list[Path] = []
    for idx, session_path in enumerate(sessions):
        trial_id = _unique_id(session_path.parent.name, used_trials)
        records = convert_virgo_session(session_path, resolved_run, trial_id)
        out_path = dest_dir / f"{trial_id}.jsonl"
        with out_path.open("w", encoding="utf-8") as stream:
            if idx == 0:
                stream.write(meta_record.model_dump_json() + "\n")
            for record in records:
                stream.write(record.model_dump_json() + "\n")
        written.append(out_path)
    return resolved_run, written
