"""Shape the trace reader and paired-turn views without rehydrating whole spans."""

import hashlib
import json
from collections import defaultdict
from contextlib import nullcontext
from datetime import UTC, datetime

from agenteval.analytics._payload import field_page, json_blob, payload_fields, present
from agenteval.analytics.inspector import REFS, preceding_llm, project_fields, prompt_diff
from agenteval.analytics.stats import cache_hit_rate
from agenteval.analytics.triage import trial_card

from ._records import annotation_rows, grade_rows, judge_references, trial_record

_HEADER = """uri,span_id,parent_span_id,turn_idx,seq_idx,span_type,status,started_at,ended_at,
    duration_ms,ttft_ms,model,response_model,tool_name,http_status,retry_attempt,is_error,error_type,
    error_signature,input_tokens,cached_input_tokens,cache_write_tokens,output_tokens,
    reasoning_tokens,provider_cost_usd,system_prompt_ref,tools_schema_ref"""


def generation_ms(row):
    duration, ttft = row["duration_ms"], row["ttft_ms"]
    if ttft is not None and duration is not None and duration >= ttft:
        return duration - ttft
    return None


def _timestamp(value):
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def turns_for(store, trial, grades, notes):
    refs = judge_references(grades)
    pins = defaultdict(list)
    for note in notes:
        pins[note["span_uri"]].append(note)
    rows = list(
        store.db.execute(
            f"SELECT {_HEADER} FROM spans WHERE run_id=? AND trial_id=? ORDER BY turn_idx,seq_idx",
            (trial["run_id"], trial["trial_id"]),
        )
    )
    origin_iso = trial["started_at"]
    origin = _timestamp(origin_iso)
    if origin is None:
        observed = [(dt, r["started_at"]) for r in rows if (dt := _timestamp(r["started_at"]))]
        origin, origin_iso = min(observed, default=(None, None))

    turns = defaultdict(list)
    end_ms = 0.0
    previous_ref = None
    seen_llm = False
    for row in rows:
        span = dict(row)
        start = _timestamp(span["started_at"])
        span["rel_start_ms"] = (
            (start - origin).total_seconds() * 1000 if start and origin else end_ms
        )
        end_ms = max(end_ms, span["rel_start_ms"] + (span["duration_ms"] or 0))
        span["generation_ms"] = generation_ms(span)
        if span["is_error"] is not None:
            span["is_error"] = bool(span["is_error"])
        span["prompt_changed"] = False
        if span["span_type"] == "llm_call":
            span["prompt_changed"] = seen_llm and span["system_prompt_ref"] != previous_ref
            previous_ref, seen_llm = span["system_prompt_ref"], True
        uri = span["uri"]
        span["judge_evidence_refs"] = refs[uri]
        span["annotation_ids"] = [n["annotation_id"] for n in pins[uri]]
        span["annotation_tags"] = sorted({t for n in pins[uri] for t in n["tags"]})
        turns[span["turn_idx"]].append(span)
    return turns, dict(
        origin_iso=origin_iso, total_duration_ms=max(end_ms, trial["duration_ms"] or 0)
    )


def waterfall(store, trial):
    run, tid = trial["run_id"], trial["trial_id"]
    grades = grade_rows(store, run, tid)
    notes = annotation_rows(store, run_id=run, trial_id=tid)
    turns, timeline = turns_for(store, trial, grades, notes)
    card = trial_card(store, trial)
    trial["triage"] = {
        k: getattr(card, k) for k in ("spin_loops", "context_jumps", "slowest_llm", "slowest_tool")
    }
    return dict(
        trial=trial,
        timeline=timeline,
        turns=[dict(turn_idx=i, spans=s) for i, s in turns.items()],
        grades=grades,
        annotations=notes,
    )


_ACTION_FIELDS = {
    "llm_call": ("messages", "response_message", "sampling_params"),
    "tool_call": ("raw_arguments", "raw_result"),
    "retrieval": ("query", "source_id", "documents"),
    "subagent": ("agent_name", "task_summary", "result_summary"),
    "guardrail": ("guardrail_name", "triggered", "direction", "action", "reason"),
    "user_sim": (
        "persona_id",
        "utterance",
        "goal_progress",
        "should_terminate",
        "termination_reason",
    ),
}


def _action_content(store, trial):
    """Compare observed action content, using existing content addresses for offloaded fields."""
    turns = defaultdict(list)
    if trial is None:
        return turns
    for row in store.db.execute(
        """SELECT turn_idx,span_type,payload_json,payload_blob_ref FROM spans
           WHERE run_id=? AND trial_id=? ORDER BY turn_idx,seq_idx""",
        (trial["run_id"], trial["trial_id"]),
    ):
        action = {}
        with payload_fields(store, row) as fields:
            for key in _ACTION_FIELDS[row["span_type"]]:
                ref = fields.get(REFS.get(key))
                if present(ref):
                    action[key] = ref.load()
                elif present(node := fields.get(key)):
                    digest = hashlib.sha256()
                    for chunk in node.chunks():
                        digest.update(chunk.encode())
                    action[key] = "sha256:" + digest.hexdigest()
        turns[row["turn_idx"]].append(action)
    return turns


def aligned_task(store, base_run_id, cand_run_id, task_id):
    sides = []
    for run in (base_run_id, cand_run_id):
        trials = store.list_trials(run, task_id=task_id, limit=2)
        if len(trials) > 1:
            raise ValueError(f"Task {task_id!r} has multiple trials in {run!r}")
        if trials:
            trial = trial_record(trials[0])
            tid = trial["trial_id"]
            turns, _ = turns_for(
                store,
                trial,
                grade_rows(store, run, tid),
                annotation_rows(store, run_id=run, trial_id=tid),
            )
            sides.append((trial, turns))
        else:
            sides.append((None, {}))
    (base, left), (cand, right) = sides
    if not base and not cand:
        raise KeyError(task_id)

    base_content, cand_content = _action_content(store, base), _action_content(store, cand)
    aligned = []
    first = None
    for idx in sorted(left.keys() | right.keys()):
        a, b = left.get(idx, []), right.get(idx, [])
        reasons = set()
        if len(a) != len(b):
            reasons.add("span_count")
        for left_span, right_span, old, new in zip(
            a, b, base_content[idx], cand_content[idx], strict=False
        ):
            reasons.update(
                key
                for key in (
                    "span_type",
                    "tool_name",
                    "status",
                    "is_error",
                    "error_signature",
                    "model",
                    "response_model",
                    "system_prompt_ref",
                    "tools_schema_ref",
                    "http_status",
                    "retry_attempt",
                )
                if left_span[key] != right_span[key]
            )
            reasons.update(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))
        if reasons and first is None:
            first = idx
        aligned.append(
            dict(
                turn_idx=idx,
                diverged=bool(reasons),
                divergence_reasons=sorted(reasons),
                base_spans=a,
                cand_spans=b,
            )
        )
    deltas = {}
    for key in ("duration_ms", "total_tokens", "tool_error_count", "cache_hit_rate"):
        deltas[key] = (
            cand[key] - base[key]
            if base and cand and base[key] is not None and cand[key] is not None
            else None
        )
    return dict(
        base_trial=base,
        cand_trial=cand,
        digest_match=bool(base and cand and base["task_digest"] == cand["task_digest"]),
        first_divergence_turn=first,
        metric_deltas=deltas,
        aligned_turns=aligned,
    )


def page_dict(page, ref, offset, limit, *, parse=False):
    more = bool(page and page.truncated)
    result = dict(
        text=page.text if page else None,
        ref=ref,
        total_chars=page.total_chars if page else 0,
        offset=offset,
        limit=limit,
        truncated=more,
        next_offset=offset + limit if more else None,
    )
    if parse:
        result["parsed"] = None
        if page and not more and offset == 0:
            try:
                result["parsed"] = json.loads(page.text)
            except ValueError:
                pass  # Plain text tool inputs and results are valid UTP values.
    return result


def _ref(fields, key):
    node = fields.get(REFS[key])
    return node.load() if present(node) else None


def _field(store, fields, key, offset, limit):
    ref = _ref(fields, key)
    page = field_page(store, fields, key, REFS[key], offset, limit)
    return page_dict(page, ref, offset, limit, parse=True)


def _bounded_value(node, offset, limit):
    if not present(node):
        return None
    if node.end - node.start <= limit:
        return node.load()
    page = node.page(offset, limit)
    if offset == 0 and not page.truncated:
        return node.load()
    return page.text


def _message(node, limit, *, response=False):
    fields = dict(node.children()) if present(node) else {}
    keys = ("role", "content", "reasoning_content" if response else "thinking", "tool_calls")
    result = {}
    if not response:
        keys += ("tool_call_id",)
    for key in keys:
        value = fields.get(key)
        if key in {"thinking", "reasoning_content"} and not present(value):
            value = fields.get("thinking" if response else "reasoning_content")
        result[key] = _bounded_value(value, 0, limit)
    return result


def _messages(store, fields, limit):
    ref = _ref(fields, "messages")
    items, count, remaining = [], 0, limit
    truncated = False
    with json_blob(store.blobs, ref) if ref else nullcontext(fields.get("messages")) as root:
        if present(root):
            for _, msg in root.children():
                count += 1
                if remaining > 0:
                    items.append(_message(msg, remaining))
                    remaining -= msg.end - msg.start
                if remaining < 0 or len(items) < count:
                    truncated = True
    response_ref = _ref(fields, "response_message")
    with (
        json_blob(store.blobs, response_ref)
        if response_ref
        else nullcontext(fields.get("response_message"))
    ) as root:
        response = _message(root, limit, response=True)
    response["raw_blob_ref"] = response_ref
    return dict(items=items, total_count=count, truncated=truncated, raw_blob_ref=ref), response


def span_detail(store, row, offset, limit):
    kind = row["span_type"]
    meta = {
        k: row[k]
        for k in (
            "uri",
            "run_id",
            "trial_id",
            "span_id",
            "parent_span_id",
            "span_type",
            "turn_idx",
            "seq_idx",
            "started_at",
            "ended_at",
            "duration_ms",
            "ttft_ms",
            "status",
            "is_error",
            "error_type",
            "error_signature",
        )
    }
    if meta["is_error"] is not None:
        meta["is_error"] = bool(meta["is_error"])
    meta["generation_ms"] = generation_ms(row)
    source = row if kind == "llm_call" else preceding_llm(store, row)
    ref = source["system_prompt_ref"] if source else None
    page = store.blobs.get_slice(ref, offset=offset, limit=limit) if ref else None
    prompt = page_dict(page, ref, offset, limit)
    prompt.update(
        inherited_from_uri=source["uri"] if source and kind != "llm_call" else None,
        diff=prompt_diff(store, source, offset, limit) if source else None,
    )
    with payload_fields(store, row) as fields:
        schema = _field(store, fields, "tools_schema", offset, limit)
        messages, response = _messages(store, fields, limit)
        tool_io = dict(
            tool_name=row["tool_name"],
            call_id=row["call_id"],
            is_error=meta["is_error"],
            error_type=row["error_type"],
            error_traceback=_bounded_value(fields.get("error_traceback"), offset, limit),
        )
        for key in ("raw_arguments", "raw_result"):
            tool_io[key] = _field(store, fields, key, offset, limit)
        network = {
            k: row[k]
            for k in (
                "endpoint",
                "model",
                "response_model",
                "http_status",
                "ttft_ms",
                "duration_ms",
                "retry_attempt",
                "input_tokens",
                "cached_input_tokens",
                "cache_write_tokens",
                "output_tokens",
                "reasoning_tokens",
                "provider_cost_usd",
            )
        }
        network["response_received"] = (
            bool(row["response_received"]) if row["response_received"] is not None else None
        )
        for key in ("raw_error", "request_headers", "sampling_params"):
            network[key] = _bounded_value(fields.get(key), offset, limit)
        extra = {}
        if kind == "retrieval":
            extra = project_fields(
                store, fields, ("query", "source_id", "is_error", "raw_error"), offset, limit
            )
            extra.update(project_fields(store, fields, ("documents",), offset, limit, budget=limit))
        elif kind not in ("llm_call", "tool_call"):
            extra = project_fields(store, fields, fields, offset, limit, budget=limit)
    network.update(
        generation_ms=meta["generation_ms"],
        cache_hit_rate=cache_hit_rate(row["cached_input_tokens"], row["input_tokens"]),
    )
    grades = grade_rows(store, row["run_id"], row["trial_id"])
    return dict(
        meta=meta,
        system_prompt=prompt,
        tools_schema=schema,
        messages=messages,
        response_message=response,
        tool_io=tool_io,
        network_usage=network,
        extra=extra,
        annotations=annotation_rows(store, span_uri=row["uri"]),
        judge_references=judge_references(grades)[row["uri"]],
    )
