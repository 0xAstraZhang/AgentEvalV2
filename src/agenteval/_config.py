"""File-based configuration and trusted local Python entrypoints."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path

import yaml


def read_config(path: Path):
    with path.open(encoding="utf-8") as stream:
        if path.suffix.lower() == ".json":
            return json.load(stream)
        try:
            return yaml.safe_load(stream)
        except yaml.YAMLError as exc:
            raise ValueError(f"Invalid YAML in {path}: {exc.problem}") from exc


def resolve_entrypoint(entrypoint: str, directory: Path) -> str:
    module, sep, name = entrypoint.rpartition(":")
    if not sep or not module or not name.isidentifier():
        raise ValueError(f"Expected module:function or file.py:function, got {entrypoint!r}")
    if module.endswith(".py"):
        module = str((directory / module).resolve())
    return f"{module}:{name}"


def load_callable(entrypoint: str) -> Callable:
    module, name = resolve_entrypoint(entrypoint, Path.cwd()).rsplit(":", 1)
    if module.endswith(".py"):
        key = "_agenteval_" + hashlib.sha256(module.encode()).hexdigest()
        if key not in sys.modules:
            spec = importlib.util.spec_from_file_location(key, module)
            loaded = importlib.util.module_from_spec(spec)
            sys.modules[key] = loaded
            try:
                spec.loader.exec_module(loaded)
            except BaseException:
                del sys.modules[key]
                raise
        loaded = sys.modules[key]
    else:
        loaded = importlib.import_module(module)
    fn = getattr(loaded, name, None)
    if not callable(fn):
        raise ValueError(f"Entrypoint is not callable: {entrypoint}")
    return fn
