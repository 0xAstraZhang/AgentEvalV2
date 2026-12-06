"""Root CLI command group for AgentEval."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import asdict
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory

import click

from agenteval import __version__
from agenteval.analytics.attribution import (
    annotations,
    build_attribution_pack,
    export_badcases,
    format_attribution_text,
    search_run,
    serialize_badcases,
)
from agenteval.analytics.inspector import format_inspect_text, inspect_target
from agenteval.analytics.stats import (
    diff_runs,
    format_diff_text,
    format_summary_text,
    summarize_run,
)
from agenteval.analytics.triage import format_triage_text, triage_run
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.protocol.utp import Outcome, SpanType, canonical_json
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
    "--format",
    "source_format",
    type=click.Choice(["auto", "utp", "virgo"]),
    default="auto",
    show_default=True,
    help="Input trace format.",
)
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
    source_format: str,
    max_record_bytes: int,
    redact_pattern: tuple[str, ...],
    no_default_redaction: bool,
    as_json: bool,
) -> None:
    """Import UTP JSONL traces or Virgo session directories into the ledger."""
    from agenteval.importers.virgo import is_virgo_path, write_virgo_as_utp_dir

    config = RedactionConfig(
        enabled=bool(redact_pattern) or not no_default_redaction,
        custom_patterns=list(redact_pattern), use_default_patterns=not no_default_redaction
    )
    if no_default_redaction:
        config.header_names = ()
    try:
        redactor = Redactor(config)
        use_virgo = source_format == "virgo" or (source_format == "auto" and is_virgo_path(path))
        with AgentEvalStore(store_dir) as store:
            if use_virgo:
                with TemporaryDirectory() as tmp_dir:
                    write_virgo_as_utp_dir(path, Path(tmp_dir), run_id=run_id)
                    report = store.ingest_path(
                        Path(tmp_dir),
                        redactor=redactor,
                        max_record_bytes=max_record_bytes,
                        run_id_override=run_id,
                    )
            else:
                report = store.ingest_path(
                    path,
                    redactor=redactor,
                    max_record_bytes=max_record_bytes,
                    run_id_override=run_id,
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


@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=click.IntRange(1, 65535), default=8765, show_default=True)
@click.option(
    "--store-dir",
    envvar="AGENTEVAL_STORE_DIR",
    default=".agenteval",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=True,
)
@click.option("--open", "open_browser", is_flag=True, help="Open the workbench in your browser.")
def ui(host, port, store_dir, open_browser):
    """Serve the local evaluation workbench."""
    import webbrowser

    import uvicorn

    from agenteval.ui import create_ui_app

    app = create_ui_app(store_dir)
    if open_browser:
        address = f"[{host}]" if ":" in host else host
        webbrowser.open(f"http://{address}:{port}")
    uvicorn.run(app, host=host, port=port)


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


def _ledger_command(fn):
    @click.option(
        "--store-dir",
        envvar="AGENTEVAL_STORE_DIR",
        default=".agenteval",
        type=click.Path(file_okay=False, path_type=Path),
        show_default=True,
    )
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    @wraps(fn)
    def wrapped(*args, store_dir, **kwargs):
        try:
            with AgentEvalStore(store_dir) as store:
                return fn(store, *args, **kwargs)
        except KeyError as exc:
            raise click.ClickException(f"No matching record: {exc.args[0]}") from exc
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise click.ClickException(str(exc)) from exc

    return wrapped


@cli.command("run")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--store-dir",
    envvar="AGENTEVAL_STORE_DIR",
    default=".agenteval",
    type=click.Path(file_okay=False, path_type=Path),
    show_default=True,
)
@click.option("--run-id")
@click.option("--concurrency", type=click.IntRange(min=1))
@click.option("--resume", is_flag=True, default=None)
@click.option("--json", "as_json", is_flag=True)
def run_command(manifest, store_dir, run_id, concurrency, resume, as_json):
    """Execute a YAML or JSON manifest and checkpoint each trial."""
    from agenteval.runner.engine import run_manifest
    from agenteval.runner.manifest import load_manifest

    try:
        report = asyncio.run(
            run_manifest(
                load_manifest(manifest),
                store_dir=store_dir,
                run_id_override=run_id,
                concurrency_override=concurrency,
                resume=resume,
            )
        )
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    counts = " ".join(f"{key}={count}" for key, count in sorted(report.outcomes.items()))
    click.echo(
        canonical_json(asdict(report))
        if as_json
        else f"{report.run_id} | executed={report.executed} skipped={report.skipped} | {counts}"
    )


@cli.command("judge")
@click.argument("run_id")
@click.option(
    "--rubric", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option("--trial", "trial_ids", multiple=True)
@_ledger_command
def judge_command(store, run_id, rubric, trial_ids, as_json):
    """Apply an evidence-bound rubric to saved trials."""
    from agenteval.graders.llm_judge import judge_run, load_rubric

    grades = asyncio.run(judge_run(store, run_id, load_rubric(rubric), trial_ids=trial_ids or None))
    if as_json:
        click.echo(canonical_json([g.model_dump() for g in grades]))
    else:
        click.echo(f"{run_id} | {len(grades)} grades")
        for g in grades:
            verdict = {True: "PASS", False: "FAIL", None: "UNSCORED"}[g.passed]
            click.echo(f"{g.trial_id} {g.grader_name} {verdict} score={g.score}")


@cli.command()
@click.argument("run_id")
@click.option("--top-errors", type=click.IntRange(min=0), default=8)
@_ledger_command
def summary(store, run_id, top_errors, as_json):
    """Show scored outcomes, observed telemetry, and excluded trials."""
    s = summarize_run(store, run_id, top_errors=top_errors)
    click.echo(canonical_json(asdict(s)) if as_json else format_summary_text(s))


@cli.command()
@click.argument("base_run_id")
@click.argument("cand_run_id")
@click.option("--resamples", type=click.IntRange(min=1), default=2000)
@click.option("--seed", type=int, default=42)
@click.option("--top-errors", type=click.IntRange(min=0), default=8)
@_ledger_command
def diff(store, base_run_id, cand_run_id, resamples, seed, top_errors, as_json):
    """Compare uniquely paired tasks with matching content digests."""
    d = diff_runs(
        store, base_run_id, cand_run_id, n_resamples=resamples, seed=seed, top_errors=top_errors
    )
    click.echo(canonical_json(asdict(d)) if as_json else format_diff_text(d))


@cli.command()
@click.argument("run_id")
@click.option("--failures", is_flag=True)
@click.option("--outcome", type=click.Choice(list(Outcome)))
@click.option("--exclude-partial", is_flag=True)
@click.option("--limit", type=click.IntRange(min=0), default=20)
@_ledger_command
def triage(store, run_id, failures, outcome, exclude_partial, limit, as_json):
    """Print compact trial cards and addresses for deeper inspection."""
    cards = triage_run(
        store,
        run_id,
        failures_only=failures,
        outcome=outcome,
        include_partial=not exclude_partial,
        limit=limit,
    )
    click.echo(canonical_json([asdict(c) for c in cards]) if as_json else format_triage_text(cards))


@cli.command("inspect")
@click.argument("target")
@click.option("--run", "run_id")
@click.option("--turns", help="Inclusive M, M:N, :N, or M: turn range.")
@click.option("--select", multiple=True, help="Field groups, comma-separated or repeated.")
@click.option("--diff-prompt", is_flag=True)
@click.option("--offset", type=click.IntRange(min=0), default=0)
@click.option("--limit", type=click.IntRange(min=1), default=4000)
@_ledger_command
def inspect_command(store, target, as_json, **options):
    """Read selected span fields and continue large values by character offset."""
    result = inspect_target(store, target, **options)
    click.echo(canonical_json(asdict(result)) if as_json else format_inspect_text(result))


@cli.command()
@click.argument("run_id")
@click.option("-q", "--query", required=True)
@click.option("--span-type", type=click.Choice(list(SpanType)))
@click.option("--limit", type=click.IntRange(min=0), default=20)
@click.option("--raw-fts", is_flag=True)
@_ledger_command
def search(store, run_id, query, as_json, **options):
    """Search indexed span text and return bounded evidence snippets."""
    hits = search_run(store, run_id, query, **options)
    click.echo(
        canonical_json([asdict(h) for h in hits])
        if as_json
        else "\n".join(f"{h.uri} {h.span_type} {h.error_signature or ''} {h.snippet}" for h in hits)
    )


@cli.command("attribution-pack")
@click.argument("annotation_id", required=False)
@click.option("--annotation")
@click.option("--tag")
@click.option("--run", "run_id")
@click.option("--max-chars", type=click.IntRange(min=1), default=16000)
@click.option("--limit", type=click.IntRange(min=1), default=5)
@_ledger_command
def attribution_pack_command(store, annotation_id, annotation, as_json, **options):
    """Assemble annotation, raw evidence, active prompt and causal path."""
    if annotation and annotation_id and annotation != annotation_id:
        raise click.UsageError("Conflicting annotation IDs")
    pack = build_attribution_pack(store, annotation_id=annotation or annotation_id, **options)
    if as_json:
        click.echo(canonical_json(asdict(pack)))
    else:
        text = format_attribution_text(pack)
        click.echo(text, nl=len(text) < pack.max_chars)


@cli.group()
def annotate():
    """Manage annotations on trial, turn, and span evidence."""


@annotate.command("add")
@click.option("--run", "run_id", required=True)
@click.option("--trial", "trial_id", required=True)
@click.option("--span-uri")
@click.option("--turn", "turn_idx", type=click.IntRange(min=0))
@click.option("--field-path")
@click.option("--snippet")
@click.option("--tag", "tags", multiple=True)
@click.option("--note", required=True)
@click.option("--author")
@_ledger_command
def annotate_add(store, run_id, trial_id, as_json, **options):
    """Anchor a note and tags to the ledger."""
    aid = store.add_annotation(run_id, trial_id, **options)
    click.echo(canonical_json(dict(annotation_id=aid)) if as_json else aid)


@annotate.command("list")
@click.option("--run", "run_id", required=True)
@click.option("--trial", "trial_id")
@click.option("--tag")
@_ledger_command
def annotate_list(store, as_json, **filters):
    """List notes matching the run, trial and exact tag."""
    notes = annotations(store, **filters)
    click.echo(
        canonical_json(notes)
        if as_json
        else "\n".join(
            f"{n['annotation_id']} {n['span_uri'] or n['trial_id']} {','.join(n['tags'])} {n['note'] or ''}"
            for n in notes
        )
    )


@annotate.command("delete")
@click.argument("annotation_id")
@_ledger_command
def annotate_delete(store, annotation_id, as_json):
    """Delete a saved annotation by ID."""
    if not store.delete_annotation(annotation_id):
        raise KeyError(annotation_id)
    click.echo(
        canonical_json(dict(deleted=annotation_id)) if as_json else f"Deleted {annotation_id}"
    )


@cli.command("export-badcases")
@click.argument("run_id")
@click.option("--trial", "trial_ids", multiple=True)
@click.option("--tag")
@click.option(
    "--outcome",
    "outcomes",
    type=click.Choice(list(Outcome)),
    multiple=True,
    default=("FAIL", "TIMEOUT"),
)
@click.option("--format", "fmt", type=click.Choice(["json", "jsonl", "yaml"]), default="json")
@click.option("--out", type=click.Path(dir_okay=False, path_type=Path))
@_ledger_command
def export_command(store, run_id, trial_ids, tag, outcomes, fmt, out, as_json):
    """Export regression cases with pre-failure conversation snapshots."""
    data = export_badcases(store, run_id, trial_ids=trial_ids or None, outcomes=outcomes, tag=tag)
    text = serialize_badcases(data, "json" if as_json else fmt)
    if out:
        with click.open_file(out, "w", encoding="utf-8", atomic=True) as stream:
            stream.write(text)
    else:
        click.echo(text, nl=False)


if __name__ == "__main__":
    cli()
