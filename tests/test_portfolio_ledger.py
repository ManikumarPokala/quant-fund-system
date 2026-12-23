import sys
import unittest
from datetime import date
from decimal import Decimal

sys.path.insert(0, ".")

from src.portfolio.ledger import (
    ClosePrice,
    Holding,
    LedgerError,
    PortfolioState,
    Trade,
    compute_returns,
    replay_trades,
    value_portfolio,
)

CAPITAL = Decimal("10000")
JAN_2, JAN_3, JAN_4 = date(2026, 1, 2), date(2026, 1, 3), date(2026, 1, 4)


def trade(day, side, quantity, price, ticker="AAA", sleeve="long", commission="0"):
    quantity, price = Decimal(quantity), Decimal(price)
    return Trade(day, ticker, side, sleeve, quantity, price, quantity * price, Decimal(commission))


class TestReplayTrades(unittest.TestCase):
    def test_no_trades_leaves_initial_capital_in_cash(self):
        self.assertEqual(replay_trades([], CAPITAL, JAN_2), PortfolioState(CAPITAL, {}))

    def test_buys_accumulate_and_partial_sale_reduces_holding(self):
        trades = [
            trade(JAN_2, "buy", "10", "100"),
            trade(JAN_3, "buy", "5", "120"),
            trade(JAN_4, "sell", "4", "130"),
        ]
        state = replay_trades(trades, CAPITAL, JAN_4)
        self.assertEqual(state.holdings, {("AAA", "long"): Holding(Decimal(11), Decimal(130))})
        self.assertEqual(state.cash, Decimal(10000 - 1000 - 600 + 520))

    def test_full_sale_closes_the_position(self):
        trades = [trade(JAN_2, "buy", "10", "100"), trade(JAN_3, "sell", "10", "110")]
        self.assertEqual(replay_trades(trades, CAPITAL, JAN_3), PortfolioState(Decimal(10100), {}))

    def test_float_residue_from_record_trade_counts_as_closed(self):
        trades = [trade(JAN_2, "buy", "0.3", "10"),
                  trade(JAN_3, "sell", "0.30000000000000004", "10")]
        self.assertEqual(replay_trades(trades, CAPITAL, JAN_3).holdings, {})

    def test_commissions_reduce_cash_on_both_sides_exactly(self):
        trades = [trade(JAN_2, "buy", "3", "33.10", commission="1.05"),
                  trade(JAN_3, "sell", "3", "33.10", commission="0.10")]
        self.assertEqual(replay_trades(trades, CAPITAL, JAN_3).cash, Decimal("9998.85"))

    def test_same_day_net_position_is_valid_whatever_the_recorded_order(self):
        buy, sell = trade(JAN_2, "buy", "10", "100"), trade(JAN_2, "sell", "4", "110")
        for trades in ([buy, sell], [sell, buy]):
            state = replay_trades(trades, CAPITAL, JAN_2)
            self.assertEqual(state.holdings[("AAA", "long")].quantity, 6)
            self.assertEqual(state.cash, 9440)

    def test_oversold_date_is_rejected_even_if_a_later_buy_covers_it(self):
        trades = [trade(JAN_4, "buy", "10", "100"), trade(JAN_3, "sell", "10", "110")]
        with self.assertRaisesRegex(LedgerError, "oversold by 10 at the end of 2026-01-03"):
            replay_trades(trades, CAPITAL, JAN_4)

    def test_sleeves_are_separate_books(self):
        """A long holding cannot cover a hedge sale of the same ticker."""
        trades = [trade(JAN_2, "buy", "10", "100", ticker="SPY"),
                  trade(JAN_3, "sell", "1", "100", ticker="SPY", sleeve="hedge")]
        with self.assertRaises(LedgerError):
            replay_trades(trades, CAPITAL, JAN_3)

    def test_incomplete_trade_is_rejected_not_guessed(self):
        incomplete = Trade(JAN_2, "AAA", "buy", "long", Decimal(1), Decimal(10), Decimal(10), None)
        with self.assertRaisesRegex(LedgerError, "incomplete"):
            replay_trades([incomplete], CAPITAL, JAN_2)


class TestValuePortfolio(unittest.TestCase):
    def setUp(self):
        self.state = PortfolioState(Decimal(8000), {
            ("AAA", "long"): Holding(Decimal(10), Decimal(100)),
            ("VIX", "hedge"): Holding(Decimal(20), Decimal(50)),
        })

    def test_nav_is_cash_plus_long_at_close_plus_hedge_at_execution_price(self):
        closes = {"AAA": ClosePrice(JAN_3, Decimal("120.5")), "VIX": ClosePrice(JAN_3, Decimal(1))}
        valuation = value_portfolio(self.state, closes, JAN_3)
        self.assertEqual((valuation.long_value, valuation.hedge_value), (Decimal(1205), Decimal(1000)))
        self.assertEqual(valuation.total_nav, Decimal(10205))
        self.assertEqual(valuation.warnings, [])

    def test_missing_close_uses_last_execution_price_and_warns(self):
        valuation = value_portfolio(self.state, {}, JAN_3)
        self.assertEqual(valuation.long_value, 1000)
        self.assertEqual(len(valuation.warnings), 1)
        self.assertIn("AAA: no close available", valuation.warnings[0])

    def test_old_close_is_used_but_reported_as_stale(self):
        valuation = value_portfolio(self.state, {"AAA": ClosePrice(date(2025, 12, 1), Decimal(90))}, JAN_3)
        self.assertEqual(valuation.long_value, 900)
        self.assertIn("stale", valuation.warnings[0])

    def test_close_after_the_valuation_date_is_refused(self):
        with self.assertRaisesRegex(LedgerError, "2026-01-04"):
            value_portfolio(self.state, {"AAA": ClosePrice(JAN_4, Decimal(150))}, JAN_3)


class TestComputeReturns(unittest.TestCase):
    def test_daily_return_uses_previous_nav_and_cumulative_uses_initial_capital(self):
        returns = compute_returns(Decimal(12000), Decimal(8000), CAPITAL)
        self.assertEqual((returns.daily_pnl, returns.daily_return_pct, returns.cumulative_return_pct),
                         (4000, 50, 20))

    def test_daily_return_is_undefined_after_zero_nav(self):
        self.assertIsNone(compute_returns(Decimal(100), Decimal(0), CAPITAL).daily_return_pct)


if __name__ == "__main__":
    unittest.main()
