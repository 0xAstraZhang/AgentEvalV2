"""Behavior at the ASGI, trace, CLI and external-adapter boundaries."""

import asyncio
import gzip
import importlib.util
import json
import re
import shlex
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agenteval.cli.main import cli
from agenteval.onboarding import copy_template, get_onboarding_skill_text, verify_adapter
from agenteval.protocol import SpanRecord
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.proxy import ProxyConfig, create_proxy_app
from agenteval.storage import AgentEvalStore


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def spans(path):
    return [r for r in records(path) if r["record_type"] == "span"]


def upstream(endpoint):
    app = Starlette(routes=[Route("/{path:path}", endpoint, methods=["POST", "GET"])])
    return httpx.ASGITransport(app=app)


@asynccontextmanager
async def proxy(tmp_path, transport, **config):
    app = create_proxy_app(
        ProxyConfig(
            upstream="http://provider",
            output_path=tmp_path / "trace.jsonl",
            run_id="r",
            default_trial_id="t",
            **config,
        ),
        transport=transport,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://proxy"
        ) as client,
    ):
        yield app, client
    assert app.state.client.is_closed


def sse(data, *, event=None):
    prefix = ("event: " + event + "\r\n") if event else ""
    return (prefix + "data: " + json.dumps(data, ensure_ascii=False) + "\r\n\r\n").encode()


async def test_chat_json_retry_correlation_redaction_and_passthrough(tmp_path):
    urls = []
    replies = iter([429, 500, 200, 200, 200])
    message = {
        "role": "assistant",
        "content": "answer",
        "reasoning_content": "reason",
        "tool_calls": [{"id": "a", "function": {"name": "lookup", "arguments": "{}"}}],
    }
    usage = {
        "prompt_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 0},
        "completion_tokens": 12,
        "completion_tokens_details": {"reasoning_tokens": 7},
    }

    async def handle(request):
        urls.append(str(request.url))
        assert not any(h.startswith("x-agenteval-") for h in request.headers)
        if request.method == "GET":
            assert "transfer-encoding" not in request.headers
            return Response(b"models", headers={"set-cookie": "private=1"})
        assert "cookie" not in request.headers
        assert request.headers["authorization"] == "Bearer credential"
        assert (await request.json())["model"] == "m"
        code = next(replies)
        if code == 429:
            return JSONResponse({"error": {"message": "password=private"}}, code)
        if code == 500:
            return Response(b"upstream error\n", code)
        return JSONResponse({"choices": [{"message": message}], "usage": usage, "model": "m-2"})

    body = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "one INTERNAL"},
            {"role": "developer", "content": "two"},
            {"role": "user", "content": "sk-testtesttest"},
        ],
        "temperature": 0,
        "seed": 2,
        "functions": [{"name": "lookup"}],
    }
    headers = {
        "X-AgentEval-Run-Id": "override",
        "x-AGENTeval-trial-ID": "group",
        "X-AgentEval-Parent-Span-Id": "parent",
        "Authorization": "Bearer credential",
        "X-AgentEval-Upstream": "http://ignored",
    }
    path = tmp_path / "trace.jsonl"
    redactor = Redactor(RedactionConfig(custom_patterns=["INTERNAL"]))
    async with proxy(
        tmp_path, upstream(handle), store_dir=tmp_path / "store", redactor=redactor
    ) as (_, client):
        assert (await client.get("/health")).json() == {"status": "ok", "run_id": "r"}
        assert (await client.get("/v1/models?q=a%2Fb")).content == b"models"
        client.cookies.clear()
        assert not path.exists()
        for i, expected in enumerate([429, 500, 200, 200, 200]):
            # Canonical hashing ignores object key order and JSON whitespace.
            body = dict(reversed(body.items()))
            extra = (
                {"X-AgentEval-Turn-Idx": "10", "X-AgentEval-Retry-Attempt": "6"} if i == 3 else {}
            )
            response = await client.post(
                "/v1/chat/completions", headers=headers | extra, content=json.dumps(body, indent=i)
            )
            assert response.status_code == expected
            if i == 0:
                assert response.json()["error"]["message"] == "password=private"
            if i == 1:
                assert response.content == b"upstream error\n"
    assert urls[0] == "http://provider/v1/models?q=a%2Fb"
    assert all(url.startswith("http://provider/") for url in urls)
    assert [r["record_type"] for r in records(path)] == ["run_meta"] + ["span"] * 5
    calls = spans(path)
    assert [s["turn_idx"] for s in calls] == [0, 1, 2, 10, 11]
    assert [s["payload"]["retry_attempt"] for s in calls] == [0, 1, 2, 6, 0]
    assert [s["status"] for s in calls] == ["error", "error", "ok", "ok", "ok"]
    assert all(
        (s["run_id"], s["trial_id"], s["parent_span_id"]) == ("override", "group", "parent")
        for s in calls
    )
    assert [c["payload"]["http_status"] for c in calls[:2]] == [429, 500]
    assert all(c["payload"]["response_received"] is True for c in calls)
    assert calls[0]["payload"]["raw_error"] == {"error": {"message": "password=[REDACTED]"}}
    assert calls[1]["payload"]["raw_error"] == "upstream error\n"
    payload = calls[-1]["payload"]
    assert payload["response_message"] == message
    assert payload["response_model"] == "m-2"
    assert payload["sampling_params"] == {"temperature": 0, "seed": 2}
    assert payload["tools_schema"] == body["functions"]
    assert payload["system_prompt"] == "one [REDACTED]\n\ntwo"
    assert payload["messages"][-1]["content"] == "[REDACTED]"
    assert [
        payload[k]
        for k in (
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "ttft_ms",
            "provider_cost_usd",
        )
    ] == [10, 0, 12, 7, None, None]
    assert payload["request_headers"]["authorization"] == "[REDACTED]"
    assert all(
        v not in path.read_text()
        for v in ["credential", "sk-testtesttest", "INTERNAL", "password=private"]
    )
    with AgentEvalStore(tmp_path / "store") as store:
        stored = store.get_trial_spans("override", "group")
        assert len(stored) == 5
        hydrated = store.rehydrate_span_payload(stored[-1])
        assert hydrated["request_headers"] == payload["request_headers"]
        assert hydrated["system_prompt"] == payload["system_prompt"]
        assert "credential" not in json.dumps(hydrated)


async def drive_stream(app, path, body, on_chunk, dropped):
    """Deliver each real downstream ASGI send before the upstream is allowed to finish."""
    incoming = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]
    output = []

    async def receive():
        if incoming:
            return incoming.pop()
        await dropped.wait()
        return {"type": "http.disconnect"}

    async def send(event):
        if event["type"] == "http.response.body" and event.get("body"):
            output.append(event["body"])
            on_chunk(event["body"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"proxy")],
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    return output


@pytest.mark.parametrize("drop", [False, True], ids=["complete", "client-disconnect"])
async def test_chat_stream_forwards_before_upstream_finishes_and_retains_partial(tmp_path, drop):
    delivered, dropped, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def delta(d):
        return sse({"model": "chat", "choices": [{"delta": d}]})

    first = delta(
        {
            "content": "好",
            "reasoning": "why",
            "tool_calls": [{"index": 1, "id": "b", "function": {"name": "two", "arguments": "{"}}],
        }
    )
    tail = delta(
        {
            "reasoning_content": "!",
            "tool_calls": [
                {"index": 0, "id": "a", "function": {"name": "one", "arguments": "[]"}},
                {"index": 1, "function": {"arguments": "}"}},
            ],
        }
    )
    usage = sse(
        {
            "choices": [],
            "usage": {
                "prompt_tokens_details": {"cached_tokens": 4},
                "completion_tokens_details": {"reasoning_tokens": 2},
            },
        }
    )

    async def chunks():
        try:
            yield first
            await delivered.wait()
            if drop:
                await asyncio.Event().wait()
            yield tail[:5]
            yield tail[5:] + usage + b"data: [DONE]\n\n"
        finally:
            closed.set()

    async def handle(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=chunks())

    def received(chunk):
        delivered.set()
        if drop:
            dropped.set()

    async with proxy(tmp_path, httpx.MockTransport(handle)) as (app, _):
        output = await drive_stream(
            app, "/v1/chat/completions", {"stream": True}, received, dropped
        )
        assert closed.is_set()
    (call,) = spans(tmp_path / "trace.jsonl")
    p = call["payload"]
    assert p["ttft_ms"] > 0
    assert p["response_message"]["content"] == "好"
    assert p["response_model"] == "chat"
    if drop:
        assert output == [first]
        assert call["status"] == "incomplete" and p["response_received"] is False
        assert p["response_message"]["reasoning_content"] == "why"
        assert p["response_message"]["tool_calls"][0]["function"]["arguments"] == "{"
        assert p["cached_input_tokens"] is None
    else:
        assert output == [first, tail[:5], tail[5:] + usage + b"data: [DONE]\n\n"]
        assert p["response_message"]["reasoning_content"] == "why!"
        assert [t["function"]["arguments"] for t in p["response_message"]["tool_calls"]] == [
            "[]",
            "{}",
        ]
        assert (p["cached_input_tokens"], p["reasoning_tokens"]) == (4, 2)
        assert call["status"] == "ok" and p["response_received"] is True


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
async def test_responses_api_preserves_input_output_and_missing_usage(tmp_path, stream):
    usage = {
        "input_tokens": 12,
        "output_tokens": 9,
        "input_tokens_details": {"cached_tokens": 3},
        "output_tokens_details": {"reasoning_tokens": 2},
    }
    tool = {"type": "function_call", "id": "fc1", "call_id": "call1", "name": "find"}
    output = [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "why"}]},
        {"type": "message", "content": [{"type": "output_text", "text": "yes"}]},
        tool | {"arguments": '{"q":1}'},
    ]
    inputs = [
        {"role": "developer", "content": [{"type": "input_text", "text": "fallback"}]},
        {"type": "function_call_output", "call_id": "prev", "output": "exact"},
    ]

    async def handle(request):
        data = await request.json()
        result = {"model": "actual", "output": output}
        if "instructions" in data:
            result["usage"] = usage
        if not stream:
            return JSONResponse(result)
        events = [
            ("response.output_text.delta", {"delta": "yes"}),
            ("response.reasoning_summary_text.delta", {"delta": "wh"}),
            ("response.reasoning_text.delta", {"delta": "y"}),
            ("response.output_item.added", {"output_index": 2, "item": tool | {"arguments": ""}}),
            ("response.function_call_arguments.delta", {"item_id": "fc1", "delta": '{"q":'}),
            ("response.function_call_arguments.delta", {"output_index": 2, "delta": "1}"}),
            ("response.completed", {"response": result | {"output": []}}),
        ]
        return Response(
            gzip.compress(b"".join(sse({"type": kind, **event}) for kind, event in events)),
            headers={"content-encoding": "gzip", "content-type": "text/event-stream"},
        )

    async with proxy(tmp_path, upstream(handle)) as (_, client):
        for opts in ({"instructions": "explicit"}, {}):
            r = await client.post(
                "/v1/responses",
                json={
                    "input": inputs,
                    "reasoning": {"effort": "high"},
                    "tools": [tool],
                    "max_output_tokens": 42,
                    "stream": stream,
                    **opts,
                },
            )
            assert r.status_code == 200
            if stream:
                assert b"response.completed" in r.content
    for i, call in enumerate(spans(tmp_path / "trace.jsonl")):
        p = call["payload"]
        assert p["system_prompt"] == ["explicit", "fallback"][i]
        assert p["messages"] == inputs and p["tools_schema"] == [tool]
        assert p["sampling_params"] == {"reasoning": {"effort": "high"}, "max_output_tokens": 42}
        assert p["response_model"] == "actual"
        msg = p["response_message"]
        assert (msg["role"], msg["content"], msg["reasoning_content"]) == (
            "assistant",
            "yes",
            "why",
        )
        assert msg["tool_calls"] == [
            {
                "type": "function",
                "id": "call1",
                "function": {"name": "find", "arguments": '{"q":1}'},
            }
        ]
        assert (p["ttft_ms"] is not None) == stream
        assert [
            p[k]
            for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")
        ] == ([None] * 4 if i else [12, 3, 9, 2])


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
async def test_anthropic_messages_thinking_tools_and_cache(tmp_path, stream):
    usage = {"input_tokens": 8, "cache_read_input_tokens": 11, "cache_creation_input_tokens": 5}
    blocks = [
        {"type": "thinking", "thinking": "idea"},
        {"type": "text", "text": "answer"},
        {"type": "tool_use", "id": "t1", "name": "find", "input": {"q": "中文"}},
    ]

    async def handle(request):
        assert request.headers["x-api-key"] == "opaque-key"
        if not stream:
            return JSONResponse(
                {"model": "actual", "content": blocks, "usage": usage | {"output_tokens": 7}}
            )
        events = [
            ("message_start", {"message": {"model": "actual", "usage": usage, "content": []}}),
            (
                "content_block_start",
                {"index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            ),
            (
                "content_block_delta",
                {"index": 0, "delta": {"type": "thinking_delta", "thinking": "idea"}},
            ),
            ("content_block_start", {"index": 1, "content_block": {"type": "text", "text": "an"}}),
            ("content_block_delta", {"index": 1, "delta": {"type": "text_delta", "text": "swer"}}),
            ("content_block_start", {"index": 2, "content_block": blocks[2] | {"input": {}}}),
            (
                "content_block_delta",
                {"index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"q":'}},
            ),
            (
                "content_block_delta",
                {"index": 2, "delta": {"type": "input_json_delta", "partial_json": '"中文"}'}},
            ),
            ("message_delta", {"usage": {"output_tokens": 7}}),
        ]
        return Response(
            b"".join(sse(e, event=k) for k, e in events), media_type="text/event-stream"
        )

    async with proxy(tmp_path, upstream(handle)) as (_, client):
        await client.post(
            "/v1/messages",
            headers={"X-Api-Key": "opaque-key"},
            json={
                "system": [{"type": "text", "text": "alpha"}, {"type": "text", "text": "beta"}],
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 25,
                "thinking": {"type": "enabled"},
                "stream": stream,
            },
        )
    (call,) = spans(tmp_path / "trace.jsonl")
    p = call["payload"]
    assert p["system_prompt"] == "alpha\n\nbeta"
    assert p["response_model"] == "actual" and (p["ttft_ms"] is not None) == stream
    assert p["sampling_params"] == {"max_tokens": 25, "thinking": {"type": "enabled"}}
    assert [
        p[k]
        for k in (
            "input_tokens",
            "cached_input_tokens",
            "cache_write_tokens",
            "output_tokens",
            "reasoning_tokens",
        )
    ] == [8, 11, 5, 7, None]
    assert p["request_headers"]["x-api-key"] == "[REDACTED]"
    msg = p["response_message"]
    assert (msg["content"], msg["reasoning_content"]) == ("answer", "idea")
    assert msg["tool_calls"] == [
        {"type": "function", "id": "t1", "function": {"name": "find", "arguments": {"q": "中文"}}}
    ]


@pytest.mark.parametrize(
    ("exception", "code", "status"),
    [(httpx.ConnectError, 502, "error"), (httpx.ReadTimeout, 504, "timeout")],
)
async def test_unreachable_upstream_before_upload(tmp_path, exception, code, status):
    class Refused(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            assert request.url.host == "override"
            raise exception("unreachable", request=request)

    async with proxy(tmp_path, Refused(), allow_upstream_header=True) as (_, client):
        for message in ("first", "different", "different"):
            r = await client.post(
                "/v1/responses",
                json={"input": message},
                headers={"X-AgentEval-Upstream": "http://override"},
            )
            assert r.status_code == code
    calls = spans(tmp_path / "trace.jsonl")
    assert [c["payload"]["retry_attempt"] for c in calls] == [0, 0, 1]
    assert calls[0]["payload"]["messages"] == [{"role": "user", "content": "first"}]
    for c in calls:
        p = c["payload"]
        assert c["status"] == status and p["response_received"] is False
        assert p["raw_error"] == "unreachable" and p["http_status"] is None
        assert p["ttft_ms"] is None


async def test_concurrent_spans_and_restarted_append(tmp_path):
    async def handle(request):
        await request.body()
        await asyncio.sleep(0)
        return JSONResponse({"choices": [{"message": {"content": "ok"}}]})

    for n in [14, 1]:
        async with proxy(tmp_path, upstream(handle)) as (_, client):
            replies = await asyncio.gather(
                *(client.post("/v1/chat/completions", json={}) for _ in range(n))
            )
            assert all(r.status_code == 200 for r in replies)
    rows = records(tmp_path / "trace.jsonl")
    assert len(rows) == 16
    assert rows[0]["record_type"] == "run_meta"
    assert sorted(r["turn_idx"] for r in rows[1:15]) == list(range(14))
    assert len({r["span_id"] for r in rows[1:]}) == 15


def test_skill_budget_and_scaffolds(tmp_path):
    skill = get_onboarding_skill_text()
    assert len(skill.split()) <= 1050
    assert len(skill) / 3.5 <= 1500
    assert len(re.findall(r"\w+|[^\w\s]", skill)) <= 1450
    runner = CliRunner()
    assert runner.invoke(cli, ["onboarding", "show-skill"]).output == skill
    for template in "ABC":
        dest = tmp_path / template
        args = ["onboarding", "init", "--template", template, "--out", str(dest)]
        assert runner.invoke(cli, args).exit_code == 0
        assert list(dest.iterdir()) == [dest / "adapter.py"]
        result = subprocess.run(
            [sys.executable, dest / "adapter.py", "--help"], capture_output=True
        )
        assert result.returncode == 0, result.stderr
        (dest / "adapter.py").write_text("# adapted\n")
        assert runner.invoke(cli, args).exit_code != 0
        assert (dest / "adapter.py").read_text() == "# adapted\n"


def write_records(path, *values):
    path.write_text("".join(json.dumps(v) + "\n" for v in values))


def span(kind, span_id, payload, **fields):
    return {
        "record_type": "span",
        "span_type": kind,
        "run_id": "r",
        "trial_id": "t",
        "span_id": span_id,
        "turn_idx": 0,
        "payload": payload,
        **fields,
    }


def test_verifier_reports_all_four_gates_and_repairs(tmp_path):
    path = tmp_path / "probe.jsonl"
    tool = span(
        "tool_call",
        "tool",
        {"tool_name": "search"},
        status="incomplete",
        parent_span_id="llm",
        started_at="2025-01-02T00:00:00Z",
        ended_at="2025-01-01T00:00:00Z",
    )
    llm = span(
        "llm_call",
        "llm",
        {"messages": [], "response_message": {"content": "ok"}},
        parent_span_id="tool",
        duration_ms=2,
    )
    other = span("retrieval", "lookup", {"query": "q"}, trial_id="other", parent_span_id="tool")
    write_records(path, tool, llm, other)
    report = verify_adapter(trace=tmp_path)
    assert not report.passed
    protocol, completeness, causal, non_invasive = report.gates
    assert [(g.name, g.status) for g in report.gates] == [
        ("protocol", "pass"),
        ("completeness", "fail"),
        ("causal_closure", "fail"),
        ("non_invasive", "skipped"),
    ]
    assert [i.code for i in protocol.issues] == ["MISSING_TRIAL_END"] * 2
    incomplete, usage = completeness.issues
    assert incomplete.code == "INCOMPLETE_SPAN" and incomplete.line_number == 2
    assert incomplete.span_uri == "eval://r/t/turn/0/span/llm"
    assert all(
        word in incomplete.message for word in ["system_prompt", "http_status", incomplete.span_uri]
    )
    assert usage.code == "MISSING_USAGE" and usage.severity == "warning"
    assert sorted(i.code for i in causal.issues) == [
        "CAUSAL_ERROR",
        "CAUSAL_ERROR",
        "MISSING_IS_ERROR",
        "TEMPORAL_ERROR",
        "UNCLOSED_SPAN",
    ]
    assert all(i.fix_hint and i.span_uri and i.line_number for i in causal.issues)
    text = CliRunner().invoke(cli, ["verify-adapter", "--trace", str(path)])
    assert text.exit_code == 1
    assert "[INCOMPLETE_SPAN]" in text.output and "non_invasive SKIP" in text.output
    tool.update(parent_span_id=None, status="ok", ended_at=tool["started_at"])
    tool["payload"]["is_error"] = False
    llm["payload"].update(system_prompt_ref="sha256:" + "0" * 64, http_status=200)
    write_records(path, tool, llm)
    report = verify_adapter(path)
    assert report.passed
    assert {i.code for i in report.gates[1].issues} == {"MISSING_TOOL_IO", "MISSING_USAGE"}


def test_protocol_diagnostics_recover_and_report_empty_trace(tmp_path):
    path = tmp_path / "invalid.jsonl"
    path.write_bytes(b"{\xff}\n{\n{}\n" + b"x" * (16 * 1024 * 1024 + 1) + b"\n")
    report = verify_adapter(path)
    assert not report.passed
    issues = report.gates[0].issues
    assert [i.code for i in issues] == ["PROTOCOL_ERROR"] * 4 + ["EMPTY_TRACE"]
    for n, code in enumerate(
        ["INVALID_UTF8", "MALFORMED_JSON", "SCHEMA_ERROR", "RECORD_TOO_LARGE"]
    ):
        assert code in issues[n].message and issues[n].line_number == n + 1


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def sut(tmp_path):
    # Use a tracked local baseline without committing or changing the source repository.
    root = Path(__file__).resolve().parents[2]
    checkout = tmp_path / "sut"
    subprocess.run(
        ["git", "clone", "--quiet", "--local", "--no-hardlinks", str(root), str(checkout)],
        check=True,
    )
    return checkout


def test_external_python_hook_probe_git_edits_and_ingest(tmp_path, sut):
    trace = tmp_path / "probe.jsonl"
    dest = sut / "eval_adapter"
    (adapter,) = copy_template("B", dest)
    (dest / "my_probe.py").write_text(
        "from pathlib import Path\n"
        "from runpy import run_path\n"
        "sut = Path(__file__).resolve().parents[1]\n"
        "format_trial_uri = run_path(str(sut / 'src/agenteval/protocol/utp.py'))['format_trial_uri']\n"
        "def probe(trace):\n"
        "    return trace.call_tool(format_trial_uri, {'run_id': 'r', 'trial_id': 't'})\n"
    )
    command = shlex.join(
        [
            sys.executable,
            str(adapter),
            "--entry",
            "my_probe:probe",
            "--run-id",
            "r",
            "--trial-id",
            "t",
        ]
    )
    args = [
        "verify-adapter",
        "--adapter-cmd",
        command,
        "--trace-out",
        str(trace),
        "--sut-repo",
        str(sut),
        "--json",
    ]
    runner = CliRunner()
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["probe"]["exit_code"] == 0
    assert report["passed"] and all(g["status"] == "pass" for g in report["gates"])
    assert records(trace)[-1]["final_output"] == "eval://r/t"
    result = runner.invoke(
        cli, ["ingest", str(trace), "--store-dir", str(tmp_path / "store"), "--json"]
    )
    assert result.exit_code == 0 and json.loads(result.output)["diagnostics"] == 0
    with AgentEvalStore(tmp_path / "store") as store:
        (row,) = store.get_trial_spans("r", "t")
        assert store.get_trial("r", "t")["partial"] == 0
        assert store.rehydrate_span_payload(row)["raw_result"] == "eval://r/t"


def test_git_gate_detects_tracked_edits_and_untracked_siblings(tmp_path, sut):
    trace = tmp_path / "trace.jsonl"
    write_records(trace, span("retrieval", "s", {"query": "q"}))
    copy_template("C", sut / "eval_adapter")
    assert verify_adapter(trace, sut_repo=sut).passed
    core = sut / "src/agenteval/__init__.py"
    core.write_text(core.read_text() + "\n# core edit\n")
    (sut / "eval_adapter_old").write_text("outside")
    report = verify_adapter(trace, sut_repo=sut)
    (issue,) = report.gates[-1].issues
    assert issue.code == "INVASIVE_EDIT"
    assert "eval_adapter_old" in issue.message and "src/agenteval/__init__.py" in issue.message
    core.write_bytes(git(sut, "show", "HEAD:src/agenteval/__init__.py").stdout)
    (sut / "eval_adapter_old").unlink()
    git(sut, "mv", "src/agenteval/__init__.py", "eval_adapter/renamed.py")
    (issue,) = verify_adapter(trace, sut_repo=sut).gates[-1].issues
    assert "src/agenteval/__init__.py" in issue.message


def test_probe_requires_fresh_trace_limits_output_and_times_out(tmp_path):
    trace = tmp_path / "trace.jsonl"
    write_records(trace, span("retrieval", "s", {"query": "q"}))
    cmd = shlex.join(
        [sys.executable, "-c", "import sys; print('x'*50000); print('err',file=sys.stderr)"]
    )
    report = verify_adapter(adapter_cmd=cmd, trace_out=trace)
    assert not report.passed and report.probe.exit_code == 0
    assert len(report.probe.stdout) < 9000 and report.probe.stderr == "err\n"
    assert report.gates[0].issues[0].code == "TRACE_NOT_PRODUCED"
    envelope = (
        json.dumps(
            {
                "record_type": "trial_end",
                "run_id": "new",
                "trial_id": "empty",
                "outcome": "UNSCORED",
            }
        )
        + "\n"
    )
    cmd = shlex.join(
        [sys.executable, "-c", f"with open({str(trace)!r}, 'a') as out: out.write({envelope!r})"]
    )
    report = verify_adapter(adapter_cmd=cmd, trace_out=trace)
    assert not report.passed and "EMPTY_TRACE" in report.format_text()
    cmd = shlex.join([sys.executable, "-c", "import time; time.sleep(20)"])
    report = verify_adapter(adapter_cmd=cmd, trace_out=trace, timeout=0.15)
    assert not report.passed and report.probe.timed_out
    cmd = shlex.join(
        [
            sys.executable,
            "-c",
            f"from pathlib import Path; p=Path({str(trace)!r}); p.write_bytes(p.read_bytes()); exit(7)",
        ]
    )
    report = verify_adapter(adapter_cmd=cmd, trace_out=trace)
    assert not report.passed and report.probe.exit_code == 7
    assert all(g.status != "fail" for g in report.gates)


def load_adapter(template, dest):
    (path,) = copy_template(template, dest)
    spec = importlib.util.spec_from_file_location("external_adapter", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_shared_proxy_template_correlates_target_and_merges_only_its_trial(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    sidecar = tmp_path / "sidecar.jsonl"
    write_records(
        sidecar,
        span("retrieval", "a", {"query": "foreign"}, trial_id="another"),
        span("retrieval", "b", {"query": "ours"}),
    )
    adapter = load_adapter("A", tmp_path / "a")
    script = (
        "import os,sys,json; h=json.loads(sys.argv[1]); "
        "assert h['X-AgentEval-Trial-Id']=='t' and h['X-AgentEval-Run-Id']=='r'; "
        "assert os.environ['OPENAI_BASE_URL']=='http://proxy/v1'; "
        "assert os.environ['ANTHROPIC_BASE_URL']=='http://proxy'"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "adapter",
            "--proxy",
            "http://proxy",
            "--capture",
            str(sidecar),
            "--output",
            str(path),
            "--run-id",
            "r",
            "--trial-id",
            "t",
            "--",
            sys.executable,
            "-c",
            script,
            "{headers}",
        ],
    )
    adapter.main()
    assert [r["record_type"] for r in records(path)] == [
        "run_meta",
        "trial_start",
        "span",
        "trial_end",
    ]
    assert spans(path)[0]["payload"]["query"] == "ours" and verify_adapter(path).passed


def test_http_template_preserves_session_and_imports_real_sidecar_events(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    sidecar = tmp_path / "sidecar.jsonl"
    sessions = []

    def service(request):
        body = json.loads(request.content)
        turn = int(request.headers["X-AgentEval-Turn-Idx"])
        sessions.append(body["session_id"])
        with sidecar.open("a") as out:
            record = SpanRecord(
                run_id=request.headers["X-AgentEval-Run-Id"],
                trial_id=request.headers["X-AgentEval-Trial-Id"],
                turn_idx=turn,
                span_type="retrieval",
                span_id=f"s{turn}",
                payload={"query": body["message"]},
            )
            out.write(record.model_dump_json() + "\n")
        if turn == 0:
            return httpx.Response(200, json={"session_id": "assigned"})
        if turn == 1:
            return httpx.Response(
                200,
                content=sse({"session_id": "resumed"}),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json={"reply": "done"})

    adapter = load_adapter("C", tmp_path / "c")
    service_client = httpx.Client(transport=httpx.MockTransport(service))
    monkeypatch.setattr(httpx, "Client", lambda: service_client)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "adapter",
            "--url",
            "http://local/service",
            "--output",
            str(path),
            "--message",
            "one",
            "--message",
            "two",
            "--message",
            "three",
            "--session-id",
            "initial",
            "--sidecar",
            str(sidecar),
        ],
    )
    adapter.main()
    assert sessions == ["initial", "assigned", "resumed"]
    assert [s["payload"]["query"] for s in spans(path)] == ["one", "two", "three"]
    assert records(path)[-1]["final_output"] == {"reply": "done"}
    assert verify_adapter(path).passed


async def test_upload_passthrough_preserves_target_and_compressed_response_bytes(tmp_path):
    first_read = asyncio.Event()
    encoded = gzip.compress(b'{"model":"served","choices":[{"message":{"content":"ok"}}]}')
    first = b'{"model":"m","messages":'

    async def upload():
        yield first
        await asyncio.wait_for(first_read.wait(), timeout=2)
        yield b"[]}"

    async def handle(request):
        chunks = request.stream()
        assert await anext(chunks) == first
        first_read.set()
        assert b"".join([chunk async for chunk in chunks]) == b"[]}"
        assert request.scope["raw_path"] == b"/base/deployment%2Fone/chat/completions"
        assert request.scope["query_string"] == b"v=1&v=2"
        return Response(encoded, headers={"Content-Encoding": "gzip"})

    async with proxy(tmp_path, upstream(handle), allow_upstream_header=True) as (_, client):
        async with client.stream(
            "POST",
            "/deployment%2Fone/chat/completions?v=1&v=2",
            headers={"X-AgentEval-Upstream": "http://provider/base"},
            content=upload(),
        ) as response:
            assert b"".join([chunk async for chunk in response.aiter_raw()]) == encoded
    (call,) = spans(tmp_path / "trace.jsonl")
    assert call["payload"]["messages"] == []
    assert call["payload"]["response_message"] == {"content": "ok"}


@pytest.mark.parametrize(
    ("path", "terminal", "status"),
    [
        ("/v1/responses", "response.completed", "ok"),
        ("/v1/responses", "response.incomplete", "incomplete"),
        ("/v1/responses", "response.failed", "error"),
        ("/v1/messages", "error", "error"),
    ],
)
async def test_terminal_stream_snapshot_usage_and_provider_error(tmp_path, path, terminal, status):
    error = {"type": "overloaded", "message": "busy"}
    snapshot = {
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "final"}]}],
        "model": "observed",
        "usage": {"input_tokens": 2},
    }
    if status == "error":
        snapshot["error"] = error
    data = {"response": snapshot} if terminal.startswith("response.") else {"error": error}

    async def handle(request):
        return Response(sse(data, event=terminal), media_type="text/event-stream")

    async with proxy(tmp_path, upstream(handle)) as (_, client):
        result = await client.post(path, json={})
        assert result.status_code == 200 and result.content == sse(data, event=terminal)
    (call,) = spans(tmp_path / "trace.jsonl")
    p = call["payload"]
    assert call["status"] == status and p["response_received"]
    assert p["ttft_ms"] is None
    assert p["raw_error"] == (error if status == "error" else None)
    if "response" in data:
        assert p["response_message"]["content"] == "final"
        assert p["response_model"] == "observed" and p["input_tokens"] == 2


async def test_real_httpx_connection_failure(tmp_path):
    # A missing local Unix socket exercises HTTPX/httpcore without reserving a TCP port.
    transport = httpx.AsyncHTTPTransport(uds=str(tmp_path / "absent.sock"))
    async with proxy(tmp_path, transport) as (_, client):
        response = await client.post("/v1/responses", json={"input": "probe"})
        assert response.status_code == 502
    (call,) = spans(tmp_path / "trace.jsonl")
    p = call["payload"]
    assert call["status"] == "error" and p["raw_error"] and p["response_received"] is False
    assert p["http_status"] is None and p["messages"] == [{"role": "user", "content": "probe"}]
