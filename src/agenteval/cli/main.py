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


@cli.command()
@click.option("--upstream", required=True)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=click.IntRange(1, 65535), default=8787, show_default=True)
@click.option("--run-id")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path))
@click.option("--store-dir", type=click.Path(file_okay=False, path_type=Path))
@click.option("--provider", type=click.Choice(["auto", "openai", "anthropic"]), default="auto")
@click.option("--default-trial-id")
@click.option("--redact-pattern", multiple=True)
@click.option(
    "--no-default-redaction",
    is_flag=True,
    help="Disable built-in text patterns. Credential headers are always masked.",
)
@click.option("--allow-upstream-header", is_flag=True)
def proxy(
    upstream,
    host,
    port,
    run_id,
    output,
    store_dir,
    provider,
    default_trial_id,
    redact_pattern,
    no_default_redaction,
    allow_upstream_header,
):
    """Proxy provider HTTP requests and capture model spans."""
    import uvicorn

    from agenteval.proxy import ProxyConfig, create_proxy_app

    try:
        config = ProxyConfig(
            upstream=upstream,
            output_path=output,
            store_dir=store_dir,
            provider=provider,
            default_trial_id=default_trial_id,
            allow_upstream_header=allow_upstream_header,
            redactor=Redactor(
                RedactionConfig(
                    custom_patterns=list(redact_pattern),
                    use_default_patterns=not no_default_redaction,
                )
            ),
            **({"run_id": run_id} if run_id is not None else {}),
        )
    except (ValueError, re.error) as exc:
        raise click.BadParameter(str(exc)) from exc
    uvicorn.run(create_proxy_app(config), host=host, port=port)


@cli.command("verify-adapter")
@click.option("--trace", type=click.Path(path_type=Path))
@click.option("--adapter-cmd")
@click.option("--trace-out", type=click.Path(path_type=Path))
@click.option(
    "--timeout", type=click.FloatRange(min=0, min_open=True), default=60, show_default=True
)
@click.option("--sut-repo", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--allowed-path", multiple=True, default=("eval_adapter/",), show_default=True)
@click.option("--json", "as_json", is_flag=True)
def verify_adapter_command(trace, adapter_cmd, trace_out, timeout, sut_repo, allowed_path, as_json):
    """Audit an existing trace or execute an external adapter probe."""
    from agenteval.onboarding import verify_adapter

    try:
        report = verify_adapter(
            trace,
            adapter_cmd=adapter_cmd,
            trace_out=trace_out,
            timeout=timeout,
            sut_repo=sut_repo,
            allowed_paths=allowed_path,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    click.echo(report.to_json() if as_json else report.format_text())
    if not report.passed:
        raise click.exceptions.Exit(1)


@cli.group()
def onboarding():
    """Scaffold an external adapter and read the builder guide."""


@onboarding.command("show-skill")
def show_skill():
    """Print the bundled builder guide."""
    from agenteval.onboarding import get_onboarding_skill_text

    click.echo(get_onboarding_skill_text(), nl=False)


@onboarding.command("init")
@click.option("--template", required=True, type=click.Choice(["A", "B", "C"]))
@click.option("--out", required=True, type=click.Path(file_okay=False, path_type=Path))
def init_template(template, out):
    """Copy the selected external adapter into OUT."""
    from agenteval.onboarding import copy_template

    try:
        for path in copy_template(template, out):
            click.echo(path)
    except OSError as exc:
        raise click.ClickException(str(exc)) from exc


if __name__ == "__main__":
    cli()
