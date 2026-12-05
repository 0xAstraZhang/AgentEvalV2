"""Read JSON fields from inline or whole-payload blobs without loading large siblings."""

from __future__ import annotations

import codecs
import json
import mmap
import re
import tempfile
from contextlib import contextmanager

from agenteval.storage.blobs import BlobSlice

# UTP stores JSON as canonical UTF-8. Walk structural delimiters on a read-only
# mapping when the *enclosing object* was also offloaded (e.g. a long traceback).
_SPECIAL = re.compile(rb'["{}\[\]]')
_QUOTE = re.compile(rb'["\\]')
_NONSPACE = re.compile(rb"\S")
_ATOM = re.compile(rb"[^,}\]\s]+")
_ESCAPE = re.compile(rb"\\(?:u[0-9a-fA-F]{4}|.)")


def _end_string(data, pos):
    while True:
        match = _QUOTE.search(data, pos + 1)
        pos = match.start()
        if data[pos] == 34:
            return pos + 1
        pos += 1


def _end_value(data, pos):
    first = data[pos]
    if first == 34:
        return _end_string(data, pos)
    if first not in b"[{":
        return _ATOM.match(data, pos).end()
    depth = 1
    pos += 1
    while depth:
        pos = _SPECIAL.search(data, pos).start()
        char = data[pos]
        if char == 34:
            pos = _end_string(data, pos)
        else:
            depth += 1 if char in b"[{" else -1
            pos += 1
    return pos


class JsonValue:
    def __init__(self, data, start=0, end=None):
        self.data = data
        self.start = _NONSPACE.search(data, start).start()
        self.end = len(data) if end is None else end

    def children(self):
        """Yield (key, value view) for an object, or (index, view) for an array."""
        data = self.data
        obj = data[self.start] == 123
        if not obj and data[self.start] != 91:
            return
        pos = _NONSPACE.search(data, self.start + 1).start()
        index = 0
        while data[pos] not in b"]}":
            key = index
            if obj:
                end = _end_string(data, pos)
                key = json.loads(data[pos:end])
                colon = _NONSPACE.search(data, end).start()
                pos = _NONSPACE.search(data, colon + 1).start()
            end = _end_value(data, pos)
            yield key, JsonValue(data, pos, end)
            pos = _NONSPACE.search(data, end).start()
            if data[pos] == 44:
                pos = _NONSPACE.search(data, pos + 1).start()
            index += 1

    def load(self):
        return json.loads(self.data[self.start : self.end])

    def _utf8(self, start, end):
        decoder = codecs.getincrementaldecoder("utf8")()
        while start < end:
            stop = min(end, start + 65536)
            yield decoder.decode(self.data[start:stop], final=stop == end)
            start = stop

    def chunks(self):
        if self.data[self.start] != 34:
            yield from self._utf8(self.start, self.end)
            return
        start, end = self.start + 1, self.end - 1
        for m in _ESCAPE.finditer(self.data, start, end):
            yield from self._utf8(start, m.start())
            yield json.loads(b'"' + m.group() + b'"')
            start = m.end()
        yield from self._utf8(start, end)

    def page(self, offset, limit):
        chars = 0
        parts = []
        for chunk in self.chunks():
            begin, end = max(0, offset - chars), min(len(chunk), offset + limit - chars)
            if begin < end:
                parts.append(chunk[begin:end])
            chars += len(chunk)
        return BlobSlice("".join(parts), offset, limit, chars, chars > offset + limit)


@contextmanager
def json_blob(blobs, ref):
    with tempfile.TemporaryFile() as f:
        for chunk in blobs.iter_text(ref):
            f.write(chunk.encode())
        f.flush()
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            yield JsonValue(data)


@contextmanager
def payload_fields(store, row):
    if row["payload_blob_ref"]:
        with json_blob(store.blobs, row["payload_blob_ref"]) as root:
            yield dict(root.children())
    else:
        yield dict(JsonValue(row["payload_json"].encode()).children())


def present(node):
    return node is not None and node.data[node.start] != ord("n")


def field_page(store, fields, key, ref_key, offset, limit):
    ref = fields.get(ref_key)
    if present(ref):
        return store.blobs.get_slice(ref.load(), offset=offset, limit=limit)
    node = fields.get(key)
    return node.page(offset, limit) if present(node) else None
