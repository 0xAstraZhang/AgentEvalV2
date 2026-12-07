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
from agenteval.protocol import SpanRecord, SpanType
from agenteval.storage import AgentEvalStore

ROOT = Path(__file__).resolve().parents[2]
with pytest.MonkeyPatch.context() as _imports:
    _imports.syspath_prepend(str(ROOT))
    from benchmarks.virgo_compaction import runner
    from benchmarks.virgo_compaction.checkpoints import (
        CHECKPOINT_META,
        restore_checkpoint,
        snapshot_checkpoint,
    )
    from benchmarks.virgo_compaction.checks import (
        check_compaction_contract,
        check_compaction_files_recorded,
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
    from benchmarks.virgo_compaction.telemetry import (
        aggregate_causal_metrics,
        extract_compaction_telemetry,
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
    assert len(ids) == len(set(ids)) == len(TASKS_BY_ID) == sum(TIER_QUOTAS.values()) == 20
    assert all(re.fullmatch(r"compact-\d{2}(?:-[a-z0-9]+)+", tid) for tid in ids)
    assert len(load_rubric(ROOT / "benchmarks/virgo_compaction/rubric.yaml").dimensions) == 4

    assert runner.main(["--list"]) == 0
    *lines, count = capsys.readouterr().out.splitlines()
    assert count == "20 tasks"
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
    assert capsys.readouterr().out.splitlines()[-1] == "8 tasks"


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
        if task.fork.run_control:
            assert 1 <= task.fork.fork_after_step < len(steps)
        else:
            assert task.category == "endurance_1m"
    finally:
        ws.run_cleanups()
    assert not ws.cleanup_callbacks


def test_compaction_checks_and_telemetry(tmp_path):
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
    ctx = CompactionEvalContext(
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

    assert check_compaction_contract(ctx, modes=("prune",), min_count=1, max_count=1).passed
    assert not check_compaction_contract(ctx, modes=("summary",), min_count=0, max_count=0).passed
    assert check_compaction_contract(ctx, modes=("summary",), strategies=("in_context",)).passed
    assert check_subagent_compaction_recorded(ctx, min_count=1).passed
    assert check_compaction_files_recorded(
        ctx, read_paths=("logs/shard_a.log",), modified_paths=("ledger/rounding.py",)
    ).passed
    assert check_spilled_output_recovered(ctx, producer_tool="bash").passed

    metrics = extract_compaction_telemetry(session_records, spans, subagents)
    assert metrics["prune_count"] == 1
    assert metrics["summary_count"] == 1
    assert metrics["subagent_compactions"] == 1
    assert metrics["strategies"] == {"in_context": 1}
    assert metrics["max_tokens_before"] == 30000
    assert metrics["total_tokens_reclaimed"] == 15000
    assert metrics["compression_ratio"] == 10.0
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
    report_text = (tmp_path / "run-degraded" / "report.md").read_text(encoding="utf-8")
    assert "DEGRADED" in report_text
    assert "agenteval diff" in report_text
