"""Local HTTP interface for the single-layer AgentEval trajectory ledger."""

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

from agenteval._config import resolve_store_dir
from agenteval.analytics.attribution import (
    build_attribution_pack,
    export_badcases,
    format_attribution_text,
    search_trajectories,
    serialize_badcases,
)
from agenteval.importers import (
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_FILES,
    IngestFormat,
    build_redactor,
    ingest_source,
    is_supported_upload_file,
    resolve_staged_upload,
    sanitize_upload_path,
)
from agenteval.protocol.utp import Outcome, canonical_json, normalize_group_name, parse_eval_uri
from agenteval.storage import AgentEvalStore, GroupExistsError

from ._records import (
    annotation_rows,
    attribution_command,
    decode_row,
    facets,
    get_annotation,
    get_trajectory,
    grade_rows,
    matches,
    trajectory_items,
)
from ._spans import page_dict, span_detail, waterfall

Offset = Annotated[int, Field(ge=0)]
PageSize = Annotated[int, Query(ge=1, le=128_000)]


class TrajectoryFilters(BaseModel):
    outcome: str | None = None
    partial: bool | None = None
    group_name: str | None = None
    ungrouped: bool | None = None
    include_subagents: bool = True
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
    model: str | None = None
    q: str | None = None
    sort_by: Literal[
        "started_at",
        "trajectory_id",
        "outcome",
        "duration_ms",
        "total_tokens",
        "tool_error_count",
        "cache_hit_rate",
        "judge_score",
        "turn_count",
        "span_count",
    ] = "started_at"
    sort_dir: Literal["asc", "desc"] = "desc"
    offset: Offset = 0
    limit: Annotated[int, Field(ge=1, le=500)] = 50


class BatchDeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trajectory_ids: list[str] = Field(min_length=1)


class AssignGroupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trajectory_ids: list[str] = Field(min_length=1)
    group_name: str | None = None
    include_children: bool = True


class RenameGroupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    old_name: str = Field(min_length=1)
    new_name: str = Field(min_length=1)


class DeleteGroupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_name: str = Field(min_length=1)


class EditAnnotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: str = "open"
    author: str | None = None
    field_path: str | None = None
    snippet: str | None = None


class NewAnnotation(EditAnnotation):
    trajectory_id: str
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
    trajectory_ids: list[str] | None = None
    outcomes: list[Outcome] = Field(default_factory=lambda: [Outcome.FAIL, Outcome.TIMEOUT])
    tag: str | None = None
    max_turn_by_trajectory: dict[str, Offset] | None = None
    format: Literal["json", "jsonl", "yaml"] = "json"


class IngestPathBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1)
    format: IngestFormat = "auto"
    group_name: str | None = None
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
        if anchor.trajectory_id != grade["trajectory_id"] or anchor.span_id is None:
            raise ValueError("Calibration evidence must address a span in the graded trajectory")
        if store.get_span(uri) is None:
            raise KeyError(uri)
    cid = store.add_calibration(grade_id, **values)
    saved = store.db.execute(
        "SELECT * FROM judge_calibrations WHERE calibration_id=?", (cid,)
    ).fetchone()
    return decode_row(dict(saved))


def _sort_value(item, key):
    if key == "started_at":
        return item["started_at"] or item["created_at"]
    return item[key]


def create_ui_app(
    store_dir: Path | str | None = None, *, static_dir: Path | None = None
) -> FastAPI:
    resolved_store_dir = resolve_store_dir(store_dir)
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
        with AgentEvalStore(resolved_store_dir) as store:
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
        return {"status": "ok", "store_dir": str(resolved_store_dir)}

    @app.get("/api/trajectories")
    def trajectories(filters: Annotated[TrajectoryFilters, Query()]):
        with get_store() as store:
            all_items = trajectory_items(store)
            if filters.group_name is not None:
                filters = filters.model_copy(
                    update={"group_name": normalize_group_name(filters.group_name)}
                )
            outcomes = (
                {Outcome(o.strip()).value for o in filters.outcome.split(",")}
                if filters.outcome is not None
                else None
            )
            needle = filters.q.strip().lower() if filters.q and filters.q.strip() else None
            hits = None
            if needle is not None:
                hits = {
                    h.trajectory_id
                    for h in search_trajectories(
                        store,
                        filters.q,
                        limit=max(100, sum(t["span_count"] for t in all_items)),
                    )
                }
            items = [t for t in all_items if matches(t, filters, outcomes, hits, needle)]
            key = filters.sort_by
            observed = sorted(
                (t for t in items if _sort_value(t, key) is not None),
                key=lambda t: _sort_value(t, key),
                reverse=filters.sort_dir == "desc",
            )
            ordered = observed + [t for t in items if _sort_value(t, key) is None]
            visible_all = (
                len(all_items)
                if filters.include_subagents
                else sum(1 for t in all_items if t.get("parent_trajectory_id") is None)
            )
            return dict(
                total=len(items),
                total_all=visible_all,
                offset=filters.offset,
                limit=filters.limit,
                items=ordered[filters.offset : filters.offset + filters.limit],
                facets=facets(store, include_subagents=filters.include_subagents),
            )

    @app.get("/api/groups")
    def groups_route(include_subagents: bool = False):
        with get_store() as store:
            return store.list_groups(include_subagents=include_subagents)

    @app.post("/api/trajectories/group")
    def assign_group_route(body: AssignGroupBody):
        try:
            normalized = normalize_group_name(body.group_name)
            with AgentEvalStore(resolved_store_dir) as store:
                updated = store.set_trajectories_group(
                    body.trajectory_ids,
                    normalized,
                    include_children=body.include_children,
                )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not updated:
            raise HTTPException(404, f"No matching record: {body.trajectory_ids[0]}")
        return dict(updated=updated, count=len(updated), group_name=normalized)

    @app.post("/api/groups/rename")
    def rename_group_route(body: RenameGroupBody):
        try:
            old_name = normalize_group_name(body.old_name)
            new_name = normalize_group_name(body.new_name)
            with AgentEvalStore(resolved_store_dir) as store:
                updated = store.rename_group(body.old_name, body.new_name)
        except KeyError as exc:
            raise HTTPException(404, f"No matching group: {exc.args[0]}") from exc
        except GroupExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return dict(old_name=old_name, new_name=new_name, updated=updated)

    @app.post("/api/groups/delete")
    def delete_group_route(body: DeleteGroupBody):
        try:
            target = normalize_group_name(body.group_name)
            with AgentEvalStore(resolved_store_dir) as store:
                deleted = store.delete_group(body.group_name)
        except KeyError as exc:
            raise HTTPException(404, f"No matching group: {exc.args[0]}") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return dict(group_name=target, deleted=deleted, count=len(deleted))

    @app.delete("/api/trajectories/{trajectory_id}")
    def delete_trajectory(trajectory_id: str):
        with AgentEvalStore(resolved_store_dir) as store:
            if not store.delete_trajectory(trajectory_id):
                raise HTTPException(404, f"No matching record: {trajectory_id}")
            return dict(deleted=trajectory_id)

    @app.post("/api/trajectories/batch-delete")
    def batch_delete_trajectories(body: BatchDeleteBody):
        with AgentEvalStore(resolved_store_dir) as store:
            deleted = store.delete_trajectories(body.trajectory_ids)
            return dict(deleted=deleted, count=len(deleted))

    @app.get("/api/trajectories/{trajectory_id}/waterfall")
    def trajectory_waterfall(trajectory_id: str):
        with get_store() as store:
            return waterfall(store, get_trajectory(store, trajectory_id))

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

    @app.get("/api/trajectories/{trajectory_id}/grades")
    def grades(trajectory_id: str):
        with get_store() as store:
            get_trajectory(store, trajectory_id)
            return dict(grades=grade_rows(store, trajectory_id))

    @app.post("/api/grades/{grade_id}/calibrate", status_code=201)
    def calibrate(grade_id: str, body: Calibration):
        with get_store(write=True) as store:
            return _create_calibration(store, grade_id, body)

    @app.get("/api/calibrations")
    def calibrations(
        trajectory_id: str | None = None, format: Literal["json", "jsonl"] = "json"
    ):
        with get_store() as store:
            records = [decode_row(r) for r in store.list_calibrations(trajectory_id)]
            if format == "jsonl":
                return Response(
                    "".join(canonical_json(r) + "\n" for r in records),
                    media_type="application/x-ndjson",
                    headers={"Content-Disposition": 'attachment; filename="calibrations.jsonl"'},
                )
            return dict(calibrations=records)

    @app.get("/api/annotations")
    def list_notes(
        trajectory_id: str | None = None,
        span_uri: str | None = None,
        tag: str | None = None,
    ):
        with get_store() as store:
            return dict(
                annotations=annotation_rows(
                    store, trajectory_id=trajectory_id, span_uri=span_uri, tag=tag
                )
            )

    @app.post("/api/annotations", status_code=201)
    def add_note(body: NewAnnotation):
        with get_store(write=True) as store:
            get_trajectory(store, body.trajectory_id)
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
        trajectory_id: str | None = None,
        max_chars: PageSize = 16000,
    ):
        with get_store() as store:
            pack = build_attribution_pack(
                store,
                annotation_id=annotation_id,
                tag=tag,
                trajectory_id=trajectory_id,
                max_chars=max_chars,
            )
            return dict(
                cli_command=attribution_command(annotation_id, tag, trajectory_id),
                text=format_attribution_text(pack),
                items=pack.items,
                max_chars=pack.max_chars,
            )

    @app.post("/api/badcases/export")
    def badcases(body: Badcases):
        with get_store() as store:
            data = export_badcases(store, **body.model_dump(exclude={"format"}))
            prefix = (
                body.trajectory_ids[0]
                if body.trajectory_ids and len(body.trajectory_ids) == 1
                else "trajectories"
            )
            return dict(
                count=len(data["cases"]),
                format=body.format,
                filename=f"{prefix}-badcases.{body.format}",
                content=serialize_badcases(data, body.format),
                cases=data["cases"],
            )

    @app.post("/api/ingest/path")
    def ingest_path_route(body: IngestPathBody):
        raw_path = body.path.strip()
        if not raw_path:
            raise HTTPException(400, "Path is required")
        try:
            redactor = build_redactor(
                body.redact_patterns, use_default_redaction=body.use_default_redaction
            )
            target = Path(raw_path).expanduser()
            with AgentEvalStore(resolved_store_dir) as store:
                summary = ingest_source(
                    store,
                    target,
                    source_format=body.format,
                    redactor=redactor,
                    group_name=body.group_name,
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
        group_name: Annotated[str | None, Form()] = None,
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
                    with AgentEvalStore(resolved_store_dir) as store:
                        summary = ingest_source(
                            store,
                            target,
                            source_format=format,
                            redactor=redactor,
                            source_root=staging_root,
                            source_prefix="upload",
                            source_label=source_label,
                            skipped_files=skipped_files,
                            group_name=group_name,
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
