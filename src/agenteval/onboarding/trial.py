"""Shared trial envelope for the standalone adapter entrypoints."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from agenteval.protocol import (
    BlobRecord,
    RunMetaRecord,
    SpanRecord,
    TrialEndRecord,
    TrialStartRecord,
)
from agenteval.protocol.redaction import Redactor
from agenteval.protocol.validation import StreamDiagnostic, numbered_utp_jsonl


class TrialTrace:
    def __init__(self, path: Path, run: str, trial: str, task: str):
        self.path = path
        self.run = run
        self.trial = trial
        self.task = task
        self.redactor = Redactor()
        self.final_output = None

    def write(self, record):
        with self.path.open("a", encoding="utf-8") as out:
            out.write(record.model_dump_json() + "\n")

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.start = monotonic()
        now = datetime.now(UTC).isoformat()
        self.write(RunMetaRecord(run_id=self.run, created_at=now, redaction_applied=True))
        self.write(
            TrialStartRecord(
                run_id=self.run, trial_id=self.trial, task_id=self.task, started_at=now
            )
        )
        return self

    def __exit__(self, exc_type, exc, tb):
        self.write(
            TrialEndRecord(
                run_id=self.run,
                trial_id=self.trial,
                ended_at=datetime.now(UTC).isoformat(),
                duration_ms=(monotonic() - self.start) * 1000,
                outcome="ERROR" if exc else "UNSCORED",
                partial=exc is not None,
                final_output=self.redactor.redact_value(self.final_output),
                error_summary=self.redactor.redact_text(str(exc)) if exc else None,
            )
        )

    @property
    def headers(self):
        return {"X-AgentEval-Trial-Id": self.trial, "X-AgentEval-Run-Id": self.run}

    def merge(self, source: Path):
        """Attach matching sidecar spans and their referenced, pre-redacted wire blobs."""
        if source.resolve() == self.path.resolve():
            raise ValueError("Use separate sidecar and adapter output files")
        refs = set()
        for _, item in numbered_utp_jsonl(source):
            if isinstance(item, StreamDiagnostic):
                raise ValueError(f"{source}:{item.line_number} {item.code}")
            if isinstance(item, SpanRecord) and (item.run_id, item.trial_id) == (
                self.run,
                self.trial,
            ):
                payload = self.redactor.redact_value(item.payload)
                documents = payload["documents"] if item.span_type == "retrieval" else []
                for obj in [payload, *documents]:
                    refs.update(
                        v.removeprefix("sha256:")
                        for k, v in obj.items()
                        if k.endswith("_ref") and isinstance(v, str)
                    )
                self.write(
                    item.model_copy(
                        update={
                            "payload": payload,
                            "metadata": self.redactor.redact_value(item.metadata),
                        }
                    )
                )
        if refs:
            for _, item in numbered_utp_jsonl(source):
                if isinstance(item, BlobRecord) and item.sha256 in refs:
                    if self.redactor.redact_value(item.content) != item.content:
                        raise ValueError("Redact sidecar blobs before computing their SHA-256")
                    self.write(item)


def trial_arguments(parser):
    parser.add_argument(
        "--output",
        type=Path,
        default=os.environ.get("AGENTEVAL_TRACE_OUT")
        or Path(sys.argv[0]).resolve().with_name("trace.jsonl"),
    )
    parser.add_argument(
        "--run-id", default=os.environ.get("AGENTEVAL_RUN_ID") or "run-" + uuid4().hex
    )
    parser.add_argument(
        "--trial-id", default=os.environ.get("AGENTEVAL_TRIAL_ID") or "trial-" + uuid4().hex
    )
    parser.add_argument("--task-id", default="probe")
