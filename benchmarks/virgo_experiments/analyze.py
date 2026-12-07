"""Read-only analytics over AgentEval SQLite + Blob ledger for resume experiments."""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from time import perf_counter
from typing import Any

from agenteval._config import resolve_store_dir
from agenteval.analytics.triage import triage_trajectories
from agenteval.storage import AgentEvalStore


def _strip_sha_prefix(ref: str | None) -> str | None:
    if not isinstance(ref, str) or not ref:
        return None
    return ref.removeprefix("sha256:")


def _blob_sizes(store: AgentEvalStore) -> dict[str, tuple[int, int]]:
    rows = store.db.execute("SELECT sha256, byte_size, compressed_size FROM blobs").fetchall()
    return {row["sha256"]: (int(row["byte_size"]), int(row["compressed_size"])) for row in rows}


def _tools_count(store: AgentEvalStore, ref: str | None) -> int | None:
    if not ref:
        return None
    try:
        parsed = json.loads(store.blobs.get_text(ref))
    except Exception:
        return None
    return len(parsed) if isinstance(parsed, list) else None


def _is_child(meta: dict[str, Any]) -> bool:
    return bool(meta.get("parent_trajectory_id"))


def analyze_extension_pruning(
    store: AgentEvalStore, *, group_prefix: str = "exp-ext/"
) -> dict[str, Any]:
    blob_map = _blob_sizes(store)
    rows = store.db.execute(
        """
        SELECT trajectory_id, task_id, group_name, outcome, duration_ms, turn_count,
               llm_call_count, tool_call_count, total_input_tokens, total_cached_input_tokens,
               total_output_tokens, max_turn_input_tokens, metadata_json
        FROM trajectories
        WHERE group_name LIKE ?
        ORDER BY group_name, task_id
        """,
        (f"{group_prefix}%",),
    ).fetchall()

    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        meta = json.loads(row["metadata_json"] or "{}")
        if _is_child(meta):
            continue
        arm = str(row["group_name"]).removeprefix(group_prefix)
        first_llm = store.db.execute(
            """
            SELECT input_tokens, cached_input_tokens, system_prompt_ref, tools_schema_ref
            FROM spans
            WHERE trajectory_id = ? AND span_type = 'llm_call'
            ORDER BY turn_idx, seq_idx
            LIMIT 1
            """,
            (row["trajectory_id"],),
        ).fetchone()
        sys_ref = first_llm["system_prompt_ref"] if first_llm else None
        tool_ref = first_llm["tools_schema_ref"] if first_llm else None
        sys_bytes = blob_map.get(_strip_sha_prefix(sys_ref) or "", (None, None))[0]
        tool_bytes = blob_map.get(_strip_sha_prefix(tool_ref) or "", (None, None))[0]
        total_in = row["total_input_tokens"] or 0
        cached_in = row["total_cached_input_tokens"] or 0
        by_arm[arm].append(
            {
                "trajectory_id": row["trajectory_id"],
                "task_id": row["task_id"],
                "outcome": row["outcome"],
                "passed": row["outcome"] == "PASS",
                "duration_s": round((row["duration_ms"] or 0.0) / 1000.0, 3),
                "turns": row["turn_count"],
                "llm_calls": row["llm_call_count"],
                "tool_calls": row["tool_call_count"],
                "tools_count": _tools_count(store, tool_ref),
                "tools_schema_bytes": tool_bytes,
                "system_prompt_bytes": sys_bytes,
                "first_turn_input_tokens": first_llm["input_tokens"] if first_llm else None,
                "total_input_tokens": total_in,
                "cached_input_ratio": round(cached_in / total_in, 4) if total_in > 0 else None,
            }
        )

    arm_summaries: dict[str, Any] = {}
    for arm, items in sorted(by_arm.items()):
        passed = sum(1 for x in items if x["passed"])
        first_ins = [x["first_turn_input_tokens"] for x in items if x["first_turn_input_tokens"] is not None]
        tool_bytes_list = [x["tools_schema_bytes"] for x in items if x["tools_schema_bytes"] is not None]
        sys_bytes_list = [x["system_prompt_bytes"] for x in items if x["system_prompt_bytes"] is not None]
        arm_summaries[arm] = {
            "count": len(items),
            "passed": passed,
            "pass_rate": round(passed / len(items), 4) if items else 0.0,
            "tools_count": items[0]["tools_count"] if items else None,
            "avg_tools_schema_bytes": round(statistics.mean(tool_bytes_list), 1) if tool_bytes_list else None,
            "avg_system_prompt_bytes": round(statistics.mean(sys_bytes_list), 1) if sys_bytes_list else None,
            "avg_first_turn_input_tokens": round(statistics.mean(first_ins), 1) if first_ins else None,
            "avg_total_input_tokens": round(statistics.mean(x["total_input_tokens"] for x in items), 1) if items else None,
            "avg_turns": round(statistics.mean(x["turns"] for x in items), 2) if items else None,
            "avg_tool_calls": round(statistics.mean(x["tool_calls"] for x in items), 2) if items else None,
            "avg_duration_s": round(statistics.mean(x["duration_s"] for x in items), 2) if items else None,
            "tasks": items,
        }

    deltas: dict[str, Any] = {}
    if "minimal-core" in arm_summaries:
        minimal = arm_summaries["minimal-core"]
        for baseline_arm in ("default-full", "default-plus-mcp"):
            if baseline_arm not in arm_summaries:
                continue
            base = arm_summaries[baseline_arm]
            b_in = base["avg_first_turn_input_tokens"]
            m_in = minimal["avg_first_turn_input_tokens"]
            b_tb = base["avg_tools_schema_bytes"]
            m_tb = minimal["avg_tools_schema_bytes"]
            deltas[f"minimal_vs_{baseline_arm}"] = {
                "first_turn_input_reduction_pct": round((b_in - m_in) / b_in * 100.0, 2)
                if b_in and m_in is not None
                else None,
                "first_turn_input_tokens_saved": round(b_in - m_in, 1)
                if b_in and m_in is not None
                else None,
                "tools_schema_bytes_reduction_pct": round((b_tb - m_tb) / b_tb * 100.0, 2)
                if b_tb and m_tb is not None
                else None,
            }
    return {"arms": arm_summaries, "deltas": deltas}


def analyze_orch_ab(
    store: AgentEvalStore,
    *,
    serial_group: str = "exp-orch-ab/serial",
    parallel_group: str = "exp-orch-ab/parallel",
) -> dict[str, Any]:
    rows = store.db.execute(
        """
        SELECT trajectory_id, task_id, group_name, outcome, duration_ms, turn_count,
               llm_call_count, tool_call_count, total_input_tokens, total_cached_input_tokens,
               total_output_tokens, max_turn_input_tokens, metadata_json
        FROM trajectories
        WHERE group_name IN (?, ?)
        ORDER BY task_id, group_name, trajectory_id
        """,
        (serial_group, parallel_group),
    ).fetchall()

    by_id = {row["trajectory_id"]: row for row in rows}
    trials: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))

    for row in rows:
        meta = json.loads(row["metadata_json"] or "{}")
        if _is_child(meta):
            continue
        arm = "serial" if row["group_name"] == serial_group else "parallel"
        child_ids = meta.get("child_trajectory_ids") or []
        child_rows = [by_id[cid] for cid in child_ids if cid in by_id]
        # Fallback lookup if child wasn't in same query filter
        if len(child_rows) < len(child_ids):
            placeholders = ",".join("?" for _ in child_ids)
            if placeholders:
                child_rows = list(
                    store.db.execute(
                        f"""
                        SELECT trajectory_id, duration_ms, turn_count, llm_call_count,
                               tool_call_count, total_input_tokens, total_output_tokens,
                               max_turn_input_tokens
                        FROM trajectories WHERE trajectory_id IN ({placeholders})
                        """,
                        child_ids,
                    ).fetchall()
                )
        main_in = row["total_input_tokens"] or 0
        main_out = row["total_output_tokens"] or 0
        child_in = sum(c["total_input_tokens"] or 0 for c in child_rows)
        child_out = sum(c["total_output_tokens"] or 0 for c in child_rows)
        child_peaks = [c["max_turn_input_tokens"] for c in child_rows if c["max_turn_input_tokens"] is not None]
        trials[row["task_id"]][arm].append(
            {
                "trajectory_id": row["trajectory_id"],
                "outcome": row["outcome"],
                "passed": row["outcome"] == "PASS",
                "duration_s": round((row["duration_ms"] or 0.0) / 1000.0, 3),
                "main_turns": row["turn_count"],
                "main_peak_input_tokens": row["max_turn_input_tokens"],
                "child_count": len(child_rows),
                "child_max_peak_input_tokens": max(child_peaks) if child_peaks else None,
                "main_total_tokens": main_in + main_out,
                "combined_total_tokens": main_in + main_out + child_in + child_out,
            }
        )

    summary_by_task: dict[str, Any] = {}
    for task_id, arm_map in sorted(trials.items()):
        arm_stats: dict[str, Any] = {}
        for arm, items in sorted(arm_map.items()):
            durs = [x["duration_s"] for x in items]
            peaks = [x["main_peak_input_tokens"] for x in items if x["main_peak_input_tokens"] is not None]
            totals = [x["combined_total_tokens"] for x in items]
            passed = sum(1 for x in items if x["passed"])
            arm_stats[arm] = {
                "trials": len(items),
                "passed": passed,
                "pass_rate": round(passed / len(items), 4) if items else 0.0,
                "median_duration_s": round(statistics.median(durs), 2) if durs else None,
                "min_duration_s": round(min(durs), 2) if durs else None,
                "max_duration_s": round(max(durs), 2) if durs else None,
                "median_main_peak_tokens": round(statistics.median(peaks), 1) if peaks else None,
                "median_combined_tokens": round(statistics.median(totals), 1) if totals else None,
                "avg_main_turns": round(statistics.mean(x["main_turns"] for x in items), 2) if items else None,
                "runs": items,
            }
        comparison: dict[str, Any] = {}
        if "serial" in arm_stats and "parallel" in arm_stats:
            s, p = arm_stats["serial"], arm_stats["parallel"]
            if s["median_duration_s"] and p["median_duration_s"] is not None:
                comparison["wall_time_reduction_pct"] = round(
                    (s["median_duration_s"] - p["median_duration_s"]) / s["median_duration_s"] * 100.0, 2
                )
            if s["median_main_peak_tokens"] and p["median_main_peak_tokens"] is not None:
                comparison["main_peak_tokens_reduction_pct"] = round(
                    (s["median_main_peak_tokens"] - p["median_main_peak_tokens"])
                    / s["median_main_peak_tokens"]
                    * 100.0,
                    2,
                )
            if s["median_combined_tokens"] and p["median_combined_tokens"] is not None:
                comparison["combined_tokens_change_pct"] = round(
                    (p["median_combined_tokens"] - s["median_combined_tokens"])
                    / s["median_combined_tokens"]
                    * 100.0,
                    2,
                )
        summary_by_task[task_id] = {"arms": arm_stats, "comparison": comparison}
    return {"tasks": summary_by_task}


def analyze_hard_group(store: AgentEvalStore, *, group_name: str = "virgo-hard/v1") -> dict[str, Any]:
    rows = store.db.execute(
        """
        SELECT trajectory_id, task_id, outcome, duration_ms, turn_count, llm_call_count,
               tool_call_count, tool_error_count, llm_error_count,
               total_input_tokens, total_output_tokens, max_turn_input_tokens, metadata_json
        FROM trajectories
        WHERE group_name = ?
        ORDER BY task_id
        """,
        (group_name,),
    ).fetchall()
    main_rows = [r for r in rows if not _is_child(json.loads(r["metadata_json"] or "{}"))]
    t0 = perf_counter()
    cards = (
        {
            c.trajectory_id: c
            for c in triage_trajectories(
                store,
                trajectory_ids=[r["trajectory_id"] for r in main_rows],
                limit=len(main_rows),
            )
        }
        if main_rows
        else {}
    )
    triage_ms = round((perf_counter() - t0) * 1000.0, 2)

    items: list[dict[str, Any]] = []
    for row in main_rows:
        tid = row["trajectory_id"]
        card = cards.get(tid)
        grades = store.db.execute(
            """
            SELECT grader_name, grader_type, passed, score, dimensions_json,
                   judge_model, judge_input_tokens, judge_output_tokens, judge_duration_ms
            FROM grades WHERE trajectory_id = ?
            """,
            (tid,),
        ).fetchall()
        det_grade = next((g for g in grades if g["grader_type"] == "deterministic"), None)
        llm_grade = next((g for g in grades if g["grader_type"] == "llm_judge"), None)
        failed_dims = []
        if det_grade:
            for d in json.loads(det_grade["dimensions_json"] or "[]"):
                if not d.get("passed"):
                    failed_dims.append({"name": d.get("name"), "rationale": d.get("rationale")})
        items.append(
            {
                "trajectory_id": tid,
                "task_id": row["task_id"],
                "outcome": row["outcome"],
                "passed": row["outcome"] == "PASS",
                "det_score": det_grade["score"] if det_grade else None,
                "failed_checks": failed_dims,
                "duration_s": round((row["duration_ms"] or 0.0) / 1000.0, 2),
                "turns": row["turn_count"],
                "tool_calls": row["tool_call_count"],
                "tool_errors": row["tool_error_count"],
                "llm_errors": row["llm_error_count"],
                "total_tokens": (row["total_input_tokens"] or 0) + (row["total_output_tokens"] or 0),
                "peak_input_tokens": row["max_turn_input_tokens"],
                "triage_spin_loops": len(card.spin_loops) if card else 0,
                "triage_context_jumps": len(card.context_jumps) if card else 0,
                "llm_judge": (
                    {
                        "passed": None if llm_grade["passed"] is None else bool(llm_grade["passed"]),
                        "score": llm_grade["score"],
                        "model": llm_grade["judge_model"],
                        "input_tokens": llm_grade["judge_input_tokens"],
                        "output_tokens": llm_grade["judge_output_tokens"],
                        "duration_ms": llm_grade["judge_duration_ms"],
                        "fail_closed_rejected": llm_grade["passed"] is None and llm_grade["score"] is None,
                    }
                    if llm_grade
                    else None
                ),
            }
        )

    passed = sum(1 for x in items if x["passed"])
    judged = [x for x in items if x["llm_judge"] is not None]
    valid_judged = [x for x in judged if not x["llm_judge"]["fail_closed_rejected"]]
    rejected = len(judged) - len(valid_judged)
    agree = sum(1 for x in valid_judged if x["passed"] == x["llm_judge"]["passed"])
    return {
        "group_name": group_name,
        "total": len(items),
        "passed": passed,
        "pass_rate": round(passed / len(items), 4) if items else 0.0,
        "triage_scan_ms": triage_ms,
        "judge_summary": {
            "judged_count": len(judged),
            "valid_judged_count": len(valid_judged),
            "fail_closed_rejected_count": rejected,
            "agreement_count": agree,
            "agreement_rate": round(agree / len(valid_judged), 4) if valid_judged else None,
            "avg_judge_duration_ms": round(
                statistics.mean(
                    x["llm_judge"]["duration_ms"]
                    for x in judged
                    if x["llm_judge"]["duration_ms"] is not None
                ),
                1,
            )
            if judged
            else None,
            "avg_judge_tokens": round(
                statistics.mean(
                    (x["llm_judge"]["input_tokens"] or 0) + (x["llm_judge"]["output_tokens"] or 0)
                    for x in judged
                ),
                1,
            )
            if judged
            else None,
        },
        "tasks": items,
    }


def _collect_payload_blob_refs(obj: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.endswith("_ref") and isinstance(v, str) and v.startswith("sha256:"):
                refs.append(v)
            elif isinstance(v, (dict, list)):
                refs.extend(_collect_payload_blob_refs(v))
    elif isinstance(obj, list):
        for item in obj:
            refs.extend(_collect_payload_blob_refs(item))
    return refs


def analyze_agenteval_storage_and_triage(store: AgentEvalStore) -> dict[str, Any]:
    blob_map = _blob_sizes(store)
    span_rows = store.db.execute(
        """
        SELECT system_prompt_ref, tools_schema_ref, payload_blob_ref, payload_json
        FROM spans
        """
    ).fetchall()

    logical_raw_bytes = 0
    ref_counts: dict[str, int] = defaultdict(int)
    sys_refs = 0
    sys_unique: set[str] = set()
    tool_refs = 0
    tool_unique: set[str] = set()

    for row in span_rows:
        span_seen: list[str] = []
        for col, kind in (
            ("system_prompt_ref", "sys"),
            ("tools_schema_ref", "tool"),
            ("payload_blob_ref", "other"),
        ):
            sha = _strip_sha_prefix(row[col])
            if sha and sha in blob_map:
                span_seen.append(sha)
                ref_counts[sha] += 1
                logical_raw_bytes += blob_map[sha][0]
                if kind == "sys":
                    sys_refs += 1
                    sys_unique.add(sha)
                elif kind == "tool":
                    tool_refs += 1
                    tool_unique.add(sha)
        payload = json.loads(row["payload_json"] or "{}")
        # Include payload-nested refs (messages_blob_ref, response_blob_ref, raw_result_blob_ref, etc.)
        # excluding the top-level system_prompt_ref/tools_schema_ref already counted above.
        already = set(span_seen)
        for ref in _collect_payload_blob_refs(payload):
            sha = _strip_sha_prefix(ref)
            if sha and sha in blob_map and sha not in already:
                already.add(sha)
                ref_counts[sha] += 1
                logical_raw_bytes += blob_map[sha][0]

    referenced_unique_raw = sum(blob_map[sha][0] for sha in ref_counts)
    referenced_unique_gz = sum(blob_map[sha][1] for sha in ref_counts)
    all_unique_raw = sum(v[0] for v in blob_map.values())
    all_unique_gz = sum(v[1] for v in blob_map.values())

    traj_ids = [r["trajectory_id"] for r in store.db.execute("SELECT trajectory_id FROM trajectories").fetchall()]
    t0 = perf_counter()
    cards = (
        triage_trajectories(store, trajectory_ids=traj_ids, limit=len(traj_ids))
        if traj_ids
        else []
    )
    full_triage_ms = round((perf_counter() - t0) * 1000.0, 2)

    return {
        "trajectory_count": len(traj_ids),
        "span_count": len(span_rows),
        "unique_blobs_total": len(blob_map),
        "referenced_blob_links": sum(ref_counts.values()),
        "referenced_unique_blobs": len(ref_counts),
        "system_prompt_dedup": {
            "total_refs": sys_refs,
            "unique_blobs": len(sys_unique),
            "dedup_rate_pct": round((1 - len(sys_unique) / sys_refs) * 100.0, 2) if sys_refs else 0.0,
        },
        "tools_schema_dedup": {
            "total_refs": tool_refs,
            "unique_blobs": len(tool_unique),
            "dedup_rate_pct": round((1 - len(tool_unique) / tool_refs) * 100.0, 2) if tool_refs else 0.0,
        },
        "storage_bytes": {
            "logical_referenced_raw_bytes": logical_raw_bytes,
            "dedup_unique_raw_bytes": referenced_unique_raw,
            "dedup_plus_zlib_disk_bytes": referenced_unique_gz,
            "all_blobs_raw_bytes": all_unique_raw,
            "all_blobs_zlib_bytes": all_unique_gz,
            "dedup_savings_pct": round((1 - referenced_unique_raw / logical_raw_bytes) * 100.0, 2)
            if logical_raw_bytes
            else 0.0,
            "total_storage_reduction_pct": round((1 - referenced_unique_gz / logical_raw_bytes) * 100.0, 2)
            if logical_raw_bytes
            else 0.0,
        },
        "triage_benchmark": {
            "trajectories_scanned": len(cards),
            "total_ms": full_triage_ms,
            "ms_per_trajectory": round(full_triage_ms / len(cards), 3) if cards else 0.0,
            "trajectories_with_spin_loops": sum(1 for c in cards if c.spin_loops),
            "trajectories_with_context_jumps": sum(1 for c in cards if c.context_jumps),
        },
    }


def build_report(store_dir: Path | None = None, *, hard_groups: Sequence[str] = ("virgo-hard/v1",)) -> dict[str, Any]:
    resolved = resolve_store_dir(store_dir)
    with AgentEvalStore(resolved) as store:
        return {
            "store_dir": str(resolved),
            "exp_extensions": analyze_extension_pruning(store),
            "exp_orch_ab": analyze_orch_ab(store),
            "exp_hard": {g: analyze_hard_group(store, group_name=g) for g in hard_groups},
            "agenteval_self": analyze_agenteval_storage_and_triage(store),
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store-dir", type=Path, default=None)
    parser.add_argument("--hard-group", action="append", default=[])
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    groups = tuple(args.hard_group) if args.hard_group else ("virgo-hard/v1",)
    report = build_report(args.store_dir, hard_groups=groups)
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
