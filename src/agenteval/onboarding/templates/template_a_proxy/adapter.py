"""Run a target CLI through a private proxy or attach to an existing capture."""

import argparse
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx

from agenteval.onboarding.trial import TrialTrace, trial_arguments


@contextmanager
def proxy(args, trial):
    if args.proxy:
        if not args.capture:
            raise ValueError("--proxy needs the existing proxy's --capture JSONL path")
        yield args.proxy.rstrip("/"), args.capture
        return
    with TemporaryDirectory() as temp:
        capture = Path(temp) / "proxy.jsonl"
        url = f"http://127.0.0.1:{args.port}"
        command = [
            sys.executable,
            "-m",
            "agenteval.cli.main",
            "proxy",
            "--upstream",
            args.upstream,
            "--port",
            str(args.port),
            "--output",
            str(capture),
            "--run-id",
            trial.run,
            "--default-trial-id",
            trial.trial,
        ]
        with subprocess.Popen(command) as proc, httpx.Client(trust_env=False, timeout=1) as client:
            try:
                deadline = monotonic() + 10
                while proc.poll() is None and monotonic() < deadline:
                    try:
                        if client.get(url + "/health").json().get("run_id") == trial.run:
                            break
                    except (httpx.HTTPError, ValueError):
                        pass
                    sleep(0.05)
                else:
                    raise RuntimeError("Private capture proxy did not become ready")
                yield url, capture
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait()
                if capture.exists():
                    trial.merge(capture)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    trial_arguments(parser)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--upstream", help="Start a private capture proxy for this provider base URL")
    mode.add_argument("--proxy", help="Connect to this running proxy")
    parser.add_argument("--capture", type=Path, help="Existing proxy's JSONL output")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        parser.error("Supply the target command after --")
    with TrialTrace(args.output, args.run_id, args.trial_id, args.task_id) as trial:
        with proxy(args, trial) as (url, capture):
            # Use the target's existing extra-header option when sharing a proxy.
            headers = json.dumps(trial.headers)
            env = os.environ | {
                "OPENAI_BASE_URL": url + "/v1",
                "ANTHROPIC_BASE_URL": url,
                "AGENTEVAL_HEADERS": headers,
                "AGENTEVAL_RUN_ID": trial.run,
                "AGENTEVAL_TRIAL_ID": trial.trial,
            }
            try:
                subprocess.run(
                    [arg.replace("{headers}", headers) for arg in cmd], env=env, check=True
                )
            finally:
                if args.proxy:
                    trial.merge(capture)


if __name__ == "__main__":
    main()
