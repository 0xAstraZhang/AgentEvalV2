"""Redaction of credential-bearing headers, structured values, and free text."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from .utp import canonical_json

MASK = "[REDACTED]"
_HEADERS = (
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "cookie",
    "set-cookie",
    "x-auth-token",
)
_SECRETS = re.compile(
    r"\b(?:sk-(?:(?:proj|ant)-)?[A-Za-z0-9_-]{8,}|AKIA[0-9A-Z]{16}\b"
    r"|(?:ghp_|github_pat_)[A-Za-z0-9_]{8,}|xox[baprs]-[A-Za-z0-9-]+)"
    r"|\b(?i:bearer)[ \t]+[A-Za-z0-9._~+/=-]+"
)
_ASSIGNMENT = re.compile(
    r"""(?i)(\b(?:api[_-]?key|password|secret)\s*=\s*)(?:"[^"]*"|'[^']*'|[^\s&;,]+)"""
)
_SECRET_KEYS = {
    "api_key",
    "apikey",
    "password",
    "secret",
    "access_token",
    "refresh_token",
    "client_secret",
    "token",
}


class RedactionConfig(BaseModel):
    enabled: bool = True
    header_names: tuple[str, ...] = _HEADERS
    custom_patterns: list[str] = Field(default_factory=list)
    use_default_patterns: bool = True


class Redactor:
    def __init__(self, config: RedactionConfig | None = None):
        self.config = config or RedactionConfig()
        self._headers = {name.casefold() for name in self.config.header_names}
        self._patterns = [re.compile(pattern) for pattern in self.config.custom_patterns]

    def redact_text(self, text: str) -> str:
        if self.config.enabled:
            if self.config.use_default_patterns:
                text = _SECRETS.sub(MASK, text)
                text = _ASSIGNMENT.sub(r"\g<1>" + MASK, text)
            for pattern in self._patterns:
                text = pattern.sub(MASK, text)
        return text

    def redact_headers(self, headers: Mapping[str, str]) -> dict[str, str]:
        return {
            key: MASK
            if self.config.enabled and key.casefold() in self._headers
            else self.redact_text(value)
            for key, value in headers.items()
        }

    def redact_value(self, value: Any) -> Any:
        if not self.config.enabled:
            return value
        if isinstance(value, str):
            # Tool arguments and explicit blobs can carry JSON inside a wire string.
            if value.lstrip().startswith(("{", "[")):
                try:
                    structured = json.loads(value)
                except (ValueError, RecursionError):
                    pass
                else:
                    clean = self.redact_value(structured)
                    return value if clean == structured else canonical_json(clean)
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_value(item) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                name = key.casefold()
                sensitive = name in self._headers or (
                    self.config.use_default_patterns and name.replace("-", "_") in _SECRET_KEYS
                )
                result[key] = (
                    MASK if sensitive and isinstance(item, str) else self.redact_value(item)
                )
            return result
        return value
