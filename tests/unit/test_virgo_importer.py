"""Verify Virgo session conversion, CLI ingestion, redaction, and WebUI API projections."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner
from fastapi.testclient import TestClient

from agenteval.cli.main import cli
from agenteval.importers.virgo import is_virgo_path
from agenteval.protocol.redaction import MASK
from agenteval.storage import AgentEvalStore
from agenteval.ui import create_ui_app


def _write_jsonl(path: Path, records: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        for item in records:
            stream.write((item if isinstance(item, str) else json.dumps(item)) + "\n")


def _build_virgo_workspace(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".workspace.json").write_text(
        json.dumps({"version": 1, "cwd": "/tmp/ws", "created_at": 1796545254.0}),
        encoding="utf-8",
    )

    # 1) Normal multi-turn session with tool call + SSE response body + secret to redact
    ok_dir = root / "20261206-162054_oksession1"
    _write_jsonl(
        ok_dir / "session.jsonl",
        [
            {
                "type": "session",
                "version": 1,
                "id": "oksession1",
                "cwd": "/tmp/ws",
                "timestamp": "2026-12-06T16:21:00",
            },
            {
                "type": "custom",
                "id": "r1",
                "parent_id": None,
                "timestamp": "2026-12-06T16:21:00",
                "kind": "transcript_run_start",
                "data": {"agent": "main"},
            },
            {
                "type": "message",
                "id": "u1",
                "parent_id": "r1",
                "timestamp": "2026-12-06T16:21:00",
                "message": {
                    "role": "user",
                    "content": "check secret sk-ant-abcdefgh1234",
                    "timestamp": 1796545260.2,
                },
            },
            {
                "type": "custom",
                "id": "a1s",
                "parent_id": "u1",
                "timestamp": "2026-12-06T16:21:00",
                "kind": "model_attempt_start",
                "data": {
                    "purpose": "agent",
                    "agent": "main",
                    "model_call_id": "mc1",
                    "attempt": 1,
                    "attempt_id": "att1",
                    "model": "deepseek-flash",
                    "provider": "deepseek",
                    "api": "openai",
                },
            },
            {
                "type": "custom",
                "id": "rh1",
                "parent_id": "a1s",
                "timestamp": "2026-12-06T16:21:00",
                "kind": "request_header",
                "data": {"max_tokens": 8192, "effective_effort": "high"},
            },
            {
                "type": "custom",
                "id": "a1e",
                "parent_id": "rh1",
                "timestamp": "2026-12-06T16:21:02",
                "kind": "model_attempt_end",
                "data": {
                    "purpose": "agent",
                    "agent": "main",
                    "model_call_id": "mc1",
                    "attempt": 1,
                    "attempt_id": "att1",
                    "stop_reason": "tool_use",
                    "error_kind": None,
                },
            },
            {
                "type": "message",
                "id": "m1",
                "parent_id": "a1e",
                "timestamp": "2026-12-06T16:21:02",
                "message": {
                    "role": "assistant",
                    "api": "openai",
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "timestamp": 1796545260.25,
                    "stop_reason": "tool_use",
                    "usage": {"input": 100, "output": 20, "cache_read": 300, "cache_write": 0},
                    "content": [
                        {"type": "thinking", "thinking": "Need to run bash"},
                        {
                            "type": "tool_call",
                            "id": "call_1",
                            "name": "bash",
                            "arguments": {"command": "echo hi"},
                        },
                    ],
                },
            },
            {
                "type": "custom",
                "id": "ttr1",
                "parent_id": "m1",
                "timestamp": "2026-12-06T16:21:03",
                "kind": "transcript_tool_result",
                "data": {
                    "agent": "main",
                    "tool_call_id": "call_1",
                    "tool_name": "bash",
                    "args": {"command": "echo hi"},
                },
            },
            {
                "type": "message",
                "id": "tr1",
                "parent_id": "ttr1",
                "timestamp": "2026-12-06T16:21:03",
                "message": {
                    "role": "toolResult",
                    "tool_call_id": "call_1",
                    "tool_name": "bash",
                    "is_error": False,
                    "timestamp": 1796545263.1,
                    "content": [{"type": "text", "text": "hi\n"}],
                    "details": {"exit_code": 0, "duration": 0.45},
                },
            },
            {
                "type": "custom",
                "id": "a2s",
                "parent_id": "tr1",
                "timestamp": "2026-12-06T16:21:03",
                "kind": "model_attempt_start",
                "data": {
                    "purpose": "agent",
                    "agent": "main",
                    "model_call_id": "mc2",
                    "attempt": 1,
                    "attempt_id": "att2",
                    "model": "deepseek-flash",
                    "provider": "deepseek",
                    "api": "openai",
                },
            },
            {
                "type": "custom",
                "id": "a2e",
                "parent_id": "a2s",
                "timestamp": "2026-12-06T16:21:05",
                "kind": "model_attempt_end",
                "data": {
                    "purpose": "agent",
                    "agent": "main",
                    "model_call_id": "mc2",
                    "attempt": 1,
                    "attempt_id": "att2",
                    "stop_reason": "stop",
                    "error_kind": None,
                },
            },
            {
                "type": "message",
                "id": "m2",
                "parent_id": "a2e",
                "timestamp": "2026-12-06T16:21:05",
                "message": {
                    "role": "assistant",
                    "api": "openai",
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "timestamp": 1796545263.15,
                    "stop_reason": "stop",
                    "usage": {"input": 50, "output": 12, "cache_read": 400, "cache_write": 0},
                    "content": [{"type": "text", "text": "All done."}],
                },
            },
            {
                "type": "custom",
                "id": "re1",
                "parent_id": "m2",
                "timestamp": "2026-12-06T16:21:05",
                "kind": "transcript_run_end",
                "data": {"agent": "main"},
            },
        ],
    )
    resp_dir = ok_dir / "responses"
    resp_dir.mkdir(parents=True)
    sse_chunk = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "model": "deepseek-flash",
        "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "tool_calls"}],
        "usage": {
            "prompt_tokens": 400,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 300},
            "completion_tokens_details": {"reasoning_tokens": 9},
        },
    }
    (resp_dir / "att1.1.body").write_text(
        f"data: {json.dumps(sse_chunk)}\n\ndata: [DONE]\n", encoding="utf-8"
    )

    # 2) Error session (tool error + HTTP 400 fatal error)
    err_dir = root / "20261206-162306_errsession"
    _write_jsonl(
        err_dir / "session.jsonl",
        [
            {
                "type": "session",
                "version": 1,
                "id": "errsession",
                "cwd": "/tmp/ws",
                "timestamp": "2026-12-06T16:23:00",
            },
            {
                "type": "custom",
                "id": "r1",
                "parent_id": None,
                "timestamp": "2026-12-06T16:23:00",
                "kind": "transcript_run_start",
                "data": {"agent": "main"},
            },
            {
                "type": "message",
                "id": "u1",
                "parent_id": "r1",
                "timestamp": "2026-12-06T16:23:00",
                "message": {"role": "user", "content": "fetch page", "timestamp": 1796545380.1},
            },
            {
                "type": "custom",
                "id": "a1s",
                "parent_id": "u1",
                "timestamp": "2026-12-06T16:23:00",
                "kind": "model_attempt_start",
                "data": {
                    "model_call_id": "mc1",
                    "attempt": 1,
                    "attempt_id": "eatt1",
                    "model": "deepseek-flash",
                    "provider": "deepseek",
                    "api": "openai",
                },
            },
            {
                "type": "custom",
                "id": "a1e",
                "parent_id": "a1s",
                "timestamp": "2026-12-06T16:23:01",
                "kind": "model_attempt_end",
                "data": {
                    "model_call_id": "mc1",
                    "attempt": 1,
                    "attempt_id": "eatt1",
                    "stop_reason": "tool_use",
                    "error_kind": None,
                },
            },
            {
                "type": "message",
                "id": "m1",
                "parent_id": "a1e",
                "timestamp": "2026-12-06T16:23:01",
                "message": {
                    "role": "assistant",
                    "model": "deepseek-flash",
                    "timestamp": 1796545380.2,
                    "stop_reason": "tool_use",
                    "usage": {"input": 100, "output": 10, "cache_read": 0, "cache_write": 0},
                    "content": [
                        {
                            "type": "tool_call",
                            "id": "ecall1",
                            "name": "bash",
                            "arguments": {"command": "false"},
                        }
                    ],
                },
            },
            {
                "type": "message",
                "id": "tr1",
                "parent_id": "m1",
                "timestamp": "2026-12-06T16:23:02",
                "message": {
                    "role": "toolResult",
                    "tool_call_id": "ecall1",
                    "tool_name": "bash",
                    "is_error": True,
                    "timestamp": 1796545382.0,
                    "content": [{"type": "text", "text": "[Exit code 1]"}],
                    "details": {"exit_code": 1, "duration": 0.12},
                },
            },
            {
                "type": "custom",
                "id": "a2s",
                "parent_id": "tr1",
                "timestamp": "2026-12-06T16:23:02",
                "kind": "model_attempt_start",
                "data": {
                    "model_call_id": "mc2",
                    "attempt": 1,
                    "attempt_id": "eatt2",
                    "model": "deepseek-flash",
                    "provider": "deepseek",
                    "api": "openai",
                },
            },
            {
                "type": "custom",
                "id": "a2e",
                "parent_id": "a2s",
                "timestamp": "2026-12-06T16:23:03",
                "kind": "model_attempt_end",
                "data": {
                    "model_call_id": "mc2",
                    "attempt": 1,
                    "attempt_id": "eatt2",
                    "stop_reason": "error",
                    "error_kind": "fatal",
                },
            },
            {
                "type": "message",
                "id": "m2",
                "parent_id": "a2e",
                "timestamp": "2026-12-06T16:23:03",
                "message": {
                    "role": "assistant",
                    "model": "deepseek-flash",
                    "timestamp": 1796545382.1,
                    "stop_reason": "error",
                    "error_kind": "fatal",
                    "error_message": "Provider HTTP 400: Content Exists Risk",
                    "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                    "content": [],
                },
            },
            {
                "type": "custom",
                "id": "re1",
                "parent_id": "m2",
                "timestamp": "2026-12-06T16:23:03",
                "kind": "transcript_run_end",
                "data": {"agent": "main"},
            },
        ],
    )
    (err_dir / "session.jsonl").chmod(0o600)
    err_resp = err_dir / "responses"
    err_resp.mkdir()
    (err_resp / "eatt2.1.body").write_text(
        json.dumps({"error": {"message": "Content Exists Risk", "code": "invalid_request_error"}}),
        encoding="utf-8",
    )
    # Attach HTTP metadata to m2 so http_status=400 & duration are extracted cleanly
    lines = (err_dir / "session.jsonl").read_text(encoding="utf-8").splitlines()
    m2 = json.loads(lines[-2])
    m2["message"]["error_details"] = {
        "context": {
            "duration": 0.65,
            "http": {
                "status_code": 400,
                "endpoint": "https://api.deepseek.com/chat/completions",
            },
        }
    }
    lines[-2] = json.dumps(m2)
    (err_dir / "session.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 3) Partial/truncated session
    part_dir = root / "20261206-162500_partial"
    _write_jsonl(
        part_dir / "session.jsonl",
        [
            {
                "type": "session",
                "version": 1,
                "id": "partial1",
                "cwd": "/tmp/ws",
                "timestamp": "2026-12-06T16:25:00",
            },
            {
                "type": "custom",
                "id": "r1",
                "parent_id": None,
                "timestamp": "2026-12-06T16:25:00",
                "kind": "transcript_run_start",
                "data": {"agent": "main"},
            },
            {
                "type": "message",
                "id": "u1",
                "parent_id": "r1",
                "timestamp": "2026-12-06T16:25:00",
                "message": {"role": "user", "content": "hi", "timestamp": 1796545500.0},
            },
            '{"truncated":',
        ],
    )
    return root


def test_virgo_workspace_cli_ingest_metrics_redaction_and_ui_api(tmp_path):
    ws = _build_virgo_workspace(tmp_path / "zhangyu-test-ws")
    store_dir = tmp_path / "store"
    runner = CliRunner()
    res = runner.invoke(cli, ["ingest", str(ws), "--store-dir", str(store_dir), "--json"])
    assert res.exit_code == 0, res.output
    report = json.loads(res.output)
    assert report == {
        "files": 3,
        "records": 12,
        "spans": 6,
        "diagnostics": 0,
        "trajectories": 3,
        "partial_trajectories": 1,
    }

    with AgentEvalStore(store_dir) as store:
        ok_traj = store.get_trajectory("20261206-162054_oksession1")
        assert ok_traj is not None
        assert ok_traj["outcome"] == "UNSCORED"
        assert ok_traj["partial"] == 0
        assert ok_traj["title"] == f"check secret {MASK}"
        assert ok_traj["source_format"] == "virgo_session"
        assert ok_traj["sut_name"] == "virgo"
        # 400 (from SSE prompt_tokens) + 450 (50 + 400 fallback) = 850; outputs 20 + 12 = 32
        assert ok_traj["total_input_tokens"] == 850
        assert ok_traj["total_cached_input_tokens"] == 700
        assert ok_traj["total_output_tokens"] == 32
        assert ok_traj["total_reasoning_tokens"] == 9
        assert ok_traj["has_missing_tokens"] == 0
        assert json.loads(ok_traj["input_payload_json"])["prompt"] == f"check secret {MASK}"

        spans = store.get_trajectory_spans("20261206-162054_oksession1")
        assert [s["span_type"] for s in spans] == ["llm_call", "tool_call", "llm_call"]
        llm0, tool, llm1 = spans
        assert llm0["ttft_ms"] is None
        assert llm0["reasoning_tokens"] == 9
        assert tool["parent_span_id"] == llm0["span_id"]
        assert tool["duration_ms"] == 450.0
        assert llm1["turn_idx"] == 1
        assert store.rehydrate_span_payload(llm1)["messages"][0]["content"] == f"check secret {MASK}"

        err_traj = store.get_trajectory("20261206-162306_errsession")
        assert err_traj["outcome"] == "ERROR"
        assert err_traj["partial"] == 0
        assert err_traj["tool_error_count"] == 1
        assert err_traj["llm_error_count"] == 1
        # Second LLM span failed HTTP 400 without real usage, so tokens are missing/null rather than 0
        assert err_traj["has_missing_tokens"] == 1
        err_spans = store.get_trajectory_spans("20261206-162306_errsession")
        assert err_spans[1]["error_signature"] == "tool_call:bash:exit_1"
        assert err_spans[2]["http_status"] == 400
        assert err_spans[2]["response_received"] == 1
        assert err_spans[2]["input_tokens"] is None
        assert err_spans[2]["duration_ms"] == 650.0

        part_traj = store.get_trajectory("20261206-162500_partial")
        assert part_traj["partial"] == 1

    client = TestClient(create_ui_app(store_dir))
    items = client.get("/api/trajectories").json()["items"]
    assert {r["trajectory_id"] for r in items} == {
        "20261206-162054_oksession1",
        "20261206-162306_errsession",
        "20261206-162500_partial",
    }
    wf = client.get("/api/trajectories/20261206-162054_oksession1/waterfall").json()
    assert wf["initial_system_prompt"]["ref"] is None
    assert wf["initial_system_prompt"]["preview"] is None
    assert len(wf["turns"]) == 2
    t0_llm, t0_tool = wf["turns"][0]["spans"]
    (t1_llm,) = wf["turns"][1]["spans"]
    assert t0_llm["preview"]["input_messages"] == [f"check secret {MASK}"]
    assert t0_llm["preview"]["reasoning"] == "Need to run bash"
    assert t0_llm["preview"]["tool_calls"] == ["bash"]
    assert t0_tool["preview"]["input"] == '{"command":"echo hi"}'
    assert t0_tool["preview"]["output"] == "hi"
    assert t1_llm["preview"]["input_messages"] == []
    assert t1_llm["preview"]["text"] == "All done."
    detail = client.get(
        "/api/spans/detail",
        params={"uri": "eval://20261206-162054_oksession1/turn/0/span/att1"},
    ).json()
    assert detail["response_message"]["reasoning_content"] == "Need to run bash"
    assert detail["messages"]["items"][0]["content"] == f"check secret {MASK}"
    assert detail["network_usage"]["ttft_ms"] is None
    assert detail["network_usage"]["generation_tps"] is None
    assert detail["network_usage"]["total_tps"] > 0
    tool_detail = client.get(
        "/api/spans/detail",
        params={"uri": t0_tool["uri"]},
    ).json()
    assert tool_detail["meta"]["parent_span_uri"] == t0_llm["uri"]
    assert tool_detail["tool_io"]["tool_definition"] is None
    assert tool_detail["metadata"]["details"]["exit_code"] == 0


def test_virgo_auto_detection_does_not_intercept_utp_traces(tmp_path):
    utp = tmp_path / "utp.jsonl"
    utp.write_text(
        '{"schema_version":"utp/2.0","record_type":"trajectory_start","trajectory_id":"t","task_id":"k"}\n'
    )
    assert not is_virgo_path(utp)

    broken = tmp_path / "broken.jsonl"
    broken.write_text("{not json\n")
    assert not is_virgo_path(broken)

    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["ingest", str(broken), "--store-dir", str(tmp_path / "store"), "--json"],
    )
    assert res.exit_code == 0
    assert json.loads(res.output)["diagnostics"] == 1


def test_virgo_single_file_retries_and_invalid_format(tmp_path):
    sdir = tmp_path / "single-session"
    session_file = sdir / "session.jsonl"
    _write_jsonl(
        session_file,
        [
            {
                "type": "session",
                "version": 1,
                "id": "sretry",
                "cwd": "/tmp",
                "timestamp": "2026-12-06T10:00:00",
            },
            {
                "type": "message",
                "id": "u1",
                "parent_id": None,
                "timestamp": "2026-12-06T10:00:00",
                "message": {"role": "user", "content": "hello", "timestamp": 1796522400.0},
            },
            {
                "type": "custom",
                "id": "a1s",
                "parent_id": "u1",
                "timestamp": "2026-12-06T10:00:00",
                "kind": "model_attempt_start",
                "data": {
                    "model_call_id": "mc1",
                    "attempt": 1,
                    "attempt_id": "try1",
                    "model": "m",
                    "provider": "p",
                    "api": "openai",
                },
            },
            {
                "type": "custom",
                "id": "a1e",
                "parent_id": "a1s",
                "timestamp": "2026-12-06T10:00:01",
                "kind": "model_attempt_end",
                "data": {
                    "model_call_id": "mc1",
                    "attempt": 1,
                    "attempt_id": "try1",
                    "stop_reason": "error",
                    "error_kind": "transient",
                },
            },
            {
                "type": "custom",
                "id": "a2s",
                "parent_id": "a1e",
                "timestamp": "2026-12-06T10:00:02",
                "kind": "model_attempt_start",
                "data": {
                    "model_call_id": "mc1",
                    "attempt": 2,
                    "attempt_id": "try2",
                    "model": "m",
                    "provider": "p",
                    "api": "openai",
                },
            },
            {
                "type": "custom",
                "id": "a2e",
                "parent_id": "a2s",
                "timestamp": "2026-12-06T10:00:03",
                "kind": "model_attempt_end",
                "data": {
                    "model_call_id": "mc1",
                    "attempt": 2,
                    "attempt_id": "try2",
                    "stop_reason": "stop",
                    "error_kind": None,
                },
            },
            {
                "type": "message",
                "id": "m2",
                "parent_id": "a2e",
                "timestamp": "2026-12-06T10:00:03",
                "message": {
                    "role": "assistant",
                    "model": "m",
                    "timestamp": 1796522402.1,
                    "stop_reason": "stop",
                    "usage": {"input": 10, "output": 5, "cache_read": 0, "cache_write": 0},
                    "content": [{"type": "text", "text": "ok"}],
                },
            },
        ],
    )
    store_dir = tmp_path / "store"
    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "ingest",
            str(session_file),
            "--format",
            "virgo",
            "--store-dir",
            str(store_dir),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    with AgentEvalStore(store_dir) as store:
        traj = store.get_trajectory("single-session")
        assert traj["outcome"] == "UNSCORED"
        assert traj["partial"] == 0
        assert json.loads(traj["final_output_json"]) == "ok"
        s1, s2 = store.get_trajectory_spans("single-session")
        assert (s1["turn_idx"], s1["retry_attempt"], s1["status"]) == (0, 0, "error")
        assert (s2["turn_idx"], s2["retry_attempt"], s2["status"]) == (0, 1, "ok")

    bad = tmp_path / "not_virgo.jsonl"
    bad.write_text('{"hello":"world"}\n', encoding="utf-8")
    err = runner.invoke(
        cli, ["ingest", str(bad), "--format", "virgo", "--store-dir", str(store_dir)]
    )
    assert err.exit_code != 0

