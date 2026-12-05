"""Offline and probe-driven audits of external UTP adapters."""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import signal
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Literal

from agenteval.protocol import SpanRecord, SpanStatus, SpanType, TrialEndRecord
from agenteval.protocol.validation import StreamDiagnostic, numbered_utp_jsonl


@dataclass
class VerificationIssue:
    gate: str
    code: str
    severity: Literal["error", "warning"]
    message: str
    fix_hint: str
    span_uri: str | None = None
    line_number: int | None = None


@dataclass
class GateResult:
    name: str
    status: Literal["pass", "fail", "skipped"] = "pass"
    issues: list[VerificationIssue] = field(default_factory=list)

    def issue(self, code, message, hint, *, severity="error", uri=None, line=None):
        self.issues.append(VerificationIssue(self.name, code, severity, message, hint, uri, line))
        if severity == "error":
            self.status = "fail"


@dataclass
class ProbeResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass
class VerificationReport:
    gates: list[GateResult]
    probe: ProbeResult | None = None

    @property
    def passed(self) -> bool:
        return all(g.status != "fail" for g in self.gates) and (
            self.probe is None or (self.probe.exit_code == 0 and not self.probe.timed_out)
        )

    def to_json(self):
        return json.dumps({"passed": self.passed, **asdict(self)}, ensure_ascii=False)

    def format_text(self):
        lines = ["PASS" if self.passed else "FAIL"]
        if self.probe:
            p = self.probe
            lines.append(f"probe exit={p.exit_code}" + (" (timeout)" if p.timed_out else ""))
            lines.extend(s for s in (p.stdout, p.stderr) if s)
        for gate in self.gates:
            label = "SKIP" if gate.status == "skipped" else gate.status.upper()
            lines.append(f"{gate.name} {label}")
            for issue in gate.issues:
                line = f" (line {issue.line_number})" if issue.line_number else ""
                lines.append(
                    f"  [{issue.code}] {issue.severity} {issue.message}{line} — {issue.fix_hint}"
                )
        return "\n".join(lines)


def _run_probe(command, trace_out, timeout):
    # Drain both pipes even after reaching the limit, including when a child is noisy.
    limit = 8192
    outputs = [bytearray(), bytearray()]
    deadline = monotonic() + timeout
    env = os.environ | {"AGENTEVAL_TRACE_OUT": str(trace_out.resolve())}
    timed_out = False
    with (
        subprocess.Popen(
            command,
            shell=True,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as proc,
        selectors.DefaultSelector() as selector,
    ):
        for i, stream in enumerate((proc.stdout, proc.stderr)):
            selector.register(stream, selectors.EVENT_READ, i)
        try:
            while selector.get_map():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    dest = outputs[key.data]
                    dest.extend(chunk[: limit + 1 - len(dest)])
            proc.wait(timeout=max(0, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    out, err = [
        b[:limit].decode(errors="replace") + ("…" if len(b) > limit else "") for b in outputs
    ]
    return ProbeResult(proc.returncode, out, err, timed_out)


def _check_completeness(span, number, gate):
    p = span.payload
    loc = {"uri": span.uri, "line": number}
    if span.span_type == SpanType.LLM_CALL:
        required = [("system_prompt", "system_prompt_ref"), ("messages", "messages_blob_ref")]
        missing = []
        if p["response_received"] is not False:
            required.append(("response_message", "response_blob_ref"))
            if p["http_status"] is None:
                missing.append("http_status")
        missing.extend(key for key, ref in required if p[key] is None and not p[ref])
        if span.duration_ms is None:
            missing.append("duration_ms")
        if missing:
            gate.issue(
                "INCOMPLETE_SPAN",
                f"llm_call {span.uri} missing {', '.join(missing)}",
                "Check the LLM client hook or route requests through agenteval proxy.",
                **loc,
            )
        if span.status == SpanStatus.OK and p["response_received"] is not False:
            tokens = [k for k in ("input_tokens", "output_tokens") if p[k] is None]
            if tokens:
                gate.issue(
                    "MISSING_USAGE",
                    f"{span.uri} missing {', '.join(tokens)}",
                    "Capture provider usage when available and keep unknown metrics null.",
                    severity="warning",
                    **loc,
                )
    elif span.span_type == SpanType.TOOL_CALL and p["is_error"] is False:
        missing = [
            k for k in ("raw_arguments", "raw_result") if p[k] is None and not p[k + "_blob_ref"]
        ]
        if missing:
            gate.issue(
                "MISSING_TOOL_IO",
                f"{span.uri} missing {', '.join(missing)}",
                "Record the full tool input and result in the external hook.",
                severity="warning",
                **loc,
            )


def _check_times(span, number, gate):
    loc = {"uri": span.uri, "line": number}
    closed_times = False
    if span.started_at is not None and span.ended_at is not None:
        try:
            closed_times = datetime.fromisoformat(span.started_at) <= datetime.fromisoformat(
                span.ended_at
            )
        except (ValueError, TypeError):
            pass
        if not closed_times:
            gate.issue(
                "TEMPORAL_ERROR",
                f"{span.uri} has invalid or reversed timestamps",
                "Use comparable ISO-8601 start and end timestamps from the same clock.",
                **loc,
            )
    if span.span_type == SpanType.TOOL_CALL:
        if span.status == SpanStatus.INCOMPLETE or (span.duration_ms is None and not closed_times):
            gate.issue(
                "UNCLOSED_SPAN",
                f"tool_call {span.uri} did not close",
                "Close the tool span in finally and record elapsed time.",
                **loc,
            )
        if span.payload["is_error"] is None:
            gate.issue(
                "MISSING_IS_ERROR",
                f"tool_call {span.uri} missing is_error",
                "Set is_error explicitly to true or false at tool exit.",
                **loc,
            )


def _check_parents(nodes, gate):
    # Only keep IDs and source locations. Walk every edge, including repeated span IDs
    # in different turns, without recursion on long traces.
    done = set()
    for root in nodes:
        if root in done:
            continue
        active = {root}
        stack = [(root, iter(nodes[root]))]
        while stack:
            node, parents = stack[-1]
            edge = next(parents, None)
            if edge is None:
                stack.pop()
                active.remove(node)
                done.add(node)
                continue
            parent, uri, line = edge
            target = (node[0], node[1], parent)
            if target not in nodes:
                gate.issue(
                    "CAUSAL_ERROR",
                    f"{uri} references missing parent {parent}",
                    "Emit the parent span in the same run and trial.",
                    uri=uri,
                    line=line,
                )
            elif target in active:
                gate.issue(
                    "CAUSAL_ERROR",
                    f"Parent cycle at {uri}",
                    "Remove the cyclic parent link.",
                    uri=uri,
                    line=line,
                )
            elif target not in done:
                active.add(target)
                stack.append((target, iter(nodes[target])))


def _git_gate(repo, allowed_paths, gate):
    if repo is None:
        gate.status = "skipped"
        return
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all", "-z"],
            capture_output=True,
            env=os.environ | {"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except OSError as exc:
        gate.issue("GIT_ERROR", str(exc), "Install Git and check the SUT repository path.")
        return
    if proc.returncode:
        detail = proc.stderr.decode(errors="replace").strip()
        if "not a git repository" in detail:
            gate.status = "skipped"
            gate.issue(
                "NO_GIT_REPO", detail, "Supply a Git worktree to check edits.", severity="warning"
            )
        else:
            gate.issue("GIT_ERROR", detail, "Use a readable SUT worktree.")
        return
    paths = []
    entries = iter(proc.stdout.rstrip(b"\0").split(b"\0")) if proc.stdout else iter(())
    for entry in entries:
        paths.append(Path(os.fsdecode(entry[3:])))
        if b"R" in entry[:2] or b"C" in entry[:2]:
            paths.append(Path(os.fsdecode(next(entries))))
    allowed = tuple(Path(p) for p in allowed_paths)
    invasive = [str(p) for p in paths if not any(p.is_relative_to(a) for a in allowed)]
    if invasive:
        gate.issue(
            "INVASIVE_EDIT",
            "Touched " + ", ".join(sorted(set(invasive))),
            "Revert business core edits and move adapter changes into an allowed path.",
        )


def _files(path: Path):
    if path.is_dir():
        return sorted(p for p in path.rglob("*.jsonl") if p.is_file())
    return [path] if path.is_file() else []


def _signature(path):
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _prefix(path, size):
    """Identify an unchanged prefix and its last physical line without loading it all."""
    digest = hashlib.sha256()
    lines = 0
    tail = b""
    with path.open("rb") as source:
        while size and (chunk := source.read(min(size, 1024 * 1024))):
            digest.update(chunk)
            lines += chunk.count(b"\n")
            tail = chunk[-1:]
            size -= len(chunk)
    return digest.digest(), lines + int(bool(tail) and tail != b"\n")


def _probe_outputs(command, path, timeout):
    before = {}
    for source in _files(path):
        signature = _signature(source)
        before[source] = (signature, _prefix(source, signature[1]))
    result = _run_probe(command, path, timeout)
    fresh = {}
    sources = _files(path)
    for source in sources:
        current = _signature(source)
        if source not in before:
            fresh[source] = 0
            continue
        old, prefix = before[source]
        if current == old:
            continue
        appended = (
            current[0] == old[0] and current[1] > old[1] and _prefix(source, old[1]) == prefix
        )
        fresh[source] = prefix[1] if appended else 0
    return result, sources, fresh


def verify_adapter(
    trace: Path | None = None,
    *,
    adapter_cmd: str | None = None,
    trace_out: Path | None = None,
    timeout: float = 60,
    sut_repo: Path | None = None,
    allowed_paths=("eval_adapter/",),
) -> VerificationReport:
    if (trace is None) == (adapter_cmd is None) or (trace_out is None) != (adapter_cmd is None):
        raise ValueError("Supply either --trace or both --adapter-cmd and --trace-out")
    if timeout <= 0:
        raise ValueError("Probe timeout must be positive")
    protocol, completeness, causal, non_invasive = gates = [
        GateResult(name) for name in ("protocol", "completeness", "causal_closure", "non_invasive")
    ]
    report = VerificationReport(gates)
    path = Path(trace if trace is not None else trace_out)
    nodes = defaultdict(list)
    active, ended = set(), set()
    fresh = None
    observed_span = False
    try:
        if adapter_cmd is not None:
            report.probe, sources, fresh = _probe_outputs(adapter_cmd, path, timeout)
            if not fresh:
                protocol.issue(
                    "TRACE_NOT_PRODUCED",
                    f"Probe produced no fresh trace at {path}",
                    "Write probe records to AGENTEVAL_TRACE_OUT.",
                )
        else:
            sources = _files(path)
        if adapter_cmd is None and not path.exists():
            protocol.issue(
                "PROTOCOL_ERROR",
                f"Trace path does not exist: {path}",
                "Pass an existing JSONL file or directory.",
            )
        for source in sources:
            for number, item in numbered_utp_jsonl(source):
                if isinstance(item, StreamDiagnostic):
                    protocol.issue(
                        "PROTOCOL_ERROR",
                        f"{source}: {item.code} {item.message}",
                        "Repair this line to match the UTP v1 record schema.",
                        line=number,
                    )
                elif isinstance(item, TrialEndRecord):
                    ended.add((item.run_id, item.trial_id))
                elif isinstance(item, SpanRecord):
                    if fresh is None or (source in fresh and number > fresh[source]):
                        observed_span = True
                    active.add((item.run_id, item.trial_id))
                    _check_completeness(item, number, completeness)
                    _check_times(item, number, causal)
                    parents = nodes[item.run_id, item.trial_id, item.span_id]
                    if item.parent_span_id is not None:
                        parents.append((item.parent_span_id, item.uri, number))
    except OSError as exc:
        protocol.issue(
            "PROTOCOL_ERROR", str(exc), "Check the probe command and trace file permissions."
        )
    if not observed_span:
        protocol.issue(
            "EMPTY_TRACE",
            "Probe emitted zero valid spans" if adapter_cmd else "Trace contains zero valid spans",
            "Exercise one real adapter call and emit a span record.",
        )
    for run, trial in sorted(active - ended):
        protocol.issue(
            "MISSING_TRIAL_END",
            f"{run}/{trial} has spans without trial_end",
            "Emit trial_end when the external trial finishes.",
            severity="warning",
        )
    _check_parents(nodes, causal)
    _git_gate(sut_repo, allowed_paths, non_invasive)
    return report
