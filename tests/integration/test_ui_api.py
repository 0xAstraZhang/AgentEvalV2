"""Exercise the single-layer trajectory workbench through HTTP over a real WAL ledger."""

import gzip
import json
import re
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from fastapi.testclient import TestClient

from agenteval.cli.main import cli
from agenteval.protocol import (
    GradeRecord,
    SpanRecord,
    TrajectoryEndRecord,
    TrajectoryStartRecord,
    format_span_uri,
)
from agenteval.protocol.redaction import MASK
from agenteval.storage import AgentEvalStore
from agenteval.storage.blobs import BlobStore
from agenteval.ui import create_ui_app

TRAJ = "/api/trajectories/b-repair"
TOOL = "eval://b-repair/turn/2/span/tool"
LLM = "eval://b-repair/turn/2/span/act"
FIRST = "eval://b-repair/turn/0/span/start"
LARGE = "報告🙂\n" * 16_000
OLD, NEW = "Use index A.\n", "Use index B.\n"
MESSAGES = [
    dict(
        role="assistant",
        content="looking",
        reasoning_content="find policy",
        tool_calls=[{"id": "1"}],
    ),
    dict(role="tool", content="ready", tool_call_id="1"),
]
SCHEMA = [{"name": "lookup", "description": "Find a policy"}]


def save(
    store,
    tid,
    task,
    outcome,
    *,
    partial=False,
    digest="v1",
    duration=20,
    spans=(),
    title=None,
    started_at="2026-01-01T00:00:00Z",
):
    store.save_trajectory(
        TrajectoryStartRecord(
            trajectory_id=tid,
            title=title or task,
            task_id=task,
            task_digest=digest,
            source_format="utp",
            sut_name="agent",
            started_at=started_at,
            input_payload={"task": task},
        ),
        [SpanRecord(trajectory_id=tid, **s) for s in spans],
        TrajectoryEndRecord(
            trajectory_id=tid,
            outcome=outcome,
            duration_ms=duration,
            partial=partial,
            final_output={"result": outcome},
        ),
    )


def step(turn, sid, kind, payload, ms=10, **timing):
    return dict(
        turn_idx=turn, span_id=sid, span_type=kind, payload=payload, duration_ms=ms, **timing
    )


def repair_spans(failing=True):
    common = dict(
        model="robot",
        response_model="robot-v1",
        input_tokens=80,
        cached_input_tokens=20,
        output_tokens=5,
        cache_write_tokens=2,
        reasoning_tokens=1,
        provider_cost_usd=0.002,
        ttft_ms=5,
        retry_attempt=0,
        response_received=True,
        http_status=200,
        endpoint="https://example.invalid/chat",
        request_headers={"X-Client": "tester"},
        sampling_params={"temperature": 0.25},
    )
    yield step(
        0,
        "start",
        "llm_call",
        dict(**common, system_prompt=OLD, messages=[]),
        30 if failing else 45,
        started_at="2026-01-01T00:00:00.010Z",
    )
    yield step(
        2,
        "act",
        "llm_call",
        dict(
            **common,
            system_prompt=NEW,
            tools_schema=SCHEMA,
            messages=MESSAGES,
            response_message={
                "role": "assistant",
                "content": "found",
                "reasoning_content": "checked",
                "tool_calls": [{"id": "1"}],
            },
        ),
        80,
        started_at="2026-01-01T00:00:00.070Z",
        ended_at="2026-01-01T00:00:00.150Z",
    )
    yield step(
        2,
        "tool",
        "tool_call",
        dict(
            tool_name="lookup",
            call_id="1",
            raw_arguments={"query": "needle"},
            raw_result=LARGE,
            is_error=failing,
            error_type="MissingPolicy" if failing else None,
            error_traceback="lookup raised MissingPolicy" if failing else None,
        ),
        20,
        parent_span_id="act",
    )
    if failing:
        yield step(
            4,
            "doc",
            "retrieval",
            dict(
                query="policies",
                source_id="manual",
                documents=[{"doc_id": "123", "text": LARGE}],
                is_error=False,
            ),
        )
        yield step(
            4, "delegate", "subagent", dict(agent_name="reviewer", child_trajectory_id="child")
        )
        yield step(4, "user", "user_sim", dict(utterance="thanks", should_terminate=True))
        yield step(
            4,
            "guard",
            "guardrail",
            dict(guardrail_name="filter", triggered=True, direction="output", action="warn"),
        )


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / "ledger"
    with AgentEvalStore(root) as store:
        save(
            store,
            "b-repair",
            "repair",
            "FAIL",
            duration=240,
            spans=repair_spans(True),
            title="Repair order policy",
            started_at="2026-01-01T00:00:00Z",
        )
        save(
            store,
            "c-repair",
            "repair",
            "PASS",
            duration=200,
            spans=repair_spans(False),
            title="Repair order policy (fixed)",
            started_at="2026-01-02T00:00:00Z",
        )
        save(
            store,
            "b-regress",
            "regress",
            "PASS",
            spans=[
                step(0, "a", "llm_call", {"input_tokens": 8, "output_tokens": 3}),
                step(0, "b", "llm_call", {"input_tokens": 2, "ttft_ms": 11}),
            ],
            started_at="2026-01-01T01:00:00Z",
        )
        save(store, "b-cut", "cut", "PASS", partial=True, started_at="2026-01-01T02:00:00Z")
        save(store, "b-infra", "infra", "ERROR", started_at="2026-01-01T03:00:00Z")
        save(store, "b-timed", "timed", "TIMEOUT", started_at="2026-01-01T04:00:00Z")
        save(store, "b-only", "only", "FAIL", duration=None, started_at="2026-01-01T05:00:00Z")
        store.add_grade(
            GradeRecord.model_validate(
                dict(
                    grade_id="review",
                    trajectory_id="b-repair",
                    grader_name="reviewer",
                    grader_type="llm_judge",
                    score=1.5,
                    passed=False,
                    evidence_span_uris=[TOOL, FIRST],
                    dimensions=[
                        dict(
                            name="accuracy",
                            score=1,
                            max_score=3,
                            passed=False,
                            evidence_span_uris=[TOOL],
                        )
                    ],
                    judge_accounting=dict(
                        model="judge", input_tokens=10, output_tokens=4, cost_usd=0.001
                    ),
                )
            )
        )
        store.add_annotation(
            "b-repair",
            annotation_id="pin",
            span_uri=TOOL,
            tags=["policy"],
            note="check the index",
        )
    return root


@pytest.fixture
def client(ledger):
    with TestClient(create_ui_app(ledger)) as client:
        yield client


def fetch(client, path, **params):
    r = client.get(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_explorer_health_facets_delete_and_missing_records(client, ledger):
    assert fetch(client, "/api/health") == {"status": "ok", "store_dir": str(ledger)}
    listing = fetch(client, "/api/trajectories")
    assert listing["total"] == 7 and listing["total_all"] == 7
    # Default sort is started_at descending.
    assert listing["items"][0]["trajectory_id"] == "c-repair"
    assert listing["facets"] == dict(
        outcomes=["ERROR", "FAIL", "PASS", "TIMEOUT"],
        error_signatures=["tool_call:lookup:MissingPolicy"],
        rubric_dimensions=["accuracy"],
        annotation_tags=["policy"],
        models=["robot"],
        source_formats=["utp"],
        groups=[],
        ungrouped_count=7,
    )
    for path in (
        "/api/trajectories/missing/waterfall",
        "/api/trajectories/missing/grades",
    ):
        assert client.get(path).status_code == 404

    # Single delete and batch delete.
    assert client.delete("/api/trajectories/b-only").json() == {"deleted": "b-only"}
    assert client.delete("/api/trajectories/b-only").status_code == 404
    batch = client.post(
        "/api/trajectories/batch-delete", json={"trajectory_ids": ["b-cut", "b-infra", "missing"]}
    )
    assert batch.status_code == 200
    assert sorted(batch.json()["deleted"]) == ["b-cut", "b-infra"] and batch.json()["count"] == 2
    assert fetch(client, "/api/trajectories")["total"] == 4


def test_filter_sort_search_and_paginate_trajectories(client):
    def page(**options):
        return fetch(client, "/api/trajectories", **options)

    filters = dict(
        outcome="FAIL,TIMEOUT",
        partial=False,
        rubric_dim="accuracy",
        min_score=1,
        max_score=1,
        tool_error_sig="MissingPol",
        min_duration_ms=240,
        max_duration_ms=240,
        min_cache_hit_rate=0.25,
        max_cache_hit_rate=0.25,
        annotated=True,
        tag="policy",
        model="robot",
        q="needle",
    )
    data = page(**filters)
    assert (data["total"], data["limit"], data["offset"]) == (1, 50, 0)
    item = data["items"][0]
    assert item["trajectory_id"] == "b-repair"
    assert item["title"] == "Repair order policy"
    assert item["total_tokens"] == 170 and item["cache_hit_rate"] == 0.25
    assert item["error_signatures"] == ["tool_call:lookup:MissingPolicy"]
    assert item["models"] == ["robot"]

    # Search matches trajectory_id / title even without matching span text.
    by_title = page(q="fixed")
    assert [r["trajectory_id"] for r in by_title["items"]] == ["c-repair"]

    # Missing values always sort last; pagination applies after filtering.
    asc = page(sort_by="duration_ms", sort_dir="asc", limit=2, offset=0)
    assert len(asc["items"]) == 2 and asc["total"] == 7
    full_asc = page(sort_by="duration_ms", sort_dir="asc")["items"]
    assert full_asc[-1]["trajectory_id"] == "b-only"


def test_waterfall_timing_prompts_and_evidence(client):
    data = fetch(client, TRAJ + "/waterfall")
    assert data["timeline"] == dict(origin_iso="2026-01-01T00:00:00Z", total_duration_ms=240)
    assert data["initial_system_prompt"]["span_uri"] == FIRST
    assert data["initial_system_prompt"]["ref"] is not None
    assert data["initial_system_prompt"]["preview"] == "Use index A."
    assert data["initial_system_prompt"]["has_more"] is False
    assert [t["turn_idx"] for t in data["turns"]] == [0, 2, 4]
    assert data["trajectory"]["final_output"] == {"result": "FAIL"}
    assert data["trajectory"]["input_payload"] == {"task": "repair"}
    triage = data["trajectory"]["triage"]
    assert triage["slowest_tool"]["uri"] == TOOL and triage["slowest_llm"]["uri"] == LLM
    assert triage["context_jumps"] == triage["spin_loops"] == []
    first = data["turns"][0]["spans"][0]
    llm, tool = data["turns"][1]["spans"]
    assert [s["rel_start_ms"] for s in (first, llm, tool)] == [10, 70, 150]
    assert [s["prompt_changed"] for s in (first, llm, tool)] == [False, True, False]
    assert llm["ttft_ms"] == 5 and llm["generation_ms"] == 75 and tool["generation_ms"] is None
    assert llm["preview"] == dict(
        input=None,
        output=None,
        reasoning="checked",
        text="found",
        error=None,
        tool_calls=[],
        tool_calls_preview='{"id":"1"}',
        input_messages=[],
        has_more_text=False,
    )
    assert tool["preview"]["input"] == '{"query":"needle"}'
    assert tool["preview"]["output"].startswith("報告🙂")
    assert tool["preview"]["error"] == "lookup raised MissingPolicy"
    doc_span, sub_span, user_span, guard_span = data["turns"][2]["spans"]
    assert doc_span["preview"]["input"] == "manual: policies"
    assert doc_span["preview"]["output"].startswith("1 docs · 報告🙂")
    assert sub_span["preview"]["input"] == "reviewer"
    assert user_span["preview"]["text"] == "thanks"
    assert guard_span["preview"]["input"] == "filter · output · warn · triggered"
    assert (
        tool["parent_span_id"] == "act"
        and tool["annotation_ids"] == ["pin"]
        and tool["annotation_tags"] == ["policy"]
    )
    assert tool["judge_evidence_refs"] == [
        dict(
            grade_id="review",
            grader_name="reviewer",
            dimension="accuracy",
            passed=False,
            score=1,
            max_score=3,
        )
    ]
    assert first["judge_evidence_refs"][0]["dimension"] is None
    assert data["grades"] == fetch(client, TRAJ + "/grades")["grades"]
    assert data["grades"][0]["judge_accounting"] == dict(
        model="judge", input_tokens=10, output_tokens=4, cost_usd=0.001, duration_ms=None
    )
    assert data["annotations"][0]["cli_command"] == "agenteval attribution-pack --annotation pin"
    regress_wf = fetch(client, "/api/trajectories/b-regress/waterfall")
    assert regress_wf["initial_system_prompt"]["ref"] is None
    assert regress_wf["initial_system_prompt"]["preview"] is None
    spans = regress_wf["turns"][0]["spans"]
    assert spans[1]["generation_ms"] is None and not any(s["prompt_changed"] for s in spans)


def test_four_dimension_inspector_and_unicode_blob_paging(client, monkeypatch):
    monkeypatch.setattr(BlobStore, "get_text", lambda *_: pytest.fail("unbounded blob read"))
    data = fetch(client, "/api/spans/detail", uri=LLM)
    assert data["meta"]["generation_ms"] == 75 and data["meta"]["uri"] == LLM
    prompt = data["system_prompt"]
    assert prompt["text"] == NEW and prompt["diff"]["previous_uri"] == FIRST
    assert (
        "-Use index A.\n+Use index B." in prompt["diff"]["text"]
        and prompt["inherited_from_uri"] is None
    )
    assert data["tools_schema"]["parsed"] == SCHEMA
    assert data["messages"]["total_count"] == 2 and not data["messages"]["truncated"]
    first, second = data["messages"]["items"]
    assert (
        first["thinking"] == "find policy"
        and first["tool_calls"] == [{"id": "1"}]
        and second["tool_call_id"] == "1"
    )
    assert data["response_message"] == dict(
        role="assistant",
        content="found",
        reasoning_content="checked",
        tool_calls=[{"id": "1"}],
        raw_blob_ref=None,
    )
    assert data["network_usage"] == dict(
        model="robot",
        response_model="robot-v1",
        endpoint="https://example.invalid/chat",
        http_status=200,
        duration_ms=80,
        ttft_ms=5,
        generation_ms=75,
        generation_tps=pytest.approx(5 / 0.075),
        total_tps=pytest.approx(5 / 0.080),
        retry_attempt=0,
        response_received=True,
        raw_error=None,
        request_headers={"X-Client": "tester"},
        sampling_params={"temperature": 0.25},
        input_tokens=80,
        cached_input_tokens=20,
        cache_write_tokens=2,
        output_tokens=5,
        reasoning_tokens=1,
        cache_hit_rate=0.25,
        provider_cost_usd=0.002,
    )
    tool = fetch(client, "/api/spans/detail", uri=TOOL)
    assert tool["meta"]["parent_span_uri"] == LLM
    assert (
        tool["system_prompt"]["text"] == NEW and tool["system_prompt"]["inherited_from_uri"] == LLM
    )
    assert tool["tools_schema"]["inherited_from_uri"] == LLM
    assert tool["tools_schema"]["parsed"] == SCHEMA
    io = tool["tool_io"]
    assert (
        io["tool_name"],
        io["call_id"],
        io["is_error"],
        io["error_type"],
        io["error_traceback"],
    ) == ("lookup", "1", True, "MissingPolicy", "lookup raised MissingPolicy")
    assert io["tool_definition"] == dict(
        name="lookup",
        description="Find a policy",
        parameters=None,
        raw={"name": "lookup", "description": "Find a policy"},
        raw_text='{"description":"Find a policy","name":"lookup"}',
        truncated=False,
        inherited_from_uri=LLM,
    )
    assert io["raw_arguments"]["parsed"] == {"query": "needle"}
    assert (
        tool["judge_references"][0]["dimension"] == "accuracy"
        and tool["annotations"][0]["annotation_id"] == "pin"
    )
    ref = io["raw_result"]["ref"]
    for off in (12345, len(LARGE) - 3, len(LARGE) + 4):
        page = fetch(client, "/api/spans/blob", ref=ref, offset=off, limit=13)
        assert {**page, "parsed": None} == fetch(
            client, "/api/spans/detail", uri=TOOL, offset=off, limit=13
        )["tool_io"]["raw_result"]
        assert (page["text"], page["total_chars"], page["truncated"], page["next_offset"]) == (
            LARGE[off : off + 13],
            len(LARGE),
            off + 13 < len(LARGE),
            off + 13 if off + 13 < len(LARGE) else None,
        )
    for sid, key, value in (
        ("doc", "source_id", "manual"),
        ("delegate", "child_trajectory_id", "child"),
        ("user", "should_terminate", True),
        ("guard", "action", "warn"),
    ):
        result = fetch(client, "/api/spans/detail", uri=format_span_uri("b-repair", 4, sid))
        assert result["extra"][key] == value
        if sid == "doc":
            assert result["extra"]["documents"][0]["text"]["truncated"]
    for uri, code in (("invalid", 400), ("eval://b-repair", 400), (LLM + "missing", 404)):
        assert client.get("/api/spans/detail", params={"uri": uri}).status_code == code
    for ref, code in (("bad-ref", 400), ("sha256:" + "0" * 64, 404)):
        assert client.get("/api/spans/blob", params={"ref": ref}).status_code == code
    for params in ({"offset": -1}, {"limit": 0}, {"limit": 128001}):
        assert client.get("/api/spans/detail", params={"uri": TOOL, **params}).status_code == 422


def test_large_offloaded_schema_history_and_envelope(client, ledger, monkeypatch):
    history = [{"role": "user", "content": LARGE}, {"role": "assistant", "content": "next"}]
    with AgentEvalStore(ledger) as writer:
        save(
            writer,
            "b-large",
            "large",
            "ERROR",
            spans=[
                step(
                    0,
                    "a",
                    "llm_call",
                    dict(
                        system_prompt=OLD,
                        tools_schema=[
                            {"description": LARGE},
                            {
                                "type": "function",
                                "function": {
                                    "name": "bash",
                                    "description": "Execute shell commands",
                                    "parameters": {
                                        "type": "object",
                                        "properties": {"command": {"type": "string"}},
                                    },
                                },
                            },
                            {
                                "name": "read_file",
                                "description": "Read a file",
                                "input_schema": {"type": "object"},
                            },
                        ],
                        messages=history,
                        response_message={"role": "assistant", "content": LARGE},
                        raw_error=LARGE,
                        response_received=False,
                    ),
                ),
                step(
                    0,
                    "t_bash",
                    "tool_call",
                    dict(tool_name="bash", raw_arguments={"command": "echo ok"}),
                    parent_span_id="a",
                ),
                step(
                    0,
                    "t_read",
                    "tool_call",
                    dict(tool_name="read_file", raw_arguments={"path": "a.txt"}),
                    parent_span_id="a",
                ),
                step(
                    1,
                    "tc_inline",
                    "llm_call",
                    dict(
                        response_message={
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "id": "call_1",
                                    "function": {
                                        "name": "read",
                                        "arguments": {"offset": 401, "limit": 500},
                                    },
                                }
                            ],
                        }
                    ),
                ),
                step(
                    1,
                    "tc_offloaded",
                    "llm_call",
                    dict(
                        response_message={
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "id": "call_2",
                                    "function": {
                                        "name": "write",
                                        "arguments": {"path": "out.md", "content": LARGE},
                                    },
                                }
                            ],
                        }
                    ),
                ),
            ],
        )
    monkeypatch.setattr(BlobStore, "get_text", lambda *_: pytest.fail("whole offloaded field read"))
    wf_large = fetch(client, "/api/trajectories/b-large/waterfall")
    large_preview = wf_large["turns"][0]["spans"][0]["preview"]
    assert large_preview["text"].startswith("報告🙂") and large_preview["has_more_text"] is True
    assert large_preview["input_messages"] and large_preview["input_messages"][0].startswith("報告🙂")
    assert large_preview["error"].startswith("報告🙂")
    tc_inline_preview, tc_offloaded_preview = (
        s["preview"] for s in wf_large["turns"][1]["spans"]
    )
    assert tc_inline_preview["text"] is None and tc_inline_preview["reasoning"] is None
    assert tc_inline_preview["tool_calls"] == ["read"]
    assert tc_inline_preview["tool_calls_preview"] == 'read({"limit":500,"offset":401})'
    assert tc_offloaded_preview["tool_calls"] == ["write"]
    assert tc_offloaded_preview["tool_calls_preview"].startswith('write({"content":"報告🙂')
    uri = "eval://b-large/turn/0/span/a"
    data = fetch(client, "/api/spans/detail", uri=uri, limit=64)
    schema, messages = data["tools_schema"], data["messages"]
    assert schema["truncated"] and schema["parsed"] is None and len(schema["text"]) == 64
    assert messages["truncated"] and messages["total_count"] == 2
    assert messages["items"][0]["content"] == LARGE[:64] and messages["raw_blob_ref"].startswith(
        "sha256:"
    )
    assert (
        data["response_message"]["content"] == LARGE[:64]
        and data["response_message"]["raw_blob_ref"]
    )
    later = fetch(client, "/api/spans/detail", uri=uri, offset=73, limit=17)
    assert later["network_usage"]["raw_error"] == LARGE[73:90]
    assert later["network_usage"]["response_received"] is False
    assert (
        later["tools_schema"]["text"]
        == fetch(client, "/api/spans/blob", ref=schema["ref"], offset=73, limit=17)["text"]
    )
    bash_detail = fetch(client, "/api/spans/detail", uri="eval://b-large/turn/0/span/t_bash")
    assert bash_detail["tools_schema"]["inherited_from_uri"] == uri
    assert bash_detail["tool_io"]["tool_definition"]["name"] == "bash"
    assert bash_detail["tool_io"]["tool_definition"]["description"] == "Execute shell commands"
    assert bash_detail["tool_io"]["tool_definition"]["parameters"]["type"] == "object"
    assert bash_detail["tool_io"]["tool_definition"]["truncated"] is False
    read_detail = fetch(client, "/api/spans/detail", uri="eval://b-large/turn/0/span/t_read")
    assert read_detail["tool_io"]["tool_definition"]["description"] == "Read a file"
    assert read_detail["tool_io"]["tool_definition"]["parameters"] == {"type": "object"}


def test_prompt_changes_follow_llm_order_even_within_a_turn(client, ledger):
    with AgentEvalStore(ledger) as writer:
        save(
            writer,
            "b-prompts",
            "prompts",
            "PASS",
            spans=[
                step(0, "before", "tool_call", {"tool_name": "first"}),
                step(0, "a", "llm_call", {"system_prompt": OLD}),
                step(0, "b", "llm_call", {"system_prompt": OLD}),
                step(0, "tool", "tool_call", {"tool_name": "lookup"}),
                step(0, "c", "llm_call", {"system_prompt": NEW}),
                step(0, "d", "llm_call", {}),
            ],
        )
    spans = fetch(client, "/api/trajectories/b-prompts/waterfall")["turns"][0]["spans"]
    assert [s["prompt_changed"] for s in spans] == [False, False, False, False, True, True]

    def prompt(sid):
        return fetch(client, "/api/spans/detail", uri=f"eval://b-prompts/turn/0/span/{sid}")[
            "system_prompt"
        ]

    assert prompt("before")["inherited_from_uri"] is None and prompt("before")["text"] is None
    assert prompt("tool")["inherited_from_uri"] == spans[2]["uri"]
    assert prompt("c")["diff"]["previous_uri"] == spans[2]["uri"]


def test_calibrations_preserve_original_grade_and_export(client):
    url = "/api/grades/review/calibrate"
    body = dict(
        dimension_name="accuracy",
        calibrated_score=3,
        calibrated_passed=True,
        reviewer="engineer",
        rationale="verified from output",
    )
    saved = client.post(url, json=body)
    assert saved.status_code == 201
    record = saved.json()
    assert record == {
        **body,
        "grade_id": "review",
        "trajectory_id": "b-repair",
        "original_score": 1,
        "original_passed": False,
        "evidence_span_uris": [TOOL],
        "created_at": record["created_at"],
        "calibration_id": record["calibration_id"],
    }
    grade = fetch(client, TRAJ + "/grades")["grades"][0]
    assert grade["dimensions"][0]["score"] == 1 and grade["calibrations"] == [record]
    assert fetch(client, TRAJ + "/waterfall")["grades"] == [grade]
    assert fetch(client, "/api/calibrations") == {"calibrations": [record]}
    assert fetch(client, "/api/calibrations", trajectory_id="c-repair") == {"calibrations": []}
    download = client.get("/api/calibrations", params=dict(trajectory_id="b-repair", format="jsonl"))
    assert (
        download.headers["content-type"] == "application/x-ndjson"
        and "attachment" in download.headers["content-disposition"]
    )
    assert [json.loads(line) for line in download.text.splitlines()] == [record]
    for extra, code in (
        ({"calibrated_score": 4}, 400),
        ({"dimension_name": "unknown"}, 400),
        ({"evidence_span_uris": ["eval://c-repair/turn/2/span/tool"]}, 400),
        ({"original_score": 0}, 409),
        ({"evidence_span_uris": [TOOL + "missing"]}, 404),
    ):
        assert client.post(url, json=body | extra).status_code == code
    assert client.post(url, json={"rationale": "empty"}).status_code == 422
    assert client.post("/api/grades/unknown/calibrate", json=body).status_code == 404


def test_annotation_lifecycle_copy_command_and_pack(client):
    url = "/api/annotations"
    body = dict(
        trajectory_id="b-repair",
        span_uri=TOOL,
        tags=["review soon"],
        note="read the failure",
        field_path="raw_result",
        snippet="excerpt",
        author="engineer",
    )
    response = client.post(url, json=body)
    assert response.status_code == 201
    created = response.json()
    aid = created["annotation_id"]
    cmd = "agenteval attribution-pack --annotation " + aid
    assert created["turn_idx"] == 2 and created["cli_command"] == cmd
    assert fetch(
        client, url, trajectory_id="b-repair", span_uri=TOOL, tag="review soon"
    ) == {"annotations": [created]}
    assert fetch(client, url, span_uri=FIRST)["annotations"] == []
    result = fetch(client, "/api/attribution-pack", annotation_id=aid, max_chars=3200)
    assert result["cli_command"] == cmd and len(result["text"]) <= result["max_chars"] == 3200
    (case,) = result["items"]
    assert case["annotation"]["note"] == body["note"] and case["target_span"]["uri"] == TOOL
    assert case["turn_system_prompt"] == NEW and case["relevant_tools_schema"] == SCHEMA
    assert case["causal_context"]["action_topology"].endswith("tool:lookup[ERR](20ms)")
    by_tag = fetch(client, "/api/attribution-pack", tag="review soon", trajectory_id="b-repair")
    assert by_tag["cli_command"] == (
        "agenteval attribution-pack --tag 'review soon' --trajectory b-repair"
    )
    assert by_tag["items"][0]["annotation"]["annotation_id"] == aid
    changes = dict(
        tags=["resolved"],
        status="closed",
        note="done",
        author=None,
        field_path="raw_arguments",
        snippet=None,
    )
    updated = client.patch(url + "/" + aid, json=changes)
    assert updated.status_code == 200 and updated.json() | changes == updated.json()
    assert fetch(client, url, tag="resolved")["annotations"] == [updated.json()]
    for params in ({"span_uri": FIRST, "turn_idx": 2}, {"span_uri": TOOL, "trajectory_id": "b-only"}):
        assert client.post(url, json=body | params).status_code == 400
    assert client.post(url, json=body | {"trajectory_id": "missing"}).status_code == 404
    assert client.patch(url + "/" + aid, json={"trajectory_id": "c-repair"}).status_code == 422
    assert (
        client.delete(url + "/" + aid).status_code == 200
        and not fetch(client, url, tag="resolved")["annotations"]
    )
    assert (
        client.delete(url + "/" + aid).status_code
        == client.patch(url + "/" + aid, json={"note": "gone"}).status_code
        == 404
    )
    assert client.get("/api/attribution-pack", params={"annotation_id": aid}).status_code == 404
    assert client.get("/api/attribution-pack").status_code == 400


@pytest.mark.parametrize("fmt", ["json", "jsonl", "yaml"])
def test_regression_case_downloads_keep_snapshots(client, fmt):
    url = "/api/badcases/export"
    r = client.post(url, json=dict(tag="policy", format=fmt))
    assert r.status_code == 200
    data = r.json()
    assert (data["count"], data["format"]) == (1, fmt) and data["filename"].endswith("." + fmt)
    if fmt == "jsonl":
        cases = [json.loads(line) for line in data["content"].splitlines()]
    else:
        cases = (json.loads if fmt == "json" else yaml.safe_load)(data["content"])["cases"]
    assert cases == data["cases"] and cases[0]["pre_step_snapshot"] == dict(
        system_prompt=NEW, messages=MESSAGES
    )
    early = client.post(
        url,
        json=dict(trajectory_ids=["b-repair"], max_turn_by_trajectory={"b-repair": 0}),
    ).json()
    assert early["cases"][0]["pre_step_snapshot"] == dict(system_prompt=OLD, messages=[])
    timeout = client.post(url, json=dict(outcomes=["TIMEOUT"])).json()
    assert [c["task_id"] for c in timeout["cases"]] == ["timed"]
    assert client.post(url, json=dict(trajectory_ids=["absent"])).status_code == 404


def test_static_spa_assets_traversal_and_cors(tmp_path):
    site = tmp_path / "site"
    assets = site / "assets"
    assets.mkdir(parents=True)
    (assets / "app.js").write_text("fixture")
    (site / "index.html").write_text("<title>Workbench fixture</title>")
    (site / "favicon.svg").write_text("<svg/>")
    secret = tmp_path / "outside"
    secret.write_text("outside-content")
    (site / "link").symlink_to(secret)
    (assets / "link").symlink_to(secret)
    with TestClient(create_ui_app(tmp_path / "db", static_dir=site)) as client:
        for url in ("/", "/trajectories", "/unknown", "/docs"):
            r = client.get(url)
            assert r.status_code == 200 and r.text == "<title>Workbench fixture</title>"
        assert (
            client.get("/assets/app.js").text == "fixture"
            and client.get("/favicon.svg").text == "<svg/>"
        )
        for url in (
            "/api",
            "/api/unknown",
            "/assets/missing.js",
            "/%2e%2e/%2e%2e/etc/passwd",
            "/assets/%2e%2e/outside",
            "/link",
            "/assets/link",
        ):
            assert client.get(url).status_code == 404
        for origin in ("http://localhost:5173", "http://127.0.0.1:5173", "https://example.org"):
            r = client.get("/api/health", headers={"Origin": origin})
            assert r.headers.get("access-control-allow-origin") == (
                origin if origin.endswith(":5173") else None
            )
    with TestClient(create_ui_app(tmp_path / "db", static_dir=tmp_path / "empty")) as client:
        r = client.get("/deep/link")
        assert r.status_code == 200 and "API is active" in r.text and "compiled" in r.text


def test_parallel_requests_observe_committed_writes(client, ledger):
    def note(i):
        r = client.post("/api/annotations", json=dict(trajectory_id="b-only", note=str(i)))
        r.raise_for_status()
        count = len(fetch(client, "/api/annotations", trajectory_id="b-only")["annotations"])
        return r.json()["annotation_id"], count

    with ThreadPoolExecutor(max_workers=8) as workers:
        records = list(workers.map(note, range(20)))
    assert len({aid for aid, _ in records}) == 20 and max(n for _, n in records) == 20
    with AgentEvalStore(ledger) as writer:
        save(writer, "live", "live-task", "PASS")
    assert fetch(client, "/api/trajectories/live/waterfall")["trajectory"]["outcome"] == "PASS"


def test_bare_cli_launches_workbench_with_fixed_home_store_independent_of_cwd(
    tmp_path, monkeypatch
):
    import webbrowser

    import uvicorn

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    random_cwd = tmp_path / "somewhere-else"
    random_cwd.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("AGENTEVAL_STORE_DIR", raising=False)
    monkeypatch.chdir(random_cwd)

    calls, opened = [], []

    def serve(app, *, host, port):
        with TestClient(app) as client:
            calls.append((host, port, fetch(client, "/api/health")["store_dir"]))

    monkeypatch.setattr(uvicorn, "run", serve)
    monkeypatch.setattr(webbrowser, "open", opened.append)

    runner = CliRunner()
    expected_store = str((fake_home / ".agenteval").resolve())

    # Bare `agenteval` starts workbench on ~/.agenteval and opens browser by default.
    res = runner.invoke(cli, [])
    assert res.exit_code == 0, res.output
    assert calls[-1] == ("127.0.0.1", 8765, expected_store)
    assert opened == ["http://127.0.0.1:8765"]
    assert not (random_cwd / ".agenteval").exists()

    # `--no-open` skips opening browser, and `--store-dir` overrides the global default.
    opened.clear()
    custom = tmp_path / "custom-store"
    res2 = runner.invoke(
        cli, ["--host", "localhost", "--port", "9001", "--store-dir", str(custom), "--no-open"]
    )
    assert res2.exit_code == 0, res2.output
    assert calls[-1] == ("localhost", 9001, str(custom.resolve()))
    assert opened == []


def test_packaged_workbench_serves_compiled_entry_and_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    static = files("agenteval.ui").joinpath("static")
    with TestClient(create_ui_app(tmp_path / "ledger")) as client:
        index = client.get("/")
        assert index.status_code == 200 and index.content == static.joinpath("index.html").read_bytes()
        assert 'id="root"' in index.text
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index.text)
        assert {Path(asset).suffix for asset in assets} >= {".js", ".css"}
        for asset in assets:
            response = client.get(asset)
            assert response.status_code == 200 and response.content
            assert response.content == static.joinpath(asset.lstrip("/")).read_bytes()
            mime = response.headers["content-type"]
            assert ("javascript" if asset.endswith(".js") else "text/css") in mime


def _utp_lines(*records: dict | str) -> bytes:
    return ("\n".join(r if isinstance(r, str) else json.dumps(r) for r in records) + "\n").encode(
        "utf-8"
    )


def _virgo_session_lines(session_id: str, prompt: str, attempt_id: str = "att1") -> bytes:
    records = [
        {
            "type": "session",
            "version": 1,
            "id": session_id,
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
            "message": {"role": "user", "content": prompt, "timestamp": 1796545260.0},
        },
        {
            "type": "custom",
            "id": "a1s",
            "parent_id": "u1",
            "timestamp": "2026-12-06T16:21:00",
            "kind": "model_attempt_start",
            "data": {
                "model_call_id": "mc1",
                "attempt": 1,
                "attempt_id": attempt_id,
                "model": "demo-virgo",
                "provider": "openai",
                "api": "openai",
            },
        },
        {
            "type": "custom",
            "id": "a1e",
            "parent_id": "a1s",
            "timestamp": "2026-12-06T16:21:02",
            "kind": "model_attempt_end",
            "data": {
                "model_call_id": "mc1",
                "attempt": 1,
                "attempt_id": attempt_id,
                "stop_reason": "stop",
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
                "model": "demo-virgo",
                "timestamp": 1796545260.5,
                "stop_reason": "stop",
                "usage": {"input": 50, "output": 15, "cache_read": 100, "cache_write": 0},
                "content": [{"type": "text", "text": "Done."}],
            },
        },
        {
            "type": "custom",
            "id": "re1",
            "parent_id": "m1",
            "timestamp": "2026-12-06T16:21:02",
            "kind": "transcript_run_end",
            "data": {"agent": "main"},
        },
    ]
    return _utp_lines(*records)


def test_ui_ingest_upload_utp_diagnostics_redaction_and_reupload(tmp_path):
    store_dir = tmp_path / "ledger"
    with TestClient(create_ui_app(store_dir)) as client:
        assert fetch(client, "/api/trajectories")["items"] == []

        broken = _utp_lines(
            {
                "schema_version": "utp/2.0",
                "record_type": "trajectory_start",
                "trajectory_id": "t1",
                "task_id": "task-1",
                "input_payload": {"prompt": "secret sk-ant-abcdefgh1234 INTERNAL-999"},
            },
            "{not valid json",
            {
                "schema_version": "utp/2.0",
                "record_type": "span",
                "trajectory_id": "t1",
                "turn_idx": 0,
                "span_id": "s1",
                "span_type": "llm_call",
                "payload": {
                    "model": "demo",
                    "messages": [{"role": "user", "content": "hello"}],
                    "response_message": {"role": "assistant", "content": "world"},
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
            },
            {
                "schema_version": "utp/2.0",
                "record_type": "trajectory_end",
                "trajectory_id": "t1",
                "outcome": "PASS",
                "final_output": "ok",
            },
        )
        r = client.post(
            "/api/ingest/upload",
            files=[("files", ("trace.jsonl", broken, "application/x-ndjson"))],
            data={
                "relative_paths": ["trace.jsonl"],
                "format": "auto",
                "redact_patterns": ["INTERNAL-[0-9]+"],
                "use_default_redaction": "true",
            },
        )
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["detected_format"] == "utp"
        assert (res["files"], res["records"], res["spans"], res["trajectories"]) == (1, 3, 1, 1)
        assert (res["diagnostics"], res["partial_trajectories"]) == (1, 1)
        assert res["trajectory_ids"] == ["t1"]
        assert len(res["diagnostic_samples"]) == 1
        diag = res["diagnostic_samples"][0]
        assert diag["source_path"] == "trace.jsonl"
        assert diag["line_number"] == 2 and diag["code"] == "MALFORMED_JSON"

        wf = fetch(client, "/api/trajectories/t1/waterfall")
        assert wf["trajectory"]["partial"] is True
        assert wf["trajectory"]["input_payload"]["prompt"] == f"secret {MASK} {MASK}"

        fixed = _utp_lines(
            {
                "schema_version": "utp/2.0",
                "record_type": "trajectory_start",
                "trajectory_id": "t1",
                "task_id": "task-1",
                "input_payload": {"prompt": "clean"},
            },
            {
                "schema_version": "utp/2.0",
                "record_type": "trajectory_end",
                "trajectory_id": "t1",
                "outcome": "PASS",
                "final_output": "ok",
            },
        )
        r2 = client.post(
            "/api/ingest/upload",
            files=[("files", ("trace.jsonl", fixed, "application/x-ndjson"))],
            data={"relative_paths": ["trace.jsonl"], "format": "utp"},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["diagnostics"] == 0 and r2.json()["partial_trajectories"] == 0
        assert fetch(client, "/api/trajectories/t1/waterfall")["trajectory"]["partial"] is False


def test_ui_ingest_upload_virgo_single_and_workspace_folder(tmp_path):
    store_dir = tmp_path / "ledger"
    with TestClient(create_ui_app(store_dir)) as client:
        single = _virgo_session_lines("solo-session-42", "check virgo upload")
        r1 = client.post(
            "/api/ingest/upload",
            files=[("files", ("session.jsonl", single, "application/x-ndjson"))],
            data={"relative_paths": ["session.jsonl"], "format": "auto"},
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["detected_format"] == "virgo"
        assert body1["trajectory_ids"] == ["solo-session-42"]
        wf1 = fetch(client, "/api/trajectories/solo-session-42/waterfall")
        assert wf1["trajectory"]["metadata"]["source_path"] == "upload:session.jsonl"

        sse_chunk = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "model": "demo-virgo",
            "choices": [{"index": 0, "delta": {"content": "Done."}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 150,
                "completion_tokens": 15,
                "prompt_tokens_details": {"cached_tokens": 100},
                "completion_tokens_details": {"reasoning_tokens": 7},
            },
        }
        sse_body = f"data: {json.dumps(sse_chunk)}\n\ndata: [DONE]\n".encode()
        ws_meta = json.dumps({"version": 1, "cwd": "/tmp/ws", "created_at": 1796545254.0}).encode()
        r2 = client.post(
            "/api/ingest/upload",
            files=[
                ("files", (".DS_Store", b"junk", "application/octet-stream")),
                ("files", (".workspace.json", ws_meta, "application/json")),
                ("files", ("session.jsonl", _virgo_session_lines("ws-s1", "hello"), "text/plain")),
                ("files", ("att1.1.body", sse_body, "text/plain")),
            ],
            data={
                "relative_paths": [
                    "demo-virgo-ws/.DS_Store",
                    "demo-virgo-ws/.workspace.json",
                    "demo-virgo-ws/20261206-162054_ws1/session.jsonl",
                    "demo-virgo-ws/20261206-162054_ws1/responses/att1.1.body",
                ],
                "format": "auto",
            },
        )
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        assert body2["detected_format"] == "virgo"
        assert body2["skipped_files"] == 1
        assert body2["trajectory_ids"] == ["20261206-162054_ws1"]
        wf2 = fetch(client, "/api/trajectories/20261206-162054_ws1/waterfall")
        assert wf2["trajectory"]["metadata"]["source_path"] == "upload:demo-virgo-ws"
        assert wf2["trajectory"]["total_reasoning_tokens"] == 7


def test_ui_ingest_local_path_and_security_validation(tmp_path):
    store_dir = tmp_path / "ledger"
    utp_file = tmp_path / "local.jsonl"
    utp_file.write_bytes(
        _utp_lines(
            {
                "schema_version": "utp/2.0",
                "record_type": "trajectory_start",
                "trajectory_id": "disk-t1",
                "task_id": "disk-task",
            },
            {
                "schema_version": "utp/2.0",
                "record_type": "trajectory_end",
                "trajectory_id": "disk-t1",
                "outcome": "FAIL",
                "final_output": "nope",
            },
        )
    )
    virgo_dir = tmp_path / "virgo-local"
    (virgo_dir / "session-a").mkdir(parents=True)
    (virgo_dir / "session-a" / "session.jsonl").write_bytes(_virgo_session_lines("sa", "hi"))
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()

    with TestClient(create_ui_app(store_dir)) as client:
        r_utp = client.post("/api/ingest/path", json={"path": str(utp_file)})
        assert r_utp.status_code == 200, r_utp.text
        assert r_utp.json()["detected_format"] == "utp"
        assert r_utp.json()["trajectory_ids"] == ["disk-t1"]

        r_virgo = client.post(
            "/api/ingest/path",
            json={"path": str(virgo_dir), "format": "virgo"},
        )
        assert r_virgo.status_code == 200, r_virgo.text
        assert r_virgo.json()["detected_format"] == "virgo"
        assert r_virgo.json()["trajectory_ids"] == ["session-a"]

        for payload in (
            {"path": str(tmp_path / "missing.jsonl")},
            {"path": str(empty_dir)},
            {"path": str(utp_file), "format": "virgo"},
            {"path": str(utp_file), "redact_patterns": ["[unclosed"]},
        ):
            assert client.post("/api/ingest/path", json=payload).status_code == 400

        utp_bytes = utp_file.read_bytes()
        for rel in ("../escape.jsonl", "/abs/trace.jsonl", "a/../../b.jsonl"):
            resp = client.post(
                "/api/ingest/upload",
                files=[("files", ("x.jsonl", utp_bytes, "text/plain"))],
                data={"relative_paths": [rel]},
            )
            assert resp.status_code == 400

        resp_non_jsonl = client.post(
            "/api/ingest/upload",
            files=[("files", ("notes.txt", b"hello", "text/plain"))],
            data={"relative_paths": ["notes.txt"]},
        )
        assert resp_non_jsonl.status_code == 400

        resp_dup = client.post(
            "/api/ingest/upload",
            files=[
                ("files", ("a.jsonl", utp_bytes, "text/plain")),
                ("files", ("a.jsonl", utp_bytes, "text/plain")),
            ],
            data={"relative_paths": ["dir/a.jsonl", "dir/a.jsonl"]},
        )
        assert resp_dup.status_code == 400

        resp_mismatch = client.post(
            "/api/ingest/upload",
            files=[("files", ("a.jsonl", utp_bytes, "text/plain"))],
            data={"relative_paths": ["a.jsonl", "b.jsonl"]},
        )
        assert resp_mismatch.status_code == 400

        resp_bad_fmt = client.post(
            "/api/ingest/upload",
            files=[("files", ("a.jsonl", utp_bytes, "text/plain"))],
            data={"relative_paths": ["a.jsonl"], "format": "virgo"},
        )
        assert resp_bad_fmt.status_code == 400


@pytest.mark.parametrize(("prefix", "main_id"), [("", "demo"), ("workspace/session/", "session")])
def test_upload_virgo_subagent_with_wire_artifacts(tmp_path, prefix, main_id):
    def custom(kind, **data):
        return {"type": "custom", "kind": kind, "data": data}

    def message(role, content, attempt_id=None, **fields):
        return {
            "type": "message",
            "attempt_id": attempt_id,
            "message": {"role": role, "content": content, **fields},
        }

    def call(name, cid, **arguments):
        return {"type": "tool_call", "name": name, "id": cid, "arguments": arguments}

    def start(sid, **data):
        return custom("model_attempt_start", attempt_id=sid, **data)

    def end(sid, **data):
        return custom("model_attempt_end", attempt_id=sid, **data)

    agent = "subagent-1"
    main = _utp_lines(
        {"type": "session", "id": "demo", "cwd": "/work"},
        message("user", "Investigate"),
        start("parent"),
        end("parent"),
        message(
            "assistant",
            [
                call("agent", "dispatch", description="Check docs", prompt="Read"),
                call("agent", "missing", prompt="Other"),
            ],
            "parent",
        ),
        start("failed", model_call_id="child-call", agent=agent),
        end("failed", stop_reason="error", error_kind="transient"),
        start("compact", agent=agent, purpose="compaction"),
        start("retry", model_call_id="child-call", attempt=2, agent=agent),
        end("compact"),
        end("retry"),
        start("finish", agent=agent),
        end("finish"),
        message(
            "toolResult",
            "child result",
            tool_name="agent",
            tool_call_id="dispatch",
            timestamp=20,
            details={"agent_id": agent, "duration": 0.5},
        ),
        message(
            "toolResult",
            "no transcript",
            tool_name="agent",
            tool_call_id="missing",
            details={"agent_id": "subagent-7"},
        ),
        start("last"),
        end("last"),
        message("assistant", "main done", "last"),
    )
    child = _utp_lines(
        {"type": "session", "id": agent},
        custom("subagent_identity", model="child-model", read_only=True),
        custom(
            "subagent_run", description="Check docs", parent_tool_call_id="dispatch", read_only=True
        ),
        message("user", "Read docs"),
        message("assistant", [call("read", "open", path="docs")]),
        message("toolResult", "child file", tool_name="read", tool_call_id="open"),
        message("assistant", "child done", "finish"),
        custom("subagent_status", status="done"),
    )
    parameters = {"type": "object", "properties": {"prompt": {"type": "string"}}}
    parent_schema = [
        {
            "type": "function",
            "function": {
                "name": "agent",
                "description": "Delegate a task",
                "parameters": parameters,
            },
        }
    ]
    child_schema = [{"name": "read", "description": "Read files", "parameters": {"type": "object"}}]

    def request(system, tools):
        return json.dumps(
            {"messages": [{"role": "system", "content": system}], "tools": tools}
        ).encode()

    files = {
        "session.jsonl": main,
        f"subagents/{agent}.jsonl": child,
        "requests/parent.1.json.gz": gzip.compress(request("parent system", parent_schema)),
        "requests/retry.1.json": request("child system", child_schema),
        "responses/retry.1.body": b'{"usage":{"prompt_tokens":42}}',
    }
    child_id = f"{main_id}--{agent}"
    with TestClient(create_ui_app(tmp_path / "db")) as client:
        upload = client.post(
            "/api/ingest/upload",
            files=[("files", (Path(name).name, blob)) for name, blob in files.items()],
            data={"relative_paths": [prefix + name for name in files]},
        )
        assert upload.status_code == 200, upload.text
        report = upload.json()
        assert report["detected_format"] == "virgo" and report["skipped_files"] == 0
        assert report["diagnostics"] == 0 and report["partial_trajectories"] == 0
        assert set(report["trajectory_ids"]) == {main_id, child_id}

        def waterfall(tid):
            wf = fetch(client, f"/api/trajectories/{tid}/waterfall")
            return wf["trajectory"], [s for turn in wf["turns"] for s in turn["spans"]]

        def detail(span):
            return fetch(client, "/api/spans/detail", uri=span["uri"])

        _, main_spans = waterfall(main_id)
        assert [s["span_type"] for s in main_spans] == [
            "llm_call",
            "subagent",
            "tool_call",
            "llm_call",
        ]
        owner, delegate, missing, last = main_spans
        link = detail(delegate)
        assert link["extra"]["child_trajectory_id"] == child_id
        assert (
            link["extra"]["task_summary"] == "Check docs"
            and link["extra"]["result_summary"] == "child result"
        )
        assert (
            link["meta"]["parent_span_uri"] == owner["uri"] and link["meta"]["duration_ms"] == 500
        )
        assert link["tools_schema"]["parsed"] == parent_schema
        assert link["tools_schema"]["inherited_from_uri"] == owner["uri"]
        io = link["tool_io"]
        assert (io["tool_name"], io["call_id"]) == ("agent", "dispatch")
        assert (io["tool_definition"]["description"], io["tool_definition"]["parameters"]) == (
            "Delegate a task",
            parameters,
        )
        assert "child_trajectory_id" not in detail(missing)["extra"]
        assert [m["content"] for m in detail(last)["messages"]["items"] if m["role"] == "tool"] == [
            "child result",
            "no transcript",
        ]

        traj, child_spans = waterfall(child_id)
        assert traj["title"] == "[subagent-1] Check docs"
        meta = traj["metadata"]
        assert meta["source_format"] == "virgo_subagent_session"
        assert (meta["parent_trajectory_id"], meta["agent_id"], meta["parent_tool_call_ids"]) == (
            main_id,
            agent,
            ["dispatch"],
        )
        assert (meta["cwd"], meta["read_only"], meta["status"]) == ("/work", True, "done")
        assert len(child_spans) == 5
        assert {s["span_id"]: s["purpose"] for s in child_spans if s["span_type"] == "llm_call"} == {
            "failed": None,
            "compact": "compaction",
            "retry": None,
            "finish": None,
        }
        assert all("metadata" not in s and "metadata_json" not in s for s in child_spans)
        child_detail = {s["span_id"]: detail(s) for s in child_spans}
        assert child_detail["failed"]["meta"]["status"] == "error"
        assert child_detail["compact"]["metadata"]["purpose"] == "compaction"
        retry = child_detail["retry"]
        assert retry["network_usage"]["input_tokens"] == 42 and retry["metadata"]["agent"] == agent
        assert retry["system_prompt"]["text"] == "child system"
        assert retry["tools_schema"]["parsed"] == child_schema
        assert child_detail["open"]["meta"]["parent_span_uri"] == retry["meta"]["uri"]
        assert child_detail["open"]["tool_io"]["tool_definition"]["description"] == "Read files"
        assert [
            m["content"] for m in child_detail["finish"]["messages"]["items"] if m["role"] == "tool"
        ] == ["child file"]


def test_groups_api_filtering_mutations_and_ingest_defaults(client, tmp_path):
    # Existing trajectories in ledger fixture are ungrouped.
    initial_groups = fetch(client, "/api/groups")
    assert initial_groups["groups"] == []
    assert initial_groups["ungrouped"]["total"] == 7
    assert initial_groups["total_all"] == 7

    # Ingesting a Virgo session folder without group_name MUST leave trajectories ungrouped.
    virgo_dir = tmp_path / "virgo_sessions" / "sess-1"
    virgo_dir.mkdir(parents=True)
    (virgo_dir / "session.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "session",
                        "version": 1,
                        "id": "virgo-sess-1",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "cwd": "/work/proj",
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "id": "m1",
                        "timestamp": "2026-01-01T00:00:01Z",
                        "message": {"role": "user", "content": "hello"},
                    }
                ),
                json.dumps(
                    {
                        "type": "message",
                        "id": "m2",
                        "timestamp": "2026-01-01T00:00:02Z",
                        "message": {"role": "assistant", "content": "hi"},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    r = client.post("/api/ingest/path", json={"path": str(virgo_dir.parent)})
    assert r.status_code == 200, r.text
    assert r.json()["trajectory_ids"] == ["sess-1"]
    wf = fetch(client, "/api/trajectories/sess-1/waterfall")
    assert wf["trajectory"]["group_name"] is None

    # Upload with explicit group_name assigns both parent and linked subagent child.
    trace_lines = "\n".join(
        [
            json.dumps(
                {
                    "schema_version": "utp/2.0",
                    "record_type": "trajectory_start",
                    "trajectory_id": "bench-p1",
                    "task_id": "task-01",
                    "title": "Bench Task 01",
                }
            ),
            json.dumps(
                {
                    "schema_version": "utp/2.0",
                    "record_type": "trajectory_end",
                    "trajectory_id": "bench-p1",
                    "outcome": "PASS",
                }
            ),
            json.dumps(
                {
                    "schema_version": "utp/2.0",
                    "record_type": "trajectory_start",
                    "trajectory_id": "bench-p1--sub",
                    "title": "Subagent",
                    "metadata": {"parent_trajectory_id": "bench-p1"},
                }
            ),
            json.dumps(
                {
                    "schema_version": "utp/2.0",
                    "record_type": "trajectory_end",
                    "trajectory_id": "bench-p1--sub",
                    "outcome": "UNSCORED",
                }
            ),
        ]
    ).encode()
    up = client.post(
        "/api/ingest/upload",
        files=[("files", ("bench.jsonl", trace_lines))],
        data={"relative_paths": ["bench.jsonl"], "group_name": "virgo-50/exp-1"},
    )
    assert up.status_code == 200, up.text
    assert set(up.json()["trajectory_ids"]) == {"bench-p1", "bench-p1--sub"}

    # Filtering by group and include_subagents.
    grp_main = fetch(
        client, "/api/trajectories", group_name="virgo-50/exp-1", include_subagents=False
    )
    assert [i["trajectory_id"] for i in grp_main["items"]] == ["bench-p1"]
    assert grp_main["facets"]["groups"][0]["total"] == 1
    assert grp_main["facets"]["groups"][0]["subagent_count"] == 1
    grp_all = fetch(client, "/api/trajectories", group_name="virgo-50/exp-1", include_subagents=True)
    assert {i["trajectory_id"] for i in grp_all["items"]} == {"bench-p1", "bench-p1--sub"}
    ungrouped = fetch(client, "/api/trajectories", ungrouped=True, include_subagents=False)
    assert ungrouped["total"] == 8 and all(i["group_name"] is None for i in ungrouped["items"])

    # Batch assign cascades to children, and rename supports slashes & returns 409 on collision.
    assign = client.post(
        "/api/trajectories/group",
        json={"trajectory_ids": ["c-repair"], "group_name": "virgo-50/other"},
    )
    assert assign.status_code == 200 and assign.json()["count"] == 1
    conflict = client.post(
        "/api/groups/rename",
        json={"old_name": "virgo-50/exp-1", "new_name": "virgo-50/other"},
    )
    assert conflict.status_code == 409
    renamed = client.post(
        "/api/groups/rename",
        json={"old_name": "virgo-50/exp-1", "new_name": "virgo-50/exp-renamed"},
    )
    assert renamed.status_code == 200 and renamed.json()["updated"] == 2
    assert (
        fetch(client, "/api/trajectories/bench-p1--sub/waterfall")["trajectory"]["group_name"]
        == "virgo-50/exp-renamed"
    )

    # Delete group removes parent + child atomically without disturbing other trajectories.
    deleted = client.post("/api/groups/delete", json={"group_name": "virgo-50/exp-renamed"})
    assert deleted.status_code == 200
    assert set(deleted.json()["deleted"]) == {"bench-p1", "bench-p1--sub"}
    assert client.get("/api/trajectories/bench-p1/waterfall").status_code == 404
    assert client.get("/api/trajectories/bench-p1--sub/waterfall").status_code == 404
    assert client.get("/api/trajectories/sess-1/waterfall").status_code == 200
