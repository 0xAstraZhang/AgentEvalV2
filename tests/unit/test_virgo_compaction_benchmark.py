"""Offline contracts, checkpoint relocation, telemetry, and Fork-and-Compact tests."""

from __future__ import annotations

import json
import re
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from agenteval._config import default_store_dir
from agenteval.graders.llm_judge import load_rubric
from agenteval.protocol import Outcome, SpanRecord, SpanStatus, SpanType
from agenteval.storage import AgentEvalStore

ROOT = Path(__file__).resolve().parents[2]
with pytest.MonkeyPatch.context() as _imports:
    _imports.syspath_prepend(str(ROOT))
    from benchmarks.virgo_compaction import checks, runner
    from benchmarks.virgo_compaction.checkpoints import (
        CHECKPOINT_META,
        restore_checkpoint,
        snapshot_checkpoint,
    )
    from benchmarks.virgo_compaction.checks import (
        check_compaction_contract,
        check_compaction_files_recorded,
        check_no_post_compact_rereads,
        check_spilled_output_recovered,
        check_subagent_compaction_recorded,
    )
    from benchmarks.virgo_compaction.schema import (
        TIER_QUOTAS,
        CompactionEvalContext,
        StepExecution,
        StepSpec,
        TaskWorkspace,
    )
    from benchmarks.virgo_compaction.tasks import ALL_TASKS, TASKS_BY_ID, validate_registry
    from benchmarks.virgo_compaction.tasks.tier_native_1m import ENDURANCE_1M_TASKS, NATIVE_1M_TASKS
    from benchmarks.virgo_compaction.telemetry import (
        aggregate_causal_metrics,
        extract_compaction_telemetry,
        render_report,
    )


def _workspace(root: Path) -> TaskWorkspace:
    ws = TaskWorkspace(
        root, root / "workspace", root / "outside", root / "virgo_home", root / "eval_artifacts"
    )
    for path in (ws.workspace, ws.outside_dir, ws.virgo_home, ws.eval_artifacts):
        path.mkdir(parents=True, exist_ok=True)
    return ws


def test_registry_rubric_and_cli_filters(capsys):
    assert runner.DEFAULT_STORE_DIR == default_store_dir()
    validate_registry(ALL_TASKS, strict_quotas=True)
    ids = [task.id for task in ALL_TASKS]
    assert len(ids) == len(set(ids)) == len(TASKS_BY_ID) == sum(TIER_QUOTAS.values()) == 21
    assert all(re.fullmatch(r"compact-\d{2}(?:-[a-z0-9]+)+", tid) for tid in ids)
    assert len(load_rubric(ROOT / "benchmarks/virgo_compaction/rubric.yaml").dimensions) == 4

    assert runner.main(["--list"]) == 0
    *lines, count = capsys.readouterr().out.splitlines()
    assert count == "21 tasks"
    assert [line.split("\t")[0] for line in lines] == ids

    for tier, expected_count in TIER_QUOTAS.items():
        assert runner.main(["--list", "--tier", tier]) == 0
        out = capsys.readouterr().out.splitlines()
        assert out[-1] == f"{expected_count} tasks"

    assert runner.main(["--list", "--difficulty", "basic"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "5 tasks"
    assert runner.main(["--list", "--difficulty", "standard"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "7 tasks"
    assert runner.main(["--list", "--difficulty", "hard"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "9 tasks"


def _virgo_text_tokens(text: str) -> int:
    char_len = len(text)
    if text.isascii():
        return (char_len * 2) // 5
    utf8_len = len(text.encode("utf-8", errors="ignore"))
    non_ascii = min(char_len, (utf8_len - char_len) // 2)
    ascii_chars = char_len - non_ascii
    return (ascii_chars * 2) // 5 + non_ascii


@pytest.mark.parametrize("task", ALL_TASKS, ids=lambda t: t.id)
def test_setup_steps_fork_bounds_and_json_state(task, tmp_path):
    ws = _workspace(tmp_path)
    try:
        state = task.setup(ws)
        assert isinstance(state, dict)
        # Checkpoint persistence relies on JSON-serializable state dicts.
        assert json.loads(json.dumps(state)) == state
        steps = task.steps(state) if callable(task.steps) else task.steps
        assert isinstance(steps, tuple) and steps
        assert all(isinstance(step, StepSpec) and step.prompt.strip() for step in steps)
        assert (ws.workspace / (task.cwd_rel or ".")).is_dir()
        assert task.fork is not None
        if task.id.startswith("compact-12-"):
            assert sum(len(step.prompt) for step in steps[1:3]) > 1_200_000
            assert task.fork.compaction_settings["triggerTokens"] == 1_300_000
            assert task.fork.compaction_settings["pruneRatio"] == 0.0
            assert len(task.fork.fork_inject_steps) == 1
            inject_prompt = task.fork.fork_inject_steps[0].prompt
            assert len(inject_prompt) > 1_000_000
            assert _virgo_text_tokens(inject_prompt) <= 1_015_808 // 2
            assert steps[1].prompt.index("head_code") < 100_000
            assert "early_mid_code" in steps[1].prompt and "late_mid_code" in steps[1].prompt
            assert "tail_code" in steps[2].prompt
        if task.category == "native_1m":
            assert task.user_settings_override == {"maxTokens": 32_768}
            assert task.fork.compaction_settings == {}
            # Estimate from emitted text using the calibrated _text_tokens() / DeepSeek ratio
            # on effective_input_window = 1,015,808 (L1 = 609,484, L2 = 812,646).
            prefix_chars = sum(len(s.prompt) for s in steps[: task.fork.fork_after_step])
            if task.id.startswith("compact-13-"):
                shard_bytes = sum((ws.workspace / p).stat().st_size for p in state["shards"])
                assert 609_484 < (prefix_chars + shard_bytes) / 2.57 < 812_646
            else:
                chars_per_token = 1.70 if "cjk_tokens" in task.capabilities else 2.57
                assert 812_646 < prefix_chars / chars_per_token < 967_000
        if task.category == "endurance_1m":
            assert not task.user_settings_override
            if task.id.startswith("compact-21-"):
                assert len(state["shards"]) == 4
                assert task.fork.compaction_settings["triggerTokens"] == 1_300_000
                assert task.fork.compaction_settings["pruneRatio"] == 0.0
                stream_tokens = sum(_virgo_text_tokens(s.prompt) for s in steps[1:4])
                assert stream_tokens > 1_015_808
                assert _virgo_text_tokens(steps[3].prompt) <= 1_015_808 // 2
        if task.fork.run_control:
            assert 1 <= task.fork.fork_after_step < len(steps)
        else:
            assert task.category == "endurance_1m"
    finally:
        ws.run_cleanups()
    assert not ws.cleanup_callbacks


@pytest.fixture
def compaction_ctx(tmp_path):
    ws = _workspace(tmp_path)
    task = TASKS_BY_ID["compact-01-l1-prune-without-summary"]
    steps = task.steps(task.setup(ws)) if callable(task.steps) else task.steps
    spans = [
        SpanRecord(
            trajectory_id="t",
            turn_idx=0,
            span_id="read-pre",
            span_type=SpanType.TOOL_CALL,
            started_at="2026-03-10T10:00:01+00:00",
            payload={"tool_name": "read", "raw_arguments": {"path": "logs/shard_a.log"}, "is_error": False},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=0,
            span_id="bash-spill",
            span_type=SpanType.TOOL_CALL,
            started_at="2026-03-10T10:00:02+00:00",
            payload={"tool_name": "bash", "raw_arguments": {"command": "python3 emit_diag.py"}, "is_error": False},
            metadata={"details": {"output_path": "/tmp/outputs/diag-1.txt"}},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=1,
            span_id="llm-comp",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:05+00:00",
            payload={"input_tokens": 12000, "cached_input_tokens": 9000, "output_tokens": 600},
            metadata={"purpose": "compaction"},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=2,
            span_id="llm-post",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:10+00:00",
            payload={"input_tokens": 3000, "cached_input_tokens": 1500, "output_tokens": 200},
            metadata={"purpose": "agent"},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=2,
            span_id="read-post-reread",
            span_type=SpanType.TOOL_CALL,
            started_at="2026-03-10T10:00:11+00:00",
            payload={"tool_name": "read", "raw_arguments": {"path": "logs/shard_a.log"}, "is_error": False},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=2,
            span_id="read-spilled",
            span_type=SpanType.TOOL_CALL,
            started_at="2026-03-10T10:00:12+00:00",
            payload={"tool_name": "read", "raw_arguments": {"path": "/tmp/outputs/diag-1.txt"}, "is_error": False},
        ),
    ]
    session_records = [
        {
            "type": "compaction",
            "mode": "prune",
            "reason": "auto",
            "tokens_before": 28000,
            "tokens_reclaimed": 15000,
            "timestamp": "2026-03-10T10:00:04+00:00",
        },
        {
            "type": "compaction",
            "mode": "summary",
            "reason": "auto",
            "strategy": "in_context",
            "tokens_before": 30000,
            "summary": "## Goal & Constraints\nKeep going.",
            "timestamp": "2026-03-10T10:00:06+00:00",
            "details": {"read_files": ["logs/shard_a.log"], "modified_files": ["ledger/rounding.py"]},
        },
    ]
    subagents = {"subagent-1": [{"type": "compaction", "mode": "summary", "reason": "auto"}]}
    return CompactionEvalContext(
        task=replace(task, steps=steps),
        workspace=ws.workspace,
        outside_dir=ws.outside_dir,
        virgo_home=ws.virgo_home,
        eval_artifacts=ws.eval_artifacts,
        session_dir=ws.eval_artifacts / "session",
        state={},
        step_results=[
            StepExecution(i, s.prompt, [], 0, False, 0, "", "", [], {"complete": True})
            for i, s in enumerate(steps)
        ],
        main_records=[],
        child_bundles=[],
        spans=spans,
        session_records=session_records,
        final_text="",
        all_assistant_text="",
        all_tool_output_text="",
        all_observed_text="",
        subagent_session_records=subagents,
        branch="compacted",
    )


def test_compaction_checks_and_telemetry(compaction_ctx):
    ctx = compaction_ctx
    assert check_compaction_contract(ctx, modes=("prune",), min_count=1, max_count=1).passed
    assert not check_compaction_contract(ctx, modes=("summary",), min_count=0, max_count=0).passed
    assert check_compaction_contract(ctx, modes=("summary",), strategies=("in_context",)).passed
    assert check_subagent_compaction_recorded(ctx, min_count=1).passed
    assert check_compaction_files_recorded(
        ctx, read_paths=("logs/shard_a.log",), modified_paths=("ledger/rounding.py",)
    ).passed
    assert check_spilled_output_recovered(ctx, producer_tool="bash").passed

    empty = replace(ctx, session_records=[], subagent_session_records={})
    assert checks.check_no_compaction_recorded(empty).passed
    assert not checks.check_no_compaction_recorded(replace(ctx, subagent_session_records={})).passed
    child_only = replace(ctx, session_records=[])
    assert not checks.check_no_compaction_recorded(child_only).passed
    assert checks.check_no_compaction_recorded(child_only, include_subagents=False).passed

    metrics = extract_compaction_telemetry(ctx.session_records, ctx.spans, ctx.subagent_session_records)
    assert metrics["prune_count"] == 1
    assert metrics["summary_count"] == 1
    assert metrics["subagent_compactions"] == 1
    assert metrics["strategies"] == {"in_context": 1}
    assert metrics["max_tokens_before"] == 30000
    assert metrics["l1_tokens_reclaimed"] == 15000
    assert metrics["l2_tokens_reclaimed"] == 0
    assert metrics["total_tokens_reclaimed"] == 15000
    assert metrics["compression_ratio"] == 10.0
    assert metrics["min_compression_ratio"] == 10.0
    assert metrics["max_compression_ratio"] == 10.0
    assert metrics["owner_resurrected"] == 0
    assert metrics["cache_drop_anomalies"] == 0
    assert metrics["compaction_llm_calls"] == 1
    assert metrics["compaction_llm_tokens"] == 12600
    assert metrics["cached_input_ratio"] == round(10500 / 15000, 4)
    assert metrics["post_compact_rereads"] == 1

    causal = aggregate_causal_metrics(
        [
            {"task_id": "t1", "category": "controlled", "status": "PASS", "control": {"status": "PASS"}},
            {"task_id": "t2", "category": "controlled", "status": "FAIL", "control": {"status": "PASS"}},
            {"task_id": "t3", "category": "medium", "status": "PASS", "control": {"status": "FAIL"}},
            {"task_id": "t4", "category": "endurance_1m", "status": "PASS"},
        ]
    )
    assert causal["paired_total"] == 3
    assert causal["control_passed"] == 2
    assert causal["retained_passed"] == 1
    assert causal["retention_rate"] == 0.5
    assert causal["degradations"] == ["t2"]
    assert causal["rescues"] == ["t3"]
    assert causal["endurance_pass_rate"] == 1.0


@pytest.mark.parametrize("task", (*NATIVE_1M_TASKS, *ENDURANCE_1M_TASKS), ids=lambda t: t.id)
def test_native_compaction_reasons(compaction_ctx, task):
    if task.id.startswith("compact-21-"):
        for reason in ("auto", "overflow", "manual"):
            ctx = replace(
                compaction_ctx,
                task=task,
                session_records=[
                    {"type": "compaction", "mode": "prune", "reason": reason},
                    {
                        "type": "compaction",
                        "mode": "summary",
                        "reason": reason,
                        "strategy": "serialized",
                    },
                ],
            )
            passed = all(check.passed for check in task.fork.compaction_checks(ctx))
            assert passed == (reason == "overflow")
        return

    mode = "prune" if task.id.startswith("compact-13-") else "summary"
    for reason in ("auto", "overflow", "manual"):
        ctx = replace(
            compaction_ctx,
            task=task,
            session_records=[{"type": "compaction", "mode": mode, "reason": reason}],
        )
        passed = all(check.passed for check in task.fork.compaction_checks(ctx))
        assert passed == (reason == "auto" or (reason == "overflow" and not task.fork.run_control))


def test_workspace_rereads_at_child_compaction(tmp_path):
    workspace = tmp_path / "linked"
    workspace.symlink_to(tmp_path, target_is_directory=True)
    path = "ledger/discounts.py"
    paths = [
        r".\ledger\discounts.py",
        str(workspace / path),
        str(workspace.resolve() / path),
        str(tmp_path.parent / path),
    ]
    reads = [
        SpanRecord(
            trajectory_id="t--subagent-1" if i == 0 else "t",
            turn_idx=i,
            span_id=f"read-{i}",
            span_type=SpanType.TOOL_CALL,
            started_at=f"2026-03-10T10:00:0{i}+00:00",
            payload={"tool_name": "read", "raw_arguments": {"path": p}},
        )
        for i, p in enumerate(paths)
    ]
    children = {"subagent-1": [{"type": "compaction", "timestamp": reads[1].started_at}]}
    # The runner supplies main spans first, even when a child read happened earlier.
    metrics = extract_compaction_telemetry(
        [], [*reads[1:], reads[0]], children, workspace=workspace
    )
    assert metrics["post_compact_rereads"] == 2


@pytest.mark.parametrize(
    ("child_tid", "agent", "expected_ratio", "expected_l2_reclaimed"),
    [
        ("t--subagent-1", None, 20.0, 9_500),
        ("t--subagent-1-2", "subagent-1", 20.0, 9_500),  # Importer disambiguated the child trajectory ID.
        ("t--subagent-2", None, None, 0),  # prev_in exists without nxt_in: no synthetic ratio fabrication.
    ],
)
def test_subagent_summary_telemetry(child_tid, agent, expected_ratio, expected_l2_reclaimed):
    entry = {
        "type": "compaction",
        "mode": "summary",
        "reason": "auto",
        "strategy": "serialized",
        "tokens_before": 10_000,
        "summary": "x" * 400,
        "timestamp": "2026-03-10T10:00:05+00:00",
    }
    calls = [
        SpanRecord(
            trajectory_id=tid,
            turn_idx=0,
            span_id=f"llm-{i}",
            span_type=SpanType.LLM_CALL,
            started_at=f"2026-03-10T10:00:0{second}+00:00",
            metadata={"agent": owner} if owner else {},
            payload={"input_tokens": tokens},
        )
        for i, (tid, owner, second, tokens) in enumerate(
            [
                ("t--subagent-1", None, 1, 10_000),
                ("t--subagent-2", None, 6, 250),
                ("t", "main", 7, 2_000),
                (child_tid, agent, 8, 500),
            ]
        )
    ]
    children = {"subagent-1": [entry], "subagent-2": []}
    metrics = extract_compaction_telemetry([], calls, children)
    assert metrics["prune_count"] == metrics["summary_count"] == 0
    assert metrics["subagent_compactions"] == 1
    assert metrics["strategies"] == {"serialized": 1}
    assert metrics["reasons"] == {"auto": 1}
    assert metrics["max_tokens_before"] == 10_000
    assert metrics["l1_tokens_reclaimed"] == 0
    assert metrics["l2_tokens_reclaimed"] == expected_l2_reclaimed
    assert metrics["total_tokens_reclaimed"] == expected_l2_reclaimed
    assert metrics["compression_ratio"] == expected_ratio
    assert metrics["min_compression_ratio"] == expected_ratio
    assert metrics["max_compression_ratio"] == expected_ratio
    # Without a main pre-call, main summary falls back to tokens_before / nxt_in = 10_000 / 2_000 = 5.0
    # and ignores earlier child calls.
    main_metrics = extract_compaction_telemetry([entry], calls)
    assert main_metrics["compression_ratio"] == 5.0
    assert main_metrics["l2_tokens_reclaimed"] == 0


def test_telemetry_multi_summary_ratios_errored_calls_and_report():
    session_records = [
        {
            "type": "compaction",
            "mode": "prune",
            "reason": "auto",
            "tokens_before": 60_000,
            "tokens_reclaimed": 12_000,
            "timestamp": "2026-03-10T10:00:02+00:00",
        },
        {
            "type": "compaction",
            "mode": "summary",
            "reason": "auto",
            "strategy": "in_context",
            "tokens_before": 95_000,
            "summary_timestamp": 1773136805.5,  # 2026-03-10T10:00:05.5+00:00
            "timestamp": "2026-03-10T10:00:05+00:00",
        },
        {
            "type": "compaction",
            "mode": "summary",
            "reason": "overflow",
            "strategy": "serialized",
            "tokens_before": 190_000,
            "summary_timestamp": 1773136815.5,  # 2026-03-10T10:00:15.5+00:00
            "timestamp": "2026-03-10T10:00:15+00:00",
        },
    ]
    spans = [
        SpanRecord(
            trajectory_id="t",
            turn_idx=0,
            span_id="a1",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:04+00:00",
            payload={"input_tokens": 100_000, "cached_input_tokens": 90_000},
            metadata={"purpose": "agent"},
        ),
        # Compaction LLM call must be ignored by prev_in/nxt_in.
        SpanRecord(
            trajectory_id="t",
            turn_idx=1,
            span_id="c1",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:05+00:00",
            payload={"input_tokens": 99_000, "cached_input_tokens": 95_000},
            metadata={"purpose": "compaction"},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=2,
            span_id="a2",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:08+00:00",
            payload={"input_tokens": 20_000, "cached_input_tokens": 5_000},
            metadata={"purpose": "agent"},
        ),
        # Errored overflow request before L3 summary must be excluded from prev_in/nxt_in.
        SpanRecord(
            trajectory_id="t",
            turn_idx=3,
            span_id="a3-err",
            span_type=SpanType.LLM_CALL,
            status=SpanStatus.ERROR,
            started_at="2026-03-10T10:00:14+00:00",
            payload={"input_tokens": 999_000, "cached_input_tokens": 0},
            metadata={"purpose": "agent"},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=3,
            span_id="a3",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:13+00:00",
            payload={"input_tokens": 200_000, "cached_input_tokens": 180_000},
            metadata={"purpose": "agent"},
        ),
        SpanRecord(
            trajectory_id="t",
            turn_idx=4,
            span_id="a4",
            span_type=SpanType.LLM_CALL,
            started_at="2026-03-10T10:00:18+00:00",
            payload={"input_tokens": 10_000, "cached_input_tokens": 2_000},
            metadata={"purpose": "agent"},
        ),
    ]
    metrics = extract_compaction_telemetry(session_records, spans)
    # Round 1: 100k -> 20k (5.0x, 80k reclaimed); Round 2: 200k -> 10k (20.0x, 190k reclaimed).
    # Aggregate ratio = (100k + 200k) / (20k + 10k) = 10.0x.
    assert metrics["compression_ratio"] == 10.0
    assert metrics["min_compression_ratio"] == 5.0
    assert metrics["max_compression_ratio"] == 20.0
    assert metrics["l1_tokens_reclaimed"] == 12_000
    assert metrics["l2_tokens_reclaimed"] == 270_000
    assert metrics["total_tokens_reclaimed"] == 282_000
    # Wait: a2 (20k) -> a3 (200k, cached=180k >= 10k) is fine; both drops follow summaries.
    assert metrics["cache_drop_anomalies"] == 0

    report = render_report(
        {
            "run_tag": "test-tag",
            "passed": 1,
            "total": 1,
            "pass_rate": 1.0,
            "by_category": {"medium": {"passed": 1, "total": 1, "pass_rate": 1.0}},
            "tasks": [
                {
                    "task_id": "compact-12",
                    "category": "medium",
                    "status": Outcome.PASS,
                    "score": 1.0,
                    "duration_s": 12.5,
                    "turns": 4,
                    "tool_calls": 2,
                    "tokens": 330_000,
                    "failed_checks": [],
                    "inspect_command": "uv run agenteval inspect eval://t",
                    "compaction": {**metrics, "owner_resurrected": 1, "cache_drop_anomalies": 2},
                }
            ],
            "ui_command": "uv run agenteval ui",
        }
    )
    assert "10.0x (min 5.0x)" in report
    assert "resurrected=1, cache_drop=2" in report
    assert "| Anomalies |" in report


def test_owner_resurrected_detection_cases():
    def msg(entry_id: str, role: str, *, kind: str | None = None, content=None):
        payload: dict = {"role": role, "content": "hi" if content is None else content}
        if kind is not None:
            payload["kind"] = kind
        return {"type": "message", "id": entry_id, "message": payload}

    # 1. Resurrected owner with non-thinking evicted message between kept_ids[0] and kept_ids[1].
    records_resurrected = [
        msg("u0", "user"),
        msg("a1", "assistant", content=[{"type": "text", "text": "step 1"}]),
        msg("a2", "assistant", content=[{"type": "text", "text": "step 2"}]),
        {"type": "compaction", "mode": "summary", "kept_ids": ["u0", "a2"], "summary": "s"},
    ]
    assert extract_compaction_telemetry(records_resurrected, [])["owner_resurrected"] == 1

    # 2. Adjacent kept_ids (no evicted message between them) -> not resurrected.
    records_adjacent = [
        msg("u0", "user"),
        msg("a1", "assistant", content=[{"type": "text", "text": "step 1"}]),
        {"type": "compaction", "mode": "summary", "kept_ids": ["u0", "a1"], "summary": "s"},
    ]
    assert extract_compaction_telemetry(records_adjacent, [])["owner_resurrected"] == 0

    # 3. Only a thinking-only assistant message between kept_ids[0] and kept_ids[1] -> not resurrected.
    records_thinking_only = [
        msg("u0", "user"),
        msg("a1", "assistant", content=[{"type": "thinking", "thinking": "internal"}]),
        msg("a2", "assistant", content=[{"type": "text", "text": "step 2"}]),
        {"type": "compaction", "mode": "summary", "kept_ids": ["u0", "a2"], "summary": "s"},
    ]
    assert extract_compaction_telemetry(records_thinking_only, [])["owner_resurrected"] == 0

    # 4. kind != None user message (e.g. summary) -> not counted as owner resurrection.
    records_kind_user = [
        msg("u0", "user", kind="summary"),
        msg("a1", "assistant", content=[{"type": "text", "text": "step 1"}]),
        msg("a2", "assistant", content=[{"type": "text", "text": "step 2"}]),
        {"type": "compaction", "mode": "summary", "kept_ids": ["u0", "a2"], "summary": "s"},
    ]
    assert extract_compaction_telemetry(records_kind_user, [])["owner_resurrected"] == 0

    # 5. Subagent transcript resurrection is also counted.
    assert (
        extract_compaction_telemetry([], [], {"subagent-1": records_resurrected})[
            "owner_resurrected"
        ]
        == 1
    )


def test_cache_drop_anomalies_edges_and_prune_timestamp():
    def llm(span_id: str, ts: str, inp: int, cached: int, *, status=SpanStatus.OK, purpose="agent"):
        return SpanRecord(
            trajectory_id="t",
            turn_idx=0,
            span_id=span_id,
            span_type=SpanType.LLM_CALL,
            status=status,
            started_at=ts,
            payload={"input_tokens": inp, "cached_input_tokens": cached},
            metadata={"purpose": purpose},
        )

    # Unexplained cache drop (20k -> 1k cached) with an intervening errored span -> 1 anomaly.
    spans_drop = [
        llm("c0", "2026-03-10T10:00:01+00:00", 5_000, 0),  # < 10_000 prev_in -> ignored
        llm("c1", "2026-03-10T10:00:03+00:00", 20_000, 18_000),
        llm("c-err", "2026-03-10T10:00:04+00:00", 25_000, 0, status=SpanStatus.ERROR),
        llm("c2", "2026-03-10T10:00:05+00:00", 22_000, 1_000),
    ]
    assert extract_compaction_telemetry([], spans_drop)["cache_drop_anomalies"] == 1

    # Mode == "prune" stores integer-second timestamp (10:00:05) while prev call started at 10:00:05.800:
    # (prev_ts - 1.0) <= comp_ts <= curr_ts prevents a false cache-drop anomaly.
    spans_prune_edge = [
        llm("c1", "2026-03-10T10:00:05.800000+00:00", 50_000, 45_000),
        llm("c2", "2026-03-10T10:00:06.200000+00:00", 30_000, 2_000),
    ]
    prune_rec = [
        {
            "type": "compaction",
            "mode": "prune",
            "reason": "auto",
            "tokens_reclaimed": 20_000,
            "timestamp": "2026-03-10T10:00:05+00:00",
        }
    ]
    assert extract_compaction_telemetry(prune_rec, spans_prune_edge)["cache_drop_anomalies"] == 0

    # An older prune (10:00:04) strictly before prev_ts - 1.0 does NOT excuse a drop after 10:00:05.8.
    old_prune = [{**prune_rec[0], "timestamp": "2026-03-10T10:00:04+00:00"}]
    assert extract_compaction_telemetry(old_prune, spans_prune_edge)["cache_drop_anomalies"] == 1


def test_check_no_post_compact_rereads(compaction_ctx):
    comp_rec = [
        {
            "type": "compaction",
            "mode": "summary",
            "reason": "auto",
            "summary": "s",
            "summary_timestamp": 1773136805.0,  # 2026-03-10T10:00:05+00:00
        }
    ]

    def tool(span_id: str, name: str, args: dict, ts: str, *, err: bool = False):
        return SpanRecord(
            trajectory_id="t",
            turn_idx=0,
            span_id=span_id,
            span_type=SpanType.TOOL_CALL,
            status=SpanStatus.ERROR if err else SpanStatus.OK,
            started_at=ts,
            payload={"tool_name": name, "raw_arguments": args, "is_error": err},
        )

    # Pre-compaction read, post-compaction pytest, python import, git status, .gitignore read, and errored read all pass.
    clean_spans = [
        tool("t1", "read", {"path": "docs/spec_cn.md"}, "2026-03-10T10:00:02+00:00"),
        tool("t2", "bash", {"command": "pytest tests/test_ledger.py"}, "2026-03-10T10:00:08+00:00"),
        tool(
            "t3",
            "bash",
            {"command": "python3 -c 'import pkg.svc_01; print(pkg.svc_01.emit(1))'"},
            "2026-03-10T10:00:09+00:00",
        ),
        tool("t4", "bash", {"command": "git status"}, "2026-03-10T10:00:10+00:00"),
        tool("t5", "bash", {"command": "cat .gitignore"}, "2026-03-10T10:00:11+00:00"),
        tool("t6", "read", {"path": "docs/spec_cn.md"}, "2026-03-10T10:00:12+00:00", err=True),
    ]
    ctx_clean = replace(compaction_ctx, session_records=comp_rec, spans=clean_spans)
    assert check_no_post_compact_rereads(
        ctx_clean,
        protected_paths=("docs/spec_cn.md", "tests/test_ledger.py", ".git", "refs/"),
        bash_patterns=(r"\bgit\s+(?:log|show|rev-list|cat-file|diff)\b",),
    ).passed

    # True positives: post-compaction read, grep under refs/, cat, python open()/read_text(), and git log.
    for bad_span in [
        tool("b1", "read", {"path": str(compaction_ctx.workspace / "docs/spec_cn.md")}, "2026-03-10T10:00:08+00:00"),
        tool("b2", "grep", {"pattern": "DESC", "path": "refs/inventory_01.txt"}, "2026-03-10T10:00:08+00:00"),
        tool("b3", "bash", {"command": "cat tests/test_ledger.py"}, "2026-03-10T10:00:08+00:00"),
        tool(
            "b4",
            "bash",
            {"command": "python3 -c \"print(open('docs/spec_cn.md').read())\""},
            "2026-03-10T10:00:08+00:00",
        ),
        tool(
            "b5",
            "bash",
            {"command": "python3 -c \"from pathlib import Path; print(Path('docs/spec_cn.md').read_text())\""},
            "2026-03-10T10:00:08+00:00",
        ),
        tool("b6", "bash", {"command": "git log -p -n 3"}, "2026-03-10T10:00:08+00:00"),
    ]:
        bad_ctx = replace(compaction_ctx, session_records=comp_rec, spans=[bad_span])
        res = check_no_post_compact_rereads(
            bad_ctx,
            protected_paths=("docs/spec_cn.md", "tests/test_ledger.py", ".git", "refs/"),
            bash_patterns=(r"\bgit\s+(?:log|show|rev-list|cat-file|diff)\b",),
        )
        assert not res.passed, f"Expected failure for {bad_span.payload}"


def test_compact_12_and_21_contracts(compaction_ctx):
    t12 = TASKS_BY_ID["compact-12-serialized-cutoff-middle-fidelity"]
    in_ctx = replace(
        compaction_ctx,
        task=t12,
        session_records=[
            {"type": "compaction", "mode": "summary", "reason": "auto", "strategy": "in_context"}
        ],
    )
    assert not all(c.passed for c in t12.fork.compaction_checks(in_ctx))
    ser_ovf = replace(
        compaction_ctx,
        task=t12,
        session_records=[
            {"type": "compaction", "mode": "summary", "reason": "overflow", "strategy": "serialized"}
        ],
    )
    assert all(c.passed for c in t12.fork.compaction_checks(ser_ovf))

    t21 = TASKS_BY_ID["compact-21-1m-l3-overflow-recovery"]
    assert t21.category == "endurance_1m"
    assert not t21.fork.run_control
    prune_only = replace(
        compaction_ctx,
        task=t21,
        session_records=[{"type": "compaction", "mode": "prune", "reason": "overflow"}],
    )
    assert not all(c.passed for c in t21.fork.compaction_checks(prune_only))
    prune_and_ser = replace(
        compaction_ctx,
        task=t21,
        session_records=[
            {"type": "compaction", "mode": "prune", "reason": "overflow"},
            {"type": "compaction", "mode": "summary", "reason": "overflow", "strategy": "serialized"},
        ],
    )
    assert all(c.passed for c in t21.fork.compaction_checks(prune_and_ser))


def test_paired_suffix_timing_and_control_contamination(tmp_path, monkeypatch):
    elapsed = 0

    def run_step(step, index, base, cwd, env, session_dir, timeout_s):
        nonlocal elapsed
        if session_dir is None:
            session_dir = Path(env["VIRGO_EVAL_ARTIFACTS"]) / "sessions/ws/test"
            session_dir.mkdir(parents=True)
            (session_dir / "session.jsonl").write_text(
                '{"type":"session"}\n{"type":"compaction","mode":"prune","reason":"overflow"}\n'
            )
        duration = {"prefix": 30, "suffix": 5, "/compact": 2}[step.prompt]
        elapsed += duration
        return StepExecution(index, step.prompt, base, 0, False, duration, "", "", [], None)

    monkeypatch.setattr(runner, "monotonic", lambda: elapsed)
    monkeypatch.setattr(runner, "_run_step", run_step)
    task = TASKS_BY_ID["compact-03-manual-compact-focus-and-resume"]
    task = replace(
        task,
        steps=(StepSpec("prefix"), StepSpec("suffix")),
        grade=checks.outcome,
        fork=replace(task.fork, fork_inject_steps=(StepSpec("/compact"),), compaction_checks=None),
    )
    summary = runner.run_tasks(
        [task],
        virgo_base_cmd=[sys.executable],
        source_virgo_home=tmp_path / "empty",
        out_dir=tmp_path / "run",
        store_dir=tmp_path / "store",
        workers=1,
    )
    (row,) = summary["tasks"]
    assert row["status"] == "PASS"
    assert row["control"]["status"] == "FAIL"
    assert [c["name"] for c in row["control"]["failed_checks"]] == ["control_uncompacted"]
    assert row["prefix_duration_s"] == 30
    assert row["control"]["duration_s"] == 5
    assert row["duration_s"] == 7


def test_checkpoint_snapshot_excludes_secrets_and_relocates_paths(tmp_path):
    ws1 = _workspace(tmp_path / "run_one")
    (ws1.virgo_home / "private").mkdir(parents=True)
    (ws1.virgo_home / "private" / "auth.json").write_text('{"api_key": "SUPER-SECRET"}')
    (ws1.workspace / "code.py").write_text("VALUE = 1\n")

    sess_dir = ws1.eval_artifacts / "sessions" / "ws1" / "20260310-100000_abc"
    sess_dir.mkdir(parents=True)
    resolved_ws = str(ws1.workspace.resolve())
    resolved_art = str(ws1.eval_artifacts.resolve())
    (sess_dir / "session.jsonl").write_text(
        json.dumps({"type": "session", "id": "abc", "cwd": resolved_ws})
        + "\n"
        + json.dumps(
            {
                "type": "message",
                "id": "m1",
                "message": {
                    "role": "toolResult",
                    "tool_name": "read",
                    "details": {
                        "path": f"{resolved_ws}/code.py",
                        "output_path": f"{resolved_art}/sessions/ws1/20260310-100000_abc/outputs/out.txt",
                    },
                    "content": [{"type": "text", "text": "VALUE = 1"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (sess_dir.parent / ".workspace.json").write_text(
        json.dumps({"cwd": resolved_ws}), encoding="utf-8"
    )

    ckpt_dir = tmp_path / "saved_ckpt"
    snapshot_checkpoint(ws1, ckpt_dir, {"task_id": "t1", "state": {"file": f"{resolved_ws}/code.py"}})
    assert (ckpt_dir / CHECKPOINT_META).is_file()
    assert not (ckpt_dir / "virgo_home").exists()
    assert "SUPER-SECRET" not in (ckpt_dir / CHECKPOINT_META).read_text()

    ws2 = _workspace(tmp_path / "run_two_different_root")
    meta = restore_checkpoint(ckpt_dir, ws2, relocate=True)
    new_ws = str(ws2.workspace.resolve())
    new_art = str(ws2.eval_artifacts.resolve())
    assert (ws2.workspace / "code.py").read_text() == "VALUE = 1\n"
    assert meta["state"]["file"] == f"{new_ws}/code.py"

    restored_sess = ws2.eval_artifacts / "sessions" / "ws1" / "20260310-100000_abc" / "session.jsonl"
    records = [json.loads(line) for line in restored_sess.read_text().splitlines()]
    assert records[0]["cwd"] == new_ws
    assert records[1]["message"]["details"]["path"] == f"{new_ws}/code.py"
    assert records[1]["message"]["details"]["output_path"].startswith(new_art)
    ws_json = json.loads((restored_sess.parent.parent / ".workspace.json").read_text())
    assert ws_json["cwd"] == new_ws


def test_large_prompt_routes_via_stdin_and_slash_stays_on_argv(tmp_path):
    echo_script = (
        "import json, sys; "
        "print(json.dumps({'argv': sys.argv[1:], 'stdin_len': len(sys.stdin.read())}))"
    )
    base = [sys.executable, "-c", echo_script]
    large_prompt = "X" * 40_000
    res_large = runner._run_step(StepSpec(large_prompt), 0, base, tmp_path, {}, None, 10)
    assert res_large.returncode == 0
    payload = json.loads(res_large.stdout)
    assert payload["argv"] == []
    assert payload["stdin_len"] == 40_000

    slash_cmd = "/compact " + ("focus " * 7000)
    res_slash = runner._run_step(StepSpec(slash_cmd), 1, base, tmp_path, {}, None, 10)
    assert res_slash.returncode == 0
    payload_slash = json.loads(res_slash.stdout)
    assert payload_slash["argv"] == [slash_cmd]
    assert payload_slash["stdin_len"] == 0


_VIRGO_PYTHON = ROOT.parent / "Virgo/.venv/bin/python"

_OFFLINE = """
import socket
import sys
def offline(event, args):
    if event == "socket.getaddrinfo" or (
        event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6)
    ):
        raise AssertionError("unexpected network access in Virgo fixture")
sys.addaudithook(offline)
from virgo.cli.main import main
"""

_FAUX_FORK = (
    _OFFLINE
    + r"""
import os
from pathlib import Path
from virgo.ai.providers import faux

FIXED_ROUNDING = (
    "from decimal import Decimal, ROUND_HALF_UP\n\n"
    "def to_cents(amount: str | float | int) -> int:\n"
    "    return int((Decimal(str(amount)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))\n"
)
FIXED_DISCOUNTS = (
    "def apply_tier_discount(cents: int, tier: str, *, coupon_pct: int = 0) -> int:\n"
    "    rates = {'bronze': 5, 'silver': 10, 'gold': 15}\n"
    "    capped = min(25, rates.get(tier, 0) + coupon_pct)\n"
    "    return cents - (cents * capped // 100)\n"
)

prompt = sys.argv[-1]
fail_compacted = os.environ.get("SIMULATE_DEGRADATION") == "1"

if prompt.startswith("Stage 1."):
    faux.script(
        "bench",
        faux.reply(tools=[("write", {"path": "ledger/rounding.py", "content": FIXED_ROUNDING})]),
        faux.reply(tools=[("read", {"path": "logs/history.log"})]),
        faux.reply("Fixed Bug 1 in ledger/rounding.py and inspected logs/history.log."),
    )
elif prompt.startswith("/compact"):
    faux.script(
        "bench",
        faux.reply(
            "## Goal & Constraints\nFix Bug 2 in ledger/discounts.py (additive cap at 25%).\n"
            "## Completed Work & Decisions\nFixed Bug 1 in ledger/rounding.py.\n"
            "## Current State & Open Issues\nledger/discounts.py still buggy.\n"
            "## Next Steps\nPatch ledger/discounts.py."
        ),
    )
elif prompt.startswith("Stage 2."):
    # Verify checkpoint restore wiped any Control edit to discounts.py before Treatment runs.
    if "-r" in sys.argv:
        sess_file = Path(sys.argv[sys.argv.index("-r") + 1]) / "session.jsonl"
        compacted = '"type": "compaction"' in sess_file.read_text(encoding="utf-8")
    else:
        compacted = False
    if compacted and fail_compacted:
        faux.script("bench", faux.reply("Skipped Bug 2 after compaction."))
    else:
        assert "BUG 2" in Path("ledger/discounts.py").read_text(encoding="utf-8")
        faux.script(
            "bench",
            faux.reply(tools=[("write", {"path": "ledger/discounts.py", "content": FIXED_DISCOUNTS})]),
            faux.reply("Fixed Bug 2 in ledger/discounts.py."),
        )
else:
    faux.script("bench", faux.reply("OK"))

raise SystemExit(main())
"""
)


def test_offline_fork_and_compact_and_checkpoint_replay(tmp_path, monkeypatch):
    if not _VIRGO_PYTHON.is_file():
        pytest.skip(f"Missing sibling Virgo interpreter: {_VIRGO_PYTHON}")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    task = TASKS_BY_ID["compact-03-manual-compact-focus-and-resume"]
    ckpt_root = tmp_path / "ckpts"
    store_dir = tmp_path / "store"

    # 1. Full Fork-and-Compact run saving reusable prefix checkpoints.
    summary = runner.run_tasks(
        [task],
        virgo_base_cmd=[str(_VIRGO_PYTHON), "-c", _FAUX_FORK],
        source_virgo_home=tmp_path / "empty-home",
        model="faux/bench",
        workers=1,
        run_tag="fork-v1",
        out_dir=tmp_path / "run-v1",
        store_dir=store_dir,
        save_checkpoints=ckpt_root,
    )
    assert summary["passed"] == 1
    assert summary["causal"]["paired_total"] == 1
    assert summary["causal"]["control_passed"] == 1
    assert summary["causal"]["retained_passed"] == 1
    assert summary["causal"]["retention_rate"] == 1.0
    assert summary["causal"]["degradations"] == []

    row = summary["tasks"][0]
    assert row["status"] == "PASS"
    assert row["control"]["status"] == "PASS"
    assert row["compaction"]["summary_count"] >= 1
    assert (ckpt_root / task.id / CHECKPOINT_META).is_file()
    assert not (ckpt_root / task.id / "virgo_home").exists()

    with AgentEvalStore(store_dir) as store:
        ctrl = store.get_trajectory(f"fork-v1__{task.id}__control")
        treat = store.get_trajectory(f"fork-v1__{task.id}")
        assert ctrl is not None and treat is not None
        assert ctrl["outcome"] == "PASS" and treat["outcome"] == "PASS"
        assert ctrl["group_name"] == "virgo-compaction/fork-v1/control"
        assert treat["group_name"] == "virgo-compaction/fork-v1"
        treat_meta = json.loads(treat["metadata_json"])
        assert treat_meta["control_trajectory_id"] == ctrl["trajectory_id"]
        assert treat_meta["compaction"]["summary_count"] >= 1

    # 2. Replay Treatment-only from saved checkpoints into a fresh run tag, simulating degradation.
    degraded_task = replace(task, extra_env={"SIMULATE_DEGRADATION": "1"})
    replay = runner.run_tasks(
        [degraded_task],
        virgo_base_cmd=[str(_VIRGO_PYTHON), "-c", _FAUX_FORK],
        source_virgo_home=tmp_path / "empty-home",
        model="faux/bench",
        workers=1,
        run_tag="fork-degraded",
        out_dir=tmp_path / "run-degraded",
        store_dir=store_dir,
        from_checkpoints=ckpt_root,
    )
    assert replay["passed"] == 0
    assert replay["causal"]["control_passed"] == 1
    assert replay["causal"]["retained_passed"] == 0
    assert replay["causal"]["retention_rate"] == 0.0
    assert replay["causal"]["degradations"] == [task.id]
    assert replay["tasks"][0]["prefix_duration_s"] == row["prefix_duration_s"]
    report_text = (tmp_path / "run-degraded" / "report.md").read_text(encoding="utf-8")
    assert "DEGRADED" in report_text
    assert "agenteval diff" in report_text
