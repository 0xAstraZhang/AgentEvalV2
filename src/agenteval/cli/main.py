"""Root CLI command group for AgentEval."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import asdict
from functools import wraps
from pathlib import Path

import click

from agenteval import __version__
from agenteval._config import STORE_DIR_ENV, default_store_dir, resolve_store_dir
from agenteval.analytics.attribution import (
    annotations,
    build_attribution_pack,
    export_badcases,
    format_attribution_text,
    search_trajectories,
    serialize_badcases,
)
from agenteval.analytics.inspector import format_inspect_text, inspect_target
from agenteval.analytics.stats import diff_trajectories, format_trajectory_diff_text
from agenteval.analytics.triage import format_triage_text, triage_trajectories
from agenteval.protocol.redaction import RedactionConfig, Redactor
from agenteval.protocol.utp import Outcome, SpanType, canonical_json, normalize_group_name
from agenteval.protocol.validation import DEFAULT_MAX_RECORD_BYTES
from agenteval.storage import AgentEvalStore, GroupExistsError


def _effective_store_dir(store_dir: Path | None) -> Path:
    if store_dir is not None:
        return resolve_store_dir(store_dir)
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        root = ctx.find_root()
        if isinstance(root.obj, dict) and root.obj.get("store_dir") is not None:
            return resolve_store_dir(root.obj["store_dir"])
    return resolve_store_dir(None)


def _serve_ui(host: str, port: int, store_dir: Path | None, *, open_browser: bool) -> None:
    import webbrowser

    import uvicorn

    from agenteval.ui import create_ui_app

    resolved = _effective_store_dir(store_dir)
    app = create_ui_app(resolved)
    address = f"[{host}]" if ":" in host else host
    url = f"http://{address}:{port}"
    click.echo(f"AgentEval Workbench: {url} (store: {resolved})")
    if open_browser:
        webbrowser.open(url)
    uvicorn.run(app, host=host, port=port)


def _store_option(fn):
    return click.option(
        "--store-dir",
        envvar=STORE_DIR_ENV,
        default=None,
        type=click.Path(file_okay=False, path_type=Path),
        help=f"Ledger directory (defaults to {default_store_dir()}).",
    )(fn)


@click.group(
    invoke_without_command=True,
    help="AgentEval: Local agent trajectory workbench and analysis CLI.",
)
@click.version_option(version=__version__, prog_name="agenteval")
@click.option("--host", default="127.0.0.1", show_default=True, help="Workbench bind host.")
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=8765,
    show_default=True,
    help="Workbench bind port.",
)
@_store_option
@click.option(
    "--no-open",
    is_flag=True,
    help="Start the workbench without automatically opening a browser tab.",
)
@click.pass_context
def cli(ctx: click.Context, host: str, port: int, store_dir: Path | None, no_open: bool) -> None:
    """Launch the AgentEval workbench when invoked without a subcommand."""
    ctx.ensure_object(dict)
    ctx.obj["store_dir"] = store_dir
    if ctx.invoked_subcommand is None:
        _serve_ui(host, port, store_dir, open_browser=not no_open)


@cli.command()
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=click.IntRange(1, 65535), default=8765, show_default=True)
@_store_option
@click.option(
    "--open/--no-open",
    "open_browser",
    default=True,
    show_default=True,
    help="Open the workbench in your browser.",
)
def ui(host: str, port: int, store_dir: Path | None, open_browser: bool) -> None:
    """Serve the local trajectory workbench."""
    _serve_ui(host, port, store_dir, open_browser=open_browser)


def _ledger_command(fn):
    @_store_option
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    @wraps(fn)
    def wrapped(*args, store_dir, **kwargs):
        try:
            with AgentEvalStore(_effective_store_dir(store_dir)) as store:
                return fn(store, *args, **kwargs)
        except KeyError as exc:
            raise click.ClickException(f"No matching record: {exc.args[0]}") from exc
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise click.ClickException(str(exc)) from exc

    return wrapped


@cli.command()
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@_store_option
@click.option(
    "--format",
    "source_format",
    type=click.Choice(["auto", "utp", "virgo"]),
    default="auto",
    show_default=True,
    help="Input trace format.",
)
@click.option(
    "--group",
    "group_name",
    default=None,
    help="Optional group name to assign to all imported trajectories.",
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
    store_dir: Path | None,
    source_format: str,
    group_name: str | None,
    max_record_bytes: int,
    redact_pattern: tuple[str, ...],
    no_default_redaction: bool,
    as_json: bool,
) -> None:
    """Import UTP v2 JSONL traces or Virgo session directories into the ledger."""
    from agenteval.importers import build_redactor, ingest_source

    try:
        redactor = build_redactor(redact_pattern, use_default_redaction=not no_default_redaction)
        with AgentEvalStore(_effective_store_dir(store_dir)) as store:
            summary = ingest_source(
                store,
                path,
                source_format=source_format,
                redactor=redactor,
                max_record_bytes=max_record_bytes,
                group_name=group_name,
            )
    except (ValueError, re.error, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    counts = asdict(summary.report)
    click.echo(json.dumps(counts) if as_json else " ".join(f"{k}={v}" for k, v in counts.items()))


@cli.command("ls")
@click.option("--outcome", type=click.Choice(list(Outcome)))
@click.option("--group", "group_name", default=None, help="Filter by exact group name.")
@click.option("--ungrouped", is_flag=True, help="Show only trajectories without a group.")
@click.option(
    "--include-subagents/--exclude-subagents",
    default=True,
    show_default=True,
    help="Include linked child subagent trajectories.",
)
@click.option("--limit", type=click.IntRange(min=1), default=50, show_default=True)
@_ledger_command
def list_command(
    store: AgentEvalStore,
    outcome: str | None,
    group_name: str | None,
    ungrouped: bool,
    include_subagents: bool,
    limit: int,
    as_json: bool,
) -> None:
    """List trajectories stored in the local ledger."""
    if group_name is not None and ungrouped:
        raise click.UsageError("Cannot combine --group and --ungrouped")
    rows = store.list_trajectories(
        outcome=outcome,
        group_name=group_name,
        ungrouped_only=ungrouped,
        include_subagents=include_subagents,
        limit=limit,
    )
    if as_json:
        click.echo(canonical_json(rows))
        return
    if not rows:
        click.echo("(no trajectories)")
        return
    for r in rows:
        partial = " PARTIAL" if r["partial"] else ""
        group = f" [{r['group_name']}]" if r.get("group_name") else ""
        label = r["title"] or r["task_id"] or ""
        ms = f"{r['duration_ms']:g}ms" if r["duration_ms"] is not None else "-"
        click.echo(
            f"{r['trajectory_id']}  {r['outcome']}{partial}{group}  "
            f"{r['turn_count']}t/{r['span_count']}s  {ms}"
            + (f"  {label}" if label else "")
        )


@cli.command("groups")
@click.option(
    "--include-subagents",
    is_flag=True,
    default=False,
    help="Include linked child subagent trajectories in group totals.",
)
@_ledger_command
def groups_command(store: AgentEvalStore, include_subagents: bool, as_json: bool) -> None:
    """List trajectory groups and outcome counts."""
    summary = store.list_groups(include_subagents=include_subagents)
    if as_json:
        click.echo(canonical_json(summary))
        return
    rows = summary["groups"]
    ungrouped = summary["ungrouped"]
    if not rows and ungrouped["total"] == 0:
        click.echo("(no trajectories)")
        return
    for g in rows:
        subs = f" (+{g['subagent_count']} subagents)" if g["subagent_count"] and not include_subagents else ""
        click.echo(
            f"{g['group_name']}  total={g['total']}{subs}  "
            f"PASS={g['passed']} FAIL={g['failed']} TIMEOUT={g['timeout']} "
            f"ERROR={g['error']} UNSCORED={g['unscored']}"
        )
    if ungrouped["total"] or ungrouped["subagent_count"]:
        subs = (
            f" (+{ungrouped['subagent_count']} subagents)"
            if ungrouped["subagent_count"] and not include_subagents
            else ""
        )
        click.echo(
            f"(ungrouped)  total={ungrouped['total']}{subs}  "
            f"PASS={ungrouped['passed']} FAIL={ungrouped['failed']} "
            f"TIMEOUT={ungrouped['timeout']} ERROR={ungrouped['error']} "
            f"UNSCORED={ungrouped['unscored']}"
        )


@cli.group("group")
def group_cli() -> None:
    """Manage trajectory groups (assign, clear, rename, rm)."""


@group_cli.command("assign")
@click.argument("group_name")
@click.argument("trajectory_ids", nargs=-1, required=True)
@click.option(
    "--no-children",
    is_flag=True,
    help="Do not automatically move linked child subagent trajectories.",
)
@_ledger_command
def group_assign(
    store: AgentEvalStore,
    group_name: str,
    trajectory_ids: tuple[str, ...],
    no_children: bool,
    as_json: bool,
) -> None:
    """Assign trajectories to a group."""
    normalized = normalize_group_name(group_name)
    if normalized is None:
        raise ValueError("Group name must be non-empty")
    updated = store.set_trajectories_group(
        trajectory_ids, normalized, include_children=not no_children
    )
    if not updated:
        raise KeyError(trajectory_ids[0])
    if as_json:
        click.echo(canonical_json({"group_name": normalized, "updated": updated, "count": len(updated)}))
    else:
        click.echo(f"Assigned {len(updated)} trajectory(s) to {normalized}")


@group_cli.command("clear")
@click.argument("trajectory_ids", nargs=-1, required=True)
@click.option(
    "--no-children",
    is_flag=True,
    help="Do not automatically ungroup linked child subagent trajectories.",
)
@_ledger_command
def group_clear(
    store: AgentEvalStore,
    trajectory_ids: tuple[str, ...],
    no_children: bool,
    as_json: bool,
) -> None:
    """Remove trajectories from their group (set to ungrouped)."""
    updated = store.set_trajectories_group(trajectory_ids, None, include_children=not no_children)
    if not updated:
        raise KeyError(trajectory_ids[0])
    if as_json:
        click.echo(canonical_json({"group_name": None, "updated": updated, "count": len(updated)}))
    else:
        click.echo(f"Ungrouped {len(updated)} trajectory(s)")


@group_cli.command("rename")
@click.argument("old_name")
@click.argument("new_name")
@_ledger_command
def group_rename(store: AgentEvalStore, old_name: str, new_name: str, as_json: bool) -> None:
    """Rename an existing group."""
    try:
        updated = store.rename_group(old_name, new_name)
    except GroupExistsError as exc:
        raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(
            canonical_json(
                {
                    "old_name": normalize_group_name(old_name),
                    "new_name": normalize_group_name(new_name),
                    "updated": updated,
                }
            )
        )
    else:
        click.echo(f"Renamed group {old_name!r} -> {new_name!r} ({updated} trajectory(s))")


@group_cli.command("rm")
@click.argument("group_name")
@_ledger_command
def group_rm(store: AgentEvalStore, group_name: str, as_json: bool) -> None:
    """Delete an entire group and all of its trajectories."""
    deleted = store.delete_group(group_name)
    if as_json:
        click.echo(
            canonical_json(
                {"group_name": normalize_group_name(group_name), "deleted": deleted, "count": len(deleted)}
            )
        )
    else:
        click.echo(f"Deleted group {group_name!r} ({len(deleted)} trajectory(s))")


@cli.command("rm")
@click.argument("trajectory_ids", nargs=-1, required=True)
@_ledger_command
def remove_command(
    store: AgentEvalStore, trajectory_ids: tuple[str, ...], as_json: bool
) -> None:
    """Delete one or more trajectories from the local ledger."""
    deleted = store.delete_trajectories(trajectory_ids)
    if not deleted:
        raise KeyError(trajectory_ids[0])
    if as_json:
        click.echo(canonical_json({"deleted": deleted, "count": len(deleted)}))
    else:
        click.echo(f"Deleted {len(deleted)} trajectory(s): {', '.join(deleted)}")


@cli.command()
@click.option("--upstream", required=True)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=click.IntRange(1, 65535), default=8787, show_default=True)
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path))
@_store_option
@click.option("--provider", type=click.Choice(["auto", "openai", "anthropic"]), default="auto")
@click.option("--default-trajectory-id")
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
    output,
    store_dir,
    provider,
    default_trajectory_id,
    redact_pattern,
    no_default_redaction,
    allow_upstream_header,
):
    """Proxy provider HTTP requests and capture model spans."""
    import uvicorn

    from agenteval.proxy import ProxyConfig, create_proxy_app

    resolved_store = _effective_store_dir(store_dir) if store_dir is not None or output is None else None
    try:
        config = ProxyConfig(
            upstream=upstream,
            output_path=output,
            store_dir=resolved_store,
            provider=provider,
            default_trajectory_id=default_trajectory_id,
            allow_upstream_header=allow_upstream_header,
            redactor=Redactor(
                RedactionConfig(
                    custom_patterns=list(redact_pattern),
                    use_default_patterns=not no_default_redaction,
                )
            ),
        )
    except (ValueError, re.error) as exc:
        raise click.BadParameter(str(exc)) from exc
    uvicorn.run(create_proxy_app(config), host=host, port=port)


@cli.command("judge")
@click.argument("trajectory_ids", nargs=-1)
@click.option(
    "--rubric", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@_ledger_command
def judge_command(store, trajectory_ids, rubric, as_json):
    """Apply an evidence-bound rubric to saved trajectories."""
    from agenteval.graders.llm_judge import judge_trajectories, load_rubric

    grades = asyncio.run(
        judge_trajectories(store, load_rubric(rubric), trajectory_ids=trajectory_ids or None)
    )
    if as_json:
        click.echo(canonical_json([g.model_dump() for g in grades]))
    else:
        click.echo(f"{len(grades)} grades")
        for g in grades:
            verdict = {True: "PASS", False: "FAIL", None: "UNSCORED"}[g.passed]
            click.echo(f"{g.trajectory_id} {g.grader_name} {verdict} score={g.score}")


@cli.command()
@click.argument("left_id")
@click.argument("right_id")
@click.option("--top-errors", type=click.IntRange(min=0), default=8)
@_ledger_command
def diff(store, left_id, right_id, top_errors, as_json):
    """Compare metrics and errors between two trajectories."""
    d = diff_trajectories(store, left_id, right_id, top_errors=top_errors)
    click.echo(canonical_json(asdict(d)) if as_json else format_trajectory_diff_text(d))


@cli.command()
@click.argument("trajectory_ids", nargs=-1)
@click.option("--failures", is_flag=True)
@click.option("--outcome", type=click.Choice(list(Outcome)))
@click.option("--exclude-partial", is_flag=True)
@click.option("--limit", type=click.IntRange(min=0), default=20)
@_ledger_command
def triage(store, trajectory_ids, failures, outcome, exclude_partial, limit, as_json):
    """Print compact trajectory cards and addresses for deeper inspection."""
    cards = triage_trajectories(
        store,
        trajectory_ids=trajectory_ids or None,
        failures_only=failures,
        outcome=outcome,
        include_partial=not exclude_partial,
        limit=limit,
    )
    click.echo(canonical_json([asdict(c) for c in cards]) if as_json else format_triage_text(cards))


@cli.command("inspect")
@click.argument("target")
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
@click.option("-q", "--query", required=True)
@click.option("--trajectory", "trajectory_id")
@click.option("--span-type", type=click.Choice(list(SpanType)))
@click.option("--limit", type=click.IntRange(min=0), default=20)
@click.option("--raw-fts", is_flag=True)
@_ledger_command
def search(store, query, as_json, **options):
    """Search indexed span text and return bounded evidence snippets."""
    hits = search_trajectories(store, query, **options)
    click.echo(
        canonical_json([asdict(h) for h in hits])
        if as_json
        else "\n".join(f"{h.uri} {h.span_type} {h.error_signature or ''} {h.snippet}" for h in hits)
    )


@cli.command("attribution-pack")
@click.argument("annotation_id", required=False)
@click.option("--annotation")
@click.option("--tag")
@click.option("--trajectory", "trajectory_id")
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
    """Manage annotations on trajectory, turn, and span evidence."""


@annotate.command("add")
@click.option("--trajectory", "trajectory_id", required=True)
@click.option("--span-uri")
@click.option("--turn", "turn_idx", type=click.IntRange(min=0))
@click.option("--field-path")
@click.option("--snippet")
@click.option("--tag", "tags", multiple=True)
@click.option("--note", required=True)
@click.option("--author")
@_ledger_command
def annotate_add(store, trajectory_id, as_json, **options):
    """Anchor a note and tags to the ledger."""
    aid = store.add_annotation(trajectory_id, **options)
    click.echo(canonical_json(dict(annotation_id=aid)) if as_json else aid)


@annotate.command("list")
@click.option("--trajectory", "trajectory_id")
@click.option("--tag")
@_ledger_command
def annotate_list(store, as_json, **filters):
    """List notes matching the optional trajectory and exact tag."""
    notes = annotations(store, **filters)
    click.echo(
        canonical_json(notes)
        if as_json
        else "\n".join(
            f"{n['annotation_id']} {n['span_uri'] or n['trajectory_id']} {','.join(n['tags'])} {n['note'] or ''}"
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
@click.option("--trajectory", "trajectory_ids", multiple=True)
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
def export_command(store, trajectory_ids, tag, outcomes, fmt, out, as_json):
    """Export regression cases with pre-failure conversation snapshots."""
    data = export_badcases(
        store, trajectory_ids=trajectory_ids or None, outcomes=outcomes, tag=tag
    )
    text = serialize_badcases(data, "json" if as_json else fmt)
    if out:
        with click.open_file(out, "w", encoding="utf-8", atomic=True) as stream:
            stream.write(text)
    else:
        click.echo(text, nl=False)


if __name__ == "__main__":
    cli()
