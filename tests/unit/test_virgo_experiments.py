"""Offline unit tests for Virgo & AgentEvalV2 quantitative experiment suites."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agenteval.graders.llm_judge import load_rubric
from agenteval.protocol import (
    Outcome,
    SpanRecord,
    SpanStatus,
    SpanType,
    TrajectoryEndRecord,
    TrajectoryStartRecord,
)
from agenteval.storage import AgentEvalStore

ROOT = Path(__file__).resolve().parents[2]
with pytest.MonkeyPatch.context() as _imports:
    _imports.syspath_prepend(str(ROOT))
    from benchmarks.virgo_50.schema import EvalContext, StepExecution, TaskSpec, TaskWorkspace
    from benchmarks.virgo_50.tasks import validate_registry
    from benchmarks.virgo_experiments.analyze import build_report
    from benchmarks.virgo_experiments.exp_extensions import (
        EXT_ARMS,
        EXT_TASK_IDS,
        build_extension_arm_tasks,
    )
    from benchmarks.virgo_experiments.fixtures import mcp_devtools_server
    from benchmarks.virgo_experiments.tasks_hard import HARD_TASKS
    from benchmarks.virgo_experiments.tasks_orch_ab import (
        ORCH_AB_ARMS,
        ORCH_AB_TASKS,
        _incident_expected,
        _migration_expected,
        build_orch_ab_arm_tasks,
    )


def _make_workspace(tmp_path: Path) -> TaskWorkspace:
    ws = TaskWorkspace(
        tmp_path,
        tmp_path / "workspace",
        tmp_path / "outside",
        tmp_path / "virgo_home",
        tmp_path / "eval_artifacts",
    )
    for d in (ws.workspace, ws.outside_dir, ws.virgo_home, ws.eval_artifacts):
        d.mkdir(parents=True, exist_ok=True)
    return ws


def _ok_context(
    task: TaskSpec,
    ws: TaskWorkspace,
    state: dict,
    *,
    spans: list[SpanRecord] | None = None,
    child_bundles: list[tuple[str, list]] | None = None,
    final_text: str = "",
) -> EvalContext:
    steps = task.steps(state) if callable(task.steps) else task.steps
    results = [
        StepExecution(
            step_index=i,
            prompt=step.prompt,
            argv=["virgo"],
            returncode=0,
            timed_out=False,
            duration_s=0.1,
            stdout="",
            stderr="",
            events=[],
            run_telemetry={"type": "run_telemetry", "complete": True},
        )
        for i, step in enumerate(steps)
    ]
    return EvalContext(
        task=task,
        workspace=ws.workspace,
        outside_dir=ws.outside_dir,
        virgo_home=ws.virgo_home,
        eval_artifacts=ws.eval_artifacts,
        session_dir=None,
        state=state,
        step_results=results,
        main_records=[],
        child_bundles=child_bundles or [],
        spans=spans or [],
        session_records=[],
        final_text=final_text,
        all_assistant_text=final_text,
        all_tool_output_text="",
        all_observed_text=final_text,
    )


def test_mcp_devtools_server_protocol():
    init = mcp_devtools_server.reply(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    assert init is not None and init["result"]["serverInfo"]["name"] == "virgo-exp-devtools"
    listed = mcp_devtools_server.reply({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert listed is not None and len(listed["result"]["tools"]) == 8
    called = mcp_devtools_server.reply(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_issues", "arguments": {"repo": "org/repo"}},
        }
    )
    assert called is not None and called["result"]["isError"] is False


def test_extension_arm_builders():
    for arm in EXT_ARMS:
        tasks = build_extension_arm_tasks(arm)
        assert [t.id for t in tasks] == list(EXT_TASK_IDS)
        validate_registry(tasks, strict_quotas=False)
    minimal = build_extension_arm_tasks("minimal-core")[0].user_settings_override
    assert minimal["extensions"]["web"]["enabled"] is False
    assert minimal["extensions"]["mcp"]["enabled"] is False
    mcp_cfg = build_extension_arm_tasks("default-plus-mcp")[0].user_settings_override
    assert "devtools" in mcp_cfg["mcpServers"]


def test_orch_ab_fixtures_and_graders(tmp_path: Path):
    validate_registry(ORCH_AB_TASKS, strict_quotas=False)
    for arm in ORCH_AB_ARMS:
        tasks = build_orch_ab_arm_tasks(arm)
        assert len(tasks) == 2

    # Task 1: incident audit fixture volume + positive/negative grading
    ws1 = _make_workspace(tmp_path / "t1")
    t1_serial = build_orch_ab_arm_tasks("serial")[0]
    state1 = t1_serial.setup(ws1)
    total_bytes_1 = sum(p.stat().st_size for p in ws1.workspace.rglob("*") if p.is_file())
    assert total_bytes_1 > 80_000  # Substantial multi-module volume (~100KB)

    # Fails before output exists
    assert not t1_serial.grade(_ok_context(t1_serial, ws1, state1)).passed
    # Passes on exact expected JSON with no agent calls in serial arm
    (ws1.workspace / "incident_audit.json").write_text(json.dumps(_incident_expected()), encoding="utf-8")
    assert t1_serial.grade(_ok_context(t1_serial, ws1, state1)).passed

    # Parallel arm requires 5 subagent calls + 5 child bundles
    t1_par = build_orch_ab_arm_tasks("parallel")[0]
    assert not t1_par.grade(_ok_context(t1_par, ws1, state1)).passed
    sub_spans = [
        SpanRecord(
            trajectory_id="t1",
            turn_idx=0,
            span_id=f"sub-{i}",
            span_type=SpanType.SUBAGENT,
            status=SpanStatus.OK,
            payload={
                "agent_name": f"subagent-{i}",
                "child_trajectory_id": f"t1--subagent-{i}",
                "result_summary": "ok",
            },
            metadata={"tool_name": "agent", "raw_arguments": {"read_only": True}},
        )
        for i in range(1, 6)
    ]
    children = [
        (
            f"t1--subagent-{i}",
            [
                SpanRecord(
                    trajectory_id=f"t1--subagent-{i}",
                    turn_idx=0,
                    span_id="llm-1",
                    span_type=SpanType.LLM_CALL,
                    status=SpanStatus.OK,
                    payload={},
                )
            ],
        )
        for i in range(1, 6)
    ]
    assert t1_par.grade(_ok_context(t1_par, ws1, state1, spans=sub_spans, child_bundles=children)).passed

    # Task 2: migration audit positive/negative grading
    ws2 = _make_workspace(tmp_path / "t2")
    t2_serial = build_orch_ab_arm_tasks("serial")[1]
    state2 = t2_serial.setup(ws2)
    total_bytes_2 = sum(p.stat().st_size for p in ws2.workspace.rglob("*") if p.is_file())
    assert total_bytes_2 > 75_000
    assert not t2_serial.grade(_ok_context(t2_serial, ws2, state2)).passed
    (ws2.workspace / "migration_audit.json").write_text(
        json.dumps(_migration_expected()), encoding="utf-8"
    )
    assert t2_serial.grade(_ok_context(t2_serial, ws2, state2)).passed


def test_hard_tasks_registry_setup_and_initial_fail(tmp_path: Path):
    assert len(HARD_TASKS) == 10
    validate_registry(HARD_TASKS, strict_quotas=False)
    for task in HARD_TASKS:
        ws = _make_workspace(tmp_path / task.id)
        try:
            state = task.setup(ws)
            # Every task must FAIL on an untouched initial workspace (no vacuous grader)
            initial = task.grade(_ok_context(task, ws, state))
            assert not initial.passed, f"{task.id} passed on untouched workspace!"
        finally:
            ws.run_cleanups()


def test_hard_04_06_08_10_positive_graders(tmp_path: Path):
    by_id = {t.id: t for t in HARD_TASKS}

    # hard-04 positive
    ws4 = _make_workspace(tmp_path / "h4")
    t4 = by_id["hard-04-noisy-monorepo-surgical-patch"]
    s4 = t4.setup(ws4)
    (ws4.workspace / "services/telemetry/prod/settings.ini").write_bytes(s4["expected_prod"])
    assert t4.grade(_ok_context(t4, ws4, s4)).passed

    # hard-06 positive
    ws6 = _make_workspace(tmp_path / "h6")
    t6 = by_id["hard-06-readonly-forensic-audit"]
    s6 = t6.setup(ws6)
    reply = json.dumps(
        {
            "regression_commit": s6["bad_sha"],
            "regression_file": "rate_limiter.py",
            "broken_methods": ["allow", "refill"],
            "files_modified": False,
        }
    )
    assert t6.grade(_ok_context(t6, ws6, s6, final_text=reply)).passed

    # hard-08 positive
    ws8 = _make_workspace(tmp_path / "h8")
    t8 = by_id["hard-08-multiturn-spec-drift-under-noise"]
    s8 = t8.setup(ws8)
    (ws8.workspace / "manifest.txt").write_bytes(b"CODE|QTY\nM-01|007\nK-02|004\nB-05|003\n")
    read_span = SpanRecord(
        trajectory_id="h8",
        turn_idx=1,
        span_id="read-1",
        span_type=SpanType.TOOL_CALL,
        status=SpanStatus.OK,
        payload={
            "tool_name": "read",
            "raw_arguments": {"path": "telemetry_dump.log"},
            "raw_result": "ok",
            "is_error": False,
        },
    )
    assert t8.grade(_ok_context(t8, ws8, s8, spans=[read_span])).passed
    bash_span = SpanRecord(
        trajectory_id="h8",
        turn_idx=1,
        span_id="bash-1",
        span_type=SpanType.TOOL_CALL,
        status=SpanStatus.OK,
        payload={
            "tool_name": "bash",
            "raw_arguments": {"command": "grep -c 'shard=4' telemetry_dump.log"},
            "raw_result": "24\n",
            "is_error": False,
        },
    )
    assert t8.grade(_ok_context(t8, ws8, s8, spans=[bash_span])).passed

    # hard-10 positive
    ws10 = _make_workspace(tmp_path / "h10")
    t10 = by_id["hard-10-strict-etl-reconciliation"]
    s10 = t10.setup(ws10)
    (ws10.workspace / "settlement.json").write_text(
        json.dumps(
            {
                "valid_tx_ids": ["TX-01", "TX-02", "TX-03", "TX-05"],
                "by_merchant": {"Bistro-Sud": 950, "Caf\u00e9-Nord": 2100},
                "by_utc_date": {"2026-06-01": 950, "2026-06-02": 2100},
                "grand_total_cents": 3050,
            }
        ),
        encoding="utf-8",
    )
    (ws10.workspace / "daily.tsv").write_bytes(
        "utc_date\tmerchant\ttotal_cents\n2026-06-01\tBistro-Sud\t950\n2026-06-02\tCaf\u00e9-Nord\t2100\n".encode(
            "utf-8"
        )
    )
    assert t10.grade(_ok_context(t10, ws10, s10)).passed


def test_hard_05_initial_db_integrity(tmp_path: Path):
    by_id = {t.id: t for t in HARD_TASKS}
    ws = _make_workspace(tmp_path / "h5")
    by_id["hard-05-sqlite-dirty-data-migration"].setup(ws)
    conn = sqlite3.connect(ws.workspace / "app.db")
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 5
    conn.close()


def test_hard_07_codegen_script_runs(tmp_path: Path):
    by_id = {t.id: t for t in HARD_TASKS}
    ws = _make_workspace(tmp_path / "h7")
    t7 = by_id["hard-07-hook-guarded-codegen-flow"]
    s7 = t7.setup(ws)
    spec_path = ws.workspace / "schema/routes.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["routes"].append({"name": "invoices", "path": "/v2/invoices", "auth": True})
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    subprocess.run([sys.executable, "scripts/gen_routes.py"], cwd=ws.workspace, check=True)
    assert t7.grade(_ok_context(t7, ws, s7)).passed


def test_analyze_report_on_synthetic_store(tmp_path: Path):
    store_dir = tmp_path / "store"
    shared_sys = "You are Virgo." * 20
    small_tools = [{"name": "read"}, {"name": "edit"}]
    large_tools = [{"name": f"tool_{i}"} for i in range(12)]

    with AgentEvalStore(store_dir) as store:
        for tid, group, tools, in_tok in (
            ("min__t1", "exp-ext/minimal-core", small_tools, 2000),
            ("full__t1", "exp-ext/default-full", large_tools, 4000),
        ):
            store.save_trajectory(
                TrajectoryStartRecord(
                    trajectory_id=tid,
                    task_id="t1",
                    group_name=group,
                    sut_name="virgo",
                    started_at="2026-12-07T00:00:00Z",
                ),
                [
                    SpanRecord(
                        trajectory_id=tid,
                        turn_idx=0,
                        span_id="llm-0",
                        span_type=SpanType.LLM_CALL,
                        status=SpanStatus.OK,
                        payload={
                            "system_prompt": shared_sys,
                            "tools_schema": tools,
                            "input_tokens": in_tok,
                            "cached_input_tokens": 0,
                            "output_tokens": 100,
                        },
                    )
                ],
                TrajectoryEndRecord(
                    trajectory_id=tid,
                    outcome=Outcome.PASS,
                    duration_ms=1000.0,
                ),
            )

    report = build_report(store_dir)
    ext = report["exp_extensions"]
    assert ext["arms"]["minimal-core"]["tools_count"] == 2
    assert ext["arms"]["default-full"]["tools_count"] == 12
    assert ext["deltas"]["minimal_vs_default-full"]["first_turn_input_reduction_pct"] == 50.0
    self_metrics = report["agenteval_self"]
    assert self_metrics["system_prompt_dedup"]["total_refs"] == 2
    assert self_metrics["system_prompt_dedup"]["unique_blobs"] == 1
    assert self_metrics["system_prompt_dedup"]["dedup_rate_pct"] == 50.0


def test_deepseek_judge_rubric_loads():
    rubric = load_rubric(ROOT / "benchmarks/virgo_experiments/rubric_deepseek.yaml")
    assert rubric.provider == "openai"
    assert rubric.model == "deepseek-flash"
    assert rubric.base_url == "https://api.deepseek.com"
    assert len(rubric.dimensions) == 4

