"""Translate provider wire events into UTP fields without depending on provider SDKs."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Literal

Protocol = Literal["chat", "responses", "anthropic"]


def protocol_for(method: str, path: str, provider: str) -> Protocol | None:
    path = path.rstrip("/")
    if method == "POST":
        if provider != "anthropic" and path.endswith("/chat/completions"):
            return "chat"
        if provider != "anthropic" and path.endswith("/responses"):
            return "responses"
        if provider != "openai" and path.endswith("/messages"):
            return "anthropic"
    return None


def json_body(body: bytes | bytearray):
    try:
        return json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return None


def _obj(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _text(content):
    if isinstance(content, str):
        return content
    parts = [b["text"] for b in _items(content) if isinstance(b.get("text"), str)]
    return "\n\n".join(parts) if parts else None


def request_fields(protocol: Protocol, data: dict) -> dict:
    messages = data.get("messages")
    system = None
    if protocol == "responses":
        items = data.get("input")
        messages = [{"role": "user", "content": items}] if isinstance(items, str) else items
        system = _text(data.get("instructions"))
    elif protocol == "anthropic":
        system = _text(data.get("system"))
    if system is None and protocol != "anthropic":
        parts = [
            text
            for m in _items(messages)
            if m.get("role") in ("system", "developer")
            and (text := _text(m.get("content"))) is not None
        ]
        system = "\n\n".join(parts) if parts else None
    sampling = (
        "temperature top_p top_k max_tokens max_completion_tokens max_output_tokens seed "
        "reasoning_effort reasoning thinking stop stop_sequences frequency_penalty "
        "presence_penalty n logprobs top_logprobs logit_bias response_format text "
        "tool_choice parallel_tool_calls service_tier truncation"
    ).split()
    return {
        "model": data.get("model") if isinstance(data.get("model"), str) else None,
        "messages": messages
        if isinstance(messages, list) and all(isinstance(m, dict) for m in messages)
        else None,
        "system_prompt": system,
        "tools_schema": data.get("tools", data.get("functions")),
        "sampling_params": {key: data[key] for key in sampling if key in data},
    }


def _usage(protocol: Protocol, value) -> dict:
    u = _obj(value)
    if protocol == "anthropic":
        fields = {
            "input_tokens": u.get("input_tokens"),
            "output_tokens": u.get("output_tokens"),
            "cached_input_tokens": u.get("cache_read_input_tokens"),
            "cache_write_tokens": u.get("cache_creation_input_tokens"),
        }
    else:
        inputs, outputs = (
            ("prompt_tokens", "completion_tokens")
            if protocol == "chat"
            else ("input_tokens", "output_tokens")
        )
        fields = {
            "input_tokens": u.get(inputs),
            "output_tokens": u.get(outputs),
            "cached_input_tokens": _obj(u.get(inputs + "_details")).get("cached_tokens"),
            "reasoning_tokens": _obj(u.get(outputs + "_details")).get("reasoning_tokens"),
        }
    return {k: v for k, v in fields.items() if type(v) is int and v >= 0}


def _tool(call_id, name, arguments):
    return {"type": "function", "id": call_id, "function": {"name": name, "arguments": arguments}}


def _message(parts, thoughts, tools):
    message = {"role": "assistant"}
    if parts:
        message["content"] = "".join(parts)
    if thoughts:
        message["reasoning_content"] = "".join(thoughts)
    if tools:
        message["tool_calls"] = tools
    return message


def _blocks_message(protocol, blocks):
    parts, thoughts, tools = [], [], []
    for block in _items(blocks):
        kind = block.get("type")
        if kind == "message":
            parts.extend(
                b["text"] for b in _items(block.get("content")) if isinstance(b.get("text"), str)
            )
        elif kind == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif kind == "thinking" and isinstance(block.get("thinking"), str):
            thoughts.append(block["thinking"])
        elif kind == "reasoning":
            for field in ("summary", "content"):
                thoughts.extend(
                    b["text"] for b in _items(block.get(field)) if isinstance(b.get("text"), str)
                )
        elif kind == "function_call":
            tools.append(
                _tool(
                    block.get("call_id", block.get("id")), block.get("name"), block.get("arguments")
                )
            )
        elif kind == "tool_use":
            tools.append(_tool(block.get("id"), block.get("name"), block.get("input")))
    message = _message(parts, thoughts, tools)
    # Keep provider-specific blocks (citations, refusal, encrypted reasoning, etc.) intact.
    message["output" if protocol == "responses" else "content_blocks"] = blocks
    return message


def _error(value):
    return value if isinstance(value, (str, dict)) else json.dumps(value, ensure_ascii=False)


def response_fields(protocol: Protocol, data: dict) -> dict:
    fields = _usage(protocol, data.get("usage"))
    if isinstance(data.get("model"), str):
        fields["response_model"] = data["model"]
    if data.get("error") is not None:
        fields["raw_error"] = _error(data["error"])
    if protocol == "chat":
        choices = _items(data.get("choices"))
        if choices and isinstance(choices[0].get("message"), dict):
            fields["response_message"] = choices[0]["message"]
    else:
        blocks = data.get("output" if protocol == "responses" else "content")
        if isinstance(blocks, list):
            fields["response_message"] = _blocks_message(protocol, blocks)
    return fields


_LINE_END = re.compile(rb"\r\n|[\r\n]")


class SSEFrames:
    """Frame data independently of UTF-8, CRLF, and HTTP chunk boundaries."""

    def __init__(self, dispatch: Callable[[str, bytes], None]):
        self.dispatch = dispatch
        self.line = bytearray()
        self.data: list[bytes] = []
        self.event = ""
        self.after_cr = False

    def _line(self):
        line = bytes(self.line)
        self.line.clear()
        if not line:
            if self.data:
                self.dispatch(self.event, b"\n".join(self.data))
            self.data.clear()
            self.event = ""
        else:
            field, _, value = line.partition(b":")
            value = value.removeprefix(b" ")
            if field == b"data":
                self.data.append(value)
            elif field == b"event":
                self.event = value.decode(errors="replace")

    def feed(self, chunk: bytes):
        if not chunk:
            return
        start = int(self.after_cr and chunk.startswith(b"\n"))
        self.after_cr = chunk.endswith(b"\r")
        for match in _LINE_END.finditer(chunk, start):
            self.line.extend(chunk[start : match.start()])
            self._line()
            start = match.end()
        self.line.extend(chunk[start:])

    def finish(self):
        if self.line:
            self._line()
        self._line()


class ResponseCapture:
    def __init__(self, protocol: Protocol, content_type: str, status: int, started: float):
        self.protocol = protocol
        self.started = started
        self.http_error = status >= 400
        self.sse = (
            SSEFrames(self._event)
            if (
                not self.http_error
                and content_type.partition(";")[0].strip().lower() == "text/event-stream"
            )
            else None
        )
        self.body = bytearray()
        self.fields = {}
        self.parts: list[str] = []
        self.thoughts: list[str] = []
        self.tools: dict[int, dict] = {}
        self.arguments: dict[int, list[str]] = {}
        self.item_indices: dict[str, int] = {}
        self.terminal_status = None

    def feed(self, chunk: bytes, arrived: float):
        self.arrived = arrived
        if self.sse:
            self.sse.feed(chunk)
        else:
            self.body.extend(chunk)

    def _first(self):
        if "ttft_ms" not in self.fields:
            self.fields["ttft_ms"] = (self.arrived - self.started) * 1000

    def _append(self, dest, value):
        if isinstance(value, str) and value:
            self._first()
            dest.append(value)

    def _call(self, index, call_id=None, name=None, args=None):
        if type(index) is not int:
            return
        self._first()
        tool = self.tools.setdefault(index, _tool(None, None, None))
        if call_id is not None:
            tool["id"] = call_id
        if name is not None:
            tool["function"]["name"] = name
        if isinstance(args, str):
            self.arguments.setdefault(index, []).append(args)

    def _chat(self, event):
        if isinstance(event.get("model"), str):
            self.fields["response_model"] = event["model"]
        self.fields.update(_usage("chat", event.get("usage")))
        choices = _items(event.get("choices"))
        for choice in choices:
            if choice.get("index", 0) != 0:
                continue
            delta = _obj(choice.get("delta"))
            self._append(self.parts, delta.get("content"))
            self._append(self.thoughts, delta.get("reasoning_content") or delta.get("reasoning"))
            for tool in _items(delta.get("tool_calls")):
                func = _obj(tool.get("function"))
                if not (
                    tool.get("id") or tool.get("type") or func.get("name") or func.get("arguments")
                ):
                    continue
                self._call(
                    tool.get("index", 0), tool.get("id"), func.get("name"), func.get("arguments")
                )
            break

    def _responses(self, kind, event):
        if kind == "response.output_text.delta":
            self._append(self.parts, event.get("delta"))
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            self._append(self.thoughts, event.get("delta"))
        elif kind == "response.output_item.added":
            item = _obj(event.get("item"))
            if item.get("type") == "function_call":
                index = event.get("output_index", len(self.tools))
                if isinstance(item.get("id"), str):
                    self.item_indices[item["id"]] = index
                self._call(
                    index,
                    item.get("call_id", item.get("id")),
                    item.get("name"),
                    item.get("arguments"),
                )
        elif kind == "response.function_call_arguments.delta":
            index = event.get("output_index")
            if index is None and isinstance(event.get("item_id"), str):
                index = self.item_indices.get(event["item_id"])
            self._call(index, args=event.get("delta"))
        elif kind in (
            "response.created",
            "response.completed",
            "response.incomplete",
            "response.failed",
        ):
            fields = response_fields("responses", _obj(event.get("response")))
            if kind == "response.created":
                fields.pop("response_message", None)
            self.fields.update(fields)
            if kind == "response.failed":
                self.terminal_status = "error"
            elif kind == "response.incomplete":
                self.terminal_status = "incomplete"

    def _anthropic(self, kind, event):
        if kind == "message_start":
            fields = response_fields("anthropic", _obj(event.get("message")))
            fields.pop("response_message", None)
            self.fields.update(fields)
        elif kind == "message_delta":
            self.fields.update(_usage("anthropic", event.get("usage")))
        elif kind == "content_block_start":
            block = _obj(event.get("content_block"))
            index = event.get("index", 0)
            if block.get("type") == "tool_use" and type(index) is int:
                self.tools[index] = _tool(block.get("id"), block.get("name"), block.get("input"))
            for dest, field in ((self.parts, "text"), (self.thoughts, "thinking")):
                if isinstance(block.get(field), str) and block[field]:
                    dest.append(block[field])
        elif kind == "content_block_delta":
            self._first()
            delta = _obj(event.get("delta"))
            index = event.get("index", 0)
            if delta.get("type") == "input_json_delta" and type(index) is int:
                if isinstance(delta.get("partial_json"), str):
                    self.arguments.setdefault(index, []).append(delta["partial_json"])
            else:
                self._append(self.parts, delta.get("text"))
                self._append(self.thoughts, delta.get("thinking"))

    def _event(self, event_name, raw):
        event = json_body(raw)
        if not isinstance(event, dict):
            return
        kind = event.get("type", event_name)
        if kind == "error" or event.get("error") is not None:
            self.fields["raw_error"] = _error(event.get("error", event))
            self.terminal_status = "error"
        elif self.protocol == "chat":
            self._chat(event)
        elif self.protocol == "responses":
            self._responses(kind, event)
        else:
            self._anthropic(kind, event)

    def finish(self, complete: bool) -> dict:
        if not self.sse:
            data = json_body(self.body)
            if self.http_error:
                return {
                    "raw_error": data
                    if isinstance(data, dict)
                    else self.body.decode(errors="replace")
                }
            if isinstance(data, dict):
                if data.get("error") is not None:
                    self.terminal_status = "error"
                if self.protocol == "responses" and data.get("status") in ("incomplete", "failed"):
                    self.terminal_status = "error" if data["status"] == "failed" else "incomplete"
                return response_fields(self.protocol, data)
            return {}
        if complete:
            self.sse.finish()
        for index, pieces in self.arguments.items():
            if index in self.tools:
                arguments = "".join(pieces)
                if self.protocol == "anthropic":
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        pass  # Preserve the partial input on disconnect.
                self.tools[index]["function"]["arguments"] = arguments
        tools = [self.tools[i] for i in sorted(self.tools)]
        if self.parts or self.thoughts or tools:
            final = self.fields.get("response_message", {})
            self.fields["response_message"] = _message(self.parts, self.thoughts, tools) | final
        return self.fields
