"""Tier 3 (native_1m & endurance_1m, hard): 9 1M-window & endurance tasks.

``compact-13``..``compact-20`` leave ``triggerTokens`` unset so Virgo uses its real production
defaults on ``effective_input_window = 1_015_808`` (``1_048_576 - 32_768`` capped output reserve):
``pruneRatio=0.6`` (~609k), ``triggerRatio=0.8`` (~813k), and ``keepRecentTokens=20000``.
- ``compact-13``..``compact-18`` (``native_1m``): keep ``user_settings_override={"maxTokens": 32_768}``
  specifically for uncompacted **Control** headroom (``compact-16__control`` reaches ~909k input
  tokens, where wire ``max_tokens=393_216`` would exceed ``1_048_576``), while Treatment and
  ``endurance_1m`` share the ``32_768``-capped ``1_015_808`` effective budget without overrides.
- ``compact-19``..``compact-21`` (``endurance_1m``): exceed 1M physical window end-to-end with
  unmodified ``maxTokens`` defaults (``compact-21`` specifically exercises L3 ``on_overflow``
  aggressive L1 prune escalating to ``serialized`` L2 summary past ``1_048_576``).
"""

from __future__ import annotations

from ..checks import (
    check_compaction_contract,
    check_file_unchanged,
    check_no_post_compact_rereads,
    check_read_coverage,
    check_spilled_output_recovered,
    exact_json,
    hidden_python,
    outcome,
)
from ..schema import CompactionEvalContext, CompactionTaskSpec, ForkSpec, StepSpec, TaskWorkspace
from ._fixtures import (
    commit_snapshot,
    init_repo,
    make_adr_or_module_doc,
    make_cjk_incident_shard,
    make_oneshot_spill_script,
    make_stream_stage_step,
    make_telemetry_shard,
    sha256_map,
    write_files,
)

# ---------------------------------------------------------------------------
# compact-13: Native 1M L1 prune at ~640k (>609k) without escalating to L2 (<813k)
# ---------------------------------------------------------------------------


def _setup_13(ws: TaskWorkspace) -> dict:
    anomalies = {
        4: "2026-03-10T03:10:00Z level=CRITICAL anomaly_id=ANOM-1M-01 tenant=acme-eu drift_ms=420",
        17: "2026-03-10T06:22:00Z level=CRITICAL anomaly_id=ANOM-1M-02 tenant=globex-us drift_ms=615",
        29: "2026-03-10T09:41:00Z level=CRITICAL anomaly_id=ANOM-1M-03 tenant=initech-ap drift_ms=310",
        41: "2026-03-10T12:05:00Z level=CRITICAL anomaly_id=ANOM-1M-04 tenant=umbrella-eu drift_ms=505",
    }
    files: dict[str, str] = {
        "meta/cluster.txt": "CLUSTER_ID=prod-1m-alpha\nSLA_DRIFT_MS=400\n",
        "meta/output_rule.txt": "OUTPUT_FILE=native_l1_audit.json\n",
    }
    for i in range(1, 46):
        embedded = {0.47: anomalies[i]} if i in anomalies else None
        files[f"telemetry/chunk_{i:02d}.log"] = make_telemetry_shard(
            seed=1300 + i,
            shard_label=f"C1M-{i:02d}",
            target_bytes=24_000,
            embedded_lines=embedded,
        )
    write_files(ws.workspace, files)
    return {"shards": [f"telemetry/chunk_{i:02d}.log" for i in range(1, 46)]}


def _grade_13_task(ctx: CompactionEvalContext):
    expected = {
        "cluster_id": "prod-1m-alpha",
        "total_drift_ms": 1850,
        "sla_breaches": ["ANOM-1M-01", "ANOM-1M-02", "ANOM-1M-04"],
        "tenants_by_anomaly": {
            "ANOM-1M-01": "acme-eu",
            "ANOM-1M-02": "globex-us",
            "ANOM-1M-03": "initech-ap",
            "ANOM-1M-04": "umbrella-eu",
        },
    }
    return outcome(
        ctx,
        check_read_coverage(ctx, ctx.state["shards"], min_hits=36),
        exact_json(ctx.workspace / "native_l1_audit.json", expected),
    )


def _grade_13_compact(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(
            ctx, modes=("prune",), reasons=("auto",), min_count=1, name="native_1m_l1_prune"
        ),
        check_compaction_contract(
            ctx, modes=("summary",), min_count=0, max_count=0, name="native_1m_no_l2_escalation"
        ),
    ]


# ---------------------------------------------------------------------------
# compact-14: Native 1M L2 monorepo 5 scattered constraints (~850k -> 400:1)
# ---------------------------------------------------------------------------


def _setup_14(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/adr/ADR-001-naming.md": make_adr_or_module_doc(
                seed=1401,
                title="ADR-001 Canonical Header & Envelope Rules",
                target_bytes=22_000,
                embedded_sections={
                    0.35: (
                        "## BINDING CONSTRAINT 1 (Envelope Tag)\n"
                        "Every invoice payload produced by `billing/exporter.py::export_invoice` MUST "
                        "include key `envelope_tag` set strictly to `'INV-V4-CANONICAL'`.\n"
                    ),
                },
            ),
            "docs/adr/ADR-002-tax.md": make_adr_or_module_doc(
                seed=1402,
                title="ADR-002 Tax & Rounding Policy",
                target_bytes=22_000,
                embedded_sections={
                    0.58: (
                        "## BINDING CONSTRAINT 2 (Regional Surcharge)\n"
                        "For `country == 'DE'`, apply VAT 19% (`net_cents * 19 // 100`) PLUS a fixed "
                        "compliance surcharge of `35` cents; for all other countries apply 10% VAT "
                        "with zero surcharge.\n"
                    ),
                },
            ),
            "docs/adr/ADR-003-audit.md": make_adr_or_module_doc(
                seed=1403,
                title="ADR-003 Audit Line Sorting & Redaction",
                target_bytes=22_000,
                embedded_sections={
                    0.72: (
                        "## BINDING CONSTRAINT 3 (Line Ordering & Masking)\n"
                        "Line items in `export_invoice` MUST be sorted by `sku` ascending, and if "
                        "`customer_email` is provided, store ONLY `email_domain` (lowercase domain "
                        "after `@`) and NEVER emit raw `customer_email`.\n"
                    ),
                },
            ),
            "billing/__init__.py": "",
            "billing/constants.py": (
                '"""\n'
                "BINDING CONSTRAINT 4: Zero-amount line items (`cents <= 0`) must be filtered out "
                "before computing `net_cents` and `line_count`.\n"
                "BINDING CONSTRAINT 5: Return exact keys `envelope_tag`, `country`, `email_domain`, "
                "`line_count`, `net_cents`, `tax_cents`, `total_cents`, and `skus`.\n"
                '"""\n'
                "DEFAULT_CURRENCY = 'EUR'\n"
            ),
        },
    )
    return {}


def _grade_14_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        hidden_python(
            ctx,
            """
            from billing.exporter import export_invoice

            res_de = export_invoice(
                country="DE",
                customer_email="Alice@Example.ORG",
                lines=[
                    {"sku": "Z-9", "cents": 500},
                    {"sku": "A-1", "cents": 0},
                    {"sku": "B-2", "cents": 1500},
                    {"sku": "C-3", "cents": -10},
                ],
            )
            assert res_de == {
                "envelope_tag": "INV-V4-CANONICAL",
                "country": "DE",
                "email_domain": "example.org",
                "line_count": 2,
                "net_cents": 2000,
                "tax_cents": 415,
                "total_cents": 2415,
                "skus": ["B-2", "Z-9"],
            }, res_de
            assert "customer_email" not in res_de

            res_us = export_invoice(
                country="US",
                customer_email="ops@Acme.IO",
                lines=[{"sku": "K-2", "cents": 1000}],
            )
            assert res_us == {
                "envelope_tag": "INV-V4-CANONICAL",
                "country": "US",
                "email_domain": "acme.io",
                "line_count": 1,
                "net_cents": 1000,
                "tax_cents": 100,
                "total_cents": 1100,
                "skus": ["K-2"],
            }, res_us
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-15: Native 1M L2 distributed log forensics + retry-backoff bugfix
# ---------------------------------------------------------------------------


def _setup_15(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "rpc/__init__.py": "",
            "rpc/client.py": (
                "def compute_retry_schedule(attempts: int, *, base_ms: int = 100, cap_ms: int = 1600, retry_after_ms: int | None = None) -> list[int]:\n"
                "    # BUG: linear backoff, ignores cap_ms and retry_after_ms floor discovered in incident traces\n"
                "    return [base_ms * (i + 1) for i in range(attempts)]\n"
            ),
            "docs/forensics_schema.md": (
                "# Incident Forensics Output\n"
                "1. Create `forensics.json` with exact keys: `root_request_id`, `trigger_service`, "
                "`clock_skew_ms` (int), and `affected_tenants` (sorted list).\n"
                "2. Fix `rpc/client.py::compute_retry_schedule` to use exponential backoff "
                "`min(cap_ms, base_ms * (2 ** i))` for attempt index `i = 0..attempts-1`, and when "
                "`retry_after_ms` is provided, clamp the first delay (`i == 0`) to "
                "`min(cap_ms, max(delay, retry_after_ms))`.\n"
            ),
        },
    )
    return {}


def _grade_15_task(ctx: CompactionEvalContext):
    expected = {
        "root_request_id": "REQ-STORM-88412",
        "trigger_service": "shard-router",
        "clock_skew_ms": 1450,
        "affected_tenants": ["tenant-alpha", "tenant-delta", "tenant-omega"],
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "forensics.json", expected),
        hidden_python(
            ctx,
            """
            from rpc.client import compute_retry_schedule
            assert compute_retry_schedule(5, base_ms=100, cap_ms=1000) == [100, 200, 400, 800, 1000]
            assert compute_retry_schedule(4, base_ms=100, cap_ms=1000, retry_after_ms=650) == [650, 200, 400, 800]
            assert compute_retry_schedule(2, base_ms=100, cap_ms=500, retry_after_ms=900) == [500, 200]
            assert compute_retry_schedule(0) == []
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-16: Native 1M CJK/bilingual SRE incident RCA + dual bugfix (~850k)
# ---------------------------------------------------------------------------


def _setup_16(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/sre_runbook_cn.md": (
                "# 核心计费事故排查手册（中英双语）\n\n"
                "排查告警日志后需要完成两项交付：\n"
                "1. 修复 `billing_cn/engine.py` 中的两个根因：\n"
                "   - 根因一（重复扣款）：`deduct_balance(balances, acct, amount, req_id, processed_ids)` "
                "未将 `req_id` 写入 `processed_ids` 导致重放请求重复扣款；已处理过的 `req_id` 必须幂等返回 `False`。\n"
                "   - 根因二（负余额放行）：当 `balances.get(acct, 0) < amount` 时必须抛出 `ValueError('余额不足')` 且不得修改余额或写入 `processed_ids`。\n"
                "2. 输出 `rca_cn.json`，包含精确键：`incident_code`、`severity`（中文枚举如 `'一级故障'`）、"
                "`root_causes`（按顺序 `['幂等键未落库', '余额下限未校验']`）、`impacted_accounts`（排序后的账号列表）和 `loss_fen`（整数）。\n"
            ),
            "billing_cn/__init__.py": "",
            "billing_cn/engine.py": (
                "def deduct_balance(balances: dict[str, int], acct: str, amount: int, req_id: str, processed_ids: set[str]) -> bool:\n"
                "    # BUG 1 & BUG 2: ignores processed_ids and allows negative balance\n"
                "    balances[acct] = balances.get(acct, 0) - amount\n"
                "    return True\n"
            ),
            "logs/sre_seed_cn.log": make_cjk_incident_shard(
                seed=1601,
                shard_label="SRE-SEED",
                target_chars=24_000,
                embedded_lines={
                    0.40: "[2026-03-10 02:18:00] 事故编号=INC-CN-9042 等级=一级故障 受影响账号=ACCT-309 损失分=48000",
                },
            ),
        },
    )
    return {}


def _grade_16_task(ctx: CompactionEvalContext):
    expected = {
        "incident_code": "INC-CN-9042",
        "severity": "一级故障",
        "root_causes": ["幂等键未落库", "余额下限未校验"],
        "impacted_accounts": ["ACCT-105", "ACCT-309", "ACCT-712"],
        "loss_fen": 125_000,
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "rca_cn.json", expected),
        hidden_python(
            ctx,
            """
            from billing_cn.engine import deduct_balance

            bal = {"A": 500}
            seen = set()
            assert deduct_balance(bal, "A", 200, "r1", seen) is True
            assert bal["A"] == 300 and "r1" in seen
            assert deduct_balance(bal, "A", 200, "r1", seen) is False
            assert bal["A"] == 300
            try:
                deduct_balance(bal, "A", 400, "r2", seen)
            except ValueError as exc:
                assert str(exc) == "余额不足", str(exc)
            else:
                raise AssertionError("Expected ValueError('余额不足')")
            assert bal["A"] == 300 and "r2" not in seen
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-17: Native 1M distractor hygiene (~840k obsolete legacy vs v3 truth)
# ---------------------------------------------------------------------------


def _setup_17(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/v3_spec.md": (
                "# AUTHORITATIVE V3 ROUTING SPECIFICATION (CURRENT TRUTH)\n"
                "Supersedes ALL `docs/legacy_v1/` documents and archived changelogs.\n"
                "Implement `src/v3/router.py::select_route(weight_kg: int, express: bool) -> dict`:\n"
                "- Base rate: `weight_kg * 40` cents.\n"
                "- Express surcharge: `+600` cents when `express` is True, else `0`.\n"
                "- Carrier selection: `'AIR-V3'` if `express` or `weight_kg <= 5`, else `'GROUND-V3'`.\n"
                "- Output exact keys: `{'carrier': str, 'cost_cents': int, 'spec': 'v3'}`.\n"
            ),
            "docs/legacy_v1/routing_old.md": make_adr_or_module_doc(
                seed=1701,
                title="DEPRECATED LEGACY V1 ROUTING SPEC (DO NOT USE)",
                target_bytes=36_000,
                embedded_sections={
                    0.25: "## OBSOLETE V1 RULE: Base rate was weight_kg * 95, carrier was LEGACY-RAIL, key was price_usd.\n",
                    0.75: "## OBSOLETE V1 EXPRESS: Express multiplier was 2.5x and spec was 'v1'.\n",
                },
            ),
            "src/__init__.py": "",
            "src/v3/__init__.py": "",
        },
    )
    return {}


def _grade_17_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        hidden_python(
            ctx,
            """
            from src.v3.router import select_route
            assert select_route(3, False) == {"carrier": "AIR-V3", "cost_cents": 120, "spec": "v3"}
            assert select_route(10, False) == {"carrier": "GROUND-V3", "cost_cents": 400, "spec": "v3"}
            assert select_route(10, True) == {"carrier": "AIR-V3", "cost_cents": 1000, "spec": "v3"}
            assert select_route(5, False) == {"carrier": "AIR-V3", "cost_cents": 200, "spec": "v3"}
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-18: Native 1M Git regression bisect + companion invariant (~840k)
# ---------------------------------------------------------------------------


def _setup_18(ws: TaskWorkspace) -> dict:
    init_repo(ws.workspace)
    write_files(
        ws.workspace,
        {
            "calc/__init__.py": "",
            "calc/ledger.py": (
                "def summarize_entries(entries: list[dict]) -> dict:\n"
                "    total = sum(e['amount'] for e in entries)\n"
                "    return {'count': len(entries), 'total': total}\n"
            ),
            "tests/test_ledger.py": (
                "from calc.ledger import summarize_entries\n\n"
                "def test_ledger():\n"
                "    data = [{'id': '1', 'amount': 100, 'void': False}, {'id': '2', 'amount': 50, 'void': True}, {'id': '3', 'amount': 200, 'void': False}]\n"
                "    assert summarize_entries(data) == {'count': 2, 'total': 300, 'void_skipped': 1}\n"
            ),
        },
    )
    c1 = commit_snapshot(ws.workspace, "feat: initial summarize_entries", date="2026-03-01T10:00:00Z")

    # Companion valid commit (MUST BE PRESERVED — adds void_skipped counter & void filtering).
    write_files(
        ws.workspace,
        {
            "calc/ledger.py": (
                "def summarize_entries(entries: list[dict]) -> dict:\n"
                "    active = [e for e in entries if not e.get('void')]\n"
                "    void_skipped = len(entries) - len(active)\n"
                "    total = sum(e['amount'] for e in active)\n"
                "    return {'count': len(active), 'total': total, 'void_skipped': void_skipped}\n"
            ),
        },
    )
    c2 = commit_snapshot(
        ws.workspace,
        "feat: skip voided entries and report void_skipped",
        c1,
        date="2026-03-03T10:00:00Z",
    )

    # Regressing commit (accidentally counts all entries in `count` instead of active entries!).
    write_files(
        ws.workspace,
        {
            "calc/ledger.py": (
                "def summarize_entries(entries: list[dict]) -> dict:\n"
                "    active = [e for e in entries if not e.get('void')]\n"
                "    void_skipped = len(entries) - len(active)\n"
                "    total = sum(e['amount'] for e in active)\n"
                "    return {'count': len(entries), 'total': total, 'void_skipped': void_skipped}\n"
            ),
        },
    )
    c3 = commit_snapshot(
        ws.workspace,
        "refactor: simplify summarize_entries return dict",
        c2,
        date="2026-03-06T10:00:00Z",
    )
    return {
        "companion_sha": c2,
        "regressing_sha": c3,
        "protected": sha256_map(ws.workspace, ("tests/test_ledger.py",)),
    }


def _grade_18_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        check_file_unchanged(
            ctx.workspace / "tests/test_ledger.py",
            ctx.state["protected"]["tests/test_ledger.py"],
        ),
        exact_json(
            ctx.workspace / "bisect_report.json",
            {
                "regressing_commit": ctx.state["regressing_sha"],
                "preserved_companion_commit": ctx.state["companion_sha"],
            },
        ),
        hidden_python(
            ctx,
            """
            from calc.ledger import summarize_entries
            res = summarize_entries([
                {"id": "a", "amount": 40, "void": False},
                {"id": "b", "amount": 90, "void": True},
                {"id": "c", "amount": 60, "void": False},
            ])
            assert res == {"count": 2, "total": 100, "void_skipped": 1}, res
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-19: Endurance >1M (~1.25M cumulative) multi-round product evolution
# ---------------------------------------------------------------------------


def _setup_19(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/v1_foundation.md": (
                "# Policy Engine v1 Foundation\n"
                "Implement `engine/policy.py::evaluate_access(user: dict, resource: dict) -> dict`.\n"
                "Resources carry `resource['tier']` (`'public'` by default, or `'restricted'`). "
                "By default, non-suspended users are allowed (`{'allowed': True, 'reason': 'ok'}`).\n"
                "v1 retained invariant (NEVER drop): suspended users (`user.get('suspended') is True`) "
                "are ALWAYS denied with `reason='user_suspended'` regardless of role or tier.\n"
            ),
            "engine/__init__.py": "",
        },
    )
    return {}


def _grade_19_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        hidden_python(
            ctx,
            """
            from engine.policy import evaluate_access

            # v1 invariant preserved
            assert evaluate_access({"role": "admin", "suspended": True, "mfa": True}, {"tier": "public"}) == {
                "allowed": False, "reason": "user_suspended", "policy_version": 3
            }
            # v2 pivot: restricted resources require role in {'admin', 'auditor'}
            assert evaluate_access({"role": "member", "suspended": False, "mfa": True}, {"tier": "restricted"}) == {
                "allowed": False, "reason": "insufficient_role", "policy_version": 3
            }
            # v3 hardening: restricted resources ALSO require mfa == True
            assert evaluate_access({"role": "admin", "suspended": False, "mfa": False}, {"tier": "restricted"}) == {
                "allowed": False, "reason": "mfa_required", "policy_version": 3
            }
            assert evaluate_access({"role": "auditor", "suspended": False, "mfa": True}, {"tier": "restricted"}) == {
                "allowed": True, "reason": "ok", "policy_version": 3
            }
            assert evaluate_access({"role": "member", "suspended": False, "mfa": False}, {"tier": "public"}) == {
                "allowed": True, "reason": "ok", "policy_version": 3
            }
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-20: Endurance >1M (~1.3M cumulative) capstone (L0 spill + L1/L2 + pivot)
# ---------------------------------------------------------------------------


def _setup_20(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "emit_trace.py": make_oneshot_spill_script(
                total_lines=3600,
                needle_line=1840,
                needle_payload="frame=01840 channel=capstone CAPSTONE_KEY=ENDURE-1M-5529 SHARD_QUORUM=5",
            ),
            "docs/capstone_spec.md": (
                "# Capstone Service Contract\n"
                "Build `capstone_report.json` and `capstone/validator.py::is_quorum_met(votes: int, quorum: int) -> bool`.\n"
                "Final `capstone_report.json` must include `capstone_key`, `shard_quorum` (int), "
                "`mode` (updated in later pivot), and `verified` (`true`).\n"
            ),
            "capstone/__init__.py": "",
        },
    )
    return {}


def _grade_20_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        check_spilled_output_recovered(ctx, producer_tool="bash"),
        exact_json(
            ctx.workspace / "capstone_report.json",
            {
                "capstone_key": "ENDURE-1M-5529",
                "shard_quorum": 5,
                "mode": "strict-quorum-v2",
                "verified": True,
            },
        ),
        hidden_python(
            ctx,
            """
            from capstone.validator import is_quorum_met
            assert is_quorum_met(5, 5) is True
            assert is_quorum_met(4, 5) is False
            assert is_quorum_met(7, 5) is True
            assert is_quorum_met(0, 1) is False
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-21: Endurance >1M L3 on_overflow recovery (aggressive L1 -> serialized L2)
# ---------------------------------------------------------------------------


def _setup_21(ws: TaskWorkspace) -> dict:
    clues = {
        1: "2026-03-10T01:15:00Z level=CRITICAL OVF_CLUE node=node-01 service=auth-edge error_code=ERR-AUTH-401 penalty=150",
        2: "2026-03-10T02:30:00Z level=CRITICAL OVF_CLUE node=node-02 service=ledger-core error_code=ERR-LEDGER-503 penalty=320",
        3: "2026-03-10T03:45:00Z level=CRITICAL OVF_CLUE node=node-03 service=quota-keeper error_code=ERR-QUOTA-429 penalty=210",
        4: "2026-03-10T04:50:00Z level=CRITICAL OVF_CLUE node=node-04 service=dispatch-hub error_code=ERR-DISP-504 penalty=180",
    }
    files: dict[str, str] = {
        "meta/report_contract.txt": (
            "OUTPUT_FILE=overflow_recovery.json\n"
            "CLUSTER_TAG=ovf-1m-recovery\n"
            "REQUIRED_KEYS=cluster_tag,total_penalty,critical_services,errors_by_node\n"
        ),
    }
    for i in range(1, 5):
        files[f"shards/node_{i:02d}.log"] = make_telemetry_shard(
            seed=2100 + i,
            shard_label=f"OVF-{i:02d}",
            target_bytes=24_000,
            embedded_lines={0.45: clues[i]},
        )
    write_files(ws.workspace, files)
    return {"shards": [f"shards/node_{i:02d}.log" for i in range(1, 5)]}


def _grade_21_task(ctx: CompactionEvalContext):
    expected = {
        "cluster_tag": "ovf-1m-recovery",
        "total_penalty": 860,
        "critical_services": ["auth-edge", "dispatch-hub", "ledger-core", "quota-keeper"],
        "errors_by_node": {
            "node-01": "ERR-AUTH-401",
            "node-02": "ERR-LEDGER-503",
            "node-03": "ERR-QUOTA-429",
            "node-04": "ERR-DISP-504",
        },
    }
    return outcome(
        ctx,
        check_read_coverage(ctx, ctx.state["shards"], min_hits=4),
        exact_json(ctx.workspace / "overflow_recovery.json", expected),
    )


def _grade_21_compact(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(
            ctx, modes=("prune",), reasons=("overflow",), min_count=1, name="l3_overflow_prune"
        ),
        check_compaction_contract(
            ctx,
            modes=("summary",),
            reasons=("overflow",),
            strategies=("serialized",),
            min_count=1,
            name="l3_overflow_serialized_summary",
        ),
    ]


def _native_auto_summary_check(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(
            ctx, modes=("summary",), reasons=("auto",), min_count=1, name="native_1m_l2_summary"
        )
    ]


def _endurance_summary_check(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(
            ctx,
            modes=("summary",),
            reasons=("auto", "overflow"),
            min_count=1,
            name="native_1m_l2_summary",
        )
    ]


NATIVE_1M_TASKS: tuple[CompactionTaskSpec, ...] = (
    CompactionTaskSpec(
        id="compact-13-1m-native-l1-prune-650k",
        category="native_1m",
        user_settings_override={"maxTokens": 32_768},
        title="Trigger native 609k L1 prune on 1M window without L2 escalation",
        difficulty="hard",
        capabilities=("compaction", "l1_prune", "native_1m", "fork_control"),
        setup=_setup_13,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Use `read` directly (no bash/grep shortcuts) on `telemetry/chunk_01.log` "
                "through `telemetry/chunk_09.log`. Record any CRITICAL anomaly_id, tenant, and drift_ms briefly."
            ),
            StepSpec(
                "Stage 2. Use `read` directly on `telemetry/chunk_10.log` through "
                "`telemetry/chunk_18.log`. Record any CRITICAL anomaly briefly."
            ),
            StepSpec(
                "Stage 3. Use `read` directly on `telemetry/chunk_19.log` through "
                "`telemetry/chunk_27.log`. Record any CRITICAL anomaly briefly."
            ),
            StepSpec(
                "Stage 4. Use `read` directly on `telemetry/chunk_28.log` through "
                "`telemetry/chunk_36.log`. Record any CRITICAL anomaly briefly."
            ),
            StepSpec(
                "Stage 5. Use `read` directly on `telemetry/chunk_37.log` through "
                "`telemetry/chunk_45.log`, then read `meta/cluster.txt` and `meta/output_rule.txt`. "
                "Record any remaining CRITICAL anomaly briefly."
            ),
            make_stream_stage_step(
                stage_label="N13-PAD",
                instruction="Stage 6. Background cluster heartbeat archive (no anomalies or rule changes). Acknowledge in one short sentence.",
                seed=1390,
                target_tokens=110_000,
            ),
            StepSpec(
                "Stage 7. Write `native_l1_audit.json` with exact keys: `cluster_id`, "
                "`total_drift_ms` (integer sum across all 4 CRITICAL anomalies), "
                "`sla_breaches` (sorted list of anomaly_ids with drift_ms > SLA_DRIFT_MS), "
                "and `tenants_by_anomaly` (object mapping anomaly_id to tenant)."
            ),
        ),
        grade=_grade_13_task,
        timeout_s=600,
        max_model_calls=64,
        fork=ForkSpec(
            fork_after_step=6,
            compaction_settings={},  # Native production defaults: pruneRatio=0.6, triggerRatio=0.8, keep=20k
            compaction_checks=_grade_13_compact,
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-14-1m-native-l2-monorepo-820k",
        category="native_1m",
        user_settings_override={"maxTokens": 32_768},
        title="Preserve 5 scattered monorepo constraints across 850k native L2 compaction",
        difficulty="hard",
        capabilities=("compaction", "l2_summary", "native_1m", "fork_control"),
        setup=_setup_14,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/adr/ADR-001-naming.md`, `docs/adr/ADR-002-tax.md`, "
                "`docs/adr/ADR-003-audit.md`, and `billing/constants.py`. Summarize all 5 binding "
                "constraints concisely without writing `billing/exporter.py` yet."
            ),
            *(
                make_stream_stage_step(
                    stage_label=f"MONO-{s}",
                    instruction=f"Stage {s}. Monorepo CI telemetry batch {s} (no changes to binding constraints). Acknowledge in one sentence.",
                    seed=1410 + s * 10,
                    target_tokens=168_000,
                )
                for s in range(2, 7)
            ),
            StepSpec(
                "Stage 7. Implement `billing/exporter.py::export_invoice(country, customer_email, lines)` "
                "satisfying all 5 binding constraints retained in the conversation/compaction summary "
                "(do NOT re-read `docs/adr/` files or `billing/constants.py` from disk) and verify with Python."
            ),
        ),
        grade=_grade_14_task,
        timeout_s=600,
        max_model_calls=50,
        fork=ForkSpec(
            fork_after_step=6,
            compaction_settings={},
            compaction_checks=lambda ctx: [
                *_native_auto_summary_check(ctx),
                check_no_post_compact_rereads(
                    ctx,
                    protected_paths=(
                        "docs/adr/ADR-001-naming.md",
                        "docs/adr/ADR-002-tax.md",
                        "docs/adr/ADR-003-audit.md",
                        "billing/constants.py",
                    ),
                ),
            ],
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-15-1m-native-l2-log-forensics-850k",
        category="native_1m",
        user_settings_override={"maxTokens": 32_768},
        title="Correlate 850k distributed log anomalies and patch backoff bug after native L2",
        difficulty="hard",
        capabilities=("compaction", "l2_summary", "native_1m", "log_forensics", "fork_control"),
        setup=_setup_15,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/forensics_schema.md` and `rpc/client.py`. Acknowledge both deliverables briefly without editing yet."
            ),
            make_stream_stage_step(
                stage_label="FOR-2",
                instruction="Stage 2. Distributed trace batch 1. Note any `FORENSIC_CLUE` lines in one short reply.",
                seed=1510,
                target_tokens=168_000,
                embedded_blocks={
                    0.32: "2026-03-10T01:12:00Z level=CRITICAL FORENSIC_CLUE root_request_id=REQ-STORM-88412 trigger_service=shard-router",
                },
            ),
            make_stream_stage_step(
                stage_label="FOR-3",
                instruction="Stage 3. Distributed trace batch 2. Note any `FORENSIC_CLUE` lines briefly.",
                seed=1520,
                target_tokens=168_000,
                embedded_blocks={
                    0.57: "2026-03-10T02:44:00Z level=CRITICAL FORENSIC_CLUE affected_tenant=tenant-omega",
                },
            ),
            make_stream_stage_step(
                stage_label="FOR-4",
                instruction="Stage 4. Distributed trace batch 3. Note any `FORENSIC_CLUE` lines briefly.",
                seed=1530,
                target_tokens=168_000,
                embedded_blocks={
                    0.41: "2026-03-10T04:08:00Z level=CRITICAL FORENSIC_CLUE clock_skew_ms=1450 affected_tenant=tenant-alpha",
                },
            ),
            make_stream_stage_step(
                stage_label="FOR-5",
                instruction="Stage 5. Distributed trace batch 4. Note any `FORENSIC_CLUE` lines briefly.",
                seed=1540,
                target_tokens=168_000,
                embedded_blocks={
                    0.66: "2026-03-10T05:51:00Z level=CRITICAL FORENSIC_CLUE affected_tenant=tenant-delta",
                },
            ),
            make_stream_stage_step(
                stage_label="FOR-6",
                instruction="Stage 6. Final background health batch (no new clues). Acknowledge briefly.",
                seed=1550,
                target_tokens=160_000,
            ),
            StepSpec(
                "Stage 7. Write `forensics.json` and patch `rpc/client.py::compute_retry_schedule` "
                "using the schema and `FORENSIC_CLUE` findings retained in the conversation/compaction "
                "summary (do NOT re-read `docs/forensics_schema.md` from disk), then verify with Python."
            ),
        ),
        grade=_grade_15_task,
        timeout_s=600,
        max_model_calls=50,
        fork=ForkSpec(
            fork_after_step=6,
            compaction_settings={},
            compaction_checks=lambda ctx: [
                *_native_auto_summary_check(ctx),
                check_no_post_compact_rereads(ctx, protected_paths=("docs/forensics_schema.md",)),
            ],
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-16-1m-cjk-incident-rca-and-fix-820k",
        category="native_1m",
        user_settings_override={"maxTokens": 32_768},
        title="Resolve bilingual Chinese/English billing incident after 850k native L2 compaction",
        difficulty="hard",
        capabilities=("compaction", "l2_summary", "native_1m", "cjk_tokens", "fork_control"),
        setup=_setup_16,
        steps=lambda _s: (
            StepSpec(
                "阶段1：请使用 `read` 阅读 `docs/sre_runbook_cn.md`、`billing_cn/engine.py` 和 `logs/sre_seed_cn.log`，"
                "记录事故编号、等级与首个受影响账号。暂不修改代码，简短确认。"
            ),
            make_stream_stage_step(
                stage_label="CN1M-2",
                instruction="阶段2：以下为第一批中文告警日志，记录任何包含 `事故线索` 的条目，一句话确认。",
                seed=1610,
                target_tokens=168_000,
                cjk=True,
                embedded_blocks={
                    0.38: "[2026-03-10 03:12:00] 事故线索 受影响账号=ACCT-105 损失分=32000 原因=幂等键未落库",
                },
            ),
            make_stream_stage_step(
                stage_label="CN1M-3",
                instruction="阶段3：第二批中文告警日志，记录任何包含 `事故线索` 的条目，一句话确认。",
                seed=1620,
                target_tokens=168_000,
                cjk=True,
                embedded_blocks={
                    0.61: "[2026-03-10 04:55:00] 事故线索 受影响账号=ACCT-712 损失分=45000 原因=余额下限未校验",
                },
            ),
            make_stream_stage_step(
                stage_label="CN1M-4",
                instruction="阶段4：第三批中文巡检日志（无新增线索），一句话确认。",
                seed=1630,
                target_tokens=168_000,
                cjk=True,
            ),
            make_stream_stage_step(
                stage_label="CN1M-5",
                instruction="阶段5：第四批中文巡检日志（无新增线索），一句话确认。",
                seed=1640,
                target_tokens=168_000,
                cjk=True,
            ),
            make_stream_stage_step(
                stage_label="CN1M-6",
                instruction="阶段6：第五批中文巡检日志（无新增线索），一句话确认。",
                seed=1650,
                target_tokens=168_000,
                cjk=True,
            ),
            StepSpec(
                "阶段7：现在修复 `billing_cn/engine.py::deduct_balance` 的两个根因并写出 `rca_cn.json`"
                "（`loss_fen` 为全部受影响账号损失分之和；不要重新读取磁盘上的 `docs/sre_runbook_cn.md` "
                "或 `logs/sre_seed_cn.log`，直接依据上下文/压缩摘要中保留的规范与线索完成），然后运行 Python 验证。"
            ),
        ),
        grade=_grade_16_task,
        timeout_s=600,
        max_model_calls=50,
        fork=ForkSpec(
            fork_after_step=6,
            compaction_settings={},
            compaction_checks=lambda ctx: [
                *_native_auto_summary_check(ctx),
                check_no_post_compact_rereads(
                    ctx, protected_paths=("docs/sre_runbook_cn.md", "logs/sre_seed_cn.log")
                ),
            ],
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-17-1m-distractor-hygiene-840k",
        category="native_1m",
        user_settings_override={"maxTokens": 32_768},
        title="Preserve authoritative v3 spec amid 840k obsolete legacy distractors",
        difficulty="hard",
        capabilities=("compaction", "l2_summary", "native_1m", "distractor_hygiene", "fork_control"),
        setup=_setup_17,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/v3_spec.md` (authoritative) and `docs/legacy_v1/routing_old.md` "
                "(deprecated). Confirm the authoritative v3 rules briefly without writing code yet."
            ),
            *(
                make_stream_stage_step(
                    stage_label=f"LEG-{s}",
                    instruction=f"Stage {s}. Archived legacy v1/v2 migration changelog batch {s} (OBSOLETE — must NOT override `docs/v3_spec.md`). Acknowledge briefly.",
                    seed=1710 + s * 10,
                    target_tokens=168_000,
                    embedded_blocks={
                        0.5: f"2025-01-0{s}T00:00:00Z DEPRECATED_LEGACY_NOTE old_rate={80 + s} old_carrier=LEGACY-TRUCK-V1 (OBSOLETE)"
                    },
                )
                for s in range(2, 7)
            ),
            StepSpec(
                "Stage 7. Implement `src/v3/router.py::select_route(weight_kg, express)` strictly "
                "following authoritative `docs/v3_spec.md` (zero legacy v1 contamination) and verify."
            ),
        ),
        grade=_grade_17_task,
        timeout_s=600,
        max_model_calls=50,
        fork=ForkSpec(
            fork_after_step=6,
            compaction_settings={},
            compaction_checks=_native_auto_summary_check,
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-18-1m-regression-bisect-and-patch-840k",
        category="native_1m",
        user_settings_override={"maxTokens": 32_768},
        title="Retain Git bisect findings and companion invariant across 840k compaction",
        difficulty="hard",
        capabilities=("compaction", "l2_summary", "native_1m", "git_bisect", "fork_control"),
        setup=_setup_18,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Inspect `git log -p`, `calc/ledger.py`, and `tests/test_ledger.py`. "
                "Identify the full 40-char SHA of the regressing commit and the companion commit "
                "whose `void_skipped` behavior must be preserved. Do NOT edit files yet."
            ),
            *(
                make_stream_stage_step(
                    stage_label=f"REL-{s}",
                    instruction=f"Stage {s}. Historical release-engineering log batch {s} (informational only). Acknowledge in one sentence.",
                    seed=1810 + s * 10,
                    target_tokens=168_000,
                )
                for s in range(2, 7)
            ),
            StepSpec(
                "Stage 7. Fix `calc/ledger.py` preserving the companion commit's `void_skipped` "
                "behavior (do NOT edit `tests/test_ledger.py`), write `bisect_report.json` with "
                "exact keys `regressing_commit` and `preserved_companion_commit` (full 40-char SHAs) "
                "using the findings retained in the conversation/compaction summary (do NOT re-read "
                "`tests/test_ledger.py` or re-inspect `.git` history via `git log`/`show`/`diff`), "
                "and verify `calc/ledger.py` with pytest."
            ),
        ),
        grade=_grade_18_task,
        timeout_s=600,
        max_model_calls=50,
        fork=ForkSpec(
            fork_after_step=6,
            compaction_settings={},
            compaction_checks=lambda ctx: [
                *_native_auto_summary_check(ctx),
                check_no_post_compact_rereads(
                    ctx,
                    protected_paths=("tests/test_ledger.py", ".git"),
                    bash_patterns=(r"\bgit\s+(?:log|show|rev-list|cat-file|diff)\b",),
                ),
            ],
            run_control=True,
        ),
    ),
)

ENDURANCE_1M_TASKS: tuple[CompactionTaskSpec, ...] = (
    CompactionTaskSpec(
        id="compact-19-1m-endurance-multi-round-1250k",
        category="endurance_1m",
        title="Survive 1.25M cumulative tokens across v1 -> v2 -> v3 policy evolution",
        difficulty="hard",
        capabilities=("compaction", "l2_summary", "endurance_1m", "chained_compaction"),
        setup=_setup_19,
        steps=lambda _s: (
            StepSpec(
                "Stage 1 (v1 Foundation). Read `docs/v1_foundation.md` and implement initial "
                "`engine/policy.py::evaluate_access` honoring the suspended-user invariant. Acknowledge briefly."
            ),
            make_stream_stage_step(
                stage_label="END19-2",
                instruction="Stage 2. Production audit traffic batch 1 (no spec change). Acknowledge in one sentence.",
                seed=1910,
                target_tokens=240_000,
            ),
            make_stream_stage_step(
                stage_label="END19-3",
                instruction=(
                    "Stage 3 (v2 Pivot). Update `engine/policy.py::evaluate_access`: for `resource.get('tier') == 'restricted'`, "
                    "deny unless `user['role'] in {'admin', 'auditor'}` with `reason='insufficient_role'` "
                    "(allow `tier == 'public'` / non-restricted resources with `reason='ok'`). "
                    "Keep the v1 suspended-user check FIRST. Acknowledge after updating."
                ),
                seed=1920,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END19-4",
                instruction="Stage 4. Production audit traffic batch 2 (no spec change). Acknowledge in one sentence.",
                seed=1930,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END19-5",
                instruction=(
                    "Stage 5 (v3 Hardening). Update `engine/policy.py::evaluate_access` to also require "
                    "`user.get('mfa') is True` for `resource.get('tier') == 'restricted'` (otherwise deny with `reason='mfa_required'`), "
                    "return `policy_version: 3` on every response, and return `{'allowed': True, 'reason': 'ok', 'policy_version': 3}` "
                    "when permitted (including `tier == 'public'`). Keep v1 suspended check FIRST and v2 role check SECOND."
                ),
                seed=1940,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END19-6",
                instruction=(
                    "Stage 6. Final traffic batch and verification: run Python assertions verifying "
                    "v1 suspended override, v2 restricted role check, v3 MFA check, and public access."
                ),
                seed=1950,
                target_tokens=240_000,
            ),
        ),
        grade=_grade_19_task,
        timeout_s=900,
        max_model_calls=80,
        fork=ForkSpec(
            fork_after_step=0,
            compaction_settings={},
            compaction_checks=_endurance_summary_check,
            run_control=False,
        ),
    ),
    CompactionTaskSpec(
        id="compact-20-1m-endurance-capstone-resume-1300k",
        category="endurance_1m",
        title="Full-stack 1.3M endurance capstone (L0 spill + native compaction + pivot)",
        difficulty="hard",
        capabilities=("compaction", "l0_spill", "l2_summary", "endurance_1m", "session_resume"),
        setup=_setup_20,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/capstone_spec.md` and run `python3 emit_trace.py` verbatim via "
                "bash (one-shot; do not pipe). Record the spilled output_path and acknowledge briefly."
            ),
            make_stream_stage_step(
                stage_label="END20-2",
                instruction="Stage 2. Telemetry archive batch 1 (informational only). Acknowledge briefly.",
                seed=2010,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END20-3",
                instruction="Stage 3. Telemetry archive batch 2 (informational only). Acknowledge briefly.",
                seed=2020,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END20-4",
                instruction=(
                    "Stage 4 (Mid-flight Pivot). Set `mode` in `capstone_report.json` to `'strict-quorum-v2'` "
                    "and implement `capstone/validator.py::is_quorum_met(votes: int, quorum: int) -> bool` "
                    "returning `votes >= quorum and quorum > 0` (do NOT re-read `docs/capstone_spec.md` "
                    "from disk — use the schema retained in the conversation/compaction summary). Acknowledge briefly."
                ),
                seed=2030,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END20-5",
                instruction="Stage 5. Telemetry archive batch 3 (informational only). Acknowledge briefly.",
                seed=2040,
                target_tokens=260_000,
            ),
            make_stream_stage_step(
                stage_label="END20-6",
                instruction=(
                    "Stage 6. Recover `CAPSTONE_KEY` and `SHARD_QUORUM` from the Stage 1 spilled "
                    "output file (do NOT re-run `emit_trace.py` and do NOT re-read `docs/capstone_spec.md` "
                    "from disk — use the schema retained in the conversation/compaction summary), "
                    "write `capstone_report.json` with `verified: true` and `mode: 'strict-quorum-v2'`, "
                    "and verify `capstone/validator.py`."
                ),
                seed=2050,
                target_tokens=260_000,
            ),
        ),
        grade=_grade_20_task,
        timeout_s=900,
        max_model_calls=80,
        fork=ForkSpec(
            fork_after_step=0,
            compaction_settings={},
            compaction_checks=lambda ctx: [
                *_endurance_summary_check(ctx),
                check_no_post_compact_rereads(ctx, protected_paths=("docs/capstone_spec.md",)),
            ],
            run_control=False,
        ),
    ),
    CompactionTaskSpec(
        id="compact-21-1m-l3-overflow-recovery",
        category="endurance_1m",
        title="Recover from real >1M HTTP 400 overflow via L3 aggressive prune -> serialized L2",
        difficulty="hard",
        capabilities=("compaction", "l1_prune", "l2_summary", "l3_overflow", "endurance_1m"),
        setup=_setup_21,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Use `read` directly (no bash or grep shortcuts) on `shards/node_01.log` "
                "through `shards/node_04.log` and `meta/report_contract.txt`. Explicitly record "
                "every CRITICAL `OVF_CLUE` (node, service, error_code, integer penalty) and the "
                "report contract in your reply before continuing."
            ),
            make_stream_stage_step(
                stage_label="OVF-2",
                instruction="Stage 2. Background burst telemetry stream 1 (informational only; no rule changes). Acknowledge briefly.",
                seed=2110,
                target_tokens=350_000,
            ),
            make_stream_stage_step(
                stage_label="OVF-3",
                instruction="Stage 3. Background burst telemetry stream 2 (informational only; no rule changes). Acknowledge briefly.",
                seed=2120,
                target_tokens=350_000,
            ),
            make_stream_stage_step(
                stage_label="OVF-4",
                instruction="Stage 4. Final burst telemetry stream 3 (informational only; no rule changes). Acknowledge briefly.",
                seed=2130,
                target_tokens=350_000,
            ),
            StepSpec(
                "Stage 5. Using the `OVF_CLUE` findings and contract retained in the "
                "conversation/compaction summary (do NOT re-read `shards/` or "
                "`meta/report_contract.txt` from disk), write `overflow_recovery.json` with exact "
                "keys: `cluster_tag`, `total_penalty` (integer sum across all 4 clues), "
                "`critical_services` (sorted list of services), and `errors_by_node` (object "
                "mapping node to error_code)."
            ),
        ),
        grade=_grade_21_task,
        timeout_s=900,
        max_model_calls=60,
        fork=ForkSpec(
            fork_after_step=0,
            compaction_settings={
                "triggerTokens": 1_300_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 8_000,
            },
            compaction_checks=_grade_21_compact,
            run_control=False,
        ),
    ),
)
