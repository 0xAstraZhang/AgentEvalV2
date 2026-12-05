"""Multi-turn black-box HTTP/SSE adapter. Customize the service envelope here."""

import argparse
from pathlib import Path
from uuid import uuid4

import httpx

from agenteval.onboarding.trial import TrialTrace, trial_arguments
from agenteval.proxy.parsers import SSEFrames, json_body


def read_events(response, session):
    events = []

    def event(name, raw):
        nonlocal session
        data = json_body(raw)
        if isinstance(data, dict) and data.get("session_id"):
            session = data["session_id"]
        events.append({"event": name, "data": raw.decode()})

    stream = SSEFrames(event)
    for chunk in response.iter_bytes():
        stream.feed(chunk)
    stream.finish()
    return events, session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    trial_arguments(parser)
    parser.add_argument("--url", required=True)
    parser.add_argument("--session-id", default=uuid4().hex)
    parser.add_argument("--message", action="append", required=True)
    parser.add_argument("--sidecar", action="append", type=Path, default=[])
    args = parser.parse_args()
    session = args.session_id
    with (
        TrialTrace(args.output, args.run_id, args.trial_id, args.task_id) as trial,
        httpx.Client() as client,
    ):
        try:
            for turn, message in enumerate(args.message):
                headers = trial.headers | {"X-AgentEval-Turn-Idx": str(turn)}
                with client.stream(
                    "POST",
                    args.url,
                    headers=headers,
                    json={"message": message, "session_id": session},
                ) as response:
                    response.raise_for_status()
                    session = response.headers.get("x-session-id", session)
                    if "text/event-stream" in response.headers.get("content-type", ""):
                        trial.final_output, session = read_events(response, session)
                    else:
                        response.read()
                        data = response.json()
                        if isinstance(data, dict) and data.get("session_id"):
                            session = data["session_id"]
                        trial.final_output = data
        finally:
            for sidecar in args.sidecar:
                trial.merge(sidecar)


if __name__ == "__main__":
    main()
