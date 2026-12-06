"""Local ASGI reverse proxy and redacted UTP recording sinks."""

from __future__ import annotations

import hashlib
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from typing import Literal
from uuid import uuid4

import anyio
import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agenteval.protocol import SpanRecord, SpanStatus, SpanType, TrajectoryStartRecord
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.protocol.utp import TraceId, canonical_json
from agenteval.protocol.validation import numbered_utp_jsonl
from agenteval.storage import AgentEvalStore

from .parsers import ResponseCapture, json_body, protocol_for, request_fields


def _base_url(value: str) -> str:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise ValueError("Invalid upstream URL") from exc
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.query
        or url.fragment
        or url.userinfo
    ):
        raise ValueError("Expected an HTTP(S) base URL with a host and optional path")
    return value.rstrip("/")


class ProxyConfig(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    upstream: str
    output_path: Path | None = None
    store_dir: Path | None = None
    provider: Literal["auto", "openai", "anthropic"] = "auto"
    default_trajectory_id: TraceId | None = None
    redactor: Redactor = Field(default_factory=Redactor)
    timeout_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    allow_upstream_header: bool = False

    _validate_url = field_validator("upstream")(_base_url)

    @field_validator("redactor")
    @classmethod
    def enabled_redactor(cls, value):
        if not value.config.enabled:
            raise ValueError("Proxy capture requires an enabled redactor")
        return value


_HOP_HEADERS = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
    b"proxy-connection",
}


def _headers(raw, *, request=False):
    excluded = _HOP_HEADERS.copy()
    for key, value in raw:
        if key.lower() == b"connection":
            excluded.update(v.strip().lower() for v in value.split(b","))
    if request:
        excluded.add(b"host")
    return [
        (k, v)
        for k, v in raw
        if k.lower() not in excluded and not (request and k.lower().startswith(b"x-agenteval-"))
    ]


def _id(value):
    return value if value and re.fullmatch(r"[A-Za-z0-9._-]+", value) else None


def _index(value):
    if value and re.fullmatch(r"[0-9]{1,19}", value) and int(value) < 2**63:
        return int(value)
    return None


@dataclass
class TrajectoryState:
    next_turn: int = 0
    latest_span: str | None = None
    last_failure: tuple[str, str, int] | None = None


class TraceSink:
    def __init__(self, config):
        self.config = config
        self.trajectories = set()
        self.lock = anyio.Lock()

    def open(self):
        path = self.config.output_path
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size:
                # A valid last JSONL record need not already have a trailing newline.
                with path.open("rb+") as existing:
                    existing.seek(-1, 2)
                    if existing.read(1) != b"\n":
                        existing.write(b"\n")
                self.trajectories.update(
                    item.trajectory_id
                    for _, item in numbered_utp_jsonl(path)
                    if isinstance(item, TrajectoryStartRecord)
                )

    def safe_id(self, value):
        if value and self.config.redactor.redact_text(value) != value:
            return "redacted-" + hashlib.sha256(value.encode()).hexdigest()
        return value

    def _write(self, span):
        start = TrajectoryStartRecord(
            trajectory_id=span.trajectory_id,
            source_format="proxy",
            started_at=span.started_at,
            metadata={"redaction_applied": True},
        )
        span_line = span.model_dump_json() + "\n"
        batch = (
            start.model_dump_json() + "\n" if span.trajectory_id not in self.trajectories else ""
        ) + span_line
        if path := self.config.output_path:
            with path.open("a", encoding="utf-8") as out:
                out.write(batch)
                out.flush()
        if self.config.store_dir:
            # ingest_path owns transactions, blob packing and trajectory rollups.
            with (
                AgentEvalStore(self.config.store_dir) as store,
                NamedTemporaryFile(suffix=".jsonl", mode="w", encoding="utf-8") as tmp,
            ):
                if (
                    span.trajectory_id in self.trajectories
                    and store.get_trajectory(span.trajectory_id) is None
                ):
                    tmp.write(start.model_dump_json() + "\n")
                tmp.write(batch)
                tmp.flush()
                report = store.ingest_path(
                    Path(tmp.name), redactor=Redactor(RedactionConfig(enabled=False))
                )
                if report.diagnostics:
                    raise ValueError("Live ingest rejected a redacted proxy record")
        self.trajectories.add(span.trajectory_id)

    async def write(self, span):
        if self.config.output_path or self.config.store_dir:
            async with self.lock:
                await anyio.to_thread.run_sync(self._write, span)


class _RelayStream(httpx.AsyncByteStream):
    """Forward wire bytes, while exposing the same stream to HTTPX's content decoder."""

    def __init__(self, response, send):
        self.raw = response.aiter_raw()
        self.send = send

    async def __aiter__(self):
        async for chunk in self.raw:
            self.arrived = monotonic()
            try:
                await self.send({"type": "http.response.body", "body": chunk, "more_body": True})
            except (OSError, anyio.get_cancelled_exc_class()):
                # This chunk already arrived from upstream. Capture it before unwinding.
                yield chunk
                raise
            yield chunk


class Call:
    def __init__(self, config, sink, trajectories, req, protocol, target):
        self.config = config
        self.sink = sink
        headers = req.headers
        self.protocol = protocol
        self.path = req.scope["path"]
        self.trajectory = sink.safe_id(
            _id(headers.get("x-agenteval-trajectory-id"))
            or config.default_trajectory_id
            or "traj-" + uuid4().hex[:12]
        )
        self.parent = sink.safe_id(_id(headers.get("x-agenteval-parent-span-id")))
        self.state = trajectories.setdefault(self.trajectory, TrajectoryState())
        self.span_id = uuid4().hex
        self.turn = _index(headers.get("x-agenteval-turn-idx"))
        if self.turn is None:
            self.turn = self.state.next_turn
        self.state.next_turn = max(self.state.next_turn, self.turn + 1)
        # Snapshot at arrival: two overlapping requests cannot be consecutive retries.
        self.state.latest_span = self.span_id
        self.previous = self.state.last_failure
        self.state.last_failure = None
        self.retry = _index(headers.get("x-agenteval-retry-attempt"))
        self.started_at = datetime.now(UTC).isoformat()
        self.started = monotonic()
        self.body = bytearray()
        self.encoding = headers.get("content-encoding")
        self.fields = {
            "request_headers": config.redactor.redact_headers(dict(headers)),
            "endpoint": str(target),
        }

    async def finish(self, response, capture, complete, error):
        body = self.body
        if self.encoding:
            try:
                body = httpx.Response(
                    200, headers={"content-encoding": self.encoding}, content=bytes(body)
                ).content
            except httpx.DecodingError:
                pass
        data = json_body(body)
        self.fields.update(request_fields(self.protocol, data if isinstance(data, dict) else {}))
        try:
            canonical = canonical_json(data).encode() if data is not None else body
        except (ValueError, UnicodeError):
            canonical = body
        digest = hashlib.sha256(canonical).hexdigest()
        retry = self.retry
        if retry is None:
            retry = (
                self.previous[2] + 1
                if self.previous and self.previous[:2] == (self.path, digest)
                else 0
            )
        status = SpanStatus.INCOMPLETE
        self.fields.update(
            retry_attempt=retry,
            response_received=complete,
            http_status=response.status_code if response is not None else None,
        )
        if capture:
            self.fields.update(capture.finish(complete))
            if complete:
                status = (
                    SpanStatus.ERROR
                    if response.status_code >= 400
                    else SpanStatus(capture.terminal_status or "ok")
                )
        if error is not None:
            self.fields["raw_error"] = str(error) or type(error).__name__
            status = (
                SpanStatus.TIMEOUT
                if isinstance(error, httpx.TimeoutException)
                else SpanStatus.ERROR
            )
        if self.state.latest_span == self.span_id and status in (
            SpanStatus.ERROR,
            SpanStatus.TIMEOUT,
        ):
            self.state.last_failure = (self.path, digest, retry)
        await self.sink.write(
            SpanRecord(
                trajectory_id=self.trajectory,
                turn_idx=self.turn,
                span_id=self.span_id,
                parent_span_id=self.parent,
                span_type=SpanType.LLM_CALL,
                status=status,
                started_at=self.started_at,
                ended_at=datetime.now(UTC).isoformat(),
                duration_ms=(monotonic() - self.started) * 1000,
                payload=self.config.redactor.redact_value(self.fields),
            )
        )


async def relay_response(response, receive, send, capture):
    complete = False
    error = None

    async def listen_for_disconnect(group):
        while (await receive())["type"] != "http.disconnect":
            pass
        group.cancel_scope.cancel()

    async with anyio.create_task_group() as group:
        group.start_soon(listen_for_disconnect, group)
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": response.status_code,
                    "headers": _headers(response.headers.raw),
                }
            )
            relay = _RelayStream(response, send)
            if capture and response.headers.get("content-encoding"):
                decoded = httpx.Response(
                    response.status_code, headers=response.headers, stream=relay
                )
                chunks = decoded.aiter_bytes()
            else:
                chunks = aiter(relay)
            try:
                async for chunk in chunks:
                    if capture:
                        capture.feed(chunk, relay.arrived)
            except httpx.DecodingError as exc:
                # A broken Content-Encoding cannot change the upstream wire response.
                capture.fields["raw_error"] = str(exc)
                capture.terminal_status = "error"
                async for _ in relay:
                    pass
            complete = True
        except httpx.RequestError as exc:
            error = exc
        except (OSError, ClientDisconnect):
            pass  # The downstream socket closed while writing.
        finally:
            group.cancel_scope.cancel()
    if error is not None:
        raise error
    return complete


class Proxy:
    def __init__(self, config, sink):
        self.config = config
        self.sink = sink
        self.trajectories = {}

    async def __call__(self, scope, receive, send):
        req = Request(scope, receive)
        upstream = self.config.upstream
        if self.config.allow_upstream_header and "x-agenteval-upstream" in req.headers:
            try:
                upstream = _base_url(req.headers["x-agenteval-upstream"])
            except ValueError:
                await JSONResponse({"error": "Invalid upstream base URL"}, 400)(
                    scope, receive, send
                )
                return
        base = httpx.URL(upstream)
        raw_path = scope.get("raw_path") or httpx.URL(path=scope["path"]).raw_path
        base_path = base.raw_path.rstrip(b"/")
        if base_path.endswith(b"/v1") and raw_path.startswith(b"/v1/"):
            raw_path = raw_path[3:]
        target = base.copy_with(
            raw_path=base_path
            + raw_path
            + (b"?" + scope["query_string"] if scope["query_string"] else b"")
        )
        protocol = protocol_for(req.method, scope["path"], self.config.provider)
        call = (
            Call(self.config, self.sink, self.trajectories, req, protocol, target)
            if protocol
            else None
        )
        upload_done = False

        async def incoming():
            nonlocal upload_done
            event = await receive()
            if call and event["type"] == "http.request":
                call.body.extend(event.get("body", b""))
            if not event.get("more_body", False):
                upload_done = True
            return event

        # HTTPX gives an async body Transfer-Encoding: chunked, even for a bodyless GET.
        bodyless = (
            req.method in ("GET", "HEAD")
            and scope["http_version"].startswith("1.")
            and "content-length" not in req.headers
            and "transfer-encoding" not in req.headers
        )
        upload = None if bodyless else Request(scope, incoming).stream()
        outgoing = httpx.Request(
            req.method, target, headers=_headers(scope["headers"], request=True), content=upload
        )
        response = capture = error = None
        complete = False
        try:
            response = await req.app.state.client.send(outgoing, stream=True)
            if call:
                capture = ResponseCapture(
                    protocol,
                    response.headers.get("content-type", ""),
                    response.status_code,
                    call.started,
                )
            complete = await relay_response(response, incoming, send, capture)
        except httpx.RequestError as exc:
            error = exc
        except ClientDisconnect:
            pass
        finally:
            try:
                # A refused connection or early reply can precede reading the request body.
                if call and (complete or error is not None):
                    while not upload_done:
                        await incoming()
            finally:
                with anyio.CancelScope(shield=True):
                    if response is not None:
                        await response.aclose()
                    if call:
                        await call.finish(response, capture, complete, error)
        if complete:
            await send({"type": "http.response.body", "body": b""})
        elif error is not None:
            if response is not None:
                # HTTP headers are committed. Abort the truncated transfer.
                raise error
            code = 504 if isinstance(error, httpx.TimeoutException) else 502
            await JSONResponse({"error": type(error).__name__}, code)(scope, receive, send)


def create_proxy_app(config: ProxyConfig, *, transport: httpx.AsyncBaseTransport | None = None):
    sink = TraceSink(config)

    @asynccontextmanager
    async def lifespan(app):
        await anyio.to_thread.run_sync(sink.open)
        async with httpx.AsyncClient(
            timeout=config.timeout_seconds, transport=transport, trust_env=False
        ) as client:
            app.state.client = client
            yield

    async def health(request):
        return JSONResponse({"status": "ok"})

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/{path:path}", Proxy(config, sink)),
        ],
        lifespan=lifespan,
    )
