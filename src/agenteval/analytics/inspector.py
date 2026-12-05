"""Resolve a trace address and project paged raw fields for just those steps."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from agenteval.protocol.utp import ParsedUri, canonical_json, parse_eval_uri
from agenteval.storage import AgentEvalStore

from . import read_snapshot
from ._payload import field_page, payload_fields, present

REFS = {
    "system_prompt": "system_prompt_ref",
    "tools_schema": "tools_schema_ref",
    "messages": "messages_blob_ref",
    "response_message": "response_blob_ref",
    "raw_arguments": "raw_arguments_blob_ref",
    "raw_result": "raw_result_blob_ref",
    "text": "text_blob_ref",
}
_NETWORK = (
    "endpoint",
    "model",
    "response_model",
    "http_status",
    "ttft_ms",
    "retry_attempt",
    "response_received",
    "raw_error",
    "request_headers",
    "input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "provider_cost_usd",
)
_GROUPS = {
    "llm_call": {
        "system_prompt": ("system_prompt",),
        "tools_schema": ("tools_schema",),
        "messages": ("messages",),
        "response": ("response_message",),
        "network": _NETWORK,
    },
    "tool_call": {
        "tool_io": (
            "tool_name",
            "call_id",
            "is_error",
            "raw_arguments",
            "raw_result",
            "error_type",
            "error_traceback",
        )
    },
}
_SELECT = {
    "system_prompt",
    "tools_schema",
    "messages",
    "response",
    "network",
    "tool_io",
    "retrieval",
    "subagent",
    "user_sim",
    "guardrail",
    "judge",
}
_DEFAULT = {
    "llm_call": ("model", "http_status", "input_tokens", "output_tokens"),
    "tool_call": ("tool_name", "error_type", "is_error"),
    "retrieval": ("query", "source_id", "is_error"),
    "subagent": ("agent_name", "child_trial_id", "is_error"),
    "user_sim": ("persona_id", "should_terminate"),
    "guardrail": ("guardrail_name", "triggered", "action"),
}


@dataclass
class InspectResult:
    run_id: str
    trial_id: str
    spans: list
    grades: list


def _resolve(store, target, run_id):
    if target.startswith("eval://"):
        address = parse_eval_uri(target)
        if run_id is not None and address.run_id != run_id:
            raise ValueError("Target URI and --run identify different runs")
    else:
        if run_id is None:
            matches = list(
                store.db.execute("SELECT run_id FROM trials WHERE trial_id=? LIMIT 2", (target,))
            )
            if len(matches) > 1:
                raise ValueError(f"Trial {target!r} exists in multiple runs; specify --run")
            if not matches:
                raise KeyError(target)
            run_id = matches[0][0]
        address = ParsedUri(run_id, target)
    if not store.db.execute(
        "SELECT 1 FROM trials WHERE run_id=? AND trial_id=?", (address.run_id, address.trial_id)
    ).fetchone():
        raise KeyError(target)
    return address


def _turn_range(spec):
    if re.fullmatch(r"[0-9]+", spec):
        return int(spec), int(spec)
    match = re.fullmatch(r"([0-9]*):([0-9]*)", spec)
    if match and any(match.groups()):
        lo, hi = (int(x) if x else None for x in match.groups())
        if lo is None or hi is None or lo <= hi:
            return lo, hi
    raise ValueError(
        "Expected inclusive --turns M, M:N, M: or :N with non-negative, ordered bounds"
    )


def _page(text, total, offset, limit):
    more = offset + limit < total
    return dict(
        text=text,
        total_chars=total,
        offset=offset,
        limit=limit,
        truncated=more,
        next_offset=offset + limit if more else None,
    )


def project_fields(store, fields, keys, offset, limit, budget=None):
    """Page individual fields and optionally share a budget across the selected group."""
    result = {}
    for key in keys:
        if key in REFS.values():
            continue
        if budget is not None:
            if budget <= 0:
                result["omitted_fields"] = True
                break
            limit = min(limit, budget)
        node = fields.get(key)
        if key == "documents" and present(node):
            result[key] = []
            for _, doc in node.children():
                if budget is not None and budget <= 0:
                    result["omitted_documents"] = True
                    break
                children = dict(doc.children())
                item = project_fields(store, children, children.keys(), offset, limit, budget)
                result[key].append(item)
                if budget is not None:
                    budget -= len(canonical_json(item))
            continue
        elif key in REFS or (present(node) and node.end - node.start > limit):
            page = field_page(store, fields, key, REFS.get(key), offset, limit)
            result[key] = _page(page.text, page.total_chars, offset, limit) if page else None
        else:
            result[key] = node.load() if present(node) else None
        if budget is not None:
            budget -= len(key) + len(canonical_json(result[key]))
    return result


def preceding_llm(store, row, *, inclusive=False, prior_turn=False):
    op = "<=" if inclusive else "<"
    clause = "turn_idx < ?" if prior_turn else f"(turn_idx,seq_idx) {op} (?,?)"
    args = [row["run_id"], row["trial_id"], row["turn_idx"]]
    if not prior_turn:
        args.append(row["seq_idx"])
    return store.db.execute(
        f"""SELECT * FROM spans WHERE run_id=? AND trial_id=?
        AND span_type='llm_call' AND {clause} ORDER BY turn_idx DESC,seq_idx DESC LIMIT 1""",
        args,
    ).fetchone()


def prompt_diff(store, row, offset, limit, *, prior_turn=False):
    previous = preceding_llm(store, row, prior_turn=prior_turn)
    if previous is None:
        return None
    if not previous["system_prompt_ref"] or not row["system_prompt_ref"]:
        return dict(changed=None, previous_uri=previous["uri"], reason="unobserved system prompt")
    diff = store.blobs.diff_text(
        previous["system_prompt_ref"],
        row["system_prompt_ref"],
        from_label=previous["uri"],
        to_label=row["uri"],
        offset=offset,
        limit=limit,
    )
    page = _page(diff.diff, diff.total_chars, offset, limit)
    return dict(changed=diff.changed, previous_uri=previous["uri"], **page)


def project_span(store, row, select, offset, limit, *, diff=False, full=False):
    kind = row["span_type"]
    result = {k: row[k] for k in ("uri", "turn_idx", "span_type", "duration_ms", "status")}
    with payload_fields(store, row) as fields:
        if full:
            # Keep the actual failure and its arguments ahead of large tool outputs/documents.
            priority = (
                "error_type",
                "error_traceback",
                "raw_error",
                "http_status",
                "tool_name",
                "raw_arguments",
                "query",
            )
            keys = [k for k in priority if k in fields] + [k for k in fields if k not in priority]
        elif kind in select:
            keys = fields.keys()
        elif select:
            keys = [
                k
                for group, names in _GROUPS.get(kind, {}).items()
                if group in select
                for k in names
            ]
        else:
            keys = _DEFAULT[kind]
        result["fields"] = project_fields(store, fields, keys, offset, limit, limit if full else None)
    if kind == "llm_call" and (diff or "system_prompt" in select):
        result["prompt_diff"] = prompt_diff(store, row, offset, limit)
    return result


@read_snapshot
def inspect_target(
    store: AgentEvalStore,
    target: str,
    *,
    run_id: str | None = None,
    turns: str | None = None,
    select: Sequence[str] = (),
    diff_prompt: bool = False,
    offset: int = 0,
    limit: int = 4000,
) -> InspectResult:
    if offset < 0 or limit < 1:
        raise ValueError("offset must be non-negative and limit positive")
    address = _resolve(store, target, run_id)
    if isinstance(select, str):
        select = [select]
    selected = {k.strip() for group in select for k in group.split(",") if k.strip()}
    if unknown := selected - _SELECT:
        raise ValueError("Unknown --select field: " + ", ".join(sorted(unknown)))
    where, params = ["run_id=?", "trial_id=?"], [address.run_id, address.trial_id]
    if address.turn_idx is not None:
        where.append("turn_idx=?")
        params.append(address.turn_idx)
    if address.span_id is not None:
        where.append("span_id=?")
        params.append(address.span_id)
    query = "SELECT * FROM spans WHERE " + " AND ".join(where)
    if (
        address.turn_idx is not None
        and not store.db.execute(
            query.replace("SELECT *", "SELECT 1") + " LIMIT 1", params
        ).fetchone()
    ):
        raise KeyError(target)
    if turns is not None:
        lo, hi = _turn_range(turns)
        if lo is not None:
            query += " AND turn_idx>=?"
            params.append(lo)
        if hi is not None:
            query += " AND turn_idx<=?"
            params.append(hi)
    if selected:
        kinds = [
            k
            for k in _DEFAULT
            if k in selected
            or selected.intersection(_GROUPS.get(k, {}))
            or (k == "llm_call" and diff_prompt)
        ]
        query += " AND span_type IN (" + ",".join("?" for _ in kinds) + ")"
        params.extend(kinds)
    rows = store.db.execute(query + " ORDER BY turn_idx,seq_idx", params)
    spans = [project_span(store, row, selected, offset, limit, diff=diff_prompt) for row in rows]
    grades = []
    if "judge" in selected:
        for grade in store.list_grades(address.run_id, address.trial_id):
            for k in ("dimensions", "evidence_span_uris"):
                grade[k] = json.loads(grade.pop(k + "_json"))
            grades.append(grade)
    return InspectResult(address.run_id, address.trial_id, spans, grades)


def render_value(value):
    if isinstance(value, dict) and {"total_chars", "next_offset", "text"} <= value.keys():
        hint = (
            f" [TRUNCATED total={value['total_chars']} chars; next: --offset {value['next_offset']} --limit {value['limit']}]"
            if value["truncated"]
            else ""
        )
        return value["text"] + hint
    if isinstance(value, list):
        return "[" + ", ".join(render_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return " ".join(f"{k}={render_value(v)}" for k, v in value.items())
    return value if isinstance(value, str) else canonical_json(value)


def format_inspect_text(result: InspectResult) -> str:
    lines = []
    for span in result.spans:
        lines.append(f"{span['uri']} {span['span_type']} {span['status']}")
        lines.extend(f"{k}={render_value(v)}" for k, v in span["fields"].items() if v is not None)
        if span.get("prompt_diff") is not None:
            lines.append("prompt_diff=" + render_value(span["prompt_diff"]))
    lines.extend("judge=" + render_value(g) for g in result.grades)
    return "\n".join(lines)
