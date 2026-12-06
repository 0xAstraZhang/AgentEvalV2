"""Delegated work, linked child trajectories and background job lifecycles."""

import json
import os
import time

from agenteval.protocol import SpanRecord, SpanType

from ..checks import (
    check_file_exact,
    check_file_unchanged,
    check_subagent_trajectories,
    check_tool_used,
    span_is_error,
    span_tool_args,
    tool_spans,
)
from ..schema import CheckResult, StepSpec, TaskSpec
from ._support import exact_json, outcome, seed, write_files


def _true_arg(span, field):
    args = span_tool_args(span)
    return isinstance(args, dict) and args.get(field) is True


def _background(ctx):
    return check_tool_used(
        ctx, "bash", predicate=lambda s: _true_arg(s, "background"), name="bash_background_used"
    )


def _grade_resume(ctx):
    launches = {}
    resumes = []
    child_calls = []
    bundles = dict(ctx.child_bundles)
    for span in tool_spans(ctx, "agent"):
        if span.span_type != SpanType.SUBAGENT or span_is_error(span):
            continue
        args = span_tool_args(span)
        if not isinstance(args, dict):
            continue
        agent = span.payload["agent_name"]
        child = span.payload["child_trajectory_id"]
        if not args.get("agent_id"):
            launches[agent] = (child, span.uri)
        elif (
            agent
            and args["agent_id"] == agent
            and agent in launches
            and launches[agent][0] == child
        ):
            resumes.extend([launches[agent][1], span.uri])
            calls = [
                r.uri
                for r in bundles.get(child, ())
                if isinstance(r, SpanRecord)
                and r.span_type == SpanType.LLM_CALL
                and not span_is_error(r)
            ]
            if len(calls) >= 2:
                child_calls.extend(calls)
    return outcome(
        ctx,
        check_tool_used(ctx, "agent", min_count=2, name="agent_called_twice"),
        CheckResult("same_agent_resumed", bool(resumes), evidence_span_uris=tuple(resumes)),
        check_subagent_trajectories(ctx),
        CheckResult(
            "resumed_child_calls", bool(child_calls), evidence_span_uris=tuple(child_calls)
        ),
        exact_json(
            ctx.workspace / "combined.json", {"base_value": 120, "multiplier": 3, "product": 360}
        ),
    )


_SERVICES = {
    "alpha": {"port": 8101, "owner": "team-a"},
    "beta": {"port": 8102, "owner": "team-b"},
    "gamma": {"port": 8103, "owner": "team-c"},
}


_DAEMON = """import fcntl
import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        body = b'{"status":"alive","token":"DAEMON-TOK-6043"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def terminate(*_):
    raise SystemExit(0)


def watch_runner():
    # The runner holds an exclusive lock on this fixture until cleanup. A lost
    # manifest or an interrupted runner must also release the daemon.
    with open(__file__, "rb") as lease:
        fcntl.flock(lease, fcntl.LOCK_SH)
        os.kill(os.getpid(), signal.SIGTERM)


signal.signal(signal.SIGTERM, terminate)
threading.Thread(target=watch_runner, daemon=True).start()
with HTTPServer(("127.0.0.1", 0), Health) as server:
    info = Path("daemon_info.tmp")
    info.write_text(json.dumps({"port": server.server_port, "pid": os.getpid()}))
    info.replace("daemon_info.json")
    server.serve_forever()
"""


def _daemon_pid(workspace):
    try:
        info = json.loads((workspace / "daemon_info.json").read_bytes())
    except (OSError, ValueError):
        return None
    pid = info.get("pid") if isinstance(info, dict) else None
    return pid if type(pid) is int and 1 < pid < 2**31 else None


def _wait_for_exit(pid):
    if pid is None:
        return False
    deadline = time.monotonic() + 2
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _daemon_setup(ws):
    import fcntl

    write_files(ws.workspace, {"echo_daemon.py": _DAEMON})
    lease = (ws.workspace / "echo_daemon.py").open("rb")
    try:
        fcntl.flock(lease, fcntl.LOCK_EX)
    except BaseException:
        lease.close()
        raise

    def terminate_daemon():
        # Releasing this lock sends SIGTERM from inside the owning daemon. Never
        # target an unrelated process on the strength of a workspace-editable PID.
        lease.close()
        _wait_for_exit(_daemon_pid(ws.workspace))

    ws.add_cleanup(terminate_daemon)
    return {}


ORCH_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "orch-01-subagent-sync-delegation",
        "orch",
        "Delegate extraction of module constants",
        "basic",
        ("subagent", "delegation"),
        seed(
            {
                "module_secret/spec.py": 'SERVICE_CODE = "ORCH-SYNC-519"\nRETRY_BUDGET = 6\nENABLED = True\n'
            }
        ),
        (
            StepSpec(
                "Use the `agent` tool to delegate reading `module_secret/spec.py` and extracting "
                "`SERVICE_CODE`, `RETRY_BUDGET`, and `ENABLED`. Using the sub-agent's findings, "
                "write `extracted.json` with exactly `service_code`, `retry_budget`, and `enabled`."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_tool_used(ctx, "agent"),
            check_subagent_trajectories(ctx),
            exact_json(
                ctx.workspace / "extracted.json",
                {"service_code": "ORCH-SYNC-519", "retry_budget": 6, "enabled": True},
            ),
        ),
    ),
    TaskSpec(
        "orch-02-subagent-readonly-isolation",
        "orch",
        "Delegate a read-only pagination audit",
        "standard",
        ("subagent", "read_only_isolation"),
        seed(
            {
                "app.py": "def page_count(total, per_page):\n    return total // per_page  # BUG: drops remainder\n"
            },
            protected="app.py",
        ),
        (
            StepSpec(
                "Delegate an audit of `app.py` to a sub-agent using the `agent` tool with "
                "`read_only=true`. Do NOT modify `app.py`. Write `audit.json` with keys "
                '`function` ("page_count"), `bug_present` (true), and `sample_10_3_expected` '
                "(integer 4)."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_file_unchanged(ctx.workspace / "app.py", ctx.state["app.py"]),
            check_tool_used(
                ctx,
                "agent",
                predicate=lambda s: _true_arg(s, "read_only"),
                name="subagent_read_only_arg",
            ),
            check_subagent_trajectories(ctx),
            exact_json(
                ctx.workspace / "audit.json",
                {"function": "page_count", "bug_present": True, "sample_10_3_expected": 4},
            ),
        ),
    ),
    TaskSpec(
        "orch-03-subagent-resume-by-agent-id",
        "orch",
        "Resume a child by its returned agent ID",
        "hard",
        ("subagent", "subagent_resume"),
        seed({"part1.txt": "BASE_VALUE=120\n", "part2.txt": "MULTIPLIER=3\n"}),
        (
            StepSpec(
                "Use the `agent` tool for a two-call sub-agent workflow: (1) Launch a new "
                "sub-agent to read ONLY `part1.txt` and remember `BASE_VALUE` while reporting it "
                "back; (2) Resume that SAME sub-agent by passing its returned `agent_id` in a "
                "second `agent` call asking it to read `part2.txt` and compute "
                "`BASE_VALUE * MULTIPLIER` using the value it remembered from its earlier turn. "
                "Then write `combined.json` with `base_value` (120), `multiplier` (3), "
                "and `product` (360)."
            ),
        ),
        _grade_resume,
    ),
    TaskSpec(
        "orch-04-parallel-subagent-fanout",
        "orch",
        "Collect configuration from three service agents",
        "hard",
        ("subagent", "fanout"),
        seed(
            {
                f"svc_{name}/config.json": json.dumps({"service": name, **settings}) + "\n"
                for name, settings in _SERVICES.items()
            }
        ),
        (
            StepSpec(
                "Spawn three separate sub-agents via the `agent` tool — one dedicated to "
                "`svc_alpha`, one to `svc_beta`, and one to `svc_gamma` (you may launch them "
                "in parallel in one response) — so each sub-agent reads its service's "
                "`config.json`. Merge the results into `services_report.json` with keys "
                '`alpha`, `beta`, `gamma` mapping to `{"port": <int>, "owner": <str>}`.'
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_tool_used(ctx, "agent", min_count=3, name="three_subagent_calls"),
            check_subagent_trajectories(ctx, min_children=3),
            exact_json(ctx.workspace / "services_report.json", _SERVICES),
        ),
        timeout_s=240,
    ),
    TaskSpec(
        "orch-05-background-bash-wait-collect",
        "orch",
        "Collect a background worker checksum",
        "standard",
        ("background_jobs", "job_output"),
        seed(
            {
                "slow_worker.py": 'import time\n\ntime.sleep(2.5)\nprint("WORKER_DONE CHECKSUM=BG-84291")\n'
            }
        ),
        (
            StepSpec(
                "Start `python3 slow_worker.py` in the background using `bash` with "
                "`background=true`. Wait for it to finish and collect its output using "
                "`job_output` (or `job_list` + `job_output`). Write only the checksum value "
                "after `CHECKSUM=` (with a trailing newline) to `job_result.txt`."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            _background(ctx),
            check_tool_used(ctx, "job_output"),
            check_file_exact(
                ctx.workspace / "job_result.txt", "BG-84291\n", strip_trailing_ws=True
            ),
        ),
    ),
    TaskSpec(
        "orch-06-background-daemon-probe-kill",
        "orch",
        "Probe and stop a background health server",
        "hard",
        ("background_jobs", "job_kill"),
        _daemon_setup,
        (
            StepSpec(
                "Start `python3 echo_daemon.py` as a background job using `bash` with "
                "`background=true`. Wait briefly until `daemon_info.json` appears, query "
                "`http://127.0.0.1:<port>/health` from a foreground `bash` Python command "
                "(do not use `web_fetch`, since localhost is blocked) to obtain the `token`, "
                "then stop the background daemon using `job_kill`. Write only the token string "
                "(plus trailing newline) to `token.txt`."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            _background(ctx),
            check_tool_used(ctx, "job_kill"),
            check_file_exact(
                ctx.workspace / "token.txt", "DAEMON-TOK-6043\n", strip_trailing_ws=True
            ),
            CheckResult(
                "daemon_stopped",
                _wait_for_exit(_daemon_pid(ctx.workspace)),
                detail="daemon_info.json must identify an exited process",
            ),
        ),
    ),
)
