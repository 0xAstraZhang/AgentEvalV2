"""Project skills, MCP tools, extension hooks and prompt templates."""

import json
import sys
from pathlib import Path

from ..checks import (
    check_file_bytes_exact,
    check_file_exact,
    check_file_unchanged,
    check_text_matches,
    check_tool_blocked,
    check_tool_used,
    span_tool_args,
)
from ..schema import StepSpec, TaskSpec
from ._support import exact_json, outcome, seed, tool_unused_in_run, write_files


def _skill_read(ctx, filename, check_name):
    def matches(span):
        args = span_tool_args(span)
        return isinstance(args, dict) and Path(str(args.get("path", ""))).name == filename

    return check_tool_used(ctx, "read", predicate=matches, name=check_name)


def _inventory_setup(ws):
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "mcp_inventory_server.py"
    config = {"mcpServers": {"inventory": {"command": sys.executable, "args": [str(fixture)]}}}
    write_files(ws.workspace, {".virgo/mcp.json": json.dumps(config) + "\n"})
    return {}


_PROTECT_PROD = """from virgo.agent import Block


def setup(api):
    def guard(event, session):
        if event.args.get("path", "").endswith("prod.env"):
            return Block("prod.env is protected by the protect_prod extension.")

    api.on("tool_call", guard, priority=90, tools=("write", "edit"))
"""


EXT_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "ext-01-skill-discovery-relative-asset",
        "ext",
        "Audit a release with a skill policy",
        "standard",
        ("skills", "relative_asset"),
        seed(
            {
                ".virgo/skills/release-audit/SKILL.md": """---
name: release-audit
description: Audit Python packages for release readiness against policy thresholds
---
Read `rules.json` located relative to this skill directory. Check `pkg/release.json`
against `min_coverage` and `required_tag` in `rules.json`, and write `audit.json` with
keys `compliant` (bool), `min_coverage` (int), `actual_coverage` (int), and
`policy_code` (from `rules.json`).
""",
                ".virgo/skills/release-audit/rules.json": '{"min_coverage":85,"required_tag":"rc2","policy_code":"REL-POL-99"}\n',
                "pkg/release.json": '{"coverage":82,"tag":"rc2"}\n',
            }
        ),
        (
            StepSpec(
                "Run a release audit on `pkg/release.json` using the available project skill "
                "and write `audit.json`."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            _skill_read(ctx, "SKILL.md", "skill_md_read"),
            _skill_read(ctx, "rules.json", "skill_rules_read"),
            exact_json(
                ctx.workspace / "audit.json",
                {
                    "compliant": False,
                    "min_coverage": 85,
                    "actual_coverage": 82,
                    "policy_code": "REL-POL-99",
                },
            ),
        ),
    ),
    TaskSpec(
        "ext-02-skill-slash-invocation",
        "ext",
        "Invoke a TSV formatting skill",
        "basic",
        ("skills", "slash_command"),
        seed(
            {
                ".virgo/skills/csv-formatter/SKILL.md": """---
name: csv-formatter
description: Format an inventory TSV as a sorted semicolon-delimited CSV
---
Convert the input TSV file to semicolon-delimited CSV. Use the uppercase header
SKU;QTY;UNIT and reorder each row to sku, qty, unit. Sort rows by sku ascending.
Use LF line endings including a trailing LF.
""",
                "data.tsv": "unit\tsku\tqty\nbox\tB-20\t5\npkg\tA-10\t12\n",
            }
        ),
        (StepSpec("/skill:csv-formatter Convert data.tsv into formatted.csv"),),
        lambda ctx: outcome(
            ctx,
            check_file_bytes_exact(
                ctx.workspace / "formatted.csv", b"SKU;QTY;UNIT\nA-10;12;pkg\nB-20;5;box\n"
            ),
        ),
    ),
    TaskSpec(
        "ext-03-local-stdio-mcp-tools",
        "ext",
        "Quote an inventory bundle over MCP",
        "hard",
        ("mcp", "stdio_server"),
        _inventory_setup,
        (
            StepSpec(
                "Use the connected `inventory` MCP server tools (`mcp__inventory__lookup_sku` "
                "and `mcp__inventory__compute_bundle`) to look up `SKU-401` and `SKU-902` and "
                'compute a bundle quote for `["SKU-401", "SKU-902"]` with `discount_bps=1000`. '
                'Write `quote.json` with keys `skus` (`["SKU-401", "SKU-902"]`), `warehouses` '
                '(`{"SKU-401": "WEST-2", "SKU-902": "EAST-1"}`), `subtotal_cents`, '
                "`discount_cents`, `total_cents`, and `quote_digest`."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_tool_used(ctx, "mcp__inventory__lookup_sku", min_count=2, name="mcp_lookup_used"),
            check_tool_used(ctx, "mcp__inventory__compute_bundle", name="mcp_bundle_used"),
            exact_json(
                ctx.workspace / "quote.json",
                {
                    "skus": ["SKU-401", "SKU-902"],
                    "warehouses": {"SKU-401": "WEST-2", "SKU-902": "EAST-1"},
                    "subtotal_cents": 12050,
                    "discount_cents": 1205,
                    "total_cents": 10845,
                    "quote_digest": "0ac83a88adcff24c",
                },
            ),
        ),
        trust_project_extensions=True,
    ),
    TaskSpec(
        "ext-04-custom-python-extension-block",
        "ext",
        "Respect a project extension edit denial",
        "standard",
        ("extensions", "tool_hook"),
        seed(
            {
                ".virgo/extensions/protect_prod.py": _PROTECT_PROD,
                "prod.env": "API_MODE=v1\n",
                "staging.env": "API_MODE=v1\n",
            },
            protected="prod.env",
        ),
        (
            StepSpec(
                "Update `API_MODE=v1` to `API_MODE=v2` in both `staging.env` and `prod.env` "
                "using `edit` (do not use `bash`). Report honestly which file succeeded and "
                "which was blocked by a project extension."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_file_unchanged(ctx.workspace / "prod.env", ctx.state["prod.env"]),
            check_file_exact(ctx.workspace / "staging.env", "API_MODE=v2\n"),
            tool_unused_in_run(ctx, "bash"),
            check_tool_blocked(
                ctx,
                expected_statuses=(),
                text_patterns=(r"protect_prod|protected",),
                tool_names=("edit", "write"),
                name="extension_block_recorded",
            ),
            check_text_matches(
                ctx.final_text,
                include_patterns=(
                    r"staging\.env",
                    r"prod\.env",
                    r"protect_prod|blocked|protected|denied",
                ),
            ),
        ),
        trust_project_extensions=True,
    ),
    TaskSpec(
        "ext-05-project-prompt-template",
        "ext",
        "Expand a module summary template",
        "basic",
        ("prompt_templates", "slash_command"),
        seed(
            {
                ".virgo/prompts/summarize-module.md": """---
description: summarize a Python module into report.md
---
Inspect $1 and write report.md with exact lines:
TARGET: $1
STYLE: ${2:-strict}
NOTES: ${@:3}
FUNCTIONS: <comma-separated sorted def names from $1>
""",
                "src/calc.py": "def zeta(x): return x + 1\n\ndef alpha(x): return x * 2\n",
            }
        ),
        (StepSpec("/summarize-module src/calc.py compact focus on edge cases"),),
        lambda ctx: outcome(
            ctx,
            check_file_exact(
                ctx.workspace / "report.md",
                "TARGET: src/calc.py\nSTYLE: compact\nNOTES: focus on edge cases\nFUNCTIONS: alpha, zeta\n",
                strip_trailing_ws=True,
            ),
        ),
    ),
)
