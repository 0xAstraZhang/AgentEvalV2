"""Root CLI command group for AgentEval."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path

import click

from agenteval import __version__
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.protocol.validation import DEFAULT_MAX_RECORD_BYTES
from agenteval.storage import AgentEvalStore


@click.group(help="AgentEval: Domain-agnostic agent evaluation and trajectory attribution CLI.")
@click.version_option(version=__version__, prog_name="agenteval")
def cli() -> None:
    """Root command group."""


@cli.command()
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--store-dir",
    envvar="AGENTEVAL_STORE_DIR",
    default=".agenteval",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=True,
)
@click.option("--run-id", help="Import records under this run ID.")
@click.option(
    "--max-record-bytes",
    type=click.IntRange(min=1),
    default=DEFAULT_MAX_RECORD_BYTES,
    show_default=True,
)
@click.option("--redact-pattern", multiple=True, help="Additional secret pattern (repeatable).")
@click.option(
    "--no-default-redaction", is_flag=True, help="Use only the supplied redaction patterns."
)
@click.option("--json", "as_json", is_flag=True, help="Print a machine-readable ingest report.")
def ingest(
    path: Path,
    store_dir: Path,
    run_id: str | None,
    max_record_bytes: int,
    redact_pattern: tuple[str, ...],
    no_default_redaction: bool,
    as_json: bool,
) -> None:
    """Import a UTP JSONL file or a directory of trace files."""
    config = RedactionConfig(
        enabled=bool(redact_pattern) or not no_default_redaction,
        custom_patterns=list(redact_pattern), use_default_patterns=not no_default_redaction
    )
    if no_default_redaction:
        config.header_names = ()
    try:
        redactor = Redactor(config)
        with AgentEvalStore(store_dir) as store:
            report = store.ingest_path(
                path, redactor=redactor, max_record_bytes=max_record_bytes, run_id_override=run_id
            )
    except (ValueError, re.error, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    counts = asdict(report)
    click.echo(json.dumps(counts) if as_json else " ".join(f"{k}={v}" for k, v in counts.items()))


if __name__ == "__main__":
    cli()
