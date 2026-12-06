"""Compact, index-scoped trajectory cards. This layer never opens a blob."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import groupby

from agenteval.protocol.utp import Outcome
from agenteval.storage import AgentEvalStore

from . import read_snapshot


@dataclass
class TriageCard:
    trajectory_id: str
    title: str | None
    task_id: str | None
    outcome: str
    partial: bool
    duration_ms: float | None
    total_input_tokens: int | None
    total_output_tokens: int | None
    has_missing_tokens: bool
    turn_count: int
    span_count: int
    tool_error_count: int
    llm_error_count: int
    action_topology: str
    spin_loops: list
    tool_args_coverage: dict
    slowest_llm: dict | None
    slowest_tool: dict | None
    context_jumps: list
    judge_deductions: list
    annotations: list


_CARD_COLUMNS = """trajectory_id, title, task_id, outcome, partial, duration_ms, total_input_tokens,
    total_output_tokens, has_missing_tokens, turn_count, span_count, tool_error_count, llm_error_count"""


def _arg_hash(encoded):
    if encoded is None or encoded == "null":
        return None
    # The blob store hashes strings as text, all other tool arguments as canonical JSON.
    text = json.loads(encoded) if encoded.startswith('"') else encoded
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _compact_spans(store, trajectory_id, through):
    store.db.create_function("ae_arg_hash", 1, _arg_hash, deterministic=True)
    sql = """SELECT uri, turn_idx, span_type, tool_name, is_error, duration_ms, error_signature,
                ttft_ms, model, input_tokens,
                CASE WHEN span_type='tool_call' THEN COALESCE(
                    json_extract(payload_json,'$.raw_arguments_blob_ref'),
                    ae_arg_hash(payload_json -> '$.raw_arguments')) END AS args_key
             FROM spans WHERE trajectory_id=?"""
    params = [trajectory_id]
    if through is not None:
        sql += " AND (turn_idx, seq_idx) <= (?,?)"
        params.extend(through)
    return list(store.db.execute(sql + " ORDER BY turn_idx,seq_idx", params))


def _topology(rows):
    parts = []
    if len(rows) > 14:
        return f"{_topology(rows[:6])} | ...(+{len(rows) - 14}) | {_topology(rows[-8:])}"
    for turn, group in groupby(rows, lambda r: r["turn_idx"]):
        actions = []
        for r in group:
            kind = {"tool_call": f"tool:{(r['tool_name'] or '?')[:40]}", "llm_call": "llm"}.get(
                r["span_type"], r["span_type"]
            )
            ms = "" if r["duration_ms"] is None else f"({r['duration_ms']:g}ms)"
            actions.append(kind + ("[ERR]" if r["is_error"] else "") + ms)
        parts.append(f"T{turn}:" + "->".join(actions))
    return " | ".join(parts)


def _loops(rows, tools):
    loops = []
    for kind, stream, key in (
        ("tool_error_loop", tools, lambda r: r["tool_name"] if r["is_error"] else None),
        (
            "repeated_tool_args",
            tools,
            lambda r: (r["tool_name"], r["args_key"]) if r["args_key"] else None,
        ),
        ("repeated_error_sig", rows, lambda r: r["error_signature"]),
    ):
        for value, group in groupby(stream, key):
            if value is None:
                continue
            items = list(group)
            if len(items) < 2:
                continue
            first = items[0]
            signature = first["error_signature"]
            if any(r["error_signature"] != signature for r in items):
                signature = None
            loops.append(
                dict(
                    kind=kind,
                    tool_name=first["tool_name"],
                    error_signature=signature,
                    count=len(items),
                    start_uri=first["uri"],
                    end_uri=items[-1]["uri"],
                )
            )
    return loops


def _slowest(rows, fields):
    slow = max(
        (r for r in rows if r["duration_ms"] is not None),
        key=lambda r: r["duration_ms"],
        default=None,
    )
    if slow is None:
        return None
    result = {k: slow[k] for k in ("uri", "turn_idx", "duration_ms", *fields)}
    if result.get("is_error") is not None:
        result["is_error"] = bool(result["is_error"])
    return result


def _jumps(llms):
    previous = None
    jumps = []
    for r in llms:
        curr = r["input_tokens"]
        if curr is None:
            continue
        if previous is not None and previous["turn_idx"] != r["turn_idx"]:
            prev = previous["input_tokens"]
            if curr - prev >= 2000 and curr >= 1.8 * prev:
                jumps.append(
                    dict(
                        turn_idx=r["turn_idx"],
                        prev_tokens=prev,
                        curr_tokens=curr,
                        delta_tokens=curr - prev,
                        ratio=curr / prev if prev else None,
                        span_uri=r["uri"],
                    )
                )
        previous = r
    return jumps


def judge_deductions(store, trajectory_id):
    deductions = []
    for grade in store.list_grades(trajectory_id):
        for d in json.loads(grade["dimensions_json"]):
            score, maximum = d["score"], d["max_score"]
            if d["passed"] is False or (
                maximum is not None and score is not None and score < maximum
            ):
                rationale = d["rationale"]
                deductions.append(
                    dict(
                        grader_name=grade["grader_name"],
                        dimension=d["name"],
                        score=score,
                        max_score=maximum,
                        passed=d["passed"],
                        rationale=rationale[:180] if rationale else rationale,
                        evidence_span_uris=d["evidence_span_uris"]
                        or json.loads(grade["evidence_span_uris_json"]),
                    )
                )
    return deductions


def trajectory_card(store, trajectory, *, through=None):
    """Build one card, optionally restricting the causal path to an inclusive (turn, seq)."""
    tid = trajectory["trajectory_id"]
    rows = _compact_spans(store, tid, through)
    tools = [r for r in rows if r["span_type"] == "tool_call"]
    llms = [r for r in rows if r["span_type"] == "llm_call"]
    metadata = {k.strip(): trajectory[k.strip()] for k in _CARD_COLUMNS.split(",")}
    for flag in ("partial", "has_missing_tokens"):
        metadata[flag] = bool(metadata[flag])
    return TriageCard(
        **metadata,
        action_topology=_topology(rows),
        spin_loops=_loops(rows, tools),
        tool_args_coverage=dict(
            observed=sum(r["args_key"] is not None for r in tools), total=len(tools)
        ),
        slowest_llm=_slowest(llms, ("ttft_ms", "model")),
        slowest_tool=_slowest(tools, ("tool_name", "is_error")),
        context_jumps=_jumps(llms),
        judge_deductions=judge_deductions(store, tid),
        annotations=[
            dict(
                annotation_id=a["annotation_id"],
                tags=json.loads(a["tags_json"]),
                span_uri=a["span_uri"],
            )
            for a in store.list_annotations(tid)
        ],
    )


@read_snapshot
def triage_trajectories(
    store: AgentEvalStore,
    *,
    trajectory_ids: Sequence[str] | None = None,
    failures_only: bool = False,
    outcome: str | None = None,
    include_partial: bool = True,
    limit: int = 20,
) -> list[TriageCard]:
    if limit < 0:
        raise ValueError("limit must be non-negative")
    filters: list[str] = []
    params: list = []
    if trajectory_ids:
        unique_ids = list(dict.fromkeys(trajectory_ids))
        placeholders = ",".join("?" for _ in unique_ids)
        found = {
            r[0]
            for r in store.db.execute(
                f"SELECT trajectory_id FROM trajectories WHERE trajectory_id IN ({placeholders})",
                unique_ids,
            )
        }
        missing = [tid for tid in unique_ids if tid not in found]
        if missing:
            raise KeyError(missing[0])
        filters.append(f"trajectory_id IN ({placeholders})")
        params.extend(unique_ids)
    if failures_only:
        filters.append("(outcome != 'PASS' OR partial=1)")
    if outcome is not None:
        filters.append("outcome=?")
        params.append(Outcome(outcome).value)
    if not include_partial:
        filters.append("partial=0")
    where = " WHERE " + " AND ".join(filters) if filters else ""
    sql = f"SELECT {_CARD_COLUMNS} FROM trajectories{where}"
    sql += (
        " ORDER BY CASE WHEN outcome IN ('FAIL','ERROR','TIMEOUT') THEN 0 "
        "WHEN outcome!='PASS' OR partial THEN 1 ELSE 2 END, "
        "COALESCE(started_at, created_at) DESC, trajectory_id LIMIT ?"
    )
    rows = store.db.execute(sql, [*params, limit]).fetchall()
    return [trajectory_card(store, row) for row in rows]


def format_triage_text(cards: Sequence[TriageCard]) -> str:
    blocks = []
    for c in cards:

        def ms(v):
            return "?" if v is None else f"{v:g}"

        label = c.title or c.task_id or ""
        lines = [
            f"eval://{c.trajectory_id} {c.outcome}"
            + (" PARTIAL" if c.partial else "")
            + (f" title={label}" if label else ""),
            f"{c.turn_count} turns / {c.span_count} spans | {ms(c.duration_ms)}ms | "
            f"tokens in/out {ms(c.total_input_tokens)}/{ms(c.total_output_tokens)}"
            + (" (incomplete)" if c.has_missing_tokens else "")
            + f" | errors tool/llm {c.tool_error_count}/{c.llm_error_count}",
            c.action_topology,
        ]
        coverage = c.tool_args_coverage
        if coverage["observed"] < coverage["total"]:
            lines.append(
                f"Arguments comparable for {coverage['observed']}/{coverage['total']} tool calls"
            )
        for key, slow in (("LLM", c.slowest_llm), ("tool", c.slowest_tool)):
            if slow:
                slow_label = slow.get("model") if key == "LLM" else slow["tool_name"]
                lines.append(
                    f"Slowest {key} {slow_label or '?'} {slow['duration_ms']:g}ms {slow['uri']}"
                    + (f" TTFT={ms(slow['ttft_ms'])}ms" if key == "LLM" else "")
                )
        for loop in c.spin_loops[:3]:
            lines.append(
                f"{loop['kind']} x{loop['count']} {loop['tool_name'] or loop['error_signature']} -> {loop['end_uri']}"
            )
        for j in c.context_jumps[:2]:
            lines.append(f"Context {j['prev_tokens']}->{j['curr_tokens']} tokens {j['span_uri']}")
        for d in c.judge_deductions[:2]:
            lines.append(
                f"Judge {d['grader_name']}/{d['dimension']} {d['score']}/{d['max_score']} {d['rationale'] or ''} {' '.join(d['evidence_span_uris'][:2])}"
            )
        for a in c.annotations[:2]:
            lines.append(
                f"Annotation {a['annotation_id']} {','.join(a['tags'])} {a['span_uri'] or ''}"
            )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
