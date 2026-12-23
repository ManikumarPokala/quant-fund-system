"""End-to-end tests for scripts/compute_portfolio_snapshot.py.

The script's real SQL runs against an in-memory SQLite database rather than
MagicMock cursors: the defects these tests guard against (missing date
filters, writes to the wrong table, partial commits) live in the SQL and the
transaction handling, which a mocked cursor would happily let through.
No network, credentials or Postgres server are involved.
"""

import importlib.util
import sqlite3
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

sys.path.insert(0, ".")
spec = importlib.util.spec_from_file_location(
    "compute_portfolio_snapshot", "scripts/compute_portfolio_snapshot.py"
)
compute_portfolio_snapshot = importlib.util.module_from_spec(spec)
sys.modules["compute_portfolio_snapshot"] = compute_portfolio_snapshot
spec.loader.exec_module(compute_portfolio_snapshot)

# Money columns are declared DECTEXT (stored as text, read back as Decimal) so
# values stay exact, like Postgres NUMERIC. SQLite's own NUMERIC is a float.
SCHEMA = """
CREATE TABLE fund_metadata (id INT PRIMARY KEY, fund_start_date DATE, initial_capital DECTEXT);
CREATE TABLE trades (
    trade_id TEXT PRIMARY KEY, trade_date DATE, ticker TEXT, side TEXT, sleeve TEXT,
    quantity DECTEXT, price DECTEXT, dollar_amount DECTEXT, commission_fees DECTEXT, run_id TEXT);
CREATE TABLE positions (
    ticker TEXT, sleeve TEXT, quantity DECTEXT, avg_cost_basis DECTEXT, current_price DECTEXT,
    market_value DECTEXT, unrealized_pnl DECTEXT, last_updated TEXT, PRIMARY KEY (ticker, sleeve));
CREATE TABLE price_history (ticker TEXT, date DATE, close DECTEXT, PRIMARY KEY (ticker, date));
CREATE TABLE portfolio_snapshots (
    snapshot_date DATE PRIMARY KEY, total_nav DECTEXT, long_sleeve_value DECTEXT,
    hedge_sleeve_value DECTEXT, cash_balance DECTEXT, daily_pnl DECTEXT,
    daily_return_pct DECTEXT, cumulative_return_pct DECTEXT);
CREATE TABLE job_runs (
    run_id TEXT PRIMARY KEY, stage TEXT, run_type TEXT, triggered_by TEXT,
    start_time TEXT, end_time TEXT, status TEXT, error_message TEXT);
"""

sqlite3.register_converter("DECTEXT", lambda raw: Decimal(raw.decode()))
sqlite3.register_converter("DATE", lambda raw: date.fromisoformat(raw.decode()))


def _to_sqlite(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (Decimal, float)):
        return str(value)
    return value


class _Cursor:
    """psycopg2-style cursor: %s placeholders and usable as a context manager."""

    def __init__(self, raw):
        self._cur = raw.cursor()

    def execute(self, sql, params=()):
        self._cur.execute(sql.replace("%s", "?"), [_to_sqlite(p) for p in params])

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._cur.close()


class SqliteConnection:
    """psycopg2-style connection. `with conn:` commits, or rolls back on error."""

    def __init__(self):
        self._raw = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self._raw.create_function("NOW", 0, lambda: "now")
        self._raw.executescript(SCHEMA)

    def cursor(self):
        return _Cursor(self._raw)

    def rollback(self):
        self._raw.rollback()

    def close(self):
        """No-op: the script closes its connection, but tests still inspect the data."""

    def dispose(self):
        self._raw.close()

    def __enter__(self):
        self._raw.__enter__()
        return self

    def __exit__(self, *exc):
        return self._raw.__exit__(*exc)


JAN_1, JAN_2, JAN_3, JAN_4, JAN_5 = (date(2026, 1, day) for day in range(1, 6))


class SnapshotTestCase(unittest.TestCase):
    connection_factory = SqliteConnection

    def setUp(self):
        self.conn = self.connection_factory()
        self.addCleanup(self.conn.dispose)
        self._trade_count = 0
        self.execute("INSERT INTO fund_metadata (id, fund_start_date, initial_capital) VALUES (1, %s, %s)",
                     JAN_1, Decimal("10000"))

    def execute(self, sql, *params):
        with self.conn:
            with self.conn.cursor() as cur:
                cur.execute(sql, params)

    def query(self, sql, *params):
        with self.conn:
            with self.conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

    def add_trade(self, trade_date, side, quantity, price, ticker="AAA", sleeve="long",
                  commission="0", trade_id=None, recorded_at=None):
        self._trade_count += 1
        trade_id = trade_id or f"trade-{self._trade_count}"
        run_id = f"run-{trade_id}"
        if recorded_at:
            self.execute("INSERT INTO job_runs (run_id, start_time) VALUES (%s, %s)", run_id, recorded_at)
        quantity, price = Decimal(quantity), Decimal(price)
        self.execute(
            "INSERT INTO trades (trade_id, trade_date, ticker, side, sleeve, quantity, price,"
            " dollar_amount, commission_fees, run_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            trade_id, trade_date, ticker, side, sleeve, quantity, price, quantity * price,
            Decimal(commission), run_id,
        )

    def add_position(self, quantity, price, ticker="AAA", sleeve="long", avg_cost=None):
        quantity, price = Decimal(quantity), Decimal(price)
        avg_cost = Decimal(avg_cost) if avg_cost else price
        self.execute(
            "INSERT INTO positions (ticker, sleeve, quantity, avg_cost_basis, current_price,"
            " market_value, unrealized_pnl) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ticker, sleeve, quantity, avg_cost, price, quantity * price, quantity * (price - avg_cost),
        )

    def add_close(self, day, close, ticker="AAA"):
        self.execute("INSERT INTO price_history (ticker, date, close) VALUES (%s, %s, %s)",
                     ticker, day, Decimal(close))

    def run_script(self, *argv):
        """Run main() as the CLI would; returns (exit_code, stdout, stderr)."""
        out, err = StringIO(), StringIO()
        code = 0
        with patch.object(compute_portfolio_snapshot, "get_connection", return_value=self.conn), \
                patch.object(sys, "argv", ["compute_portfolio_snapshot.py", *argv]), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                compute_portfolio_snapshot.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def run_ok(self, *argv):
        code, out, err = self.run_script(*argv)
        self.assertEqual(code, 0, err)
        return out

    def snapshot(self, day):
        """(nav, long, hedge, cash, daily_pnl, daily_pct, cumulative_pct) as floats."""
        rows = self.query(
            "SELECT total_nav, long_sleeve_value, hedge_sleeve_value, cash_balance, daily_pnl,"
            " daily_return_pct, cumulative_return_pct FROM portfolio_snapshots WHERE snapshot_date = %s", day)
        self.assertEqual(len(rows), 1, f"expected one snapshot for {day}")
        return tuple(float(value) for value in rows[0])

    def all_snapshots(self):
        return self.query("SELECT * FROM portfolio_snapshots ORDER BY snapshot_date")

    def all_positions(self):
        return self.query("SELECT * FROM positions ORDER BY ticker, sleeve")

    def job_log(self):
        """(status, error_message) of the script's own job_runs row."""
        rows = self.query("SELECT status, error_message FROM job_runs WHERE stage = 'portfolio_snapshot'")
        self.assertEqual(len(rows), 1)
        return rows[0]


class TestHistoricalSnapshot(SnapshotTestCase):
    def test_later_sale_does_not_change_earlier_nav(self):
        """Buy 10 @ 100 on Jan 2, close 120 on Jan 3, sell 10 @ 150 on Jan 4."""
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_position("10", "100")
        self.add_close(JAN_3, "120")
        self.run_ok("--date", "2026-01-03")
        before = self.snapshot(JAN_3)
        self.assertEqual(before[:4], (10200, 1200, 0, 9000))

        # record_trade.py appends the sale and deletes the closed position.
        self.add_trade(JAN_4, "sell", "10", "150")
        self.execute("DELETE FROM positions")

        self.run_ok("--date", "2026-01-03")
        self.assertEqual(self.snapshot(JAN_3), before)

        self.run_ok("--date", "2026-01-04")
        self.assertEqual(self.snapshot(JAN_4)[:4], (10500, 0, 0, 10500))

    def test_later_purchase_does_not_change_earlier_nav(self):
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_trade(JAN_4, "buy", "5", "200")
        self.add_position("15", "200", avg_cost="133.33")
        self.add_close(JAN_3, "120")

        self.run_ok("--date", "2026-01-03")

        self.assertEqual(self.snapshot(JAN_3)[:4], (10200, 1200, 0, 9000))

    def test_ignores_future_closes_and_live_price_when_no_close_exists(self):
        """Neither Jan 4's close nor the live position price may leak into Jan 3."""
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_position("10", "999")
        self.add_close(JAN_4, "150")

        self.run_ok("--date", "2026-01-03")

        self.assertEqual(self.snapshot(JAN_3)[1], 1000)  # Jan 2 execution price
        self.assertIn("AAA", self.job_log()[1])  # the fallback is reported, not silent

    def test_historical_run_leaves_live_positions_untouched(self):
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_position("10", "175", avg_cost="100")
        self.add_close(JAN_3, "120")
        before = self.all_positions()

        self.run_ok("--date", "2026-01-03")

        self.assertEqual(self.all_positions(), before)

    def test_hedge_is_marked_at_latest_recorded_execution_not_trade_id(self):
        """Same-day fills are ordered by when they were recorded. The random
        trade_id alone would pick the 5.00 fill here."""
        self.add_trade(JAN_2, "buy", "2", "5", ticker="SPY_PUT", sleeve="hedge",
                       trade_id="trade-z", recorded_at=datetime(2026, 1, 2, 15, 0))
        self.add_trade(JAN_2, "buy", "1", "6", ticker="SPY_PUT", sleeve="hedge",
                       trade_id="trade-a", recorded_at=datetime(2026, 1, 2, 16, 0))
        self.add_position("3", "6", ticker="SPY_PUT", sleeve="hedge")

        self.run_ok("--date", "2026-01-03")

        nav, long_value, hedge_value, cash = self.snapshot(JAN_3)[:4]
        self.assertEqual((long_value, hedge_value, cash), (0, 18, 9984))
        self.assertEqual(nav, cash + long_value + hedge_value)

    def test_oversold_history_fails_without_writing_a_snapshot(self):
        """Backdating a sale before its purchase makes Jan 3 impossible."""
        self.add_trade(JAN_4, "buy", "10", "100")
        self.add_trade(JAN_3, "sell", "10", "110")

        code, _, err = self.run_script("--date", "2026-01-05")

        self.assertEqual(code, 1)
        self.assertIn("AAA", err)
        self.assertEqual(self.all_snapshots(), [])
        self.assertEqual(self.job_log()[0], "failed")

    def test_warns_when_later_snapshots_now_have_stale_returns(self):
        self.run_ok("--date", "2026-01-04")
        self.assertIn("--rebuild --from 2026-01-03", self.run_ok("--date", "2026-01-03"))


class TestCurrentDaySnapshot(SnapshotTestCase):
    def test_today_still_marks_live_long_positions_only(self):
        today = date.today()
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_trade(JAN_2, "buy", "1", "50", ticker="VIX", sleeve="hedge")
        self.add_position("10", "100")
        self.add_position("1", "50", ticker="VIX", sleeve="hedge")
        self.add_close(today, "130")

        self.run_ok()

        self.assertEqual(self.snapshot(today)[:4], (10300, 1300, 50, 8950))
        marks = self.query("SELECT ticker, current_price, market_value, unrealized_pnl"
                           " FROM positions ORDER BY ticker")
        self.assertEqual(marks, [("AAA", 130, 1300, 300), ("VIX", 50, 50, 0)])

    def test_reports_live_positions_that_disagree_with_the_ledger(self):
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_position("7", "100")
        self.add_close(date.today(), "100")

        self.run_ok()

        self.assertIn("positions has 7", self.job_log()[1])


class TestRebuild(SnapshotTestCase):
    def _seed_corrupted_history(self):
        """A correct ledger whose stored snapshots were computed wrongly."""
        self.add_trade(JAN_2, "buy", "10", "100")
        self.add_trade(JAN_4, "sell", "10", "150")
        self.add_close(JAN_2, "100")
        self.add_close(JAN_3, "120")
        for day in (JAN_4, JAN_2, JAN_3):  # deliberately not chronological
            self.execute("INSERT INTO portfolio_snapshots (snapshot_date, total_nav) VALUES (%s, %s)",
                         day, Decimal("77777"))

    def test_corrects_nav_and_chained_daily_returns_and_is_idempotent(self):
        self._seed_corrupted_history()
        self.add_position("3", "42", ticker="LIVE")
        positions_before = self.all_positions()

        self.run_ok("--rebuild")

        first = self.all_snapshots()
        self.assertEqual([row[0] for row in first], [JAN_2, JAN_3, JAN_4])  # no dates invented
        self.assertEqual([self.snapshot(d)[0] for d in (JAN_2, JAN_3, JAN_4)], [10000, 10200, 10500])
        self.assertEqual([self.snapshot(d)[4] for d in (JAN_2, JAN_3, JAN_4)], [0, 200, 300])
        self.assertAlmostEqual(self.snapshot(JAN_3)[5], 2.0)
        self.assertAlmostEqual(self.snapshot(JAN_4)[5], 300 / 10200 * 100)
        self.assertAlmostEqual(self.snapshot(JAN_4)[6], 5.0)
        self.assertEqual(self.all_positions(), positions_before)

        self.run_script("--rebuild")
        self.assertEqual(self.all_snapshots(), first)

    def test_from_date_leaves_earlier_snapshots_alone(self):
        self._seed_corrupted_history()

        self.run_ok("--rebuild", "--from", "2026-01-03")

        self.assertEqual(self.snapshot_nav(JAN_2), 77777)
        self.assertEqual(self.snapshot(JAN_3)[4], 10200 - 77777)  # chained off the stored row
        self.assertEqual(self.snapshot(JAN_4)[4], 300)

    def snapshot_nav(self, day):
        return self.query("SELECT total_nav FROM portfolio_snapshots WHERE snapshot_date = %s", day)[0][0]

    def test_failure_part_way_rolls_back_every_date(self):
        self._seed_corrupted_history()
        self.add_trade(JAN_4, "sell", "1", "150")  # oversold from Jan 4 onwards
        before = self.all_snapshots()

        code, _, err = self.run_script("--rebuild")

        self.assertEqual(code, 1)
        self.assertIn("2026-01-04", err)
        self.assertEqual(self.all_snapshots(), before)  # Jan 2 and Jan 3 were not kept
        self.assertEqual(self.job_log()[0], "failed")


class TestDateValidation(SnapshotTestCase):
    def test_rejects_unusable_date_arguments_without_writing(self):
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        for argv in (
            ["--date", "2025-12-31"],                              # before the fund started
            ["--date", tomorrow],
            ["--rebuild", "--from", "2025-12-31"],
            ["--rebuild", "--from", tomorrow],
            ["--date", "2026-01-03", "--rebuild"],                 # ambiguous
            ["--from", "2026-01-03"],                              # only meaningful with --rebuild
            ["--date", "not-a-date"],
        ):
            with self.subTest(argv=argv):
                code, _, err = self.run_script(*argv)
                self.assertNotEqual(code, 0)
                self.assertTrue(err)
                self.assertEqual(self.all_snapshots(), [])


if __name__ == "__main__":
    unittest.main()
