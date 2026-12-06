"""Exercise the workbench through HTTP over a real WAL ledger and content-addressed blobs."""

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
    RunMetaRecord,
    SpanRecord,
    TrialEndRecord,
    TrialStartRecord,
    format_span_uri,
)
from agenteval.protocol.redaction import MASK
from agenteval.storage import AgentEvalStore
from agenteval.storage.blobs import BlobStore
from agenteval.ui import create_ui_app

RUN = "/api/runs/base"
TRIAL = RUN + "/trials/b-repair"
TOOL = "eval://base/b-repair/turn/2/span/tool"
LLM = "eval://base/b-repair/turn/2/span/act"
FIRST = "eval://base/b-repair/turn/0/span/start"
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


def save(store, run, task, outcome, *, partial=False, digest="v1", duration=20, spans=(), tid=None):
    tid = tid or run[0] + "-" + task
    ids = dict(run_id=run, trial_id=tid)
    store.save_attempt(
        TrialStartRecord(
            **ids,
            task_id=task,
            task_digest=digest,
            started_at="2026-01-01T00:00:00Z",
            input_payload={"task": task},
        ),
        [SpanRecord(**ids, **s) for s in spans],
        TrialEndRecord(
            **ids,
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


def repair_spans(base):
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
        30 if base else 45,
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
            is_error=base,
            error_type="MissingPolicy" if base else None,
            error_traceback="lookup raised MissingPolicy" if base else None,
        ),
        20,
        parent_span_id="act",
    )
    if base:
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
        yield step(4, "delegate", "subagent", dict(agent_name="reviewer", child_trial_id="child"))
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
        for run in ("base", "candidate"):
            base = run == "base"
            store.start_run(
                RunMetaRecord(
                    run_id=run,
                    sut_name="agent",
                    sut_version="1" if base else "2",
                    git_commit="abcd",
                    created_at="2026-01-01T00:00:00Z",
                )
            )
            save(
                store,
                run,
                "repair",
                "FAIL" if base else "PASS",
                duration=240 if base else 200,
                spans=repair_spans(base),
            )
            save(
                store,
                run,
                "regress",
                "PASS" if base else "TIMEOUT",
                spans=[
                    step(0, "a", "llm_call", {"input_tokens": 8, "output_tokens": 3}),
                    step(0, "b", "llm_call", {"input_tokens": 2, "ttft_ms": 11}),
                ],
            )
            save(store, run, "changed", "FAIL" if base else "PASS", digest=run)
            save(store, run, "cut", "PASS", partial=base)
            save(store, run, "infra", "ERROR" if base else "PASS")
            save(store, run, "timed", "TIMEOUT")
            save(
                store,
                run,
                "unchanged",
                "PASS",
                spans=[
                    step(
                        0,
                        "m",
                        "llm_call",
                        dict(input_tokens=10, cached_input_tokens=0, output_tokens=0),
                    )
                ],
            )
        save(store, "base", "only", "FAIL", duration=None)
        store.add_grade(
            GradeRecord.model_validate(
                dict(
                    grade_id="review",
                    run_id="base",
                    trial_id="b-repair",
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
            "base",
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


def test_dashboard_and_missing_records(client, ledger):
    assert fetch(client, "/api/health") == {"status": "ok", "store_dir": str(ledger)}
    base, cand = fetch(client, "/api/runs")["runs"]
    assert (
        base["run_id"],
        cand["run_id"],
        base["annotation_count"],
        base["calibration_count"],
    ) == ("base", "candidate", 1, 0)
    data = fetch(client, RUN + "/summary")
    assert [data["run"][k] for k in ("sut_name", "sut_version", "git_commit", "created_at")] == [
        "agent",
        "1",
        "abcd",
        "2026-01-01T00:00:00Z",
    ]
    s = data["summary"]
    assert s == base["summary"]
    assert (
        s["scored_trials"],
        s["partial_trials"]["count"],
        s["infra_excluded"],
        s["pass_rate"],
    ) == (6, 1, 1, 2 / 6)
    assert s["wilson_ci_95"] == pytest.approx([0.09677141, 0.70000668])
    assert s["total_tokens"]["observed"] == 2 and s["judge_accounting"]["judge_input_tokens"] == 10
    assert data["facets"] == dict(
        outcomes=["ERROR", "FAIL", "PASS", "TIMEOUT"],
        error_signatures=["tool_call:lookup:MissingPolicy"],
        rubric_dimensions=["accuracy"],
        annotation_tags=["policy"],
        models=["robot"],
    )
    for path in (
        "/api/runs/missing/summary",
        "/api/runs/missing/trials",
        RUN + "/trials/x/waterfall",
        RUN + "/trials/x/grades",
        "/api/diff?base=missing&cand=base",
        "/api/diff?base=base&cand=x",
    ):
        assert client.get(path).status_code == 404


def test_filter_sort_and_paginate_rollups(client):
    def page(**options):
        return fetch(client, RUN + "/trials", **options)

    def ids(**options):
        return [r["trial_id"] for r in page(**options)["items"]]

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
        q="needle",
    )
    data = page(**filters)
    assert (data["run_id"], data["total"], data["limit"], data["offset"]) == ("base", 1, 50, 0)
    assert data["items"] == [
        dict(
            trial_id="b-repair",
            task_id="repair",
            task_digest="v1",
            outcome="FAIL",
            partial=False,
            duration_ms=240,
            span_count=7,
            turn_count=3,
            llm_call_count=2,
            tool_call_count=1,
            tool_error_count=1,
            llm_error_count=0,
            total_input_tokens=160,
            total_cached_input_tokens=40,
            total_output_tokens=10,
            total_reasoning_tokens=2,
            total_tokens=170,
            has_missing_tokens=False,
            total_cost_usd=0.004,
            cache_hit_rate=0.25,
            error_signatures=["tool_call:lookup:MissingPolicy"],
            judge_score=1.5,
            judge_dimensions={"accuracy": {"score": 1, "max_score": 3, "passed": False}},
            annotation_count=1,
            annotation_tags=["policy"],
        )
    ]
    for key, miss in (
        ("partial", True),
        ("outcome", "PASS"),
        ("rubric_dim", "tone"),
        ("min_score", 2),
        ("max_score", 0),
        ("tool_error_sig", "KeyError"),
        ("max_duration_ms", 239),
        ("min_duration_ms", 241),
        ("max_cache_hit_rate", 0.24),
        ("min_cache_hit_rate", 0.26),
        ("annotated", False),
        ("tag", "pol"),
        ("q", "absent"),
    ):
        assert page(**(filters | {key: miss}))["total"] == 0
    assert ids(partial=True) == ["b-cut"]
    assert ids(annotated=False) == sorted(set(ids()) - {"b-repair"})
    assert ids(max_cache_hit_rate=0) == ["b-unchanged"]
    assert ids(min_score=1.5) == ["b-repair"]
    assert ids(outcome="FAIL,TIMEOUT") == ["b-changed", "b-only", "b-repair", "b-timed"]
    incomplete = next(r for r in page()["items"] if r["trial_id"] == "b-regress")
    assert incomplete["has_missing_tokens"] is True and incomplete["total_input_tokens"] == 10
    assert incomplete["total_tokens"] is None and incomplete["cache_hit_rate"] is None
    for key in ("cache_hit_rate", "total_tokens", "judge_score", "tool_error_count", "duration_ms"):
        assert ids(sort_by=key, sort_dir="desc", limit=1) == ["b-repair"]
    assert ids(sort_by="total_tokens", limit=2) == ["b-unchanged", "b-repair"]
    ordered = ids(sort_by="outcome", sort_dir="desc")
    part = page(sort_by="outcome", sort_dir="desc", offset=2, limit=3)
    assert [r["trial_id"] for r in part["items"]] == ordered[2:5]
    assert part["total"] == 8 and part["limit"] == 3 and part["offset"] == 2
    assert page(offset=200)["items"] == []
    for params in (
        {"limit": 501},
        {"limit": 0},
        {"offset": -1},
        {"sort_by": "score"},
        {"sort_dir": "up"},
    ):
        assert client.get(RUN + "/trials", params=params).status_code == 422


def test_search_applies_to_all_matching_trials_before_pagination(client, ledger):
    with AgentEvalStore(ledger) as writer:
        for i in range(25):
            save(
                writer,
                "base",
                "match-" + str(i),
                "PASS",
                spans=[step(0, "tool", "tool_call", {"tool_name": "commonterm"})],
            )
    page = fetch(client, RUN + "/trials", q="commonterm", offset=23, limit=2)
    assert page["total"] == 25 and len(page["items"]) == 2


def test_diff_pairing_turn_alignment_and_missing_metrics(client):
    result = fetch(client, "/api/diff", base="base", cand="candidate", resamples=50, seed=7)
    diff = result["diff"]
    assert (
        diff["fixed"] == ["repair"]
        and diff["regressed"] == ["regress"]
        and diff["paired_tasks"] == 4
    )
    rows = {r["task_id"]: r for r in result["task_rows"]}
    assert {k: r["category"] for k, r in rows.items()} == dict(
        repair="fixed",
        regress="regressed",
        changed="digest_mismatch",
        cut="partial_excluded",
        infra="infra_excluded",
        timed="still_failing",
        unchanged="still_passing",
        only="unmatched",
    )
    assert rows["repair"] == dict(
        task_id="repair",
        category="fixed",
        base_trial_id="b-repair",
        cand_trial_id="c-repair",
        base_outcome="FAIL",
        cand_outcome="PASS",
        base_partial=False,
        cand_partial=False,
        base_duration_ms=240,
        cand_duration_ms=200,
        base_tokens=170,
        cand_tokens=170,
    )
    assert rows["only"]["cand_partial"] is None and rows["only"]["cand_trial_id"] is None
    prefix = "/api/diff/base/candidate/task/"
    result = fetch(client, prefix + "repair")
    assert (
        result["base_trial"]["outcome"] == "FAIL" and result["cand_trial"]["trial_id"] == "c-repair"
    )
    assert result["digest_match"] is True and result["first_divergence_turn"] == 2
    assert result["metric_deltas"] == dict(
        duration_ms=-40, total_tokens=0, tool_error_count=-1, cache_hit_rate=0
    )
    first, second, last = result["aligned_turns"]
    assert first["turn_idx"] == 0 and not first["diverged"] and first["divergence_reasons"] == []
    assert second["diverged"] and "error_signature" in second["divergence_reasons"]
    assert second["base_spans"][1]["uri"] == TOOL and len(second["cand_spans"]) == 2
    assert last["turn_idx"] == 4 and last["diverged"] and not last["cand_spans"]
    assert fetch(client, prefix + "changed")["digest_match"] is False
    same = fetch(client, prefix + "regress")
    assert same["metric_deltas"]["total_tokens"] is None and same["first_divergence_turn"] is None
    assert fetch(client, prefix + "only")["cand_trial"] is None
    assert client.get(prefix + "missing").status_code == 404


def test_diff_detects_changed_tool_arguments_without_timing_or_status_changes(client, ledger):
    with AgentEvalStore(ledger) as writer:
        for run, query in (("base", "first query"), ("candidate", "second query")):
            save(
                writer,
                run,
                "lookup",
                "PASS",
                spans=[
                    step(0, "plan", "llm_call", {"system_prompt": "common"}),
                    step(
                        1,
                        "lookup",
                        "tool_call",
                        {"tool_name": "search", "raw_arguments": {"q": query}},
                    ),
                ],
            )
    diff = fetch(client, "/api/diff/base/candidate/task/lookup")
    assert diff["first_divergence_turn"] == 1
    assert "raw_arguments" in diff["aligned_turns"][1]["divergence_reasons"]


def test_waterfall_timing_prompts_and_evidence(client):
    data = fetch(client, TRIAL + "/waterfall")
    assert data["timeline"] == dict(origin_iso="2026-01-01T00:00:00Z", total_duration_ms=240)
    assert data["initial_system_prompt"]["span_uri"] == FIRST
    assert data["initial_system_prompt"]["ref"] is not None
    assert data["initial_system_prompt"]["preview"] == "Use index A."
    assert data["initial_system_prompt"]["has_more"] is False
    assert [t["turn_idx"] for t in data["turns"]] == [0, 2, 4]
    assert data["trial"]["final_output"] == {"result": "FAIL"} and data["trial"][
        "input_payload"
    ] == {"task": "repair"}
    triage = data["trial"]["triage"]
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
    assert data["grades"] == fetch(client, TRIAL + "/grades")["grades"]
    assert data["grades"][0]["judge_accounting"] == dict(
        model="judge", input_tokens=10, output_tokens=4, cost_usd=0.001, duration_ms=None
    )
    assert data["annotations"][0]["cli_command"] == "agenteval attribution-pack --annotation pin"
    regress_wf = fetch(client, RUN + "/trials/b-regress/waterfall")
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
        ("delegate", "child_trial_id", "child"),
        ("user", "should_terminate", True),
        ("guard", "action", "warn"),
    ):
        result = fetch(client, "/api/spans/detail", uri=format_span_uri("base", "b-repair", 4, sid))
        assert result["extra"][key] == value
        if sid == "doc":
            assert result["extra"]["documents"][0]["text"]["truncated"]
    for uri, code in (("invalid", 400), ("eval://base/b-repair", 400), (LLM + "missing", 404)):
        assert client.get("/api/spans/detail", params={"uri": uri}).status_code == code
    for ref, code in (("bad-ref", 400), ("sha256:" + "0" * 64, 404)):
        assert client.get("/api/spans/blob", params={"ref": ref}).status_code == code
    for params in ({"offset": -1}, {"limit": 0}, {"limit": 128001}):
        assert client.get("/api/spans/detail", params={"uri": TOOL, **params}).status_code == 422


def test_large_offloaded_schema_history_and_envelope(client, ledger, monkeypatch):
    # An oversized sibling (raw_error) also offloads the entire payload envelope.
    history = [{"role": "user", "content": LARGE}, {"role": "assistant", "content": "next"}]
    with AgentEvalStore(ledger) as writer:
        save(
            writer,
            "base",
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
    wf_large = fetch(client, RUN + "/trials/b-large/waterfall")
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
    uri = "eval://base/b-large/turn/0/span/a"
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
    bash_detail = fetch(client, "/api/spans/detail", uri="eval://base/b-large/turn/0/span/t_bash")
    assert bash_detail["tools_schema"]["inherited_from_uri"] == uri
    assert bash_detail["tool_io"]["tool_definition"]["name"] == "bash"
    assert bash_detail["tool_io"]["tool_definition"]["description"] == "Execute shell commands"
    assert bash_detail["tool_io"]["tool_definition"]["parameters"]["type"] == "object"
    assert bash_detail["tool_io"]["tool_definition"]["truncated"] is False
    read_detail = fetch(client, "/api/spans/detail", uri="eval://base/b-large/turn/0/span/t_read")
    assert read_detail["tool_io"]["tool_definition"]["description"] == "Read a file"
    assert read_detail["tool_io"]["tool_definition"]["parameters"] == {"type": "object"}


def test_prompt_changes_follow_llm_order_even_within_a_turn(client, ledger):
    with AgentEvalStore(ledger) as writer:
        save(
            writer,
            "base",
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
    spans = fetch(client, RUN + "/trials/b-prompts/waterfall")["turns"][0]["spans"]
    assert [s["prompt_changed"] for s in spans] == [False, False, False, False, True, True]

    def prompt(sid):
        return fetch(client, "/api/spans/detail", uri=f"eval://base/b-prompts/turn/0/span/{sid}")[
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
        "run_id": "base",
        "trial_id": "b-repair",
        "original_score": 1,
        "original_passed": False,
        "evidence_span_uris": [TOOL],
        "created_at": record["created_at"],
        "calibration_id": record["calibration_id"],
    }
    grade = fetch(client, TRIAL + "/grades")["grades"][0]
    assert grade["dimensions"][0]["score"] == 1 and grade["calibrations"] == [record]
    assert fetch(client, TRIAL + "/waterfall")["grades"] == [grade]
    assert fetch(client, "/api/calibrations") == {"calibrations": [record]}
    assert fetch(client, "/api/calibrations", run_id="candidate") == {"calibrations": []}
    download = client.get("/api/calibrations", params=dict(run_id="base", format="jsonl"))
    assert (
        download.headers["content-type"] == "application/x-ndjson"
        and "attachment" in download.headers["content-disposition"]
    )
    assert [json.loads(line) for line in download.text.splitlines()] == [record]
    for extra, code in (
        ({"calibrated_score": 4}, 400),
        ({"dimension_name": "unknown"}, 400),
        ({"evidence_span_uris": ["eval://candidate/c-repair/turn/2/span/tool"]}, 400),
        ({"original_score": 0}, 409),
        ({"evidence_span_uris": [TOOL + "missing"]}, 404),
    ):
        assert client.post(url, json=body | extra).status_code == code
    assert client.post(url, json={"rationale": "empty"}).status_code == 422
    assert client.post("/api/grades/unknown/calibrate", json=body).status_code == 404
    assert fetch(client, "/api/runs")["runs"][0]["calibration_count"] == 1


def test_annotation_lifecycle_copy_command_and_pack(client):
    url = "/api/annotations"
    body = dict(
        run_id="base",
        trial_id="b-repair",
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
        client, url, run_id="base", trial_id="b-repair", span_uri=TOOL, tag="review soon"
    ) == {"annotations": [created]}
    assert fetch(client, url, span_uri=FIRST)["annotations"] == []
    result = fetch(client, "/api/attribution-pack", annotation_id=aid, max_chars=3200)
    assert result["cli_command"] == cmd and len(result["text"]) <= result["max_chars"] == 3200
    (case,) = result["items"]
    assert case["annotation"]["note"] == body["note"] and case["target_span"]["uri"] == TOOL
    assert case["turn_system_prompt"] == NEW and case["relevant_tools_schema"] == SCHEMA
    assert case["causal_context"]["action_topology"].endswith("tool:lookup[ERR](20ms)")
    by_tag = fetch(client, "/api/attribution-pack", tag="review soon", run_id="base")
    assert by_tag["cli_command"] == "agenteval attribution-pack --tag 'review soon' --run base"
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
    for params in ({"span_uri": FIRST, "turn_idx": 2}, {"span_uri": TOOL, "trial_id": "b-only"}):
        assert client.post(url, json=body | params).status_code == 400
    assert client.post(url, json=body | {"trial_id": "missing"}).status_code == 404
    assert client.patch(url + "/" + aid, json={"run_id": "candidate"}).status_code == 422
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
    r = client.post(url, json=dict(run_id="base", tag="policy", format=fmt))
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
        url, json=dict(run_id="base", trial_ids=["b-repair"], max_turn_by_trial={"b-repair": 0})
    ).json()
    assert early["cases"][0]["pre_step_snapshot"] == dict(system_prompt=OLD, messages=[])
    timeout = client.post(url, json=dict(run_id="base", outcomes=["TIMEOUT"])).json()
    assert [c["task_id"] for c in timeout["cases"]] == ["timed"]
    assert client.post(url, json=dict(run_id="base", trial_ids=["absent"])).status_code == 404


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
        for url in ("/", "/runs/base/trials", "/unknown", "/docs"):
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
        r = client.post(
            "/api/annotations", json=dict(run_id="base", trial_id="b-only", note=str(i))
        )
        r.raise_for_status()
        count = fetch(client, "/api/runs")["runs"][0]["annotation_count"]
        return r.json()["annotation_id"], count

    with ThreadPoolExecutor(max_workers=8) as workers:
        records = list(workers.map(note, range(20)))
    assert len({aid for aid, _ in records}) == 20 and max(n for _, n in records) == 21
    with AgentEvalStore(ledger) as writer:
        writer.start_run(RunMetaRecord(run_id="live"))
    assert fetch(client, "/api/runs/live/summary")["summary"]["scored_trials"] == 0


def test_cli_ui_defaults_and_explicit_browser_open(tmp_path, monkeypatch):
    import webbrowser

    import uvicorn

    calls, opened = [], []

    def serve(app, *, host, port):
        with TestClient(app) as client:
            calls.append((host, port, fetch(client, "/api/health")["store_dir"]))

    monkeypatch.setattr(uvicorn, "run", serve)
    monkeypatch.setattr(webbrowser, "open", opened.append)
    runner = CliRunner()
    assert runner.invoke(cli, ["ui"], env={"AGENTEVAL_STORE_DIR": None}).exit_code == 0
    assert calls == [("127.0.0.1", 8765, str(Path(".agenteval")))] and opened == []
    args = ["ui", "--host", "localhost", "--port", "9001", "--store-dir", str(tmp_path), "--open"]
    assert runner.invoke(cli, args).exit_code == 0
    assert calls[-1] == ("localhost", 9001, str(tmp_path)) and opened == ["http://localhost:9001"]


def test_packaged_workbench_serves_compiled_entry_and_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # Installed users need only the Python server.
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
        assert fetch(client, "/api/runs")["runs"] == []

        broken = _utp_lines(
            {
                "record_type": "trial_start",
                "run_id": "upload-run",
                "trial_id": "t1",
                "task_id": "task-1",
                "input_payload": {"prompt": "secret sk-ant-abcdefgh1234 INTERNAL-999"},
            },
            "{not valid json",
            {
                "record_type": "span",
                "run_id": "upload-run",
                "trial_id": "t1",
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
                "record_type": "trial_end",
                "run_id": "upload-run",
                "trial_id": "t1",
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
        assert (res["files"], res["records"], res["spans"], res["trials"]) == (1, 3, 1, 1)
        assert (res["diagnostics"], res["partial_trials"]) == (1, 1)
        assert res["run_ids"] == ["upload-run"]
        assert res["imported_trials"] == [{"run_id": "upload-run", "trial_id": "t1"}]
        assert len(res["diagnostic_samples"]) == 1
        diag = res["diagnostic_samples"][0]
        assert diag["source_path"] == "trace.jsonl"
        assert diag["line_number"] == 2 and diag["code"] == "MALFORMED_JSON"

        wf = fetch(client, "/api/runs/upload-run/trials/t1/waterfall")
        assert wf["trial"]["partial"] is True
        assert wf["trial"]["input_payload"]["prompt"] == f"secret {MASK} {MASK}"

        # Re-uploading a fixed file with the same relative path clears the old diagnostic.
        fixed = _utp_lines(
            {
                "record_type": "trial_start",
                "run_id": "upload-run",
                "trial_id": "t1",
                "task_id": "task-1",
                "input_payload": {"prompt": "clean"},
            },
            {
                "record_type": "trial_end",
                "run_id": "upload-run",
                "trial_id": "t1",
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
        assert r2.json()["diagnostics"] == 0 and r2.json()["partial_trials"] == 0
        assert fetch(client, "/api/runs/upload-run/trials/t1/waterfall")["trial"]["partial"] is False

        # Run ID override places uploaded records under the requested run.
        r3 = client.post(
            "/api/ingest/upload",
            files=[("files", ("trace.jsonl", fixed, "application/x-ndjson"))],
            data={"relative_paths": ["trace.jsonl"], "run_id": "override-run"},
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["run_ids"] == ["override-run"]
        assert [run["run_id"] for run in fetch(client, "/api/runs")["runs"]] == [
            "override-run",
            "upload-run",
        ]


def test_ui_ingest_upload_virgo_single_and_workspace_folder(tmp_path):
    store_dir = tmp_path / "ledger"
    with TestClient(create_ui_app(store_dir)) as client:
        # 1) Single bare Virgo session.jsonl without run_id derives clean IDs from header.
        single = _virgo_session_lines("solo-session-42", "check virgo upload")
        r1 = client.post(
            "/api/ingest/upload",
            files=[("files", ("session.jsonl", single, "application/x-ndjson"))],
            data={"relative_paths": ["session.jsonl"], "format": "auto"},
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["detected_format"] == "virgo"
        assert body1["run_ids"] == ["solo-session-42"]
        assert body1["imported_trials"] == [
            {"run_id": "solo-session-42", "trial_id": "solo-session-42"}
        ]
        summary1 = fetch(client, "/api/runs/solo-session-42/summary")
        assert summary1["run"]["metadata"]["source_path"] == "upload:session.jsonl"

        # 2) Full Virgo workspace folder with .workspace.json, responses/*.body, and ignored .DS_Store.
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
        assert body2["run_ids"] == ["demo-virgo-ws"]
        assert body2["imported_trials"] == [
            {"run_id": "demo-virgo-ws", "trial_id": "20261206-162054_ws1"}
        ]
        summary2 = fetch(client, "/api/runs/demo-virgo-ws/summary")
        assert summary2["run"]["metadata"]["source_path"] == "upload:demo-virgo-ws"
        wf2 = fetch(client, "/api/runs/demo-virgo-ws/trials/20261206-162054_ws1/waterfall")
        assert wf2["trial"]["total_reasoning_tokens"] == 7


def test_ui_ingest_local_path_and_security_validation(tmp_path):
    store_dir = tmp_path / "ledger"
    utp_file = tmp_path / "local.jsonl"
    utp_file.write_bytes(
        _utp_lines(
            {
                "record_type": "trial_start",
                "run_id": "disk-run",
                "trial_id": "disk-t1",
                "task_id": "disk-task",
            },
            {
                "record_type": "trial_end",
                "run_id": "disk-run",
                "trial_id": "disk-t1",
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
        assert r_utp.json()["run_ids"] == ["disk-run"]

        r_virgo = client.post(
            "/api/ingest/path",
            json={"path": str(virgo_dir), "format": "virgo", "run_id": "local-virgo"},
        )
        assert r_virgo.status_code == 200, r_virgo.text
        assert r_virgo.json()["detected_format"] == "virgo"
        assert r_virgo.json()["run_ids"] == ["local-virgo"]

        # Error cases for local path ingest
        for payload in (
            {"path": str(tmp_path / "missing.jsonl")},
            {"path": str(empty_dir)},
            {"path": str(utp_file), "run_id": "bad run/id"},
            {"path": str(utp_file), "format": "virgo"},
            {"path": str(utp_file), "redact_patterns": ["[unclosed"]},
        ):
            assert client.post("/api/ingest/path", json=payload).status_code == 400

        # Error / security cases for file upload ingest
        utp_bytes = utp_file.read_bytes()
        for rel in ("../escape.jsonl", "/abs/trace.jsonl", "a/../../b.jsonl"):
            resp = client.post(
                "/api/ingest/upload",
                files=[("files", ("x.jsonl", utp_bytes, "text/plain"))],
                data={"relative_paths": [rel]},
            )
            assert resp.status_code == 400

        # Non-jsonl upload only
        resp_non_jsonl = client.post(
            "/api/ingest/upload",
            files=[("files", ("notes.txt", b"hello", "text/plain"))],
            data={"relative_paths": ["notes.txt"]},
        )
        assert resp_non_jsonl.status_code == 400

        # Duplicate relative path
        resp_dup = client.post(
            "/api/ingest/upload",
            files=[
                ("files", ("a.jsonl", utp_bytes, "text/plain")),
                ("files", ("a.jsonl", utp_bytes, "text/plain")),
            ],
            data={"relative_paths": ["dir/a.jsonl", "dir/a.jsonl"]},
        )
        assert resp_dup.status_code == 400

        # Mismatched relative_paths count
        resp_mismatch = client.post(
            "/api/ingest/upload",
            files=[("files", ("a.jsonl", utp_bytes, "text/plain"))],
            data={"relative_paths": ["a.jsonl", "b.jsonl"]},
        )
        assert resp_mismatch.status_code == 400

        # Invalid run_id on upload
        resp_bad_run = client.post(
            "/api/ingest/upload",
            files=[("files", ("a.jsonl", utp_bytes, "text/plain"))],
            data={"relative_paths": ["a.jsonl"], "run_id": "has space"},
        )
        assert resp_bad_run.status_code == 400

        # Forced Virgo format on non-Virgo file
        resp_bad_fmt = client.post(
            "/api/ingest/upload",
            files=[("files", ("a.jsonl", utp_bytes, "text/plain"))],
            data={"relative_paths": ["a.jsonl"], "format": "virgo"},
        )
        assert resp_bad_fmt.status_code == 400
