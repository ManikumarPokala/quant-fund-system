"""
Compute portfolio_snapshots rows — Phase 7, DESIGN.md §6.5 / §13 Phase 7.

Run this once per trading day, after that day's trades (if any) have been
recorded via record_trade.py. It's the step that turns the raw trades
ledger into the single daily NAV number everything else (the Dashboard,
the Returns screen's trailing-horizon calculations) reads.

What it does for a snapshot date:
  1. Rebuilds cash and holdings by replaying the trades ledger from
     fund_metadata.initial_capital, using only trades dated on or before
     the snapshot date (src/portfolio/ledger.py). The `positions` table is
     deliberately NOT read for valuation: it holds today's state, so using
     it for a past date leaks later trades into that date's NAV.
  2. Values the long sleeve at the latest price_history close on or before
     the snapshot date, and the hedge sleeve at its last execution price.
  3. Upserts NAV = cash + long + hedge into portfolio_snapshots, with
     daily P&L/return against the prior snapshot (or initial_capital if
     this is the first one) and cumulative return since fund_start_date.
  4. Only when the snapshot date is today: re-marks the LONG sleeve's live
     `positions` rows (current_price/market_value/unrealized_pnl). A run
     for a past date, and --rebuild, never write to `positions`.

--rebuild recomputes the snapshots that already exist, oldest first, so
each daily return chains off a corrected prior NAV. Use it after
backdating a trade, or to repair rows written before point-in-time
valuation existed. It is one transaction: if any date fails, no date is
changed. It never adds or deletes snapshot dates.

KNOWN v1 LIMITATIONS (same explicit-open-item pattern as Phase 9's and
record_trade.py's addenda):
  - The HEDGE sleeve (VIX futures / SPY puts) has no wired-up daily
    settlement/premium re-marking path yet, so hedge_sleeve_value can go
    stale between hedge trades. Wire this to vix_futures_provider.py /
    options_provider.py once the hedge sleeve is actually holding a
    Phase 9 position (see run_hedge_sizing_cron.py's own limitations).
  - A long-sleeve ticker with no close on or before the snapshot date is
    valued at its last execution price rather than blocking the whole
    snapshot. That, and any close more than a week old, is logged as a
    JobRun note so it's visible, not silent.
  - Splits, dividends and capital contributions/withdrawals after
    inception are not in the trades ledger, so they are not reflected.

Usage:
    python scripts/compute_portfolio_snapshot.py
    python scripts/compute_portfolio_snapshot.py --date 2026-07-15
    python scripts/compute_portfolio_snapshot.py --rebuild
    python scripts/compute_portfolio_snapshot.py --rebuild --from 2026-07-15
"""

import argparse
import sys
from collections import Counter
from datetime import date

sys.path.insert(0, ".")

from dotenv import load_dotenv
load_dotenv()

from src.db import get_connection
from src.job_run import JobRun
from src.portfolio.ledger import (
    QUANTITY_TOLERANCE,
    ClosePrice,
    LedgerError,
    Trade,
    compute_returns,
    replay_trades,
    value_portfolio,
)


def _load_trades(cur, through):
    """Trades up to `through`, in the order they were recorded within a day.

    `trades` has no timestamp and trade_id is random, so the recording
    order comes from the job_runs row each trade links to.
    """
    cur.execute(
        """
        SELECT t.trade_date, t.ticker, t.side, t.sleeve, t.quantity, t.price,
               t.dollar_amount, t.commission_fees
        FROM trades t
        LEFT JOIN job_runs j ON j.run_id = t.run_id
        WHERE t.trade_date <= %s
        ORDER BY t.trade_date, j.start_time NULLS FIRST, t.trade_id
        """,
        (through,),
    )
    return [Trade(*row) for row in cur.fetchall()]


def _load_closes(cur, tickers, as_of):
    """Latest non-NULL close on or before `as_of` for each ticker that has one."""
    if not tickers:
        return {}
    placeholders = ", ".join(["%s"] * len(tickers))
    cur.execute(
        f"""
        SELECT p.ticker, p.date, p.close
        FROM price_history p
        JOIN (
            SELECT ticker, MAX(date) AS latest_date
            FROM price_history
            WHERE ticker IN ({placeholders}) AND date <= %s AND close IS NOT NULL
            GROUP BY ticker
        ) latest ON latest.ticker = p.ticker AND latest.latest_date = p.date
        """,
        (*tickers, as_of),
    )
    return {ticker: ClosePrice(price_date, close) for ticker, price_date, close in cur.fetchall()}


def _write_snapshot(cur, snapshot_date, trades, initial_capital):
    """Value the fund at `snapshot_date` and upsert its row."""
    state = replay_trades(trades, initial_capital, snapshot_date)
    long_tickers = sorted(ticker for ticker, sleeve in state.holdings if sleeve == "long")
    valuation = value_portfolio(state, _load_closes(cur, long_tickers, snapshot_date), snapshot_date)

    cur.execute(
        "SELECT total_nav FROM portfolio_snapshots WHERE snapshot_date < %s ORDER BY snapshot_date DESC LIMIT 1",
        (snapshot_date,),
    )
    prev_row = cur.fetchone()
    returns = compute_returns(valuation.total_nav, prev_row[0] if prev_row else initial_capital, initial_capital)

    cur.execute(
        """
        INSERT INTO portfolio_snapshots
            (snapshot_date, total_nav, long_sleeve_value, hedge_sleeve_value,
             cash_balance, daily_pnl, daily_return_pct, cumulative_return_pct)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (snapshot_date) DO UPDATE
            SET total_nav = EXCLUDED.total_nav,
                long_sleeve_value = EXCLUDED.long_sleeve_value,
                hedge_sleeve_value = EXCLUDED.hedge_sleeve_value,
                cash_balance = EXCLUDED.cash_balance,
                daily_pnl = EXCLUDED.daily_pnl,
                daily_return_pct = EXCLUDED.daily_return_pct,
                cumulative_return_pct = EXCLUDED.cumulative_return_pct
        """,
        (snapshot_date, valuation.total_nav, valuation.long_value, valuation.hedge_value,
         valuation.cash, returns.daily_pnl, returns.daily_return_pct, returns.cumulative_return_pct),
    )
    return state, valuation, returns


def _mark_live_long_positions(cur, today):
    """Re-mark the long sleeve's live rows. Rows without a close keep their price."""
    cur.execute("SELECT ticker, quantity, avg_cost_basis FROM positions WHERE sleeve = 'long'")
    positions = cur.fetchall()
    closes = _load_closes(cur, [ticker for ticker, _, _ in positions], today)
    for ticker, quantity, avg_cost_basis in positions:
        if ticker not in closes:
            continue
        price = closes[ticker].close
        cur.execute(
            """
            UPDATE positions
            SET current_price = %s, market_value = %s, unrealized_pnl = %s, last_updated = NOW()
            WHERE ticker = %s AND sleeve = 'long'
            """,
            (price, quantity * price, quantity * (price - avg_cost_basis), ticker),
        )


def _note_position_mismatches(cur, state, job):
    """Report live positions that disagree with the ledger NAV is built from."""
    cur.execute("SELECT ticker, sleeve, quantity FROM positions")
    live = {(ticker, sleeve): quantity for ticker, sleeve, quantity in cur.fetchall()}
    for key in sorted(live.keys() | state.holdings.keys()):
        ledger_quantity = state.holdings[key].quantity if key in state.holdings else 0
        if abs(live.get(key, 0) - ledger_quantity) > QUANTITY_TOLERANCE:
            job.note(f"{key[0]} ({key[1]}): positions has {live.get(key, 0)}, trades imply {ledger_quantity}")


def _format_snapshot(snapshot_date, valuation, returns):
    daily_pct = "n/a" if returns.daily_return_pct is None else f"{returns.daily_return_pct:.3f}%"
    return (
        f"Snapshot {snapshot_date}: NAV={valuation.total_nav:,.2f}  "
        f"daily_pnl={returns.daily_pnl:,.2f} ({daily_pct})  "
        f"cumulative={returns.cumulative_return_pct:.3f}%"
    )


def _snapshot_one_date(cur, snapshot_date, today, initial_capital, job):
    trades = _load_trades(cur, snapshot_date)
    state, valuation, returns = _write_snapshot(cur, snapshot_date, trades, initial_capital)
    if snapshot_date == today:
        _mark_live_long_positions(cur, today)
        _note_position_mismatches(cur, state, job)

    for warning in valuation.warnings:
        job.note(warning)
    job.note(
        f"NAV={valuation.total_nav:.2f} cash={valuation.cash:.2f} "
        f"long={valuation.long_value:.2f} hedge={valuation.hedge_value:.2f}"
    )
    lines = [_format_snapshot(snapshot_date, valuation, returns)]

    cur.execute("SELECT 1 FROM portfolio_snapshots WHERE snapshot_date > %s LIMIT 1", (snapshot_date,))
    if cur.fetchone():
        lines.append(
            f"NOTE: later snapshots exist and may now have stale values; "
            f"run --rebuild --from {snapshot_date} to refresh them."
        )
    return lines


def _rebuild_snapshots(cur, from_date, today, initial_capital, job):
    cur.execute(
        "SELECT snapshot_date FROM portfolio_snapshots WHERE snapshot_date >= %s AND snapshot_date <= %s"
        " ORDER BY snapshot_date",
        (from_date, today),
    )
    snapshot_dates = [row[0] for row in cur.fetchall()]
    trades = _load_trades(cur, today)

    lines = []
    warnings = Counter()
    for snapshot_date in snapshot_dates:
        _, valuation, returns = _write_snapshot(cur, snapshot_date, trades, initial_capital)
        lines.append(_format_snapshot(snapshot_date, valuation, returns))
        warnings.update(valuation.warnings)

    for warning, count in warnings.items():
        job.note(f"{warning} [{count} snapshot(s)]")
    job.note(f"rebuilt {len(snapshot_dates)} snapshot(s) from {from_date}")
    return lines + [f"Rebuilt {len(snapshot_dates)} snapshot(s)."]


def _parse_args():
    parser = argparse.ArgumentParser(description="Compute daily portfolio_snapshots rows (Phase 7).")
    parser.add_argument("--date", type=date.fromisoformat, help="Snapshot date, YYYY-MM-DD, defaults to today")
    parser.add_argument("--rebuild", action="store_true",
                        help="Recompute existing snapshots in date order instead of taking a new one")
    parser.add_argument("--from", dest="from_date", type=date.fromisoformat,
                        help="With --rebuild: first date to recompute, defaults to fund_start_date")
    args = parser.parse_args()
    if args.rebuild and args.date:
        parser.error("--date cannot be combined with --rebuild; use --from")
    if args.from_date and not args.rebuild:
        parser.error("--from requires --rebuild")
    return args


def main():
    args = _parse_args()
    today = date.today()

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT fund_start_date, initial_capital FROM fund_metadata WHERE id = 1")
            fund_row = cur.fetchone()
        if not fund_row or not fund_row[0] or not fund_row[1]:
            print(
                "ERROR: fund_metadata is not initialized. Run scripts/init_fund_metadata.py first.",
                file=sys.stderr,
            )
            sys.exit(1)
        fund_start_date, initial_capital = fund_row

        # A rebuild starts at fund inception unless told otherwise; a single snapshot is for today.
        target_date = (args.from_date or fund_start_date) if args.rebuild else (args.date or today)
        if target_date < fund_start_date:
            print(
                f"ERROR: {target_date} is before fund_start_date {fund_start_date}.",
                file=sys.stderr,
            )
            sys.exit(1)
        if target_date > today:
            print(f"ERROR: {target_date} is in the future.", file=sys.stderr)
            sys.exit(1)

        try:
            with JobRun(conn, stage="portfolio_snapshot", run_type="manual") as job:
                # One transaction: an error on any date rolls back all of them.
                with conn:
                    with conn.cursor() as cur:
                        if args.rebuild:
                            lines = _rebuild_snapshots(cur, target_date, today, initial_capital, job)
                        else:
                            lines = _snapshot_one_date(cur, target_date, today, initial_capital, job)
        except LedgerError as exc:
            print(f"ERROR: {exc}. No snapshots were changed.", file=sys.stderr)
            sys.exit(1)
        print("\n".join(lines))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
