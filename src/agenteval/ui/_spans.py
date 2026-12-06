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
_PREVIEW_LIMIT = 280
_ERROR_PREVIEW_LIMIT = 240
_MAX_TOOL_CALL_NAMES = 16


def generation_ms(row):
    duration, ttft = row["duration_ms"], row["ttft_ms"]
    if ttft is not None and duration is not None and duration >= ttft:
        return duration - ttft
    return None


def _tps(output_tokens, duration_ms):
    if output_tokens is None or duration_ms is None or duration_ms <= 0:
        return None
    return output_tokens / (duration_ms / 1000.0)


def _timestamp(value):
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _clip(text, limit=_PREVIEW_LIMIT):
    if not isinstance(text, str):
        return None, False
    stripped = text.strip()
    if not stripped:
        return None, False
    if len(stripped) > limit:
        return stripped[:limit], True
    return stripped, False


def _text_preview(value, limit=_PREVIEW_LIMIT):
    if value is None:
        return None, False
    if isinstance(value, str):
        return _clip(value, limit)
    if isinstance(value, list):
        parts = [
            item["text"]
            for item in value
            if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip()
        ]
        if parts:
            return _clip("\n".join(parts), limit)
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        encoded = str(value)
    return _clip(encoded, limit)


def _tool_call_args_str(value, limit=_PREVIEW_LIMIT):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()[: limit + 32]
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        encoded = str(value)
    return encoded.strip()[: limit + 32]


def _tool_calls_summary(calls, limit=_PREVIEW_LIMIT):
    if not isinstance(calls, list) or not calls:
        return [], None
    names = []
    parts = []
    total_len = 0
    for item in calls[:_MAX_TOOL_CALL_NAMES]:
        if isinstance(item, dict):
            fn = item.get("function")
            fn_dict = fn if isinstance(fn, dict) else None
            raw_name = (fn_dict.get("name") if fn_dict else None) or item.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
            if name:
                names.append(name)
            if total_len < limit + 32:
                if name:
                    raw_args = fn_dict.get("arguments") if fn_dict else None
                    if raw_args is None:
                        raw_args = item.get("arguments")
                    if raw_args is None:
                        raw_args = item.get("input")
                    args_str = _tool_call_args_str(raw_args, limit)
                    part = f"{name}({args_str})"
                else:
                    part = _tool_call_args_str(item, limit)
                if part:
                    parts.append(part)
                    total_len += len(part) + 2
        elif total_len < limit + 32:
            part = _tool_call_args_str(item, limit)
            if part:
                parts.append(part)
                total_len += len(part) + 2
    preview, _ = _clip("; ".join(parts), limit) if parts else (None, False)
    return names, preview


def _tool_calls_summary_from_node(node, limit=_PREVIEW_LIMIT):
    if not present(node):
        return [], None
    if node.data[node.start] != 91:  # not a JSON array
        val = _bounded_value(node, 0, limit + 32)
        preview, _ = _text_preview(val, limit)
        return [], preview
    names = []
    parts = []
    total_len = 0
    for idx, item in node.children():
        if idx >= _MAX_TOOL_CALL_NAMES:
            break
        if not present(item):
            continue
        if item.data[item.start] == 123:  # '{'
            fields = dict(item.children())
            fn_node = fields.get("function")
            fn_fields = (
                dict(fn_node.children())
                if present(fn_node) and fn_node.data[fn_node.start] == 123
                else None
            )
            name_node = fn_fields.get("name") if fn_fields else None
            if not present(name_node):
                name_node = fields.get("name")
            name = None
            if present(name_node) and name_node.data[name_node.start] == 34:
                raw_name = name_node.page(0, 128).text.strip()
                if raw_name:
                    name = raw_name
                    names.append(name)
            if total_len < limit + 32:
                if name:
                    args_node = fn_fields.get("arguments") if fn_fields else None
                    if not present(args_node):
                        args_node = fields.get("arguments")
                    if not present(args_node):
                        args_node = fields.get("input")
                    args_str = (
                        args_node.page(0, limit + 32).text.strip() if present(args_node) else ""
                    )
                    part = f"{name}({args_str})"
                else:
                    part = item.page(0, limit + 32).text.strip()
                if part:
                    parts.append(part)
                    total_len += len(part) + 2
        elif total_len < limit + 32:
            part = item.page(0, limit + 32).text.strip()
            if part:
                parts.append(part)
                total_len += len(part) + 2
    preview, _ = _clip("; ".join(parts), limit) if parts else (None, False)
    return names, preview


def _empty_preview():
    return dict(
        input=None,
        output=None,
        reasoning=None,
        text=None,
        error=None,
        tool_calls=[],
        tool_calls_preview=None,
        input_messages=[],
        has_more_text=False,
    )


def _load_blob_previews(store, refs):
    shas = sorted({ref.removeprefix("sha256:") for ref in refs if isinstance(ref, str) and ref})
    if not shas:
        return {}
    result = {}
    for start in range(0, len(shas), 500):
        chunk = shas[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for sha, preview in store.db.execute(
            f"SELECT sha256, preview_text FROM blobs WHERE sha256 IN ({placeholders})",
            chunk,
        ):
            result[sha] = preview
    return result


def _blob_preview(blob_previews, ref, limit=_PREVIEW_LIMIT):
    if not isinstance(ref, str) or not ref:
        return None, False
    raw = blob_previews.get(ref.removeprefix("sha256:"))
    if raw is None:
        return None, False
    text, clipped = _clip(raw, limit)
    return text, clipped or len(raw) >= 512


def _response_preview_from_dict(resp):
    if not isinstance(resp, dict):
        return None, None, [], None, False
    reasoning, _ = _text_preview(resp.get("reasoning_content") or resp.get("thinking"))
    text, more = _text_preview(resp.get("content"))
    tool_calls, tc_preview = _tool_calls_summary(resp.get("tool_calls"))
    return reasoning, text, tool_calls, tc_preview, more


def _node_text_preview(node, limit=_PREVIEW_LIMIT):
    if not present(node):
        return None, False
    if node.data[node.start] == 34:
        page = node.page(0, limit + 32)
        text, clipped = _clip(page.text, limit)
        return text, clipped or page.truncated
    val = _bounded_value(node, 0, limit + 32)
    return _text_preview(val, limit)


def _response_preview_from_node(node):
    if not present(node):
        return None, None, [], None, False
    fields = dict(node.children())
    r_node = fields.get("reasoning_content")
    if not present(r_node):
        r_node = fields.get("thinking")
    c_node = fields.get("content")
    tc_node = fields.get("tool_calls")
    reasoning, _ = _node_text_preview(r_node)
    text, more = _node_text_preview(c_node)
    tool_calls, tc_preview = _tool_calls_summary_from_node(tc_node)
    return reasoning, text, tool_calls, tc_preview, more


def _user_messages_from_node(root):
    users = []
    if not present(root):
        return users
    for _, msg in root.children():
        mf = dict(msg.children())
        role = mf.get("role")
        if present(role) and role.load() == "user":
            content = _bounded_value(mf.get("content"), 0, _PREVIEW_LIMIT + 32)
            text, _ = _text_preview(content)
            users.append(text or "")
    return users


def _locate_user_transitions(store, rows, parsed_inline):
    """Find where new user messages enter across llm_call spans in O(K log N) bounded reads."""
    llm_indices = [i for i, r in enumerate(rows) if r["span_type"] == "llm_call"]
    if not llm_indices:
        return {}

    blob_cache = {}
    row_cache = {}

    def users_at(idx):
        if idx in row_cache:
            return row_cache[idx]
        row = rows[idx]
        parsed = parsed_inline[idx]
        users = []
        if parsed is not None:
            ref = parsed.get("messages_blob_ref")
            if isinstance(ref, str) and ref:
                if ref not in blob_cache:
                    try:
                        with json_blob(store.blobs, ref) as root:
                            blob_cache[ref] = _user_messages_from_node(root)
                    except FileNotFoundError:
                        blob_cache[ref] = []
                users = blob_cache[ref]
            elif isinstance(parsed.get("messages"), list):
                for m in parsed["messages"]:
                    if isinstance(m, dict) and m.get("role") == "user":
                        text, _ = _text_preview(m.get("content"))
                        users.append(text or "")
        else:
            try:
                with payload_fields(store, row) as fields:
                    ref = _ref(fields, "messages")
                    if ref:
                        if ref not in blob_cache:
                            with json_blob(store.blobs, ref) as root:
                                blob_cache[ref] = _user_messages_from_node(root)
                        users = blob_cache[ref]
                    else:
                        users = _user_messages_from_node(fields.get("messages"))
            except FileNotFoundError:
                users = []
        row_cache[idx] = users
        return users

    transitions = {}
    u_first = users_at(llm_indices[0])
    first_non_empty = [u for u in u_first if u]
    if first_non_empty:
        transitions[llm_indices[0]] = first_non_empty
    if len(llm_indices) == 1:
        return transitions

    u_last = users_at(llm_indices[-1])

    def locate(lo_pos, hi_pos, u_lo, u_hi):
        if u_lo == u_hi or hi_pos <= lo_pos:
            return
        if hi_pos == lo_pos + 1:
            if len(u_hi) > len(u_lo) and u_hi[: len(u_lo)] == u_lo:
                added = [u for u in u_hi[len(u_lo) :] if u]
            elif u_hi and u_hi[-1] and (not u_lo or u_hi[-1] != u_lo[-1]):
                added = [u_hi[-1]]
            else:
                added = []
            if added:
                transitions[llm_indices[hi_pos]] = added
            return
        mid = (lo_pos + hi_pos) // 2
        u_mid = users_at(llm_indices[mid])
        locate(lo_pos, mid, u_lo, u_mid)
        locate(mid, hi_pos, u_mid, u_hi)

    locate(0, len(llm_indices) - 1, u_first, u_last)
    return transitions


def _attach_previews(store, rows, spans):
    parsed_inline = []
    needed_refs = []
    for row in rows:
        if row["payload_blob_ref"]:
            parsed_inline.append(None)
            continue
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            payload = {}
        parsed_inline.append(payload)
        kind = row["span_type"]
        if kind == "tool_call":
            for key in ("raw_arguments_blob_ref", "raw_result_blob_ref"):
                if ref := payload.get(key):
                    needed_refs.append(ref)
        elif kind == "retrieval":
            docs = payload.get("documents")
            if isinstance(docs, list) and docs and isinstance(docs[0], dict):
                if ref := docs[0].get("text_blob_ref"):
                    needed_refs.append(ref)

    blob_previews = _load_blob_previews(store, needed_refs)
    transitions = _locate_user_transitions(store, rows, parsed_inline)

    for idx, (row, span, payload) in enumerate(zip(rows, spans, parsed_inline, strict=True)):
        preview = _empty_preview()
        kind = row["span_type"]
        is_err = bool(span["is_error"]) or span["status"] in ("error", "timeout")

        if kind == "llm_call":
            preview["input_messages"] = transitions.get(idx, [])
            if payload is not None:
                resp = payload.get("response_message")
                if isinstance(resp, dict):
                    r, t, tc, tc_preview, more = _response_preview_from_dict(resp)
                elif ref := payload.get("response_blob_ref"):
                    try:
                        with json_blob(store.blobs, ref) as root:
                            r, t, tc, tc_preview, more = _response_preview_from_node(root)
                    except FileNotFoundError:
                        r, t, tc, tc_preview, more = None, None, [], None, False
                else:
                    r, t, tc, tc_preview, more = None, None, [], None, False
                err_val = payload.get("raw_error") if is_err or payload.get("raw_error") else None
                err_text, _ = _text_preview(err_val, _ERROR_PREVIEW_LIMIT)
            else:
                try:
                    with payload_fields(store, row) as fields:
                        ref = _ref(fields, "response_message")
                        if ref:
                            with json_blob(store.blobs, ref) as root:
                                r, t, tc, tc_preview, more = _response_preview_from_node(root)
                        else:
                            r, t, tc, tc_preview, more = _response_preview_from_node(
                                fields.get("response_message")
                            )
                        err_val = _bounded_value(fields.get("raw_error"), 0, _ERROR_PREVIEW_LIMIT)
                        err_text, _ = _text_preview(err_val, _ERROR_PREVIEW_LIMIT)
                except FileNotFoundError:
                    r, t, tc, tc_preview, more, err_text = None, None, [], None, False, None
            preview["reasoning"] = r
            preview["text"] = t
            preview["tool_calls"] = tc
            preview["tool_calls_preview"] = tc_preview
            preview["has_more_text"] = more
            preview["error"] = err_text

        elif kind == "tool_call":
            if payload is not None:
                if ref := payload.get("raw_arguments_blob_ref"):
                    inp, _ = _blob_preview(blob_previews, ref)
                else:
                    inp, _ = _text_preview(payload.get("raw_arguments"))
                if ref := payload.get("raw_result_blob_ref"):
                    out, _ = _blob_preview(blob_previews, ref)
                else:
                    out, _ = _text_preview(payload.get("raw_result"))
                err_src = payload.get("error_traceback") or payload.get("error_type")
                err_text, _ = (
                    _text_preview(err_src, _ERROR_PREVIEW_LIMIT) if is_err else (None, False)
                )
            else:
                try:
                    with payload_fields(store, row) as fields:
                        arg_page = field_page(
                            store, fields, "raw_arguments", REFS["raw_arguments"], 0, _PREVIEW_LIMIT
                        )
                        res_page = field_page(
                            store, fields, "raw_result", REFS["raw_result"], 0, _PREVIEW_LIMIT
                        )
                        inp, _ = _clip(arg_page.text) if arg_page else (None, False)
                        out, _ = _clip(res_page.text) if res_page else (None, False)
                        err_val = (
                            _bounded_value(fields.get("error_traceback"), 0, _ERROR_PREVIEW_LIMIT)
                            or row["error_type"]
                        )
                        err_text, _ = (
                            _text_preview(err_val, _ERROR_PREVIEW_LIMIT)
                            if is_err
                            else (None, False)
                        )
                except FileNotFoundError:
                    inp, out, err_text = None, None, None
            preview["input"] = inp
            preview["output"] = out
            preview["error"] = err_text

        elif kind == "retrieval":
            if payload is not None:
                source_id = payload.get("source_id")
                query = payload.get("query")
                q_str = f"{source_id}: {query}" if source_id and query else (query or source_id)
                preview["input"], _ = _text_preview(q_str)
                docs = payload.get("documents") if isinstance(payload.get("documents"), list) else []
                if docs:
                    first_doc = docs[0] if isinstance(docs[0], dict) else {}
                    if ref := first_doc.get("text_blob_ref"):
                        doc_snippet, _ = _blob_preview(blob_previews, ref, 180)
                    else:
                        doc_snippet, _ = _text_preview(first_doc.get("text"), 180)
                    head = f"{len(docs)} docs"
                    preview["output"], _ = _clip(f"{head} · {doc_snippet}" if doc_snippet else head)
                if is_err or payload.get("raw_error"):
                    preview["error"], _ = _text_preview(
                        payload.get("raw_error"), _ERROR_PREVIEW_LIMIT
                    )
            else:
                try:
                    with payload_fields(store, row) as fields:
                        q_val = _bounded_value(fields.get("query"), 0, _PREVIEW_LIMIT)
                        preview["input"], _ = _text_preview(q_val)
                        err_val = _bounded_value(fields.get("raw_error"), 0, _ERROR_PREVIEW_LIMIT)
                        preview["error"], _ = _text_preview(err_val, _ERROR_PREVIEW_LIMIT)
                except FileNotFoundError:
                    pass

        elif kind == "subagent":
            if payload is not None:
                name = payload.get("agent_name")
                task = payload.get("task_summary")
                inp_str = f"{name}: {task}" if name and task else (task or name)
                preview["input"], _ = _text_preview(inp_str)
                preview["output"], _ = _text_preview(payload.get("result_summary"))
                if is_err or payload.get("raw_error"):
                    preview["error"], _ = _text_preview(
                        payload.get("raw_error"), _ERROR_PREVIEW_LIMIT
                    )
            else:
                try:
                    with payload_fields(store, row) as fields:
                        preview["input"], _ = _text_preview(
                            _bounded_value(fields.get("task_summary"), 0, _PREVIEW_LIMIT)
                            or _bounded_value(fields.get("agent_name"), 0, _PREVIEW_LIMIT)
                        )
                        preview["output"], _ = _text_preview(
                            _bounded_value(fields.get("result_summary"), 0, _PREVIEW_LIMIT)
                        )
                except FileNotFoundError:
                    pass

        elif kind == "user_sim":
            if payload is not None:
                preview["text"], preview["has_more_text"] = _text_preview(payload.get("utterance"))
                out_parts = [
                    str(v)
                    for v in (payload.get("goal_progress"), payload.get("termination_reason"))
                    if v
                ]
                if out_parts:
                    preview["output"], _ = _clip(" · ".join(out_parts))
            else:
                try:
                    with payload_fields(store, row) as fields:
                        preview["text"], preview["has_more_text"] = _node_text_preview(
                            fields.get("utterance")
                        )
                except FileNotFoundError:
                    pass

        elif kind == "guardrail":
            if payload is not None:
                gname = payload.get("guardrail_name") or ""
                direction = payload.get("direction") or ""
                action = payload.get("action") or ""
                triggered = payload.get("triggered")
                parts = [p for p in (gname, direction, action) if p]
                if triggered:
                    parts.append("triggered")
                preview["input"], _ = _clip(" · ".join(parts))
                preview["output"], _ = _text_preview(payload.get("reason"))

        span["preview"] = preview


def turns_for(store, trial, grades, notes, *, include_previews=False):
    refs = judge_references(grades)
    pins = defaultdict(list)
    for note in notes:
        pins[note["span_uri"]].append(note)
    cols = f"{_HEADER},payload_json,payload_blob_ref" if include_previews else _HEADER
    rows = list(
        store.db.execute(
            f"SELECT {cols} FROM spans WHERE run_id=? AND trial_id=? ORDER BY turn_idx,seq_idx",
            (trial["run_id"], trial["trial_id"]),
        )
    )
    origin_iso = trial["started_at"]
    origin = _timestamp(origin_iso)
    if origin is None:
        observed = [(dt, r["started_at"]) for r in rows if (dt := _timestamp(r["started_at"]))]
        origin, origin_iso = min(observed, default=(None, None))

    turns = defaultdict(list)
    ordered_spans = []
    end_ms = 0.0
    previous_ref = None
    seen_llm = False
    for row in rows:
        span = dict(row)
        span.pop("payload_json", None)
        span.pop("payload_blob_ref", None)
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
        ordered_spans.append(span)
        turns[span["turn_idx"]].append(span)
    if include_previews and rows:
        _attach_previews(store, rows, ordered_spans)
    return turns, dict(
        origin_iso=origin_iso, total_duration_ms=max(end_ms, trial["duration_ms"] or 0)
    )


def _initial_system_prompt(store, turns):
    first_llm_uri = None
    found_uri = None
    found_ref = None
    for turn_spans in turns.values():
        for span in turn_spans:
            if span["span_type"] != "llm_call":
                continue
            if first_llm_uri is None:
                first_llm_uri = span["uri"]
            if span["system_prompt_ref"]:
                found_uri = span["uri"]
                found_ref = span["system_prompt_ref"]
                break
        if found_ref:
            break
    preview = None
    has_more = False
    if found_ref:
        blob_previews = _load_blob_previews(store, [found_ref])
        preview, has_more = _blob_preview(blob_previews, found_ref)
    return dict(
        ref=found_ref,
        span_uri=found_uri or first_llm_uri,
        preview=preview,
        has_more=has_more,
    )


def waterfall(store, trial):
    run, tid = trial["run_id"], trial["trial_id"]
    grades = grade_rows(store, run, tid)
    notes = annotation_rows(store, run_id=run, trial_id=tid)
    turns, timeline = turns_for(store, trial, grades, notes, include_previews=True)
    card = trial_card(store, trial)
    trial["triage"] = {
        k: getattr(card, k) for k in ("spin_loops", "context_jumps", "slowest_llm", "slowest_tool")
    }
    return dict(
        trial=trial,
        timeline=timeline,
        initial_system_prompt=_initial_system_prompt(store, turns),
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


def _parent_span(store, row):
    parent_id = row["parent_span_id"]
    if not parent_id:
        return None
    return store.db.execute(
        """SELECT * FROM spans WHERE run_id=? AND trial_id=? AND span_id=?
           ORDER BY turn_idx, seq_idx LIMIT 1""",
        (row["run_id"], row["trial_id"], parent_id),
    ).fetchone()


def _tool_owner_llm(store, row, parent_row=None):
    if parent_row is not None and parent_row["span_type"] == "llm_call":
        return parent_row
    return preceding_llm(store, row)


def _match_tool_in_root(root, tool_name, limit):
    if not present(root) or not tool_name:
        return None
    if root.data[root.start] == 123:  # '{'
        fields = dict(root.children())
        root = fields.get("tools", root)
    if not present(root) or root.data[root.start] != 91:  # '['
        return None
    for _, item in root.children():
        if not present(item) or item.data[item.start] != 123:
            continue
        fields = dict(item.children())
        fn_node = fields.get("function")
        source_fields = (
            dict(fn_node.children())
            if present(fn_node) and fn_node.data[fn_node.start] == 123
            else fields
        )
        name_node = source_fields.get("name")
        if not present(name_node) or name_node.data[name_node.start] != 34:
            continue
        name_page = name_node.page(0, 512)
        if name_page.truncated or name_page.text != tool_name:
            continue
        desc_node = source_fields.get("description")
        if not present(desc_node):
            desc_node = fields.get("description")
        desc_page = desc_node.page(0, limit) if present(desc_node) else None
        params_node = None
        for container in (source_fields, fields):
            for key in ("parameters", "input_schema"):
                candidate = container.get(key)
                if present(candidate):
                    params_node = candidate
                    break
            if params_node is not None:
                break
        raw_page = item.page(0, limit)
        raw_parsed = None
        if not raw_page.truncated:
            try:
                raw_parsed = json.loads(raw_page.text)
            except ValueError:
                raw_parsed = None
        params_val = None
        params_truncated = False
        if present(params_node):
            p_page = params_node.page(0, limit)
            params_truncated = p_page.truncated
            if not p_page.truncated:
                try:
                    params_val = json.loads(p_page.text)
                except ValueError:
                    params_val = p_page.text
            else:
                params_val = p_page.text
        return dict(
            name=tool_name,
            description=desc_page.text if desc_page else None,
            parameters=params_val,
            raw=raw_parsed,
            raw_text=raw_page.text,
            truncated=bool(
                raw_page.truncated
                or (desc_page.truncated if desc_page else False)
                or params_truncated
            ),
        )
    return None


def _extract_tool_definition(store, llm_row, tool_name, limit):
    if llm_row is None or not tool_name:
        return None
    ref = llm_row["tools_schema_ref"]
    matched = None
    try:
        if ref:
            with json_blob(store.blobs, ref) as root:
                matched = _match_tool_in_root(root, tool_name, limit)
        else:
            with payload_fields(store, llm_row) as fields:
                matched = _match_tool_in_root(fields.get("tools_schema"), tool_name, limit)
    except FileNotFoundError:
        return None
    if matched is None:
        return None
    matched["inherited_from_uri"] = llm_row["uri"]
    return matched


def _decode_metadata(raw):
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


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
    parent_row = _parent_span(store, row)
    meta["parent_span_uri"] = parent_row["uri"] if parent_row else None
    source = row if kind == "llm_call" else preceding_llm(store, row)
    ref = source["system_prompt_ref"] if source else None
    page = store.blobs.get_slice(ref, offset=offset, limit=limit) if ref else None
    prompt = page_dict(page, ref, offset, limit)
    prompt.update(
        inherited_from_uri=source["uri"] if source and kind != "llm_call" else None,
        diff=prompt_diff(store, source, offset, limit) if source else None,
    )
    tool_owner = _tool_owner_llm(store, row, parent_row) if kind == "tool_call" else None
    with payload_fields(store, row) as fields:
        schema = _field(store, fields, "tools_schema", offset, limit)
        schema["inherited_from_uri"] = None
        if kind == "tool_call" and schema["text"] is None and tool_owner is not None:
            owner_ref = tool_owner["tools_schema_ref"]
            if owner_ref:
                try:
                    owner_page = store.blobs.get_slice(owner_ref, offset=offset, limit=limit)
                except FileNotFoundError:
                    owner_page = None
                schema = page_dict(owner_page, owner_ref, offset, limit, parse=True)
            else:
                with payload_fields(store, tool_owner) as owner_fields:
                    schema = _field(store, owner_fields, "tools_schema", offset, limit)
            schema["inherited_from_uri"] = (
                tool_owner["uri"] if schema["text"] is not None else None
            )
        messages, response = _messages(store, fields, limit)
        tool_io = dict(
            tool_name=row["tool_name"],
            call_id=row["call_id"],
            is_error=meta["is_error"],
            error_type=row["error_type"],
            error_traceback=_bounded_value(fields.get("error_traceback"), offset, limit),
            tool_definition=(
                _extract_tool_definition(store, tool_owner, row["tool_name"], limit)
                if kind == "tool_call"
                else None
            ),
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
        generation_tps=_tps(row["output_tokens"], meta["generation_ms"]),
        total_tps=_tps(row["output_tokens"], row["duration_ms"]),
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
        metadata=_decode_metadata(row["metadata_json"]),
        extra=extra,
        annotations=annotation_rows(store, span_uri=row["uri"]),
        judge_references=judge_references(grades)[row["uri"]],
    )
