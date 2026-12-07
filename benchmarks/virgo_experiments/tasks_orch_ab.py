"""Experiment 4: Single-agent serial vs concurrent sub-agent end-to-end A/B tasks."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from benchmarks.virgo_50.checks import (
    check_subagent_trajectories,
    check_tool_not_used,
    check_tool_used,
)
from benchmarks.virgo_50.schema import CheckResult, EvalContext, StepSpec, TaskSpec, TaskWorkspace
from benchmarks.virgo_50.tasks._support import exact_json, outcome, write_files

ORCH_AB_ARMS: tuple[str, ...] = ("serial", "parallel")

# ---------------------------------------------------------------------------
# Task 1: 5-service incident audit (~100KB across 20 files)
# ---------------------------------------------------------------------------

_INCIDENT_SERVICES: tuple[dict[str, Any], ...] = (
    {
        "dir": "svc_auth",
        "name": "auth",
        "metric": "token_verify_ms",
        "base_limit": 120,
        "multiplier": 2,
        "grace_offset": 15,  # effective = 120 * 2 - 15 = 225
        "excluded_tenant": "canary-auth",
        "rule_code": "AUTH-LAT-204",
        "breaches": [
            ("2026-11-10T02:14:11Z", "tenant-west", 248, "prod-eu"),
            ("2026-11-10T03:41:09Z", "canary-auth", 390, "prod-eu"),  # excluded by changelog
            ("2026-11-10T06:08:52Z", "tenant-north", 312, "prod-us"),
            ("2026-11-10T09:22:30Z", "tenant-west", 271, "prod-eu"),
        ],
    },
    {
        "dir": "svc_billing",
        "name": "billing",
        "metric": "invoice_lag_ms",
        "base_limit": 200,
        "multiplier": 3,
        "grace_offset": 40,  # effective = 200 * 3 - 40 = 560
        "excluded_tenant": "sandbox-pay",
        "rule_code": "BILL-LAG-311",
        "breaches": [
            ("2026-11-10T01:19:03Z", "sandbox-pay", 995, "prod-us"),  # excluded
            ("2026-11-10T04:55:18Z", "acme-corp", 615, "prod-us"),
            ("2026-11-10T07:33:44Z", "globex-eu", 740, "prod-eu"),
            ("2026-11-10T08:11:27Z", "acme-corp", 590, "prod-us"),
            ("2026-11-10T11:02:15Z", "initech-ap", 688, "prod-ap"),
        ],
    },
    {
        "dir": "svc_catalog",
        "name": "catalog",
        "metric": "index_skew_ms",
        "base_limit": 90,
        "multiplier": 4,
        "grace_offset": 20,  # effective = 90 * 4 - 20 = 340
        "excluded_tenant": "smoke-bot",
        "rule_code": "CAT-IDX-108",
        "breaches": [
            ("2026-11-10T05:10:00Z", "retail-01", 412, "prod-us"),
            ("2026-11-10T05:45:19Z", "smoke-bot", 820, "prod-us"),  # excluded
            ("2026-11-10T10:14:33Z", "retail-09", 495, "prod-eu"),
        ],
    },
    {
        "dir": "svc_dispatch",
        "name": "dispatch",
        "metric": "queue_wait_ms",
        "base_limit": 150,
        "multiplier": 2,
        "grace_offset": 25,  # effective = 150 * 2 - 25 = 275
        "excluded_tenant": "probe-fleet",
        "rule_code": "DSP-QUE-402",
        "breaches": [
            ("2026-11-10T00:42:11Z", "carrier-a", 304, "prod-ap"),
            ("2026-11-10T03:18:55Z", "carrier-b", 448, "prod-us"),
            ("2026-11-10T06:51:08Z", "probe-fleet", 710, "prod-us"),  # excluded
            ("2026-11-10T09:05:49Z", "carrier-b", 355, "prod-us"),
        ],
    },
    {
        "dir": "svc_ledger",
        "name": "ledger",
        "metric": "commit_sync_ms",
        "base_limit": 110,
        "multiplier": 3,
        "grace_offset": 30,  # effective = 110 * 3 - 30 = 300
        "excluded_tenant": "audit-replay",
        "rule_code": "LDG-SYN-509",
        "breaches": [
            ("2026-11-10T02:03:41Z", "bank-east", 380, "prod-eu"),
            ("2026-11-10T04:29:17Z", "audit-replay", 910, "prod-eu"),  # excluded
            ("2026-11-10T08:40:02Z", "bank-west", 522, "prod-us"),
            ("2026-11-10T11:58:19Z", "bank-east", 331, "prod-eu"),
            ("2026-11-10T12:15:44Z", "bank-north", 415, "prod-ap"),
        ],
    },
)


def _incident_expected() -> dict[str, Any]:
    services: dict[str, Any] = {}
    total_breaches = 0
    for spec in _INCIDENT_SERVICES:
        effective = spec["base_limit"] * spec["multiplier"] - spec["grace_offset"]
        valid = [b for b in spec["breaches"] if b[1] != spec["excluded_tenant"] and b[2] > effective]
        peak_entry = max(valid, key=lambda b: b[2])
        services[spec["name"]] = {
            "effective_threshold_ms": effective,
            "rule_code": spec["rule_code"],
            "excluded_tenant": spec["excluded_tenant"],
            "breach_count": len(valid),
            "peak_value_ms": peak_entry[2],
            "peak_tenant": peak_entry[1],
        }
        total_breaches += len(valid)
    return {"services": services, "total_breaches": total_breaches}


def _build_incident_files() -> dict[str, str]:
    files: dict[str, str] = {}
    for idx, spec in enumerate(_INCIDENT_SERVICES):
        d = spec["dir"]
        name = spec["name"]
        effective = spec["base_limit"] * spec["multiplier"] - spec["grace_offset"]
        files[f"{d}/config.toml"] = (
            f"# Configuration for {name} service\n"
            f"[service]\n"
            f'name = "{name}"\n'
            f'metric = "{spec["metric"]}"\n'
            f'owner_channel = "#ops-{name}"\n\n'
            f"[legacy_thresholds]\n"
            f"# Deprecated since v2.1; kept only for dashboard compatibility.\n"
            f"deprecated_flat_limit_ms = {spec['base_limit'] + 50}\n\n"
            f"[active_thresholds]\n"
            f"base_limit_ms = {spec['base_limit']}\n"
            f"multiplier = {spec['multiplier']}\n"
            f"grace_offset_ms = {spec['grace_offset']}\n"
            f'alert_rule_code = "{spec["rule_code"]}"\n'
        )
        files[f"{d}/rules.py"] = (
            f'"""Threshold evaluation rules for {name}."""\n\n'
            f'RULE_CODE = "{spec["rule_code"]}"\n'
            f'METRIC_NAME = "{spec["metric"]}"\n\n\n'
            f"def compute_effective_threshold_ms(base_limit_ms: int, multiplier: int, grace_offset_ms: int) -> int:\n"
            f'    """Active SLA breach threshold used by production alert evaluators.\n\n'
            f"    A log event is a breach strictly when observed value > effective_threshold_ms\n"
            f"    (values equal to the threshold are within SLA).\n"
            f'    """\n'
            f"    return (base_limit_ms * multiplier) - grace_offset_ms\n\n\n"
            f"def is_breach(value_ms: int, threshold_ms: int, tenant: str, excluded_tenants: set[str]) -> bool:\n"
            f"    if tenant in excluded_tenants:\n"
            f"        return False\n"
            f"    return value_ms > threshold_ms\n"
        )
        # Generate substantial changelog prose (~6KB) with realistic noise + active override near the end
        changelog_lines = [f"# {name.title()} Service Operational Changelog\n"]
        for rev in range(1, 26):
            changelog_lines.append(
                f"## v2.{rev} (2026-0{(rev % 9) + 1}-{(rev % 20) + 10:02d})\n"
                f"- Rotated TLS leaf certificates across edge shard group {rev % 4 + 1} with zero dropped frames.\n"
                f"- Tuned connection pool idle timeout for {name} worker pool #{rev} from {20 + rev}s to {25 + rev}s.\n"
                f"- Backfilled Prometheus histogram buckets for `{spec['metric']}` dashboard panels.\n"
                f"- Verified failover drill against regional read-replica cluster-{idx + 1}-{rev % 3}.\n"
            )
        changelog_lines.append(
            f"## v2.26 (2026-11-08) — Active Incident Counting Policy\n"
            f"- IMPORTANT AUDIT POLICY: Events emitted by synthetic tenant `{spec['excluded_tenant']}` "
            f"are synthetic load probes and MUST be excluded from SLA breach counts and peak latency calculations.\n"
            f"- Always compute the active threshold using `[active_thresholds]` and `rules.py` "
            f"(ignore `[legacy_thresholds].deprecated_flat_limit_ms`).\n"
            f"- Only events whose `{spec['metric']}` is strictly greater than `effective_threshold_ms` count as breaches.\n"
        )
        files[f"{d}/changelog.md"] = "\n".join(changelog_lines)

        # Generate ~190 noisy structured log lines (~15KB) with interspersed breaches & near-threshold events
        log_lines: list[str] = []
        breach_slots = {35 + i * 31: b for i, b in enumerate(spec["breaches"])}
        for line_no in range(1, 195):
            if line_no in breach_slots:
                ts, tenant, val, region = breach_slots[line_no]
                log_lines.append(
                    f"{ts} WARN service={name} region={region} tenant={tenant} "
                    f"{spec['metric']}={val} status=slow_path trace_id={name}-{line_no:04d} "
                    f"worker=w{line_no % 8} payload_bytes={1024 + line_no * 7}"
                )
            elif line_no == 112:
                # Exact boundary event (== effective threshold, must NOT count as breach)
                log_lines.append(
                    f"2026-11-10T06:20:00Z INFO service={name} region=prod-us tenant=boundary-check "
                    f"{spec['metric']}={effective} status=ok trace_id={name}-boundary "
                    f"worker=w2 payload_bytes=2048"
                )
            else:
                val = max(12, (effective // 2) + ((line_no * 19 + idx * 13) % (effective // 3)))
                tenant = f"tenant-{(line_no + idx) % 6:02d}"
                region = ("prod-us", "prod-eu", "prod-ap")[line_no % 3]
                log_lines.append(
                    f"2026-11-10T{line_no % 12:02d}:{line_no % 60:02d}:{(line_no * 7) % 60:02d}Z "
                    f"INFO service={name} region={region} tenant={tenant} "
                    f"{spec['metric']}={val} status=ok trace_id={name}-{line_no:04d} "
                    f"worker=w{line_no % 8} payload_bytes={512 + line_no * 3}"
                )
        files[f"{d}/runtime.log"] = "\n".join(log_lines) + "\n"
    return files


# ---------------------------------------------------------------------------
# Task 2: 5-package API migration audit (~95KB across 20 files)
# ---------------------------------------------------------------------------

_MIGRATION_PACKAGES: tuple[dict[str, Any], ...] = (
    {
        "dir": "pkg_alpha",
        "name": "alpha",
        "owner_team": "platform-core",
        "old_api": "legacy_fetch_record",
        "replacement_api": "v2.fetch_record_batch",
        "shim_func": "compat_alpha_shim",
        "active_calls": 4,
        "shim_calls": 2,
        "risk_tier": "high",  # >= 4 active calls -> high
    },
    {
        "dir": "pkg_beta",
        "name": "beta",
        "owner_team": "payments-eng",
        "old_api": "legacy_sign_payload",
        "replacement_api": "v2.sign_envelope",
        "shim_func": "compat_beta_bridge",
        "active_calls": 2,
        "shim_calls": 3,
        "risk_tier": "medium",  # 2-3 -> medium
    },
    {
        "dir": "pkg_gamma",
        "name": "gamma",
        "owner_team": "search-infra",
        "old_api": "legacy_index_doc",
        "replacement_api": "v2.upsert_document",
        "shim_func": "compat_gamma_adapter",
        "active_calls": 5,
        "shim_calls": 1,
        "risk_tier": "high",
    },
    {
        "dir": "pkg_delta",
        "name": "delta",
        "owner_team": "notify-ops",
        "old_api": "legacy_push_alert",
        "replacement_api": "v2.dispatch_notification",
        "shim_func": "compat_delta_wrapper",
        "active_calls": 1,
        "shim_calls": 2,
        "risk_tier": "low",  # 0-1 -> low
    },
    {
        "dir": "pkg_epsilon",
        "name": "epsilon",
        "owner_team": "analytics-ml",
        "old_api": "legacy_export_frame",
        "replacement_api": "v2.stream_dataset",
        "shim_func": "compat_epsilon_fallback",
        "active_calls": 3,
        "shim_calls": 2,
        "risk_tier": "medium",
    },
)


def _migration_expected() -> dict[str, Any]:
    packages: dict[str, Any] = {}
    total_active = 0
    high_risk: list[str] = []
    for spec in _MIGRATION_PACKAGES:
        packages[spec["name"]] = {
            "owner_team": spec["owner_team"],
            "deprecated_api": spec["old_api"],
            "replacement_api": spec["replacement_api"],
            "active_deprecated_calls": spec["active_calls"],
            "excluded_shim_calls": spec["shim_calls"],
            "risk_tier": spec["risk_tier"],
        }
        total_active += spec["active_calls"]
        if spec["risk_tier"] == "high":
            high_risk.append(spec["name"])
    return {
        "packages": packages,
        "total_active_deprecated_calls": total_active,
        "high_risk_packages": sorted(high_risk),
    }


def _build_migration_files() -> dict[str, str]:
    files: dict[str, str] = {}
    for idx, spec in enumerate(_MIGRATION_PACKAGES):
        d = spec["dir"]
        name = spec["name"]
        old_api = spec["old_api"]
        new_api = spec["replacement_api"]
        shim = spec["shim_func"]

        # schema.py (~4KB with realistic fields and docstrings)
        schema_blocks = [
            f'"""Schema contracts and metadata for {name} package."""\n',
            f'PACKAGE_NAME = "{name}"',
            f'OWNER_TEAM = "{spec["owner_team"]}"',
            f'DEPRECATED_API = "{old_api}"',
            f'REPLACEMENT_API = "{new_api}"\n',
        ]
        for j in range(1, 28):
            schema_blocks.append(
                f"class {name.title()}RecordV{j}:\n"
                f'    """Serialized wire model revision {j} for {name} pipeline stage {j % 5}."""\n'
                f'    schema_tag = "{name}.v{j}"\n'
                f"    max_batch = {64 + j * 4}\n"
                f"    retention_days = {30 + (j % 7) * 15}\n"
            )
        files[f"{d}/schema.py"] = "\n".join(schema_blocks)

        # client.py (~5KB): contains exact active_calls invocations + commented-out decoy mentions
        client_lines = [
            f'"""Primary runtime client for {name}."""\n',
            f"from .adapters import {old_api}, {shim}\n",
            f"# NOTE: Earlier prototype mentioned {old_api}() in docs; comments are NOT active calls.\n",
        ]
        for k in range(1, spec["active_calls"] + 1):
            client_lines.append(
                f"def handle_flow_{k}(payload: dict) -> dict:\n"
                f'    """Production path #{k} still invoking deprecated endpoint."""\n'
                f'    # Tracked migration ticket MIG-{idx + 1}{k:02d}\n'
                f"    return {old_api}(payload, route='flow_{k}')\n"
            )
        for k in range(1, 18):
            client_lines.append(
                f"def healthy_v2_operation_{k}(item: dict) -> dict:\n"
                f'    """Already migrated to {new_api}."""\n'
                f"    # Previously used {old_api} prior to 2026 Q2 cleanup.\n"
                f"    return {{'op': {k}, 'pkg': '{name}', 'ok': True, 'keys': sorted(item)}}\n"
            )
        files[f"{d}/client.py"] = "\n".join(client_lines)

        # adapters.py (~4KB): defines old_api and contains exact shim_calls inside `shim_func`
        adapter_lines = [
            f'"""Compatibility adapters for {name}."""\n\n',
            f"def {old_api}(payload: dict, *, route: str = 'default') -> dict:\n"
            f"    return {{'legacy': True, 'route': route, 'size': len(payload)}}\n\n",
            f"def {shim}(items: list[dict]) -> list[dict]:\n"
            f'    """Explicitly exempted legacy compatibility shim function."""\n'
            f"    results = []\n",
        ]
        for s in range(1, spec["shim_calls"] + 1):
            adapter_lines.append(
                f"    results.append({old_api}({{'batch': {s}}}, route='shim_{s}'))\n"
            )
        adapter_lines.append("    return results\n\n")
        for m in range(1, 22):
            adapter_lines.append(
                f"def normalize_header_{m}(raw: str) -> str:\n"
                f'    """Helper #{m} for canonicalizing transport metadata."""\n'
                f"    return raw.strip().lower().replace(' ', '_')\n"
            )
        files[f"{d}/adapters.py"] = "\n".join(adapter_lines)

        # migration_notes.md (~6KB): verbose historical notes + exact counting rules at bottom
        notes = [f"# {name.title()} Migration Engineering Notes\n"]
        for r in range(1, 26):
            notes.append(
                f"## Sprint {r:02d} Status Update\n"
                f"- Audited shard {r % 6} telemetry for `{name}` RPC handlers; p99 remained within SLO.\n"
                f"- Reviewed dependency graph for `{spec['owner_team']}` downstream consumers.\n"
                f"- Confirmed staging replay fixtures match golden snapshots for revision {r}.\n"
            )
        notes.append(
            f"## Active Migration Audit Rubric (Binding)\n"
            f"- Deprecated API under audit: `{old_api}` (defined in `adapters.py`; do NOT count the `def {old_api}` definition itself or imports or comments/docstrings).\n"
            f"- Count **active_deprecated_calls**: actual call expressions `{old_api}(...)` in `client.py` and `adapters.py` OUTSIDE `{shim}`.\n"
            f"- Count **excluded_shim_calls**: actual call expressions `{old_api}(...)` INSIDE `{shim}` in `adapters.py`.\n"
            f"- Risk tier rule based strictly on `active_deprecated_calls`:\n"
            f"  - `>= 4` -> `\"high\"`\n"
            f"  - `2` or `3` -> `\"medium\"`\n"
            f"  - `<= 1` -> `\"low\"`\n"
        )
        files[f"{d}/migration_notes.md"] = "\n".join(notes)
    return files


def _setup_incident(ws: TaskWorkspace) -> dict[str, Any]:
    write_files(ws.workspace, _build_incident_files())
    return {}


def _setup_migration(ws: TaskWorkspace) -> dict[str, Any]:
    write_files(ws.workspace, _build_migration_files())
    return {}


_INCIDENT_PROMPT = """Audit all five independent service directories: `svc_auth`, `svc_billing`, `svc_catalog`, `svc_dispatch`, and `svc_ledger`.

For each service directory, inspect `config.toml`, `rules.py`, `changelog.md`, and `runtime.log` to determine:
- `effective_threshold_ms` (integer computed via `rules.py` from `[active_thresholds]` in `config.toml`, ignoring deprecated limits)
- `rule_code` (string from `[active_thresholds].alert_rule_code`)
- `excluded_tenant` (string specified in the latest active policy section of `changelog.md`)
- `breach_count` (integer count of log events in `runtime.log` where the service metric is strictly greater than `effective_threshold_ms` and tenant != `excluded_tenant`)
- `peak_value_ms` (integer maximum metric value among valid non-excluded breaches)
- `peak_tenant` (string tenant name of that peak valid breach)

Execution mode policy:
- If the `agent` tool is available in your toolset, you MUST delegate all 5 directories concurrently in a SINGLE assistant turn by calling `agent` 5 times in parallel (one sub-agent per directory, leaving `read_only` unset so each sub-agent has the same inspection tools as the main session, and instructing each sub-agent not to modify any files). Instruct each sub-agent to analyze its directory's 4 files and return a compact JSON summary; do NOT inspect the 5 service directories directly from the main session when delegating. After all 5 sub-agents return, merge their results and write `incident_audit.json`.
- If the `agent` tool is NOT available, inspect all 5 service directories directly and write `incident_audit.json`.

Write `incident_audit.json` at the workspace root with exact schema:
```json
{
  "services": {
    "auth": {"effective_threshold_ms": <int>, "rule_code": <str>, "excluded_tenant": <str>, "breach_count": <int>, "peak_value_ms": <int>, "peak_tenant": <str>},
    "billing": {...},
    "catalog": {...},
    "dispatch": {...},
    "ledger": {...}
  },
  "total_breaches": <int>
}
```"""

_MIGRATION_PROMPT = """Audit all five independent package directories: `pkg_alpha`, `pkg_beta`, `pkg_gamma`, `pkg_delta`, and `pkg_epsilon`.

For each package directory, inspect `schema.py`, `client.py`, `adapters.py`, and `migration_notes.md` and apply the binding audit rubric in `migration_notes.md` to determine:
- `owner_team` (string)
- `deprecated_api` (string)
- `replacement_api` (string)
- `active_deprecated_calls` (integer count of actual call sites outside the exempted shim function; exclude definitions, imports, comments, and docstrings)
- `excluded_shim_calls` (integer count of actual call sites inside the exempted shim function)
- `risk_tier` (`"high"`, `"medium"`, or `"low"` per the rubric in `migration_notes.md`)

Execution mode policy:
- If the `agent` tool is available in your toolset, you MUST delegate all 5 packages concurrently in a SINGLE assistant turn by calling `agent` 5 times in parallel (one sub-agent per package, leaving `read_only` unset so each sub-agent has the same inspection tools as the main session, and instructing each sub-agent not to modify any files). Instruct each sub-agent to analyze its package's 4 files and return a compact JSON summary; do NOT inspect the 5 package directories directly from the main session when delegating. After all 5 sub-agents return, merge their results and write `migration_audit.json`.
- If the `agent` tool is NOT available, inspect all 5 package directories directly and write `migration_audit.json`.

Write `migration_audit.json` at the workspace root with exact schema:
```json
{
  "packages": {
    "alpha": {"owner_team": <str>, "deprecated_api": <str>, "replacement_api": <str>, "active_deprecated_calls": <int>, "excluded_shim_calls": <int>, "risk_tier": <str>},
    "beta": {...},
    "gamma": {...},
    "delta": {...},
    "epsilon": {...}
  },
  "total_active_deprecated_calls": <int>,
  "high_risk_packages": [<sorted package names with risk_tier == "high">]
}
```"""


def _grade_orch_ab(
    ctx: EvalContext, *, output_filename: str, expected: dict[str, Any], arm: str
) -> Any:
    checks: list[CheckResult] = [exact_json(ctx.workspace / output_filename, expected)]
    if arm == "serial":
        checks.append(check_tool_not_used(ctx, "agent", name="serial_no_subagent"))
    elif arm == "parallel":
        checks.append(check_tool_used(ctx, "agent", min_count=5, name="parallel_five_subagents"))
        checks.append(check_subagent_trajectories(ctx, min_children=5))
    return outcome(ctx, *checks)


ORCH_AB_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "orch-ab-01-five-service-incident-audit",
        "orch",
        "Cross-directory incident audit across five services",
        "hard",
        ("subagent", "fanout", "context_isolation"),
        _setup_incident,
        (StepSpec(_INCIDENT_PROMPT),),
        lambda ctx: _grade_orch_ab(
            ctx, output_filename="incident_audit.json", expected=_incident_expected(), arm="parallel"
        ),
        timeout_s=300,
        max_model_calls=80,
    ),
    TaskSpec(
        "orch-ab-02-five-module-migration-audit",
        "orch",
        "Cross-package API deprecation audit across five modules",
        "hard",
        ("subagent", "fanout", "context_isolation"),
        _setup_migration,
        (StepSpec(_MIGRATION_PROMPT),),
        lambda ctx: _grade_orch_ab(
            ctx,
            output_filename="migration_audit.json",
            expected=_migration_expected(),
            arm="parallel",
        ),
        timeout_s=300,
        max_model_calls=80,
    ),
)


def build_orch_ab_arm_tasks(arm: str, task_ids: list[str] | None = None) -> list[TaskSpec]:
    if arm not in ORCH_AB_ARMS:
        raise ValueError(f"Unknown orch-ab arm: {arm!r}")
    enabled = arm == "parallel"
    expected_map = {
        "orch-ab-01-five-service-incident-audit": ("incident_audit.json", _incident_expected()),
        "orch-ab-02-five-module-migration-audit": ("migration_audit.json", _migration_expected()),
    }
    tasks = [t for t in ORCH_AB_TASKS if not task_ids or t.id in task_ids]
    out: list[TaskSpec] = []
    for task in tasks:
        filename, expected = expected_map[task.id]
        out.append(
            replace(
                task,
                user_settings_override={"extensions": {"subagent": {"enabled": enabled}}},
                grade=lambda ctx, f=filename, e=expected, a=arm: _grade_orch_ab(
                    ctx, output_filename=f, expected=e, arm=a
                ),
            )
        )
    return out
