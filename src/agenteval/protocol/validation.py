"""Bounded JSONL framing and recoverable per-record diagnostics."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from .utp import UtpRecord, parse_utp_record

DEFAULT_MAX_RECORD_BYTES = 16 * 1024 * 1024
Code = Literal["RECORD_TOO_LARGE", "INVALID_UTF8", "MALFORMED_JSON", "SCHEMA_ERROR"]
_IDS = {
    k: re.compile(rb'"' + k.encode() + rb'"\s*:\s*"([A-Za-z0-9._-]+)"')
    for k in ("run_id", "trial_id")
}


@dataclass(frozen=True)
class StreamDiagnostic:
    source_path: str
    line_number: int
    severity: str
    code: Code
    message: str
    run_id: str | None = None
    trial_id: str | None = None


def _diagnostic(path: Path, number: int, line: bytearray, code: Code, message: str):
    ids = {k: m[1].decode() for k, pattern in _IDS.items() if (m := pattern.search(line))}
    return StreamDiagnostic(str(path), number, "error", code, message, **ids)


def _finite(number: str) -> float:
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    return value


def _decode(path: Path, number: int, line: bytearray) -> UtpRecord | StreamDiagnostic:
    try:
        raw = json.loads(line.decode("utf-8"), parse_constant=_finite, parse_float=_finite)
        if b"\\u" in line:
            # Escaped unpaired surrogates are accepted by json.loads but cannot be stored as UTF-8.
            json.dumps(raw, ensure_ascii=False).encode("utf-8")
    except UnicodeDecodeError:
        return _diagnostic(path, number, line, "INVALID_UTF8", "Record is not valid UTF-8")
    except json.JSONDecodeError as exc:
        return _diagnostic(path, number, line, "MALFORMED_JSON", f"{exc.msg} at column {exc.colno}")
    except (ValueError, RecursionError):
        return _diagnostic(path, number, line, "MALFORMED_JSON", "Invalid JSON record")
    try:
        return parse_utp_record(raw)
    except ValidationError as exc:
        # Pydantic's rendered error includes the original input (possibly a secret).
        first = exc.errors(include_url=False, include_input=False)[0]
        location = ".".join(str(part) for part in first["loc"])[:160] or "record"
        # Successfully decoded envelopes take precedence over nested metadata IDs.
        ids = {}
        if isinstance(raw, dict):
            for key in _IDS:
                value = raw.get(key)
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]+", value):
                    ids[key] = value
        return StreamDiagnostic(
            str(path),
            number,
            "error",
            "SCHEMA_ERROR",
            f"Invalid {location} ({first['type']})",
            **ids,
        )


def numbered_utp_jsonl(
    path: Path,
    *,
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
    chunk_size: int = 65536,
) -> Iterator[tuple[int, UtpRecord | StreamDiagnostic]]:
    if max_record_bytes < 1 or chunk_size < 1:
        raise ValueError("Record limit and chunk size must be positive")
    line = bytearray()
    number = 1
    diagnostic = None
    with path.open("rb") as source:
        while chunk := source.read(chunk_size):
            start = 0
            while start < len(chunk):
                newline = chunk.find(b"\n", start)
                end = len(chunk) if newline < 0 else newline
                if diagnostic is None:
                    take = min(end - start, max_record_bytes - len(line))
                    line.extend(memoryview(chunk)[start : start + take])
                    if take < end - start:
                        diagnostic = _diagnostic(
                            path,
                            number,
                            line,
                            "RECORD_TOO_LARGE",
                            f"Record exceeds {max_record_bytes} bytes",
                        )
                        line.clear()
                if newline < 0:
                    break
                if diagnostic is not None or line.strip():
                    yield number, diagnostic or _decode(path, number, line)
                number += 1
                line.clear()
                diagnostic = None
                start = newline + 1
        if diagnostic is not None or line.strip():
            yield number, diagnostic or _decode(path, number, line)


def iter_utp_jsonl(
    path: Path,
    *,
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
    chunk_size: int = 65536,
) -> Iterator[UtpRecord | StreamDiagnostic]:
    for _, item in numbered_utp_jsonl(
        path, max_record_bytes=max_record_bytes, chunk_size=chunk_size
    ):
        yield item
