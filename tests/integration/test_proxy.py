"""Behavior at the ASGI proxy and single-layer trajectory recording boundaries."""

import asyncio
import gzip
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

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
            default_trajectory_id="t",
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
        "x-AGENTeval-trajectory-ID": "group",
        "X-AgentEval-Parent-Span-Id": "parent",
        "Authorization": "Bearer credential",
        "X-AgentEval-Upstream": "http://ignored",
    }
    path = tmp_path / "trace.jsonl"
    redactor = Redactor(RedactionConfig(custom_patterns=["INTERNAL"]))
    async with proxy(
        tmp_path, upstream(handle), store_dir=tmp_path / "store", redactor=redactor
    ) as (_, client):
        assert (await client.get("/health")).json() == {"status": "ok"}
        assert (await client.get("/v1/models?q=a%2Fb")).content == b"models"
        client.cookies.clear()
        assert not path.exists()
        for i, expected in enumerate([429, 500, 200, 200, 200]):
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
    assert [r["record_type"] for r in records(path)] == ["trajectory_start"] + ["span"] * 5
    calls = spans(path)
    assert [s["turn_idx"] for s in calls] == [0, 1, 2, 10, 11]
    assert [s["payload"]["retry_attempt"] for s in calls] == [0, 1, 2, 6, 0]
    assert [s["status"] for s in calls] == ["error", "error", "ok", "ok", "ok"]
    assert all((s["trajectory_id"], s["parent_span_id"]) == ("group", "parent") for s in calls)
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
        stored = store.get_trajectory_spans("group")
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
    assert rows[0]["record_type"] == "trajectory_start"
    assert sorted(r["turn_idx"] for r in rows[1:15]) == list(range(14))
    assert len({r["span_id"] for r in rows[1:]}) == 15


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
    transport = httpx.AsyncHTTPTransport(uds=str(tmp_path / "absent.sock"))
    async with proxy(tmp_path, transport) as (_, client):
        response = await client.post("/v1/responses", json={"input": "probe"})
        assert response.status_code == 502
    (call,) = spans(tmp_path / "trace.jsonl")
    p = call["payload"]
    assert call["status"] == "error" and p["raw_error"] and p["response_received"] is False
    assert p["http_status"] is None and p["messages"] == [{"role": "user", "content": "probe"}]
