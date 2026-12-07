"""Workspace and Virgo session checkpoint snapshot, restore, and path relocation."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from .schema import TaskWorkspace

CHECKPOINT_META = "checkpoint_meta.json"


def _copy_tree(src: Path, dst: Path) -> None:
    if dst.exists() or dst.is_symlink():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, symlinks=True)


def _replace_prefixes(value: Any, replacements: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        updated = value
        for old, new in replacements:
            if old and old != new and old in updated:
                updated = updated.replace(old, new)
        return updated
    if isinstance(value, list):
        return [_replace_prefixes(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            _replace_prefixes(k, replacements) if isinstance(k, str) else k: _replace_prefixes(
                v, replacements
            )
            for k, v in value.items()
        }
    return value


def _relocate_jsonl(path: Path, replacements: list[tuple[str, str]]) -> None:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[str] = []
    changed = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            out.append(line)
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            out.append(line)
            continue
        updated = _replace_prefixes(obj, replacements)
        if updated != obj:
            changed = True
            out.append(json.dumps(updated, ensure_ascii=False))
        else:
            out.append(line)
    if changed:
        path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _relocate_json(path: Path, replacements: list[tuple[str, str]]) -> None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    updated = _replace_prefixes(obj, replacements)
    if updated != obj:
        path.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def snapshot_checkpoint(ws: TaskWorkspace, dest: Path, meta: dict[str, Any]) -> Path:
    """Persist workspace + eval_artifacts snapshot and JSON metadata.

    Strictly excludes ``ws.virgo_home`` so credentials (``auth.json``) are never saved.
    """
    dest.mkdir(parents=True, exist_ok=True)
    _copy_tree(ws.workspace, dest / "workspace")
    _copy_tree(ws.eval_artifacts, dest / "eval_artifacts")
    if ws.outside_dir.is_dir() and any(ws.outside_dir.iterdir()):
        _copy_tree(ws.outside_dir, dest / "outside")
    payload = {
        **meta,
        "old_root": str(ws.root),
        "old_root_resolved": str(ws.root.resolve()),
    }
    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    (dest / CHECKPOINT_META).write_text(encoded, encoding="utf-8")
    return dest


def load_checkpoint_meta(src: Path) -> dict[str, Any]:
    meta_path = src / CHECKPOINT_META
    if not meta_path.is_file():
        raise FileNotFoundError(f"Missing checkpoint metadata: {meta_path}")
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid checkpoint metadata in {meta_path}")
    return data


def update_checkpoint_meta(dest: Path, updates: dict[str, Any]) -> dict[str, Any]:
    meta = load_checkpoint_meta(dest)
    meta.update(updates)
    (dest / CHECKPOINT_META).write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return meta


def restore_checkpoint(src: Path, ws: TaskWorkspace, *, relocate: bool) -> dict[str, Any]:
    """Restore workspace + eval_artifacts from ``src`` into ``ws``.

    When ``relocate`` is True (loading a persisted checkpoint into a different temp root),
    rewrites ``old_root`` path references inside session JSONL and workspace metadata files.
    """
    meta = load_checkpoint_meta(src)
    _copy_tree(src / "workspace", ws.workspace)
    _copy_tree(src / "eval_artifacts", ws.eval_artifacts)
    if (src / "outside").is_dir():
        _copy_tree(src / "outside", ws.outside_dir)

    if not relocate:
        return meta

    old_resolved = str(meta.get("old_root_resolved") or "")
    old_raw = str(meta.get("old_root") or "")
    new_resolved = str(ws.root.resolve())
    new_raw = str(ws.root)

    pairs: list[tuple[str, str]] = []
    if old_resolved and old_resolved != new_resolved:
        pairs.append((old_resolved, new_resolved))
    if old_raw and old_raw != new_raw and old_raw != old_resolved:
        pairs.append((old_raw, new_raw))
    # Longer prefixes first so `/private/var/...` is replaced before `/var/...`.
    pairs.sort(key=lambda item: len(item[0]), reverse=True)

    if pairs:
        for jsonl in ws.eval_artifacts.rglob("*.jsonl"):
            if jsonl.is_file() and not jsonl.is_symlink():
                _relocate_jsonl(jsonl, pairs)
        for meta_file in ws.eval_artifacts.rglob(".workspace.json"):
            if meta_file.is_file() and not meta_file.is_symlink():
                _relocate_json(meta_file, pairs)
        if "state" in meta:
            meta = {**meta, "state": _replace_prefixes(meta["state"], pairs)}
    return meta
