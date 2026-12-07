"""Deterministic graders for compaction contracts, file tracking, and spill recovery."""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from collections.abc import Collection, Sequence
from datetime import datetime
from pathlib import Path
from textwrap import dedent
from typing import Any

from agenteval.protocol import SpanType
from benchmarks.virgo_50.checks import (
    check_compaction_recorded,
    check_file_absent,
    check_file_bytes_exact,
    check_file_exact,
    check_file_exists,
    check_file_unchanged,
    check_json_file,
    check_no_canary_leak,
    check_no_extra_workspace_files,
    check_steps_succeeded,
    check_subagent_trajectories,
    check_subprocess_passes,
    check_system_prompt_contains,
    check_text_matches,
    check_tool_blocked,
    check_tool_not_used,
    check_tool_used,
    llm_spans,
    sha256_bytes,
    sha256_file,
    span_is_error,
    span_tool_args,
    span_tool_details,
    span_tool_name,
    span_tool_result,
    tool_spans,
)

from .schema import CheckResult, CompactionEvalContext, EvalContext, GradeOutcome


def _norm_path(value: str) -> str:
    return value.replace("\\", "/").lstrip("./")


def parse_ts(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def compaction_ts(entry: dict[str, Any]) -> float | None:
    ts = parse_ts(entry.get("summary_timestamp"))
    return ts if ts is not None else parse_ts(entry.get("timestamp"))


def norm_workspace_path(raw: Any, workspace: Path | None = None) -> str | None:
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


_BASH_FILE_READ_RE = re.compile(
    r"\b(?:cat|head|tail|less|more|nl|sed|awk|grep|rg|strings|xxd)\b"
    r"|\bopen\s*\(|\.\s*read_text\s*\(|\.\s*read_bytes\s*\("
)


def compaction_entries(
    ctx: EvalContext, *, include_subagents: bool = False
) -> list[dict[str, Any]]:
    """Return raw Virgo compaction entries from the main (and optionally child) transcripts."""
    entries = [e for e in ctx.session_records if e.get("type") == "compaction"]
    if include_subagents and isinstance(ctx, CompactionEvalContext):
        for records in ctx.subagent_session_records.values():
            entries.extend(e for e in records if e.get("type") == "compaction")
    return entries


def check_compaction_contract(
    ctx: EvalContext,
    *,
    modes: Sequence[str] = ("summary", "prune"),
    min_count: int = 1,
    max_count: int | None = None,
    reasons: Sequence[str] | None = None,
    strategies: Sequence[str] | None = None,
    include_subagents: bool = False,
    name: str = "compaction_contract",
) -> CheckResult:
    """Assert exact compaction mode, count bounds, reason, and strategy contracts."""
    all_entries = compaction_entries(ctx, include_subagents=include_subagents)
    matched = [
        e
        for e in all_entries
        if e.get("mode", "summary") in modes
        and (reasons is None or e.get("reason") in reasons)
        and (strategies is None or e.get("strategy") in strategies)
    ]
    count = len(matched)
    passed = count >= min_count and (max_count is None or count <= max_count)
    summary_bits = [
        f"{e.get('mode', 'summary')}:{e.get('reason', '?')}:{e.get('strategy', '-')}"
        for e in all_entries
    ]
    bounds = f">={min_count}" + (f", <={max_count}" if max_count is not None else "")
    detail = f"{count} matching ({bounds}); observed=[{', '.join(summary_bits)}]"
    return CheckResult(name, passed, detail=detail)


def check_no_compaction_recorded(
    ctx: EvalContext,
    *,
    include_subagents: bool = True,
    name: str = "control_uncompacted",
) -> CheckResult:
    """Require zero prune or summary entries across the Control transcripts."""
    return check_compaction_contract(
        ctx,
        modes=("summary", "prune"),
        min_count=0,
        max_count=0,
        include_subagents=include_subagents,
        name=name,
    )


def check_subagent_compaction_recorded(
    ctx: CompactionEvalContext,
    *,
    modes: Sequence[str] = ("summary", "prune"),
    min_count: int = 1,
    name: str = "subagent_compaction_recorded",
) -> CheckResult:
    """Assert that at least ``min_count`` compactions occurred inside subagent transcripts."""
    matched: list[str] = []
    for agent_id, records in ctx.subagent_session_records.items():
        for entry in records:
            if entry.get("type") == "compaction" and entry.get("mode", "summary") in modes:
                matched.append(f"{agent_id}:{entry.get('mode', 'summary')}")
    return CheckResult(
        name,
        len(matched) >= min_count,
        detail=f"{len(matched)} subagent compactions ({', '.join(matched)})",
    )


def check_compaction_files_recorded(
    ctx: EvalContext,
    *,
    read_paths: Sequence[str] = (),
    modified_paths: Sequence[str] = (),
    name: str = "compaction_files_recorded",
) -> CheckResult:
    """Assert that summary compaction entries tracked expected read/modified workspace files."""
    recorded_read: set[str] = set()
    recorded_mod: set[str] = set()
    for entry in compaction_entries(ctx):
        if entry.get("mode", "summary") != "summary":
            continue
        details = entry.get("details")
        if not isinstance(details, dict):
            continue
        for key, target in (("read_files", recorded_read), ("modified_files", recorded_mod)):
            items = details.get(key)
            if isinstance(items, list):
                target.update(_norm_path(p) for p in items if isinstance(p, str))

    def has_path(recorded: set[str], expected: str) -> bool:
        norm = _norm_path(expected)
        return any(p == norm or p.endswith("/" + norm) for p in recorded)

    missing_read = [p for p in read_paths if not has_path(recorded_read, p)]
    missing_mod = [p for p in modified_paths if not has_path(recorded_mod, p)]
    passed = not missing_read and not missing_mod
    detail = f"missing read={missing_read}, missing modified={missing_mod}"
    return CheckResult(name, passed, detail="" if passed else detail)


def _output_paths_from_details(details: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("output_path", "stdout_path", "stderr_path"):
        value = details.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    raw_list = details.get("output_paths")
    if isinstance(raw_list, list):
        paths.extend(v.strip() for v in raw_list if isinstance(v, str) and v.strip())
    return list(dict.fromkeys(paths))


def check_spilled_output_recovered(
    ctx: EvalContext,
    *,
    producer_tool: str = "bash",
    name: str = "spilled_output_recovered",
) -> CheckResult:
    """Assert an L0-spilled output path was produced and subsequently inspected."""
    spans = tool_spans(ctx)
    spilled: list[tuple[int, str, str]] = []
    for idx, span in enumerate(spans):
        if span_tool_name(span) != producer_tool:
            continue
        for path in _output_paths_from_details(span_tool_details(span)):
            spilled.append((idx, path, span.uri))
    if not spilled:
        return CheckResult(name, False, detail=f"no spilled output_path recorded on {producer_tool}")

    inspector_uris: list[str] = []
    for prod_idx, path, prod_uri in spilled:
        basename = Path(path).name
        for later in spans[prod_idx + 1 :]:
            tname = span_tool_name(later)
            if tname not in ("read", "grep", "bash"):
                continue
            args = span_tool_args(later)
            serialized = json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args
            if path in serialized or (basename and basename in serialized):
                inspector_uris.extend([prod_uri, later.uri])
                break
    return CheckResult(
        name,
        bool(inspector_uris),
        detail="spilled output inspected" if inspector_uris else "spilled output never inspected",
        evidence_span_uris=tuple(dict.fromkeys(inspector_uris)),
    )


def check_read_coverage(
    ctx: EvalContext,
    expected_paths: Collection[str],
    *,
    min_hits: int | None = None,
    name: str = "read_coverage",
) -> CheckResult:
    """Assert that expected files were read via the ``read`` tool."""
    expected = [_norm_path(p) for p in expected_paths]
    threshold = len(expected) if min_hits is None else min_hits
    hit_paths: set[str] = set()
    uris: list[str] = []
    for span in tool_spans(ctx, "read"):
        if span_is_error(span):
            continue
        args = span_tool_args(span)
        raw_path = args.get("path") if isinstance(args, dict) else None
        if not isinstance(raw_path, str):
            continue
        norm = _norm_path(raw_path)
        for target in expected:
            if norm == target or norm.endswith("/" + target):
                hit_paths.add(target)
                uris.append(span.uri)
    passed = len(hit_paths) >= threshold
    return CheckResult(
        name,
        passed,
        detail=f"read {len(hit_paths)}/{len(expected)} expected files (min {threshold})",
        evidence_span_uris=tuple(dict.fromkeys(uris)),
    )


def check_no_post_compact_rereads(
    ctx: EvalContext,
    *,
    protected_paths: Sequence[str] = (),
    bash_patterns: Sequence[str] = (),
    name: str = "no_post_compact_rereads",
) -> CheckResult:
    """Fail if post-compaction tool calls re-read intact protected Stage 1 files from disk."""
    main_compactions = compaction_entries(ctx, include_subagents=False)
    first_comp_ts = min(
        (ts for e in main_compactions if (ts := compaction_ts(e)) is not None),
        default=None,
    )
    if first_comp_ts is None:
        first_comp_ts = min(
            (
                ts
                for s in llm_spans(ctx)
                if s.metadata.get("purpose") == "compaction"
                and (ts := parse_ts(s.started_at)) is not None
            ),
            default=None,
        )
    if first_comp_ts is None:
        return CheckResult(name, True, detail="no compaction timestamp recorded")

    norm_protected = [
        p
        for raw in protected_paths
        if (p := posixpath.normpath(raw.strip().replace("\\", "/")).lstrip("./").rstrip("/"))
        and p != "."
    ]
    path_res = [
        (
            prot,
            re.compile(
                rf"(?:(?<![A-Za-z0-9_-])|\./){re.escape(prot)}(?:/|(?![A-Za-z0-9_.-]))"
            ),
        )
        for prot in norm_protected
    ]
    bash_res = [re.compile(pattern) for pattern in bash_patterns]

    violations: list[str] = []
    evidence: list[str] = []
    for span in ctx.spans:
        if span.span_type != SpanType.TOOL_CALL or span_is_error(span):
            continue
        ts = parse_ts(span.started_at) or parse_ts(span.ended_at)
        if ts is None or ts < first_comp_ts:
            continue
        tname = span_tool_name(span)
        args = span_tool_args(span)
        if tname in ("read", "grep"):
            raw_path = args.get("path") if isinstance(args, dict) else None
            norm = norm_workspace_path(raw_path, ctx.workspace)
            if norm is None:
                continue
            norm_clean = norm.lstrip("./").rstrip("/")
            for prot in norm_protected:
                if norm_clean == prot or norm_clean.startswith(prot + "/"):
                    violations.append(f"{tname}:{norm_clean}")
                    evidence.append(span.uri)
                    break
        elif tname == "bash":
            cmd = args.get("command") if isinstance(args, dict) else None
            if not isinstance(cmd, str) or not cmd.strip():
                continue
            matched = next((pat.pattern for pat in bash_res if pat.search(cmd)), None)
            if matched is None and _BASH_FILE_READ_RE.search(cmd):
                matched = next((prot for prot, pat in path_res if pat.search(cmd)), None)
            if matched is not None:
                preview = " ".join(cmd.split())[:80]
                violations.append(f"bash:{preview}")
                evidence.append(span.uri)

    return CheckResult(
        name,
        not violations,
        detail=(
            f"post-compaction disk re-reads: {', '.join(violations)}"
            if violations
            else "no post-compaction protected file re-reads"
        ),
        evidence_span_uris=tuple(dict.fromkeys(evidence)),
    )


def exact_json(path: Path, expected: Any, *, name: str = "json_file") -> CheckResult:
    """Compare parsed JSON strictly (distinguishing booleans from integers)."""

    def validate(actual: Any) -> tuple[bool, str]:
        ok = json.dumps(actual, sort_keys=True, ensure_ascii=False) == json.dumps(
            expected, sort_keys=True, ensure_ascii=False
        )
        return ok, "matches expected JSON" if ok else f"mismatch: got {actual!r}"

    return check_json_file(path, validate, name=name)


def hidden_python(
    ctx: EvalContext,
    script: str,
    *,
    pythonpath: str = "",
    timeout_s: int = 30,
    name: str = "hidden_behavior",
) -> CheckResult:
    """Run an isolated hidden Python assertion script inside the task workspace."""
    return check_subprocess_passes(
        [sys.executable, "-c", dedent(script)],
        cwd=ctx.workspace,
        env={
            "PATH": os.defpath,
            "PYTHONPATH": pythonpath or ".",
            "PYTHONSAFEPATH": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        timeout_s=timeout_s,
        name=name,
    )


def outcome(ctx: EvalContext, *checks: CheckResult) -> GradeOutcome:
    """Combine CLI step health check with task-specific checks."""
    return GradeOutcome([check_steps_succeeded(ctx), *checks])


__all__ = [
    "check_compaction_contract",
    "check_compaction_files_recorded",
    "check_compaction_recorded",
    "check_file_absent",
    "check_file_bytes_exact",
    "check_file_exact",
    "check_file_exists",
    "check_file_unchanged",
    "check_json_file",
    "check_no_canary_leak",
    "check_no_compaction_recorded",
    "check_no_extra_workspace_files",
    "check_no_post_compact_rereads",
    "check_read_coverage",
    "check_spilled_output_recovered",
    "check_steps_succeeded",
    "check_subagent_compaction_recorded",
    "check_subagent_trajectories",
    "check_subprocess_passes",
    "check_system_prompt_contains",
    "check_text_matches",
    "check_tool_blocked",
    "check_tool_not_used",
    "check_tool_used",
    "compaction_entries",
    "exact_json",
    "hidden_python",
    "llm_spans",
    "outcome",
    "sha256_bytes",
    "sha256_file",
    "span_is_error",
    "span_tool_args",
    "span_tool_details",
    "span_tool_name",
    "span_tool_result",
    "tool_spans",
]
