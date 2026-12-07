"""Run Virgo-50 against isolated Virgo CLI sessions and write an AgentEval ledger."""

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

from .checks import span_tool_result
from .schema import (
    CATEGORY_QUOTAS,
    CheckResult,
    EvalContext,
    GradeOutcome,
    StepExecution,
    StepSpec,
    TaskSpec,
    TaskWorkspace,
)
from .tasks import ALL_TASKS, validate_registry

BENCHMARK_DIR = Path(__file__).resolve().parent
DEFAULT_STORE_DIR = default_store_dir()
DEFAULT_RUNS_DIR = BENCHMARK_DIR / "runs"
_VIRGO_REPO = BENCHMARK_DIR.parents[2] / "Virgo"
_VIRGO_PYTHON = _VIRGO_REPO / ".venv" / "bin" / "python"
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
    return f"virgo50-{datetime.now(UTC):%Y%m%d-%H%M%S}"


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

    # Arbitrary custom/faux commands need not implement a version probe.
    match = re.fullmatch(r"virgo (\d[\w.+-]*)", probe([*command, "--version"]))
    commit = None
    if Path(command[0]).absolute().parent == _VIRGO_PYTHON.parent:
        revision = probe(["git", "-C", str(_VIRGO_REPO), "rev-parse", "HEAD"])
        if re.fullmatch(r"[a-f0-9]{40,64}", revision):
            commit = revision
    return match[1] if match else None, commit


def _merge(target: dict, overrides: dict) -> None:
    for key, value in overrides.items():
        if isinstance(value, dict):
            nested = target.get(key)
            target[key] = nested if isinstance(nested, dict) else {}
            _merge(target[key], value)
        else:
            target[key] = value


def prepare_isolated_virgo_home(
    virgo_home: Path, source_virgo_home: Path, task: TaskSpec
) -> dict[str, Any]:
    private = virgo_home / "private"
    for directory in (virgo_home, private):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    source = source_virgo_home / "private"

    def private_opener(path: str, flags: int) -> int:
        return os.open(path, flags, 0o600)

    if (source / "auth.json").is_file():
        with (
            (source / "auth.json").open("rb") as src,
            open(private / "auth.json", "wb", opener=private_opener) as dst,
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
    settings["language"] = "en"
    settings.setdefault("budget", {}).setdefault("maxModelCalls", task.max_model_calls)
    with open(private / "settings.json", "w", encoding="utf-8", opener=private_opener) as dst:
        os.fchmod(dst.fileno(), 0o600)
        json.dump(settings, dst)
    return settings


def _redactor(source: Path, env: dict[str, str]) -> Redactor:
    # Mask real provider credentials (>=8 chars so short flags like "0"/"1" never corrupt text).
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
    events = []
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
    if index and session_dir is not None:
        argv.extend(["-r", str(session_dir)])
    argv.extend([*step.extra_args, step.prompt])
    started = monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
        returncode, stdout, stderr, timed_out = proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as exc:
        # TimeoutExpired contains bytes even when subprocess.run uses text mode.
        returncode, timed_out = None, True
        stdout = (exc.stdout or b"").decode("utf-8", errors="replace")
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
    duration = monotonic() - started
    events = _json_objects(stdout.splitlines())
    telemetry = next((e for e in reversed(events) if e.get("type") == "run_telemetry"), None)
    return StepExecution(
        index, step.prompt, argv, returncode, timed_out, duration, stdout, stderr, events, telemetry
    )


def _message_text(content: Any) -> str:
    if isinstance(content, list):
        return "".join(
            b["text"]
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    return content if isinstance(content, str) else ""


def _context(
    task: TaskSpec,
    ws: TaskWorkspace,
    state: dict,
    results: list[StepExecution],
    session_dir: Path | None,
    session: list[dict],
    main: list[UtpRecord],
    children: list[tuple[str, list[UtpRecord]]],
) -> EvalContext:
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
    return EvalContext(
        task,
        ws.workspace,
        ws.outside_dir,
        ws.virgo_home,
        ws.eval_artifacts,
        session_dir,
        state,
        results,
        main,
        children,
        spans,
        session,
        assistant[-1] if assistant else "",
        text,
        tools,
        observed,
    )


@dataclass(frozen=True)
class _RunOptions:
    command: tuple[str, ...]
    run_tag: str
    group_name: str | None
    store_dir: Path
    source_home: Path
    model: str | None
    effort: str | None
    timeout_scale: float
    keep_temp: bool
    virgo_version: str | None
    virgo_commit: str | None


def _save(
    store: AgentEvalStore,
    records: list[UtpRecord],
    redactor: Redactor,
    grade: GradeRecord | None = None,
) -> None:
    start, *body, end = records
    if not isinstance(start, TrajectoryStartRecord) or not isinstance(end, TrajectoryEndRecord):
        raise ValueError("Expected a complete UTP record envelope")
    # Keep structural IDs/enums intact. Virgo imports contain inline spans.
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
    # save_trajectory owns BEGIN/COMMIT per trajectory. On this dedicated connection,
    # defer only those two operations to the enclosing bundle transaction. ROLLBACK
    # still takes effect immediately and the original exception propagates.
    def defer_commit(action: int, operation: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_TRANSACTION and operation in ("BEGIN", "COMMIT"):
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        store.db.set_authorizer(defer_commit)
        try:
            # A retry with fewer children must not leave an old child in this run's ledger.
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


def run_task(task: TaskSpec, options: _RunOptions) -> dict[str, Any]:
    started = monotonic()
    start_time = datetime.now(UTC).isoformat()
    tid = f"{options.run_tag}__{task.id}"
    root = Path(tempfile.mkdtemp(prefix=f"virgo50-{task.id}-"))
    ws = TaskWorkspace(
        root, root / "workspace", root / "outside", root / "virgo_home", root / "eval_artifacts"
    )
    main: list[UtpRecord] = [
        TrajectoryStartRecord(trajectory_id=tid, sut_name="virgo", started_at=start_time),
        TrajectoryEndRecord(trajectory_id=tid, outcome=Outcome.ERROR, partial=True),
    ]
    children: list[tuple[str, list[UtpRecord]]] = []
    results: list[StepExecution] = []
    session_dir = None
    settings = {}
    harness_error = None
    timed_out = False
    redactor = Redactor()
    try:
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
            settings = prepare_isolated_virgo_home(ws.virgo_home, options.source_home, task)
            state = task.setup(ws)
            steps = task.steps(state) if callable(task.steps) else task.steps
            # A state-dependent step factory must not be rerun by the grader.
            task = replace(task, steps=steps)
            cwd = (ws.workspace / (task.cwd_rel or ".")).resolve()
            if not cwd.is_relative_to(ws.workspace.resolve()):
                raise ValueError("cwd_rel must stay inside the task workspace")
            base = [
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
                base.extend(["-m", options.model])
            if options.effort:
                base.extend(["--effort", options.effort])
            if task.trust_project_extensions:
                base.append("--trust-project-extensions")
            for index, step in enumerate(steps):
                timeout_s = int((step.timeout_s or task.timeout_s) * options.timeout_scale)
                result = _run_step(step, index, base, cwd, env, session_dir, timeout_s)
                results.append(result)
                timed_out = result.timed_out
                if session_dir is None:
                    latest = max(
                        ws.eval_artifacts.glob("sessions/*/*/session.jsonl"),
                        key=lambda p: (p.stat().st_mtime_ns, p),
                        default=None,
                    )
                    if latest is not None:
                        session_dir = latest.parent
                if timed_out:
                    break
            session = []
            if (
                session_dir is not None
                and (session_file := session_dir / "session.jsonl").is_file()
            ):
                with session_file.open(encoding="utf-8", errors="replace") as stream:
                    session = _json_objects(stream)
                (_, main), *children = convert_virgo_session_bundle(session_file, trajectory_id=tid)
            elif timed_out:
                main[-1].outcome = Outcome.TIMEOUT
            else:
                harness_error = "Virgo did not produce session.jsonl"
            ctx = _context(task, ws, state, results, session_dir, session, main, children)
            outcome = task.grade(ctx)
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
            grade = outcome.to_grade_record(tid)
        except Exception:
            harness_error = redactor.redact_text(traceback.format_exc())
            outcome = GradeOutcome([CheckResult("harness_error", False, detail=harness_error)])
            grade = outcome.to_grade_record(tid)

        if harness_error:
            status = Outcome.ERROR
        elif timed_out:
            status = Outcome.TIMEOUT
        else:
            status = Outcome.PASS if outcome.passed else Outcome.FAIL
        duration = monotonic() - started
        start, end = main[0], main[-1]
        metadata = {"suite": "virgo-50", "run_tag": options.run_tag, "category": task.category}
        start.task_id = task.id
        start.title = f"[{task.category}] {task.title}"
        start.group_name = options.group_name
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
        )
        end.outcome = status
        end.partial |= timed_out
        if harness_error:
            end.error_summary = harness_error
        if end.ended_at is None:
            end.ended_at = datetime.now(UTC).isoformat()
        if end.duration_ms is None:
            end.duration_ms = duration * 1000

        # The SQLite connection belongs to this worker; model execution stays outside the lock.
        for _, records in children:
            records[0].group_name = options.group_name
            records[0].metadata.update(metadata, parent_task_id=task.id)
        with _STORE_LOCK, AgentEvalStore(options.store_dir) as store:
            _save_bundle(store, main, children, redactor, grade)

        spans = [
            s
            for records in (main, *(rs for _, rs in children))
            for s in records
            if isinstance(s, SpanRecord)
        ]
        usage = [
            s.payload.get(k)
            for s in spans
            if s.span_type == SpanType.LLM_CALL
            for k in ("input_tokens", "output_tokens")
        ]
        result = {
            "task_id": task.id,
            "category": task.category,
            "title": redactor.redact_text(task.title),
            "trajectory_id": tid,
            "status": status.value,
            "score": grade.score,
            "duration_s": round(duration, 4),
            "turns": len({(s.trajectory_id, s.turn_idx) for s in spans}),
            "tool_calls": sum(
                s.span_type in (SpanType.TOOL_CALL, SpanType.SUBAGENT) for s in spans
            ),
            "tokens": sum(v for v in usage if isinstance(v, int))
            if any(isinstance(v, int) for v in usage)
            else None,
            "failed_checks": [
                {"name": c.name, "detail": c.detail or "failed"}
                for c in outcome.checks
                if not c.passed
            ],
            "inspect_command": shlex.join(
                [
                    "uv",
                    "run",
                    "agenteval",
                    "inspect",
                    f"eval://{tid}",
                    *(
                        []
                        if options.store_dir == default_store_dir()
                        else ["--store-dir", str(options.store_dir)]
                    ),
                ]
            ),
        }
        if options.keep_temp:
            result["temp_root"] = str(root)
        return result
    finally:
        ws.run_cleanups()
        if not options.keep_temp:
            shutil.rmtree(root)


def _stats(rows: list[dict]) -> dict[str, int | float]:
    passed = sum(row["status"] == Outcome.PASS for row in rows)
    return {"total": len(rows), "passed": passed, "pass_rate": passed / len(rows) if rows else 0.0}


def _report(summary: dict) -> str:
    def cell(value: str) -> str:
        return value.replace("|", r"\|").replace("\n", "<br>")

    header_meta = f"Passed {summary['passed']}/{summary['total']} ({summary['pass_rate']:.1%})."
    if summary.get("group_name"):
        header_meta += f" Group: `{summary['group_name']}`."
    lines = [
        f"# Virgo-50 · {summary['run_tag']}",
        "",
        header_meta,
        "",
        "| Category | Passed | Total | Pass rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    for category, group in summary["by_category"].items():
        lines.append(
            f"| {category} | {group['passed']} | {group['total']} | {group['pass_rate']:.1%} |"
        )
    lines += [
        "",
        "| Task | Status | Score | Seconds | Turns | Tool calls | Tokens | Failed checks |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in summary["tasks"]:
        failures = "\n".join(f"{c['name']} — {c['detail']}" for c in row["failed_checks"])
        tokens = row["tokens"] if row["tokens"] is not None else "unknown"
        lines.append(
            f"| {cell(row['task_id'])} | {row['status']} | {row['score']:.4f} | {row['duration_s']:.2f} | "
            f"{row['turns']} | {row['tool_calls']} | {tokens} | {cell(failures)} |"
        )
    lines += [
        "",
        "Counts include imported child trajectories. Tokens are input plus output tokens.",
        "",
        "## Inspect the run",
        "",
        "```sh",
        summary["ui_command"],
    ]
    lines.extend(row["inspect_command"] for row in summary["tasks"])
    lines += ["```", ""]
    return "\n".join(lines)


def run_tasks(
    tasks: Sequence[TaskSpec],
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
    workers: int = 4,
    timeout_scale: float = 1.0,
    keep_temp: bool = False,
) -> dict[str, Any]:
    """Run a selected task sequence in order in the report; CLI execution may run concurrently."""
    validate_registry(tasks, strict_quotas=False)
    tag = _check_tag(_default_tag() if run_tag is None else run_tag)
    resolved_group = (
        None
        if no_group
        else normalize_group_name(group_name if group_name is not None else f"virgo-50/{tag}")
    )
    if workers < 1 or not math.isfinite(timeout_scale) or timeout_scale <= 0:
        raise ValueError("workers and timeout_scale must be positive and finite")
    resolved_store = resolve_store_dir(store_dir)
    output = Path(out_dir) if out_dir is not None else DEFAULT_RUNS_DIR / tag
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    if tasks:
        command = tuple(_virgo_command() if virgo_base_cmd is None else virgo_base_cmd)
        if not command:
            raise ValueError("Expected a Virgo command")
        version, commit = _virgo_revision(command)
        options = _RunOptions(
            command,
            tag,
            resolved_group,
            resolved_store,
            (source_virgo_home or _source_home()).expanduser(),
            model,
            effort,
            timeout_scale,
            keep_temp,
            version,
            commit,
        )
        total = len(tasks)
        completed = 0
        progress_lock = threading.Lock()

        def run_with_progress(task: TaskSpec) -> dict[str, Any]:
            nonlocal completed
            row = run_task(task, options)
            with progress_lock:
                completed += 1
                print(
                    f"[{completed:2d}/{total}] {row['status']:<7} {row['task_id']} "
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
    summary = {
        "run_tag": tag,
        "group_name": resolved_group,
        "store_dir": str(resolved_store),
        **_stats(rows),
        "by_category": {
            cat: _stats([r for r in rows if r["category"] == cat]) for cat in categories
        },
        "tasks": rows,
        "ui_command": shlex.join(ui_argv),
    }
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (output / "report.md").write_text(_report(summary), encoding="utf-8")
    return summary


def run_suite(args: argparse.Namespace) -> int:
    validate_registry(ALL_TASKS, strict_quotas=False)
    unknown = (set(args.task) - {t.id for t in ALL_TASKS}) | (
        set(args.category) - CATEGORY_QUOTAS.keys()
    )
    if unknown:
        raise ValueError("Unknown task or category: " + ", ".join(sorted(unknown)))
    tasks = [
        t
        for t in ALL_TASKS
        if (not args.category or t.category in args.category)
        and (not args.task or t.id in args.task)
        and not (args.skip_network and t.requires_network)
    ]
    if args.list:
        for task in tasks:
            print(f"{task.id}\t{task.category}\t{task.difficulty}\t{task.title}")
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
    )
    print(f"Passed {summary['passed']}/{summary['total']}. Report: {out_dir / 'report.md'}")
    return int(summary["passed"] != summary["total"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-tag", default=_default_tag())
    group_opt = parser.add_mutually_exclusive_group()
    group_opt.add_argument(
        "--group",
        help="Group name assigned to trajectories (defaults to virgo-50/<run-tag>)",
    )
    group_opt.add_argument(
        "--no-group",
        action="store_true",
        help="Leave imported trajectories ungrouped",
    )
    parser.add_argument(
        "--store-dir",
        type=Path,
        default=None,
        help="AgentEval ledger directory (defaults to ~/.agenteval or $AGENTEVAL_STORE_DIR)",
    )
    parser.add_argument("--out-dir", type=Path)
    cmd = parser.add_mutually_exclusive_group()
    cmd.add_argument("--virgo-python", type=Path)
    cmd.add_argument("--virgo-cmd", help="Shell-quoted Virgo command")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--category", action="append", default=[])
    parser.add_argument("--task", action="append", default=[])
    parser.add_argument("--skip-network", action="store_true")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout-scale", type=float, default=1.0)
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
