"""Behavioral invariants at the UTP v2, single-layer storage, and CLI boundaries."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter

import pytest
from pydantic import ValidationError

from agenteval._config import default_store_dir, resolve_store_dir
from agenteval.protocol import (
    GradeRecord,
    LlmCallPayload,
    ParsedUri,
    compute_task_digest,
    format_span_uri,
    format_trajectory_uri,
    format_turn_uri,
    normalize_group_name,
    parse_eval_uri,
    parse_utp_record,
)
from agenteval.protocol.redaction import MASK, RedactionConfig, Redactor
from agenteval.protocol.validation import StreamDiagnostic, iter_utp_jsonl
from agenteval.storage import AgentEvalStore, GroupExistsError

TRAJ = "traj_1.2-a"


def record(kind, **fields):
    return {"schema_version": "utp/2.0", "record_type": kind, "trajectory_id": TRAJ, **fields}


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


def test_default_store_dir_is_fixed_to_home_regardless_of_cwd(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("AGENTEVAL_STORE_DIR", raising=False)
    monkeypatch.chdir(other_cwd)

    expected = (fake_home / ".agenteval").resolve()
    assert default_store_dir() == expected
    assert resolve_store_dir(None) == expected

    env_dir = tmp_path / "from-env"
    monkeypatch.setenv("AGENTEVAL_STORE_DIR", str(env_dir))
    assert resolve_store_dir(None) == env_dir.resolve()
    explicit_dir = tmp_path / "explicit"
    assert resolve_store_dir(explicit_dir) == explicit_dir.resolve()


def test_canonical_addresses_round_trip_and_reject_ambiguous_components():
    traj = format_trajectory_uri(TRAJ)
    turn = format_turn_uri(TRAJ, 0)
    uri = format_span_uri(TRAJ, 0, "s1")
    assert uri == f"eval://{TRAJ}/turn/0/span/s1"
    assert parse_eval_uri(traj) == ParsedUri(TRAJ)
    assert parse_eval_uri(turn) == ParsedUri(TRAJ, 0)
    assert parse_eval_uri(uri) == ParsedUri(TRAJ, 0, "s1")
    for bad in ["a/b", "a%2Fb", "", "space here", "a\n", "a?b", "非ascii"]:
        with pytest.raises(ValueError):
            format_span_uri(TRAJ, 0, bad)
        with pytest.raises(ValueError):
            format_trajectory_uri(bad)
        with pytest.raises(ValueError):
            parse_utp_record(span(trajectory_id=bad))
    for bad_turn in [True, -1, "0"]:
        with pytest.raises(ValueError):
            format_turn_uri(TRAJ, bad_turn)
    for bad_uri in [
        uri + "/",
        uri + "#x",
        uri + "\n",
        traj + "/turn/-1",
        "https://t",
        "eval://r/t",
        "eval://r/t/s",
    ]:
        with pytest.raises(ValueError):
            parse_eval_uri(bad_uri)


def test_wire_types_preserve_unobserved_metrics_and_validate_each_payload():
    s = parse_utp_record(
        span(payload={"input_tokens": None, "output_tokens": 0, "domain": {"k": 1}})
    )
    assert isinstance(s.typed_payload(), LlmCallPayload)
    assert s.uri == format_span_uri(TRAJ, 0, "s1")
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
        record("trajectory_end", outcome="PASS", duration_ms=-1),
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
        span(schema_version="utp/1.0"),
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
    prefix = f'{{"trajectory_id":"{TRAJ}","value":"'.encode()
    with trace.open("wb") as stream:
        stream.write((json.dumps(record("trajectory_start", task_id="a")) + "\n").encode())
        stream.write(prefix)
        for _ in range(128):
            stream.write(b"x" * 65536)
        stream.write(b'"}\n' + prefix + b'\xff"}\n')
        stream.write(
            prefix + b"\n" + json.dumps(span(payload={"input_tokens": -1})).encode() + b"\n"
        )
        stream.write(json.dumps(span()).encode() + b"\n")
        stream.write(json.dumps(record("trajectory_end", outcome="PASS")).encode() + b"\n")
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
    assert all(d.trajectory_id == TRAJ for d in issues)
    for _ in range(2):
        report = store.ingest_path(trace, max_record_bytes=256)
        assert report.diagnostics == len(store.list_diagnostics(TRAJ)) == 5
        traj = store.get_trajectory(TRAJ)
        assert (traj["outcome"], traj["partial"], traj["span_count"]) == ("PASS", 1, 1)
    write_trace(trace, record("trajectory_end", outcome="PASS"))
    assert store.ingest_path(trace).partial_trajectories == 0
    assert not store.list_diagnostics()


def test_reader_exact_boundary_and_oversized_unterminated_tail(tmp_path):
    path = tmp_path / "bounds.jsonl"
    data = json.dumps(span()).encode()
    path.write_bytes(data + b"\n   \r\n" + data + b" ")
    for size in (1, len(data), len(data) + 1, 65536):
        valid, invalid = iter_utp_jsonl(path, max_record_bytes=len(data), chunk_size=size)
        assert valid.uri == format_span_uri(TRAJ, 0, "s1")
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
    rows = [r for r in store.get_trajectory_spans(TRAJ) if r["span_type"] == "llm_call"]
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
    uri = format_span_uri(TRAJ, 0, "tool")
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
    r = store.get_span(format_span_uri(TRAJ, 0, "retr"))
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
        {"schema_version": "utp/2.0", "record_type": "blob", "sha256": sha, "content": text},
        span(payload={"system_prompt_ref": original_ref}, turn_idx=1),
    )
    store.ingest_path(path)
    for row in store.get_trajectory_spans(TRAJ):
        assert row["system_prompt_ref"] != original_ref
        assert store.rehydrate_span_payload(row)["system_prompt"] == "Please use " + MASK
    assert len(store.search_fts("Please", trajectory_id=TRAJ)) == 2
    assert not store.blobs.exists(original_ref)
    assert not any("abcdefgh123456" in x for x in store.db.iterdump())


def test_partial_outcomes_rollups_fts_and_cascading_delete(tmp_path, store):
    path = tmp_path / "incremental.jsonl"
    write_trace(
        path,
        span(payload={"model": "oldneedle", "input_tokens": 8, "output_tokens": 0}),
        span(payload={"input_tokens": 2}, span_id="second"),
        span(payload={"input_tokens": None}, turn_idx=1),
        span(
            trajectory_id="infra",
            payload={"response_received": False, "raw_error": "disconnect"},
        ),
    )
    for _ in range(2):
        assert store.ingest_path(path).partial_trajectories == 2
    t = store.get_trajectory(TRAJ)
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
    infra = store.get_trajectory("infra")
    assert (infra["outcome"], infra["partial"], infra["total_input_tokens"]) == ("ERROR", 1, None)
    assert len(store.search_fts("oldneedle")) == 1
    write_trace(
        path,
        span("tool_call", {"tool_name": "newneedle", "is_error": True, "error_type": "badformat"}),
        record("trajectory_end", outcome="FAIL", duration_ms=5),
    )
    store.ingest_path(path)
    assert not store.search_fts("oldneedle")
    hits = store.search_fts("newneedle AND badformat")
    assert [r["uri"] for r in hits] == [format_span_uri(TRAJ, 0, "s1")]
    assert store.db.execute("SELECT count(*) FROM spans_fts").fetchone()[0] == 4
    t = store.get_trajectory(TRAJ)
    assert (
        t["partial"],
        t["outcome"],
        t["llm_call_count"],
        t["tool_error_count"],
        t["total_input_tokens"],
        t["total_output_tokens"],
    ) == (0, "FAIL", 2, 1, 2, None)

    # Deleting a trajectory cascades to spans, grades, annotations, calibrations, and clears FTS.
    uri = format_span_uri(TRAJ, 0, "s1")
    store.add_annotation(TRAJ, span_uri=uri, note="remove me", tags=["cleanup"])
    assert store.delete_trajectory(TRAJ) is True
    assert store.delete_trajectory(TRAJ) is False
    assert store.get_trajectory(TRAJ) is None
    assert not store.get_trajectory_spans(TRAJ)
    assert not store.list_annotations(TRAJ)
    assert not store.search_fts("newneedle")
    assert store.db.execute("SELECT count(*) FROM spans_fts").fetchone()[0] == 1


def test_grades_calibrations_and_annotations_share_evidence_anchors(tmp_path, store):
    uri = format_span_uri(TRAJ, 0, "s1")
    grade = record(
        "grade",
        grade_id="g",
        grader_name="quality",
        grader_type="llm_judge",
        dimensions=[{"name": "accuracy", "score": 0, "evidence_span_uris": [uri]}],
        evidence_span_uris=[uri],
        judge_accounting={"input_tokens": 99, "cost_usd": 0.25},
    )
    store.ingest_path(write_trace(tmp_path / "grades.jsonl", grade, span()))
    (saved,) = store.list_grades(TRAJ)
    assert json.loads(saved["evidence_span_uris_json"]) == [uri]
    assert json.loads(saved["dimensions_json"])[0]["evidence_span_uris"] == [uri]
    assert saved["judge_input_tokens"] == 99 and saved["judge_cost_usd"] == 0.25
    assert store.get_trajectory(TRAJ)["total_input_tokens"] is None
    store.add_grade(GradeRecord.model_validate({**grade, "grade_id": "second"}))
    assert len(store.list_grades(TRAJ)) == 2
    cid = store.add_calibration(
        "g",
        dimension_name="accuracy",
        original_score=0,
        calibrated_score=1,
        rationale="verified",
        evidence_span_uris=[uri],
    )
    assert store.list_calibrations(TRAJ)[0]["calibration_id"] == cid
    aid = store.add_annotation(TRAJ, span_uri=uri, tags=["review"])
    assert store.update_annotation(aid, tags=["verified"], note="checked", status="resolved")
    (note,) = store.list_annotations(TRAJ)
    assert note["span_uri"] == uri and json.loads(note["tags_json"]) == ["verified"]
    assert store.delete_annotation(aid) and not store.list_annotations(TRAJ)


def test_cli_ingest_text_json_recursive_discovery_and_privacy(tmp_path):
    trace_dir = tmp_path / "traces"
    child = trace_dir / "sub"
    child.mkdir(parents=True)
    write_trace(
        trace_dir / "1.jsonl",
        record(
            "trajectory_start",
            title="Privacy test",
            sut_name="bot",
            task_id="task",
            input_payload={"password": "sensitive"},
        ),
    )
    write_trace(
        child / "2.jsonl",
        span(payload={"system_prompt": "private-42 sk-ant-abcdefghijk"}),
        record("trajectory_end", outcome="PASS", final_output="Bearer abcdef"),
    )
    store_dir = tmp_path / "ledger"
    env = {**os.environ, "AGENTEVAL_STORE_DIR": str(store_dir)}
    cli_cmd = [
        str(Path(sys.executable).with_name("agenteval")),
        "ingest",
        str(trace_dir),
        "--redact-pattern",
        r"private-\d+",
    ]
    result = subprocess.run(cli_cmd, capture_output=True, text=True, env=env, check=True)
    assert "files=2" in result.stdout and "spans=1" in result.stdout
    result = subprocess.run([*cli_cmd, "--json"], capture_output=True, text=True, env=env, check=True)
    assert json.loads(result.stdout) == {
        "files": 2,
        "records": 3,
        "spans": 1,
        "trajectories": 1,
        "partial_trajectories": 0,
        "diagnostics": 0,
    }
    with AgentEvalStore(store_dir) as ledger:
        traj = ledger.get_trajectory(TRAJ)
        assert traj["sut_name"] == "bot" and traj["title"] == "Privacy test"
        assert json.loads(traj["input_payload_json"]) == {"password": MASK}
        (row,) = ledger.get_trajectory_spans(TRAJ)
        assert ledger.rehydrate_span_payload(row)["system_prompt"] == f"{MASK} {MASK}"
        assert not ledger.search_fts("private")
        assert json.loads(traj["final_output_json"]) == MASK
    raw_dir = tmp_path / "custom-only"
    subprocess.run(
        [*cli_cmd, "--store-dir", str(raw_dir), "--no-default-redaction", "--max-record-bytes", "512"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    with AgentEvalStore(raw_dir) as ledger:
        (row,) = ledger.get_trajectory_spans(TRAJ)
        assert ledger.rehydrate_span_payload(row)["system_prompt"] == f"{MASK} sk-ant-abcdefghijk"


def test_indexed_rollups_at_50000_spans(tmp_path, store, capsys):
    path = tmp_path / "scale.jsonl"
    with path.open("w") as f:
        for i in range(500):
            tid = f"t{i:03}"
            for j in range(100):
                model = "needle" if i == j == 42 else "default"
                f.write(
                    json.dumps(
                        span(
                            trajectory_id=tid,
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
                        "trajectory_end",
                        trajectory_id=tid,
                        duration_ms=400,
                        outcome="FAIL" if i % 10 == 0 else "PASS",
                    )
                )
                + "\n"
            )
    report = store.ingest_path(path)
    assert report.spans == 50_000 and report.diagnostics == report.partial_trajectories == 0
    assert [r["uri"] for r in store.search_fts("needle")] == [format_span_uri("t042", 42, "s1")]
    started = perf_counter()
    failures = store.list_trajectories(outcome="FAIL", partial=False)
    list_ms = (perf_counter() - started) * 1000
    started = perf_counter()
    traj = store.get_trajectory("t042")
    traj_ms = (perf_counter() - started) * 1000
    assert len(failures) == 50 and sum(r["span_count"] for r in failures) == 5000
    assert (
        traj["span_count"],
        traj["turn_count"],
        traj["total_input_tokens"],
        traj["total_output_tokens"],
        traj["has_missing_duration"],
    ) == (100, 100, 200, 100, 0)
    with capsys.disabled():
        print(
            f"\n50,000 spans: indexed list {list_ms:.3f} ms, single trajectory {traj_ms:.3f} ms"
        )
    assert max(list_ms, traj_ms) < 100


def test_wal_reader_opens_during_write_and_sees_only_committed_rollups(tmp_path, store):
    store.ingest_path(write_trace(tmp_path / "committed.jsonl", span(payload={"input_tokens": 5})))
    store.db.execute("BEGIN IMMEDIATE")
    try:
        store.db.execute("UPDATE trajectories SET total_input_tokens=99")
        with AgentEvalStore(store.store_dir) as reader:
            assert reader.get_trajectory(TRAJ)["total_input_tokens"] == 5
    finally:
        store.db.rollback()


def test_group_name_normalization_v2_to_v3_migration_and_group_lifecycle(tmp_path):
    assert normalize_group_name(None) is None
    assert normalize_group_name("   ") is None
    assert normalize_group_name("  virgo-50/baseline-v1  ") == "virgo-50/baseline-v1"
    with pytest.raises(ValueError):
        normalize_group_name("bad\nname")
    with pytest.raises(ValueError):
        normalize_group_name("x" * 129)

    # Build a genuine v2 ledger (same tables as v3, minus trajectories.group_name & index, schema_version='2')
    # and verify atomic lossless v2 -> v3 upgrade on reopen.
    v2_dir = tmp_path / "v2_ledger"
    with AgentEvalStore(v2_dir):
        pass
    db_path = v2_dir / "agenteval.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        PRAGMA foreign_keys = OFF;
        DROP INDEX IF EXISTS trajectories_group;
        DROP TABLE trajectories;
        CREATE TABLE trajectories(
            trajectory_id TEXT PRIMARY KEY, title TEXT, task_id TEXT, task_digest TEXT,
            source_format TEXT, sut_name TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            started_at TEXT, ended_at TEXT, duration_ms REAL, outcome TEXT NOT NULL DEFAULT 'UNSCORED',
            partial INTEGER NOT NULL DEFAULT 1, has_trajectory_end INTEGER NOT NULL DEFAULT 0,
            end_partial INTEGER NOT NULL DEFAULT 0, input_payload_json TEXT, final_output_json TEXT,
            error_summary TEXT, metadata_json TEXT NOT NULL DEFAULT '{}',
            span_count INTEGER NOT NULL DEFAULT 0, turn_count INTEGER NOT NULL DEFAULT 0,
            llm_call_count INTEGER NOT NULL DEFAULT 0, tool_call_count INTEGER NOT NULL DEFAULT 0,
            tool_error_count INTEGER NOT NULL DEFAULT 0, llm_error_count INTEGER NOT NULL DEFAULT 0,
            total_input_tokens INTEGER, total_cached_input_tokens INTEGER, total_output_tokens INTEGER,
            total_reasoning_tokens INTEGER, total_cost_usd REAL, max_turn_input_tokens INTEGER,
            has_missing_tokens INTEGER NOT NULL DEFAULT 0, has_missing_duration INTEGER NOT NULL DEFAULT 1
        );
        INSERT INTO trajectories(trajectory_id, title, outcome, partial)
        VALUES ('legacy-session', 'Personal session', 'UNSCORED', 0);
        UPDATE schema_meta SET value='2' WHERE key='schema_version';
        PRAGMA foreign_keys = ON;
        """
    )
    conn.close()

    with AgentEvalStore(v2_dir) as store:
        assert (
            store.db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[
                0
            ]
            == "3"
        )
        assert (
            store.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='trajectories_group'"
            ).fetchone()
            is not None
        )
        legacy = store.get_trajectory("legacy-session")
        assert legacy is not None and legacy["title"] == "Personal session"
        assert legacy["group_name"] is None

        # Ingest parent + linked child subagent with explicit group_name, plus an ungrouped trajectory.
        grouped_file = tmp_path / "grouped.jsonl"
        write_trace(
            grouped_file,
            record("trajectory_start", trajectory_id="parent-1", title="Parent"),
            span(trajectory_id="parent-1", span_id="s1", payload={"model": "m1"}),
            record("trajectory_end", trajectory_id="parent-1", outcome="PASS"),
            record(
                "trajectory_start",
                trajectory_id="parent-1--sub",
                title="Child",
                metadata={"parent_trajectory_id": "parent-1"},
            ),
            span(trajectory_id="parent-1--sub", span_id="s1", payload={"model": "m1"}),
            record("trajectory_end", trajectory_id="parent-1--sub", outcome="UNSCORED"),
        )
        store.ingest_path(grouped_file, group_name="virgo-50/run-1")

        assert store.get_trajectory("parent-1")["group_name"] == "virgo-50/run-1"
        assert store.get_trajectory("parent-1--sub")["group_name"] == "virgo-50/run-1"

        # Default list_groups excludes subagents from total while tracking subagent_count.
        summary = store.list_groups(include_subagents=False)
        assert summary["total_all"] == 2
        assert summary["ungrouped"]["total"] == 1
        assert summary["groups"][0]["group_name"] == "virgo-50/run-1"
        assert summary["groups"][0]["total"] == 1
        assert summary["groups"][0]["passed"] == 1
        assert summary["groups"][0]["subagent_count"] == 1
        assert store.list_groups(include_subagents=True)["groups"][0]["total"] == 2

        # Listing filters by group, ungrouped, and subagents.
        assert [t["trajectory_id"] for t in store.list_trajectories(ungrouped_only=True)] == [
            "legacy-session"
        ]
        assert [
            t["trajectory_id"]
            for t in store.list_trajectories(group_name="virgo-50/run-1", include_subagents=False)
        ] == ["parent-1"]
        assert {
            t["trajectory_id"]
            for t in store.list_trajectories(group_name="virgo-50/run-1", include_subagents=True)
        } == {"parent-1", "parent-1--sub"}

        # Moving parent cascades to linked subagent automatically.
        moved = store.set_trajectories_group(["parent-1"], "virgo-50/run-2")
        assert set(moved) == {"parent-1", "parent-1--sub"}
        assert store.get_trajectory("parent-1--sub")["group_name"] == "virgo-50/run-2"

        # Rename succeeds and rejects collisions or missing groups.
        store.set_trajectories_group(["legacy-session"], "existing/other")
        with pytest.raises(GroupExistsError):
            store.rename_group("virgo-50/run-2", "existing/other")
        with pytest.raises(KeyError):
            store.rename_group("virgo-50/missing", "virgo-50/new")
        assert store.rename_group("virgo-50/run-2", "virgo-50/final") == 2
        assert store.get_trajectory("parent-1")["group_name"] == "virgo-50/final"
        assert store.get_trajectory("parent-1--sub")["group_name"] == "virgo-50/final"

        # Deleting group removes both parent and child + spans + FTS, leaving other trajectories intact.
        store.set_trajectories_group(["legacy-session"], None)
        deleted = store.delete_group("virgo-50/final")
        assert set(deleted) == {"parent-1", "parent-1--sub"}
        assert store.get_trajectory("parent-1") is None
        assert store.get_trajectory("parent-1--sub") is None
        assert store.get_trajectory("legacy-session") is not None
        assert store.db.execute("SELECT count(*) FROM spans_fts").fetchone()[0] == 0
