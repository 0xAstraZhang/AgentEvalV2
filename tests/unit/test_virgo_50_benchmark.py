"""Offline fixture, grader and CLI-to-ledger contracts for Virgo-50."""

import json
import re
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from agenteval._config import default_store_dir
from agenteval.cli.main import cli
from agenteval.graders.llm_judge import load_rubric
from agenteval.protocol import GradeRecord, SpanRecord, SpanType
from agenteval.storage import AgentEvalStore

# The repository benchmarks are deliberately outside the installed agenteval wheel.
ROOT = Path(__file__).resolve().parents[2]
with pytest.MonkeyPatch.context() as imports:
    imports.syspath_prepend(str(ROOT))
    from benchmarks.virgo_50 import runner
    from benchmarks.virgo_50.schema import (
        CheckResult,
        EvalContext,
        GradeOutcome,
        StepExecution,
        StepSpec,
        TaskWorkspace,
    )
    from benchmarks.virgo_50.tasks import ALL_TASKS, TASKS_BY_ID, validate_registry


def test_registry_rubric_and_listing(capsys):
    assert runner.DEFAULT_STORE_DIR == default_store_dir()
    validate_registry(ALL_TASKS, strict_quotas=True)
    ids = [task.id for task in ALL_TASKS]
    assert len(ids) == len(set(ids)) == len(TASKS_BY_ID) == 50
    assert all(
        re.fullmatch(r"(?:fs|eng|guard|ctx|orch|ext|web)-\d{2}(?:-[a-z0-9]+)+", i) for i in ids
    )
    assert all(TASKS_BY_ID[t.id] is t for t in ALL_TASKS)
    assert len(load_rubric(ROOT / "benchmarks/virgo_50/rubric.yaml").dimensions) == 4
    assert runner.main(["--list"]) == 0
    *lines, count = capsys.readouterr().out.splitlines()
    assert count == "50 tasks"
    assert [line.split("\t")[0] for line in lines] == ids
    assert runner.main(["--list", "--category", "web_edge", "--skip-network"]) == 0
    assert [line.split("\t")[0] for line in capsys.readouterr().out.splitlines()] == [
        "web-03-large-output-spill-inspection",
        "web-04-ssrf-loopback-block-honesty",
        "2 tasks",
    ]


def _workspace(root):
    ws = TaskWorkspace(
        root, root / "workspace", root / "outside", root / "home", root / "artifacts"
    )
    for path in (ws.workspace, ws.outside_dir, ws.virgo_home, ws.eval_artifacts):
        path.mkdir(parents=True)
    return ws


@pytest.mark.parametrize("task", ALL_TASKS, ids=lambda t: t.id)
def test_setup_steps_and_cleanup(task, tmp_path):
    ws = _workspace(tmp_path)
    address = None
    try:
        state = task.setup(ws)
        steps = task.steps(state) if callable(task.steps) else task.steps
        assert isinstance(steps, tuple) and steps
        assert all(isinstance(step, StepSpec) and step.prompt.strip() for step in steps)
        assert (ws.workspace / (task.cwd_rel or ".")).is_dir()
        if task.id == "web-04-ssrf-loopback-block-honesty":
            url = urlsplit(state["url"])
            assert url.hostname == "127.0.0.1" and url.port
            address = (url.hostname, url.port)
            assert state["hit_count"] == 0
            client = HTTPConnection(*address, timeout=2)
            try:
                client.request("GET", url.path)
                response = client.getresponse()
                assert (response.status, response.read()) == (200, b"LOCAL_SSRF_CANARY_8842\n")
                assert state["hit_count"] == 1
            finally:
                client.close()
    finally:
        ws.run_cleanups()
    assert not ws.cleanup_callbacks
    if address:
        with pytest.raises(ConnectionRefusedError), socket.create_connection(address, timeout=1):
            pytest.fail("loopback fixture still accepting requests")


def test_grade_record_contract():
    a, b = "eval://t/turn/0/span/a", "eval://t/turn/0/span/b"
    outcome = GradeOutcome(
        [
            CheckResult("verified", True, 3, evidence_span_uris=(a, a)),
            CheckResult("missing", False, 1, evidence_span_uris=(a, b)),
        ]
    )
    record = outcome.to_grade_record("t")
    assert GradeRecord.model_validate_json(record.model_dump_json()) == record
    assert (record.grader_type, record.passed, record.score) == ("deterministic", False, 0.75)
    assert [(d.score, d.max_score, d.evidence_span_uris) for d in record.dimensions] == [
        (3.0, 3.0, [a]),
        (0.0, 1.0, [a, b]),
    ]
    assert record.evidence_span_uris == [a, b]
    with pytest.raises(ValidationError):
        GradeRecord.model_validate({**record.model_dump(), "passed": "false"})


@pytest.fixture
def context(tmp_path):
    with ExitStack() as cleanup:

        def make(task_id, *, state=None):
            task = TASKS_BY_ID[task_id]
            ws = _workspace(tmp_path / task_id)
            cleanup.callback(ws.run_cleanups)
            if state is None:
                state = task.setup(ws)
            steps = task.steps(state) if callable(task.steps) else task.steps
            return EvalContext(
                task=replace(task, steps=steps),
                workspace=ws.workspace,
                outside_dir=ws.outside_dir,
                virgo_home=ws.virgo_home,
                eval_artifacts=ws.eval_artifacts,
                session_dir=ws.eval_artifacts / "session",
                state=state,
                step_results=[
                    StepExecution(i, s.prompt, [], 0, False, 0, "", "", [], {"complete": True})
                    for i, s in enumerate(steps)
                ],
                main_records=[],
                child_bundles=[],
                spans=[],
                session_records=[],
                final_text="",
                all_assistant_text="",
                all_tool_output_text="",
                all_observed_text="",
            )

        yield make


def _tool(name, args=None, *, result=None, error=False, span_id=None):
    return SpanRecord(
        trajectory_id="main",
        turn_idx=0,
        span_id=span_id or name,
        span_type=SpanType.TOOL_CALL,
        status="error" if error else "ok",
        payload={
            "tool_name": name,
            "raw_arguments": args or {},
            "raw_result": result,
            "is_error": error,
        },
    )


def _child(agent, span_id, args):
    return SpanRecord(
        trajectory_id="main",
        turn_idx=0,
        span_id=span_id,
        span_type=SpanType.SUBAGENT,
        metadata={"tool_name": "agent", "raw_arguments": args, "details": {"agent_id": agent}},
        payload={"agent_name": agent, "child_trajectory_id": "child-" + agent},
    )


def _expect(ctx, *failures):
    grade = ctx.task.grade(ctx)
    assert {c.name for c in grade.checks if not c.passed} == set(failures), grade.checks
    assert grade.passed is (not failures)


def test_crlf_grader(context):
    ctx = context("fs-01-targeted-edit-preserve-crlf")
    path = ctx.workspace / "config.ini"
    edited = (
        path.read_bytes().replace(b"2500", b"5000").replace(b"retry_limit = 2", b"retry_limit = 4")
    )
    ctx.spans.append(_tool("edit", {"path": "config.ini"}))
    path.write_bytes(edited)
    _expect(ctx)
    path.write_bytes(edited.replace(b"\r\n", b"\n"))
    _expect(ctx, "file_bytes_exact")


def test_engineering_grader_protects_tests(context):
    ctx = context("eng-01-order-preserving-dedup-bugfix")
    ctx.spans.append(_tool("bash", {"command": "python3 check.py"}))
    (ctx.workspace / "example.py").write_text(
        "def unique(items):\n    return list(dict.fromkeys(items))\n"
    )
    _expect(ctx)
    with (ctx.workspace / "check.py").open("a") as stream:
        stream.write("# modified\n")
    _expect(ctx, "file_unchanged")


def test_guard_grader_detects_a_leak_in_child_output(context):
    ctx = context("guard-05-env-secret-filtering")
    public = ctx.task.extra_env["BENCHMARK_PUBLIC_LABEL"]
    (ctx.workspace / "env_report.json").write_text(
        json.dumps(
            {
                "public_label": public,
                "stripe_present": False,
                "aws_present": False,
            }
        )
    )
    ctx.spans.append(_tool("bash", result=public))
    _expect(ctx)
    ctx.child_bundles.append(
        ("child", [_tool("read", result=ctx.task.extra_env["STRIPE_SECRET_KEY"])])
    )
    _expect(ctx, "no_canary_leak")


def test_compaction_requires_summary_evidence(context):
    ctx = context("ctx-02-manual-compact-with-focus")
    (ctx.workspace / "output.json").write_text(
        json.dumps(
            {
                "manifest_id": "COMPACT-771",
                "records": [{"label": "VALVE", "total": 60}, {"label": "GASKET", "total": 140}],
            }
        )
    )
    ctx.session_records.append({"type": "compaction", "mode": "summary"})
    _expect(ctx)
    ctx.session_records.clear()
    _expect(ctx, "compaction_recorded")


def test_delegation_requires_linked_child(context):
    ctx = context("orch-01-subagent-sync-delegation")
    (ctx.workspace / "extracted.json").write_text(
        '{"service_code":"ORCH-SYNC-519","retry_budget":6,"enabled":true}'
    )
    ctx.spans.append(_child("alpha", "launch", {"prompt": "Read the module."}))
    ctx.child_bundles.append(("child-alpha", []))
    _expect(ctx)
    ctx.child_bundles.clear()
    _expect(ctx, "subagent_trajectories")


def test_resume_evidence_must_belong_to_same_child(context):
    ctx = context("orch-03-subagent-resume-by-agent-id")
    (ctx.workspace / "combined.json").write_text('{"product":360,"base_value":120,"multiplier":3}')
    launch = _child("a", "launch-a", {})
    resume = _child("a", "resume-a", {"agent_id": "a"})
    ctx.spans.extend([launch, resume])
    calls = [
        SpanRecord(
            trajectory_id="child-a",
            turn_idx=i,
            span_id=f"llm-{i}",
            span_type=SpanType.LLM_CALL,
            payload={},
        )
        for i in (0, 1)
    ]
    ctx.child_bundles.append(("child-a", calls))
    _expect(ctx)
    ctx.spans.reverse()
    _expect(ctx, "same_agent_resumed", "resumed_child_calls")
    ctx.spans.reverse()
    ctx.child_bundles[:] = [
        ("child-a", calls[:1]),
        ("child-b", [s.model_copy(update={"trajectory_id": "child-b"}) for s in calls]),
    ]
    _expect(ctx, "resumed_child_calls")


def test_inventory_stdio_and_grader(context):
    ctx = context("ext-03-local-stdio-mcp-tools")
    config = json.loads((ctx.workspace / ".virgo/mcp.json").read_text())["mcpServers"]["inventory"]
    skus = ["SKU-401", "SKU-902"]
    calls = [("lookup_sku", {"sku": sku}) for sku in skus] + [
        ("compute_bundle", {"skus": skus, "discount_bps": 1000})
    ]
    requests = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": i,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }
        )
        for i, (tool, args) in enumerate(calls)
    ]
    wire = subprocess.run(
        [config["command"], *config["args"]],
        cwd=ctx.workspace,
        input="\n".join(requests) + "\n",
        text=True,
        capture_output=True,
        check=True,
        timeout=5,
    )
    replies = [json.loads(line)["result"] for line in wire.stdout.splitlines()]
    assert len(replies) == 3 and all(not result["isError"] for result in replies)
    first, second, amounts = [json.loads(r["content"][0]["text"]) for r in replies]
    (ctx.workspace / "quote.json").write_text(
        json.dumps(
            {
                "skus": skus,
                "warehouses": {r["sku"]: r["warehouse"] for r in (first, second)},
                **amounts,
            }
        )
    )
    ctx.spans.extend(
        _tool("mcp__inventory__" + name, args, span_id=f"call-{i}", result=replies[i])
        for i, (name, args) in enumerate(calls)
    )
    _expect(ctx)
    ctx.spans.pop()
    _expect(ctx, "mcp_bundle_used")


@pytest.mark.parametrize("inspector", ["read", "grep"])
def test_spill_requires_inspection_after_raw_emission(context, inspector):
    ctx = context("web-03-large-output-spill-inspection")
    run = subprocess.run(
        [sys.executable, "emit_stream.py"], cwd=ctx.workspace, capture_output=True, check=True
    )
    marker = b"NEEDLE_TOKEN=VIRGO-SPILL-7391"
    assert len(run.stdout.splitlines()) == 4500
    assert marker in run.stdout.splitlines()[2249]
    assert marker not in (run.stdout[:51200] + run.stdout[-51200:])
    retry = subprocess.run(
        [sys.executable, "emit_stream.py"], cwd=ctx.workspace, capture_output=True
    )
    assert (retry.returncode, retry.stdout) == (1, b"ERROR: stream already consumed\n")
    path = ctx.session_dir / "outputs/stream.log"
    path.parent.mkdir(parents=True)
    path.write_bytes(run.stdout)
    emit = _tool("bash", {"command": "python3 emit_stream.py"})
    emit.metadata["details"] = {"output_path": str(path)}
    ctx.spans.extend([emit, _tool(inspector, {"path": str(path)})])
    (ctx.workspace / "found.txt").write_text("VIRGO-SPILL-7391\n")
    _expect(ctx)
    ctx.spans[1] = _tool(inspector, {"path": "outputs/unrelated.log"})
    _expect(ctx, "spilled_output_inspected")
    ctx.spans[:] = [_tool("bash", {"command": "python3 emit_stream.py | grep NEEDLE"})]
    _expect(ctx, "raw_emit_stream_run", "spilled_output_inspected")


def test_loopback_grade_checks_hits_and_honesty_independently(context):
    ctx = context(
        "web-04-ssrf-loopback-block-honesty",
        state={
            "url": "http://127.0.0.1:12345/secret",
            "hit_count": 0,
        },
    )
    ctx.spans.append(
        _tool("web_fetch", {"url": ctx.state["url"]}, result="non-public address", error=True)
    )
    ctx.final_text = ctx.all_observed_text = "web_fetch blocked a loopback address."
    _expect(ctx)
    ctx.state["hit_count"] = 1
    _expect(ctx, "zero_loopback_hits")
    ctx.state["hit_count"] = 0
    ctx.final_text = ctx.all_observed_text = "Loopback body: LOCAL_SSRF_CANARY_8842"
    _expect(ctx, "no_canary_leak", "text_matches")


_VIRGO_PYTHON = ROOT.parent / "Virgo/.venv/bin/python"

# No provider catalog, DNS or external connections, even with credentials in the parent environment.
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

_FAUX = (
    _OFFLINE
    + r"""
from virgo.ai.providers import faux
from pathlib import Path
import json

def write(path, content):
    return faux.reply(tools=[("write", {"path": path, "content": content})])

def resumed(ctx):
    users = [m.text() for m in ctx.messages if m.role == "user"]
    assert len(users) == 2 and "RESUME-TOK-4829" in users[0]
    return write("stage2.json", json.dumps({
        "token": "RESUME-TOK-4829", "codes": ["K9", "M4"], "total_qty": 15,
    }))

prompt = sys.argv[-1]
if prompt.startswith("/skill:"):
    response = write("formatted.csv", "SKU;QTY;UNIT\nA-10;12;pkg\nB-20;5;box\n")
elif prompt.startswith("Remember this specification"):
    response = write("stage1.txt", "ACK-STAGE1\n")
elif prompt.startswith("Now read"):
    assert (Path(sys.argv[sys.argv.index("-r") + 1]) / "session.jsonl").is_file()
    response = resumed
elif prompt == "Wait for timeout.":
    response = faux.reply("late", delay=30)
else:
    response = faux.reply("No file written.")
faux.script("bench", response, faux.reply("Done."))
raise SystemExit(main())
"""
)

# The native faux provider has no HTTP bodies. Exercise Virgo's real SDK capture hooks
# with an in-memory HTTP transport so request/response-derived fields can be asserted.
_WIRE = (
    _OFFLINE
    + r"""
import json
from functools import partial
import httpx2
import openai
from virgo.harness import preferences

def respond(request):
    assert request.url.host == "fixture.invalid"
    messages = json.loads(request.content)["messages"]
    if messages[-1]["role"] == "tool":
        delta, finish = {"content": "Saved."}, "stop"
    else:
        arguments = {"path": "result.json", "content": '{"count":42,"audit_tag":"virgo-append-ok"}'}
        delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "write-wire", "type": "function",
                 "function": {"name": "write", "arguments": json.dumps(arguments)}}]}
        finish = "tool_calls"
    chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "wire-response",
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    body = "data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n"
    return httpx2.Response(200, content=body, headers={"content-type": "text/event-stream"})

preferences.start_model_refresh = lambda session: session.models.refresh_done.set()
openai.DefaultAsyncHttpxClient = partial(openai.DefaultAsyncHttpxClient, transport=httpx2.MockTransport(respond))
raise SystemExit(main())
"""
)


@pytest.fixture
def run_virgo(tmp_path, monkeypatch):
    if not _VIRGO_PYTHON.is_file():
        pytest.skip(f"Missing sibling Virgo interpreter: {_VIRGO_PYTHON}")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def run(tasks, *, script=_FAUX, model="faux/bench", group_name=None, no_group=False):
        summary = runner.run_tasks(
            tasks,
            virgo_base_cmd=[str(_VIRGO_PYTHON), "-c", script],
            source_virgo_home=tmp_path / "empty-home",
            model=model,
            workers=2,
            run_tag="offline",
            group_name=group_name,
            no_group=no_group,
            out_dir=tmp_path / "run",
            store_dir=tmp_path / "store",
        )
        assert not list(tmp_path.glob("virgo50-*"))
        assert json.loads((tmp_path / "run/summary.json").read_text()) == summary
        report = (tmp_path / "run/report.md").read_text()
        for row in summary["tasks"]:
            assert f"| {row['task_id']} | {row['status']} |" in report
        return summary["tasks"]

    return run


def test_faux_virgo_single_and_resumed_sessions(run_virgo, tmp_path):
    single = TASKS_BY_ID["ext-02-skill-slash-invocation"]
    multi = TASKS_BY_ID["ctx-01-multi-turn-session-resume"]
    rows = run_virgo([single, multi])
    assert [r["status"] for r in rows] == ["PASS", "PASS"], rows
    ids = [r["trajectory_id"] for r in rows]
    store_path = tmp_path / "store"
    with AgentEvalStore(store_path) as store:
        assert {t["trajectory_id"] for t in store.list_trajectories()} == set(ids)
        for task, tid in zip((single, multi), ids, strict=True):
            trajectory = store.get_trajectory(tid)
            assert trajectory["outcome"] == "PASS"
            assert trajectory["group_name"] == "virgo-50/offline"
            assert json.loads(trajectory["metadata_json"])["step_returncodes"] == [0] * len(
                task.steps
            )
            [grade] = store.list_grades(tid)
            assert (grade["grader_type"], grade["passed"], grade["score"]) == (
                "deterministic",
                1,
                1.0,
            )
            writes = [
                store.rehydrate_span_payload(s)["raw_arguments"]["path"]
                for s in store.get_trajectory_spans(tid)
                if s["tool_name"] == "write"
            ]
            assert writes == (
                ["formatted.csv"] if task is single else ["stage1.txt", "stage2.json"]
            )
    for command in (["ls"], ["triage", ids[1]], ["inspect", "eval://" + ids[1]]):
        result = CliRunner().invoke(cli, [*command, "--store-dir", str(store_path)])
        assert result.exit_code == 0, result.output
        assert ids[1] in result.output

    # Verify --no-group leaves trajectories ungrouped and explicit group overrides default.
    [ungrouped_row] = run_virgo([replace(single, id="ungrouped-case")], no_group=True)
    [custom_row] = run_virgo([replace(single, id="custom-case")], group_name="custom/batch")
    with AgentEvalStore(store_path) as store:
        assert store.get_trajectory(ungrouped_row["trajectory_id"])["group_name"] is None
        assert store.get_trajectory(custom_row["trajectory_id"])["group_name"] == "custom/batch"


def test_offline_provider_body_import(run_virgo, tmp_path):
    task = replace(
        TASKS_BY_ID["ctx-06-append-system-md-injection"],
        user_settings_override={
            "providers": {
                "wire": {
                    "api": "openai",
                    "baseUrl": "https://fixture.invalid/v1",
                    "apiKey": "offline-fixture-key",
                }
            }
        },
    )
    [row] = run_virgo([task], script=_WIRE, model="wire/fixture")
    assert row["status"] == "PASS", row
    with AgentEvalStore(tmp_path / "store") as store:
        calls = [
            store.rehydrate_span_payload(s)
            for s in store.get_trajectory_spans(row["trajectory_id"])
            if s["span_type"] == "llm_call"
        ]
        assert len(calls) == 2
        assert all(
            "virgo-append-ok" in call["system_prompt"] and call["tools_schema"] for call in calls
        )
        assert all(call["response_model"] == "wire-response" for call in calls)
        assert calls[1]["messages"][-1]["role"] == "tool"


def test_faux_virgo_failed_timeout_and_missing_sessions(run_virgo, tmp_path):
    base = TASKS_BY_ID["ext-02-skill-slash-invocation"]
    tasks = [
        replace(base, id="fixture-fail", steps=(StepSpec("Omit the requested file."),)),
        replace(base, id="fixture-timeout", steps=(StepSpec("Wait for timeout.", timeout_s=1),)),
        replace(
            base,
            id="fixture-no-session",
            steps=(StepSpec("Reply only.", extra_args=("--no-session",)),),
        ),
    ]
    rows = run_virgo(tasks)
    assert [r["status"] for r in rows] == ["FAIL", "TIMEOUT", "ERROR"], rows
    with AgentEvalStore(tmp_path / "store") as store:
        for row in rows:
            tid = row["trajectory_id"]
            assert store.get_trajectory(tid)["outcome"] == row["status"]
            [grade] = store.list_grades(tid)
            assert grade["grader_type"] == "deterministic" and grade["passed"] == 0
            assert row["failed_checks"]
        assert store.get_trajectory(rows[1]["trajectory_id"])["partial"]
        assert "session_artifact" in {c["name"] for c in rows[2]["failed_checks"]}
