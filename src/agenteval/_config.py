"""File-based configuration and fixed global store directory resolution."""

from __future__ import annotations

import json
import os
from pathlib import Path

import yaml

STORE_DIR_ENV = "AGENTEVAL_STORE_DIR"


def default_store_dir() -> Path:
    """Return the fixed user-global store directory (~/.agenteval)."""
    return (Path.home() / ".agenteval").resolve()


def resolve_store_dir(store_dir: Path | str | None = None) -> Path:
    """Resolve an explicit, env-configured, or default global store directory."""
    if store_dir is not None and str(store_dir).strip():
        return Path(store_dir).expanduser().resolve()
    env_value = os.environ.get(STORE_DIR_ENV, "").strip()
    if env_value:
        return Path(env_value).expanduser().resolve()
    return default_store_dir()


def read_config(path: Path):
    with path.open(encoding="utf-8") as stream:
        if path.suffix.lower() == ".json":
            return json.load(stream)
        try:
            return yaml.safe_load(stream)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in {path}: {exc.problem}") from exc
