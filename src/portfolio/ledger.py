"""
Point-in-time portfolio accounting — Phase 7, DESIGN.md §6.5.

Pure calculations, no database access: given the trade ledger and a date,
work out what the fund held, how much cash it had and what it was worth at
the end of that date. scripts/compute_portfolio_snapshot.py does the I/O.

The invariant everything here protects: adding a trade or price dated after
`as_of` never changes the valuation at `as_of`.

All arithmetic is Decimal, matching the NUMERIC columns it is read from and
written to; nothing is rounded along the way.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

# record_trade.py takes quantities as floats, so selling "everything" can
# leave a residue around 1e-16. Anything this small is a closed position.
QUANTITY_TOLERANCE = Decimal("1e-9")

# Long enough for any weekend plus holiday; an older close suggests a price
# feed that stopped (failed ingestion, delisting) and is worth reporting.
STALE_CLOSE_DAYS = 7


class LedgerError(ValueError):
    """The recorded history cannot be valued as it stands."""


@dataclass(frozen=True)
class Trade:
    trade_date: date
    ticker: str
    side: str
    sleeve: str
    quantity: Decimal
    price: Decimal
    dollar_amount: Decimal
    commission_fees: Decimal


@dataclass(frozen=True)
class Holding:
    quantity: Decimal
    last_trade_price: Decimal


@dataclass(frozen=True)
class ClosePrice:
    date: date
    close: Decimal


HoldingKey = Tuple[str, str]  # (ticker, sleeve), same key as the positions table


@dataclass(frozen=True)
class PortfolioState:
    cash: Decimal
    holdings: Dict[HoldingKey, Holding]


@dataclass(frozen=True)
class Valuation:
    cash: Decimal
    long_value: Decimal
    hedge_value: Decimal
    warnings: List[str]

    @property
    def total_nav(self) -> Decimal:
        return self.cash + self.long_value + self.hedge_value


@dataclass(frozen=True)
class Returns:
    daily_pnl: Decimal
    daily_return_pct: Optional[Decimal]
    cumulative_return_pct: Decimal


def _check_trade(trade: Trade) -> None:
    """Refuse incomplete rows: every trades column involved is nullable, and
    guessing a missing amount would misstate NAV on every later date."""
    amounts = (trade.quantity, trade.price, trade.dollar_amount, trade.commission_fees)
    if (
        trade.side not in ("buy", "sell")
        or trade.sleeve not in ("long", "hedge")
        or any(amount is None for amount in amounts)
        or trade.quantity <= 0
    ):
        raise LedgerError(f"incomplete or invalid trade in ledger: {trade}")


def replay_trades(trades: Iterable[Trade], initial_capital: Decimal, as_of: date) -> PortfolioState:
    """Cash and holdings at the end of `as_of`; later trades are ignored.

    Trades sharing a date must arrive in the order they were recorded, since
    the last one sets `last_trade_price`. Dates themselves may be unordered.

    Oversells are checked once per day rather than per trade: trades carry a
    date but no time, so only end-of-day holdings are known for certain.
    """
    cash = initial_capital
    holdings: Dict[HoldingKey, Holding] = {}
    eligible = sorted((t for t in trades if t.trade_date <= as_of), key=lambda t: t.trade_date)

    for trade_date, day_trades in groupby(eligible, key=lambda t: t.trade_date):
        for trade in day_trades:
            _check_trade(trade)
            key = (trade.ticker, trade.sleeve)
            held = holdings[key].quantity if key in holdings else Decimal(0)
            if trade.side == "buy":
                cash -= trade.dollar_amount + trade.commission_fees
                held += trade.quantity
            else:
                cash += trade.dollar_amount - trade.commission_fees
                held -= trade.quantity
            holdings[key] = Holding(held, trade.price)

        for (ticker, sleeve), holding in list(holdings.items()):
            if holding.quantity < -QUANTITY_TOLERANCE:
                raise LedgerError(
                    f"{ticker} ({sleeve}) is oversold by {-holding.quantity} at the end of "
                    f"{trade_date}; short positions are not supported, check the trade dates"
                )
            if holding.quantity <= QUANTITY_TOLERANCE:
                del holdings[(ticker, sleeve)]

    return PortfolioState(cash, holdings)


def value_portfolio(state: PortfolioState, closes: Mapping[str, ClosePrice], as_of: date) -> Valuation:
    """Value `state` using `closes`, the latest close per ticker up to `as_of`.

    Long holdings use the market close. Without one they fall back to their
    last execution price, which is also dated on or before `as_of`, and the
    fallback is reported in `warnings`. Hedge holdings always use their last
    execution price: no hedge settlement prices are stored yet.
    """
    values = {"long": Decimal(0), "hedge": Decimal(0)}
    warnings = []

    for (ticker, sleeve), holding in sorted(state.holdings.items()):
        price = holding.last_trade_price
        if sleeve == "long":
            mark = closes.get(ticker)
            if mark is None:
                warnings.append(f"{ticker}: no close available, used last execution price {price}")
            elif mark.date > as_of:
                raise LedgerError(f"{ticker}: close dated {mark.date} cannot value a {as_of} portfolio")
            else:
                price = mark.close
                if (as_of - mark.date).days > STALE_CLOSE_DAYS:
                    warnings.append(f"{ticker}: latest close is stale ({mark.date})")
        values[sleeve] += holding.quantity * price

    return Valuation(state.cash, values["long"], values["hedge"], warnings)


def compute_returns(total_nav: Decimal, previous_nav: Decimal, initial_capital: Decimal) -> Returns:
    """Returns in percent. The daily return is undefined (None) from a zero NAV."""
    daily_pnl = total_nav - previous_nav
    return Returns(
        daily_pnl=daily_pnl,
        daily_return_pct=daily_pnl / previous_nav * 100 if previous_nav else None,
        cumulative_return_pct=(total_nav - initial_capital) / initial_capital * 100,
    )
