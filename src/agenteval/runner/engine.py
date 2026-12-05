"""Bounded trial execution and incremental ledger checkpoints."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import httpx

from agenteval.graders import GraderContext, build_grader
from agenteval.protocol import (
    BlobRecord,
    GradeDimension,
    GradeRecord,
    Outcome,
    RunMetaRecord,
    SpanRecord,
    TrialEndRecord,
    TrialStartRecord,
)
from agenteval.protocol.validation import StreamDiagnostic, iter_utp_jsonl
from agenteval.storage import AgentEvalStore

from .adapters import AdapterStopped, TrialContext, drive_target, run_custom_grader
from .manifest import RunManifest
from .user_sim import UserSimConfig, UserSimulator


@dataclass
class RunExecutionReport:
    run_id: str
    executed: int
    skipped: int
    outcomes: dict[str, int]


def _capture(scratch, ctx):
    records = []
    errors = []
    for path in sorted(scratch.glob("*.jsonl")):
        for item in iter_utp_jsonl(path):
            if isinstance(item, StreamDiagnostic):
                errors.append(f"{path.name}:{item.line_number} {item.code}")
            elif isinstance(item, BlobRecord):
                records.append(item)
            elif isinstance(item, (SpanRecord, GradeRecord)):
                if (item.run_id, item.trial_id) == (ctx.run_id, ctx.trial_id):
                    records.append(item)
                else:
                    errors.append(f"{path.name}: record belongs to another trial")
    return records, errors


async def _dialog(manifest, ctx, task, scratch, transport, end):
    config = manifest.user_sim
    if task.user_sim:
        base = config.model_dump() if config else {}
        config = UserSimConfig.model_validate(base | task.user_sim.model_dump(exclude_unset=True))
    async with drive_target(manifest.target, ctx, scratch, config is not None, transport) as send:
        if config is None:
            message = ctx.input_payload
            if isinstance(message, dict):
                message = message.get(manifest.target.message_field, message)
            end.final_output = await send(message)
            return
        sim = UserSimulator(config, input_payload=task.input_payload, http_transport=transport)
        budget = min(manifest.execution.max_turns, config.max_turns)
        for idx in range(budget + 1):
            # At the boundary a known scripted stop is free. Do not buy another model turn.
            if idx == budget and not (
                config.mode == "scripted" and sim.scripted_stop(ctx.conversation, idx)
            ):
                end.outcome = Outcome.TIMEOUT
                end.error_summary = f"Reached max_turns ({budget})"
                return
            ctx.turn_idx = idx
            turn = await sim.next_turn(ctx.conversation, idx)
            payload = turn.model_dump(exclude={"duration_ms"})
            if ctx.conversation:
                payload["previous_assistant_reply"] = ctx.conversation[-1]["content"]
            ctx.emit_span("user_sim", payload, duration_ms=turn.duration_ms)
            if turn.should_terminate:
                return
            ctx.conversation.append(dict(role="user", content=turn.utterance))
            end.final_output = await send(turn.utterance)
            ctx.conversation.append(dict(role="assistant", content=end.final_output))


def _interrupted(end, outcome, message):
    end.partial = True
    end.outcome = outcome
    end.error_summary = message


async def _attempt(store, run_id, manifest, task, graders, transport):
    key = dict(run_id=run_id, trial_id=task.trial_id)
    started = monotonic()
    timeout = manifest.execution.timeout_seconds
    start = TrialStartRecord(
        **key,
        task_id=task.task_id,
        task_digest=task.task_digest,
        input_payload=task.input_payload,
        started_at=datetime.now(UTC).isoformat(),
    )
    end = TrialEndRecord(**key, outcome=Outcome.UNSCORED)
    with TemporaryDirectory(prefix="agenteval-") as temp:
        scratch = Path(temp).resolve()
        workdir = Path.cwd()
        if manifest.execution.isolated_workspace:
            workdir = scratch / "work"
            workdir.mkdir()
        ctx = TrialContext(
            **key,
            task_id=task.task_id,
            input_payload=task.input_payload,
            pre_step_snapshot=task.pre_step_snapshot,
            workdir=workdir,
            trace_out=scratch / "events.jsonl",
        )
        try:
            await asyncio.wait_for(_dialog(manifest, ctx, task, scratch, transport, end), timeout)
        except AdapterStopped as exc:
            end.final_output = exc.end.final_output
            end.outcome = Outcome.TIMEOUT if exc.end.outcome == Outcome.TIMEOUT else Outcome.ERROR
            end.partial = exc.end.partial or end.outcome == Outcome.ERROR
            end.error_summary = str(exc)
        except TimeoutError:
            _interrupted(end, Outcome.TIMEOUT, f"Trial exceeded {timeout:g}s deadline")
        except asyncio.CancelledError:
            _interrupted(end, Outcome.ERROR, "Trial execution cancelled")
            raise
        except Exception as exc:
            _interrupted(end, Outcome.ERROR, f"{type(exc).__name__}: {exc}")
        finally:
            end.duration_ms = (monotonic() - started) * 1000
            end.ended_at = datetime.now(UTC).isoformat()
            records, errors = _capture(scratch, ctx)
            if errors and not end.partial:
                _interrupted(end, Outcome.ERROR, ", ".join(errors))
            store.save_attempt(start, records, end)

    if end.outcome != Outcome.UNSCORED or not graders:
        return end.outcome
    context = GraderContext.from_store(
        store, run_id, task.trial_id, task.model_dump(exclude={"user_sim"})
    )
    grades = []

    async def evaluate():
        for spec, grader in zip(manifest.graders, graders, strict=True):
            try:
                if (spec.get("type") or spec.get("name")) == "custom_python":
                    grade = await run_custom_grader(spec, context)
                else:
                    grade = await grader.grade(context)
            except Exception as exc:
                grade = context.result(
                    grader,
                    dimensions=[
                        GradeDimension(
                            name="grader_error", rationale=f"{type(exc).__name__}: {exc}"
                        )
                    ],
                )
            grades.append(grade)

    try:
        await asyncio.wait_for(evaluate(), max(0, timeout - (monotonic() - started)))
        if any(g.passed is False for g in grades):
            end.outcome = Outcome.FAIL
        elif all(g.passed is True for g in grades):
            end.outcome = Outcome.PASS
    except TimeoutError:
        _interrupted(end, Outcome.TIMEOUT, f"Trial exceeded {timeout:g}s deadline during grading")
    except asyncio.CancelledError:
        _interrupted(end, Outcome.ERROR, "Grading cancelled")
        raise
    finally:
        store.finish_grading(end, grades)
    return end.outcome


async def run_manifest(
    manifest: RunManifest,
    *,
    store_dir: Path = Path(".agenteval"),
    run_id_override: str | None = None,
    concurrency_override: int | None = None,
    resume: bool | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> RunExecutionReport:
    run_id = (
        run_id_override if run_id_override is not None else manifest.run_id or "run-" + uuid4().hex
    )
    meta = RunMetaRecord(
        run_id=run_id,
        sut_name=manifest.sut_name,
        sut_version=manifest.sut_version,
        git_commit=manifest.git_commit,
        created_at=datetime.now(UTC).isoformat(),
    )
    concurrency = (
        manifest.execution.concurrency if concurrency_override is None else concurrency_override
    )
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    gate = asyncio.Semaphore(concurrency)
    resume = manifest.execution.resume if resume is None else resume
    graders = [build_grader(spec, http_transport=http_transport) for spec in manifest.graders]
    with AgentEvalStore(store_dir) as store:
        store.start_run(meta)

        async def run_task(task):
            async with gate:
                if resume:
                    prior = store.get_trial(run_id, task.trial_id)
                    if (
                        prior
                        and not prior["partial"]
                        and prior["outcome"] in ("PASS", "FAIL", "TIMEOUT")
                    ):
                        return True, prior["outcome"]
                outcome = await _attempt(store, run_id, manifest, task, graders, http_transport)
                return False, outcome

        # On cancellation or a ledger failure, join all writers before closing the store.
        tasks = [asyncio.create_task(run_task(task)) for task in manifest.tasks]
        try:
            results = await asyncio.gather(*tasks)
        finally:
            for pending in tasks:
                pending.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    skipped = sum(skip for skip, _ in results)
    return RunExecutionReport(
        run_id, len(results) - skipped, skipped, dict(Counter(o for _, o in results))
    )
