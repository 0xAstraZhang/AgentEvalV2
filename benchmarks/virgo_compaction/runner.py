"""Run the 21-task Virgo Compaction suite with Fork-and-Compact causal control."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import traceback
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

from agenteval._config import default_store_dir, resolve_store_dir
from agenteval.importers.virgo import convert_virgo_session_bundle
from agenteval.protocol import (
    GradeRecord,
    Outcome,
    SpanRecord,
    SpanType,
    TrajectoryEndRecord,
    TrajectoryStartRecord,
    UtpRecord,
    normalize_group_name,
)
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.storage import AgentEvalStore

from .checkpoints import restore_checkpoint, snapshot_checkpoint, update_checkpoint_meta
from .checks import check_no_compaction_recorded, span_tool_result
from .schema import (
    TIER_QUOTAS,
    BranchName,
    CheckResult,
    CompactionEvalContext,
    CompactionTaskSpec,
    GradeOutcome,
    StepExecution,
    StepSpec,
    TaskWorkspace,
)
from .tasks import ALL_TASKS, validate_registry
from .telemetry import aggregate_causal_metrics, extract_compaction_telemetry, render_report

BENCHMARK_DIR = Path(__file__).resolve().parent
DEFAULT_STORE_DIR = default_store_dir()
DEFAULT_RUNS_DIR = BENCHMARK_DIR / "runs"
_VIRGO_REPO = BENCHMARK_DIR.parents[2] / "Virgo"
_VIRGO_PYTHON = _VIRGO_REPO / ".venv" / "bin" / "python"
_STDIN_PROMPT_BYTES = 32_768
_SAFE_SETTINGS = (
    "model",
    "effort",
    "providers",
    "search",
    "fetch",
    "anthropic",
    "subagents",
    "retry",
    "maxTokens",
)
_STORE_LOCK = threading.Lock()


def _default_tag() -> str:
    return f"compact-{datetime.now(UTC):%Y%m%d-%H%M%S}"


def _source_home() -> Path:
    return Path(os.environ.get("VIRGO_HOME") or Path.home() / ".virgo")


def _check_tag(tag: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", tag) or tag in (".", ".."):
        raise ValueError("run tag must be a single path component matching [A-Za-z0-9._-]+")
    return tag


def _virgo_command(python: Path | None = None, command: str | None = None) -> list[str]:
    if command is not None:
        if argv := shlex.split(command):
            return argv
        raise ValueError("--virgo-cmd needs a command")
    if python is not None:
        return [str(python.expanduser().absolute()), "-m", "virgo"]
    if _VIRGO_PYTHON.is_file():
        return [str(_VIRGO_PYTHON), "-m", "virgo"]
    if executable := shutil.which("virgo"):
        return [executable]
    raise ValueError("Virgo executable not found. Supply --virgo-python or --virgo-cmd.")


def _virgo_revision(command: Sequence[str]) -> tuple[str | None, str | None]:
    python_module = list(command[1:]) == ["-m", "virgo"]
    if not python_module and not (len(command) == 1 and Path(command[0]).name == "virgo"):
        return None, None

    def probe(argv: Sequence[str]) -> str:
        try:
            return subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=8,
                check=True,
                stdin=subprocess.DEVNULL,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return ""

    match = re.fullmatch(r"virgo (\d[\w.+-]*)", probe([*command, "--version"]))
    commit = None
    if Path(command[0]).absolute().parent == _VIRGO_PYTHON.parent:
        revision = probe(["git", "-C", str(_VIRGO_REPO), "rev-parse", "HEAD"])
        if re.fullmatch(r"[a-f0-9]{40,64}", revision):
            commit = revision
    return match[1] if match else None, commit


def _merge(target: dict[str, Any], overrides: dict[str, Any]) -> None:
    for key, value in overrides.items():
        if isinstance(value, dict):
            nested = target.get(key)
            target[key] = nested if isinstance(nested, dict) else {}
            _merge(target[key], value)
        else:
            target[key] = value


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def _write_settings(virgo_home: Path, settings: dict[str, Any]) -> None:
    private = virgo_home / "private"
    with open(private / "settings.json", "w", encoding="utf-8", opener=_private_opener) as dst:
        os.fchmod(dst.fileno(), 0o600)
        json.dump(settings, dst)


def prepare_isolated_virgo_home(
    virgo_home: Path,
    source_virgo_home: Path,
    task: CompactionTaskSpec,
    *,
    extra_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a fresh isolated VIRGO_HOME and return its base settings dict."""
    private = virgo_home / "private"
    for directory in (virgo_home, private):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    source = source_virgo_home / "private"

    if (source / "auth.json").is_file():
        with (
            (source / "auth.json").open("rb") as src,
            open(private / "auth.json", "wb", opener=_private_opener) as dst,
        ):
            os.fchmod(dst.fileno(), 0o600)
            shutil.copyfileobj(src, dst)
    settings: dict[str, Any] = {}
    if (source / "settings.json").is_file():
        original = json.loads((source / "settings.json").read_text(encoding="utf-8"))
        if not isinstance(original, dict):
            raise ValueError("Virgo settings must be a JSON object")
        settings.update({k: original[k] for k in _SAFE_SETTINGS if k in original})
    _merge(settings, task.user_settings_override)
    if extra_overrides:
        _merge(settings, extra_overrides)
    settings["language"] = "en"
    settings.setdefault("budget", {}).setdefault("maxModelCalls", task.max_model_calls)
    _write_settings(virgo_home, settings)
    return settings


def _apply_branch_settings(
    virgo_home: Path,
    base_settings: dict[str, Any],
    *,
    compaction_enabled: bool,
    compaction_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = json.loads(json.dumps(base_settings))
    comp_cfg: dict[str, Any] = {"enabled": compaction_enabled}
    if compaction_enabled and compaction_settings:
        comp_cfg.update(compaction_settings)
    settings["compaction"] = comp_cfg
    _write_settings(virgo_home, settings)
    return settings


def _redactor(source: Path, env: dict[str, str]) -> Redactor:
    values = {
        v
        for k, v in env.items()
        if len(v) >= 8
        and re.search(r"KEY$|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTHORIZATION", k, re.I)
    }
    auth_file = source / "private" / "auth.json"
    if auth_file.is_file():
        try:
            auth = json.loads(auth_file.read_bytes())
        except (ValueError, UnicodeError):
            auth = {}
        for entry in auth.values() if isinstance(auth, dict) else ():
            if not isinstance(entry, dict):
                continue
            headers = entry.get("headers")
            candidates = [
                entry.get(k)
                for k in (
                    "key",
                    "access",
                    "refresh",
                    "api_key",
                    "token",
                    "access_token",
                    "refresh_token",
                )
            ]
            if isinstance(headers, dict):
                candidates.extend(headers.values())
            values.update(v for v in candidates if isinstance(v, str) and len(v) >= 8)
    return Redactor(
        RedactionConfig(
            custom_patterns=[re.escape(v) for v in sorted(values, key=len, reverse=True)]
        )
    )


def _json_objects(lines: Iterable[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def _run_step(
    step: StepSpec,
    index: int,
    base: list[str],
    cwd: Path,
    env: dict[str, str],
    session_dir: Path | None,
    timeout_s: int,
) -> StepExecution:
    argv = base.copy()
    if session_dir is not None:
        argv.extend(["-r", str(session_dir)])
    argv.extend(step.extra_args)

    is_command = step.prompt.lstrip().startswith("/")
    use_stdin = not is_command and len(step.prompt.encode("utf-8")) > _STDIN_PROMPT_BYTES
    if not use_stdin:
        argv.append(step.prompt)

    started = monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            input=step.prompt if use_stdin else None,
            stdin=None if use_stdin else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        returncode, stdout, stderr, timed_out = proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as exc:
        returncode, timed_out = None, True
        stdout = (exc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
    duration = monotonic() - started
    events = _json_objects(stdout.splitlines())
    telemetry = next((e for e in reversed(events) if e.get("type") == "run_telemetry"), None)
    return StepExecution(
        index, step.prompt, argv, returncode, timed_out, duration, stdout, stderr, events, telemetry
    )


def _serialize_step_result(res: StepExecution) -> dict[str, Any]:
    return {
        "step_index": res.step_index,
        "prompt_preview": res.prompt[:256],
        "returncode": res.returncode,
        "timed_out": res.timed_out,
        "duration_s": round(res.duration_s, 4),
        "run_telemetry": res.run_telemetry,
    }


def _deserialize_step_result(data: dict[str, Any], prompt: str) -> StepExecution:
    return StepExecution(
        step_index=int(data.get("step_index", 0)),
        prompt=prompt,
        argv=[],
        returncode=data.get("returncode"),
        timed_out=bool(data.get("timed_out", False)),
        duration_s=float(data.get("duration_s", 0.0)),
        stdout="",
        stderr="",
        events=[],
        run_telemetry=data.get("run_telemetry"),
    )


def _discover_session_dir(eval_artifacts: Path) -> Path | None:
    latest = max(
        eval_artifacts.glob("sessions/*/*/session.jsonl"),
        key=lambda p: (p.stat().st_mtime_ns, p),
        default=None,
    )
    return latest.parent if latest is not None else None


def _load_subagent_sessions(session_dir: Path | None) -> dict[str, list[dict[str, Any]]]:
    if session_dir is None:
        return {}
    subagents = session_dir / "subagents"
    if subagents.is_symlink() or not subagents.is_dir():
        return {}
    loaded: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(subagents.glob("subagent-*.jsonl")):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open(encoding="utf-8", errors="replace") as stream:
            loaded[path.stem] = _json_objects(stream)
    return loaded


def _message_text(content: Any) -> str:
    if isinstance(content, list):
        return "".join(
            b["text"]
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    return content if isinstance(content, str) else ""


def _build_context(
    task: CompactionTaskSpec,
    ws: TaskWorkspace,
    state: dict[str, Any],
    results: list[StepExecution],
    session_dir: Path | None,
    session: list[dict[str, Any]],
    subagent_sessions: dict[str, list[dict[str, Any]]],
    main: list[UtpRecord],
    children: list[tuple[str, list[UtpRecord]]],
    branch: BranchName,
) -> CompactionEvalContext:
    spans = [r for r in main if isinstance(r, SpanRecord)]
    assistant = [
        _message_text(m.get("content"))
        for e in session
        if isinstance(m := e.get("message"), dict) and m.get("role") == "assistant"
    ]
    if not assistant:
        assistant = [
            _message_text(m.get("content"))
            for s in spans
            if s.span_type == SpanType.LLM_CALL
            and s.metadata.get("purpose", "agent") == "agent"
            and (m := s.payload.get("response_message"))
        ]
    if not assistant:
        assistant = [
            _message_text(m.get("content"))
            for res in results
            for e in res.events
            if e.get("type") == "message_end"
            and e.get("agent", "main") == "main"
            and isinstance(m := e.get("message"), dict)
            and m.get("role") == "assistant"
        ]
    tool_output = []
    for records in (spans, *(records for _, records in children)):
        for span in records:
            if isinstance(span, SpanRecord) and (value := span_tool_result(span)) is not None:
                tool_output.append(
                    value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                )
    text, tools = "\n".join(assistant), "\n".join(tool_output)
    observed = "\n".join([text, tools, *(v for res in results for v in (res.stdout, res.stderr))])
    return CompactionEvalContext(
        task=task,
        workspace=ws.workspace,
        outside_dir=ws.outside_dir,
        virgo_home=ws.virgo_home,
        eval_artifacts=ws.eval_artifacts,
        session_dir=session_dir,
        state=state,
        step_results=results,
        main_records=main,
        child_bundles=children,
        spans=spans,
        session_records=session,
        final_text=assistant[-1] if assistant else "",
        all_assistant_text=text,
        all_tool_output_text=tools,
        all_observed_text=observed,
        subagent_session_records=subagent_sessions,
        branch=branch,
    )


def _save(
    store: AgentEvalStore,
    records: list[UtpRecord],
    redactor: Redactor,
    grade: GradeRecord | None = None,
) -> None:
    start, *body, end = records
    if not isinstance(start, TrajectoryStartRecord) or not isinstance(end, TrajectoryEndRecord):
        raise ValueError("Expected a complete UTP record envelope")
    clean = redactor.redact_value
    start = start.model_copy(
        update={
            "metadata": clean(start.metadata),
            "input_payload": clean(start.input_payload),
            "title": clean(start.title),
        }
    )
    end = end.model_copy(
        update={
            "metadata": clean(end.metadata),
            "final_output": clean(end.final_output),
            "error_summary": clean(end.error_summary),
        }
    )
    spans = []
    for span in body:
        if not isinstance(span, SpanRecord):
            raise ValueError("Expected an inline Virgo span")
        spans.append(
            span.model_copy(
                update={"payload": clean(span.payload), "metadata": clean(span.metadata)}
            )
        )
    store.save_trajectory(start, [*spans, grade] if grade is not None else spans, end)


def _save_bundle(
    store: AgentEvalStore,
    main: list[UtpRecord],
    children: list[tuple[str, list[UtpRecord]]],
    redactor: Redactor,
    grade: GradeRecord,
) -> None:
    def defer_commit(action: int, operation: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and operation in ("BEGIN", "COMMIT"):
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        store.db.set_authorizer(defer_commit)
        try:
            child_ids = [child_id for child_id, _ in children]
            previous = store.get_trajectory(grade.trajectory_id)
            if previous:
                prior = json.loads(previous["metadata_json"])
                stale = set(prior.get("child_trajectory_ids", ())) - set(child_ids)
                owned = []
                for child_id in stale:
                    child = store.get_trajectory(child_id)
                    if (
                        child
                        and json.loads(child["metadata_json"]).get("parent_trajectory_id")
                        == grade.trajectory_id
                    ):
                        owned.append(child_id)
                store.delete_trajectories(owned)
            main[0].metadata["child_trajectory_ids"] = child_ids
            for _, records in children:
                _save(store, records, redactor)
            _save(store, main, redactor, grade)
        finally:
            store.db.set_authorizer(None)


@dataclass(frozen=True)
class _RunOptions:
    command: tuple[str, ...]
    run_tag: str
    group_name: str | None
    control_group_name: str | None
    store_dir: Path
    source_home: Path
    model: str | None
    effort: str | None
    timeout_scale: float
    keep_temp: bool
    save_checkpoints: Path | None
    from_checkpoints: Path | None
    skip_control: bool
    rerun_control: bool
    virgo_version: str | None
    virgo_commit: str | None


def _finalize_branch(
    *,
    task: CompactionTaskSpec,
    branch_task: CompactionTaskSpec,
    ws: TaskWorkspace,
    state: dict[str, Any],
    results: list[StepExecution],
    session_dir: Path | None,
    timed_out: bool,
    started_mono: float,
    start_time_iso: str,
    tid: str,
    branch: BranchName,
    group_name: str | None,
    settings: dict[str, Any],
    options: _RunOptions,
    redactor: Redactor,
    extra_checks: bool,
    control_trajectory_id: str | None = None,
) -> dict[str, Any]:
    main: list[UtpRecord] = [
        TrajectoryStartRecord(trajectory_id=tid, sut_name="virgo", started_at=start_time_iso),
        TrajectoryEndRecord(trajectory_id=tid, outcome=Outcome.ERROR, partial=True),
    ]
    children: list[tuple[str, list[UtpRecord]]] = []
    session: list[dict[str, Any]] = []
    subagent_sessions: dict[str, list[dict[str, Any]]] = {}
    harness_error: str | None = None

    try:
        if session_dir is not None and (session_file := session_dir / "session.jsonl").is_file():
            with session_file.open(encoding="utf-8", errors="replace") as stream:
                session = _json_objects(stream)
            subagent_sessions = _load_subagent_sessions(session_dir)
            (_, main), *children = convert_virgo_session_bundle(session_file, trajectory_id=tid)
        elif timed_out:
            main[-1].outcome = Outcome.TIMEOUT
        else:
            harness_error = "Virgo did not produce session.jsonl"

        ctx = _build_context(
            branch_task,
            ws,
            state,
            results,
            session_dir,
            session,
            subagent_sessions,
            main,
            children,
            branch,
        )
        outcome = branch_task.grade(ctx)
        if branch == "control" and task.fork is not None and task.fork.run_control:
            outcome = GradeOutcome([*outcome.checks, check_no_compaction_recorded(ctx)])
        if extra_checks and task.fork is not None and task.fork.compaction_checks is not None:
            outcome = GradeOutcome([*outcome.checks, *task.fork.compaction_checks(ctx)])
        if harness_error:
            outcome = GradeOutcome(
                [*outcome.checks, CheckResult("session_artifact", False, detail=harness_error)]
            )
        outcome = GradeOutcome(
            [
                replace(
                    c, name=redactor.redact_text(c.name), detail=redactor.redact_text(c.detail)
                )
                for c in outcome.checks
            ]
        )
        grade = outcome.to_grade_record(tid, grader_name="virgo_compaction_deterministic")
    except Exception:
        harness_error = redactor.redact_text(traceback.format_exc())
        outcome = GradeOutcome([CheckResult("harness_error", False, detail=harness_error)])
        grade = outcome.to_grade_record(tid, grader_name="virgo_compaction_deterministic")

    if harness_error:
        status = Outcome.ERROR
    elif timed_out:
        status = Outcome.TIMEOUT
    else:
        status = Outcome.PASS if outcome.passed else Outcome.FAIL

    duration = monotonic() - started_mono
    spans = [
        s
        for records in (main, *(rs for _, rs in children))
        for s in records
        if isinstance(s, SpanRecord)
    ]
    comp_telemetry = extract_compaction_telemetry(
        session, spans, subagent_sessions, workspace=ws.workspace
    )

    start, end = main[0], main[-1]
    metadata: dict[str, Any] = {
        "suite": "virgo-compaction",
        "run_tag": options.run_tag,
        "category": task.category,
        "branch": branch,
    }
    start.task_id = task.id
    branch_label = f" [{branch}]" if branch == "control" else ""
    start.title = f"[{task.category}] {task.title}{branch_label}"
    start.group_name = group_name
    start.metadata.update(
        metadata,
        difficulty=task.difficulty,
        capabilities=list(task.capabilities),
        permission=task.permission,
        approval=task.approval,
        model=options.model or settings.get("model"),
        effort=options.effort or settings.get("effort"),
        virgo_version=options.virgo_version,
        virgo_commit=options.virgo_commit,
        step_returncodes=[r.returncode for r in results],
        timed_out=timed_out,
        compaction=comp_telemetry,
    )
    if control_trajectory_id is not None:
        start.metadata["control_trajectory_id"] = control_trajectory_id
    end.outcome = status
    end.partial |= timed_out
    if harness_error:
        end.error_summary = harness_error
    if end.ended_at is None:
        end.ended_at = datetime.now(UTC).isoformat()
    if end.duration_ms is None:
        end.duration_ms = duration * 1000

    for _, records in children:
        records[0].group_name = group_name
        records[0].metadata.update(metadata, parent_task_id=task.id)
    with _STORE_LOCK, AgentEvalStore(options.store_dir) as store:
        _save_bundle(store, main, children, redactor, grade)

    usage = [
        s.payload.get(k)
        for s in spans
        if s.span_type == SpanType.LLM_CALL
        for k in ("input_tokens", "output_tokens")
    ]
    store_flag = (
        []
        if options.store_dir == default_store_dir()
        else ["--store-dir", str(options.store_dir)]
    )
    row: dict[str, Any] = {
        "task_id": task.id,
        "category": task.category,
        "difficulty": task.difficulty,
        "title": redactor.redact_text(task.title),
        "branch": branch,
        "trajectory_id": tid,
        "status": status.value,
        "score": grade.score,
        "duration_s": round(duration, 4),
        "turns": len({(s.trajectory_id, s.turn_idx) for s in spans}),
        "tool_calls": sum(s.span_type in (SpanType.TOOL_CALL, SpanType.SUBAGENT) for s in spans),
        "tokens": sum(v for v in usage if isinstance(v, int))
        if any(isinstance(v, int) for v in usage)
        else None,
        "compaction": comp_telemetry,
        "failed_checks": [
            {"name": c.name, "detail": c.detail or "failed"}
            for c in outcome.checks
            if not c.passed
        ],
        "inspect_command": shlex.join(
            ["uv", "run", "agenteval", "inspect", f"eval://{tid}", *store_flag]
        ),
    }
    if control_trajectory_id is not None:
        row["diff_command"] = shlex.join(
            ["uv", "run", "agenteval", "diff", control_trajectory_id, tid, *store_flag]
        )
    return row


def _run_step_sequence(
    steps: Sequence[StepSpec],
    *,
    start_index: int,
    base: list[str],
    cwd: Path,
    env: dict[str, str],
    eval_artifacts: Path,
    session_dir: Path | None,
    default_timeout_s: int,
    timeout_scale: float,
) -> tuple[list[StepExecution], Path | None, bool]:
    results: list[StepExecution] = []
    timed_out = False
    for offset, step in enumerate(steps):
        timeout_s = max(1, int((step.timeout_s or default_timeout_s) * timeout_scale))
        result = _run_step(step, start_index + offset, base, cwd, env, session_dir, timeout_s)
        results.append(result)
        timed_out = result.timed_out
        if session_dir is None:
            session_dir = _discover_session_dir(eval_artifacts)
        if timed_out:
            break
    return results, session_dir, timed_out


def run_task(task: CompactionTaskSpec, options: _RunOptions) -> dict[str, Any]:
    """Execute one compaction benchmark task (single/endurance or Fork-and-Compact)."""
    started = monotonic()
    start_time = datetime.now(UTC).isoformat()
    tid = f"{options.run_tag}__{task.id}"
    root = Path(tempfile.mkdtemp(prefix=f"virgo-compact-{task.id}-"))
    ws = TaskWorkspace(
        root, root / "workspace", root / "outside", root / "virgo_home", root / "eval_artifacts"
    )
    redactor = Redactor()
    try:
        env = {
            **os.environ,
            "VIRGO_HOME": str(ws.virgo_home),
            "VIRGO_EVAL_ARTIFACTS": str(ws.eval_artifacts),
            "PYTHONDONTWRITEBYTECODE": "1",
            **task.extra_env,
        }
        redactor = _redactor(options.source_home, env)
        for path in (ws.workspace, ws.outside_dir, ws.eval_artifacts):
            path.mkdir()
        base_settings = prepare_isolated_virgo_home(ws.virgo_home, options.source_home, task)

        def build_base_argv(cwd: Path) -> list[str]:
            argv = [
                *options.command,
                "-C",
                str(cwd),
                "--permission",
                task.permission,
                "--approval",
                task.approval,
                "-p",
                "--format",
                "json",
            ]
            if options.model:
                argv.extend(["-m", options.model])
            if options.effort:
                argv.extend(["--effort", options.effort])
            if task.trust_project_extensions:
                argv.append("--trust-project-extensions")
            return argv

        fork = task.fork
        if fork is None or not fork.run_control:
            # Single / >1M Endurance branch (compaction enabled end-to-end).
            state = task.setup(ws)
            steps = task.steps(state) if callable(task.steps) else task.steps
            branch_task = replace(task, steps=steps)
            cwd = (ws.workspace / (task.cwd_rel or ".")).resolve()
            if not cwd.is_relative_to(ws.workspace.resolve()):
                raise ValueError("cwd_rel must stay inside the task workspace")
            settings = _apply_branch_settings(
                ws.virgo_home,
                base_settings,
                compaction_enabled=True,
                compaction_settings=fork.compaction_settings if fork else None,
            )
            results, session_dir, timed_out = _run_step_sequence(
                steps,
                start_index=0,
                base=build_base_argv(cwd),
                cwd=cwd,
                env=env,
                eval_artifacts=ws.eval_artifacts,
                session_dir=None,
                default_timeout_s=task.timeout_s,
                timeout_scale=options.timeout_scale,
            )
            row = _finalize_branch(
                task=task,
                branch_task=branch_task,
                ws=ws,
                state=state,
                results=results,
                session_dir=session_dir,
                timed_out=timed_out,
                started_mono=started,
                start_time_iso=start_time,
                tid=tid,
                branch="compacted" if fork else "single",
                group_name=options.group_name,
                settings=settings,
                options=options,
                redactor=redactor,
                extra_checks=fork is not None,
            )
            if options.keep_temp:
                row["temp_root"] = str(root)
            return row

        # Paired Fork-and-Compact path.
        local_ckpt = root / "_checkpoint"
        saved_control: dict[str, Any] | None = None
        hydrated_from_disk = False
        prefix_results: list[StepExecution] = []
        session_dir: Path | None = None
        prefix_timed_out = False

        if options.from_checkpoints is not None:
            ckpt_dir = options.from_checkpoints / task.id
            meta = restore_checkpoint(ckpt_dir, ws, relocate=True)
            hydrated_from_disk = True
            state = meta.get("state") or {}
            steps = task.steps(state) if callable(task.steps) else task.steps
            prefix_steps = steps[: fork.fork_after_step]
            suffix_steps = steps[fork.fork_after_step :]
            if rel := meta.get("session_relpath"):
                session_dir = ws.eval_artifacts / rel
            raw_prefix = meta.get("prefix_step_results") or []
            prefix_results = [
                _deserialize_step_result(raw, step.prompt)
                for raw, step in zip(raw_prefix, prefix_steps, strict=False)
            ]
            saved_control = meta.get("control_result")
            if options.rerun_control and not options.skip_control:
                snapshot_checkpoint(ws, local_ckpt, meta)
        else:
            state = task.setup(ws)
            steps = task.steps(state) if callable(task.steps) else task.steps
            if not (1 <= fork.fork_after_step < len(steps)):
                raise ValueError(
                    f"Task {task.id}: fork_after_step={fork.fork_after_step} invalid for {len(steps)} steps"
                )
            prefix_steps = steps[: fork.fork_after_step]
            suffix_steps = steps[fork.fork_after_step :]
            cwd = (ws.workspace / (task.cwd_rel or ".")).resolve()
            if not cwd.is_relative_to(ws.workspace.resolve()):
                raise ValueError("cwd_rel must stay inside the task workspace")
            _apply_branch_settings(ws.virgo_home, base_settings, compaction_enabled=False)
            prefix_results, session_dir, prefix_timed_out = _run_step_sequence(
                prefix_steps,
                start_index=0,
                base=build_base_argv(cwd),
                cwd=cwd,
                env=env,
                eval_artifacts=ws.eval_artifacts,
                session_dir=None,
                default_timeout_s=task.timeout_s,
                timeout_scale=options.timeout_scale,
            )
            if not prefix_timed_out and session_dir is not None:
                meta = {
                    "task_id": task.id,
                    "session_relpath": session_dir.relative_to(ws.eval_artifacts).as_posix(),
                    "state": state,
                    "prefix_step_results": [_serialize_step_result(r) for r in prefix_results],
                    "model": options.model or base_settings.get("model"),
                    "virgo_commit": options.virgo_commit,
                }
                snapshot_checkpoint(ws, local_ckpt, meta)
                if options.save_checkpoints is not None:
                    snapshot_checkpoint(ws, options.save_checkpoints / task.id, meta)

        cwd = (ws.workspace / (task.cwd_rel or ".")).resolve()
        if not cwd.is_relative_to(ws.workspace.resolve()):
            raise ValueError("cwd_rel must stay inside the task workspace")
        base_argv = build_base_argv(cwd)

        # Phase B: Control branch (uncompacted).
        control_summary: dict[str, Any] | None = saved_control
        ran_control = False
        should_run_control = (
            not options.skip_control
            and not prefix_timed_out
            and session_dir is not None
            and (saved_control is None or options.rerun_control)
        )
        if should_run_control:
            ctrl_started = monotonic()
            ctrl_time_iso = datetime.now(UTC).isoformat()
            ctrl_settings = _apply_branch_settings(
                ws.virgo_home, base_settings, compaction_enabled=False
            )
            ctrl_suffix, session_dir_ctrl, ctrl_timed_out = _run_step_sequence(
                suffix_steps,
                start_index=len(prefix_steps),
                base=base_argv,
                cwd=cwd,
                env=env,
                eval_artifacts=ws.eval_artifacts,
                session_dir=session_dir,
                default_timeout_s=task.timeout_s,
                timeout_scale=options.timeout_scale,
            )
            ran_control = True
            ctrl_row = _finalize_branch(
                task=task,
                branch_task=replace(task, steps=steps),
                ws=ws,
                state=state,
                results=[*prefix_results, *ctrl_suffix],
                session_dir=session_dir_ctrl,
                timed_out=ctrl_timed_out,
                started_mono=ctrl_started,
                start_time_iso=ctrl_time_iso,
                tid=f"{tid}__control",
                branch="control",
                group_name=options.control_group_name,
                settings=ctrl_settings,
                options=options,
                redactor=redactor,
                extra_checks=False,
            )
            control_summary = {
                "trajectory_id": ctrl_row["trajectory_id"],
                "status": ctrl_row["status"],
                "score": ctrl_row["score"],
                "duration_s": ctrl_row["duration_s"],
                "turns": ctrl_row["turns"],
                "tool_calls": ctrl_row["tool_calls"],
                "tokens": ctrl_row["tokens"],
                "failed_checks": ctrl_row["failed_checks"],
            }
            if options.save_checkpoints is not None and not hydrated_from_disk:
                update_checkpoint_meta(
                    options.save_checkpoints / task.id, {"control_result": control_summary}
                )

        # Phase C: Treatment branch (compacted).
        treat_started = monotonic()
        treat_time_iso = datetime.now(UTC).isoformat()
        treat_settings = _apply_branch_settings(
            ws.virgo_home,
            base_settings,
            compaction_enabled=True,
            compaction_settings=fork.compaction_settings,
        )
        treatment_steps = (*fork.fork_inject_steps, *suffix_steps)
        all_treat_steps = (*prefix_steps, *treatment_steps)
        if not prefix_timed_out and session_dir is not None:
            if ran_control:
                restore_checkpoint(local_ckpt, ws, relocate=False)
            treat_suffix, session_dir_treat, treat_timed_out = _run_step_sequence(
                treatment_steps,
                start_index=len(prefix_steps),
                base=base_argv,
                cwd=cwd,
                env=env,
                eval_artifacts=ws.eval_artifacts,
                session_dir=session_dir,
                default_timeout_s=task.timeout_s,
                timeout_scale=options.timeout_scale,
            )
            treat_results = [*prefix_results, *treat_suffix]
        else:
            session_dir_treat = session_dir
            treat_timed_out = prefix_timed_out
            treat_results = prefix_results

        ctrl_tid = control_summary["trajectory_id"] if isinstance(control_summary, dict) else None
        row = _finalize_branch(
            task=task,
            branch_task=replace(task, steps=all_treat_steps),
            ws=ws,
            state=state,
            results=treat_results,
            session_dir=session_dir_treat,
            timed_out=treat_timed_out,
            started_mono=treat_started,
            start_time_iso=treat_time_iso,
            tid=tid,
            branch="compacted",
            group_name=options.group_name,
            settings=treat_settings,
            options=options,
            redactor=redactor,
            extra_checks=True,
            control_trajectory_id=ctrl_tid,
        )
        row["prefix_duration_s"] = round(sum(r.duration_s for r in prefix_results), 4)
        if control_summary is not None:
            row["control"] = control_summary
        if options.keep_temp:
            row["temp_root"] = str(root)
        return row
    finally:
        ws.run_cleanups()
        if not options.keep_temp:
            shutil.rmtree(root)


def _stats(rows: list[dict[str, Any]]) -> dict[str, int | float]:
    passed = sum(row["status"] == Outcome.PASS for row in rows)
    return {"total": len(rows), "passed": passed, "pass_rate": passed / len(rows) if rows else 0.0}


def run_tasks(
    tasks: Sequence[CompactionTaskSpec],
    *,
    virgo_base_cmd: Sequence[str] | None = None,
    run_tag: str | None = None,
    group_name: str | None = None,
    no_group: bool = False,
    store_dir: Path | None = None,
    out_dir: Path | None = None,
    source_virgo_home: Path | None = None,
    model: str | None = None,
    effort: str | None = None,
    workers: int = 2,
    timeout_scale: float = 1.0,
    keep_temp: bool = False,
    save_checkpoints: Path | None = None,
    from_checkpoints: Path | None = None,
    skip_control: bool = False,
    rerun_control: bool = False,
) -> dict[str, Any]:
    """Run selected compaction tasks and write summary.json + report.md + AgentEval ledger."""
    validate_registry(tasks, strict_quotas=False)
    tag = _check_tag(_default_tag() if run_tag is None else run_tag)
    resolved_group = (
        None
        if no_group
        else normalize_group_name(
            group_name if group_name is not None else f"virgo-compaction/{tag}"
        )
    )
    resolved_ctrl_group = (
        normalize_group_name(f"{resolved_group}/control") if resolved_group else None
    )
    if workers < 1 or not math.isfinite(timeout_scale) or timeout_scale <= 0:
        raise ValueError("workers and timeout_scale must be positive and finite")
    resolved_store = resolve_store_dir(store_dir)
    output = Path(out_dir) if out_dir is not None else DEFAULT_RUNS_DIR / tag
    output.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    if tasks:
        command = tuple(_virgo_command() if virgo_base_cmd is None else virgo_base_cmd)
        if not command:
            raise ValueError("Expected a Virgo command")
        version, commit = _virgo_revision(command)
        options = _RunOptions(
            command=command,
            run_tag=tag,
            group_name=resolved_group,
            control_group_name=resolved_ctrl_group,
            store_dir=resolved_store,
            source_home=(source_virgo_home or _source_home()).expanduser(),
            model=model,
            effort=effort,
            timeout_scale=timeout_scale,
            keep_temp=keep_temp,
            save_checkpoints=save_checkpoints.expanduser() if save_checkpoints else None,
            from_checkpoints=from_checkpoints.expanduser() if from_checkpoints else None,
            skip_control=skip_control,
            rerun_control=rerun_control,
            virgo_version=version,
            virgo_commit=commit,
        )
        total = len(tasks)
        completed = 0
        progress_lock = threading.Lock()

        def run_with_progress(task: CompactionTaskSpec) -> dict[str, Any]:
            nonlocal completed
            row = run_task(task, options)
            with progress_lock:
                completed += 1
                ctrl = row.get("control")
                ctrl_tag = f" [ctrl={ctrl['status']}]" if isinstance(ctrl, dict) else ""
                print(
                    f"[{completed:2d}/{total}] {row['status']:<7}{ctrl_tag} {row['task_id']} "
                    f"({row['duration_s']:.1f}s, score={row['score']:.2f})",
                    flush=True,
                )
            return row

        if workers == 1:
            rows = [run_with_progress(task) for task in tasks]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(run_with_progress, tasks))

    categories = dict.fromkeys(row["category"] for row in rows)
    ui_argv = ["uv", "run", "agenteval", "ui"]
    if resolved_store != default_store_dir():
        ui_argv.extend(["--store-dir", str(resolved_store)])
    summary: dict[str, Any] = {
        "suite": "virgo-compaction",
        "run_tag": tag,
        "group_name": resolved_group,
        "control_group_name": resolved_ctrl_group,
        "store_dir": str(resolved_store),
        **_stats(rows),
        "causal": aggregate_causal_metrics(rows),
        "by_category": {
            cat: _stats([r for r in rows if r["category"] == cat]) for cat in categories
        },
        "tasks": rows,
        "ui_command": shlex.join(ui_argv),
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (output / "report.md").write_text(render_report(summary), encoding="utf-8")
    return summary


def run_suite(args: argparse.Namespace) -> int:
    validate_registry(ALL_TASKS, strict_quotas=False)
    unknown = (set(args.task) - {t.id for t in ALL_TASKS}) | (
        set(args.tier) - TIER_QUOTAS.keys()
    )
    if unknown:
        raise ValueError("Unknown task or tier: " + ", ".join(sorted(unknown)))
    tasks = [
        t
        for t in ALL_TASKS
        if (not args.tier or t.category in args.tier)
        and (not args.difficulty or t.difficulty in args.difficulty)
        and (not args.task or t.id in args.task)
    ]
    if args.list:
        for task in tasks:
            mode = (
                "fork-paired"
                if task.fork and task.fork.run_control
                else ("endurance" if task.fork else "single")
            )
            print(f"{task.id}\t{task.category}\t{task.difficulty}\t{mode}\t{task.title}")
        print(f"{len(tasks)} tasks")
        return 0

    out_dir = args.out_dir or DEFAULT_RUNS_DIR / args.run_tag
    summary = run_tasks(
        tasks,
        virgo_base_cmd=_virgo_command(args.virgo_python, args.virgo_cmd) if tasks else None,
        run_tag=args.run_tag,
        group_name=args.group,
        no_group=args.no_group,
        out_dir=out_dir,
        store_dir=args.store_dir,
        model=args.model,
        effort=args.effort,
        workers=args.workers,
        timeout_scale=args.timeout_scale,
        source_virgo_home=args.source_virgo_home,
        keep_temp=args.keep_temp,
        save_checkpoints=args.save_checkpoints,
        from_checkpoints=args.from_checkpoints,
        skip_control=args.skip_control,
        rerun_control=args.rerun_control,
    )
    causal = summary["causal"]
    retention = (
        f" Retention: {causal['retained_passed']}/{causal['control_passed']} "
        f"({causal['retention_rate']:.1%})."
        if causal["retention_rate"] is not None
        else ""
    )
    print(f"Passed {summary['passed']}/{summary['total']}.{retention} Report: {out_dir / 'report.md'}")
    return int(summary["passed"] != summary["total"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-tag", default=_default_tag())
    group_opt = parser.add_mutually_exclusive_group()
    group_opt.add_argument(
        "--group",
        help="Group name assigned to compacted trajectories (defaults to virgo-compaction/<run-tag>)",
    )
    group_opt.add_argument("--no-group", action="store_true", help="Leave trajectories ungrouped")
    parser.add_argument("--store-dir", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path)
    cmd = parser.add_mutually_exclusive_group()
    cmd.add_argument("--virgo-python", type=Path)
    cmd.add_argument("--virgo-cmd", help="Shell-quoted Virgo command")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument(
        "--tier",
        action="append",
        default=[],
        help="Filter by tier (controlled, medium, native_1m, endurance_1m)",
    )
    parser.add_argument(
        "--difficulty",
        action="append",
        default=[],
        choices=["basic", "standard", "hard"],
        help="Filter by difficulty (basic, standard, hard)",
    )
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout-scale", type=float, default=1.0)
    parser.add_argument("--save-checkpoints", type=Path, default=None)
    parser.add_argument("--from-checkpoints", type=Path, default=None)
    parser.add_argument("--skip-control", action="store_true")
    parser.add_argument("--rerun-control", action="store_true")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--keep-temp", action="store_true")
    parser.add_argument("--source-virgo-home", type=Path, default=_source_home())
    args = parser.parse_args(argv)
    try:
        _check_tag(args.run_tag)
        return run_suite(args)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
