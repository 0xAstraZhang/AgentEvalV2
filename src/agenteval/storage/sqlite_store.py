"""Transactional UTP ingest, materialized trial rollups, and ledger queries."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from agenteval.protocol import (
    BlobRecord,
    GradeRecord,
    RunMetaRecord,
    SpanRecord,
    SpanType,
    TrialEndRecord,
    TrialStartRecord,
    compute_error_signature,
    compute_task_digest,
    format_span_uri,
    parse_eval_uri,
)
from agenteval.protocol.redaction import Redactor
from agenteval.protocol.utp import canonical_json
from agenteval.protocol.validation import (
    DEFAULT_MAX_RECORD_BYTES,
    StreamDiagnostic,
    numbered_utp_jsonl,
)

from .blobs import BlobMeta, BlobStore
from .migrations import migrate

_OFFLOAD_BYTES = 32 * 1024
_SEARCH_CHARS = 8192
_SHA = re.compile(r"(?:sha256:)?([a-f0-9]{64})")
_LLM_COLUMNS = (
    "model",
    "response_model",
    "endpoint",
    "http_status",
    "ttft_ms",
    "retry_attempt",
    "response_received",
    "input_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "provider_cost_usd",
    "system_prompt_ref",
    "tools_schema_ref",
)
_TOOL_COLUMNS = ("tool_name", "call_id", "error_type")
_FIELDS = {
    "llm_call": (
        ("system_prompt", "system_prompt_ref"),
        ("tools_schema", "tools_schema_ref"),
        ("messages", "messages_blob_ref"),
        ("response_message", "response_blob_ref"),
    ),
    "tool_call": (
        ("raw_arguments", "raw_arguments_blob_ref"),
        ("raw_result", "raw_result_blob_ref"),
    ),
}


@dataclass
class IngestReport:
    files: int = 0
    records: int = 0
    spans: int = 0
    diagnostics: int = 0
    trials: int = 0
    partial_trials: int = 0


@dataclass(frozen=True)
class IngestDiagnosticSummary:
    source_path: str
    line_number: int
    severity: str
    code: str
    message: str
    run_id: str | None = None
    trial_id: str | None = None


@dataclass
class IngestResult:
    report: IngestReport
    run_ids: list[str]
    trials: list[tuple[str, str]]
    diagnostic_samples: list[IngestDiagnosticSummary]


def _blob_fields(kind: str, payload: dict) -> Iterator[tuple[dict, str, str]]:
    for field, ref in _FIELDS.get(kind, ()):
        yield payload, field, ref
    if kind == "retrieval":
        for doc in payload["documents"]:
            yield doc, "text", "text_blob_ref"


def _search_text(value: Any, limit: int = _SEARCH_CHARS) -> str:
    parts = []
    remaining = limit

    def visit(item):
        nonlocal remaining
        if isinstance(item, str):
            part = item[:remaining]
            parts.append(part)
            remaining -= len(part) + 1
        elif isinstance(item, (dict, list)):
            for child in item.values() if isinstance(item, dict) else item:
                if remaining <= 0:
                    break
                visit(child)

    visit(value)
    return " ".join(parts)


def _safe_id(redactor: Redactor, value: str) -> str:
    if redactor.redact_text(value) == value:
        return value
    return "redacted-" + hashlib.sha256(value.encode()).hexdigest()


def _evidence(uris: list[str], source_run: str, run: str, redactor: Redactor) -> list[str]:
    result = []
    for uri in uris:
        try:
            address = parse_eval_uri(uri)
        except ValueError:
            address = None
        if address and address.span_id is not None:
            result.append(
                format_span_uri(
                    run if address.run_id == source_run else _safe_id(redactor, address.run_id),
                    _safe_id(redactor, address.trial_id),
                    address.turn_idx,
                    _safe_id(redactor, address.span_id),
                )
            )
        else:
            result.append(redactor.redact_text(uri))
    return result


_ROLLUP = """
WITH turns AS (
    SELECT turn_idx, COUNT(*) spans, SUM(span_type='llm_call') llms, SUM(span_type='tool_call') tools,
           SUM(span_type='tool_call' AND is_error=1) tool_errors,
           SUM(span_type='llm_call' AND is_error=1) llm_errors,
           SUM(input_tokens) inputs, SUM(cached_input_tokens) cached, SUM(output_tokens) outputs,
           SUM(reasoning_tokens) reasoning, SUM(provider_cost_usd) cost,
           MAX(span_type='llm_call' AND (input_tokens IS NULL OR output_tokens IS NULL)) missing_tokens,
           MAX(duration_ms IS NULL) missing_duration,
           MAX(span_type='llm_call' AND response_received=0) infra_error
    FROM spans WHERE run_id=:run AND trial_id=:trial GROUP BY turn_idx
)
UPDATE trials SET
(span_count, turn_count, llm_call_count, tool_call_count, tool_error_count, llm_error_count,
 total_input_tokens, total_cached_input_tokens, total_output_tokens, total_reasoning_tokens,
 total_cost_usd, max_turn_input_tokens, has_missing_tokens, has_missing_duration, outcome) =
(SELECT COALESCE(SUM(spans),0), COUNT(*), COALESCE(SUM(llms),0), COALESCE(SUM(tools),0),
 COALESCE(SUM(tool_errors),0), COALESCE(SUM(llm_errors),0), SUM(inputs), SUM(cached),
 SUM(outputs), SUM(reasoning), SUM(cost), MAX(inputs), COALESCE(MAX(missing_tokens),0),
 trials.duration_ms IS NULL OR COALESCE(MAX(missing_duration),0),
 CASE WHEN has_trial_end THEN outcome WHEN MAX(infra_error) THEN 'ERROR' ELSE 'UNSCORED' END
 FROM turns),
 partial = NOT has_trial_end OR end_partial OR EXISTS(
    SELECT 1 FROM ingest_diagnostics WHERE run_id=:run AND trial_id=:trial)
WHERE run_id=:run AND trial_id=:trial
"""


class AgentEvalStore:
    def __init__(self, store_dir: Path = Path(".agenteval")):
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.blobs = BlobStore(self.store_dir / "blobs")
        self.db = sqlite3.connect(self.store_dir / "agenteval.db")
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA busy_timeout=5000")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            migrate(self.db)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _rows(self, sql: str, args=()) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, args)]

    def _one(self, sql: str, args) -> dict | None:
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _upsert(self, table: str, keys: tuple[str, ...], values: dict, *, merge_metadata=False):
        # Table and column names come exclusively from internal call sites.
        columns = ",".join(values)
        placeholders = ",".join("?" for _ in values)
        changes = [f"{k}=excluded.{k}" for k in values if k not in keys]
        if merge_metadata:
            # Merge in Python to retain explicit JSON nulls (json_patch deletes them).
            old = self.db.execute(
                "SELECT metadata_json FROM trials WHERE run_id=? AND trial_id=?",
                (values["run_id"], values["trial_id"]),
            ).fetchone()
            if old:
                values["metadata_json"] = canonical_json(
                    json.loads(old[0]) | json.loads(values["metadata_json"])
                )
        self.db.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
            f"ON CONFLICT ({','.join(keys)}) DO UPDATE SET {','.join(changes)}",
            tuple(values.values()),
        )

    def _remember_blob(self, meta: BlobMeta) -> str:
        self.db.execute(
            "INSERT INTO blobs(sha256,content_type,byte_size,compressed_size,preview_text) "
            "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
            (
                meta.sha256,
                meta.content_type,
                meta.byte_size,
                meta.compressed_size,
                meta.preview_text,
            ),
        )
        return meta.ref

    def _external_blob(self, record: BlobRecord, redactor: Redactor):
        try:
            source_bytes = record.content.encode(record.encoding)
        except (LookupError, UnicodeError) as exc:
            raise ValueError("Invalid wire blob text encoding") from exc
        if hashlib.sha256(source_bytes).hexdigest() != record.sha256:
            raise ValueError("Wire blob SHA-256 mismatch")
        content = redactor.redact_value(record.content)
        meta = self.blobs.put_text(content, redactor.redact_text(record.content_type))
        self._remember_blob(meta)
        self._upsert(
            "blob_aliases", ("source_sha",), {"source_sha": record.sha256, "sha256": meta.sha256}
        )
        # Resolve forward references, including spans committed by an earlier ingest.
        for row in self.db.execute(
            "SELECT spans.rowid, spans.* FROM pending_blob_refs JOIN spans USING(uri) WHERE source_sha=?",
            (record.sha256,),
        ):
            payload = self._stored_payload(row)
            if meta.sha256 != record.sha256:
                for obj, _, key in _blob_fields(row["span_type"], payload):
                    if obj.get(key) in {record.sha256, "sha256:" + record.sha256}:
                        obj[key] = meta.ref
                compact, full = self._pack_payload(payload)
                self.db.execute(
                    "UPDATE spans SET payload_json=?,payload_blob_ref=?,"
                    "system_prompt_ref=?,tools_schema_ref=? WHERE uri=?",
                    (
                        compact,
                        full,
                        payload.get("system_prompt_ref"),
                        payload.get("tools_schema_ref"),
                        row["uri"],
                    ),
                )
            self._index_span(row["rowid"], row, payload)
        self.db.execute("DELETE FROM pending_blob_refs WHERE source_sha=?", (record.sha256,))

    def _pack_payload(self, payload: dict) -> tuple[str, str | None]:
        encoded = canonical_json(payload)
        if len(encoded.encode()) > _OFFLOAD_BYTES:
            return "{}", self._remember_blob(self.blobs.put_text(encoded, "application/json"))
        return encoded, None

    def _store_span(self, span: SpanRecord):
        p = span.payload
        signature = compute_error_signature(span)
        pending = set()
        json_fields = []
        for obj, field, ref_key in _blob_fields(span.span_type, p):
            value = obj.get(field)
            if value is not None:
                as_json = field in {
                    "messages",
                    "response_message",
                    "tools_schema",
                } or not isinstance(value, str)
                content = canonical_json(value) if as_json else value
                if (
                    field in {"system_prompt", "tools_schema"}
                    or len(content.encode()) > _OFFLOAD_BYTES
                ):
                    meta = self.blobs.put_text(
                        content, "application/json" if as_json else "text/plain"
                    )
                    obj[ref_key] = self._remember_blob(meta)
                    obj[field] = None
                    if field in {"raw_arguments", "raw_result"}:
                        json_fields.append([field, as_json])
                continue
            ref = obj.get(ref_key)
            if ref:
                match = _SHA.fullmatch(ref)
                sha = match[1]
                row = self.db.execute(
                    "SELECT sha256 FROM blob_aliases WHERE source_sha=?", (sha,)
                ).fetchone()
                obj[ref_key] = "sha256:" + (row[0] if row else sha)
                if not row and not self.blobs.exists(sha):
                    pending.add(sha)
        compact, full = self._pack_payload(p)
        llm = span.span_type == SpanType.LLM_CALL
        tool = span.span_type == SpanType.TOOL_CALL
        row = {
            "uri": span.uri,
            "run_id": span.run_id,
            "trial_id": span.trial_id,
            "turn_idx": span.turn_idx,
            "span_id": span.span_id,
            "parent_span_id": span.parent_span_id,
            "span_type": span.span_type,
            "started_at": span.started_at,
            "ended_at": span.ended_at,
            "duration_ms": span.duration_ms,
            "status": span.status,
            **{k: p.get(k) if llm else None for k in _LLM_COLUMNS},
            **{k: p.get(k) if tool else None for k in _TOOL_COLUMNS},
            "is_error": (
                None
                if (
                    span.span_type
                    in (SpanType.TOOL_CALL, SpanType.RETRIEVAL, SpanType.SUBAGENT)
                    and p.get("is_error") is None
                    and not signature
                )
                else bool(signature)
            ),
            "error_signature": signature,
            "payload_json": compact,
            "payload_blob_ref": full,
            "json_blob_fields": canonical_json(json_fields),
            "metadata_json": canonical_json(span.metadata),
        }
        # Preserve encounter order on replacement. The sequence index makes append a single seek.
        columns = ",".join(row)
        changes = ",".join(f"{k}=excluded.{k}" for k in row if k != "uri")
        rowid = self.db.execute(
            f"INSERT INTO spans ({columns},seq_idx) VALUES ({','.join(':' + k for k in row)},"
            "(SELECT COALESCE(MAX(seq_idx)+1,0) FROM spans WHERE run_id=:run_id AND trial_id=:trial_id)) "
            f"ON CONFLICT(uri) DO UPDATE SET {changes} RETURNING rowid",
            row,
        ).fetchone()[0]
        self.db.execute("DELETE FROM pending_blob_refs WHERE uri=?", (row["uri"],))
        self.db.executemany(
            "INSERT INTO pending_blob_refs VALUES (?,?)", ((sha, row["uri"]) for sha in pending)
        )
        self._index_span(rowid, row, p)

    def _index_span(self, rowid: int, row: Mapping, payload: dict) -> None:
        previews = []
        remaining = _SEARCH_CHARS // 2
        for obj, field, key in _blob_fields(row["span_type"], payload):
            if remaining <= 0:
                break
            if obj.get(field) is None and (ref := obj.get(key)):
                meta = self.db.execute(
                    "SELECT preview_text FROM blobs WHERE sha256=?", (ref.removeprefix("sha256:"),)
                ).fetchone()
                if meta:
                    preview = meta[0][:remaining]
                    previews.append(preview)
                    remaining -= len(preview) + 1
        search = _search_text([previews, payload])
        error_text = _search_text(
            [payload.get("raw_error"), payload.get("error_traceback"), payload.get("error_type")],
            2048,
        )
        self.db.execute("DELETE FROM spans_fts WHERE rowid=?", (rowid,))
        self.db.execute(
            "INSERT INTO spans_fts(rowid,uri,run_id,trial_id,span_type,tool_name,"
            "error_text,searchable_text) VALUES (?,?,?,?,?,?,?,?)",
            (
                rowid,
                row["uri"],
                row["run_id"],
                row["trial_id"],
                row["span_type"],
                (row["tool_name"] or "")[:1024],
                error_text,
                search,
            ),
        )

    def _stored_payload(self, span: Mapping) -> dict:
        if span["payload_blob_ref"]:
            return json.loads(self.blobs.get_text(span["payload_blob_ref"]))
        return json.loads(span["payload_json"])

    def rehydrate_span_payload(self, span: str | Mapping) -> dict:
        if isinstance(span, str):
            uri = span
            span = self.get_span(uri)
            if span is None:
                raise KeyError(uri)
        p = self._stored_payload(span)
        codecs = dict(json.loads(span["json_blob_fields"]))
        for obj, field, key in _blob_fields(span["span_type"], p):
            if obj.get(field) is not None or not (ref := obj.get(key)):
                continue
            value = self.blobs.get_text(ref)
            is_json = field in {"tools_schema", "messages", "response_message"}
            if field in {"raw_arguments", "raw_result"}:
                if field in codecs:
                    is_json = codecs[field]
                else:
                    meta = self.db.execute(
                        "SELECT content_type FROM blobs WHERE sha256=?",
                        (ref.removeprefix("sha256:"),),
                    ).fetchone()
                    is_json = bool(meta and meta[0] == "application/json")
            obj[field] = json.loads(value) if is_json else value
        return p

    def _write_grade(self, grade: GradeRecord):
        accounting = grade.judge_accounting
        self._upsert(
            "grades",
            ("grade_id",),
            {
                "grade_id": grade.grade_id,
                "run_id": grade.run_id,
                "trial_id": grade.trial_id,
                "grader_name": grade.grader_name,
                "grader_type": grade.grader_type,
                "passed": grade.passed,
                "score": grade.score,
                "dimensions_json": canonical_json([d.model_dump() for d in grade.dimensions]),
                "evidence_span_uris_json": canonical_json(grade.evidence_span_uris),
                "judge_model": accounting.model if accounting else None,
                "judge_input_tokens": accounting.input_tokens if accounting else None,
                "judge_output_tokens": accounting.output_tokens if accounting else None,
                "judge_duration_ms": accounting.duration_ms if accounting else None,
                "judge_cost_usd": accounting.cost_usd if accounting else None,
                "created_at": grade.created_at,
            },
        )

    def _ingest_record(self, item, run: str, trial: str | None, redactor: Redactor):
        clean = redactor.redact_value
        if isinstance(item, RunMetaRecord):
            self._upsert(
                "runs",
                ("run_id",),
                {
                    "run_id": run,
                    "created_at": clean(item.created_at),
                    "sut_name": clean(item.sut_name),
                    "sut_version": clean(item.sut_version),
                    "git_commit": clean(item.git_commit),
                    "redaction_applied": item.redaction_applied or redactor.config.enabled,
                    "metadata_json": canonical_json(clean(item.metadata)),
                },
            )
        elif isinstance(item, TrialStartRecord):
            self._upsert(
                "trials",
                ("run_id", "trial_id"),
                {
                    "run_id": run,
                    "trial_id": trial,
                    "task_id": clean(item.task_id),
                    "task_digest": clean(item.task_digest)
                    or compute_task_digest(item.task_id, item.input_payload),
                    "started_at": clean(item.started_at),
                    "input_payload_json": canonical_json(clean(item.input_payload)),
                    "metadata_json": canonical_json(clean(item.metadata)),
                },
                merge_metadata=True,
            )
        elif isinstance(item, TrialEndRecord):
            self._upsert(
                "trials",
                ("run_id", "trial_id"),
                {
                    "run_id": run,
                    "trial_id": trial,
                    "ended_at": clean(item.ended_at),
                    "duration_ms": item.duration_ms,
                    "outcome": item.outcome,
                    "has_trial_end": 1,
                    "end_partial": item.partial,
                    "final_output_json": canonical_json(clean(item.final_output)),
                    "error_summary": clean(item.error_summary),
                    "metadata_json": canonical_json(clean(item.metadata)),
                },
                merge_metadata=True,
            )
        elif isinstance(item, SpanRecord):
            p = clean(item.payload)
            # Addresses and protocol enums remain usable under broad custom text patterns.
            for (obj, _, key), (original, _, _) in zip(
                _blob_fields(item.span_type, p),
                _blob_fields(item.span_type, item.payload),
                strict=True,
            ):
                if original.get(key):
                    if not _SHA.fullmatch(original[key]):
                        raise ValueError("Invalid blob reference")
                    obj[key] = original[key]
            if item.span_type == SpanType.GUARDRAIL:
                p.update(direction=item.payload["direction"], action=item.payload["action"])
            if item.span_type == SpanType.SUBAGENT and item.payload["child_trial_id"]:
                p["child_trial_id"] = _safe_id(redactor, item.payload["child_trial_id"])
            self._store_span(
                item.model_copy(
                    update={
                        "run_id": run,
                        "trial_id": trial,
                        "span_id": _safe_id(redactor, item.span_id),
                        "parent_span_id": _safe_id(redactor, item.parent_span_id)
                        if item.parent_span_id
                        else None,
                        "metadata": clean(item.metadata),
                        "payload": p,
                        "started_at": clean(item.started_at),
                        "ended_at": clean(item.ended_at),
                    }
                )
            )
        elif isinstance(item, GradeRecord):
            dims = []
            for dim in item.dimensions:
                values = clean(dim.model_dump())
                values["evidence_span_uris"] = _evidence(
                    dim.evidence_span_uris, item.run_id, run, redactor
                )
                dims.append(dim.model_copy(update=values))
            self._write_grade(
                item.model_copy(
                    update={
                        "run_id": run,
                        "trial_id": trial,
                        "grade_id": _safe_id(redactor, item.grade_id),
                        "grader_name": clean(item.grader_name),
                        "created_at": clean(item.created_at),
                        "dimensions": dims,
                        "evidence_span_uris": _evidence(
                            item.evidence_span_uris, item.run_id, run, redactor
                        ),
                        "judge_accounting": item.judge_accounting.model_copy(
                            update={"model": clean(item.judge_accounting.model)}
                        )
                        if item.judge_accounting
                        else None,
                    }
                )
            )

    def ingest_path(
        self,
        path: Path,
        *,
        redactor: Redactor | None = None,
        max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
        run_id_override: str | None = None,
    ) -> IngestReport:
        return self.ingest_path_detailed(
            path,
            redactor=redactor,
            max_record_bytes=max_record_bytes,
            run_id_override=run_id_override,
        ).report

    def ingest_path_detailed(
        self,
        path: Path,
        *,
        redactor: Redactor | None = None,
        max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
        run_id_override: str | None = None,
        source_root: Path | None = None,
        source_prefix: str | None = None,
        diagnostic_sample_limit: int = 25,
    ) -> IngestResult:
        path = Path(path).resolve()
        resolved_root = Path(source_root).resolve() if source_root is not None else None
        redactor = redactor or Redactor()
        if run_id_override is not None:
            RunMetaRecord(run_id=run_id_override)
        if max_record_bytes < 1:
            raise ValueError("max_record_bytes must be positive")
        if path.is_dir():
            paths = sorted(p for p in path.rglob("*.jsonl") if p.is_file())
        elif path.is_file() and path.suffix == ".jsonl":
            paths = [path]
        else:
            raise ValueError("Expected a .jsonl file or a directory")
        report = IngestReport(files=len(paths))
        touched: set[tuple[str, str]] = set()
        runs: set[str] = set()
        diagnostic_samples: list[IngestDiagnosticSummary] = []

        def touch(run, trial):
            if run not in runs:
                self.db.execute(
                    "INSERT INTO runs(run_id,redaction_applied) VALUES (?,?) ON CONFLICT DO NOTHING",
                    (run, redactor.config.enabled),
                )
                runs.add(run)
            if trial is not None and (run, trial) not in touched:
                self.db.execute(
                    "INSERT INTO trials(run_id,trial_id) VALUES (?,?) ON CONFLICT DO NOTHING",
                    (run, trial),
                )
                touched.add((run, trial))

        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for source in paths:
                if source_prefix is not None and resolved_root is not None:
                    rel = source.relative_to(resolved_root).as_posix()
                    source_path = redactor.redact_text(rel)
                    key_input = f"{source_prefix}:{rel}"
                else:
                    source_path = redactor.redact_text(str(source))
                    key_input = str(source)
                source_key = hashlib.sha256(
                    canonical_json([key_input, run_id_override]).encode()
                ).hexdigest()
                previous = self.db.execute(
                    "SELECT DISTINCT run_id,trial_id FROM ingest_diagnostics WHERE source_key=? "
                    "AND run_id IS NOT NULL AND trial_id IS NOT NULL",
                    (source_key,),
                )
                for old_run, old_trial in previous:
                    touch(old_run, old_trial)
                self.db.execute(
                    "DELETE FROM ingest_diagnostics WHERE source_key=?",
                    (source_key,),
                )
                active = set()
                for number, item in numbered_utp_jsonl(source, max_record_bytes=max_record_bytes):
                    original_run = run_id_override or getattr(item, "run_id", None)
                    run = _safe_id(redactor, original_run) if original_run else None
                    original_trial = getattr(item, "trial_id", None)
                    trial = _safe_id(redactor, original_trial) if original_trial else None
                    if isinstance(item, StreamDiagnostic):
                        if run is None or trial is None:
                            candidates = {
                                (r, t)
                                for r, t in active
                                if (run is None or r == run) and (trial is None or t == trial)
                            }
                            if len(candidates) == 1:
                                run, trial = candidates.pop()
                        diagnostic = item
                    else:
                        if run:
                            touch(run, trial)
                        # A schema/storage representation error must not commit half a record.
                        self.db.execute("SAVEPOINT record")
                        try:
                            if isinstance(item, BlobRecord):
                                self._external_blob(item, redactor)
                            else:
                                self._ingest_record(item, run, trial, redactor)
                        except (ValueError, OverflowError, RecursionError) as exc:
                            self.db.execute("ROLLBACK TO record")
                            # Error text can originate inside an untrusted serialized payload.
                            diagnostic = StreamDiagnostic(
                                source_path,
                                number,
                                "error",
                                "SCHEMA_ERROR",
                                f"Unstorable UTP record ({type(exc).__name__})",
                            )
                        else:
                            report.records += 1
                            report.spans += isinstance(item, SpanRecord)
                            if isinstance(item, TrialEndRecord):
                                active.discard((run, trial))
                            elif isinstance(item, (TrialStartRecord, SpanRecord)):
                                active.add((run, trial))
                            continue
                        finally:
                            self.db.execute("RELEASE record")
                    if run and trial:
                        touch(run, trial)
                    safe_message = redactor.redact_text(diagnostic.message)
                    self.db.execute(
                        "INSERT INTO ingest_diagnostics(run_id,trial_id,source_path,source_key,"
                        "line_number,severity,code,message) VALUES (?,?,?,?,?,?,?,?)",
                        (
                            run,
                            trial,
                            source_path,
                            source_key,
                            number,
                            diagnostic.severity,
                            diagnostic.code,
                            safe_message,
                        ),
                    )
                    if len(diagnostic_samples) < diagnostic_sample_limit:
                        diagnostic_samples.append(
                            IngestDiagnosticSummary(
                                source_path=source_path,
                                line_number=number,
                                severity=diagnostic.severity,
                                code=diagnostic.code,
                                message=safe_message,
                                run_id=run,
                                trial_id=trial,
                            )
                        )
                    report.diagnostics += 1
            for run, trial in touched:
                params = {"run": run, "trial": trial}
                self.db.execute(_ROLLUP, params)
                report.partial_trials += self.db.execute(
                    "SELECT partial FROM trials WHERE run_id=:run AND trial_id=:trial",
                    params,
                ).fetchone()[0]
            report.trials = len(touched)
            self.db.execute("PRAGMA optimize")
        return IngestResult(
            report=report,
            run_ids=sorted(runs),
            trials=sorted(touched),
            diagnostic_samples=diagnostic_samples,
        )

    def list_runs(self) -> list[dict]:
        return self._rows("SELECT * FROM runs ORDER BY run_id")

    def start_run(self, record: RunMetaRecord) -> None:
        redactor = Redactor()
        with self.db:
            if self.get_run(record.run_id) is None:
                self._ingest_record(record, record.run_id, None, redactor)

    def save_attempt(
        self,
        start: TrialStartRecord,
        records: Sequence[SpanRecord | BlobRecord | GradeRecord],
        end: TrialEndRecord,
    ) -> None:
        """Atomically replace an attempt, including its FTS index and derived totals."""
        run, trial = start.run_id, start.trial_id
        key = (run, trial)
        redactor = Redactor()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "DELETE FROM spans_fts WHERE rowid IN "
                "(SELECT rowid FROM spans WHERE run_id=? AND trial_id=?)",
                key,
            )
            # Foreign keys protect evidence referenced by annotations and calibrated grades.
            for table in ("spans", "grades", "ingest_diagnostics"):
                self.db.execute(f"DELETE FROM {table} WHERE run_id=? AND trial_id=?", key)
            self.db.execute(
                "UPDATE trials SET metadata_json='{}' WHERE run_id=? AND trial_id=?", key
            )
            self._ingest_record(start, run, trial, redactor)
            for record in (*records, end):
                if isinstance(record, BlobRecord):
                    self._external_blob(record, redactor)
                else:
                    if (record.run_id, record.trial_id) != key:
                        raise ValueError("Record belongs to another trial")
                    self._ingest_record(record, run, trial, redactor)
            self.db.execute(_ROLLUP, {"run": run, "trial": trial})

    def finish_grading(self, end: TrialEndRecord, grades: Sequence[GradeRecord]) -> None:
        """Publish all grades and their derived outcome in one commit."""
        redactor = Redactor()
        with self.db:
            for grade in grades:
                self._ingest_record(grade, end.run_id, end.trial_id, redactor)
            self._ingest_record(end, end.run_id, end.trial_id, redactor)
            self.db.execute(_ROLLUP, {"run": end.run_id, "trial": end.trial_id})

    def get_run(self, run_id: str) -> dict | None:
        return self._one("SELECT * FROM runs WHERE run_id=?", (run_id,))

    def list_trials(
        self,
        run_id: str,
        *,
        outcome: str | None = None,
        partial: bool | None = None,
        task_id: str | None = None,
        limit: int = -1,
        offset: int = 0,
    ) -> list[dict]:
        filters = {"run_id": run_id}
        filters.update(
            {
                k: v
                for k, v in (("outcome", outcome), ("partial", partial), ("task_id", task_id))
                if v is not None
            }
        )
        where = " AND ".join(f"{k}=?" for k in filters)
        return self._rows(
            f"SELECT * FROM trials WHERE {where} ORDER BY trial_id LIMIT ? OFFSET ?",
            (*filters.values(), limit, offset),
        )

    def get_trial(self, run_id: str, trial_id: str) -> dict | None:
        return self._one("SELECT * FROM trials WHERE run_id=? AND trial_id=?", (run_id, trial_id))

    def get_trial_spans(
        self, run_id: str, trial_id: str, *, turn_idx: int | None = None
    ) -> list[dict]:
        args = (run_id, trial_id)
        where = "run_id=? AND trial_id=?"
        if turn_idx is not None:
            args += (turn_idx,)
            where += " AND turn_idx=?"
        return self._rows(f"SELECT * FROM spans WHERE {where} ORDER BY turn_idx,seq_idx", args)

    def get_span(self, uri: str) -> dict | None:
        return self._one("SELECT * FROM spans WHERE uri=?", (uri,))

    def search_fts(self, run_id: str, query: str, *, limit: int = 50) -> list[dict]:
        return self._rows(
            "SELECT uri,run_id,trial_id,span_type,tool_name,error_text FROM spans_fts "
            "WHERE spans_fts MATCH ? AND run_id=? ORDER BY rank LIMIT ?",
            (query, run_id, limit),
        )

    def add_grade(self, grade: GradeRecord) -> str:
        with self.db:
            self._write_grade(grade)
        return grade.grade_id

    def list_grades(self, run_id: str, trial_id: str | None = None) -> list[dict]:
        return self._list_by_trial("grades", run_id, trial_id, "grade_id")

    def _list_by_trial(
        self, table: str, run_id: str, trial_id: str | None, order: str
    ) -> list[dict]:
        if trial_id is None:
            return self._rows(f"SELECT * FROM {table} WHERE run_id=? ORDER BY {order}", (run_id,))
        return self._rows(
            f"SELECT * FROM {table} WHERE run_id=? AND trial_id=? ORDER BY {order}",
            (run_id, trial_id),
        )

    def list_diagnostics(
        self, run_id: str | None = None, trial_id: str | None = None
    ) -> list[dict]:
        if run_id is None:
            return self._rows("SELECT * FROM ingest_diagnostics ORDER BY id")
        return self._list_by_trial("ingest_diagnostics", run_id, trial_id, "id")

    def add_annotation(
        self,
        run_id: str,
        trial_id: str,
        *,
        span_uri: str | None = None,
        turn_idx: int | None = None,
        field_path: str | None = None,
        snippet: str | None = None,
        tags: Sequence[str] = (),
        note: str | None = None,
        author: str | None = None,
        status: str = "open",
        annotation_id: str | None = None,
    ) -> str:
        annotation_id = annotation_id or uuid4().hex
        if span_uri:
            anchor = parse_eval_uri(span_uri)
            if (anchor.run_id, anchor.trial_id) != (run_id, trial_id) or (
                turn_idx is not None and turn_idx != anchor.turn_idx
            ):
                raise ValueError("Annotation and span must belong to the same trial and turn")
            turn_idx = anchor.turn_idx
        with self.db:
            self.db.execute(
                "INSERT INTO annotations(annotation_id,run_id,trial_id,span_uri,turn_idx,"
                "field_path,snippet,tags_json,note,author,status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    annotation_id,
                    run_id,
                    trial_id,
                    span_uri,
                    turn_idx,
                    field_path,
                    snippet,
                    canonical_json(list(tags)),
                    note,
                    author,
                    status,
                ),
            )
        return annotation_id

    def list_annotations(self, run_id: str, trial_id: str | None = None) -> list[dict]:
        return self._list_by_trial("annotations", run_id, trial_id, "annotation_id")

    def update_annotation(self, annotation_id: str, **changes) -> bool:
        if not changes or changes.keys() - {
            "note",
            "tags",
            "author",
            "status",
            "field_path",
            "snippet",
        }:
            raise ValueError("Expected editable annotation fields")
        if "tags" in changes:
            changes["tags_json"] = canonical_json(list(changes.pop("tags")))
        assignments = ",".join(f"{k}=?" for k in changes)
        with self.db:
            return bool(
                self.db.execute(
                    f"UPDATE annotations SET {assignments},updated_at=CURRENT_TIMESTAMP "
                    "WHERE annotation_id=?",
                    (*changes.values(), annotation_id),
                ).rowcount
            )

    def delete_annotation(self, annotation_id: str) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "DELETE FROM annotations WHERE annotation_id=?", (annotation_id,)
                ).rowcount
            )

    def add_calibration(
        self,
        grade_id: str,
        *,
        dimension_name: str | None = None,
        original_score: float | None = None,
        calibrated_score: float | None = None,
        original_passed: bool | None = None,
        calibrated_passed: bool | None = None,
        rationale: str | None = None,
        reviewer: str | None = None,
        evidence_span_uris: Sequence[str] = (),
        calibration_id: str | None = None,
    ) -> str:
        calibration_id = calibration_id or uuid4().hex
        with self.db:
            inserted = self.db.execute(
                "INSERT INTO judge_calibrations(calibration_id,grade_id,run_id,trial_id,dimension_name,"
                "original_score,calibrated_score,original_passed,calibrated_passed,rationale,reviewer,"
                "evidence_span_uris_json) SELECT ?,grade_id,run_id,trial_id,?,?,?,?,?,?,?,? FROM grades WHERE grade_id=?",
                (
                    calibration_id,
                    dimension_name,
                    original_score,
                    calibrated_score,
                    original_passed,
                    calibrated_passed,
                    rationale,
                    reviewer,
                    canonical_json(list(evidence_span_uris)),
                    grade_id,
                ),
            )
            if not inserted.rowcount:
                raise KeyError(grade_id)
        return calibration_id

    def list_calibrations(self, run_id: str, trial_id: str | None = None) -> list[dict]:
        return self._list_by_trial("judge_calibrations", run_id, trial_id, "calibration_id")
