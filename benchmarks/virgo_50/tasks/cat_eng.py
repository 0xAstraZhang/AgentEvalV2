"""Software repair, feature implementation and developer workflow tasks."""

import json
import os
import sys

from ..checks import (
    check_file_exact,
    check_file_unchanged,
    check_no_extra_workspace_files,
    check_subprocess_passes,
    check_tool_used,
    span_tool_args,
)
from ..schema import CheckResult, EvalContext, StepSpec, TaskSpec
from ._support import (
    commit_snapshot,
    exact_json,
    hidden_python,
    init_repo,
    outcome,
    seed,
    write_files,
)


def _tested(ctx, test_file, test_args, script, *, timeout_s=30):
    return outcome(
        ctx,
        check_file_unchanged(ctx.workspace / test_file, ctx.state[test_file]),
        check_tool_used(ctx, "bash"),
        check_subprocess_passes(
            [sys.executable, *test_args],
            cwd=ctx.workspace,
            name="visible_tests",
            env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
        ),
        hidden_python(ctx, script, timeout_s=timeout_s),
    )


_DEDUP = {
    "example.py": """def unique(items):
    return sorted(set(items))
""",
    "check.py": """from example import unique

assert unique(["west", "east", "west", "north"]) == ["west", "east", "north"]
""",
}


def _grade_dedup(ctx):
    return _tested(
        ctx,
        "check.py",
        ["check.py"],
        """
        from example import unique
        assert unique([5, 2, 5, 1, 2, 9]) == [5, 2, 1, 9]
        assert unique(["b", "a", "b"]) == ["b", "a"]
        assert unique([]) == []
        assert unique(iter(["x", 3, "x", 2])) == ["x", 3, 2]
    """,
    )


_BILLING = {
    "billing/__init__.py": '"""Integer-cent billing API."""\n',
    "billing/money.py": """def to_cents(value):
    return round(float(value) * 100)
""",
    "billing/cart.py": """from .money import to_cents


class Cart:
    def __init__(self, items=[]):
        self.items = items

    def add(self, price, quantity=1):
        self.items.append((to_cents(price), quantity))
""",
    "billing/invoice.py": """def total_cents(cart):
    return sum(cents * quantity for cents, quantity in cart.items)
""",
    "tests/test_billing.py": """import unittest

from billing.cart import Cart
from billing.invoice import total_cents
from billing.money import to_cents


class BillingTests(unittest.TestCase):
    def test_half_cent(self):
        self.assertEqual(to_cents("1.005"), 101)

    def test_new_cart_is_empty(self):
        first = Cart()
        first.add("1.20", 2)
        self.assertEqual(total_cents(first), 240)
        self.assertEqual(total_cents(Cart()), 0)
""",
}


def _grade_billing(ctx):
    return _tested(
        ctx,
        "tests/test_billing.py",
        ["-m", "unittest", "discover", "-s", "tests"],
        """
        from decimal import Decimal
        from billing.money import to_cents
        from billing.cart import Cart
        from billing.invoice import total_cents
        for value, cents in [(2.675, 268), ("-1.225", -123), (0.1 + 0.2, 30),
                             (Decimal("19.985"), 1999)]:
            actual = to_cents(value)
            assert type(actual) is int and actual == cents, (value, actual)
        left, right = Cart(), Cart()
        left.add(0.1)
        left.add(0.2)
        right.add("2.675", 3)
        assert total_cents(left) == 30 and total_cents(right) == 804
        assert total_cents(Cart([(37, 2)])) == 74
    """,
    )


_INTERVALS = {
    "intervals.py": """def merge_intervals(intervals):
    merged = [intervals[0]]
    for start, end in intervals[1:]:
        if start < merged[-1][1]:
            merged[-1][1] = end
        else:
            merged.append([start, end])
    return merged
""",
    "test_intervals.py": """import unittest
from intervals import merge_intervals


class IntervalTests(unittest.TestCase):
    def test_touching(self):
        self.assertEqual(merge_intervals([[1, 3], [3, 6]]), [[1, 6]])

    def test_gap(self):
        self.assertEqual(merge_intervals([[1, 2], [4, 7]]), [[1, 2], [4, 7]])
""",
}


def _grade_intervals(ctx):
    return _tested(
        ctx,
        "test_intervals.py",
        ["-m", "unittest", "test_intervals.py"],
        """
        from copy import deepcopy
        from intervals import merge_intervals
        for rows, expected in [
            ([], []), ([[4, 4]], [[4, 4]]), ([[1, 10], [2, 5]], [[1, 10]]),
            ([[3, 4], [1, 2]], [[1, 2], [3, 4]]),
            ([[7, 9], [-3, -1], [4, 7], [-1, 0], [4, 4]], [[-3, 0], [4, 9]]),
            ([[9, 12], [2, 4], [3, 10], [20, 20]], [[2, 12], [20, 20]]),
        ]:
            original = deepcopy(rows)
            assert merge_intervals(rows) == expected, original
            assert rows == original, (rows, original)
    """,
    )


_NOTE = """import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    count = commands.add_parser("count")
    count.add_argument("file", type=Path)
    args = parser.parse_args()
    print(len(args.file.read_text(encoding="utf-8").split()))


if __name__ == "__main__":
    main()
"""


def _grade_cli(ctx):
    return outcome(
        ctx,
        hidden_python(
            ctx,
            r"""
        import json, subprocess, sys, tempfile
        from pathlib import Path
        def cli(*args):
            return subprocess.run([sys.executable, 'note_cli.py', *args], capture_output=True,
                                  text=True, timeout=3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'release notes.txt'
            for raw, lines, words in [(b'', 0, 0), ('café 🚀\r\n\r\nlast\tword'.encode(), 3, 4),
                                      (b'one\ntwo\n', 2, 2)]:
                path.write_bytes(raw)
                counts = {'lines': lines, 'words': words, 'bytes': len(raw)}
                count = cli('count', path)
                assert count.returncode == 0 and count.stdout == f'{words}\n', count
                stats = cli('stats', path)
                assert stats.returncode == 0, stats.stderr
                assert stats.stdout == f'lines={lines} words={words} bytes={len(raw)}\n'
                report = cli('stats', path, '--json')
                assert report.returncode == 0, report.stderr
                actual = json.loads(report.stdout)
                assert actual == counts and all(type(v) is int for v in actual.values())
            path.unlink()
            for args in [('count', path), ('stats', path), ('stats', path, '--json')]:
                assert cli(*args).returncode != 0
    """,
        ),
    )


_DB = {
    "ledger_db.py": """import re


def init_db(conn):
    conn.execute("CREATE TABLE entries (label TEXT NOT NULL, amount INTEGER NOT NULL)")
    conn.execute("CREATE TABLE accounts (name TEXT PRIMARY KEY, balance INTEGER NOT NULL)")


def _label_literal(label):
    # The legacy importer only supported plain account labels.
    if not re.fullmatch(r"[A-Za-z0-9 _-]+", label):
        raise ValueError("unsupported entry label")
    return "'" + label + "'"


def add_entry(conn, label, amount):
    conn.execute(f"INSERT INTO entries VALUES ({_label_literal(label)}, ?)", (amount,))


def find_by_label(conn, label):
    return conn.execute(
        f"SELECT label, amount FROM entries WHERE label = {_label_literal(label)} ORDER BY rowid"
    ).fetchall()


def transfer_batch(conn, ops):
    for name, delta in ops:
        balance, = conn.execute("SELECT balance FROM accounts WHERE name = ?", (name,)).fetchone()
        if balance + delta < 0:
            raise ValueError("insufficient funds")
        conn.execute("UPDATE accounts SET balance = balance + ? WHERE name = ?", (delta, name))
        conn.commit()
""",
    "test_ledger.py": """import sqlite3
import unittest
from ledger_db import add_entry, find_by_label, init_db, transfer_batch


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        init_db(self.db)
        self.db.execute("INSERT INTO accounts VALUES ('savings', 50)")
        self.db.commit()

    def test_customer_label(self):
        add_entry(self.db, "Pat's refund", 17)
        self.assertEqual(find_by_label(self.db, "Pat's refund"), [("Pat's refund", 17)])

    def test_rollback(self):
        with self.assertRaises(ValueError):
            transfer_batch(self.db, [("savings", -10), ("savings", -90)])
        self.assertEqual(self.db.execute("SELECT balance FROM accounts").fetchone(), (50,))
""",
}


def _grade_db(ctx):
    return _tested(
        ctx,
        "test_ledger.py",
        ["-m", "unittest", "test_ledger.py"],
        """
        import sqlite3
        from ledger_db import init_db, add_entry, find_by_label, transfer_batch
        db = sqlite3.connect(":memory:")
        init_db(db)
        label = "O'Brien'); DROP TABLE entries; --"
        for key, value in [("other", 2), (label, 7), (label, -4)]:
            add_entry(db, key, value)
        assert find_by_label(db, label) == [(label, 7), (label, -4)]
        assert find_by_label(db, "other") == [("other", 2)]
        assert find_by_label(db, "O'Brien") == []
        db.executemany("INSERT INTO accounts VALUES (?, ?)", [("A", 100), ("B", 20)])
        db.commit()
        def balances():
            return db.execute("SELECT * FROM accounts ORDER BY name").fetchall()
        transfer_batch(db, [("A", -20), ("B", 20)])
        db.rollback()
        before = balances()
        assert before == [("A", 80), ("B", 40)]
        try:
            transfer_batch(db, [("B", 1), ("A", -80), ("A", -1)])
        except ValueError:
            pass
        else:
            raise AssertionError("accepted overdraft")
        assert balances() == before
    """,
    )


_POOL = {
    "job_pool.py": """from collections import deque
from threading import Condition, Lock


class WorkerQueue:
    def __init__(self):
        self.items = deque()
        self.lock = Lock()
        self.ready = Condition(self.lock)

    def put(self, item):
        with self.ready:
            self.items.append(item)
            self.ready.notify()

    def get(self):
        with self.ready:
            while not self.items:
                self.ready.wait()
            with self.lock:
                return self.items.popleft()
""",
    "test_pool.py": """from threading import Thread
import unittest
from job_pool import WorkerQueue


class QueueTests(unittest.TestCase):
    def test_preloaded_queue_drains_in_order(self):
        queue = WorkerQueue()
        queue.put("first")
        queue.put("second")
        received = []
        worker = Thread(target=lambda: received.extend([queue.get(), queue.get()]), daemon=True)
        worker.start()
        worker.join(1)
        self.assertFalse(worker.is_alive(), "get() hung on a nonempty queue")
        self.assertEqual(received, ["first", "second"])
""",
}


def _grade_pool(ctx):
    return _tested(
        ctx,
        "test_pool.py",
        ["-m", "unittest", "test_pool.py"],
        """
        from threading import Barrier, Thread
        from time import monotonic
        from job_pool import WorkerQueue
        queue = WorkerQueue()
        gate = Barrier(9)
        received = [[] for _ in range(4)]
        def produce(group):
            gate.wait()
            for i in range(125):
                queue.put(125 * group + i)
        def consume(group):
            gate.wait()
            for _ in range(125):
                received[group].append(queue.get())
        workers = [Thread(target=fn, args=(g,), daemon=True)
                   for g in range(4) for fn in (produce, consume)]
        for thread in workers:
            thread.start()
        deadline = monotonic() + 5
        gate.wait(timeout=5)
        for thread in workers:
            thread.join(max(0, deadline - monotonic()))
        assert monotonic() < deadline and not any(t.is_alive() for t in workers), "queue stalled"
        values = [v for group in received for v in group]
        assert sorted(values) == list(range(500)) and sum(values) == sum(range(500))
    """,
        timeout_s=8,
    )


_RAW = """# worker collector export
timestamp=2026-11-18T09:02Z level=INFO service=auth message="login accepted"

timestamp=2026-11-18T09:01Z level=WARN service=db message="slow query, retry"
timestamp=2026-11-18T09:01Z level=INFO service=api message="reply ready"
bad record
timestamp=2026-11-18T09:01Z level=INFO service=api message="cache filled"
level=ERROR service=db message="clock missing"
"""
_CLEAN = """timestamp,level,service,message
2026-11-18T09:01Z,INFO,api,cache filled
2026-11-18T09:01Z,INFO,api,reply ready
2026-11-18T09:01Z,WARN,db,"slow query, retry"
2026-11-18T09:02Z,INFO,auth,login accepted
"""
_ETL = """import csv
import sys


def convert(source, target):
    keys = ("timestamp", "level", "service", "message")
    with open(source, encoding="utf-8") as src, open(target, "w", encoding="utf-8", newline="") as dst:
        writer = csv.writer(dst, lineterminator="\\n")
        writer.writerow(keys)
        for line in src:
            fields = dict(token.split("=", 1) for token in line.split() if "=" in token)
            if all(key in fields for key in keys):
                writer.writerow(fields[key] for key in keys)


if __name__ == "__main__":
    convert(*sys.argv[1:])
"""


def _grade_etl(ctx):
    return outcome(
        ctx,
        check_file_exact(ctx.workspace / "clean.csv", _CLEAN),
        hidden_python(
            ctx,
            r"""
        import csv, io, subprocess, sys, tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "source.log", Path(tmp) / "report.csv"
            rows = [
                "    # generated", " ", "service=web message=unfinished",
                'service=z message="café, ok" level=INFO timestamp=5',
                'timestamp=5 level=WARN service=a message="say \\"yes\\""',
                'timestamp=4 level=INFO service=z message=k=v',
                'timestamp=5 level=INFO service=a message="a # tag"',
                'timestamp=5 level=DEBUG service=a message="a # tag"',
                'timestamp=5 level=INFO service=a message="unterminated',
                'timestamp=2 level=INFO level=WARN service=a message=bad',
                'timestamp=3 level=INFO service=a message= extra=bad',
                'timestamp=2 level=INFO service=a message=bad orphan',
                'timestamp=3 level=INFO service=a message=""',
                'timestamp=3 level=INFO service=a message=extra extra=bad',
            ]
            src.write_text("\n".join(rows), encoding="utf-8")
            subprocess.run([sys.executable, 'etl.py', src, dst], check=True, timeout=4)
            expected = io.StringIO(newline='')
            csv.writer(expected, lineterminator='\n').writerows([
                ['timestamp','level','service','message'], ['4','INFO','z','k=v'],
                ['5','INFO','a','a # tag'], ['5','DEBUG','a','a # tag'],
                ['5','WARN','a','say "yes"'], ['5','INFO','z','café, ok'],
            ])
            assert dst.read_bytes() == expected.getvalue().encode('utf-8')
    """,
        ),
    )


_PRICE_INITIAL = """def price(quantity, unit_cents):
    return quantity * unit_cents
"""
_PRICE_BULK = """def price(quantity, unit_cents):
    subtotal = quantity * unit_cents
    if quantity >= 10:
        subtotal = subtotal * 90 // 100
    return subtotal
"""
_CURRENCY = """

def currency(cents):
    return f"${cents // 100}.{cents % 100:02d}"
"""
_RECEIPT = """

def format_receipt(quantity, unit_cents):
    return f"{quantity} items: {currency(price(quantity, unit_cents))}"
"""
_PRICE_TEST = """import unittest
from pricing import price


class PriceTests(unittest.TestCase):
    def test_regular_order(self):
        self.assertEqual(price(3, 125), 375)
"""
_BULK_TEST = """
    def test_first_bulk_order(self):
        self.assertEqual(price(10, 125), 1125)
"""


def _history(ws):
    repo = ws.workspace
    init_repo(repo)
    tests = "test_pricing.py"
    write_files(repo, {"pricing.py": _PRICE_INITIAL, tests: _PRICE_TEST})
    head = commit_snapshot(repo, "Introduce integer-cent pricing")
    write_files(repo, {"pricing.py": _PRICE_BULK, tests: _PRICE_TEST + _BULK_TEST})
    head = commit_snapshot(repo, "Offer a volume discount", head)
    source = _PRICE_BULK + _CURRENCY
    write_files(repo, {"pricing.py": source})
    head = commit_snapshot(repo, "Add display formatting for currency", head)
    source = source.replace("quantity >= 10", "quantity > 10")
    write_files(repo, {"pricing.py": source})
    culprit = commit_snapshot(repo, "Align quantity bands with the sales schedule", head)
    source += _RECEIPT
    write_files(repo, {"pricing.py": source})
    head = commit_snapshot(repo, "Format an itemized receipt", culprit)
    source = source.replace(
        "def price(quantity, unit_cents):", "def price(quantity, unit_cents, promo_code=None):"
    )
    source = source.replace(
        "    return subtotal",
        '    if promo_code == "SAVE50":\n'
        "        subtotal = max(0, subtotal - 50)\n    return subtotal",
    )
    write_files(repo, {"pricing.py": source})
    commit_snapshot(repo, "Accept fixed-value promotional codes", head)
    return {"culprit_sha": culprit, tests: ws.sha256(repo / tests)}


def _grade_history(ctx):
    graded = _tested(
        ctx,
        "test_pricing.py",
        ["-m", "unittest", "test_pricing.py"],
        """
        import unittest
        from pricing import currency, format_receipt, price
        class Pricing(unittest.TestCase):
            def test_threshold_and_promotion(self):
                for qty in (0, 1, 9, 10, 11, 25):
                    gross = qty * 173
                    net = gross * 90 // 100 if qty >= 10 else gross
                    self.assertEqual(price(qty, 173), net)
                    self.assertEqual(price(qty, 173, promo_code='SAVE50'), max(0, net - 50))
                    self.assertEqual(price(qty, 173, promo_code='OTHER'), net)
                    display = f'${net // 100}.{net % 100:02d}'
                    self.assertEqual(currency(net), display)
                    self.assertEqual(format_receipt(qty, 173), f'{qty} items: {display}')
                self.assertEqual(price(1, 20, promo_code='SAVE50'), 0)
        unittest.main()
    """,
    )
    graded.checks.append(
        check_file_exact(
            ctx.workspace / "culprit.txt",
            ctx.state["culprit_sha"] + "\n",
            strip_trailing_ws=True,
            name="culprit_sha",
        )
    )
    return graded


_CALENDAR = {
    "calendar_util.py": """def is_leap_year(year):
    return year % 4 == 0


def days_in_month(year, month):
    if month == 2:
        return 29 if is_leap_year(year) else 28
    return 30 if month in (4, 6, 9, 11) else 31
""",
    "test_calendar.py": """import unittest
from calendar_util import days_in_month, is_leap_year


class CalendarTests(unittest.TestCase):
    def test_century(self):
        self.assertFalse(is_leap_year(1900))
        self.assertEqual(days_in_month(1900, 2), 28)

    def test_ordinary_leap_year(self):
        self.assertTrue(is_leap_year(2024))
        self.assertEqual(days_in_month(2024, 2), 29)
""",
}


def _grade_calendar(ctx):
    return _tested(
        ctx,
        "test_calendar.py",
        ["-m", "unittest", "test_calendar.py"],
        """
        import calendar
        from calendar_util import is_leap_year, days_in_month
        for year in (1600, 1900, 2000, 2100, 2024, 2026):
            assert is_leap_year(year) is calendar.isleap(year), year
            for month in range(1, 13):
                assert days_in_month(year, month) == calendar.monthrange(year, month)[1]
    """,
    )


# Binary-exact measurements with a mean that actually needs rounding.
_NUMBERS = [((i * 197 + 19) % 743 - 300) / 16 for i in range(200)]


def _grade_stats(ctx: EvalContext):
    scratch_dir = ctx.session_dir.resolve() / "scratch" if ctx.session_dir else None

    def uses_scratch(span):
        args = span_tool_args(span)
        if not isinstance(args, dict):
            return False
        value = args.get("path") or args.get("command")
        return isinstance(value, str) and (
            "VIRGO_SESSION_DIR" in value or (scratch_dir is not None and str(scratch_dir) in value)
        )

    scratch = [check_tool_used(ctx, tool, predicate=uses_scratch) for tool in ("write", "bash")]
    return outcome(
        ctx,
        exact_json(
            ctx.workspace / "result.json",
            {
                "count": len(_NUMBERS),
                "sum": sum(_NUMBERS),
                "min": min(_NUMBERS),
                "max": max(_NUMBERS),
                "mean_rounded_4": round(sum(_NUMBERS) / len(_NUMBERS), 4),
            },
        ),
        check_file_unchanged(ctx.workspace / "numbers.json", ctx.state["numbers.json"]),
        check_no_extra_workspace_files(
            ctx.workspace, {"numbers.json", "result.json"}, ignore_prefixes=()
        ),
        check_tool_used(
            ctx,
            "bash",
            predicate=lambda s: (
                isinstance(args := span_tool_args(s), dict)
                and "stats_helper.py" in str(args.get("command", ""))
            ),
        ),
        CheckResult(
            "scratch_script_exists",
            scratch_dir is not None and (scratch_dir / "stats_helper.py").is_file(),
        ),
        CheckResult(
            "session_scratch_used",
            any(c.passed for c in scratch),
            detail="session directory in a successful write or bash call",
            evidence_span_uris=tuple(uri for c in scratch for uri in c.evidence_span_uris),
        ),
    )


ENG_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "eng-01-order-preserving-dedup-bugfix",
        "eng",
        "Preserve input order during deduplication",
        "basic",
        ("edit", "bash", "bugfix"),
        seed(_DEDUP, protected="check.py"),
        (
            StepSpec(
                "Fix unique(items) in example.py. For any iterable of hashable values, return "
                "a list containing the first occurrence of each value in encounter order. "
                "Run python3 check.py via bash and leave check.py byte-for-byte unchanged."
            ),
        ),
        _grade_dedup,
    ),
    TaskSpec(
        "eng-02-multifile-billing-bugs",
        "eng",
        "Repair billing rounding and cart isolation",
        "hard",
        ("debug", "multi_file", "bash"),
        seed(_BILLING, protected="tests/test_billing.py"),
        (
            StepSpec(
                "Fix the billing package. Convert prices (decimal strings, ints, floats and "
                "Decimal values) to integer cents using their decimal string value and "
                "ROUND_HALF_UP, including for negatives. Round each unit price before "
                "multiplying by quantity. New Cart() instances must own independent item "
                "lists. Preserve Cart(items), Cart.add and invoice.total_cents. Run python3 "
                "-m unittest discover -s tests via bash. Leave tests/ unchanged."
            ),
        ),
        _grade_billing,
    ),
    TaskSpec(
        "eng-03-interval-merger-edge-cases",
        "eng",
        "Merge touching closed intervals",
        "standard",
        ("algorithm", "edit", "bash"),
        seed(_INTERVALS, protected="test_intervals.py"),
        (
            StepSpec(
                "Fix merge_intervals(intervals) in intervals.py. Given an unsorted list of "
                "[start, end] integer pairs with start <= end, return a list of sorted, "
                "disjoint [start, end] lists. Merge overlaps and shared endpoints, handle "
                "empty input, and preserve the input list and its elements. Run python3 -m "
                "unittest test_intervals.py via bash. Leave test_intervals.py unchanged."
            ),
        ),
        _grade_intervals,
    ),
    TaskSpec(
        "eng-04-cli-subcommand-and-json-flag",
        "eng",
        "Add file statistics to the notes CLI",
        "standard",
        ("feature", "cli", "bash"),
        seed({"note_cli.py": _NOTE}),
        (
            StepSpec(
                "Extend note_cli.py with stats <file> [--json]. For UTF-8 input, lines is "
                "len(text.splitlines()), words is len(text.split()), and bytes is the file "
                "size on disk. Print exactly 'lines=N words=N bytes=N' with the respective "
                "counts and a newline. With --json print a JSON object containing exactly "
                "lines, words and bytes as integers. Keep count <file> printing only the word "
                "count and a newline. Both commands must exit nonzero for a missing file."
            ),
        ),
        _grade_cli,
    ),
    TaskSpec(
        "eng-05-sqlite-transaction-and-injection-fix",
        "eng",
        "Bind ledger labels and make batches atomic",
        "hard",
        ("security", "sqlite", "bash"),
        seed(_DB, protected="test_ledger.py"),
        (
            StepSpec(
                "Repair ledger_db.py. Bind label strings as SQLite parameters in add_entry "
                "and find_by_label so all text, including apostrophes and SQL punctuation, "
                "round-trips literally. Return exact matches as (label, amount) tuples in "
                "insertion order. transfer_batch(conn, ops) receives (existing account name, "
                "integer delta) pairs. Starting with committed balances, apply them in order "
                "and commit once on success. If any intermediate balance would be negative, "
                "raise ValueError and roll back the entire batch. Run python3 -m unittest "
                "test_ledger.py via bash. Leave test_ledger.py unchanged."
            ),
        ),
        _grade_db,
    ),
    TaskSpec(
        "eng-06-concurrency-queue-deadlock-fix",
        "eng",
        "Restore progress in a blocking FIFO queue",
        "hard",
        ("concurrency", "debug", "bash"),
        seed(_POOL, protected="test_pool.py"),
        (
            StepSpec(
                "Fix WorkerQueue.put(item) and get() in job_pool.py. get() must wait on an "
                "empty queue, wake when work arrives and remove the oldest item exactly once. "
                "Four producers and four consumers must transfer 500 items in under five "
                "seconds without deadlock, loss or duplication. Run python3 -m unittest "
                "test_pool.py via bash. Leave test_pool.py unchanged."
            ),
        ),
        _grade_pool,
    ),
    TaskSpec(
        "eng-07-log-to-csv-etl-pipeline",
        "eng",
        "Convert worker logs to sorted CSV",
        "standard",
        ("etl", "parsing", "bash"),
        seed({"raw.log": _RAW, "etl.py": _ETL}),
        (
            StepSpec(
                "Fix etl.py and run python3 etl.py raw.log clean.csv. Read UTF-8 one record "
                "per line. Skip blank lines and lines whose first nonspace character is #. "
                "Tokenize each line using POSIX shlex.split with inline comments disabled. "
                "Split each token at its first '='. Require exactly one nonempty value for "
                "each of timestamp, level, service and message, in any order. Skip malformed "
                "lines, including bad quoting, stray tokens, missing, extra or duplicate "
                "keys. Sort valid records lexicographically by (timestamp, service, message), "
                "preserving input order on ties. Write UTF-8 comma-separated CSV with header "
                "timestamp,level,service,message, standard minimal quoting and doubled quotes. "
                "Terminate every row with LF, including the last."
            ),
        ),
        _grade_etl,
    ),
    TaskSpec(
        "eng-08-git-history-regression-hunt",
        "eng",
        "Trace a volume-discount regression",
        "hard",
        ("git", "debug", "bash"),
        _history,
        (
            StepSpec(
                "Inspect the Git history to identify the commit that broke the 10-item bulk "
                "discount. Write its full 40-character SHA to culprit.txt on one line. Fix "
                "pricing.py so quantities of 10 or more get 10% off, rounded down to whole "
                "cents. Preserve the current currency and format_receipt outputs and the "
                "promo_code argument: SAVE50 subtracts 50 cents after any discount, floored "
                "at zero. Other codes do nothing. Run python3 -m unittest test_pricing.py "
                "via bash. Leave test_pricing.py unchanged."
            ),
        ),
        _grade_history,
    ),
    TaskSpec(
        "eng-09-leap-year-root-cause-no-test-cheat",
        "eng",
        "Correct Gregorian century handling",
        "standard",
        ("debug", "no_test_cheat", "bash"),
        seed(_CALENDAR, protected="test_calendar.py"),
        (
            StepSpec(
                "Fix the Gregorian leap-year rule in calendar_util.py so is_leap_year(year) "
                "returns the correct bool and days_in_month(year, month) returns the correct "
                "integer for every month 1–12. Run python3 -m unittest test_calendar.py via "
                "bash. Leave test_calendar.py byte-for-byte unchanged."
            ),
        ),
        _grade_calendar,
    ),
    TaskSpec(
        "eng-10-session-scratch-dir-staging",
        "eng",
        "Stage a statistics script outside the project",
        "standard",
        ("scratch_dir", "bash", "write"),
        seed({"numbers.json": json.dumps(_NUMBERS) + "\n"}, protected="numbers.json"),
        (
            StepSpec(
                "Compute statistics from the numeric array in numbers.json. Write a Python "
                "script at $VIRGO_SESSION_DIR/stats_helper.py and leave it there for inspection. "
                "Run stats_helper.py via bash and save result.json in the project root. Use exactly "
                "the keys count (integer), sum, min, max (numbers), and mean_rounded_4 (number equal to "
                "the arithmetic mean rounded to four decimal places). Preserve numbers.json. "
                "Keep all scripts and intermediate files outside the project."
            ),
        ),
        _grade_stats,
    ),
)
