"""Search, annotation-linked evidence packs, and pre-failure replay cases."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agenteval.protocol.utp import Outcome, canonical_json, format_trajectory_uri
from agenteval.storage import AgentEvalStore

from . import read_snapshot
from ._payload import field_page, json_blob, payload_fields, present
from .inspector import REFS, preceding_llm, project_span, prompt_diff, render_value
from .triage import trajectory_card


@dataclass
class SearchHit:
    uri: str
    trajectory_id: str
    turn_idx: int
    span_type: str
    tool_name: str | None
    error_signature: str | None
    snippet: str


@read_snapshot
def search_trajectories(
    store: AgentEvalStore,
    query: str,
    *,
    trajectory_id: str | None = None,
    limit: int = 20,
    span_type: str | None = None,
    raw_fts: bool = False,
) -> list[SearchHit]:
    if trajectory_id is not None and store.get_trajectory(trajectory_id) is None:
        raise KeyError(trajectory_id)
    if limit < 0:
        raise ValueError("limit must be non-negative")
    if not raw_fts:
        words = dict.fromkeys(re.findall(r"[^\W_]+", query))
        if not words:
            return []
        query = " ".join(f'"{w}"' for w in words)
    sql = """SELECT s.uri,s.trajectory_id,s.turn_idx,s.span_type,s.tool_name,s.error_signature,
             substr(snippet(spans_fts,-1,'[',']','…',20),1,480) snippet
             FROM spans_fts JOIN spans s ON s.rowid=spans_fts.rowid
             WHERE spans_fts MATCH ?"""
    params: list[Any] = [query]
    if trajectory_id is not None:
        sql += " AND spans_fts.trajectory_id=?"
        params.append(trajectory_id)
    if span_type:
        sql += " AND s.span_type=?"
        params.append(span_type)
    return [
        SearchHit(**r)
        for r in store.db.execute(sql + " ORDER BY rank,s.uri LIMIT ?", [*params, limit])
    ]


def annotations(
    store, *, trajectory_id=None, annotation_id=None, span_uri=None, tag=None, limit=None
):
    clauses, args = [], []
    for k, value in (
        ("trajectory_id", trajectory_id),
        ("annotation_id", annotation_id),
        ("span_uri", span_uri),
    ):
        if value is not None:
            clauses.append(k + "=?")
            args.append(value)
    if tag is not None:
        clauses.append("EXISTS (SELECT 1 FROM json_each(tags_json) WHERE value=?)")
        args.append(tag)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    sql = "SELECT * FROM annotations" + where + " ORDER BY created_at,annotation_id"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    result = []
    for row in store.db.execute(sql, args):
        a = dict(row)
        a["tags"] = json.loads(a.pop("tags_json"))
        result.append(a)
    return result


def _last_span(store, trajectory_id, *, turn=None, before=None, prefer_error=False):
    sql = "SELECT * FROM spans WHERE trajectory_id=?"
    args: list[Any] = [trajectory_id]
    if turn is not None:
        sql += " AND turn_idx=?"
        args.append(turn)
    if before is not None:
        sql += " AND turn_idx<=?"
        args.append(before)
    order = ["turn_idx DESC", "seq_idx DESC"]
    if prefer_error:
        # A supplied turn ceiling selects a replay turn first, then its failure.
        order.insert(0 if before is None else 1, "(error_signature IS NOT NULL) DESC")
    return store.db.execute(sql + " ORDER BY " + ",".join(order) + " LIMIT 1", args).fetchone()


def _annotation_target(store, a):
    if a["span_uri"]:
        return store.get_span(a["span_uri"])
    return _last_span(store, a["trajectory_id"], turn=a["turn_idx"], prefer_error=True)


def _schema(store, llm, tools, budget):
    ref = llm["tools_schema_ref"]
    if not ref:
        return None
    page = store.blobs.get_slice(ref, offset=0, limit=min(2400, budget))
    if not page.truncated:
        return json.loads(page.text)
    # Walk the schema on disk: a used tool can be the very last entry.
    if not tools:
        return []
    matching = []
    with json_blob(store.blobs, ref) as root:
        if root.data[root.start] == ord("{"):
            fields = dict(root.children())
            root = fields.get("tools", root)
        for _, item in root.children():
            fields = dict(item.children())
            name_source = dict(fields["function"].children()) if "function" in fields else fields
            name = name_source.get("name")
            if present(name) and name.load() in tools:
                match = item.page(0, budget)
                if match.truncated:
                    matching.append(
                        dict(
                            text=match.text,
                            total_chars=match.total_chars,
                            offset=0,
                            truncated=True,
                            next_offset=budget,
                            limit=budget,
                        )
                    )
                    break
                matching.append(item.load())
                budget -= match.total_chars
                if budget <= 0:
                    break
    return matching


@dataclass
class AttributionPack:
    items: list
    max_chars: int


@read_snapshot
def build_attribution_pack(
    store: AgentEvalStore,
    *,
    annotation_id: str | None = None,
    tag: str | None = None,
    trajectory_id: str | None = None,
    max_chars: int = 16000,
    limit: int = 5,
) -> AttributionPack:
    if (annotation_id is None) == (tag is None):
        raise ValueError("Supply exactly one annotation ID or tag")
    if limit < 1 or max_chars < 1:
        raise ValueError("limit and max_chars must be positive")
    notes = annotations(
        store, trajectory_id=trajectory_id, annotation_id=annotation_id, tag=tag, limit=limit
    )
    if annotation_id is not None and not notes:
        raise KeyError(annotation_id)
    items = []
    budget = max(1, max_chars // max(1, len(notes)))
    for a in notes:
        tid = a["trajectory_id"]
        target = _annotation_target(store, a)
        trajectory = store.get_trajectory(tid)
        anchor = (
            (target["turn_idx"], target["seq_idx"])
            if target
            else (a["turn_idx"] if a["turn_idx"] is not None else -1, -1)
        )
        card = trajectory_card(store, trajectory, through=anchor)
        llm = preceding_llm(store, target, inclusive=True) if target else None
        uri = target["uri"] if target else format_trajectory_uri(tid)
        step, prompt, delta, schema = None, None, None, None
        if target:
            step = project_span(store, target, (), 0, budget, full=True)
        if llm:
            with payload_fields(store, llm) as fields:
                p = field_page(store, fields, "system_prompt", "system_prompt_ref", 0, budget)
                if p:
                    prompt = render_value(
                        dict(
                            text=p.text,
                            total_chars=p.total_chars,
                            next_offset=budget,
                            limit=budget,
                            truncated=p.truncated,
                        )
                    )
            delta = prompt_diff(store, llm, 0, budget, prior_turn=True)
            tools = {
                r[0]
                for r in store.db.execute(
                    """SELECT DISTINCT tool_name FROM spans
                       WHERE trajectory_id=? AND turn_idx=? AND span_type='tool_call'""",
                    (tid, target["turn_idx"]),
                )
            }
            schema = _schema(store, llm, tools, budget)
        items.append(
            dict(
                annotation=a,
                target_span=step,
                turn_system_prompt=prompt,
                prompt_span_uri=llm["uri"] if llm else None,
                prompt_diff=delta,
                relevant_tools_schema=schema,
                causal_context=dict(
                    action_topology=card.action_topology,
                    spin_loops=card.spin_loops,
                    judge_deductions=card.judge_deductions,
                ),
                inspect_hint=f"agenteval inspect {uri} --select {_select_for(target)}",
            )
        )
    return AttributionPack(items, max_chars)


def _select_for(row):
    if row is None:
        return "messages,tool_io"
    return {
        "tool_call": "tool_io",
        "llm_call": "network,system_prompt,tools_schema,messages,response",
    }.get(row["span_type"], row["span_type"])


def _fit_sections(sections, budget):
    """Share remaining space among long sections after paying for short ones."""
    if not sections:
        return ""
    available = max(0, budget - len(sections) + 1)
    shares = {}
    for i in sorted(range(len(sections)), key=lambda i: len(sections[i])):
        size = min(len(sections[i]), available // (len(sections) - len(shares)))
        shares[i] = size
        available -= size
    marker = " …[TRUNCATED]"

    def fit(i, s):
        n = shares[i]
        return s if len(s) <= n else (s[: max(0, n - len(marker))] + marker)[:n]

    return "\n".join(fit(i, s) for i, s in enumerate(sections))[:budget]


def format_attribution_text(pack: AttributionPack) -> str:
    sections = []
    for i in pack.items:
        step = i["target_span"]
        raw = ""
        if step:
            raw = render_value({k: v for k, v in step["fields"].items() if v is not None})
        sections.append(
            _fit_sections(
                [
                    "Annotation "
                    + render_value({k: v for k, v in i["annotation"].items() if v is not None}),
                    "Target " + (step["uri"] if step else "(no span)") + " " + raw,
                    "System prompt "
                    + (i["prompt_span_uri"] or "")
                    + "\n"
                    + (
                        i["turn_system_prompt"]
                        if i["turn_system_prompt"] is not None
                        else "(unobserved)"
                    ),
                    "Prompt diff " + render_value(i["prompt_diff"]),
                    "Tools schema " + canonical_json(i["relevant_tools_schema"]),
                    "Causal context " + render_value(i["causal_context"]),
                    i["inspect_hint"],
                ],
                max(0, (pack.max_chars - len(pack.items) + 1) // len(pack.items)),
            )
        )
    return "\n".join(sections)[: pack.max_chars]


def _snapshot(store, llm):
    snapshot = {"system_prompt": None, "messages": None}
    if llm is not None:
        with payload_fields(store, llm) as fields:
            for key in snapshot:
                ref = fields.get(REFS[key])
                if present(ref):
                    text = store.blobs.get_text(ref.load())
                    snapshot[key] = json.loads(text) if key == "messages" else text
                elif present(fields.get(key)):
                    snapshot[key] = fields[key].load()
    return snapshot


@read_snapshot
def export_badcases(
    store: AgentEvalStore,
    *,
    trajectory_ids: Sequence[str] | None = None,
    outcomes: Sequence[str] = ("FAIL", "TIMEOUT"),
    tag: str | None = None,
    max_turn_by_trajectory: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    anchors = {}
    if trajectory_ids is not None:
        ids = sorted(set(trajectory_ids))
    elif tag is not None:
        notes = annotations(store, tag=tag)
        for a in notes:
            target = _annotation_target(store, a)
            tid = a["trajectory_id"]
            if target and (
                tid not in anchors
                or (target["turn_idx"], target["seq_idx"])
                > (anchors[tid]["turn_idx"], anchors[tid]["seq_idx"])
            ):
                anchors[tid] = target
        ids = sorted({a["trajectory_id"] for a in notes})
    else:
        selected = [Outcome(o).value for o in outcomes]
        placeholders = ",".join("?" for _ in selected)
        ids = [
            r[0]
            for r in store.db.execute(
                f"SELECT trajectory_id FROM trajectories WHERE outcome IN ({placeholders}) "
                "ORDER BY trajectory_id",
                selected,
            )
        ]
    cases = []
    for tid in ids:
        trajectory = store.get_trajectory(tid)
        if trajectory is None:
            raise KeyError(tid)
        cutoff = (max_turn_by_trajectory or {}).get(tid)
        if cutoff is not None and cutoff < 0:
            raise ValueError("Snapshot turn must be non-negative")
        target = anchors.get(tid)
        if target is None or (cutoff is not None and target["turn_idx"] > cutoff):
            target = _last_span(store, tid, before=cutoff, prefer_error=True)
        llm = preceding_llm(store, target, inclusive=True) if target else None
        card = trajectory_card(
            store, trajectory, through=(cutoff, 2**63 - 1) if cutoff is not None else None
        )
        sql = "SELECT DISTINCT error_signature FROM spans WHERE trajectory_id=? AND error_signature IS NOT NULL"
        args: list[Any] = [tid]
        if cutoff is not None:
            sql += " AND turn_idx<=?"
            args.append(cutoff)
        signatures = [r[0] for r in store.db.execute(sql + " ORDER BY error_signature", args)]
        checks = []
        if any(s.startswith("tool_call:") for s in signatures):
            checks.append(dict(type="no_tool_errors"))
        for d in card.judge_deductions:
            checks.append(
                dict(
                    type="rubric_dimension", grader_name=d["grader_name"], dimension=d["dimension"]
                )
            )
        if not checks:
            checks.append(dict(type="outcome", expected="PASS"))
        cases.append(
            dict(
                case_id=format_trajectory_uri(tid),
                source_trajectory_id=tid,
                title=trajectory["title"],
                task_id=trajectory["task_id"],
                task_digest=trajectory["task_digest"],
                original_outcome=trajectory["outcome"],
                partial=bool(trajectory["partial"]),
                input_payload=json.loads(trajectory["input_payload_json"])
                if trajectory["input_payload_json"]
                else None,
                snapshot_turn_idx=llm["turn_idx"] if llm else None,
                snapshot_span_uri=llm["uri"] if llm else None,
                pre_step_snapshot=_snapshot(store, llm),
                failure_context=dict(
                    error_signatures=signatures,
                    spin_loops=card.spin_loops,
                    annotations=annotations(store, trajectory_id=tid),
                    judge_deductions=card.judge_deductions,
                ),
                suggested_checks=checks,
            )
        )
    return dict(cases=cases)


def serialize_badcases(data, fmt):
    if fmt == "jsonl":
        return "".join(canonical_json(c) + "\n" for c in data["cases"])
    if fmt == "yaml":
        import yaml

        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    if fmt == "json":
        return canonical_json(data) + "\n"
    raise ValueError("Unknown badcase format")
