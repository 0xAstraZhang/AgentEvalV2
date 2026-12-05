"""Trial-scoped Python, command and HTTP drivers."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shlex
import signal
import socket
import sys
import traceback
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx

from agenteval.protocol import GradeRecord, SpanRecord, TrialEndRecord
from agenteval.protocol.utp import canonical_json
from agenteval.protocol.validation import iter_utp_jsonl


class AdapterStopped(Exception):
    """A command emitted a terminal UTP record indicating interruption or exhaustion."""

    def __init__(self, end: TrialEndRecord):
        super().__init__(end.error_summary or f"CLI reported {end.outcome}")
        self.end = end


@dataclass
class TrialContext:
    run_id: str
    trial_id: str
    task_id: str
    input_payload: Any
    pre_step_snapshot: dict | None
    workdir: Path
    trace_out: Path
    conversation: list[dict] = field(default_factory=list)
    turn_idx: int = 0

    def emit_span(self, span_type, payload=None, **fields) -> SpanRecord:
        if isinstance(span_type, SpanRecord):
            span = span_type
            if (span.run_id, span.trial_id) != (self.run_id, self.trial_id):
                raise ValueError("Span belongs to another trial")
        else:
            span = SpanRecord(
                run_id=self.run_id,
                trial_id=self.trial_id,
                span_type=span_type,
                span_id=fields.pop("span_id", uuid4().hex),
                turn_idx=fields.pop("turn_idx", self.turn_idx),
                payload=payload,
                **fields,
            )
        with self.trace_out.open("a", encoding="utf-8") as out:
            out.write(span.model_dump_json() + "\n")
        return span

    def call_tool(self, tool, arguments: dict, *, tool_name=None, parent_span_id=None):
        """Record a synchronous or awaitable tool and propagate its result or exception."""
        started = monotonic()
        timestamp = datetime.now(UTC).isoformat()
        payload = dict(tool_name=tool_name or tool.__name__, raw_arguments=arguments)

        def finish(value=None, exc=None):
            payload.update(is_error=exc is not None, raw_result=value)
            if exc is not None:
                payload.update(
                    error_type=type(exc).__name__, error_traceback=traceback.format_exc()
                )
            self.emit_span(
                "tool_call",
                payload,
                status="error" if exc else "ok",
                started_at=timestamp,
                ended_at=datetime.now(UTC).isoformat(),
                duration_ms=(monotonic() - started) * 1000,
                parent_span_id=parent_span_id,
            )
            return value

        async def observe(awaitable):
            try:
                result = await awaitable
            except BaseException as exc:
                finish(exc=exc)
                raise
            return finish(result)

        try:
            value = tool(**arguments)
        except BaseException as exc:
            finish(exc=exc)
            raise
        return observe(value) if inspect.isawaitable(value) else finish(value)


@asynccontextmanager
async def _process(command, **kwargs):
    process = await asyncio.create_subprocess_exec(*command, start_new_session=True, **kwargs)
    try:
        yield process
    finally:
        # The group can outlive its leader, including children holding a pipe open.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                await stream.read()
        await process.wait()


@asynccontextmanager
async def _proxy(target, ctx, path, transport):
    if not target.use_proxy:
        yield {}
        return
    import uvicorn

    from agenteval.proxy import ProxyConfig, create_proxy_app

    config = ProxyConfig(
        upstream=target.proxy_upstream,
        provider=target.proxy_provider,
        run_id=ctx.run_id,
        default_trial_id=ctx.trial_id,
        output_path=path,
    )

    class Server(uvicorn.Server):
        # The runner owns process signals while concurrent trial proxies own only their sockets.
        capture_signals = staticmethod(nullcontext)

        async def serve_trial(self, sock):
            try:
                await self.serve(sockets=[sock])
            except SystemExit as exc:
                raise RuntimeError("Trial proxy startup failed") from exc

    app = create_proxy_app(config, transport=transport)
    server = Server(
        uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=1)
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        serve = asyncio.create_task(server.serve_trial(sock))
        try:
            while not server.started:
                if serve.done():
                    await serve
                    raise RuntimeError("Trial proxy stopped during startup")
                await asyncio.sleep(0.01)
            yield {"OPENAI_BASE_URL": url + "/v1", "ANTHROPIC_BASE_URL": url}
        finally:
            server.should_exit = True
            await serve


def _tail(path):
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 2000))
        return stream.read().decode(errors="replace").strip()


def _pythonpath():
    return os.pathsep.join(str(Path(p).resolve()) for p in sys.path)


async def run_custom_grader(spec, ctx) -> GradeRecord:
    """Give arbitrary grading code its own SQLite connection and cancellable process."""
    request = dict(
        spec=spec,
        store_dir=str(ctx.store.store_dir.resolve()),
        run_id=ctx.run_id,
        trial_id=ctx.trial_id,
        task=ctx.task,
    )
    pipe = asyncio.subprocess.PIPE
    async with _process(
        [sys.executable, "-m", "agenteval.runner._worker", "--grade"],
        env=os.environ | {"PYTHONPATH": _pythonpath()},
        stdin=pipe,
        stdout=pipe,
        stderr=pipe,
    ) as process:
        stdout, stderr = await process.communicate(canonical_json(request).encode())
        if process.returncode:
            raise RuntimeError(stderr[-2000:].decode(errors="replace"))
        return GradeRecord.model_validate_json(stdout)


@asynccontextmanager
async def drive_target(target, ctx, scratch, multi_turn, transport):
    if target.type == "http":
        session = uuid4().hex
        async with httpx.AsyncClient(transport=transport, timeout=target.timeout_seconds) as client:

            async def send_http(message):
                nonlocal session
                body = {target.message_field: message, target.session_id_field: session}
                response = await client.request(
                    target.method,
                    target.url,
                    json=body,
                    headers=target.headers
                    | {
                        "X-AgentEval-Run-Id": ctx.run_id,
                        "X-AgentEval-Trial-Id": ctx.trial_id,
                        "X-AgentEval-Turn-Idx": str(ctx.turn_idx),
                    },
                )
                response.raise_for_status()
                data = response.json()
                session = data.get(target.session_id_field) or response.headers.get(
                    "x-session-id", session
                )
                return data[target.response_field]

            yield send_http
        return

    task = dict(
        task_id=ctx.task_id,
        input_payload=ctx.input_payload,
        pre_step_snapshot=ctx.pre_step_snapshot,
    )
    env = (
        os.environ
        | target.env
        | {
            "AGENTEVAL_RUN_ID": ctx.run_id,
            "AGENTEVAL_TRIAL_ID": ctx.trial_id,
            "AGENTEVAL_TASK_ID": ctx.task_id,
            "AGENTEVAL_WORKDIR": str(ctx.workdir),
            "AGENTEVAL_TRACE_OUT": str(ctx.trace_out),
        }
    )
    errors = scratch / "stderr"
    with errors.open("wb") as stderr:
        options = dict(cwd=ctx.workdir, env=env, stdout=asyncio.subprocess.PIPE, stderr=stderr)
        if target.type == "python":
            # Retain importable modules when the worker moves to a per-trial cwd.
            env["PYTHONPATH"] = _pythonpath()
            cmd = [sys.executable, "-m", "agenteval.runner._worker", target.entrypoint]
            async with _process(cmd, stdin=asyncio.subprocess.PIPE, **options) as proc:
                proc.stdin.write((canonical_json(task) + "\n").encode())

                async def send_python(message):
                    request = dict(
                        message=message,
                        multi_turn=multi_turn,
                        turn_idx=ctx.turn_idx,
                        conversation=ctx.conversation,
                    )
                    proc.stdin.write((canonical_json(request) + "\n").encode())
                    try:
                        await proc.stdin.drain()
                        size = int.from_bytes(await proc.stdout.readexactly(8), "big")
                        return json.loads(await proc.stdout.readexactly(size))
                    except (
                        asyncio.IncompleteReadError,
                        BrokenPipeError,
                        ConnectionResetError,
                    ) as exc:
                        await proc.wait()
                        raise RuntimeError(f"Python adapter exited: {_tail(errors)}") from exc

                yield send_python
                proc.stdin.close()
                await proc.wait()
                if proc.returncode:
                    raise RuntimeError(f"Python adapter exited: {_tail(errors)}")
        else:
            command = (
                shlex.split(target.command) if isinstance(target.command, str) else target.command
            )
            env["AGENTEVAL_TASK_JSON"] = canonical_json(task)
            async with _proxy(target, ctx, scratch / "proxy.jsonl", transport) as proxy_env:
                env.update(proxy_env)

                async def send_cli(message):
                    path = scratch / f"cli-{ctx.turn_idx}.jsonl"
                    env.update(
                        AGENTEVAL_TRACE_OUT=str(path),
                        AGENTEVAL_USER_MESSAGE=canonical_json(message),
                    )
                    async with _process(command, **options) as proc:
                        stdout, _ = await proc.communicate()
                        if proc.returncode:
                            raise RuntimeError(f"CLI exited {proc.returncode}: {_tail(errors)}")
                    end = None
                    if path.exists():
                        for item in iter_utp_jsonl(path):
                            if isinstance(item, TrialEndRecord) and (
                                item.run_id,
                                item.trial_id,
                            ) == (ctx.run_id, ctx.trial_id):
                                end = item
                    if end is not None:
                        if end.partial or end.outcome in ("ERROR", "TIMEOUT"):
                            raise AdapterStopped(end)
                        return end.final_output
                    value = stdout.decode().strip()
                    try:
                        return json.loads(value)
                    except ValueError:
                        return value

                yield send_cli
