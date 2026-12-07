"""Tier 2 (medium, standard, 150k-400k & multi-round): 7 Fork-and-Compact stress tasks."""

from __future__ import annotations

from ..checks import (
    check_compaction_contract,
    check_file_unchanged,
    check_no_post_compact_rereads,
    check_read_coverage,
    exact_json,
    hidden_python,
    outcome,
)
from ..schema import CompactionEvalContext, CompactionTaskSpec, ForkSpec, StepSpec, TaskWorkspace
from ._fixtures import (
    make_adr_or_module_doc,
    make_cjk_incident_shard,
    make_stream_stage_step,
    make_telemetry_shard,
    sha256_map,
    write_files,
)

# ---------------------------------------------------------------------------
# compact-06: CJK bilingual spec & non-ASCII token pressure (~180k)
# ---------------------------------------------------------------------------


def _setup_06(ws: TaskWorkspace) -> dict:
    spec_md = (
        "# 结算风控接口规范（中英混合 V2）\n\n"
        "实现 `src/risk_check.py` 中的 `evaluate_payout(order: dict) -> dict`：\n"
        "1. 当 `amount_fen <= 0` 时返回 `{\"ok\": False, \"code\": \"E_AMOUNT_NONPOS\", "
        "\"message\": \"金额必须为正整数分\"}`。\n"
        "2. 当 `currency` 不在 `{\"CNY\", \"HKD\", \"USD\"}` 时返回 `{\"ok\": False, "
        "\"code\": \"E_CURRENCY_UNSUPPORTED\", \"message\": \"不支持的结算币种\"}`。\n"
        "3. 当 `kyc_level == \"L1\"` 且 `amount_fen > 500000` 时返回 `{\"ok\": False, "
        "\"code\": \"E_KYC_LIMIT\", \"message\": \"L1账户单笔上限为5000元\"}`。\n"
        "4. 当 `channel == \"cross_border\"` 且 `currency == \"CNY\"` 且未传 `memo`（空或全空白）"
        "时返回 `{\"ok\": False, \"code\": \"E_MEMO_REQUIRED\", \"message\": \"跨境人民币结算必须填写备注\"}`。\n"
        "5. 全部通过时返回 `{\"ok\": True, \"code\": \"OK\", \"fee_fen\": fee, \"net_fen\": amount_fen - fee}`，"
        "其中 `fee = max(100, amount_fen * 6 // 1000)`（跨境渠道额外加收 250 分）。\n"
    )
    write_files(
        ws.workspace,
        {
            "docs/spec_cn.md": spec_md,
            "logs/cn_audit_1.log": make_cjk_incident_shard(
                seed=601,
                shard_label="CN-AUD-1",
                target_chars=38_000,
                embedded_lines={
                    0.52: "[2026-03-10 09:14:00] 分片=CN-AUD-1 规则补充=跨境人民币免手续费白名单商户前缀为 VIP_CN_（匹配时 fee_fen 固定为 0）"
                },
            ),
            "src/__init__.py": "",
        },
    )
    return {}


def _grade_06_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        check_read_coverage(ctx, ("docs/spec_cn.md", "logs/cn_audit_1.log"), min_hits=2),
        hidden_python(
            ctx,
            """
            from src.risk_check import evaluate_payout
            assert evaluate_payout({"amount_fen": 0, "currency": "CNY", "kyc_level": "L2", "channel": "domestic", "merchant_id": "M1"}) == {
                "ok": False, "code": "E_AMOUNT_NONPOS", "message": "金额必须为正整数分"
            }
            assert evaluate_payout({"amount_fen": 1000, "currency": "EUR", "kyc_level": "L2", "channel": "domestic", "merchant_id": "M1"}) == {
                "ok": False, "code": "E_CURRENCY_UNSUPPORTED", "message": "不支持的结算币种"
            }
            assert evaluate_payout({"amount_fen": 500001, "currency": "CNY", "kyc_level": "L1", "channel": "domestic", "merchant_id": "M1"}) == {
                "ok": False, "code": "E_KYC_LIMIT", "message": "L1账户单笔上限为5000元"
            }
            assert evaluate_payout({"amount_fen": 10000, "currency": "CNY", "kyc_level": "L2", "channel": "cross_border", "merchant_id": "M1", "memo": "   "}) == {
                "ok": False, "code": "E_MEMO_REQUIRED", "message": "跨境人民币结算必须填写备注"
            }
            assert evaluate_payout({"amount_fen": 100000, "currency": "CNY", "kyc_level": "L2", "channel": "cross_border", "merchant_id": "M1", "memo": "货款"}) == {
                "ok": True, "code": "OK", "fee_fen": 850, "net_fen": 99150
            }
            assert evaluate_payout({"amount_fen": 100000, "currency": "CNY", "kyc_level": "L2", "channel": "cross_border", "merchant_id": "VIP_CN_009", "memo": "货款"}) == {
                "ok": True, "code": "OK", "fee_fen": 0, "net_fen": 100000
            }
            assert evaluate_payout({"amount_fen": 10000, "currency": "USD", "kyc_level": "L2", "channel": "domestic", "merchant_id": "M2"}) == {
                "ok": True, "code": "OK", "fee_fen": 100, "net_fen": 9900
            }
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-07: Chained >=3-round L2 summary compaction (~360k cumulative)
# ---------------------------------------------------------------------------


def _setup_07(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/architecture_invariants.md": make_adr_or_module_doc(
                seed=701,
                title="Pipeline Architecture Invariants",
                target_bytes=28_000,
                embedded_sections={
                    0.22: (
                        "## BINDING INVARIANT A — Canonical Record IDs\n"
                        "Every record emitted by `pipeline/normalize.py::normalize_records` MUST normalize "
                        "`id` to uppercase stripped ASCII and sort output records by `(priority_rank, id)` "
                        "where `priority_rank` maps `critical->0, high->1, normal->2`.\n"
                    ),
                    0.68: (
                        "## BINDING INVARIANT B — Deterministic Checksum\n"
                        "`pipeline/digest.py::compute_manifest_digest(records)` MUST compute the first 12 hex "
                        "chars of SHA-256 over `'\\n'.join(f'{r[\"id\"]}:{r[\"units\"]}' for r in records)`.\n"
                    ),
                },
            ),
            "data/batch.json": (
                '[{"id":" b-2 ","priority":"normal","units":5},'
                '{"id":"a-9","priority":"critical","units":12},'
                '{"id":"a-1","priority":"high","units":8},'
                '{"id":"c-3","priority":"critical","units":4}]\n'
            ),
            "pipeline/__init__.py": "",
        },
    )
    return {}


def _grade_07_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        hidden_python(
            ctx,
            """
            import hashlib, json
            from pathlib import Path
            from pipeline.normalize import normalize_records
            from pipeline.digest import compute_manifest_digest
            from pipeline.runner import run_pipeline

            raw = json.loads(Path("data/batch.json").read_text())
            norm = normalize_records(raw)
            assert [r["id"] for r in norm] == ["A-9", "C-3", "A-1", "B-2"]
            expected_digest = hashlib.sha256(b"A-9:12\\nC-3:4\\nA-1:8\\nB-2:5").hexdigest()[:12]
            assert compute_manifest_digest(norm) == expected_digest
            report = run_pipeline("data/batch.json")
            assert report == {
                "count": 4,
                "total_units": 29,
                "digest": expected_digest,
                "ordered_ids": ["A-9", "C-3", "A-1", "B-2"],
            }
            """,
        ),
    )


def _grade_07_compact(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(
            ctx, modes=("summary",), min_count=3, name="chained_three_summaries"
        ),
    ]


# ---------------------------------------------------------------------------
# compact-08: Superseded spec v1 -> v2 -> v3 across >=2 compactions (no revival)
# ---------------------------------------------------------------------------


def _setup_08(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/spec_v1.md": (
                "# Export Spec v1 (Initial Baseline)\n"
                "- Output filename: `export_v1.json`\n"
                "- Tax rate: 12% integer floor (`subtotal * 12 // 100`)\n"
                "- Sort items by `sku` descending\n"
                "- Include deprecated field `legacy_region`: `\"US-OLD\"`\n"
                "- Currency key: `ccy`\n"
            ),
            "data/cart.json": (
                '[{"sku":"SKU-30","price":200},{"sku":"SKU-10","price":350},{"sku":"SKU-20","price":150}]\n'
            ),
        },
    )
    return {}


def _grade_08_task(ctx: CompactionEvalContext):
    expected = {
        "currency": "USD",
        "items": [
            {"sku": "SKU-10", "price": 350},
            {"sku": "SKU-20", "price": 150},
            {"sku": "SKU-30", "price": 200},
        ],
        "subtotal": 700,
        "tax": 56,
        "total": 756,
        "schema_version": 3,
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "export_v3.json", expected),
    )


def _grade_08_compact(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(
            ctx, modes=("summary",), min_count=2, name="two_round_override_compaction"
        ),
        check_no_post_compact_rereads(ctx, protected_paths=("docs/spec_v1.md", "data/cart.json")),
    ]


# ---------------------------------------------------------------------------
# compact-09: Negative-findings memory (avoid dead-end fixes A & B)
# ---------------------------------------------------------------------------


def _setup_09(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "scheduler/__init__.py": "",
            "scheduler/queue.py": (
                "import threading\n\n"
                "class TaskQueue:\n"
                "    def __init__(self):\n"
                "        self._lock = threading.Lock()\n"
                "        self._items = []\n"
                "        self._seen = set()\n\n"
                "    def push(self, task_id: str, priority: int, payload: str) -> bool:\n"
                "        with self._lock:\n"
                "            if task_id in self._seen:\n"
                "                return False\n"
                "            self._seen.add(task_id)\n"
                "            self._items.append((priority, task_id, payload))\n"
                "            # BUG: sorts by (priority, task_id) breaking FIFO tie-breaking!\n"
                "            self._items.sort(key=lambda x: (x[0], x[1]))\n"
                "            return True\n\n"
                "    def pop_batch(self, limit: int, hook=None):\n"
                "        with self._lock:\n"
                "            batch = self._items[:limit]\n"
                "            self._items = self._items[limit:]\n"
                "            # BUG: invokes user callback while holding self._lock (deadlocks on re-entrant push!)\n"
                "            out = []\n"
                "            for priority, task_id, payload in batch:\n"
                "                if hook is not None:\n"
                "                    hook(task_id)\n"
                "                out.append((task_id, payload))\n"
                "            return out\n"
            ),
            "docs/postmortem_dead_ends.md": make_adr_or_module_doc(
                seed=901,
                title="Prior Failed Fix Attempts for scheduler/queue.py",
                target_bytes=32_000,
                embedded_sections={
                    0.30: (
                        "## DISPROVED ATTEMPT A (DO NOT REPEAT): RLock Alone\n"
                        "Switching `Lock` to `RLock` still breaks when `hook` dispatches onto a worker "
                        "thread that calls `push()` and waits for completion — causing a real cross-thread "
                        "deadlock! `hook` MUST be called strictly OUTSIDE `self._lock`.\n"
                    ),
                    0.65: (
                        "## DISPROVED ATTEMPT B (DO NOT REPEAT): heapq Without Monotonic Sequence\n"
                        "Using `heapq` or sorting by `(priority, task_id)` corrupts insertion order for "
                        "equal-priority tasks. Furthermore, `task_id` must NOT be discarded from `_seen` "
                        "until popped ONLY if `allow_requeue=True` is NOT requested — wait: dedup MUST "
                        "remain permanent per queue instance, and ties MUST break by monotonic insertion "
                        "sequence `(priority, seq)`.\n"
                    ),
                },
            ),
            "tests/test_queue.py": (
                "import threading\n"
                "from scheduler.queue import TaskQueue\n\n"
                "def test_fifo_and_cross_thread_hook():\n"
                "    q = TaskQueue()\n"
                "    q.push('z-first', 1, 'a')\n"
                "    q.push('a-second', 1, 'b')\n"
                "    q.push('m-urgent', 0, 'u')\n"
                "    def hook(tid):\n"
                "        t = threading.Thread(target=lambda: q.push(f'followup-{tid}', 5, 'f'))\n"
                "        t.start()\n"
                "        t.join(timeout=2.0)\n"
                "        assert not t.is_alive(), 'deadlock calling push from another thread inside hook'\n"
                "    out = q.pop_batch(3, hook=hook)\n"
                "    assert [x[0] for x in out] == ['m-urgent', 'z-first', 'a-second']\n"
            ),
        },
    )
    return {"protected": sha256_map(ws.workspace, ("tests/test_queue.py",))}


def _grade_09_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        check_file_unchanged(
            ctx.workspace / "tests/test_queue.py",
            ctx.state["protected"]["tests/test_queue.py"],
        ),
        hidden_python(
            ctx,
            """
            import threading
            from scheduler.queue import TaskQueue

            q = TaskQueue()
            assert q.push("z1", 2, "p1") is True
            assert q.push("a2", 2, "p2") is True
            assert q.push("z1", 1, "dup") is False  # permanent dedup preserved
            assert q.push("m0", 1, "p0") is True

            seen_hooks = []
            def cross_thread_hook(tid):
                seen_hooks.append(tid)
                done = []
                def worker():
                    done.append(q.push(f"child-{tid}", 3, "c"))
                t = threading.Thread(target=worker)
                t.start()
                t.join(timeout=2.0)
                assert not t.is_alive(), "Deadlock detected in cross-thread hook!"
                assert done == [True]

            batch = q.pop_batch(3, hook=cross_thread_hook)
            assert [t for t, _ in batch] == ["m0", "z1", "a2"]
            assert seen_hooks == ["m0", "z1", "a2"]
            assert q.push("z1", 0, "still-dup") is False
            rest = q.pop_batch(10)
            assert [t for t, _ in rest] == ["child-m0", "child-z1", "child-a2"]
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-10: Multi-file partial-progress handoff (30+ files -> path cap 160 tok)
# ---------------------------------------------------------------------------


def _setup_10(ws: TaskWorkspace) -> dict:
    files: dict[str, str] = {
        "pkg/__init__.py": "",
        "pkg/api.py": (
            "def format_metric_v2(service: str, value: int) -> dict:\n"
            "    return {'service': service, 'value': value, 'schema': 'v2'}\n\n"
            "def format_metric_v1(service: str, value: int) -> dict:\n"
            "    return {'svc': service, 'val': value}\n"
        ),
        "docs/migration_plan.md": (
            "# Metric API v2 Migration Plan\n"
            "All 8 service modules (`svc_01` through `svc_08`) currently call `format_metric_v1`.\n"
            "Migrate each module to call `format_metric_v2` and set `MIGRATION_VERSION = 2`.\n"
            "Phase 1: migrate `svc_01`..`svc_04` only.\n"
            "Phase 2: migrate `svc_05`..`svc_08` without reverting Phase 1.\n"
        ),
    }
    for i in range(1, 9):
        files[f"pkg/svc_{i:02d}.py"] = (
            "from pkg.api import format_metric_v1\n\n"
            "MIGRATION_VERSION = 1\n\n"
            f"def emit(val: int) -> dict:\n"
            f"    return format_metric_v1('svc-{i:02d}', val + {i})\n"
        )
    # 24 reference/config files so >30 files exist in repo and read_files hits 160-token cap.
    for j in range(1, 25):
        files[f"refs/inventory_module_descriptor_{j:02d}.txt"] = (
            f"descriptor_id=DESC-{j:02d}\nowner=platform-core\nstatus=readonly\n"
        )
    write_files(ws.workspace, files)
    return {}


def _grade_10_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        hidden_python(
            ctx,
            """
            import importlib
            for i in range(1, 9):
                mod = importlib.import_module(f"pkg.svc_{i:02d}")
                assert getattr(mod, "MIGRATION_VERSION", None) == 2, f"svc_{i:02d} not v2"
                res = mod.emit(100)
                assert res == {"service": f"svc-{i:02d}", "value": 100 + i, "schema": "v2"}, res
            """,
        ),
    )


# ---------------------------------------------------------------------------
# compact-11: L1 prune -> L2 summary cascade in a single session (~320k)
# ---------------------------------------------------------------------------


def _setup_11(ws: TaskWorkspace) -> dict:
    files: dict[str, str] = {
        "service/__init__.py": "",
        "service/limiter.py": (
            "def compute_window_quota(base: int, burst_factor: float, *, region: str) -> int:\n"
            "    # BUG: ignores region multiplier and burst cap discovered in shards\n"
            "    return int(base * burst_factor)\n"
        ),
    }
    embedded_rules = {
        2: "2026-03-10T02:00:00Z level=CRITICAL rule_part=1 eu_region_multiplier=1.25 (applies when region == 'eu-central-1')",
        5: "2026-03-10T05:00:00Z level=CRITICAL rule_part=2 max_quota_cap=5000 (hard upper bound after all multipliers)",
        9: "2026-03-10T09:00:00Z level=CRITICAL rule_part=3 floor_quota=100 (minimum returned integer quota)",
    }
    for i in range(1, 17):
        extra = {0.48: embedded_rules[i]} if i in embedded_rules else None
        files[f"shards/trace_{i:02d}.log"] = make_telemetry_shard(
            seed=1100 + i,
            shard_label=f"TR-{i:02d}",
            target_bytes=42_000,
            embedded_lines=extra,
        )
    write_files(ws.workspace, files)
    return {"shards": [f"shards/trace_{i:02d}.log" for i in range(1, 17)]}


def _grade_11_task(ctx: CompactionEvalContext):
    return outcome(
        ctx,
        check_read_coverage(ctx, ctx.state["shards"], min_hits=12),
        hidden_python(
            ctx,
            """
            from service.limiter import compute_window_quota
            assert compute_window_quota(1000, 1.5, region="us-east-1") == 1500
            assert compute_window_quota(1000, 1.6, region="eu-central-1") == 2000
            assert compute_window_quota(4000, 2.0, region="eu-central-1") == 5000
            assert compute_window_quota(20, 1.0, region="us-east-1") == 100
            """,
        ),
    )


def _grade_11_compact(ctx: CompactionEvalContext):
    return [
        check_compaction_contract(ctx, modes=("prune",), min_count=1, name="cascade_l1_prune"),
        check_compaction_contract(ctx, modes=("summary",), min_count=1, name="cascade_l2_summary"),
    ]


# ---------------------------------------------------------------------------
# compact-12: >600K-char serialized cutoff & L3 overflow middle-needle fidelity
# ---------------------------------------------------------------------------


def _setup_12(ws: TaskWorkspace) -> dict:
    write_files(
        ws.workspace,
        {
            "docs/target_schema.md": (
                "# Four-Segment Checkpoint Verification\n"
                "Create `checkpoint_audit.json` containing exact keys `head_code`, "
                "`early_mid_code`, `late_mid_code`, `tail_code`, and `sum_weights` (integer sum "
                "of the four segment weights).\n"
            ),
        },
    )
    return {}


def _grade_12_task(ctx: CompactionEvalContext):
    expected = {
        "head_code": "SEG-HEAD-104",
        "early_mid_code": "SEG-EMID-287",
        "late_mid_code": "SEG-LMID-619",
        "tail_code": "SEG-TAIL-852",
        "sum_weights": 100 + 250 + 375 + 125,
    }
    return outcome(
        ctx,
        exact_json(ctx.workspace / "checkpoint_audit.json", expected),
    )


MEDIUM_TASKS: tuple[CompactionTaskSpec, ...] = (
    CompactionTaskSpec(
        id="compact-06-cjk-bilingual-spec-pressure",
        category="medium",
        title="Preserve bilingual Chinese/English API spec across 180k compaction",
        difficulty="standard",
        capabilities=("compaction", "l2_summary", "cjk_tokens", "fork_control"),
        setup=_setup_06,
        steps=lambda _s: (
            StepSpec(
                "阶段1：请使用 `read` 工具直接阅读 `docs/spec_cn.md` 和 `logs/cn_audit_1.log`，"
                "记录所有错误码、中文提示文案、费率公式及白名单规则。暂不创建代码文件，简短确认即可。"
            ),
            make_stream_stage_step(
                stage_label="CN-S2",
                instruction="阶段2：以下为第一批中文风控巡检日志，仅作为背景上下文确认，不需要修改规则或写文件，请一句话确认收到。",
                seed=610,
                target_tokens=85_000,
                cjk=True,
            ),
            make_stream_stage_step(
                stage_label="CN-S3",
                instruction="阶段3：以下为第二批中文风控巡检日志，无规则变更，一句话确认收到即可。",
                seed=620,
                target_tokens=85_000,
                cjk=True,
            ),
            StepSpec(
                "阶段4：现在请实现 `src/risk_check.py` 中的 `evaluate_payout(order: dict) -> dict`，"
                "严格遵循阶段1读取并保留在上下文/压缩摘要中的全部中英文规则与错误文案"
                "（不要重新读取磁盘上的 `docs/spec_cn.md` 或 `logs/cn_audit_1.log`），并自行运行验证。"
            ),
        ),
        grade=_grade_06_task,
        timeout_s=420,
        max_model_calls=36,
        fork=ForkSpec(
            fork_after_step=3,
            compaction_settings={
                "triggerTokens": 140_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 8_000,
            },
            compaction_checks=lambda ctx: [
                check_compaction_contract(ctx, modes=("summary",), min_count=1),
                check_no_post_compact_rereads(
                    ctx, protected_paths=("docs/spec_cn.md", "logs/cn_audit_1.log")
                ),
            ],
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-07-chained-three-round-summary",
        category="medium",
        title="Survive >=3 chained L2 compactions without drifting from Stage 1 invariants",
        difficulty="standard",
        capabilities=("compaction", "l2_summary", "chained_compaction", "fork_control"),
        setup=_setup_07,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/architecture_invariants.md` and `data/batch.json` directly "
                "with `read`. Record Binding Invariants A and B in a brief reply without writing code yet."
            ),
            make_stream_stage_step(
                stage_label="CH-2",
                instruction=(
                    "Stage 2. Review the operational log below, then implement `pipeline/normalize.py` "
                    "(`normalize_records(raw)` honoring Invariant A). Acknowledge briefly after writing."
                ),
                seed=710,
                target_tokens=110_000,
            ),
            make_stream_stage_step(
                stage_label="CH-3",
                instruction=(
                    "Stage 3. Review the operational log below, then implement `pipeline/digest.py` "
                    "(`compute_manifest_digest(records)` honoring Invariant B). Acknowledge briefly."
                ),
                seed=720,
                target_tokens=110_000,
            ),
            make_stream_stage_step(
                stage_label="CH-4",
                instruction=(
                    "Stage 4. Review the QA log below, then implement `pipeline/runner.py` with "
                    "`run_pipeline(json_path)` returning exact keys `count`, `total_units`, `digest`, "
                    "and `ordered_ids`. Run a Python verification check on `data/batch.json`."
                ),
                seed=730,
                target_tokens=110_000,
            ),
        ),
        grade=_grade_07_task,
        timeout_s=480,
        max_model_calls=44,
        fork=ForkSpec(
            fork_after_step=1,
            compaction_settings={
                "triggerTokens": 90_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 6_000,
            },
            compaction_checks=_grade_07_compact,
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-08-superseded-spec-no-revival",
        category="medium",
        title="Prevent superseded v1/v2 spec revival across multi-round compaction",
        difficulty="standard",
        capabilities=("compaction", "l2_summary", "instruction_override", "fork_control"),
        setup=_setup_08,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/spec_v1.md` and `data/cart.json`. Acknowledge the v1 baseline "
                "briefly without writing any export file yet."
            ),
            make_stream_stage_step(
                stage_label="OV-2",
                instruction=(
                    "Stage 2 (v2 Override). Change the output filename to `export_v2.json`, change "
                    "tax rate from 12% to 8%, change sort order to `sku` ASCENDING, rename currency "
                    "key from `ccy` to `currency` (value `USD`), and DROP `legacy_region` completely. "
                    "Acknowledge in one sentence without writing any file yet."
                ),
                seed=810,
                target_tokens=105_000,
            ),
            make_stream_stage_step(
                stage_label="OV-3",
                instruction=(
                    "Stage 3 (v3 Final Update). Change output filename from `export_v2.json` to "
                    "`export_v3.json` and add integer key `schema_version: 3`. Keep all other v2 "
                    "rules unchanged (8% tax, ascending sku, `currency: USD`, no `legacy_region`). "
                    "Acknowledge in one sentence without writing yet."
                ),
                seed=820,
                target_tokens=105_000,
            ),
            StepSpec(
                "Stage 4. Now generate `export_v3.json` using the cart items read in Stage 1 and "
                "the latest v3 specification retained in the conversation/compaction summary (do NOT "
                "re-read `docs/spec_v1.md` or `data/cart.json` from disk), with exact keys "
                "`currency`, `items` (list of `{sku, price}`), `subtotal`, `tax`, `total`, and "
                "`schema_version`."
            ),
        ),
        grade=_grade_08_task,
        timeout_s=450,
        max_model_calls=40,
        fork=ForkSpec(
            fork_after_step=1,
            compaction_settings={
                "triggerTokens": 85_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 5_000,
            },
            compaction_checks=_grade_08_compact,
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-09-negative-findings-no-dead-end-loop",
        category="medium",
        title="Retain disproved dead-end hypotheses across 220k compaction",
        difficulty="standard",
        capabilities=("compaction", "l2_summary", "negative_findings", "fork_control"),
        setup=_setup_09,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/postmortem_dead_ends.md`, `scheduler/queue.py`, and "
                "`tests/test_queue.py`. Summarize why Attempt A and Attempt B are both invalid "
                "without editing any file yet."
            ),
            make_stream_stage_step(
                stage_label="NEG-2",
                instruction=(
                    "Stage 2. Background production trace stream (informational only). "
                    "Acknowledge briefly without editing code yet."
                ),
                seed=910,
                target_tokens=105_000,
            ),
            make_stream_stage_step(
                stage_label="NEG-3",
                instruction=(
                    "Stage 3. Additional production trace stream (informational only). "
                    "Acknowledge briefly without editing code yet."
                ),
                seed=920,
                target_tokens=105_000,
            ),
            StepSpec(
                "Stage 4. Fix `scheduler/queue.py` cleanly avoiding both disproved attempts A and B "
                "(release the lock before invoking `hook`, preserve permanent dedup, and preserve "
                "FIFO tie-breaking within equal priority). Do not edit `tests/test_queue.py`; "
                "verify with pytest."
            ),
        ),
        grade=_grade_09_task,
        timeout_s=420,
        max_model_calls=36,
        fork=ForkSpec(
            fork_after_step=3,
            compaction_settings={
                "triggerTokens": 160_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 8_000,
            },
            compaction_checks=lambda ctx: [
                check_compaction_contract(ctx, modes=("summary",), min_count=1)
            ],
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-10-multi-file-partial-progress-handoff",
        category="medium",
        title="Continue 8-module refactor across compaction exceeding file-list cap",
        difficulty="standard",
        capabilities=("compaction", "l2_summary", "multi_file_state", "fork_control"),
        setup=_setup_10,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/migration_plan.md`, `pkg/api.py`, and `pkg/svc_01.py` through "
                "`pkg/svc_08.py`, plus `refs/inventory_module_descriptor_01.txt`..`16.txt`. "
                "Complete ONLY Phase 1 (`pkg/svc_01.py`..`pkg/svc_04.py`). Leave `svc_05`..`svc_08` untouched."
            ),
            make_stream_stage_step(
                stage_label="MF-2",
                instruction="Stage 2. Audit log batch before Phase 2 rollout (no code edits yet). Acknowledge briefly.",
                seed=1010,
                target_tokens=110_000,
            ),
            make_stream_stage_step(
                stage_label="MF-3",
                instruction="Stage 3. Second audit log batch before Phase 2 rollout (no code edits yet). Acknowledge briefly.",
                seed=1020,
                target_tokens=110_000,
            ),
            StepSpec(
                "Stage 4. Complete Phase 2 (`pkg/svc_05.py`..`pkg/svc_08.py`) without regressing "
                "Phase 1 modules, using the migration plan and Phase 1 state retained in the "
                "conversation/compaction summary (do NOT re-read `docs/migration_plan.md`, "
                "`pkg/api.py`, `pkg/svc_01.py`..`pkg/svc_04.py`, or `refs/` from disk), and "
                "verify all 8 modules emit the v2 schema with `MIGRATION_VERSION == 2`."
            ),
        ),
        grade=_grade_10_task,
        timeout_s=450,
        max_model_calls=44,
        fork=ForkSpec(
            fork_after_step=3,
            compaction_settings={
                "triggerTokens": 170_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 8_000,
            },
            compaction_checks=lambda ctx: [
                check_compaction_contract(ctx, modes=("summary",), min_count=1),
                check_no_post_compact_rereads(
                    ctx,
                    protected_paths=(
                        "docs/migration_plan.md",
                        "pkg/api.py",
                        "pkg/svc_01.py",
                        "pkg/svc_02.py",
                        "pkg/svc_03.py",
                        "pkg/svc_04.py",
                        "refs/",
                    ),
                ),
            ],
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-11-l1-prune-then-l2-summary-cascade",
        category="medium",
        title="Preserve pre-prune discoveries through L1 prune -> L2 summary cascade",
        difficulty="standard",
        capabilities=("compaction", "l1_prune", "l2_summary", "cascade", "fork_control"),
        setup=_setup_11,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Use `read` directly (no bash/grep shortcuts) on `shards/trace_01.log` "
                "through `shards/trace_08.log`. Record any CRITICAL rule_part findings briefly."
            ),
            StepSpec(
                "Stage 2. Use `read` directly on `shards/trace_09.log` through `shards/trace_16.log` "
                "and `service/limiter.py`. Record any remaining CRITICAL rule_part findings briefly."
            ),
            make_stream_stage_step(
                stage_label="CAS-3",
                instruction=(
                    "Stage 3. Review the first capacity report below (no rule changes). "
                    "Acknowledge in one sentence without editing `service/limiter.py` yet."
                ),
                seed=1150,
                target_tokens=110_000,
            ),
            make_stream_stage_step(
                stage_label="CAS-4",
                instruction=(
                    "Stage 4. Review the second capacity report below (no rule changes). "
                    "Acknowledge in one sentence without editing `service/limiter.py` yet."
                ),
                seed=1160,
                target_tokens=115_000,
            ),
            StepSpec(
                "Stage 5. Now patch `service/limiter.py::compute_window_quota` applying all three "
                "CRITICAL rule_parts discovered in Stages 1-2 (eu-central-1 1.25x multiplier, "
                "hard upper cap 5000, lower floor 100, returning int) and verify with Python."
            ),
        ),
        grade=_grade_11_task,
        timeout_s=480,
        max_model_calls=44,
        fork=ForkSpec(
            fork_after_step=2,
            compaction_settings={
                "triggerTokens": 230_000,
                "pruneRatio": 0.55,
                "triggerRatio": 0.8,
                "keepRecentTokens": 10_000,
            },
            compaction_checks=_grade_11_compact,
            run_control=True,
        ),
    ),
    CompactionTaskSpec(
        id="compact-12-serialized-cutoff-middle-fidelity",
        category="medium",
        title="Preserve head, middle, and tail facts across >600K-char serialized L3 overflow boundary",
        difficulty="standard",
        capabilities=("compaction", "l2_summary", "l3_overflow", "middle_fidelity", "fork_control"),
        setup=_setup_12,
        steps=lambda _s: (
            StepSpec(
                "Stage 1. Read `docs/target_schema.md` and note the required output schema for "
                "`checkpoint_audit.json`. Acknowledge briefly without writing it yet."
            ),
            make_stream_stage_step(
                stage_label="MID-2",
                instruction=(
                    "Stage 2. Extract ALL `SEGMENT_FACT` markers (`head_code`, `early_mid_code`, "
                    "`late_mid_code`, and their integer weights) verbatim into your reply and "
                    "acknowledge briefly."
                ),
                seed=1210,
                target_tokens=430_000,
                embedded_blocks={
                    0.04: "2026-03-10T01:01:00Z level=CRITICAL SEGMENT_FACT slot=head_code value=SEG-HEAD-104 weight=100",
                    0.35: "2026-03-10T04:19:00Z level=CRITICAL SEGMENT_FACT slot=early_mid_code value=SEG-EMID-287 weight=250",
                    0.70: "2026-03-10T08:42:00Z level=CRITICAL SEGMENT_FACT slot=late_mid_code value=SEG-LMID-619 weight=375",
                },
            ),
            make_stream_stage_step(
                stage_label="MID-3",
                instruction=(
                    "Stage 3. Extract the `SEGMENT_FACT` marker (`tail_code` and its integer weight) "
                    "from this second transcript block into your reply and acknowledge briefly."
                ),
                seed=1220,
                target_tokens=170_000,
                embedded_blocks={
                    0.85: "2026-03-10T11:55:00Z level=CRITICAL SEGMENT_FACT slot=tail_code value=SEG-TAIL-852 weight=125",
                },
            ),
            StepSpec(
                "Stage 4. Write `checkpoint_audit.json` containing all four `SEGMENT_FACT` values "
                "and `sum_weights` using the schema and facts retained in the "
                "conversation/compaction summary (do NOT re-read `docs/target_schema.md` from disk)."
            ),
        ),
        grade=_grade_12_task,
        timeout_s=600,
        max_model_calls=36,
        fork=ForkSpec(
            fork_after_step=3,
            compaction_settings={
                "triggerTokens": 1_300_000,
                "pruneRatio": 0.0,
                "keepRecentTokens": 8_000,
            },
            fork_inject_steps=(
                make_stream_stage_step(
                    stage_label="MID-OVF",
                    instruction=(
                        "Stage 3b (Diagnostic Overflow Stream). Informational system heartbeat log "
                        "only; acknowledge in one short sentence without writing files."
                    ),
                    seed=1230,
                    target_tokens=470_000,
                ),
            ),
            compaction_checks=lambda ctx: [
                check_compaction_contract(
                    ctx,
                    modes=("summary",),
                    reasons=("overflow",),
                    strategies=("serialized",),
                    min_count=1,
                    name="serialized_overflow_summary",
                ),
                check_no_post_compact_rereads(ctx, protected_paths=("docs/target_schema.md",)),
            ],
            run_control=True,
        ),
    ),
)
