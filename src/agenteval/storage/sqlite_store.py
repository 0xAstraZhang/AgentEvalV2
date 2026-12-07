"""Transactional UTP v2 ingest, materialized trajectory rollups, and ledger queries."""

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

from agenteval._config import resolve_store_dir
from agenteval.protocol import (
    BlobRecord,
    GradeRecord,
    SpanRecord,
    SpanType,
    TrajectoryEndRecord,
    TrajectoryStartRecord,
    compute_error_signature,
    compute_task_digest,
    format_span_uri,
    normalize_group_name,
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
    trajectories: int = 0
    partial_trajectories: int = 0


@dataclass(frozen=True)
class IngestDiagnosticSummary:
    source_path: str
    line_number: int
    severity: str
    code: str
    message: str
    trajectory_id: str | None = None


@dataclass
class IngestResult:
    report: IngestReport
    trajectory_ids: list[str]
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


def _evidence(uris: list[str], redactor: Redactor) -> list[str]:
    result = []
    for uri in uris:
        try:
            address = parse_eval_uri(uri)
        except ValueError:
            address = None
        if address and address.span_id is not None:
            result.append(
                format_span_uri(
                    _safe_id(redactor, address.trajectory_id),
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
           MAX(span_type='llm_call' AND response_received=0) infra_error,
           MIN(started_at) first_span_at
    FROM spans WHERE trajectory_id=:tid GROUP BY turn_idx
)
UPDATE trajectories SET
(span_count, turn_count, llm_call_count, tool_call_count, tool_error_count, llm_error_count,
 total_input_tokens, total_cached_input_tokens, total_output_tokens, total_reasoning_tokens,
 total_cost_usd, max_turn_input_tokens, has_missing_tokens, has_missing_duration, outcome, started_at) =
(SELECT COALESCE(SUM(spans),0), COUNT(*), COALESCE(SUM(llms),0), COALESCE(SUM(tools),0),
 COALESCE(SUM(tool_errors),0), COALESCE(SUM(llm_errors),0), SUM(inputs), SUM(cached),
 SUM(outputs), SUM(reasoning), SUM(cost), MAX(inputs), COALESCE(MAX(missing_tokens),0),
 trajectories.duration_ms IS NULL OR COALESCE(MAX(missing_duration),0),
 CASE WHEN has_trajectory_end THEN outcome WHEN MAX(infra_error) THEN 'ERROR' ELSE 'UNSCORED' END,
 COALESCE(trajectories.started_at, MIN(first_span_at))
 FROM turns),
 partial = NOT has_trajectory_end OR end_partial OR EXISTS(
    SELECT 1 FROM ingest_diagnostics WHERE trajectory_id=:tid)
WHERE trajectory_id=:tid
"""


class GroupExistsError(ValueError):
    """Raised when renaming a group onto an existing target group name."""


class AgentEvalStore:
    def __init__(self, store_dir: Path | str | None = None):
        self.store_dir = resolve_store_dir(store_dir)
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
                "SELECT metadata_json FROM trajectories WHERE trajectory_id=?",
                (values["trajectory_id"],),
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
            "trajectory_id": span.trajectory_id,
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
            "(SELECT COALESCE(MAX(seq_idx)+1,0) FROM spans WHERE trajectory_id=:trajectory_id)) "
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
            "INSERT INTO spans_fts(rowid,uri,trajectory_id,span_type,tool_name,"
            "error_text,searchable_text) VALUES (?,?,?,?,?,?,?)",
            (
                rowid,
                row["uri"],
                row["trajectory_id"],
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
                "trajectory_id": grade.trajectory_id,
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

    def _ingest_record(self, item, tid: str | None, redactor: Redactor):
        clean = redactor.redact_value
        if isinstance(item, TrajectoryStartRecord):
            values = {
                "trajectory_id": tid,
                "title": clean(item.title),
                "task_id": clean(item.task_id),
                "task_digest": clean(item.task_digest)
                or (
                    compute_task_digest(item.task_id, item.input_payload)
                    if item.task_id is not None
                    else None
                ),
                "source_format": clean(item.source_format),
                "sut_name": clean(item.sut_name),
                "started_at": clean(item.started_at),
                "input_payload_json": canonical_json(clean(item.input_payload)),
                "metadata_json": canonical_json(clean(item.metadata)),
            }
            if item.group_name is not None:
                values["group_name"] = normalize_group_name(clean(item.group_name))
            self._upsert("trajectories", ("trajectory_id",), values, merge_metadata=True)
        elif isinstance(item, TrajectoryEndRecord):
            self._upsert(
                "trajectories",
                ("trajectory_id",),
                {
                    "trajectory_id": tid,
                    "ended_at": clean(item.ended_at),
                    "duration_ms": item.duration_ms,
                    "outcome": item.outcome,
                    "has_trajectory_end": 1,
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
            if item.span_type == SpanType.SUBAGENT and item.payload["child_trajectory_id"]:
                p["child_trajectory_id"] = _safe_id(redactor, item.payload["child_trajectory_id"])
            self._store_span(
                item.model_copy(
                    update={
                        "trajectory_id": tid,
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
                values["evidence_span_uris"] = _evidence(dim.evidence_span_uris, redactor)
                dims.append(dim.model_copy(update=values))
            self._write_grade(
                item.model_copy(
                    update={
                        "trajectory_id": tid,
                        "grade_id": _safe_id(redactor, item.grade_id),
                        "grader_name": clean(item.grader_name),
                        "created_at": clean(item.created_at),
                        "dimensions": dims,
                        "evidence_span_uris": _evidence(item.evidence_span_uris, redactor),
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
        group_name: str | None = None,
    ) -> IngestReport:
        return self.ingest_path_detailed(
            path,
            redactor=redactor,
            max_record_bytes=max_record_bytes,
            group_name=group_name,
        ).report

    def ingest_path_detailed(
        self,
        path: Path,
        *,
        redactor: Redactor | None = None,
        max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
        source_root: Path | None = None,
        source_prefix: str | None = None,
        diagnostic_sample_limit: int = 25,
        group_name: str | None = None,
    ) -> IngestResult:
        path = Path(path).resolve()
        resolved_root = Path(source_root).resolve() if source_root is not None else None
        redactor = redactor or Redactor()
        normalized_group = normalize_group_name(group_name)
        if max_record_bytes < 1:
            raise ValueError("max_record_bytes must be positive")
        if path.is_dir():
            paths = sorted(p for p in path.rglob("*.jsonl") if p.is_file())
        elif path.is_file() and path.suffix == ".jsonl":
            paths = [path]
        else:
            raise ValueError("Expected a .jsonl file or a directory")
        report = IngestReport(files=len(paths))
        touched: set[str] = set()
        diagnostic_samples: list[IngestDiagnosticSummary] = []

        def touch(tid: str):
            if tid not in touched:
                self.db.execute(
                    "INSERT INTO trajectories(trajectory_id) VALUES (?) ON CONFLICT DO NOTHING",
                    (tid,),
                )
                touched.add(tid)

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
                source_key = hashlib.sha256(canonical_json([key_input]).encode()).hexdigest()
                previous = self.db.execute(
                    "SELECT DISTINCT trajectory_id FROM ingest_diagnostics WHERE source_key=? "
                    "AND trajectory_id IS NOT NULL",
                    (source_key,),
                )
                for (old_tid,) in previous:
                    if self.get_trajectory(old_tid) is not None:
                        touch(old_tid)
                self.db.execute(
                    "DELETE FROM ingest_diagnostics WHERE source_key=?",
                    (source_key,),
                )
                active: set[str] = set()
                for number, item in numbered_utp_jsonl(source, max_record_bytes=max_record_bytes):
                    original_tid = getattr(item, "trajectory_id", None)
                    tid = _safe_id(redactor, original_tid) if original_tid else None
                    if isinstance(item, StreamDiagnostic):
                        if tid is None and len(active) == 1:
                            tid = next(iter(active))
                        diagnostic = item
                    else:
                        if tid:
                            touch(tid)
                        # A schema/storage representation error must not commit half a record.
                        self.db.execute("SAVEPOINT record")
                        try:
                            if isinstance(item, BlobRecord):
                                self._external_blob(item, redactor)
                            else:
                                self._ingest_record(item, tid, redactor)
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
                            if isinstance(item, TrajectoryEndRecord) and tid:
                                active.discard(tid)
                            elif isinstance(item, (TrajectoryStartRecord, SpanRecord)) and tid:
                                active.add(tid)
                            continue
                        finally:
                            self.db.execute("RELEASE record")
                    if tid:
                        touch(tid)
                    safe_message = redactor.redact_text(diagnostic.message)
                    self.db.execute(
                        "INSERT INTO ingest_diagnostics(trajectory_id,source_path,source_key,"
                        "line_number,severity,code,message) VALUES (?,?,?,?,?,?,?)",
                        (
                            tid,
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
                                trajectory_id=tid,
                            )
                        )
                    report.diagnostics += 1
            for tid in touched:
                if normalized_group is not None:
                    self.db.execute(
                        "UPDATE trajectories SET group_name=? WHERE trajectory_id=?",
                        (normalized_group, tid),
                    )
                params = {"tid": tid}
                self.db.execute(_ROLLUP, params)
                report.partial_trajectories += self.db.execute(
                    "SELECT partial FROM trajectories WHERE trajectory_id=:tid",
                    params,
                ).fetchone()[0]
            report.trajectories = len(touched)
            self.db.execute("PRAGMA optimize")
        return IngestResult(
            report=report,
            trajectory_ids=sorted(touched),
            diagnostic_samples=diagnostic_samples,
        )

    def save_trajectory(
        self,
        start: TrajectoryStartRecord,
        records: Sequence[SpanRecord | BlobRecord | GradeRecord],
        end: TrajectoryEndRecord,
    ) -> None:
        """Atomically replace a trajectory, including its FTS index and derived totals."""
        tid = start.trajectory_id
        redactor = Redactor()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "DELETE FROM spans_fts WHERE rowid IN (SELECT rowid FROM spans WHERE trajectory_id=?)",
                (tid,),
            )
            for table in ("spans", "grades", "ingest_diagnostics"):
                self.db.execute(f"DELETE FROM {table} WHERE trajectory_id=?", (tid,))
            self.db.execute(
                "UPDATE trajectories SET metadata_json='{}', group_name=NULL WHERE trajectory_id=?",
                (tid,),
            )
            self._ingest_record(start, tid, redactor)
            for record in (*records, end):
                if isinstance(record, BlobRecord):
                    self._external_blob(record, redactor)
                else:
                    if record.trajectory_id != tid:
                        raise ValueError("Record belongs to another trajectory")
                    self._ingest_record(record, tid, redactor)
            self.db.execute(_ROLLUP, {"tid": tid})

    def delete_trajectory(self, trajectory_id: str) -> bool:
        return bool(self.delete_trajectories([trajectory_id]))

    def _delete_trajectories_unlocked(self, trajectory_ids: Sequence[str]) -> list[str]:
        unique_ids = list(dict.fromkeys(tid for tid in trajectory_ids if tid))
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        existing = [
            r[0]
            for r in self.db.execute(
                f"SELECT trajectory_id FROM trajectories WHERE trajectory_id IN ({placeholders})",
                unique_ids,
            )
        ]
        if not existing:
            return []
        existing_ph = ",".join("?" for _ in existing)
        self.db.execute(
            f"DELETE FROM spans_fts WHERE rowid IN "
            f"(SELECT rowid FROM spans WHERE trajectory_id IN ({existing_ph}))",
            existing,
        )
        self.db.execute(
            f"DELETE FROM ingest_diagnostics WHERE trajectory_id IN ({existing_ph})",
            existing,
        )
        self.db.execute(
            f"DELETE FROM trajectories WHERE trajectory_id IN ({existing_ph})",
            existing,
        )
        return existing

    def delete_trajectories(self, trajectory_ids: Sequence[str]) -> list[str]:
        unique_ids = list(dict.fromkeys(tid for tid in trajectory_ids if tid))
        if not unique_ids:
            return []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self._delete_trajectories_unlocked(unique_ids)

    def list_trajectories(
        self,
        *,
        outcome: str | None = None,
        partial: bool | None = None,
        group_name: str | None = None,
        ungrouped_only: bool = False,
        include_subagents: bool = True,
        limit: int = -1,
        offset: int = 0,
    ) -> list[dict]:
        clauses: list[str] = []
        args: list[Any] = []
        if outcome is not None:
            clauses.append("outcome=?")
            args.append(outcome)
        if partial is not None:
            clauses.append("partial=?")
            args.append(partial)
        if ungrouped_only:
            clauses.append("group_name IS NULL")
        elif group_name is not None:
            clauses.append("group_name=?")
            args.append(normalize_group_name(group_name))
        if not include_subagents:
            clauses.append("json_extract(metadata_json, '$.parent_trajectory_id') IS NULL")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return self._rows(
            f"SELECT * FROM trajectories{where} "
            "ORDER BY COALESCE(started_at, created_at) DESC, trajectory_id DESC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        )

    def _expand_with_children(self, trajectory_ids: Sequence[str]) -> list[str]:
        unique_ids = list(dict.fromkeys(tid for tid in trajectory_ids if tid))
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        existing = [
            r[0]
            for r in self.db.execute(
                f"SELECT trajectory_id FROM trajectories WHERE trajectory_id IN ({placeholders})",
                unique_ids,
            )
        ]
        if not existing:
            return []
        existing_ph = ",".join("?" for _ in existing)
        children = [
            r[0]
            for r in self.db.execute(
                f"SELECT trajectory_id FROM trajectories "
                f"WHERE json_extract(metadata_json, '$.parent_trajectory_id') IN ({existing_ph})",
                existing,
            )
        ]
        return list(dict.fromkeys([*existing, *children]))

    def set_trajectories_group(
        self,
        trajectory_ids: Sequence[str],
        group_name: str | None,
        *,
        include_children: bool = True,
    ) -> list[str]:
        normalized = normalize_group_name(group_name)
        unique_ids = list(dict.fromkeys(tid for tid in trajectory_ids if tid))
        if not unique_ids:
            return []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if include_children:
                targets = self._expand_with_children(unique_ids)
            else:
                placeholders = ",".join("?" for _ in unique_ids)
                targets = [
                    r[0]
                    for r in self.db.execute(
                        f"SELECT trajectory_id FROM trajectories WHERE trajectory_id IN ({placeholders})",
                        unique_ids,
                    )
                ]
            if not targets:
                return []
            target_ph = ",".join("?" for _ in targets)
            self.db.execute(
                f"UPDATE trajectories SET group_name=? WHERE trajectory_id IN ({target_ph})",
                (normalized, *targets),
            )
        return targets

    def rename_group(self, old_name: str, new_name: str) -> int:
        old = normalize_group_name(old_name)
        new = normalize_group_name(new_name)
        if old is None or new is None:
            raise ValueError("Group names must be non-empty")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT COUNT(*) FROM trajectories WHERE group_name=?", (old,)
            ).fetchone()[0]
            if existing == 0:
                raise KeyError(old)
            if old == new:
                return int(existing)
            collision = self.db.execute(
                "SELECT 1 FROM trajectories WHERE group_name=? LIMIT 1", (new,)
            ).fetchone()
            if collision is not None:
                raise GroupExistsError(f"Group already exists: {new}")
            self.db.execute(
                "UPDATE trajectories SET group_name=? WHERE group_name=?", (new, old)
            )
        return int(existing)

    def delete_group(self, group_name: str) -> list[str]:
        target = normalize_group_name(group_name)
        if target is None:
            raise ValueError("Group name must be non-empty")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            ids = [
                r[0]
                for r in self.db.execute(
                    "SELECT trajectory_id FROM trajectories WHERE group_name=?", (target,)
                )
            ]
            if not ids:
                raise KeyError(target)
            expanded = self._expand_with_children(ids)
            return self._delete_trajectories_unlocked(expanded)

    def list_groups(self, *, include_subagents: bool = False) -> dict[str, Any]:
        rows = self.db.execute(
            """SELECT
                group_name,
                outcome,
                COALESCE(started_at, created_at) AS ts,
                json_extract(metadata_json, '$.parent_trajectory_id') AS parent_id
            FROM trajectories"""
        ).fetchall()

        def empty_bucket(name: str | None) -> dict[str, Any]:
            return {
                "group_name": name,
                "total": 0,
                "passed": 0,
                "failed": 0,
                "timeout": 0,
                "error": 0,
                "unscored": 0,
                "subagent_count": 0,
                "latest_started_at": None,
            }

        groups: dict[str, dict[str, Any]] = {}
        ungrouped = empty_bucket(None)
        outcome_keys = {
            "PASS": "passed",
            "FAIL": "failed",
            "TIMEOUT": "timeout",
            "ERROR": "error",
            "UNSCORED": "unscored",
        }
        for group_name, outcome, ts, parent_id in rows:
            is_child = parent_id is not None
            bucket = ungrouped if group_name is None else groups.setdefault(
                group_name, empty_bucket(group_name)
            )
            if is_child:
                bucket["subagent_count"] += 1
                if not include_subagents:
                    continue
            bucket["total"] += 1
            if outcome in outcome_keys:
                bucket[outcome_keys[outcome]] += 1
            if ts is not None and (
                bucket["latest_started_at"] is None or ts > bucket["latest_started_at"]
            ):
                bucket["latest_started_at"] = ts

        ordered = sorted(
            groups.values(),
            key=lambda g: (g["latest_started_at"] or "", g["group_name"] or ""),
            reverse=True,
        )
        total_all = ungrouped["total"] + sum(g["total"] for g in ordered)
        return {
            "groups": ordered,
            "ungrouped": ungrouped,
            "total_all": total_all,
        }

    def get_trajectory(self, trajectory_id: str) -> dict | None:
        return self._one("SELECT * FROM trajectories WHERE trajectory_id=?", (trajectory_id,))

    def get_trajectory_spans(
        self, trajectory_id: str, *, turn_idx: int | None = None
    ) -> list[dict]:
        args: tuple[Any, ...] = (trajectory_id,)
        where = "trajectory_id=?"
        if turn_idx is not None:
            args += (turn_idx,)
            where += " AND turn_idx=?"
        return self._rows(f"SELECT * FROM spans WHERE {where} ORDER BY turn_idx,seq_idx", args)

    def get_span(self, uri: str) -> dict | None:
        return self._one("SELECT * FROM spans WHERE uri=?", (uri,))

    def search_fts(
        self, query: str, *, trajectory_id: str | None = None, limit: int = 50
    ) -> list[dict]:
        if trajectory_id is not None:
            return self._rows(
                "SELECT uri,trajectory_id,span_type,tool_name,error_text FROM spans_fts "
                "WHERE spans_fts MATCH ? AND trajectory_id=? ORDER BY rank LIMIT ?",
                (query, trajectory_id, limit),
            )
        return self._rows(
            "SELECT uri,trajectory_id,span_type,tool_name,error_text FROM spans_fts "
            "WHERE spans_fts MATCH ? ORDER BY rank LIMIT ?",
            (query, limit),
        )

    def add_grade(self, grade: GradeRecord) -> str:
        with self.db:
            self._write_grade(grade)
        return grade.grade_id

    def _list_by_trajectory(self, table: str, trajectory_id: str | None, order: str) -> list[dict]:
        if trajectory_id is None:
            return self._rows(f"SELECT * FROM {table} ORDER BY {order}")
        return self._rows(
            f"SELECT * FROM {table} WHERE trajectory_id=? ORDER BY {order}", (trajectory_id,)
        )

    def list_grades(self, trajectory_id: str | None = None) -> list[dict]:
        return self._list_by_trajectory("grades", trajectory_id, "grade_id")

    def list_diagnostics(self, trajectory_id: str | None = None) -> list[dict]:
        return self._list_by_trajectory("ingest_diagnostics", trajectory_id, "id")

    def add_annotation(
        self,
        trajectory_id: str,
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
            if anchor.trajectory_id != trajectory_id or (
                turn_idx is not None and turn_idx != anchor.turn_idx
            ):
                raise ValueError("Annotation and span must belong to the same trajectory and turn")
            turn_idx = anchor.turn_idx
        with self.db:
            self.db.execute(
                "INSERT INTO annotations(annotation_id,trajectory_id,span_uri,turn_idx,"
                "field_path,snippet,tags_json,note,author,status) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    annotation_id,
                    trajectory_id,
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

    def list_annotations(self, trajectory_id: str | None = None) -> list[dict]:
        return self._list_by_trajectory("annotations", trajectory_id, "annotation_id")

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
                "INSERT INTO judge_calibrations(calibration_id,grade_id,trajectory_id,dimension_name,"
                "original_score,calibrated_score,original_passed,calibrated_passed,rationale,reviewer,"
                "evidence_span_uris_json) SELECT ?,grade_id,trajectory_id,?,?,?,?,?,?,?,? FROM grades WHERE grade_id=?",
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

    def list_calibrations(self, trajectory_id: str | None = None) -> list[dict]:
        return self._list_by_trajectory("judge_calibrations", trajectory_id, "calibration_id")
