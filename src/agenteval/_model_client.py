"""Provider envelopes shared by the simulator and rubric judge."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    provider: Literal["openai", "anthropic"] = "openai"
    model: str = "gpt-4o-mini"
    base_url: str | None = None
    api_key: str | None = Field(default=None, repr=False)
    api_key_env: str | None = None
    timeout_seconds: float = Field(default=60.0, gt=0)


@dataclass
class Completion:
    text: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cost_usd: float | None


async def complete(
    config: ModelConfig,
    system: str,
    prompt: str,
    *,
    temperature=0.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Completion:
    anthropic = config.provider == "anthropic"
    base = (config.base_url or f"https://api.{config.provider}.com").rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    key = config.api_key or os.getenv(config.api_key_env or f"{config.provider.upper()}_API_KEY")
    messages = [{"role": "user", "content": prompt}]
    body = dict(model=config.model, temperature=temperature, messages=messages)
    if anthropic:
        path = "/messages"
        body.update(system=system, max_tokens=4096)
        headers = {"anthropic-version": "2023-06-01"}
        if key:
            headers["x-api-key"] = key
    else:
        path = "/chat/completions"
        messages.insert(0, {"role": "system", "content": system})
        body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(transport=transport, timeout=config.timeout_seconds) as client:
        response = await client.post(base + path, json=body, headers=headers)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Expected a provider JSON object")
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        raise ValueError("Expected a provider usage object")
    if anthropic:
        content = "".join(part["text"] for part in data["content"] if part["type"] == "text")
        inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
    else:
        content = data["choices"][0]["message"]["content"]
        inputs, outputs = usage.get("prompt_tokens"), usage.get("completion_tokens")
    total = usage.get("total_tokens")
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    return Completion(
        content,
        data.get("model") or config.model,
        inputs,
        outputs,
        total,
        usage.get("cost_usd", data.get("cost_usd")),
    )
