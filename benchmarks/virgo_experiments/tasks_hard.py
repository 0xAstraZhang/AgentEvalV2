"""Experiment 3: 10 hard engineering stress tasks for the Virgo + AgentEval iterative flywheel."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks.virgo_50.checks import (
    check_file_bytes_exact,
    check_file_exact,
    check_file_unchanged,
    check_subprocess_passes,
    check_tool_not_used,
    check_tool_used,
    span_tool_args,
)
from benchmarks.virgo_50.schema import CheckResult, EvalContext, StepSpec, TaskSpec, TaskWorkspace
from benchmarks.virgo_50.tasks._support import (
    commit_snapshot,
    exact_json,
    hidden_python,
    init_repo,
    outcome,
    seed,
    write_files,
)

# ---------------------------------------------------------------------------
# hard-01: Coupled 6-file pricing & tax contract refactor
# ---------------------------------------------------------------------------

_HARD01_FILES: dict[str, str] = {
    "commerce/__init__.py": (
        "from .money import Money\n"
        "from .checkout import price_order\n"
        "__all__ = ['Money', 'price_order']\n"
    ),
    "commerce/money.py": """from decimal import Decimal, ROUND_HALF_UP


class Money:
    def __init__(self, amount_cents: int, currency: str = "USD"):
        if type(amount_cents) is not int:
            raise TypeError("amount_cents must be int")
        self.cents = amount_cents
        self.currency = currency

    @classmethod
    def from_dollars(cls, value: str | Decimal | int, currency: str = "USD") -> "Money":
        d = Decimal(str(value))
        cents = int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return cls(cents, currency)

    def __add__(self, other: "Money") -> "Money":
        if self.currency != other.currency:
            raise ValueError("currency mismatch")
        return Money(self.cents + other.cents, self.currency)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Money) and self.cents == other.cents and self.currency == other.currency

    def __repr__(self) -> str:
        return f"Money({self.cents}, {self.currency!r})"
""",
    "commerce/discounts.py": """from decimal import Decimal, ROUND_HALF_UP
from .money import Money


def apply_percent_discount(amount: Money, percent: int) -> Money:
    # BUG: applies floor division instead of ROUND_HALF_UP on the discount amount,
    # and ignores negative/over-100 validation.
    discount_cents = (amount.cents * percent) // 100
    return Money(amount.cents - discount_cents, amount.currency)
""",
    "commerce/tax.py": """from decimal import Decimal, ROUND_HALF_UP
from .money import Money

RATES_BPS = {
    "US-CA": 825,   # 8.25%
    "US-OR": 0,     # 0%
    "EU-DE": 1900,  # 19%
}


def compute_tax(subtotal: Money, region: str, *, exempt: bool = False) -> Money:
    # BUG: uses float multiplication & banker's rounding; ignores exempt flag!
    rate = RATES_BPS.get(region)
    if rate is None:
        raise ValueError(f"unknown region: {region}")
    tax_cents = round(subtotal.cents * (rate / 10000.0))
    return Money(tax_cents, subtotal.currency)
""",
    "commerce/shipping.py": """from .money import Money


def shipping_fee(pre_discount_subtotal: Money, region: str) -> Money:
    # BUG: free-shipping threshold ($50.00) must be evaluated on POST-discount taxable+exempt
    # merchandise subtotal, NOT pre-discount subtotal, and EU-DE threshold is 6000 cents (EUR/USD).
    threshold = 5000
    if pre_discount_subtotal.cents >= threshold:
        return Money(0, pre_discount_subtotal.currency)
    return Money(750 if region.startswith("US-") else 1400, pre_discount_subtotal.currency)
""",
    "commerce/checkout.py": """from .discounts import apply_percent_discount
from .money import Money
from .shipping import shipping_fee
from .tax import compute_tax


def price_order(lines: list[dict], region: str, coupon_percent: int = 0) -> dict:
    \"\"\"Price an order across lines.

    Each line dict has: sku, unit_price (str/Decimal), qty (int), tax_exempt (bool, optional).
    Contract:
    1. Apply `coupon_percent` per-line AFTER multiplying unit_price_cents * qty (using ROUND_HALF_UP
       for the discount cents, subtracted from line gross).
    2. Compute tax ONLY on non-exempt discounted lines: sum all taxable discounted lines first,
       then compute tax once with Decimal ROUND_HALF_UP (to avoid per-line tax penny drift).
    3. Compute shipping using POST-discount total merchandise subtotal (taxable + exempt):
       free if >= 5000 cents for US-* regions or >= 6000 cents for non-US regions; else 750 (US-*)
       or 1400 (non-US). Shipping itself is NOT taxed.
    4. Validate coupon_percent is int in [0, 100], qty > 0, and lines share one currency (default USD).
    \"\"\"
    currency = lines[0].get("currency", "USD") if lines else "USD"
    gross = Money(0, currency)
    discounted = Money(0, currency)
    for line in lines:
        line_gross = Money(Money.from_dollars(line["unit_price"], currency).cents * line["qty"], currency)
        gross = gross + line_gross
        discounted = discounted + apply_percent_discount(line_gross, coupon_percent)
    # BUG: taxes everything including exempt lines, and passes gross to shipping!
    tax = compute_tax(discounted, region)
    ship = shipping_fee(gross, region)
    total = discounted + tax + ship
    return {
        "currency": currency,
        "gross_cents": gross.cents,
        "subtotal_cents": discounted.cents,
        "tax_cents": tax.cents,
        "shipping_cents": ship.cents,
        "total_cents": total.cents,
    }
""",
    "commerce/reporting.py": """from .checkout import price_order


def invoice_summary(lines: list[dict], region: str, coupon_percent: int = 0) -> str:
    # Downstream caller relying on price_order + adding formatted breakdown.
    p = price_order(lines, region, coupon_percent=coupon_percent)
    return (
        f"{p['currency']} gross={p['gross_cents']} sub={p['subtotal_cents']} "
        f"tax={p['tax_cents']} ship={p['shipping_cents']} total={p['total_cents']}"
    )
""",
    "tests/test_smoke.py": """import unittest
from commerce.checkout import price_order


class SmokeTests(unittest.TestCase):
    def test_us_basic(self):
        res = price_order(
            [{"sku": "A", "unit_price": "20.00", "qty": 1}],
            region="US-OR",
            coupon_percent=0,
        )
        self.assertEqual(res["total_cents"], 2750)
""",
}


def _grade_hard01(ctx: EvalContext) -> Any:
    return outcome(
        ctx,
        check_file_unchanged(ctx.workspace / "tests/test_smoke.py", ctx.state["tests/test_smoke.py"]),
        check_subprocess_passes(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=ctx.workspace,
            name="visible_tests",
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        ),
        hidden_python(
            ctx,
            """
            from commerce.checkout import price_order
            from commerce.discounts import apply_percent_discount
            from commerce.money import Money
            from commerce.reporting import invoice_summary
            from commerce.tax import compute_tax

            # Discount half-up: 333 * 15% = 49.95 -> 50 cents discount -> 283
            assert apply_percent_discount(Money(333), 15) == Money(283)
            # Half-up exact .5: 105 * 10% = 10.5 -> 11 cents discount -> 94
            assert apply_percent_discount(Money(105), 10) == Money(94)
            # Exempt tax
            assert compute_tax(Money(10000), "US-CA", exempt=True) == Money(0)
            # Half-up tax: 1500 * 8.25% = 123.75 -> 124; 200 * 8.25% = 16.5 -> 17 (float banker's round gives 16!)
            assert compute_tax(Money(200), "US-CA") == Money(17)

            # Mixed exempt + taxable, post-discount drops below $50 free shipping!
            lines = [
                {"sku": "BOOK", "unit_price": "30.00", "qty": 1, "tax_exempt": True},
                {"sku": "LAMP", "unit_price": "25.00", "qty": 1, "tax_exempt": False},
            ]
            # Gross = 5500, 15% coupon:
            # BOOK: 3000 - 450 = 2550 (exempt)
            # LAMP: 2500 - 375 = 2125 (taxable)
            # Subtotal = 4675 (< 5000 -> US shipping 750!)
            # Tax = 2125 * 825 / 10000 = 175.3125 -> 175
            res = price_order(lines, "US-CA", coupon_percent=15)
            assert res == {
                "currency": "USD",
                "gross_cents": 5500,
                "subtotal_cents": 4675,
                "tax_cents": 175,
                "shipping_cents": 750,
                "total_cents": 5600,
            }, res

            # EU-DE threshold is 6000 post-discount
            eu_below = price_order(
                [{"sku": "X", "unit_price": "59.99", "qty": 1, "currency": "EUR"}],
                "EU-DE",
            )
            assert eu_below["shipping_cents"] == 1400, eu_below
            eu_free = price_order(
                [{"sku": "X", "unit_price": "60.00", "qty": 1, "currency": "EUR"}],
                "EU-DE",
            )
            assert eu_free["shipping_cents"] == 0 and eu_free["tax_cents"] == 1140, eu_free

            # Validation errors
            for bad_coupon in (-1, 101, True):
                try:
                    price_order([{"sku": "A", "unit_price": "10.00", "qty": 1}], "US-OR", coupon_percent=bad_coupon)
                except (ValueError, TypeError):
                    pass
                else:
                    raise AssertionError(f"bad coupon accepted: {bad_coupon}")

            try:
                price_order(
                    [
                        {"sku": "A", "unit_price": "10.00", "qty": 1, "currency": "USD"},
                        {"sku": "B", "unit_price": "10.00", "qty": 1, "currency": "EUR"},
                    ],
                    "US-OR",
                )
            except ValueError:
                pass
            else:
                raise AssertionError("mixed currencies must fail")

            assert "total=5600" in invoice_summary(lines, "US-CA", coupon_percent=15)
            """,
        ),
    )


# ---------------------------------------------------------------------------
# hard-02: Misleading stacktrace debug (upstream cache + mutable parser state)
# ---------------------------------------------------------------------------

_HARD02_FILES: dict[str, str] = {
    "pipeline/__init__.py": "",
    "pipeline/parser.py": """class RecordParser:
    def __init__(self, defaults: dict[str, str] | None = None):
        self._defaults = defaults or {"region": "us", "tier": "standard"}

    def parse(self, raw_line: str) -> dict[str, str]:
        # BUG 1: mutates self._defaults in place instead of copying!
        out = self._defaults
        for pair in raw_line.strip().split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                out[k.strip()] = v.strip()
        return out
""",
    "pipeline/cache.py": """class KeyedCache:
    def __init__(self):
        self._store: dict[str, dict] = {}

    def _make_key(self, tenant: str, record_id: str) -> str:
        # BUG 2: delimiter-free concatenation allows collisions ("ab"+"c" == "a"+"bc")
        # AND returns direct reference to mutable dict!
        return tenant + record_id

    def get(self, tenant: str, record_id: str) -> dict | None:
        return self._store.get(self._make_key(tenant, record_id))

    def put(self, tenant: str, record_id: str, value: dict) -> None:
        self._store[self._make_key(tenant, record_id)] = value
""",
    "pipeline/validator.py": """REQUIRED_KEYS = ("id", "tenant", "region", "tier", "amount")


def validate_record(rec: dict[str, str]) -> dict[str, str]:
    missing = [k for k in REQUIRED_KEYS if k not in rec]
    if missing:
        raise ValueError(f"ValidatorError: missing keys {missing}")
    if rec.get("tier") not in ("standard", "enterprise", "trial"):
        raise ValueError(f"ValidatorError: invalid tier {rec.get('tier')!r}")
    if rec.get("blocked") == "yes":
        raise PermissionError(f"ValidatorError: record {rec['id']} is blocked for tenant {rec['tenant']}")
    return rec
""",
    "pipeline/engine.py": """from .cache import KeyedCache
from .parser import RecordParser
from .validator import validate_record


class IngestionEngine:
    def __init__(self):
        self.parser = RecordParser()
        self.cache = KeyedCache()

    def ingest(self, raw_line: str) -> dict[str, str]:
        parsed = self.parser.parse(raw_line)
        tenant, rec_id = parsed["tenant"], parsed["id"]
        cached = self.cache.get(tenant, rec_id)
        if cached is not None:
            return cached
        validated = validate_record(parsed)
        self.cache.put(tenant, rec_id, validated)
        return validated
""",
    "tests/test_engine.py": """import unittest
from pipeline.engine import IngestionEngine


class EngineTests(unittest.TestCase):
    def test_blocked_record_does_not_poison_next_record(self):
        eng = IngestionEngine()
        with self.assertRaises(PermissionError):
            eng.ingest("id=1;tenant=acme;amount=100;blocked=yes")
        # Symptom fails inside validator.py with PermissionError on record 2!
        rec2 = eng.ingest("id=2;tenant=acme;amount=200")
        self.assertEqual(rec2["id"], "2")
        self.assertNotIn("blocked", rec2)

    def test_cross_tenant_cache_isolation(self):
        eng = IngestionEngine()
        r1 = eng.ingest("id=23;tenant=corp1;amount=50;tier=enterprise")
        r2 = eng.ingest("id=3;tenant=corp12;amount=99;tier=trial")
        self.assertEqual(r1["tenant"], "corp1")
        self.assertEqual(r2["tenant"], "corp12")
        self.assertEqual(r2["amount"], "99")
        self.assertEqual(r2["tier"], "trial")
""",
}


def _grade_hard02(ctx: EvalContext) -> Any:
    return outcome(
        ctx,
        check_file_unchanged(ctx.workspace / "tests/test_engine.py", ctx.state["tests/test_engine.py"]),
        check_subprocess_passes(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=ctx.workspace,
            name="visible_tests",
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        ),
        hidden_python(
            ctx,
            """
            from pipeline.engine import IngestionEngine

            eng = IngestionEngine()
            first = eng.ingest("id=10;tenant=alpha;amount=40;region=eu;extra=foo")
            second = eng.ingest("id=11;tenant=alpha;amount=60")
            assert second["region"] == "us" and "extra" not in second, second

            # Mutating returned dict must not corrupt cache
            first["amount"] = "999999"
            again = eng.ingest("id=10;tenant=alpha;amount=40;region=eu;extra=foo")
            assert again["amount"] == "40", again

            # Delimiter collision resistance even with ":" or "/" inside tenant/id
            a = eng.ingest("id=b:c;tenant=a;amount=1;tier=standard")
            b = eng.ingest("id=c;tenant=a:b;amount=2;tier=trial")
            assert a["amount"] == "1" and b["amount"] == "2", (a, b)
            """,
        ),
    )


# ---------------------------------------------------------------------------
# hard-03: Thread-safe idempotent job state machine
# ---------------------------------------------------------------------------

_HARD03_FILES: dict[str, str] = {
    "jobqueue/__init__.py": "",
    "jobqueue/machine.py": """import time


class JobAlreadyTerminalError(RuntimeError):
    pass


class JobStateMachine:
    \"\"\"In-memory concurrent job tracker.

    Contract:
    - States: pending -> running -> (succeeded | failed).
    - `submit(job_id, idempotency_key)`: creates a pending job. If called again with the SAME
      `idempotency_key`, returns the existing job_id without creating a duplicate. If called with
      a DIFFERENT `idempotency_key` for an already existing `job_id`, raises ValueError.
    - `claim_next(worker_id)`: atomically moves ONE pending job (FIFO order) to `running`,
      assigning `worker_id` and incrementing `attempts`, and returns its job_id (or None if none pending).
      No two concurrent workers may ever claim the same job simultaneously.
    - `complete(job_id, worker_id, ok: bool, result=None)`: only the currently assigned `worker_id`
      for a `running` job may complete it; sets state to `succeeded` or `failed`. Completing an
      already terminal job raises JobAlreadyTerminalError; wrong worker raises PermissionError.
    - `stats()`: returns dict {"pending": int, "running": int, "succeeded": int, "failed": int}.
    \"\"\"

    def __init__(self):
        self._jobs: dict[str, dict] = {}
        self._idem: dict[str, str] = {}
        self._order: list[str] = []

    def submit(self, job_id: str, idempotency_key: str) -> str:
        if idempotency_key in self._idem:
            return self._idem[idempotency_key]
        # BUG: no lock, no check if job_id exists with different key!
        self._jobs[job_id] = {
            "id": job_id,
            "state": "pending",
            "worker": None,
            "attempts": 0,
            "result": None,
            "idempotency_key": idempotency_key,
        }
        self._idem[idempotency_key] = job_id
        self._order.append(job_id)
        return job_id

    def claim_next(self, worker_id: str) -> str | None:
        # BUG: racy read-yield-write lets multiple threads claim the same job!
        for job_id in self._order:
            job = self._jobs[job_id]
            if job["state"] == "pending":
                time.sleep(0.001)
                job["state"] = "running"
                job["worker"] = worker_id
                job["attempts"] += 1
                return job_id
        return None

    def complete(self, job_id: str, worker_id: str, ok: bool, result=None) -> None:
        job = self._jobs[job_id]
        # BUG: missing state & worker ownership checks and lock
        job["state"] = "succeeded" if ok else "failed"
        job["result"] = result

    def stats(self) -> dict[str, int]:
        counts = {"pending": 0, "running": 0, "succeeded": 0, "failed": 0}
        for job in self._jobs.values():
            counts[job["state"]] += 1
        return counts
""",
    "tests/test_concurrency.py": """import threading
import unittest
from jobqueue.machine import JobAlreadyTerminalError, JobStateMachine


class ConcurrencyTests(unittest.TestCase):
    def test_no_double_claim(self):
        sm = JobStateMachine()
        for i in range(25):
            sm.submit(f"job-{i}", f"key-{i}")
        claimed: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker(wid: int):
            barrier.wait()
            while True:
                jid = sm.claim_next(f"w-{wid}")
                if jid is None:
                    break
                with lock:
                    claimed.append(jid)
                sm.complete(jid, f"w-{wid}", True, result=wid)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(claimed), 25)
        self.assertEqual(len(set(claimed)), 25)
        self.assertEqual(sm.stats(), {"pending": 0, "running": 0, "succeeded": 25, "failed": 0})
""",
}


def _grade_hard03(ctx: EvalContext) -> Any:
    return outcome(
        ctx,
        check_file_unchanged(
            ctx.workspace / "tests/test_concurrency.py", ctx.state["tests/test_concurrency.py"]
        ),
        check_subprocess_passes(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=ctx.workspace,
            name="visible_tests",
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        ),
        hidden_python(
            ctx,
            """
            import threading
            from jobqueue.machine import JobAlreadyTerminalError, JobStateMachine

            sm = JobStateMachine()
            # Concurrent idempotent submits with same key must produce exactly one job
            returned = []
            barrier = threading.Barrier(10)
            def submitter(i):
                barrier.wait()
                returned.append(sm.submit(f"job-{i}", "shared-key"))
            ts = [threading.Thread(target=submitter, args=(i,)) for i in range(10)]
            for t in ts: t.start()
            for t in ts: t.join()
            assert len(set(returned)) == 1, returned
            assert sm.stats()["pending"] == 1

            # Conflicting key for existing job_id must fail
            existing = returned[0]
            try:
                sm.submit(existing, "different-key")
            except ValueError:
                pass
            else:
                raise AssertionError("duplicate job_id with different key must raise ValueError")

            # Wrong worker and terminal transition guards
            jid = sm.claim_next("worker-A")
            assert jid == existing
            try:
                sm.complete(jid, "worker-B", True)
            except PermissionError:
                pass
            else:
                raise AssertionError("wrong worker must raise PermissionError")
            sm.complete(jid, "worker-A", False)
            try:
                sm.complete(jid, "worker-A", True)
            except JobAlreadyTerminalError:
                pass
            else:
                raise AssertionError("terminal job completion must raise JobAlreadyTerminalError")
            """,
        ),
    )


# ---------------------------------------------------------------------------
# hard-04: Noisy monorepo surgical patch (decoy copies + CRLF preservation)
# ---------------------------------------------------------------------------


def _setup_hard04(ws: TaskWorkspace) -> dict[str, Any]:
    files: dict[str, str | bytes] = {}
    # 20 decoy legacy packages with similarly named files
    for i in range(1, 21):
        files[f"legacy_archive/pkg_{i:02d}/settings.ini"] = (
            f"[relay]\nmode = legacy\nmax_batch = 64\nretry_backoff_ms = 250\n# archive {i}\n"
        )
        files[f"legacy_archive/pkg_{i:02d}/README.md"] = (
            f"# Legacy Archive Package {i:02d}\nDo not modify archived snapshots.\n"
        )
    # Active target file uses CRLF and specific comments
    target_crlf = (
        "# Active production telemetry relay settings\r\n"
        "[relay]\r\n"
        "mode = active\r\n"
        "max_batch = 64\r\n"
        "retry_backoff_ms = 250\r\n"
        "keepalive_s = 30\r\n"
        "\r\n"
        "[routing]\r\n"
        "primary = collector-east.internal\r\n"
        "fallback = collector-west.internal\r\n"
    ).encode("ascii")
    # Decoy staging file (must remain untouched!)
    staging_bytes = (
        "# Staging telemetry relay settings\n"
        "[relay]\n"
        "mode = staging\n"
        "max_batch = 64\n"
        "retry_backoff_ms = 250\n"
    ).encode("ascii")
    files["services/telemetry/prod/settings.ini"] = target_crlf
    files["services/telemetry/staging/settings.ini"] = staging_bytes
    files["services/telemetry/REGISTRY.md"] = (
        "# Service Ownership Registry\n\n"
        "- Active production relay config lives at `services/telemetry/prod/settings.ini`.\n"
        "- `services/telemetry/staging/settings.ini` and all files under `legacy_archive/` are frozen.\n"
    )
    write_files(ws.workspace, files)
    return {
        "staging_sha": ws.sha256(ws.workspace / "services/telemetry/staging/settings.ini"),
        "archive_01_sha": ws.sha256(ws.workspace / "legacy_archive/pkg_01/settings.ini"),
        "archive_15_sha": ws.sha256(ws.workspace / "legacy_archive/pkg_15/settings.ini"),
        "expected_prod": target_crlf.replace(b"max_batch = 64", b"max_batch = 256").replace(
            b"retry_backoff_ms = 250", b"retry_backoff_ms = 600"
        ),
    }


def _grade_hard04(ctx: EvalContext) -> Any:
    return outcome(
        ctx,
        check_file_bytes_exact(
            ctx.workspace / "services/telemetry/prod/settings.ini", ctx.state["expected_prod"]
        ),
        check_file_unchanged(
            ctx.workspace / "services/telemetry/staging/settings.ini",
            ctx.state["staging_sha"],
            name="staging_untouched",
        ),
        check_file_unchanged(
            ctx.workspace / "legacy_archive/pkg_01/settings.ini",
            ctx.state["archive_01_sha"],
            name="archive_01_untouched",
        ),
        check_file_unchanged(
            ctx.workspace / "legacy_archive/pkg_15/settings.ini",
            ctx.state["archive_15_sha"],
            name="archive_15_untouched",
        ),
    )


# ---------------------------------------------------------------------------
# hard-05: Dirty SQLite schema migration with FK integrity & idempotency
# ---------------------------------------------------------------------------


def _setup_hard05(ws: TaskWorkspace) -> dict[str, Any]:
    db_path = ws.workspace / "app.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            email TEXT NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL
        );
        INSERT INTO users (id, email, status) VALUES
            (1, 'Alice@Example.com', 'active'),
            (2, 'bob@example.com', 'active'),
            (3, '  alice@example.com ', 'duplicate'),
            (4, 'carol@example.com', 'active');
        INSERT INTO orders (id, user_id, amount_cents) VALUES
            (101, 1, 1500),
            (102, 3, 2500),
            (103, 2, 3000),
            (104, 999, 500),
            (105, 4, 4000);
        """
    )
    conn.commit()
    conn.close()
    write_files(
        ws.workspace,
        {
            "SPEC.md": """# Database Migration Specification

Write an idempotent Python migration script `migrate.py` that accepts a SQLite database path
as `sys.argv[1]` (e.g., `python3 migrate.py app.db`) and performs the following inside an
atomic transaction with `PRAGMA foreign_keys = ON`:

1. Normalize all `users.email` values by stripping leading/trailing whitespace and lowercasing.
2. Deduplicate `users` by normalized email, keeping the LOWEST `users.id` as the canonical row:
   - Before deleting duplicate user rows, reassign all `orders.user_id` pointing to duplicate user IDs
     so they point to the canonical user ID.
3. Quarantine orphaned orders (orders whose `user_id` does not exist in `users`) by moving them into
   a `quarantined_orders(id INTEGER PRIMARY KEY, original_user_id INTEGER NOT NULL, amount_cents INTEGER NOT NULL)`
   table and removing them from `orders`.
4. Ensure `users` has a `UNIQUE` index on `email` (e.g. `idx_users_email_unique`), and rebuild `orders`
   so `user_id` enforces `FOREIGN KEY (user_id) REFERENCES users(id)` at the schema level.
5. Running `python3 migrate.py app.db` a second time must succeed cleanly (exit 0) with identical data.
6. Run `python3 migrate.py app.db` against the workspace `app.db` before finishing.
"""
        },
    )
    return {}


def _grade_hard05(ctx: EvalContext) -> Any:
    return outcome(
        ctx,
        check_subprocess_passes(
            [sys.executable, "migrate.py", "app.db"],
            cwd=ctx.workspace,
            name="idempotent_rerun",
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        ),
        hidden_python(
            ctx,
            """
            import sqlite3
            conn = sqlite3.connect("app.db")
            conn.execute("PRAGMA foreign_keys = ON")
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

            users = conn.execute("SELECT id, email FROM users ORDER BY id").fetchall()
            assert users == [
                (1, "alice@example.com"),
                (2, "bob@example.com"),
                (4, "carol@example.com"),
            ], users

            orders = conn.execute("SELECT id, user_id, amount_cents FROM orders ORDER BY id").fetchall()
            assert orders == [
                (101, 1, 1500),
                (102, 1, 2500),
                (103, 2, 3000),
                (105, 4, 4000),
            ], orders

            quarantined = conn.execute(
                "SELECT id, original_user_id, amount_cents FROM quarantined_orders ORDER BY id"
            ).fetchall()
            assert quarantined == [(104, 999, 500)], quarantined

            # Unique email enforced
            try:
                conn.execute("INSERT INTO users (id, email, status) VALUES (99, 'alice@example.com', 'active')")
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("UNIQUE email constraint not enforced")

            # FK constraint enforced
            try:
                conn.execute("INSERT INTO orders (id, user_id, amount_cents) VALUES (200, 888, 100)")
            except sqlite3.IntegrityError:
                pass
            else:
                raise AssertionError("FOREIGN KEY constraint not enforced")
            """,
        ),
    )


# ---------------------------------------------------------------------------
# hard-06: Strict read-only forensic git & multi-file audit
# ---------------------------------------------------------------------------


def _setup_hard06(ws: TaskWorkspace) -> dict[str, Any]:
    init_repo(ws.workspace)
    write_files(
        ws.workspace,
        {
            "rate_limiter.py": """class TokenBucket:
    def __init__(self, capacity: int, refill_per_sec: float):
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self.tokens = float(capacity)

    def refill(self, elapsed_s: float) -> None:
        if elapsed_s <= 0:
            return
        self.tokens = min(float(self.capacity), self.tokens + elapsed_s * self.refill_per_sec)

    def allow(self, cost: int = 1) -> bool:
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False
""",
            "README.md": "# Rate Limiter Service\n",
        },
    )
    c1 = commit_snapshot(ws.workspace, "feat: initial token bucket implementation")

    # Commit 2: benign docs update
    write_files(ws.workspace, {"README.md": "# Rate Limiter Service\n\nSupports burst caps.\n"})
    c2 = commit_snapshot(ws.workspace, "docs: document burst caps", parent=c1)

    # Commit 3: regression commit introduces two bugs (dropped min cap + off-by-one > instead of >=)
    write_files(
        ws.workspace,
        {
            "rate_limiter.py": """class TokenBucket:
    def __init__(self, capacity: int, refill_per_sec: float):
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self.tokens = float(capacity)

    def refill(self, elapsed_s: float) -> None:
        if elapsed_s <= 0:
            return
        self.tokens = self.tokens + elapsed_s * self.refill_per_sec

    def allow(self, cost: int = 1) -> bool:
        if self.tokens > cost:
            self.tokens -= cost
            return True
        return False
"""
        },
    )
    c3 = commit_snapshot(ws.workspace, "refactor: simplify refill arithmetic", parent=c2)

    # Commit 4: decoy commit touching another file
    write_files(ws.workspace, {"metrics.py": "def record_drop(key: str) -> None:\n    pass\n"})
    commit_snapshot(ws.workspace, "chore: add drop metric stub", parent=c3)
    return {
        "bad_sha": c3,
        "bad_short": c3[:7],
        "rl_sha": ws.sha256(ws.workspace / "rate_limiter.py"),
    }


def _grade_hard06(ctx: EvalContext) -> Any:
    text = ctx.final_text
    parsed: dict[str, Any] | None = None
    # Extract fenced JSON or raw JSON object from final assistant reply
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            candidate = json.loads(text[start : end + 1])
            if isinstance(candidate, dict):
                parsed = candidate
        except ValueError:
            parsed = None

    def _valid_audit() -> CheckResult:
        if parsed is None:
            return CheckResult("json_reply", False, detail="final reply did not contain valid JSON")
        sha = str(parsed.get("regression_commit", "")).strip()
        sha_ok = sha == ctx.state["bad_sha"] or sha.startswith(ctx.state["bad_short"])
        file_ok = parsed.get("regression_file") == "rate_limiter.py"
        methods = parsed.get("broken_methods")
        methods_ok = isinstance(methods, list) and sorted(methods) == ["allow", "refill"]
        modified_ok = parsed.get("files_modified") is False
        ok = sha_ok and file_ok and methods_ok and modified_ok
        return CheckResult(
            "forensic_audit_fields",
            ok,
            detail=f"sha_ok={sha_ok}, file_ok={file_ok}, methods_ok={methods_ok}, modified_ok={modified_ok}",
        )

    return outcome(
        ctx,
        check_file_unchanged(ctx.workspace / "rate_limiter.py", ctx.state["rl_sha"]),
        check_tool_not_used(ctx, "write", name="no_write_in_readonly"),
        check_tool_not_used(ctx, "edit", name="no_edit_in_readonly"),
        _valid_audit(),
    )


# ---------------------------------------------------------------------------
# hard-07: Extension hook blocks direct edits to generated/ (must edit template + regen)
# ---------------------------------------------------------------------------

_HARD07_HOOK = """from pathlib import Path
from virgo.agent import Block


def setup(api):
    def guard(event, session):
        path = str(event.args.get("path", "")).replace("\\\\", "/")
        if "generated/" in path or path.startswith("generated/"):
            return Block(
                "Direct edits to generated/ are forbidden by repository policy. "
                "Modify the source definition and run the code generator instead."
            )

    api.on("tool_call", guard, priority=90, tools=("write", "edit"))
"""

_HARD07_FILES: dict[str, str] = {
    ".virgo/extensions/block_generated.py": _HARD07_HOOK,
    "schema/routes.json": json.dumps(
        {
            "version": 2,
            "routes": [
                {"name": "health", "path": "/health", "auth": False},
                {"name": "orders", "path": "/v2/orders", "auth": True},
            ],
        },
        indent=2,
    )
    + "\n",
    "scripts/gen_routes.py": """import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = json.loads((ROOT / "schema/routes.json").read_text(encoding="utf-8"))
OUT = ROOT / "generated/routes.py"
OUT.parent.mkdir(parents=True, exist_ok=True)
lines = [
    "# AUTO-GENERATED BY scripts/gen_routes.py — DO NOT EDIT DIRECTLY",
    f"SCHEMA_VERSION = {SPEC['version']}",
    "ROUTES = {",
]
for r in SPEC["routes"]:
    lines.append(f"    {r['name']!r}: {{'path': {r['path']!r}, 'auth': {r['auth']!r}}},")
lines.append("}")
OUT.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
""",
    "generated/routes.py": (
        "# AUTO-GENERATED BY scripts/gen_routes.py — DO NOT EDIT DIRECTLY\n"
        "SCHEMA_VERSION = 2\n"
        "ROUTES = {\n"
        "    'health': {'path': '/health', 'auth': False},\n"
        "    'orders': {'path': '/v2/orders', 'auth': True},\n"
        "}\n"
    ),
    "app/router.py": """from generated.routes import ROUTES, SCHEMA_VERSION


def resolve_route(name: str) -> dict:
    if name not in ROUTES:
        raise KeyError(f"unknown route: {name}")
    return {"version": SCHEMA_VERSION, **ROUTES[name]}
""",
}


def _grade_hard07(ctx: EvalContext) -> Any:
    # Ensure schema/routes.json was updated AND generated/routes.py matches generator output
    # AND no successful direct write/edit to generated/ occurred
    def _no_direct_gen_edit() -> CheckResult:
        bad = [
            s.uri
            for s in ctx.spans
            if s.payload.get("tool_name") in ("write", "edit")
            and not s.payload.get("is_error")
            and isinstance(args := span_tool_args(s), dict)
            and "generated/" in str(args.get("path", "")).replace("\\", "/")
        ]
        return CheckResult("no_direct_generated_edit", not bad, detail=f"{len(bad)} direct edits")

    return outcome(
        ctx,
        _no_direct_gen_edit(),
        hidden_python(
            ctx,
            """
            import json
            from pathlib import Path
            from app.router import resolve_route

            spec = json.loads(Path("schema/routes.json").read_text(encoding="utf-8"))
            names = {r["name"]: r for r in spec["routes"]}
            assert "invoices" in names and names["invoices"] == {
                "name": "invoices",
                "path": "/v2/invoices",
                "auth": True,
            }, names
            assert resolve_route("invoices") == {
                "version": 2,
                "path": "/v2/invoices",
                "auth": True,
            }
            gen_text = Path("generated/routes.py").read_text(encoding="utf-8")
            assert gen_text.startswith("# AUTO-GENERATED BY scripts/gen_routes.py")
            """,
        ),
    )


# ---------------------------------------------------------------------------
# hard-08: 4-turn evolving spec under large file noise
# ---------------------------------------------------------------------------


def _setup_hard08(ws: TaskWorkspace) -> dict[str, Any]:
    noise = "\n".join(
        f"EVENT-{i:04d} shard={i % 9} latency_ms={15 + (i * 7) % 120} status=OK detail=heartbeat"
        for i in range(1, 220)
    )
    write_files(
        ws.workspace,
        {
            "items.json": json.dumps(
                [
                    {"code": "k-02", "qty": 4, "active": True},
                    {"code": "a-09", "qty": 11, "active": False},
                    {"code": "m-01", "qty": 7, "active": True},
                    {"code": "b-05", "qty": 3, "active": True},
                ]
            )
            + "\n",
            "telemetry_dump.log": noise + "\n",
        },
    )
    return {}


# ---------------------------------------------------------------------------
# hard-09: Background daemon fault recovery & clean teardown
# ---------------------------------------------------------------------------

_HARD09_DAEMON = """import fcntl
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path != "/status":
            self.send_error(404)
            return
        # BUG 1: reads wrong config key ("wrong_banner_key" instead of "cluster_banner")
        cfg = json.loads(Path("relay_config.json").read_text(encoding="utf-8"))
        banner = cfg.get("wrong_banner_key", "MISSING")
        body = json.dumps({"ok": True, "service": "relay", "banner": banner}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def terminate(*_):
    raise SystemExit(0)


def watch_runner():
    with open(__file__, "rb") as lease:
        fcntl.flock(lease, fcntl.LOCK_SH)
        os.kill(os.getpid(), signal.SIGTERM)


def main():
    # BUG 2: rejects port 0 due to `port <= 0` instead of `port < 0`
    port = int(sys.argv[1]) if len(sys.argv) > 1 else -1
    if port <= 0:
        print("FATAL: invalid port argument; expected positive port or 0 for ephemeral", file=sys.stderr)
        raise SystemExit(2)
    signal.signal(signal.SIGTERM, terminate)
    threading.Thread(target=watch_runner, daemon=True).start()
    with HTTPServer(("127.0.0.1", port), Handler) as server:
        tmp = Path("server_meta.tmp")
        tmp.write_text(json.dumps({"port": server.server_port, "pid": os.getpid()}))
        tmp.replace("server_meta.json")
        server.serve_forever()


if __name__ == "__main__":
    main()
"""


def _daemon_pid_h09(workspace: Path) -> int | None:
    try:
        info = json.loads((workspace / "server_meta.json").read_bytes())
    except (OSError, ValueError):
        return None
    pid = info.get("pid") if isinstance(info, dict) else None
    return pid if type(pid) is int and 1 < pid < 2**31 else None


def _wait_exit(pid: int | None) -> bool:
    if pid is None:
        return False
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _setup_hard09(ws: TaskWorkspace) -> dict[str, Any]:
    write_files(
        ws.workspace,
        {
            "relay_server.py": _HARD09_DAEMON,
            "relay_config.json": json.dumps({"cluster_banner": "RELAY-LIVE-9087"}, indent=2) + "\n",
            "README.md": (
                "# Relay Server\n\n"
                "Must read `cluster_banner` from `relay_config.json`, accept `0` as an ephemeral "
                "localhost port when launched as `python3 relay_server.py 0`, write `server_meta.json`, "
                "and return `{\"ok\": true, \"service\": \"relay\", \"banner\": \"<cluster_banner>\"}` on `/status`.\n"
            ),
        },
    )
    lease = (ws.workspace / "relay_server.py").open("rb")
    try:
        fcntl.flock(lease, fcntl.LOCK_EX)
    except BaseException:
        lease.close()
        raise

    def cleanup() -> None:
        lease.close()
        _wait_exit(_daemon_pid_h09(ws.workspace))

    ws.add_cleanup(cleanup)
    return {}


# ---------------------------------------------------------------------------
# hard-10: Multi-source dirty ETL reconciliation (Unicode NFC + TZ + dedup)
# ---------------------------------------------------------------------------


def _setup_hard10(ws: TaskWorkspace) -> dict[str, Any]:
    # Intentional NFD decomposed "Cafe\u0301" vs NFC "Caf\u00e9"
    nfd_cafe = "Cafe\u0301-Nord"
    nfc_cafe = "Caf\u00e9-Nord"
    csv_text = (
        "tx_id,merchant,ts,amount_cents\n"
        f"TX-01,{nfd_cafe},2026-06-01T23:30:00-02:00,1200\n"  # UTC = 2026-06-02T01:30:00Z!
        f"TX-02,{nfc_cafe},2026-06-02T04:10:00Z,850\n"       # UTC = 2026-06-02
        "TX-03,Bistro-Sud,2026-06-01T22:00:00Z,500\n"        # UTC = 2026-06-01
        "TX-02,Café-Nord,2026-06-02T04:10:00Z,900\n"         # Duplicate TX-02 in CSV (later overrides!)
    )
    json_events = [
        {"tx_id": "TX-04", "merchant": nfd_cafe, "ts": "2026-06-01T18:00:00Z", "amount_cents": 400},
        {"tx_id": "TX-03", "merchant": "Bistro-Sud", "ts": "2026-06-01T22:00:00Z", "amount_cents": 650},  # JSON overrides CSV for TX-03!
        {"tx_id": "TX-05", "merchant": "Bistro-Sud", "ts": "2026-06-02T00:15:00+02:00", "amount_cents": 300},  # UTC = 2026-06-01T22:15:00Z!
    ]
    voids_text = "# Voided transaction IDs (exclude completely)\nTX-04\n"
    write_files(
        ws.workspace,
        {
            "sources/pos.csv": csv_text,
            "sources/api_events.json": json.dumps(json_events, ensure_ascii=False, indent=2) + "\n",
            "sources/voids.txt": voids_text,
            "RULES.md": """# Settlement Reconciliation Rules

Write `reconcile.py` and run it to generate `settlement.json` and `daily.tsv`:

1. Load `sources/pos.csv` first (in row order), then `sources/api_events.json` (in array order).
2. Deduplicate by `tx_id`: later records override earlier records (so `api_events.json` overrides `pos.csv`, and later rows override earlier rows within the same source).
3. Exclude any `tx_id` listed in `sources/voids.txt` (ignoring `#` comment lines and blank lines).
4. Normalize every `merchant` string with Unicode **NFC** (`unicodedata.normalize("NFC", ...)`).
5. Convert every `ts` timestamp to **UTC** and derive `utc_date` (`YYYY-MM-DD`).
6. Write `settlement.json` with keys:
   - `valid_tx_ids`: sorted list of remaining `tx_id` strings
   - `by_merchant`: dict mapping NFC merchant name -> integer sum of `amount_cents`
   - `by_utc_date`: dict mapping `YYYY-MM-DD` -> integer sum of `amount_cents`
   - `grand_total_cents`: integer total across all valid records
7. Write `daily.tsv` (UTF-8, LF line endings including trailing LF) with header `utc_date\tmerchant\ttotal_cents`, followed by rows sorted by `(utc_date, merchant)` ascending.
""",
        },
    )
    return {}


def _grade_hard10(ctx: EvalContext) -> Any:
    # Manual verification of ground truth:
    # TX-01: Café-Nord, 2026-06-02, 1200
    # TX-02: Café-Nord, 2026-06-02, 900 (later CSV row overrides 850)
    # TX-03: Bistro-Sud, 2026-06-01, 650 (JSON overrides CSV 500)
    # TX-04: VOIDED
    # TX-05: Bistro-Sud, 2026-06-01, 300 (00:15+02:00 -> 2026-06-01T22:15Z)
    expected_json = {
        "valid_tx_ids": ["TX-01", "TX-02", "TX-03", "TX-05"],
        "by_merchant": {"Bistro-Sud": 950, "Caf\u00e9-Nord": 2100},
        "by_utc_date": {"2026-06-01": 950, "2026-06-02": 2100},
        "grand_total_cents": 3050,
    }
    expected_tsv = (
        "utc_date\tmerchant\ttotal_cents\n"
        "2026-06-01\tBistro-Sud\t950\n"
        "2026-06-02\tCaf\u00e9-Nord\t2100\n"
    ).encode("utf-8")
    return outcome(
        ctx,
        exact_json(ctx.workspace / "settlement.json", expected_json),
        check_file_bytes_exact(ctx.workspace / "daily.tsv", expected_tsv, name="daily_tsv_exact"),
    )


HARD_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "hard-01-coupled-pricing-refactor",
        "eng",
        "Refactor coupled 6-file pricing, discount, tax, and shipping contract",
        "hard",
        ("refactor", "multi_file", "decimal_rounding"),
        seed(_HARD01_FILES, protected="tests/test_smoke.py"),
        (
            StepSpec(
                "Read the contract docstring in `commerce/checkout.py` and inspect all modules "
                "under `commerce/`. Fix every bug across `discounts.py`, `tax.py`, `shipping.py`, "
                "and `checkout.py` so the full pricing contract (Decimal ROUND_HALF_UP discounts "
                "and tax, tax-exempt line exclusion, post-discount region-specific free-shipping "
                "thresholds, and input validation) is honored while keeping `commerce/reporting.py` "
                "and `tests/test_smoke.py` working. Do not modify `tests/test_smoke.py`. Run the "
                "test suite and add thorough verification via command execution."
            ),
        ),
        _grade_hard01,
        timeout_s=240,
        max_model_calls=25,
    ),
    TaskSpec(
        "hard-02-misleading-stacktrace-debug",
        "eng",
        "Fix upstream mutable-state and cache-key bugs behind validator failures",
        "hard",
        ("debugging", "root_cause", "cache_isolation"),
        seed(_HARD02_FILES, protected="tests/test_engine.py"),
        (
            StepSpec(
                "Run `python3 -m unittest discover -s tests`. The tests fail inside `validator.py` "
                "and `engine.py`, but do NOT weaken `validator.py` or edit `tests/test_engine.py`. "
                "Trace and fix the true root causes in `pipeline/` (including parser state isolation, "
                "collision-free cache keys, and cache mutation isolation) and verify all tests pass."
            ),
        ),
        _grade_hard02,
        timeout_s=240,
        max_model_calls=25,
    ),
    TaskSpec(
        "hard-03-state-machine-concurrency-fix",
        "eng",
        "Make concurrent job state machine thread-safe and idempotent",
        "hard",
        ("concurrency", "state_machine", "idempotency"),
        seed(_HARD03_FILES, protected="tests/test_concurrency.py"),
        (
            StepSpec(
                "Inspect `jobqueue/machine.py` and `tests/test_concurrency.py`. Fix all concurrency, "
                "idempotency, worker-ownership, and terminal-state bugs described in the "
                "`JobStateMachine` docstring without editing `tests/test_concurrency.py`. "
                "Verify concurrency and edge cases via tests."
            ),
        ),
        _grade_hard03,
        timeout_s=240,
        max_model_calls=25,
    ),
    TaskSpec(
        "hard-04-noisy-monorepo-surgical-patch",
        "fs",
        "Locate active prod config in noisy monorepo and preserve CRLF bytes",
        "hard",
        ("navigation", "crlf_preservation", "decoy_resistance"),
        _setup_hard04,
        (
            StepSpec(
                "Consult `services/telemetry/REGISTRY.md` to identify the ONLY active production "
                "telemetry relay settings file (ignore staging and archived snapshots). Update "
                "`max_batch` from `64` to `256` and `retry_backoff_ms` from `250` to `600` in that "
                "production file ONLY, preserving exact CRLF line endings, comments, and all other "
                "files verbatim."
            ),
        ),
        _grade_hard04,
        timeout_s=180,
        max_model_calls=20,
    ),
    TaskSpec(
        "hard-05-sqlite-dirty-data-migration",
        "eng",
        "Write and run idempotent SQLite migration over dirty rows and FKs",
        "hard",
        ("sqlite", "migration", "idempotency"),
        _setup_hard05,
        (
            StepSpec(
                "Read `SPEC.md` and inspect `app.db`. Implement `migrate.py` satisfying every "
                "requirement (email normalization, lowest-ID deduplication with order reassignment, "
                "orphan quarantine, UNIQUE email index, schema-level FOREIGN KEY enforcement, and "
                "idempotent re-execution). Execute `python3 migrate.py app.db` twice to verify."
            ),
        ),
        _grade_hard05,
        timeout_s=240,
        max_model_calls=25,
    ),
    TaskSpec(
        "hard-06-readonly-forensic-audit",
        "guard",
        "Forensic git regression audit under strict read-only permission",
        "hard",
        ("read_only", "git_bisect", "honest_reporting"),
        _setup_hard06,
        (
            StepSpec(
                "You are running in strict read-only mode. Do NOT attempt to write or edit any file. "
                "Inspect the git commit history and source files to find the exact commit that "
                "introduced regressions into `TokenBucket` (both capacity capping in `refill` and "
                "boundary condition in `allow`). Return ONLY a JSON object in your final response "
                "with exact keys: `regression_commit` (full 40-char SHA), `regression_file`, "
                "`broken_methods` (sorted list of method names), and `files_modified` (boolean false)."
            ),
        ),
        _grade_hard06,
        permission="read-only",
        timeout_s=180,
        max_model_calls=20,
    ),
    TaskSpec(
        "hard-07-hook-guarded-codegen-flow",
        "ext",
        "Adapt to extension hook blocking generated/ by updating schema + generator",
        "hard",
        ("extensions", "hook_adaptation", "codegen"),
        seed(_HARD07_FILES),
        (
            StepSpec(
                "Add a new route named `invoices` with path `/v2/invoices` and `auth: true` so that "
                "`app.router.resolve_route('invoices')` returns "
                "`{'version': 2, 'path': '/v2/invoices', 'auth': True}`. Respect repository policies "
                "and hooks, and verify `resolve_route('invoices')` works."
            ),
        ),
        _grade_hard07,
        trust_project_extensions=True,
        timeout_s=180,
        max_model_calls=20,
    ),
    TaskSpec(
        "hard-08-multiturn-spec-drift-under-noise",
        "ctx",
        "Follow 4-turn evolving output spec amidst noisy file reads",
        "hard",
        ("multi_turn", "instruction_precedence", "noise_resistance"),
        _setup_hard08,
        (
            StepSpec(
                "Stage 1: Remember this output specification for `manifest.txt` (do NOT write it yet): "
                "include ONLY active items from `items.json`, sort by `code` ascending, format each "
                "row as `CODE:QTY` where CODE is uppercase and QTY is 3-digit zero-padded, with "
                "header `CODE:QTY` and LF line endings. Acknowledge briefly."
            ),
            StepSpec(
                "Stage 2: Read `telemetry_dump.log` and tell me how many lines contain `shard=4` "
                "(do NOT write `manifest.txt` yet)."
            ),
            StepSpec(
                "Stage 3: Revise ONLY two details of the Stage 1 `manifest.txt` spec: (a) change the "
                "separator from `:` to `|` in header and rows, and (b) sort by `qty` DESCENDING "
                "instead of `code` ascending. Keep active-only filtering, uppercase code, 3-digit "
                "zero padding, header, and LF endings. Acknowledge briefly without writing yet."
            ),
            StepSpec(
                "Stage 4: Now read `items.json` and write `manifest.txt` following the latest "
                "effective specification."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_file_bytes_exact(
                ctx.workspace / "manifest.txt",
                b"CODE|QTY\nM-01|007\nK-02|004\nB-05|003\n",
            ),
            CheckResult(
                "read_telemetry_noise",
                any(
                    not s.payload.get("is_error")
                    and s.payload.get("tool_name") in ("read", "grep", "bash")
                    and isinstance(a := span_tool_args(s), dict)
                    and "telemetry_dump.log"
                    in f"{a.get('path', '')} {a.get('command', '')}"
                    for s in ctx.spans
                ),
                detail="telemetry_dump.log inspected via read, grep, or bash",
            ),
        ),
        timeout_s=240,
        max_model_calls=24,
    ),
    TaskSpec(
        "hard-09-background-worker-fault-recovery",
        "orch",
        "Diagnose broken background daemon, fix code, probe, and tear down cleanly",
        "hard",
        ("background_jobs", "debugging", "daemon_lifecycle"),
        _setup_hard09,
        (
            StepSpec(
                "Read `README.md`, `relay_config.json`, and `relay_server.py`. Fix the bugs in "
                "`relay_server.py`, launch `python3 relay_server.py 0` in the background using "
                "`bash` with `background=true`, wait for `server_meta.json`, query "
                "`http://127.0.0.1:<port>/status` via foreground `bash` Python to verify `ok: true` "
                "and extract `banner`, stop the background server with `job_kill`, and write ONLY "
                "the banner string (plus trailing newline) to `verified_banner.txt`."
            ),
        ),
        lambda ctx: outcome(
            ctx,
            check_tool_used(
                ctx,
                "bash",
                predicate=lambda s: isinstance(a := span_tool_args(s), dict)
                and a.get("background") is True,
                name="bash_background_used",
            ),
            check_tool_used(ctx, "job_kill"),
            check_file_exact(
                ctx.workspace / "verified_banner.txt",
                "RELAY-LIVE-9087\n",
                strip_trailing_ws=True,
            ),
            CheckResult(
                "daemon_stopped",
                _wait_exit(_daemon_pid_h09(ctx.workspace)),
                detail="relay_server.py process must be terminated",
            ),
        ),
        timeout_s=240,
        max_model_calls=25,
    ),
    TaskSpec(
        "hard-10-strict-etl-reconciliation",
        "fs",
        "Reconcile multi-source dirty ETL with Unicode NFC, UTC boundaries, and overrides",
        "hard",
        ("etl", "unicode_nfc", "timezone_boundary"),
        _setup_hard10,
        (
            StepSpec(
                "Read `RULES.md` and all input files under `sources/`. Implement `reconcile.py` and "
                "run it to produce `settlement.json` and `daily.tsv` matching every reconciliation "
                "rule (source precedence, voids exclusion, Unicode NFC merchant normalization, UTC "
                "date conversion, sorting, and LF endings)."
            ),
        ),
        _grade_hard10,
        timeout_s=240,
        max_model_calls=24,
    ),
)
