"""External SDK hook example. Pass --entry module:function for a local probe(trace)."""

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import import_module
from time import monotonic
from traceback import format_exc
from uuid import uuid4

from agenteval.onboarding.trial import TrialTrace, trial_arguments
from agenteval.protocol import SpanRecord


class TraceEmitter(TrialTrace):
    @contextmanager
    def span(self, span_type, turn_idx, payload, *, parent_span_id=None):
        """Wrap an actual SDK call. Populate the yielded payload with its observed result."""
        start = monotonic()
        timestamp = datetime.now(UTC).isoformat()
        span_id = uuid4().hex
        status = "ok"
        try:
            yield span_id, payload
        except BaseException as exc:
            status = "error"
            if span_type == "tool_call":
                payload.update(
                    is_error=True, error_type=type(exc).__name__, error_traceback=format_exc()
                )
            else:
                payload["raw_error"] = str(exc)
            raise
        finally:
            if span_type == "tool_call" and status == "ok":
                payload.setdefault("is_error", False)
            self.write(
                SpanRecord(
                    run_id=self.run,
                    trial_id=self.trial,
                    turn_idx=turn_idx,
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                    span_type=span_type,
                    started_at=timestamp,
                    ended_at=datetime.now(UTC).isoformat(),
                    duration_ms=(monotonic() - start) * 1000,
                    status=status,
                    payload=self.redactor.redact_value(payload),
                )
            )

    def call_tool(self, tool, arguments, turn_idx=0, parent_span_id=None):
        payload = {"tool_name": tool.__name__, "raw_arguments": arguments}
        with self.span("tool_call", turn_idx, payload, parent_span_id=parent_span_id):
            result = tool(**arguments)
            payload["raw_result"] = result
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    trial_arguments(parser)
    parser.add_argument("--entry", required=True, help="External probe(trace) function")
    args = parser.parse_args()
    module, name = args.entry.split(":", 1)
    with TraceEmitter(args.output, args.run_id, args.trial_id, args.task_id) as trace:
        trace.final_output = getattr(import_module(module), name)(trace)


if __name__ == "__main__":
    main()
