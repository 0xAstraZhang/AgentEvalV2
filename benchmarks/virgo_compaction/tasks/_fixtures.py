"""Deterministic procedural fixture and payload generators for benchmarks/virgo_compaction.

All generators use fixed seeds and buffered string joins so even 1M-scale workspaces
(~3-4 MB of realistic code, ADRs, logs, and Git history) materialize in <150ms without
committing large blobs to Git.
"""

from __future__ import annotations

import random
import subprocess
from collections.abc import Mapping
from pathlib import Path

from ..schema import StepSpec, TaskWorkspace

_SERVICES = (
    "ingress-gw",
    "ledger-core",
    "quota-keeper",
    "billing-sync",
    "dispatch-hub",
    "shard-router",
    "policy-eval",
    "audit-sink",
)
_REGIONS = ("us-east-1", "eu-central-1", "ap-southeast-1", "us-west-2")
_OPS = ("authorize", "settle", "reconcile", "checkpoint", "hydrate", "dispatch", "verify")


def write_files(root: Path, files: Mapping[str, str | bytes]) -> None:
    """Write text or binary fixture files relative to ``root``."""
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)


def sha256_map(workspace: Path, relpaths: tuple[str, ...]) -> dict[str, str]:
    return {rel: TaskWorkspace.sha256(workspace / rel) for rel in relpaths}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2026-03-10T10:00:00Z",
            "GIT_COMMITTER_DATE": "2026-03-10T10:00:00Z",
        },
    ).stdout.strip()


def init_repo(repo: Path) -> None:
    git(repo, "init", "--template=", "--initial-branch=main", "--object-format=sha1")
    git(repo, "config", "user.name", "Fixture Maintainer")
    git(repo, "config", "user.email", "maintainer@example.invalid")


def commit_snapshot(
    repo: Path, message: str, parent: str | None = None, *, date: str = "2026-03-10T10:00:00Z"
) -> str:
    git(repo, "add", "--all")
    tree = git(repo, "write-tree")
    parents = ["-p", parent] if parent else []
    sha = subprocess.run(
        ["git", "-C", str(repo), "commit-tree", tree, *parents, "-m", message],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_DATE": date,
        },
    ).stdout.strip()
    git(repo, "update-ref", "refs/heads/main", sha)
    return sha


def make_telemetry_shard(
    *,
    seed: int,
    shard_label: str,
    target_bytes: int,
    embedded_lines: Mapping[float, str] | None = None,
) -> str:
    """Generate a realistic ASCII service telemetry log of roughly ``target_bytes`` (<48KB safe)."""
    rng = random.Random(seed)
    embedded = dict(embedded_lines or {})
    # Average line ~115 bytes; compute line count capped below Virgo's 2000-line read limit.
    line_count = max(12, min(1600, target_bytes // 115))
    inserts: dict[int, str] = {}
    for frac, text in embedded.items():
        idx = max(1, min(line_count - 2, int(line_count * frac)))
        while idx in inserts and idx < line_count - 1:
            idx += 1
        inserts[idx] = text

    lines: list[str] = [f"# TELEMETRY SHARD {shard_label} | format=v2 | schema=ops-event"]
    for i in range(line_count):
        if i in inserts:
            lines.append(inserts[i])
            continue
        svc = _SERVICES[(i + seed) % len(_SERVICES)]
        reg = _REGIONS[(i * 3 + seed) % len(_REGIONS)]
        op = _OPS[(i * 5 + seed) % len(_OPS)]
        lat = rng.randint(4, 185)
        batch = 10000 + ((seed * 97 + i * 31) % 89999)
        lines.append(
            f"2026-03-10T{(i // 60) % 24:02d}:{i % 60:02d}:{(i * 7) % 60:02d}Z "
            f"level=INFO shard={shard_label} svc={svc} region={reg} op={op} "
            f"batch=B{batch} latency_ms={lat} status=200 ok=true"
        )
    return "\n".join(lines) + "\n"


def make_cjk_incident_shard(
    *,
    seed: int,
    shard_label: str,
    target_chars: int,
    embedded_lines: Mapping[float, str] | None = None,
) -> str:
    """Generate realistic bilingual Chinese/English SRE incident logs (~1.5 chars/tok CJK)."""
    rng = random.Random(seed)
    embedded = dict(embedded_lines or {})
    # Each line ~68 chars (~35-42 CJK+ASCII tokens).
    line_count = max(12, min(1400, target_chars // 68))
    inserts: dict[int, str] = {}
    for frac, text in embedded.items():
        idx = max(1, min(line_count - 2, int(line_count * frac)))
        while idx in inserts and idx < line_count - 1:
            idx += 1
        inserts[idx] = text

    events = (
        "网关健康检查通过，队列水位平稳",
        "结算流水对账一致，未发现滞留订单",
        "分片副本心跳正常，延迟处于基线区间",
        "缓存预热批次完成，命中率符合预期",
        "审计日志落盘成功，校验和匹配无误",
    )
    lines: list[str] = [f"# 巡检日志分片 {shard_label} | 环境=prod-cn | 协议=v3"]
    for i in range(line_count):
        if i in inserts:
            lines.append(inserts[i])
            continue
        svc = _SERVICES[(i + seed) % len(_SERVICES)]
        msg = events[(i * 3 + seed) % len(events)]
        lat = rng.randint(6, 140)
        lines.append(
            f"[2026-03-10 {(i // 60) % 24:02d}:{i % 60:02d}:{(i * 11) % 60:02d}] "
            f"分片={shard_label} 服务={svc} 状态=NORMAL 耗时={lat}ms 说明={msg} 序号={i:04d}"
        )
    return "\n".join(lines) + "\n"


def make_adr_or_module_doc(
    *,
    seed: int,
    title: str,
    target_bytes: int,
    embedded_sections: Mapping[float, str] | None = None,
) -> str:
    """Generate a realistic technical ADR / architecture notes Markdown document."""
    rng = random.Random(seed)
    sections = dict(embedded_sections or {})
    para_count = max(6, target_bytes // 340)
    inserts: dict[int, str] = {}
    for frac, text in sections.items():
        idx = max(1, min(para_count - 1, int(para_count * frac)))
        while idx in inserts and idx < para_count:
            idx += 1
        inserts[idx] = text

    blocks: list[str] = [f"# {title}\n"]
    for i in range(para_count):
        if i in inserts:
            blocks.append(inserts[i])
            continue
        svc = _SERVICES[(i + seed) % len(_SERVICES)]
        reg = _REGIONS[(i + seed * 2) % len(_REGIONS)]
        rev = rng.randint(100, 999)
        blocks.append(
            f"## Review Note {i:03d} ({svc} / {reg})\n"
            f"Routine operational review revision R{rev}: verified connection pool sizing, "
            f"TLS certificate rotation calendar, structured metric cardinality bounds, and "
            f"graceful shutdown drain windows for `{svc}` in `{reg}`. No change to binding "
            f"application semantics; standard rollout guardrails remain active for release wave "
            f"W{i % 12:02d} (checkpoint hash {rng.randrange(16**8):08x}).\n"
        )
    return "\n".join(blocks)


def make_stream_stage_step(
    *,
    stage_label: str,
    instruction: str,
    seed: int,
    target_tokens: int,
    embedded_blocks: Mapping[float, str] | None = None,
    cjk: bool = False,
) -> StepSpec:
    """Build a staged prompt delivering roughly ``target_tokens`` of realistic log/audit context.

    Prompts >32KB are automatically piped via stdin by ``runner.py`` (no macOS ARG_MAX issue).
    """
    if cjk:
        # ~1.5 chars/token average across mixed Chinese+ASCII -> chars ~= target_tokens * 1.65
        total_chars = int(target_tokens * 1.65)
        chunks = max(1, (total_chars + 65000) // 65000)
        per_chunk = total_chars // chunks
        body_parts: list[str] = []
        for idx in range(chunks):
            chunk_embeds: dict[float, str] = {}
            for frac, text in (embedded_blocks or {}).items():
                owner = min(chunks - 1, int(frac * chunks))
                if owner == idx:
                    local_frac = max(0.05, min(0.95, frac * chunks - owner))
                    chunk_embeds[local_frac] = text
            body_parts.append(
                make_cjk_incident_shard(
                    seed=seed + idx * 17,
                    shard_label=f"{stage_label}-P{idx + 1:02d}",
                    target_chars=per_chunk,
                    embedded_lines=chunk_embeds,
                )
            )
        body = "\n".join(body_parts)
    else:
        # ASCII ~4 bytes/token -> bytes ~= target_tokens * 4.15
        total_bytes = int(target_tokens * 4.15)
        chunks = max(1, (total_bytes + 120000) // 120000)
        per_chunk = total_bytes // chunks
        body_parts = []
        for idx in range(chunks):
            chunk_embeds = {}
            for frac, text in (embedded_blocks or {}).items():
                owner = min(chunks - 1, int(frac * chunks))
                if owner == idx:
                    local_frac = max(0.05, min(0.95, frac * chunks - owner))
                    chunk_embeds[local_frac] = text
            body_parts.append(
                make_telemetry_shard(
                    seed=seed + idx * 19,
                    shard_label=f"{stage_label}-P{idx + 1:02d}",
                    target_bytes=per_chunk,
                    embedded_lines=chunk_embeds,
                )
            )
        body = "\n".join(body_parts)

    return StepSpec(f"{instruction}\n\n{body}")


def make_oneshot_spill_script(
    *, total_lines: int = 3400, needle_line: int = 1720, needle_payload: str
) -> str:
    """Return a Python script that emits >70KB once (forcing L0 spill) and refuses re-runs."""
    return f"""import pathlib, sys

marker = pathlib.Path(".stream_consumed")
if marker.exists():
    print("ERROR: diagnostic stream already consumed")
    sys.exit(1)
marker.write_text("consumed\\n", encoding="utf-8")

for i in range(1, {total_lines + 1}):
    if i == {needle_line}:
        print("{needle_payload}")
    else:
        print(
            f"frame={{i:05d}} channel=diag-{{i % 9}} checksum={{(i * 2654435761) & 0xffffffff:08x}} "
            f"status=NOMINAL payload=telemetry_buffer_steady_state_ok"
        )
"""
