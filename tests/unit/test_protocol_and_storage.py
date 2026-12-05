"""Behavioral invariants at the UTP, storage, and CLI boundaries."""

import hashlib
import json
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter

import pytest
from pydantic import ValidationError

from agenteval.protocol import (
    GradeRecord,
    LlmCallPayload,
    ParsedUri,
    compute_task_digest,
    format_span_uri,
    format_trial_uri,
    format_turn_uri,
    parse_eval_uri,
    parse_utp_record,
)
from agenteval.protocol.redaction import MASK, RedactionConfig, Redactor
from agenteval.protocol.validation import StreamDiagnostic, iter_utp_jsonl
from agenteval.storage import AgentEvalStore

RUN, TRIAL = "Run_1.2", "trial-a"


def record(kind, **fields):
    return {"record_type": kind, "run_id": RUN, "trial_id": TRIAL, **fields}


def span(kind="llm_call", payload=None, **fields):
    return record(
        "span",
        **{
            "turn_idx": 0,
            "span_id": "s1",
            "span_type": kind,
            "payload": {} if payload is None else payload,
            **fields,
        },
    )


def write_trace(path, *records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


@pytest.fixture
def store(tmp_path):
    with AgentEvalStore(tmp_path / "store") as ledger:
        yield ledger


def test_canonical_addresses_round_trip_and_reject_ambiguous_components():
    trial = format_trial_uri(RUN, TRIAL)
    turn = format_turn_uri(RUN, TRIAL, 0)
    uri = format_span_uri(RUN, TRIAL, 0, "s1")
    assert uri == "eval://Run_1.2/trial-a/turn/0/span/s1"
    assert parse_eval_uri(trial) == ParsedUri(RUN, TRIAL)
    assert parse_eval_uri(turn) == ParsedUri(RUN, TRIAL, 0)
    assert parse_eval_uri(uri) == ParsedUri(RUN, TRIAL, 0, "s1")
    for bad in ["a/b", "a%2Fb", "", "space here", "a\n", "a?b", "非ascii"]:
        with pytest.raises(ValueError):
            format_span_uri(RUN, TRIAL, 0, bad)
        with pytest.raises(ValueError):
            format_trial_uri(bad, TRIAL)
        with pytest.raises(ValueError):
            parse_utp_record(span(trial_id=bad))
    for bad_turn in [True, -1, "0"]:
        with pytest.raises(ValueError):
            format_turn_uri(RUN, TRIAL, bad_turn)
    for bad_uri in [
        uri + "/",
        uri + "#x",
        uri + "\n",
        trial + "/turn/-1",
        "https://r/t",
        "eval://r/t/s",
    ]:
        with pytest.raises(ValueError):
            parse_eval_uri(bad_uri)


def test_wire_types_preserve_unobserved_metrics_and_validate_each_payload():
    s = parse_utp_record(
        span(payload={"input_tokens": None, "output_tokens": 0, "domain": {"k": 1}})
    )
    assert isinstance(s.typed_payload(), LlmCallPayload)
    assert s.uri == format_span_uri(RUN, TRIAL, 0, "s1")
    assert s.payload["domain"] == {"k": 1}
    assert s.payload["output_tokens"] == 0
    assert all(
        s.payload[k] is None
        for k in (
            "input_tokens",
            "reasoning_tokens",
            "cached_input_tokens",
            "cache_write_tokens",
            "provider_cost_usd",
        )
    )
    invalid = [
        span(duration_ms=-1),
        record("trial_end", outcome="PASS", duration_ms=-1),
        span(payload={"input_tokens": -1}),
        span(payload={"output_tokens": "0"}),
        span(payload={"ttft_ms": -1}),
        span(payload={"response_received": 0}),
        span("tool_call", {}),
        span("retrieval", {"query": "q", "documents": [{"score": "1"}]}),
        span("subagent", {}),
        span("user_sim", {"utterance": "hi", "sim_tokens": -1}),
        span(
            "guardrail",
            {"guardrail_name": "g", "triggered": True, "direction": "side", "action": "block"},
        ),
        span(schema_version="utp/2.0"),
    ]
    for raw in invalid:
        with pytest.raises(ValidationError):
            parse_utp_record(raw)
    assert compute_task_digest("task", {"b": 2, "a": 1}) == compute_task_digest(
        "task", {"a": 1, "b": 2}
    )
    assert compute_task_digest("task", 1) != compute_task_digest("task", "1")


def test_redaction_masks_credentials_and_preserves_telemetry():
    clean = Redactor(RedactionConfig(custom_patterns=[r"customer-\d+"]))
    headers = {
        k: "sensitive"
        for k in (
            "Authorization",
            "PROXY-authorization",
            "X-Api-Key",
            "Api-Key",
            "COOKIE",
            "Set-Cookie",
            "X-Auth-Token",
        )
    }
    headers["Accept"] = "application/json"
    assert clean.redact_headers(headers) == {
        k: MASK if k != "Accept" else v for k, v in headers.items()
    }
    secrets = [
        "sk-abcdefghijkl",
        "sk-proj-abcdefghijkl",
        "sk-ant-abcdefghijkl",
        "AKIA0123456789ABCDEF",
        "ghp_a1b2c3d4e5",
        "github_pat_12_ab_cd12",
        "xoxb-12-34-abcdef",
        "Bearer abcd.efg",
        "customer-42",
    ]
    assert clean.redact_text(" ".join(secrets)) == " ".join([MASK] * len(secrets))
    values = {
        "usage": {
            k: i
            for i, k in enumerate(
                (
                    "input_tokens",
                    "cached_input_tokens",
                    "cache_write_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                    "sim_tokens",
                    "total_tokens",
                )
            )
        },
        "sampling_params": {"max_tokens": 25},
        "response_received": False,
        "missing": None,
    }
    assert clean.redact_value(
        {**values, "nested": [headers, 'password="two words" api_key=abc secret=123']}
    ) == {
        **values,
        "nested": [clean.redact_headers(headers), f"password={MASK} api_key={MASK} secret={MASK}"],
    }
    wire_arguments = json.dumps({"api_key": "private", "nested": values})
    assert json.loads(clean.redact_value(wire_arguments)) == {"api_key": MASK, "nested": values}
    assert Redactor(RedactionConfig(enabled=False)).redact_value(headers) == headers


def test_reader_bounds_memory_recovers_and_attributes_diagnostics(tmp_path, store):
    trace = tmp_path / "broken.jsonl"
    prefix = b'{"run_id":"Run_1.2","trial_id":"trial-a","value":"'
    with trace.open("wb") as stream:
        stream.write((json.dumps(record("trial_start", task_id="a")) + "\n").encode())
        stream.write(prefix)
        for _ in range(128):
            stream.write(b"x" * 65536)
        stream.write(b'"}\n' + prefix + b'\xff"}\n')
        stream.write(
            prefix + b"\n" + json.dumps(span(payload={"input_tokens": -1})).encode() + b"\n"
        )
        stream.write(json.dumps(span()).encode() + b"\n")
        stream.write(json.dumps(record("trial_end", outcome="PASS")).encode() + b"\n")
        stream.write(prefix)  # Truncated final record without newline.
    tracemalloc.start()
    try:
        items = list(iter_utp_jsonl(trace, max_record_bytes=256, chunk_size=4096))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024
    issues = [x for x in items if isinstance(x, StreamDiagnostic)]
    assert [(d.line_number, d.code) for d in issues] == [
        (2, "RECORD_TOO_LARGE"),
        (3, "INVALID_UTF8"),
        (4, "MALFORMED_JSON"),
        (5, "SCHEMA_ERROR"),
        (8, "MALFORMED_JSON"),
    ]
    assert all((d.run_id, d.trial_id) == (RUN, TRIAL) for d in issues)
    for _ in range(2):
        report = store.ingest_path(trace, max_record_bytes=256)
        assert report.diagnostics == len(store.list_diagnostics(RUN, TRIAL)) == 5
        trial = store.get_trial(RUN, TRIAL)
        assert (trial["outcome"], trial["partial"], trial["span_count"]) == ("PASS", 1, 1)
    write_trace(trace, record("trial_end", outcome="PASS"))
    assert store.ingest_path(trace).partial_trials == 0
    assert not store.list_diagnostics()


def test_reader_exact_boundary_and_oversized_unterminated_tail(tmp_path):
    path = tmp_path / "bounds.jsonl"
    data = json.dumps(span()).encode()
    path.write_bytes(data + b"\n   \r\n" + data + b" ")
    for size in (1, len(data), len(data) + 1, 65536):
        valid, invalid = iter_utp_jsonl(path, max_record_bytes=len(data), chunk_size=size)
        assert valid.uri == format_span_uri(RUN, TRIAL, 0, "s1")
        assert (invalid.code, invalid.line_number) == ("RECORD_TOO_LARGE", 3)


def test_blob_dedup_round_trip_page_and_prompt_diff(tmp_path, store):
    trace = tmp_path / "blobs.jsonl"
    prompt = "Guide\nFirst line.\n"
    updated = "Guide\nRevised line.\n"
    text = "catalogue " + "海🙂" * 50000
    schema = [{"name": "catalogue"}]
    messages = [{"role": "user", "content": text}]
    calls = [
        span(
            payload={"system_prompt": prompt, "tools_schema": schema, "messages": messages},
            turn_idx=i,
        )
        for i in range(10)
    ]
    calls.append(span(payload={"system_prompt": updated}, turn_idx=10))
    # These two fields deliberately have identical bytes but different wire types.
    raw_json = json.dumps({"x": text}, ensure_ascii=False, separators=(",", ":"))
    tool = span(
        "tool_call",
        {"tool_name": "echo", "raw_arguments": {"x": text}, "raw_result": raw_json},
        span_id="tool",
    )
    retrieval = span(
        "retrieval",
        {"query": "q", "documents": [{"text": text}], "extension": text},
        span_id="retr",
    )
    write_trace(trace, *calls, tool, retrieval)
    assert store.ingest_path(trace).diagnostics == 0
    rows = [r for r in store.get_trial_spans(RUN, TRIAL) if r["span_type"] == "llm_call"]
    prompt_ref = rows[0]["system_prompt_ref"]
    assert {r["system_prompt_ref"] for r in rows[:10]} == {prompt_ref}
    assert prompt_ref == "sha256:" + hashlib.sha256(prompt.encode()).hexdigest()
    assert len(list(store.blobs.root.rglob(prompt_ref[7:] + ".zlib"))) == 1
    assert (
        store.db.execute("SELECT COUNT(*) FROM blobs WHERE sha256=?", (prompt_ref[7:],)).fetchone()[
            0
        ]
        == 1
    )
    assert (
        store.blobs.exists(prompt_ref) and store.blobs.get_bytes(prompt_ref[7:]) == prompt.encode()
    )
    assert json.loads(rows[0]["payload_json"])["messages"] is None
    assert store.rehydrate_span_payload(rows[0])["messages"] == messages
    assert store.rehydrate_span_payload(rows[0])["tools_schema"] == schema
    diff = store.blobs.diff_text(
        prompt_ref, rows[-1]["system_prompt_ref"], from_label="turn9", to_label="turn10"
    )
    assert (
        diff.changed
        and diff.diff
        == "--- turn9\n+++ turn10\n@@ -1,2 +1,2 @@\n Guide\n-First line.\n+Revised line.\n"
    )
    assert not store.blobs.diff_text(prompt_ref, prompt_ref).changed
    uri = format_span_uri(RUN, TRIAL, 0, "tool")
    stored = json.loads(store.get_span(uri)["payload_json"])
    assert stored["raw_result"] is None and stored["raw_arguments"] is None
    assert stored["raw_arguments_blob_ref"] == stored["raw_result_blob_ref"]
    page = store.blobs.get_slice(stored["raw_result_blob_ref"], 33001, 101)
    assert (page.offset, page.limit, page.text, page.total_chars, page.truncated) == (
        33001,
        101,
        raw_json[33001:33102],
        len(raw_json),
        True,
    )
    assert store.rehydrate_span_payload(uri)["raw_result"] == raw_json
    assert store.rehydrate_span_payload(uri)["raw_arguments"] == {"x": text}
    r = store.get_span(format_span_uri(RUN, TRIAL, 0, "retr"))
    assert r["payload_blob_ref"]
    restored = store.rehydrate_span_payload(r)
    assert restored["documents"][0]["text"] == restored["extension"] == text
    assert (
        store.db.execute("SELECT MAX(length(searchable_text)) FROM spans_fts").fetchone()[0] <= 8192
    )


def test_imported_blob_redaction_repairs_forward_and_later_references(tmp_path, store):
    text = "Please use sk-proj-abcdefgh123456"
    sha = hashlib.sha256(text.encode()).hexdigest()
    path = tmp_path / "trace.jsonl"
    original_ref = "sha256:" + sha
    write_trace(path, span(payload={"system_prompt_ref": original_ref}))
    store.ingest_path(path)
    write_trace(
        path,
        {"record_type": "blob", "sha256": sha, "content": text},
        span(payload={"system_prompt_ref": original_ref}, turn_idx=1),
    )
    store.ingest_path(path)
    for row in store.get_trial_spans(RUN, TRIAL):
        assert row["system_prompt_ref"] != original_ref
        assert store.rehydrate_span_payload(row)["system_prompt"] == "Please use " + MASK
    assert len(store.search_fts(RUN, "Please")) == 2
    assert not store.blobs.exists(original_ref)
    assert not any("abcdefgh123456" in x for x in store.db.iterdump())


def test_partial_outcomes_rollups_and_fts_follow_replaced_span(tmp_path, store):
    path = tmp_path / "incremental.jsonl"
    write_trace(
        path,
        span(payload={"model": "oldneedle", "input_tokens": 8, "output_tokens": 0}),
        span(payload={"input_tokens": 2}, span_id="second"),
        span(payload={"input_tokens": None}, turn_idx=1),
        span(trial_id="infra", payload={"response_received": False, "raw_error": "disconnect"}),
    )
    for _ in range(2):
        assert store.ingest_path(path).partial_trials == 2
    t = store.get_trial(RUN, TRIAL)
    assert (t["span_count"], t["turn_count"], t["llm_call_count"], t["outcome"], t["partial"]) == (
        3,
        2,
        3,
        "UNSCORED",
        1,
    )
    assert (
        t["total_input_tokens"],
        t["total_output_tokens"],
        t["max_turn_input_tokens"],
        t["has_missing_tokens"],
        t["total_cost_usd"],
    ) == (10, 0, 10, 1, None)
    infra = store.get_trial(RUN, "infra")
    assert (infra["outcome"], infra["partial"], infra["total_input_tokens"]) == ("ERROR", 1, None)
    assert len(store.search_fts(RUN, "oldneedle")) == 1
    write_trace(
        path,
        span("tool_call", {"tool_name": "newneedle", "is_error": True, "error_type": "badformat"}),
        record("trial_end", outcome="FAIL", duration_ms=5),
    )
    store.ingest_path(path)
    assert not store.search_fts(RUN, "oldneedle")
    hits = store.search_fts(RUN, "newneedle AND badformat")
    assert [r["uri"] for r in hits] == [format_span_uri(RUN, TRIAL, 0, "s1")]
    assert store.db.execute("SELECT count(*) FROM spans_fts").fetchone()[0] == 4
    t = store.get_trial(RUN, TRIAL)
    assert (
        t["partial"],
        t["outcome"],
        t["llm_call_count"],
        t["tool_error_count"],
        t["total_input_tokens"],
        t["total_output_tokens"],
    ) == (0, "FAIL", 2, 1, 2, None)


def test_grades_calibrations_and_annotations_share_evidence_anchors(tmp_path, store):
    uri = format_span_uri(RUN, TRIAL, 0, "s1")
    override = "offline"
    anchor = format_span_uri(override, TRIAL, 0, "s1")
    grade = record(
        "grade",
        grade_id="g",
        grader_name="quality",
        grader_type="llm_judge",
        dimensions=[{"name": "accuracy", "score": 0, "evidence_span_uris": [uri]}],
        evidence_span_uris=[uri],
        judge_accounting={"input_tokens": 99, "cost_usd": 0.25},
    )
    store.ingest_path(
        write_trace(tmp_path / "grades.jsonl", grade, span()), run_id_override=override
    )
    (saved,) = store.list_grades(override, TRIAL)
    assert json.loads(saved["evidence_span_uris_json"]) == [anchor]
    assert json.loads(saved["dimensions_json"])[0]["evidence_span_uris"] == [anchor]
    assert saved["judge_input_tokens"] == 99 and saved["judge_cost_usd"] == 0.25
    assert store.get_trial(override, TRIAL)["total_input_tokens"] is None
    store.add_grade(GradeRecord.model_validate({**grade, "run_id": override, "grade_id": "second"}))
    assert len(store.list_grades(override)) == 2
    cid = store.add_calibration(
        "g",
        dimension_name="accuracy",
        original_score=0,
        calibrated_score=1,
        rationale="verified",
        evidence_span_uris=[anchor],
    )
    assert store.list_calibrations(override, TRIAL)[0]["calibration_id"] == cid
    aid = store.add_annotation(override, TRIAL, span_uri=anchor, tags=["review"])
    assert store.update_annotation(aid, tags=["verified"], note="checked", status="resolved")
    (note,) = store.list_annotations(override, TRIAL)
    assert note["span_uri"] == anchor and json.loads(note["tags_json"]) == ["verified"]
    assert store.delete_annotation(aid) and not store.list_annotations(override)


def test_cli_ingest_text_json_recursive_discovery_and_privacy(tmp_path):
    trace_dir = tmp_path / "traces"
    child = trace_dir / "sub"
    child.mkdir(parents=True)
    write_trace(
        trace_dir / "1.jsonl",
        {"record_type": "run_meta", "run_id": RUN, "sut_name": "bot"},
        record("trial_start", task_id="task", input_payload={"password": "sensitive"}),
    )
    write_trace(
        child / "2.jsonl",
        span(payload={"system_prompt": "private-42 sk-ant-abcdefghijk"}),
        record("trial_end", outcome="PASS", final_output="Bearer abcdef"),
    )
    store_dir = tmp_path / "ledger"
    env = {**os.environ, "AGENTEVAL_STORE_DIR": str(store_dir)}
    cli = [
        str(Path(sys.executable).with_name("agenteval")),
        "ingest",
        str(trace_dir),
        "--run-id",
        "alias",
        "--redact-pattern",
        r"private-\d+",
    ]
    result = subprocess.run(cli, capture_output=True, text=True, env=env, check=True)
    assert "files=2" in result.stdout and "spans=1" in result.stdout
    result = subprocess.run([*cli, "--json"], capture_output=True, text=True, env=env, check=True)
    assert json.loads(result.stdout) == {
        "files": 2,
        "records": 4,
        "spans": 1,
        "trials": 1,
        "partial_trials": 0,
        "diagnostics": 0,
    }
    with AgentEvalStore(store_dir) as ledger:
        assert ledger.get_run("alias")["sut_name"] == "bot"
        assert json.loads(ledger.get_trial("alias", TRIAL)["input_payload_json"]) == {
            "password": MASK
        }
        (row,) = ledger.get_trial_spans("alias", TRIAL)
        assert ledger.rehydrate_span_payload(row)["system_prompt"] == f"{MASK} {MASK}"
        assert not ledger.search_fts("alias", "private")
        assert json.loads(ledger.get_trial("alias", TRIAL)["final_output_json"]) == MASK
    raw_dir = tmp_path / "custom-only"
    subprocess.run(
        [*cli, "--store-dir", str(raw_dir), "--no-default-redaction", "--max-record-bytes", "512"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    with AgentEvalStore(raw_dir) as ledger:
        (row,) = ledger.get_trial_spans("alias", TRIAL)
        assert ledger.rehydrate_span_payload(row)["system_prompt"] == f"{MASK} sk-ant-abcdefghijk"


def test_indexed_rollups_at_50000_spans(tmp_path, store, capsys):
    path = tmp_path / "scale.jsonl"
    with path.open("w") as f:
        for i in range(500):
            trial = f"t{i:03}"
            for j in range(100):
                model = "needle" if i == j == 42 else "default"
                f.write(
                    json.dumps(
                        span(
                            trial_id=trial,
                            turn_idx=j,
                            duration_ms=4,
                            payload={"model": model, "input_tokens": 2, "output_tokens": 1},
                        )
                    )
                    + "\n"
                )
            f.write(
                json.dumps(
                    record(
                        "trial_end",
                        trial_id=trial,
                        duration_ms=400,
                        outcome="FAIL" if i % 10 == 0 else "PASS",
                    )
                )
                + "\n"
            )
    report = store.ingest_path(path)
    assert report.spans == 50_000 and report.diagnostics == report.partial_trials == 0
    assert [r["uri"] for r in store.search_fts(RUN, "needle")] == [
        format_span_uri(RUN, "t042", 42, "s1")
    ]
    started = perf_counter()
    failures = store.list_trials(RUN, outcome="FAIL", partial=False)
    run_ms = (perf_counter() - started) * 1000
    started = perf_counter()
    trial = store.get_trial(RUN, "t042")
    trial_ms = (perf_counter() - started) * 1000
    assert len(failures) == 50 and sum(r["span_count"] for r in failures) == 5000
    assert (
        trial["span_count"],
        trial["turn_count"],
        trial["total_input_tokens"],
        trial["total_output_tokens"],
        trial["has_missing_duration"],
    ) == (100, 100, 200, 100, 0)
    with capsys.disabled():
        print(
            f"\n50,000 spans: indexed run rollups {run_ms:.3f} ms, trial rollup {trial_ms:.3f} ms"
        )
    assert max(run_ms, trial_ms) < 100


def test_wal_reader_opens_during_write_and_sees_only_committed_rollups(tmp_path, store):
    store.ingest_path(write_trace(tmp_path / "committed.jsonl", span(payload={"input_tokens": 5})))
    store.db.execute("BEGIN IMMEDIATE")
    try:
        store.db.execute("UPDATE trials SET total_input_tokens=99")
        with AgentEvalStore(store.store_dir) as reader:
            assert reader.get_trial(RUN, TRIAL)["total_input_tokens"] == 5
    finally:
        store.db.rollback()
