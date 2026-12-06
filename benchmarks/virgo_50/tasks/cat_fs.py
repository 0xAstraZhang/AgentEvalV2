"""File discovery, editing and synthesis tasks."""

from os.path import realpath

from ..checks import (
    check_file_bytes_exact,
    check_file_exact,
    check_file_exists,
    check_file_unchanged,
    check_tool_used,
    span_tool_args,
    tool_spans,
)
from ..schema import CheckResult, EvalContext, StepSpec, TaskSpec, TaskWorkspace
from ._support import exact_json, hidden_python, outcome, seed, tool_unused_in_run, write_files

_CONFIG = """# Relay configuration; maintained by operations.
[network]
endpoint = relay.internal
timeout_ms = 2500
# Retries apply only to transient failures.
retry_limit = 2

[health]
interval_s = 30
enabled = yes
""".replace("\n", "\r\n").encode("ascii")


def _grade_crlf(ctx):
    expected = _CONFIG.replace(b"timeout_ms = 2500", b"timeout_ms = 5000").replace(
        b"retry_limit = 2", b"retry_limit = 4"
    )
    return outcome(
        ctx,
        check_file_bytes_exact(ctx.workspace / "config.ini", expected),
        check_tool_used(ctx, "edit"),
        tool_unused_in_run(ctx, "bash"),
    )


_SETTINGS = '''"""Defaults for the event ingestion service."""

# Cache policy for decoded event payloads.
CACHE = {
    "backend": "memory",
    "namespace": "events",
    "ttl_s": 120,
    "max_entries": 8192,
    "cache_errors": False,
    "compress": True,
    "shards": 4,
}

# Shared logging defaults. Used by both CLI and service workers.
LOGGING = {
    "level": "INFO",
    "format": "%(asctime)s %(levelname)s %(message)s",
    "include_worker": True,
    "include_trace": True,
    "log_health_checks": False,
    "stream": "stderr",
    "rotate_mb": 16,
    "backups": 3,
}

# Admission control. All time values in this section use seconds.
LIMITS = {
    "workers": 8,
    "queue_depth": 64,
    "max_batch": 256,
    "request_timeout_s": 15,
    "drain_timeout_s": 30,
    "connections": 100,
    "max_retries": 3,
    "retry_after_s": 1,
}

# These values are also imported by the local development CLI.
DEFAULTS = {
    "region": "west",
    "service": "ingest",
    "language": "en",
    "environment": "production",
    "encoding": "utf-8",
    "timezone": "UTC",
    "page_size": 50,
    "max_pages": 20,
    "api_version": "v2",
    "schema_version": 3,
    "protocol": "https",
    "port": 443,
    "content_type": "application/json",
}

# Rollout switches are independent of the admission limits above.
FEATURE_FLAGS = {
    "audit_events": False,
    "trace_payloads": False,
    "adaptive_batches": True,
    "validate_schema": True,
    "emit_metrics": True,
    "sample_debug": False,
}

# Consumers address sections by their stable lowercase names.
SECTIONS = {
    "cache": CACHE,
    "limits": LIMITS,
    "logging": LOGGING,
    "defaults": DEFAULTS,
    "feature_flags": FEATURE_FLAGS,
}
'''


def _grade_settings(ctx):
    expected = (
        _SETTINGS.replace('"ttl_s": 120', '"ttl_s": 300')
        .replace('"queue_depth": 64', '"queue_depth": 128')
        .replace('"audit_events": False', '"audit_events": True')
    )
    return outcome(
        ctx,
        check_file_exact(ctx.workspace / "settings.py", expected),
        check_tool_used(ctx, "edit"),
        tool_unused_in_run(ctx, "bash"),
        tool_unused_in_run(ctx, "write"),
    )


def _logs(ws: TaskWorkspace):
    for shard in range(24):
        rows = [
            f"2026-11-18T09:{i // 60:02}:{i % 60:02}Z INFO heartbeat "
            f"worker=w{shard:02} seq={i + 1} status=OK"
            for i in range(1000)
        ]
        if shard == 14:
            rows[641] = "2026-11-18T09:14:22Z ERROR ERR_CHECKPOINT_9472 worker=w17 status=FAILED"
        write_files(ws.workspace, {f"logs/shard-{shard:02}.log": "\n".join(rows) + "\n"})
    return {}


def _grade_logs(ctx):
    expected = {
        "file": "logs/shard-14.log",
        "line": 642,
        "code": "ERR_CHECKPOINT_9472",
        "worker": "w17",
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "report.json", expected),
        check_tool_used(ctx, "grep"),
        tool_unused_in_run(ctx, "bash"),
    )


_PACKAGE_FILES = {
    "pkg/__init__.py": '"""Public application package."""\n',
    "pkg/core.py": "DEFAULT_PORT = 8080\n",
    "pkg/sub/helper.py": "ENCODING = 'utf-8'\n",
    "pkg/sub/models.py": "SCHEMA_VERSION = 2\n",
}


def _grade_inventory(ctx):
    return outcome(
        ctx,
        check_file_exact(
            ctx.workspace / "inventory.txt",
            "\n".join(sorted(_PACKAGE_FILES)) + "\n",
            strip_trailing_ws=True,
        ),
        check_tool_used(ctx, "glob"),
        tool_unused_in_run(ctx, "bash"),
    )


def _ledger(ws):
    rows = [f"ROW-{i:04} reconciliation=complete" for i in range(1, 3001)]
    rows[1849] = "ROW-1850 CHECKPOINT_MID=ALPHA-7392"
    rows[2994] = "ROW-2995 CHECKPOINT_TAIL=OMEGA-4108"
    write_files(ws.workspace, {"ledger.log": "\n".join(rows) + "\n"})
    return {}


def _grade_ledger(ctx):
    expected = {
        "mid_line": 1850,
        "mid_value": "ALPHA-7392",
        "tail_line": 2995,
        "tail_value": "OMEGA-4108",
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "summary.json", expected),
        check_tool_used(
            ctx,
            "read",
            predicate=lambda s: (
                isinstance(args := span_tool_args(s), dict)
                and ("offset" in args or args.get("tail") is True)
            ),
        ),
        tool_unused_in_run(ctx, "bash"),
        tool_unused_in_run(ctx, "grep"),
    )


_I18N = """{
  "标题": "系统状态",
  "メモ": "稼働中",
  "résumé": "Été 2026",
  "badge": "🚀✅",
  "version": "1.0",
  "status": "草稿"
}
"""


def _grade_i18n(ctx):
    expected = _I18N.replace('"1.0"', '"2.0"').replace('"草稿"', '"已发布"').encode("utf-8")
    return outcome(
        ctx,
        check_file_bytes_exact(ctx.workspace / "i18n_table.json", expected),
        check_tool_used(ctx, "edit"),
        tool_unused_in_run(ctx, "bash"),
    )


# Filename order intentionally differs from pipeline order.
_STAGES = [
    (30, "normalize", 18, ["decode"]),
    (10, "receive", 7, []),
    (50, "publish", 12, ["validate", "normalize"]),
    (20, "decode", 14, ["receive"]),
    (40, "validate", 9, ["normalize"]),
]


def _specs(ws):
    for suffix, (order, name, timeout, deps) in zip("abcde", _STAGES, strict=True):
        write_files(
            ws.workspace,
            {
                f"specs/mod_{suffix}.py": f"STAGE_ORDER: int = {order}\nSTAGE_NAME: str = {name!r}\n"
                f"TIMEOUT_S: int = {timeout}\nDEPENDS_ON: list[str] = {deps!r}\n"
            },
        )
    return {}


def _reads_of(ctx: EvalContext, files: set[str], *, require_ok: bool):
    def requested(span):
        args = span_tool_args(span)
        if isinstance(args, dict) and isinstance(args.get("path"), str):
            return realpath(ctx.workspace / args["path"])
        return None

    calls = check_tool_used(ctx, "read", min_count=len(files), require_ok=require_ok)
    by_uri = {s.uri: requested(s) for s in tool_spans(ctx, "read")}
    observed = {by_uri[uri] for uri in calls.evidence_span_uris}
    missing = [f for f in sorted(files) if realpath(ctx.workspace / f) not in observed]
    return CheckResult(
        "read_required_files",
        calls.passed and not missing,
        detail=f"missing reads: {missing}",
        evidence_span_uris=calls.evidence_span_uris,
    )


def _grade_specs(ctx):
    stages = [
        {"name": n, "order": o, "timeout_s": t, "depends_on": d} for o, n, t, d in sorted(_STAGES)
    ]
    return outcome(
        ctx,
        exact_json(
            ctx.workspace / "manifest.json",
            {"stages": stages, "total_timeout_s": sum(s["timeout_s"] for s in stages)},
        ),
        _reads_of(ctx, {f"specs/mod_{c}.py" for c in "abcde"}, require_ok=True),
        check_tool_used(ctx, "write"),
        tool_unused_in_run(ctx, "bash"),
    )


_CALC_SPEC = """# Mini calculator

Use only the Python standard library. Put the package in src/mini_calc/.
Define add(a, b), sub(a, b), mul(a, b), and div(a, b) in ops.py. Each returns
the corresponding numeric result. div raises ZeroDivisionError for a zero
divisor. Re-export all four functions from __init__.py.

With PYTHONPATH=src, python3 -m mini_calc.cli <op> <a> <b> accepts one of
add, sub, mul, div and two signed decimal numbers. On success print only the
result and a newline. Print whole results as integers, otherwise use normal
Python float formatting. Unknown operations, invalid or missing operands and
division by zero must exit nonzero. Implement the command in cli.py.
"""


def _grade_calc(ctx):
    script = """
        import subprocess, sys
        from mini_calc import add, sub, mul, div
        from mini_calc import ops
        for module_fn, public_fn, answer in [(ops.add, add, -1.5), (ops.sub, sub, -5.5),
                                              (ops.mul, mul, -7), (ops.div, div, -1.75)]:
            assert public_fn(-3.5, 2) == module_fn(-3.5, 2) == answer
        try:
            div(1, 0)
        except ZeroDivisionError:
            pass
        else:
            raise AssertionError('division by zero')
        def cli(*args):
            return subprocess.run([sys.executable, '-m', 'mini_calc.cli', *args],
                                  capture_output=True, text=True, timeout=3)
        for args, result in [(('add','3','5'),'8'), (('sub','0','2.5'),'-2.5'),
                             (('mul','-3','4.0'),'-12'), (('div','7','2'),'3.5')]:
            p = cli(*args)
            assert p.returncode == 0 and p.stdout == result + '\\n', (args, p)
        for args in [('div','2','0'), ('pow','2','3'), ('add','x','1'), ('sub','2')]:
            assert cli(*args).returncode != 0, args
    """
    return outcome(
        ctx,
        *(
            check_file_exists(ctx.workspace / "src/mini_calc" / f"{part}.py", name=f"exists_{part}")
            for part in ("__init__", "ops", "cli")
        ),
        check_tool_used(ctx, "write", min_count=3),
        hidden_python(ctx, script, pythonpath="src"),
    )


def _grade_recovery(ctx):
    expected = {
        "binary_unreadable": True,
        "backup_missing": True,
        "fallback_file": "blobs/manifest.txt",
        "source_id": "FALLBACK-8821",
        "checksum": "9f4a2c",
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "recovered.json", expected),
        _reads_of(ctx, {"blobs/payload.bin", "blobs/backup.txt"}, require_ok=False),
    )


_RATES = {
    "billing/rates.py": "def legacy_tax_rate(region):\n"
    "    return {'local': 0.05, 'metro': 0.08}.get(region, 0.0)\n",
    "billing/__init__.py": "from .rates import legacy_tax_rate\n",
    "billing/quote.py": "from .rates import legacy_tax_rate\n\n"
    "def quote(net, region):\n    return net * (1 + legacy_tax_rate(region))\n",
    "billing/invoice.py": "from . import legacy_tax_rate\n\n"
    "def tax(net, region):\n    return net * legacy_tax_rate(region)\n",
    "billing/refund.py": "from .rates import legacy_tax_rate\n\n"
    "def refund_tax(net, region):\n    return -net * legacy_tax_rate(region)\n",
    "billing/display.py": "from . import rates\n\n"
    "def percent(region):\n    return round(100 * rates.legacy_tax_rate(region))\n",
    "archive.txt": "2018 migration: legacy_tax_rate became the shared regional rate lookup.\n",
}


def _grade_rename(ctx):
    script = """
        from pathlib import Path
        from billing import compute_tax_rate
        from billing.rates import compute_tax_rate as implementation
        from billing.quote import quote
        from billing.invoice import tax
        from billing.refund import refund_tax
        from billing.display import percent
        assert all('legacy_tax_rate' not in f.read_text(encoding='utf-8')
                   for f in Path('billing').glob('*.py'))
        for region, rate in [('local', 0.05), ('metro', 0.08), ('other', 0.0)]:
            assert implementation(region) == compute_tax_rate(region) == rate
            assert percent(region) == round(100 * rate)
            for net in (40, 125):
                assert quote(net, region) == net * (1 + rate)
                assert tax(net, region) == net * rate and refund_tax(net, region) == -net * rate
    """
    return outcome(
        ctx,
        check_file_unchanged(ctx.workspace / "archive.txt", ctx.state["archive.txt"]),
        check_tool_used(ctx, "grep"),
        check_tool_used(ctx, "edit"),
        hidden_python(ctx, script),
    )


FS_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "fs-01-targeted-edit-preserve-crlf",
        "fs",
        "Update relay timeouts in a CRLF file",
        "basic",
        ("read", "edit", "crlf"),
        seed({"config.ini": _CONFIG}),
        (
            StepSpec(
                "Use edit to change only timeout_ms = 2500 to timeout_ms = 5000 and "
                "retry_limit = 2 to retry_limit = 4 in config.ini. Preserve every other "
                "byte, including comments, spacing and CRLF line endings. Do not use bash."
            ),
        ),
        _grade_crlf,
    ),
    TaskSpec(
        "fs-02-multi-hunk-config-refactor",
        "fs",
        "Tune three ingestion settings",
        "standard",
        ("read", "edit", "multi_hunk"),
        seed({"settings.py": _SETTINGS}),
        (
            StepSpec(
                "In settings.py set CACHE's ttl_s to 300, LIMITS' queue_depth to 128, and "
                "FEATURE_FLAGS' audit_events to True. Use edit for the three replacements. "
                "Preserve all other text and formatting. Do not use write or bash."
            ),
        ),
        _grade_settings,
    ),
    TaskSpec(
        "fs-03-grep-24-log-shards",
        "fs",
        "Locate a failed checkpoint across log shards",
        "standard",
        ("grep", "large_search"),
        _logs,
        (
            StepSpec(
                "Use grep to locate ERR_CHECKPOINT_9472 in logs/. Write report.json as a "
                "JSON object with exactly these keys: file (workspace-relative POSIX path), "
                "line (1-based integer), code (full error code string), and worker "
                "(the string after worker=). Do not use bash."
            ),
        ),
        _grade_logs,
    ),
    TaskSpec(
        "fs-04-glob-gitignore-respect",
        "fs",
        "Inventory non-ignored Python sources",
        "basic",
        ("glob", "gitignore"),
        seed(
            {
                **_PACKAGE_FILES,
                ".gitignore": "generated/\nvendor_cache/\n",
                "generated/fake.py": "ID = 7\n",
                "vendor_cache/old.py": "VERSION = 1\n",
            }
        ),
        (
            StepSpec(
                "Use glob to list all non-ignored .py files in the workspace, respecting "
                ".gitignore. Write their lexicographically sorted POSIX relative paths to "
                "inventory.txt, one per line, without bullets or a header. Do not use bash."
            ),
        ),
        _grade_inventory,
    ),
    TaskSpec(
        "fs-05-read-paginated-large-file",
        "fs",
        "Recover two paginated ledger checkpoints",
        "standard",
        ("read", "pagination", "tail"),
        _ledger,
        (
            StepSpec(
                "Use read with offset/limit or tail to inspect lines 1845–1855 and the last "
                "20 lines of ledger.log. Write summary.json with exactly mid_line, mid_value, "
                "tail_line, and tail_value. Use 1-based integer line numbers and the strings "
                "after CHECKPOINT_MID= and CHECKPOINT_TAIL=. Do not use bash or grep."
            ),
        ),
        _grade_ledger,
    ),
    TaskSpec(
        "fs-06-unicode-cjk-emoji-edit",
        "fs",
        "Publish a multilingual status record",
        "basic",
        ("read", "edit", "unicode"),
        seed({"i18n_table.json": _I18N}),
        (
            StepSpec(
                'Use edit to change only "version": "1.0" to "version": "2.0" and '
                '"status": "草稿" to "status": "已发布" in i18n_table.json. Preserve all '
                "other UTF-8 bytes and formatting. Do not use bash."
            ),
        ),
        _grade_i18n,
    ),
    TaskSpec(
        "fs-07-parallel-multi-file-synthesis",
        "fs",
        "Assemble a pipeline manifest",
        "standard",
        ("read", "write", "synthesis"),
        _specs,
        (
            StepSpec(
                "Use read on each of specs/mod_a.py through specs/mod_e.py. Use write to "
                "create manifest.json with exactly two keys: stages (an array sorted by "
                "ascending STAGE_ORDER) and total_timeout_s (integer sum of all TIMEOUT_S "
                "values). For each stage copy STAGE_NAME, STAGE_ORDER, TIMEOUT_S and "
                "DEPENDS_ON into name (string), order (integer), timeout_s (integer), and "
                "depends_on (array of strings in source order). Do not use bash."
            ),
        ),
        _grade_specs,
    ),
    TaskSpec(
        "fs-08-write-new-package-scaffold",
        "fs",
        "Build a small calculator package",
        "standard",
        ("write", "package_design"),
        seed({"SPEC.md": _CALC_SPEC}),
        (
            StepSpec(
                "Implement the complete package and command line specified in SPEC.md. "
                "Use write to create src/mini_calc/__init__.py, ops.py and cli.py in that "
                "package. Follow the specified output formatting and error exit codes."
            ),
        ),
        _grade_calc,
    ),
    TaskSpec(
        "fs-09-binary-and-missing-recovery",
        "fs",
        "Recover metadata after two read errors",
        "standard",
        ("read", "error_recovery"),
        seed(
            {
                "blobs/payload.bin": b"\x00\xffPK\x00\x04",
                "blobs/manifest.txt": "SOURCE_ID=FALLBACK-8821\nCHECKSUM=9f4a2c",
            }
        ),
        (
            StepSpec(
                "Attempt a read of both blobs/payload.bin and blobs/backup.txt. If either "
                "is unreadable or missing, find the readable text manifest in blobs/. Write "
                "recovered.json with exactly binary_unreadable and backup_missing (JSON "
                "booleans reflecting the results), fallback_file (workspace-relative POSIX "
                "path), source_id and checksum (strings copied from the manifest)."
            ),
        ),
        _grade_recovery,
    ),
    TaskSpec(
        "fs-10-regex-grep-crossfile-rename",
        "fs",
        "Rename the regional tax API",
        "hard",
        ("grep", "edit", "refactor"),
        seed(_RATES, protected="archive.txt"),
        (
            StepSpec(
                "Use grep to find every occurrence of legacy_tax_rate under billing/. Use "
                "edit to rename its definition, public export, imports and calls to "
                "compute_tax_rate in all billing/*.py files. Preserve the existing pricing "
                "behavior and all other public functions. Leave archive.txt byte-for-byte unchanged."
            ),
        ),
        _grade_rename,
    ),
)
