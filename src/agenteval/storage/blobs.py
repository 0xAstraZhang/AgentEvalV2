"""Content-addressed, atomically published zlib files."""

from __future__ import annotations

import codecs
import difflib
import hashlib
import os
import re
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agenteval.protocol.utp import canonical_json


@dataclass(frozen=True)
class BlobMeta:
    sha256: str
    content_type: str
    byte_size: int
    compressed_size: int
    preview_text: str

    @property
    def ref(self) -> str:
        return f"sha256:{self.sha256}"


@dataclass(frozen=True)
class BlobSlice:
    text: str
    offset: int
    limit: int
    total_chars: int
    truncated: bool


@dataclass(frozen=True)
class PromptDiffResult:
    changed: bool
    diff: str


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, ref_or_sha: str) -> Path:
        sha = ref_or_sha.removeprefix("sha256:")
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("Invalid SHA-256 blob reference")
        return self.root / sha[:2] / f"{sha}.zlib"

    def put_text(self, text: str, content_type: str = "text/plain") -> BlobMeta:
        data = text.encode("utf-8")
        sha = hashlib.sha256(data).hexdigest()
        target = self._path(sha)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                try:
                    tmp.write(zlib.compress(data))
                    tmp.close()
                    os.replace(tmp.name, target)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        return BlobMeta(sha, content_type, len(data), target.stat().st_size, text[:512])

    def put_json(self, obj: Any) -> BlobMeta:
        return self.put_text(canonical_json(obj), "application/json")

    def exists(self, ref_or_sha: str) -> bool:
        return self._path(ref_or_sha).is_file()

    def get_bytes(self, ref_or_sha: str) -> bytes:
        return zlib.decompress(self._path(ref_or_sha).read_bytes())

    def get_text(self, ref_or_sha: str) -> str:
        return self.get_bytes(ref_or_sha).decode("utf-8")

    def get_slice(self, ref_or_sha: str, offset: int = 0, limit: int = 4000) -> BlobSlice:
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        decoder = codecs.getincrementaldecoder("utf-8")()
        stream = zlib.decompressobj()
        parts = []
        total = 0
        with self._path(ref_or_sha).open("rb") as source:
            while chunk := source.read(65536):
                while chunk:
                    chars = decoder.decode(stream.decompress(chunk, 65536))
                    start = max(0, offset - total)
                    end = min(len(chars), offset + limit - total)
                    if start < end:
                        parts.append(chars[start:end])
                    total += len(chars)
                    chunk = stream.unconsumed_tail
            if not stream.eof:
                raise zlib.error("Truncated blob")
            decoder.decode(b"", final=True)
        return BlobSlice("".join(parts), offset, limit, total, offset + limit < total)

    def diff_text(
        self,
        prev_ref: str | None,
        curr_ref: str | None,
        *,
        from_label: str = "prev",
        to_label: str = "curr",
    ) -> PromptDiffResult:
        prev = self.get_text(prev_ref) if prev_ref else ""
        curr = self.get_text(curr_ref) if curr_ref else ""
        lines = difflib.unified_diff(
            prev.splitlines(keepends=True),
            curr.splitlines(keepends=True),
            fromfile=from_label,
            tofile=to_label,
        )
        diff = "".join(
            s if s.endswith("\n") else s + "\n\\ No newline at end of file\n" for s in lines
        )
        return PromptDiffResult(prev != curr, diff)
