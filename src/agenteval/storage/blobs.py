"""Content-addressed, atomically published zlib files."""

from __future__ import annotations

import codecs
import difflib
import hashlib
import os
import re
import tempfile
import zlib
from collections.abc import Iterator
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
    total_chars: int | None = None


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

    def iter_text(self, ref_or_sha: str) -> Iterator[str]:
        """Decode bounded UTF-8 chunks, including for highly compressible blobs."""
        decoder = codecs.getincrementaldecoder("utf-8")()
        stream = zlib.decompressobj()
        with self._path(ref_or_sha).open("rb") as source:
            while chunk := source.read(65536):
                while chunk:
                    yield decoder.decode(stream.decompress(chunk, 65536))
                    chunk = stream.unconsumed_tail
            if not stream.eof:
                raise zlib.error("Truncated blob")
            yield decoder.decode(b"", final=True)

    def get_slice(self, ref_or_sha: str, offset: int = 0, limit: int = 4000) -> BlobSlice:
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        parts = []
        total = 0
        for chars in self.iter_text(ref_or_sha):
            start = max(0, offset - total)
            end = min(len(chars), offset + limit - total)
            if start < end:
                parts.append(chars[start:end])
            total += len(chars)
        return BlobSlice("".join(parts), offset, limit, total, offset + limit < total)

    def diff_text(
        self,
        prev_ref: str | None,
        curr_ref: str | None,
        *,
        from_label: str = "prev",
        to_label: str = "curr",
        offset: int = 0,
        limit: int | None = None,
    ) -> PromptDiffResult:
        if limit is not None:
            if offset < 0 or limit < 0:
                raise ValueError("offset and limit must be non-negative")
            if curr_ref == prev_ref:
                return PromptDiffResult(False, "", 0)
            total = 0
            parts = []
            for chunk in _paged_diff(self, prev_ref, curr_ref, from_label, to_label):
                start, stop = max(0, offset - total), min(len(chunk), offset + limit - total)
                if start < stop:
                    parts.append(chunk[start:stop])
                total += len(chunk)
            return PromptDiffResult(bool(total), "".join(parts), total)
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


class _DiffLines:
    """Keep only line fingerprints and byte offsets in memory during paged diffs."""

    def __init__(self, chunks, file):
        self.file = file
        self.offsets = [0]
        self.hashes = []
        digest = hashlib.sha256()
        for chunk in chunks:
            for line in chunk.encode().splitlines(keepends=True):
                file.write(line)
                digest.update(line)
                if line.endswith(b"\n"):
                    self.hashes.append(digest.digest())
                    self.offsets.append(file.tell())
                    digest = hashlib.sha256()
        if file.tell() != self.offsets[-1]:
            self.hashes.append(digest.digest())
            self.offsets.append(file.tell())
        file.flush()

    def emit(self, prefix, start, end):
        for i in range(start, end):
            yield prefix
            self.file.seek(self.offsets[i])
            remaining = self.offsets[i + 1] - self.offsets[i]
            decoder = codecs.getincrementaldecoder("utf8")()
            while remaining:
                data = self.file.read(min(65536, remaining))
                remaining -= len(data)
                yield decoder.decode(data, final=not remaining)
            if not data.endswith(b"\n"):
                yield "\n\\ No newline at end of file\n"


def _line_range(start, stop):
    size = stop - start
    if size == 1:
        return str(start + 1)
    return f"{start + int(size > 0)},{size}"


def _paged_diff(blobs, prev, curr, left_label, right_label):
    with tempfile.TemporaryFile() as left, tempfile.TemporaryFile() as right:
        a = _DiffLines(blobs.iter_text(prev) if prev else (), left)
        b = _DiffLines(blobs.iter_text(curr) if curr else (), right)
        matcher = difflib.SequenceMatcher(None, a.hashes, b.hashes)
        for index, group in enumerate(matcher.get_grouped_opcodes()):
            if index == 0:
                yield f"--- {left_label}\n+++ {right_label}\n"
            yield f"@@ -{_line_range(group[0][1], group[-1][2])} +{_line_range(group[0][3], group[-1][4])} @@\n"
            for tag, i, j, k, m in group:
                if tag == "equal":
                    yield from a.emit(" ", i, j)
                if tag in ("replace", "delete"):
                    yield from a.emit("-", i, j)
                if tag in ("replace", "insert"):
                    yield from b.emit("+", k, m)
