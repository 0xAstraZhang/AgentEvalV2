"""Stage 1 ledger schema, installed atomically on first use."""

import sqlite3

_SCHEMA = """
CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO schema_meta VALUES ('schema_version', '1');
CREATE TABLE blobs(
    sha256 TEXT PRIMARY KEY, content_type TEXT NOT NULL, byte_size INTEGER NOT NULL,
    compressed_size INTEGER NOT NULL, preview_text TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Source addresses may change when an explicit wire blob is redacted.
CREATE TABLE blob_aliases(source_sha TEXT PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES blobs);
CREATE TABLE runs(
    run_id TEXT PRIMARY KEY, created_at TEXT, sut_name TEXT, sut_version TEXT, git_commit TEXT,
    redaction_applied INTEGER NOT NULL DEFAULT 0, metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE trials(
    run_id TEXT NOT NULL REFERENCES runs, trial_id TEXT NOT NULL, task_id TEXT, task_digest TEXT,
    started_at TEXT, ended_at TEXT, duration_ms REAL, outcome TEXT NOT NULL DEFAULT 'UNSCORED',
    partial INTEGER NOT NULL DEFAULT 1, has_trial_end INTEGER NOT NULL DEFAULT 0,
    end_partial INTEGER NOT NULL DEFAULT 0, input_payload_json TEXT, final_output_json TEXT,
    error_summary TEXT, metadata_json TEXT NOT NULL DEFAULT '{}',
    span_count INTEGER NOT NULL DEFAULT 0, turn_count INTEGER NOT NULL DEFAULT 0,
    llm_call_count INTEGER NOT NULL DEFAULT 0, tool_call_count INTEGER NOT NULL DEFAULT 0,
    tool_error_count INTEGER NOT NULL DEFAULT 0, llm_error_count INTEGER NOT NULL DEFAULT 0,
    total_input_tokens INTEGER, total_cached_input_tokens INTEGER, total_output_tokens INTEGER,
    total_reasoning_tokens INTEGER, total_cost_usd REAL, max_turn_input_tokens INTEGER,
    has_missing_tokens INTEGER NOT NULL DEFAULT 0, has_missing_duration INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (run_id, trial_id)
) WITHOUT ROWID;
CREATE TABLE spans(
    uri TEXT PRIMARY KEY, run_id TEXT NOT NULL, trial_id TEXT NOT NULL, turn_idx INTEGER NOT NULL,
    span_id TEXT NOT NULL, seq_idx INTEGER NOT NULL, parent_span_id TEXT, span_type TEXT NOT NULL,
    started_at TEXT, ended_at TEXT, duration_ms REAL, status TEXT NOT NULL, model TEXT,
    response_model TEXT, endpoint TEXT, http_status INTEGER, ttft_ms REAL, retry_attempt INTEGER,
    response_received INTEGER, input_tokens INTEGER, cached_input_tokens INTEGER, cache_write_tokens INTEGER,
    output_tokens INTEGER, reasoning_tokens INTEGER, provider_cost_usd REAL, system_prompt_ref TEXT,
    tools_schema_ref TEXT, tool_name TEXT, call_id TEXT, is_error INTEGER, error_type TEXT,
    error_signature TEXT, payload_json TEXT NOT NULL, payload_blob_ref TEXT,
    json_blob_fields TEXT NOT NULL, metadata_json TEXT NOT NULL,
    FOREIGN KEY (run_id, trial_id) REFERENCES trials
);
CREATE TABLE pending_blob_refs(
    source_sha TEXT NOT NULL, uri TEXT NOT NULL REFERENCES spans ON DELETE CASCADE,
    PRIMARY KEY (source_sha, uri)
);
CREATE INDEX pending_refs_uri ON pending_blob_refs(uri);
CREATE VIRTUAL TABLE spans_fts USING fts5(
    uri UNINDEXED, run_id UNINDEXED, trial_id UNINDEXED, span_type, tool_name, error_text, searchable_text
);
CREATE TABLE grades(
    grade_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, trial_id TEXT NOT NULL, grader_name TEXT NOT NULL,
    grader_type TEXT NOT NULL, passed INTEGER, score REAL, dimensions_json TEXT NOT NULL,
    evidence_span_uris_json TEXT NOT NULL, judge_model TEXT, judge_input_tokens INTEGER,
    judge_output_tokens INTEGER, judge_duration_ms REAL, judge_cost_usd REAL, created_at TEXT,
    FOREIGN KEY (run_id, trial_id) REFERENCES trials
);
CREATE TABLE judge_calibrations(
    calibration_id TEXT PRIMARY KEY, grade_id TEXT NOT NULL REFERENCES grades, run_id TEXT NOT NULL,
    trial_id TEXT NOT NULL, dimension_name TEXT, original_score REAL, calibrated_score REAL,
    original_passed INTEGER, calibrated_passed INTEGER, rationale TEXT, reviewer TEXT,
    evidence_span_uris_json TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (run_id, trial_id) REFERENCES trials
);
CREATE TABLE annotations(
    annotation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, trial_id TEXT NOT NULL, span_uri TEXT REFERENCES spans,
    turn_idx INTEGER, field_path TEXT, snippet TEXT, tags_json TEXT NOT NULL DEFAULT '[]', note TEXT,
    author TEXT, status TEXT DEFAULT 'open', created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (run_id, trial_id) REFERENCES trials
);
CREATE TABLE ingest_diagnostics(
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, trial_id TEXT, source_path TEXT NOT NULL,
    source_key TEXT NOT NULL, line_number INTEGER NOT NULL, severity TEXT NOT NULL,
    code TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX trials_outcome ON trials(run_id, outcome, partial);
CREATE INDEX trials_task ON trials(run_id, task_id);
CREATE INDEX spans_turn ON spans(run_id, trial_id, turn_idx, seq_idx);
CREATE INDEX spans_sequence ON spans(run_id, trial_id, seq_idx);
CREATE INDEX spans_errors ON spans(run_id, span_type, is_error);
CREATE INDEX spans_signature ON spans(run_id, error_signature);
CREATE INDEX grades_trial ON grades(run_id, trial_id);
CREATE INDEX annotations_trial ON annotations(run_id, trial_id);
CREATE INDEX annotations_span ON annotations(span_uri);
CREATE INDEX diagnostics_trial ON ingest_diagnostics(run_id, trial_id);
CREATE INDEX diagnostics_source ON ingest_diagnostics(source_key);
"""


def _schema_ready(db: sqlite3.Connection) -> bool:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='schema_meta'").fetchone():
        return False
    row = db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    if row is None or row[0] != "1":
        raise ValueError("Unsupported AgentEval store schema")
    return True


def migrate(db: sqlite3.Connection) -> None:
    if _schema_ready(db):
        return
    # Another connection may finish initialization while this writer is waiting.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not _schema_ready(db):
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    db.execute(statement)
