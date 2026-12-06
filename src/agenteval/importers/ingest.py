"""Shared trace ingestion orchestration for the CLI and Web Workbench."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Literal

from pydantic import ValidationError

from agenteval.protocol import RunMetaRecord
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.protocol.validation import DEFAULT_MAX_RECORD_BYTES
from agenteval.storage import AgentEvalStore, IngestDiagnosticSummary, IngestReport

from .virgo import (
    is_virgo_path,
    is_virgo_session_file,
    read_virgo_session_id,
    sanitize_trace_id,
    write_virgo_as_utp_dir,
)

IngestFormat = Literal["auto", "utp", "virgo"]

MAX_UPLOAD_FILES = 2000
MAX_UPLOAD_BYTES = 256 * 1024 * 1024


@dataclass
class IngestSummary:
    report: IngestReport
    detected_format: Literal["utp", "virgo"]
    run_ids: list[str]
    trials: list[dict[str, str]]
    diagnostic_samples: list[IngestDiagnosticSummary]
    skipped_files: int = 0

    def to_api_dict(self) -> dict[str, Any]:
        return {
            **asdict(self.report),
            "detected_format": self.detected_format,
            "run_ids": self.run_ids,
            "imported_trials": self.trials,
            "diagnostic_samples": [asdict(item) for item in self.diagnostic_samples],
            "skipped_files": self.skipped_files,
        }


def normalize_run_id(run_id: str | None, *, allow_blank: bool = False) -> str | None:
    """Validate optional run_id against the UTP TraceId pattern."""
    if run_id is None:
        return None
    cleaned = run_id.strip()
    if not cleaned:
        if allow_blank:
            return None
        raise ValueError("Invalid run_id: use only letters, digits, '.', '_', or '-'")
    try:
        RunMetaRecord(run_id=cleaned)
    except ValidationError as exc:
        raise ValueError(
            "Invalid run_id: use only letters, digits, '.', '_', or '-'"
        ) from exc
    return cleaned


def build_redactor(
    redact_patterns: Sequence[str] = (),
    *,
    use_default_redaction: bool = True,
) -> Redactor:
    """Create a Redactor matching CLI default and custom redaction semantics."""
    patterns = [p for p in redact_patterns if p]
    config = RedactionConfig(
        enabled=bool(patterns) or use_default_redaction,
        custom_patterns=patterns,
        use_default_patterns=use_default_redaction,
    )
    if not use_default_redaction:
        config.header_names = ()
    return Redactor(config)


def ingest_source(
    store: AgentEvalStore,
    path: Path,
    *,
    source_format: IngestFormat = "auto",
    run_id: str | None = None,
    redactor: Redactor | None = None,
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
    source_root: Path | None = None,
    source_prefix: str | None = None,
    source_label: str | None = None,
    skipped_files: int = 0,
) -> IngestSummary:
    """Ingest a UTP JSONL or Virgo session file/directory into `store`."""
    resolved_run_id = normalize_run_id(run_id)
    if not path.exists():
        raise ValueError(f"Path does not exist: {path}")
    active_redactor = redactor or Redactor()
    use_virgo = source_format == "virgo" or (source_format == "auto" and is_virgo_path(path))
    if use_virgo:
        with TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            resolved_run, _ = write_virgo_as_utp_dir(
                path,
                tmp_path,
                run_id=resolved_run_id,
                source_label=source_label,
            )
            result = store.ingest_path_detailed(
                tmp_path,
                redactor=active_redactor,
                max_record_bytes=max_record_bytes,
                run_id_override=resolved_run_id,
                source_root=tmp_path,
                source_prefix=f"virgo:{resolved_run}",
            )
        detected: Literal["utp", "virgo"] = "virgo"
    else:
        result = store.ingest_path_detailed(
            path,
            redactor=active_redactor,
            max_record_bytes=max_record_bytes,
            run_id_override=resolved_run_id,
            source_root=source_root,
            source_prefix=source_prefix,
        )
        detected = "utp"
    return IngestSummary(
        report=result.report,
        detected_format=detected,
        run_ids=result.run_ids,
        trials=[{"run_id": r, "trial_id": t} for r, t in result.trials],
        diagnostic_samples=result.diagnostic_samples,
        skipped_files=skipped_files,
    )


def sanitize_upload_path(raw: str) -> PurePosixPath:
    """Validate and normalize a client-supplied relative upload path."""
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ValueError("Invalid uploaded file path")
    normalized = raw.replace("\\", "/").strip()
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise ValueError(f"Absolute upload paths are not allowed: {raw}")
    parts: list[str] = []
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"Parent traversal is not allowed in upload path: {raw}")
        parts.append(part)
    if not parts:
        raise ValueError("Invalid uploaded file path")
    return PurePosixPath(*parts)


def is_supported_upload_file(rel: PurePosixPath) -> bool:
    """Return True for trace files and Virgo auxiliary files accepted on upload."""
    if rel.suffix == ".jsonl":
        return True
    if rel.name == ".workspace.json":
        return True
    if rel.suffix == ".body" and "responses" in rel.parts[:-1]:
        return True
    return False


def _unique_segment(base: str, used: set[str]) -> str:
    candidate = sanitize_trace_id(base, "session")
    if candidate not in used:
        used.add(candidate)
        return candidate
    idx = 2
    while f"{candidate}-{idx}" in used:
        idx += 1
    unique = f"{candidate}-{idx}"
    used.add(unique)
    return unique


def resolve_staged_upload(
    staging_root: Path,
    staged_paths: Sequence[PurePosixPath],
    *,
    source_format: IngestFormat,
    normalized_root: Path | None = None,
) -> tuple[Path, str]:
    """Choose the ingest target path and clean source label inside `staging_root`."""
    jsonl_files = sorted(p for p in staging_root.rglob("*.jsonl") if p.is_file())
    if not jsonl_files:
        raise ValueError("No .jsonl trace files found in upload")

    norm_base = normalized_root if normalized_root is not None else staging_root.parent / "virgo"
    top_segments = {rel.parts[0] for rel in staged_paths}
    if len(top_segments) == 1 and all(len(rel.parts) > 1 for rel in staged_paths):
        top_dir = next(iter(top_segments))
        return staging_root / top_dir, f"upload:{top_dir}"

    if len(jsonl_files) == 1 and jsonl_files[0].parent == staging_root:
        single = jsonl_files[0]
        if source_format == "virgo" or (source_format == "auto" and is_virgo_session_file(single)):
            if is_virgo_session_file(single):
                session_id = read_virgo_session_id(single)
                raw_name = (
                    session_id
                    if single.name == "session.jsonl" and session_id
                    else single.stem
                )
                logical_dir = sanitize_trace_id(raw_name, "virgo-session")
                dest_dir = norm_base / logical_dir
                dest_dir.mkdir(parents=True, exist_ok=True)
                moved = dest_dir / "session.jsonl"
                single.rename(moved)
                return moved, f"upload:{single.name}"
        return single, f"upload:{single.name}"

    if (
        source_format in ("auto", "virgo")
        and all(f.parent == staging_root for f in jsonl_files)
        and all(is_virgo_session_file(f) for f in jsonl_files)
    ):
        bundle_dir = norm_base / "virgo-upload"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        used: set[str] = set()
        for src in jsonl_files:
            session_id = read_virgo_session_id(src)
            raw_name = session_id if src.name == "session.jsonl" and session_id else src.stem
            sub = bundle_dir / _unique_segment(raw_name, used)
            sub.mkdir(parents=True, exist_ok=True)
            src.rename(sub / "session.jsonl")
        return bundle_dir, "upload:virgo-upload"

    return staging_root, "upload"
