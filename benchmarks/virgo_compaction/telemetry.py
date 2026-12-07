"""Compaction telemetry extraction, causal reliability aggregation, and Markdown reporting."""

from __future__ import annotations

import posixpath
from collections import Counter, defaultdict
from collections.abc import Collection, Sequence
from datetime import datetime
from operator import itemgetter
from pathlib import Path
from typing import Any

from agenteval.protocol import Outcome, SpanRecord, SpanType

from .checks import span_is_error, span_tool_args, span_tool_name


def _parse_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def _compaction_ts(entry: dict[str, Any]) -> float | None:
    ts = _parse_ts(entry.get("summary_timestamp"))
    return ts if ts is not None else _parse_ts(entry.get("timestamp"))


def _call_agent(call: SpanRecord, child_ids: Collection[str]) -> str:
    for agent_id in child_ids:
        if call.trajectory_id.endswith(f"--{agent_id}"):
            return agent_id
    # The importer also records the agent when it disambiguates a child trajectory ID.
    if agent := call.metadata.get("agent"):
        return agent
    _, separator, suffix = call.trajectory_id.rpartition("--")
    return suffix if separator and suffix.startswith("subagent-") else "main"


def _norm_read_path(args: Any, workspace: Path | None = None) -> str | None:
    if not isinstance(args, dict):
        return None
    raw = args.get("path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    path = posixpath.normpath(raw.strip().replace("\\", "/"))
    if workspace is not None:
        prefixes = {
            str(root).replace("\\", "/").rstrip("/") + "/"
            for root in (workspace, workspace.resolve())
        }
        for prefix in sorted(prefixes, key=len, reverse=True):
            if path.startswith(prefix):
                return path[len(prefix) :]
    return path.lstrip("/")


def extract_compaction_telemetry(
    session_records: Sequence[dict[str, Any]],
    spans: Sequence[SpanRecord],
    subagent_records: dict[str, list[dict[str, Any]]] | None = None,
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Extract structured compaction, cache, and post-compaction re-read metrics."""
    children = subagent_records or {}
    sessions = {"main": session_records, **children}
    entries = [
        (agent, e)
        for agent, records in sessions.items()
        for e in records
        if e.get("type") == "compaction"
    ]
    main_compactions = [e for agent, e in entries if agent == "main"]
    sub_compactions = [e for agent, e in entries if agent != "main"]
    all_compactions = [*main_compactions, *sub_compactions]

    prune_count = sum(e.get("mode", "summary") == "prune" for e in main_compactions)
    summary_count = sum(e.get("mode", "summary") == "summary" for e in main_compactions)
    strategies = Counter(
        str(e["strategy"])
        for e in all_compactions
        if e.get("mode", "summary") == "summary" and e.get("strategy")
    )
    reasons = Counter(str(e["reason"]) for e in all_compactions if e.get("reason"))

    tokens_before_values = [
        int(e["tokens_before"])
        for e in all_compactions
        if isinstance(e.get("tokens_before"), int) and e["tokens_before"] > 0
    ]
    reclaimed_values = [
        int(e["tokens_reclaimed"])
        for e in all_compactions
        if isinstance(e.get("tokens_reclaimed"), int) and e["tokens_reclaimed"] >= 0
    ]

    llm_calls = [s for s in spans if s.span_type == SpanType.LLM_CALL]
    comp_llm_calls = [s for s in llm_calls if s.metadata.get("purpose") == "compaction"]

    comp_llm_tokens = 0
    for s in comp_llm_calls:
        for k in ("input_tokens", "output_tokens"):
            val = s.payload.get(k)
            if isinstance(val, int) and val >= 0:
                comp_llm_tokens += val

    total_in = 0
    cached_in = 0
    for s in llm_calls:
        inp = s.payload.get("input_tokens")
        cached = s.payload.get("cached_input_tokens")
        if isinstance(inp, int) and inp >= 0:
            total_in += inp
        if isinstance(cached, int) and cached >= 0:
            cached_in += cached
    cached_ratio = round(cached_in / total_in, 4) if total_in > 0 else None

    # Pair each summary with the next agent call in its own transcript.
    agent_inputs: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for call in llm_calls:
        if call.metadata.get("purpose", "agent") != "agent":
            continue
        ts = _parse_ts(call.started_at)
        tokens = call.payload.get("input_tokens")
        if ts is None or not isinstance(tokens, int) or tokens <= 0:
            continue
        agent_inputs[_call_agent(call, children)].append((ts, tokens))
    for inputs in agent_inputs.values():
        inputs.sort(key=itemgetter(0))

    ratios: list[float] = []
    for agent, entry in entries:
        before = entry.get("tokens_before")
        if entry.get("mode", "summary") != "summary" or not isinstance(before, int) or before <= 0:
            continue
        comp_ts = _compaction_ts(entry)
        after_in: int | None = None
        if comp_ts is not None:
            after_in = next((tokens for ts, tokens in agent_inputs[agent] if ts >= comp_ts), None)
        if after_in is None and isinstance(entry.get("summary"), str) and entry["summary"]:
            after_in = max(1, len(entry["summary"]) // 4)
        if after_in and after_in > 0:
            ratios.append(before / after_in)

    # Observational metric: count post-compaction `read` calls targeting already-read files.
    first_comp_ts: float | None = None
    for compactions in (main_compactions, sub_compactions):
        first_comp_ts = min(
            (ts for e in compactions if (ts := _compaction_ts(e)) is not None), default=None
        )
        if first_comp_ts is not None:
            break
    else:
        first_comp_ts = min(
            (ts for s in comp_llm_calls if (ts := _parse_ts(s.started_at)) is not None),
            default=None,
        )

    pre_reads: set[str] = set()
    post_reads: list[str] = []
    if first_comp_ts is not None:
        for s in spans:
            if s.span_type != SpanType.TOOL_CALL or span_tool_name(s) != "read" or span_is_error(s):
                continue
            path = _norm_read_path(span_tool_args(s), workspace)
            ts = _parse_ts(s.started_at) or _parse_ts(s.ended_at)
            if path is None or ts is None:
                continue
            if ts < first_comp_ts:
                pre_reads.add(path)
            else:
                post_reads.append(path)

    return {
        "prune_count": prune_count,
        "summary_count": summary_count,
        "subagent_compactions": len(sub_compactions),
        "strategies": dict(strategies),
        "reasons": dict(reasons),
        "max_tokens_before": max(tokens_before_values) if tokens_before_values else None,
        "total_tokens_reclaimed": sum(reclaimed_values),
        "compression_ratio": round(max(ratios), 2) if ratios else None,
        "compaction_llm_calls": len(comp_llm_calls),
        "compaction_llm_tokens": comp_llm_tokens,
        "cached_input_tokens": cached_in,
        "total_input_tokens": total_in,
        "cached_input_ratio": cached_ratio,
        "post_compact_rereads": sum(path in pre_reads for path in post_reads),
    }


def aggregate_causal_metrics(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Compute Control vs Compacted fidelity retention, degradations, and endurance pass rate."""
    paired = [r for r in rows if isinstance(r.get("control"), dict)]
    control_passed = [r for r in paired if r["control"].get("status") == Outcome.PASS]
    compacted_passed_paired = [r for r in paired if r.get("status") == Outcome.PASS]
    retained = [r for r in control_passed if r.get("status") == Outcome.PASS]
    degradations = [r["task_id"] for r in control_passed if r.get("status") != Outcome.PASS]
    rescues = [
        r["task_id"]
        for r in paired
        if r["control"].get("status") != Outcome.PASS and r.get("status") == Outcome.PASS
    ]

    endurance = [r for r in rows if r.get("category") == "endurance_1m"]
    endurance_passed = sum(r.get("status") == Outcome.PASS for r in endurance)

    return {
        "paired_total": len(paired),
        "control_passed": len(control_passed),
        "control_pass_rate": len(control_passed) / len(paired) if paired else None,
        "compacted_passed": len(compacted_passed_paired),
        "compacted_pass_rate": len(compacted_passed_paired) / len(paired) if paired else None,
        "retained_passed": len(retained),
        "retention_rate": len(retained) / len(control_passed) if control_passed else None,
        "degradations": degradations,
        "rescues": rescues,
        "endurance_total": len(endurance),
        "endurance_passed": endurance_passed,
        "endurance_pass_rate": endurance_passed / len(endurance) if endurance else None,
    }


def render_report(summary: dict[str, Any]) -> str:
    """Render Markdown summary including causal Control vs Compacted table and telemetry."""

    def cell(value: Any) -> str:
        return str(value).replace("|", r"\|").replace("\n", "<br>")

    def pct(value: float | None) -> str:
        return f"{value:.1%}" if isinstance(value, (int, float)) else "n/a"

    header_meta = f"Passed {summary['passed']}/{summary['total']} ({summary['pass_rate']:.1%})."
    if summary.get("group_name"):
        header_meta += f" Group: `{summary['group_name']}`."
    if summary.get("control_group_name"):
        header_meta += f" Control group: `{summary['control_group_name']}`."

    lines = [
        f"# Virgo Compaction Suite · {summary['run_tag']}",
        "",
        header_meta,
        "",
    ]

    causal = summary.get("causal") or {}
    if causal.get("paired_total"):
        lines += [
            "## Causal Reliability (Control vs Compacted)",
            "",
            f"- **Control Pass Rate**: {causal['control_passed']}/{causal['paired_total']} ({pct(causal['control_pass_rate'])})",
            f"- **Compacted Pass Rate**: {causal['compacted_passed']}/{causal['paired_total']} ({pct(causal['compacted_pass_rate'])})",
            f"- **Fidelity Retention (Compacted PASS among Control PASS)**: {causal['retained_passed']}/{causal['control_passed']} ({pct(causal['retention_rate'])})",
            f"- **Degradations (Control PASS -> Compacted FAIL)**: {', '.join(causal['degradations']) or 'none'}",
            f"- **Rescues (Control FAIL -> Compacted PASS)**: {', '.join(causal['rescues']) or 'none'}",
        ]
        if causal.get("endurance_total"):
            lines.append(
                f"- **Endurance (>1M physical window)**: {causal['endurance_passed']}/{causal['endurance_total']} ({pct(causal['endurance_pass_rate'])})"
            )
        lines.append("")

    lines += [
        "## Pass Rate by Tier",
        "",
        "| Tier | Passed | Total | Pass rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for tier, group in summary["by_category"].items():
        lines.append(f"| {tier} | {group['passed']} | {group['total']} | {group['pass_rate']:.1%} |")

    lines += [
        "",
        "## Task Results",
        "",
        "| Task | Status | Score | Seconds | Turns | Tool calls | Tokens | Failed checks |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in summary["tasks"]:
        failures = "\n".join(f"{c['name']} — {c['detail']}" for c in row["failed_checks"])
        tokens = row["tokens"] if row["tokens"] is not None else "unknown"
        lines.append(
            f"| {cell(row['task_id'])} | {row['status']} | {row['score']:.4f} | {row['duration_s']:.2f} | "
            f"{row['turns']} | {row['tool_calls']} | {tokens} | {cell(failures)} |"
        )

    lines += [
        "",
        "## Compaction Telemetry & Paired Delta",
        "",
        "| Task | Tier | Control | Compacted | Delta | Prunes | Summaries | Subagent | Strategies | Peak Tokens | Reclaimed | Ratio | Cache Hit | Re-reads |",
        "| --- | --- | --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    diff_cmds: list[str] = []
    for row in summary["tasks"]:
        ctrl = row.get("control")
        ctrl_status = ctrl["status"] if isinstance(ctrl, dict) else "—"
        if isinstance(ctrl, dict):
            if ctrl_status == Outcome.PASS and row["status"] == Outcome.PASS:
                delta = "RETAINED"
            elif ctrl_status == Outcome.PASS and row["status"] != Outcome.PASS:
                delta = "DEGRADED"
                if row.get("diff_command"):
                    diff_cmds.append(row["diff_command"])
            elif ctrl_status != Outcome.PASS and row["status"] == Outcome.PASS:
                delta = "RESCUED"
            else:
                delta = "BOTH_FAIL"
        else:
            delta = "ENDURANCE" if row["category"] == "endurance_1m" else "SINGLE"

        comp = row.get("compaction") or {}
        strat_str = ", ".join(f"{k}:{v}" for k, v in sorted((comp.get("strategies") or {}).items())) or "-"
        peak = comp.get("max_tokens_before")
        ratio = comp.get("compression_ratio")
        lines.append(
            f"| {cell(row['task_id'])} | {row['category']} | {ctrl_status} | {row['status']} | {delta} | "
            f"{comp.get('prune_count', 0)} | {comp.get('summary_count', 0)} | {comp.get('subagent_compactions', 0)} | "
            f"{cell(strat_str)} | {peak if peak is not None else '-'} | {comp.get('total_tokens_reclaimed', 0)} | "
            f"{f'{ratio:.1f}x' if isinstance(ratio, (int, float)) else '-'} | "
            f"{pct(comp.get('cached_input_ratio'))} | {comp.get('post_compact_rereads', 0)} |"
        )

    lines += [
        "",
        "## Inspect the run",
        "",
        "```sh",
        summary["ui_command"],
    ]
    if diff_cmds:
        lines.append("# Diff degraded tasks (Control vs Compacted)")
        lines.extend(diff_cmds)
    lines.extend(row["inspect_command"] for row in summary["tasks"])
    lines += ["```", ""]
    return "\n".join(lines)
