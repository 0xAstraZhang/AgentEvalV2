"""Local HTTP interface for the AgentEval ledger and analytics."""

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from agenteval.analytics.attribution import (
    build_attribution_pack,
    export_badcases,
    format_attribution_text,
    search_run,
    serialize_badcases,
)
from agenteval.analytics.stats import diff_runs, require_run, summarize_run
from agenteval.importers import (
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_FILES,
    IngestFormat,
    build_redactor,
    ingest_source,
    is_supported_upload_file,
    normalize_run_id,
    resolve_staged_upload,
    sanitize_upload_path,
)
from agenteval.protocol.utp import Outcome, canonical_json, parse_eval_uri
from agenteval.storage import AgentEvalStore

from ._records import (
    annotation_rows,
    attribution_command,
    decode_row,
    facets,
    get_annotation,
    get_trial,
    grade_rows,
    matches,
    task_rows,
    trial_items,
)
from ._spans import aligned_task, page_dict, span_detail, waterfall

Offset = Annotated[int, Field(ge=0)]
PageSize = Annotated[int, Query(ge=1, le=128_000)]


class TrialFilters(BaseModel):
    outcome: str | None = None
    partial: bool | None = None
    rubric_dim: str | None = None
    min_score: FiniteFloat | None = None
    max_score: FiniteFloat | None = None
    tool_error_sig: str | None = None
    min_duration_ms: FiniteFloat | None = None
    max_duration_ms: FiniteFloat | None = None
    min_cache_hit_rate: FiniteFloat | None = None
    max_cache_hit_rate: FiniteFloat | None = None
    annotated: bool | None = None
    tag: str | None = None
    q: str | None = None
    sort_by: Literal[
        "trial_id",
        "outcome",
        "duration_ms",
        "total_tokens",
        "tool_error_count",
        "cache_hit_rate",
        "judge_score",
    ] = "trial_id"
    sort_dir: Literal["asc", "desc"] = "asc"
    offset: Offset = 0
    limit: Annotated[int, Field(ge=1, le=500)] = 50


class EditAnnotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: str = "open"
    author: str | None = None
    field_path: str | None = None
    snippet: str | None = None


class NewAnnotation(EditAnnotation):
    run_id: str
    trial_id: str
    span_uri: str | None = None
    turn_idx: Offset | None = None


class Calibration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dimension_name: str | None = None
    original_score: FiniteFloat | None = None
    original_passed: bool | None = None
    calibrated_score: FiniteFloat | None = None
    calibrated_passed: bool | None = None
    rationale: str | None = None
    reviewer: str | None = None
    evidence_span_uris: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_correction(self):
        if self.calibrated_score is None and self.calibrated_passed is None:
            raise ValueError("Supply a calibrated score or verdict")
        return self


class Badcases(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    trial_ids: list[str] | None = None
    outcomes: list[Outcome] = Field(default_factory=lambda: [Outcome.FAIL, Outcome.TIMEOUT])
    tag: str | None = None
    max_turn_by_trial: dict[str, Offset] | None = None
    format: Literal["json", "jsonl", "yaml"] = "json"


class IngestPathBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1)
    format: IngestFormat = "auto"
    run_id: str | None = None
    redact_patterns: list[str] = Field(default_factory=list)
    use_default_redaction: bool = True


def _create_calibration(store, grade_id, body):
    row = store.db.execute("SELECT * FROM grades WHERE grade_id=?", (grade_id,)).fetchone()
    if row is None:
        raise KeyError(grade_id)
    grade = decode_row(dict(row))
    original = grade
    if body.dimension_name is not None:
        original = next((d for d in grade["dimensions"] if d["name"] == body.dimension_name), None)
        if original is None:
            raise ValueError("Unknown grade dimension")
        maximum = original["max_score"]
        if (
            maximum is not None
            and body.calibrated_score is not None
            and body.calibrated_score > maximum
        ):
            raise ValueError("Calibrated score exceeds the dimension maximum")
    values = body.model_dump()
    for key in ("score", "passed"):
        field = "original_" + key
        if field in body.model_fields_set and values[field] != original[key]:
            raise HTTPException(409, "Original grade value differs from the ledger")
        values[field] = original[key]
    if "evidence_span_uris" not in body.model_fields_set:
        values["evidence_span_uris"] = original["evidence_span_uris"] or grade["evidence_span_uris"]
    for uri in body.evidence_span_uris:
        anchor = parse_eval_uri(uri)
        if (anchor.run_id, anchor.trial_id) != (
            grade["run_id"],
            grade["trial_id"],
        ) or anchor.span_id is None:
            raise ValueError("Calibration evidence must address a span in the graded trial")
        if store.get_span(uri) is None:
            raise KeyError(uri)
    cid = store.add_calibration(grade_id, **values)
    saved = store.db.execute(
        "SELECT * FROM judge_calibrations WHERE calibration_id=?", (cid,)
    ).fetchone()
    return decode_row(dict(saved))


def create_ui_app(
    store_dir: Path = Path(".agenteval"), *, static_dir: Path | None = None
) -> FastAPI:
    app = FastAPI(title="AgentEval Workbench", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
    )

    @contextmanager
    def get_store(*, write=False):
        # FastAPI may dispatch a sync yield dependency, route and cleanup to different
        # workers. Enter this context *inside* the sync route to retain SQLite affinity.
        with AgentEvalStore(store_dir) as store:
            try:
                with store.db:
                    store.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield store
            except KeyError as exc:
                raise HTTPException(404, f"No matching record: {exc.args[0]}") from exc
            except FileNotFoundError as exc:
                raise HTTPException(404, "Blob not found") from exc
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

    @app.get("/api/health")
    def health():
        return {"status": "ok", "store_dir": str(store_dir)}

    @app.get("/api/runs")
    def runs():
        with get_store() as store:
            notes = dict(
                store.db.execute("SELECT run_id,count(*) FROM annotations GROUP BY run_id")
            )
            calibrations = dict(
                store.db.execute("SELECT run_id,count(*) FROM judge_calibrations GROUP BY run_id")
            )
            return {
                "runs": [
                    dict(
                        **decode_row(row),
                        summary=summarize_run(store, row["run_id"]),
                        annotation_count=notes.get(row["run_id"], 0),
                        calibration_count=calibrations.get(row["run_id"], 0),
                    )
                    for row in store.list_runs()
                ]
            }

    @app.get("/api/runs/{run_id}/summary")
    def summary(run_id: str):
        with get_store() as store:
            result = summarize_run(store, run_id)
            return dict(
                run=decode_row(store.get_run(run_id)), summary=result, facets=facets(store, run_id)
            )

    @app.get("/api/runs/{run_id}/trials")
    def trials(run_id: str, filters: Annotated[TrialFilters, Query()]):
        with get_store() as store:
            require_run(store, run_id)
            items = trial_items(store, run_id)
            outcomes = (
                {Outcome(o.strip()).value for o in filters.outcome.split(",")}
                if filters.outcome is not None
                else None
            )
            hits = None
            if filters.q is not None:
                hits = {
                    h.trial_id
                    for h in search_run(
                        store, run_id, filters.q, limit=sum(t["span_count"] for t in items)
                    )
                }
            items = [t for t in items if matches(t, filters, outcomes, hits)]
            key = filters.sort_by
            # Stable ties use the incoming trial_id order. Missing values always sort last.
            observed = sorted(
                (t for t in items if t[key] is not None),
                key=lambda t: t[key],
                reverse=filters.sort_dir == "desc",
            )
            ordered = observed + [t for t in items if t[key] is None]
            return dict(
                run_id=run_id,
                total=len(items),
                offset=filters.offset,
                limit=filters.limit,
                items=ordered[filters.offset : filters.offset + filters.limit],
            )

    @app.get("/api/diff")
    def diff(base: str, cand: str, resamples: Annotated[int, Query(ge=1)] = 2000, seed: int = 42):
        with get_store() as store:
            result = diff_runs(store, base, cand, n_resamples=resamples, seed=seed)
            return dict(diff=result, task_rows=task_rows(store, result))

    @app.get("/api/diff/{base_run_id}/{cand_run_id}/task/{task_id:path}")
    def task_diff(base_run_id: str, cand_run_id: str, task_id: str):
        with get_store() as store:
            require_run(store, base_run_id)
            require_run(store, cand_run_id)
            return aligned_task(store, base_run_id, cand_run_id, task_id)

    @app.get("/api/runs/{run_id}/trials/{trial_id}/waterfall")
    def trial_waterfall(run_id: str, trial_id: str):
        with get_store() as store:
            return waterfall(store, get_trial(store, run_id, trial_id))

    @app.get("/api/spans/detail")
    def detail(uri: str, offset: Offset = 0, limit: PageSize = 16000):
        with get_store() as store:
            if parse_eval_uri(uri).span_id is None:
                raise ValueError("Expected a span URI")
            row = store.get_span(uri)
            if row is None:
                raise KeyError(uri)
            return span_detail(store, row, offset, limit)

    @app.get("/api/spans/blob")
    def blob(ref: str, offset: Offset = 0, limit: PageSize = 16000):
        with get_store() as store:
            page = store.blobs.get_slice(ref, offset=offset, limit=limit)
            return page_dict(page, ref, offset, limit)

    @app.get("/api/runs/{run_id}/trials/{trial_id}/grades")
    def grades(run_id: str, trial_id: str):
        with get_store() as store:
            get_trial(store, run_id, trial_id)
            return dict(grades=grade_rows(store, run_id, trial_id))

    @app.post("/api/grades/{grade_id}/calibrate", status_code=201)
    def calibrate(grade_id: str, body: Calibration):
        with get_store(write=True) as store:
            return _create_calibration(store, grade_id, body)

    @app.get("/api/calibrations")
    def calibrations(run_id: str | None = None, format: Literal["json", "jsonl"] = "json"):
        with get_store() as store:
            rows = (
                store.list_calibrations(run_id)
                if run_id is not None
                else (
                    dict(r)
                    for r in store.db.execute(
                        "SELECT * FROM judge_calibrations ORDER BY calibration_id"
                    )
                )
            )
            records = [decode_row(r) for r in rows]
            if format == "jsonl":
                return Response(
                    "".join(canonical_json(r) + "\n" for r in records),
                    media_type="application/x-ndjson",
                    headers={"Content-Disposition": 'attachment; filename="calibrations.jsonl"'},
                )
            return dict(calibrations=records)

    @app.get("/api/annotations")
    def list_notes(
        run_id: str | None = None,
        trial_id: str | None = None,
        span_uri: str | None = None,
        tag: str | None = None,
    ):
        with get_store() as store:
            return dict(
                annotations=annotation_rows(
                    store, run_id=run_id, trial_id=trial_id, span_uri=span_uri, tag=tag
                )
            )

    @app.post("/api/annotations", status_code=201)
    def add_note(body: NewAnnotation):
        with get_store(write=True) as store:
            get_trial(store, body.run_id, body.trial_id)
            if body.span_uri is not None:
                if parse_eval_uri(body.span_uri).span_id is None:
                    raise ValueError("Expected a span URI")
                if store.get_span(body.span_uri) is None:
                    raise KeyError(body.span_uri)
            aid = store.add_annotation(**body.model_dump())
            return get_annotation(store, aid)

    @app.patch("/api/annotations/{annotation_id}")
    def edit_note(annotation_id: str, body: EditAnnotation):
        with get_store(write=True) as store:
            if not store.update_annotation(annotation_id, **body.model_dump(exclude_unset=True)):
                raise KeyError(annotation_id)
            return get_annotation(store, annotation_id)

    @app.delete("/api/annotations/{annotation_id}")
    def delete_note(annotation_id: str):
        with get_store(write=True) as store:
            if not store.delete_annotation(annotation_id):
                raise KeyError(annotation_id)
            return dict(deleted=annotation_id)

    @app.get("/api/attribution-pack")
    def attribution(
        annotation_id: str | None = None,
        tag: str | None = None,
        run_id: str | None = None,
        max_chars: PageSize = 16000,
    ):
        with get_store() as store:
            pack = build_attribution_pack(
                store, annotation_id=annotation_id, tag=tag, run_id=run_id, max_chars=max_chars
            )
            return dict(
                cli_command=attribution_command(annotation_id, tag, run_id),
                text=format_attribution_text(pack),
                items=pack.items,
                max_chars=pack.max_chars,
            )

    @app.post("/api/badcases/export")
    def badcases(body: Badcases):
        with get_store() as store:
            data = export_badcases(store, **body.model_dump(exclude={"format"}))
            return dict(
                count=len(data["cases"]),
                format=body.format,
                filename=f"{body.run_id}-badcases.{body.format}",
                content=serialize_badcases(data, body.format),
                cases=data["cases"],
            )

    @app.post("/api/ingest/path")
    def ingest_path_route(body: IngestPathBody):
        raw_path = body.path.strip()
        if not raw_path:
            raise HTTPException(400, "Path is required")
        try:
            resolved_run_id = normalize_run_id(body.run_id, allow_blank=True)
            redactor = build_redactor(
                body.redact_patterns, use_default_redaction=body.use_default_redaction
            )
            target = Path(raw_path).expanduser()
            with AgentEvalStore(store_dir) as store:
                summary = ingest_source(
                    store,
                    target,
                    source_format=body.format,
                    run_id=resolved_run_id,
                    redactor=redactor,
                )
        except PermissionError as exc:
            raise HTTPException(403, f"Permission denied: {exc}") from exc
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, re.error, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if summary.report.files == 0:
            raise HTTPException(400, f"No .jsonl trace files found under {raw_path}")
        return summary.to_api_dict()

    @app.post("/api/ingest/upload")
    def ingest_upload_route(
        files: Annotated[list[UploadFile], File()],
        relative_paths: Annotated[list[str] | None, Form()] = None,
        format: Annotated[IngestFormat, Form()] = "auto",
        run_id: Annotated[str | None, Form()] = None,
        redact_patterns: Annotated[list[str] | None, Form()] = None,
        use_default_redaction: Annotated[bool, Form()] = True,
    ):
        try:
            if not files:
                raise HTTPException(400, "No files uploaded")
            if len(files) > MAX_UPLOAD_FILES:
                raise HTTPException(
                    413, f"Too many files uploaded (maximum {MAX_UPLOAD_FILES})"
                )
            if relative_paths is not None and len(relative_paths) != len(files):
                raise HTTPException(400, "relative_paths length must match files length")

            try:
                resolved_run_id = normalize_run_id(run_id, allow_blank=True)
                redactor = build_redactor(
                    redact_patterns or (), use_default_redaction=use_default_redaction
                )
            except (ValueError, re.error) as exc:
                raise HTTPException(400, str(exc)) from exc

            with TemporaryDirectory() as tmp_dir:
                tmp_root = Path(tmp_dir)
                staging_root = tmp_root / "files"
                staging_root.mkdir(parents=True, exist_ok=True)
                staging_resolved = staging_root.resolve()
                staged_paths: list[PurePosixPath] = []
                seen_paths: set[PurePosixPath] = set()
                skipped_files = 0
                total_bytes = 0

                for idx, upload in enumerate(files):
                    raw_rel = (
                        relative_paths[idx]
                        if relative_paths is not None
                        else (upload.filename or "")
                    )
                    try:
                        rel = sanitize_upload_path(raw_rel)
                    except ValueError as exc:
                        raise HTTPException(400, str(exc)) from exc
                    if not is_supported_upload_file(rel):
                        skipped_files += 1
                        continue
                    if rel in seen_paths:
                        raise HTTPException(400, f"Duplicate file path in upload: {rel.as_posix()}")
                    seen_paths.add(rel)

                    dest = (staging_root / Path(*rel.parts)).resolve()
                    if not dest.is_relative_to(staging_resolved):
                        raise HTTPException(400, f"Invalid upload path: {raw_rel}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with dest.open("wb") as out:
                        while chunk := upload.file.read(65536):
                            total_bytes += len(chunk)
                            if total_bytes > MAX_UPLOAD_BYTES:
                                raise HTTPException(
                                    413,
                                    f"Upload exceeds maximum size limit ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB)",
                                )
                            out.write(chunk)
                    staged_paths.append(rel)

                try:
                    target, source_label = resolve_staged_upload(
                        staging_root,
                        staged_paths,
                        source_format=format,
                        normalized_root=tmp_root / "virgo",
                    )
                    with AgentEvalStore(store_dir) as store:
                        summary = ingest_source(
                            store,
                            target,
                            source_format=format,
                            run_id=resolved_run_id,
                            redactor=redactor,
                            source_root=staging_root,
                            source_prefix="upload",
                            source_label=source_label,
                            skipped_files=skipped_files,
                        )
                except sqlite3.IntegrityError as exc:
                    raise HTTPException(409, str(exc)) from exc
                except (ValueError, re.error, OSError) as exc:
                    raise HTTPException(400, str(exc)) from exc
                return summary.to_api_dict()
        finally:
            for upload in files:
                try:
                    upload.file.close()
                except Exception:
                    pass

    root = (static_dir if static_dir is not None else Path(__file__).parent / "static").resolve()
    assets = root / "assets"
    if assets.is_dir() and assets.resolve().is_relative_to(root):
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str):
        if path == "api" or path.startswith("api/") or ".." in Path(path).parts or "\x00" in path:
            raise HTTPException(404)
        for candidate in (root / path, root / "index.html"):
            target = candidate.resolve()
            if not target.is_relative_to(root):
                raise HTTPException(404)
            if target.is_file():
                return FileResponse(target)
        return HTMLResponse(
            "<!doctype html><html lang='en'><title>AgentEval Workbench</title>"
            "<h1>AgentEval Workbench</h1><p>The API is active. "
            "Frontend assets have not yet been compiled.</p></html>"
        )

    return app
