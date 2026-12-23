# quant-fund-system — aitmai

Phase 0 build scaffold for the systematic $1,000,000 fund design in
[`DESIGN.md`](./DESIGN.md). See [`SETUP.md`](./SETUP.md) to get the Phase 0
milestone (GitHub Actions → Supabase, one row written to `job_runs`) running
end to end.

> ⚠️ Personal quant research and engineering project. Nothing here is
> financial or investment advice. See DESIGN.md §8.6 for the required
> backtest → paper-trade → small-pilot validation path before any real
> capital is deployed.

## What's in this scaffold

| Path | Purpose |
|---|---|
| `migrations/001_initial_schema.sql` | Every table from DESIGN.md §6, run once against Supabase |
| `migrations/002_phase1_ingestion.sql` | Phase 1 additions: provider selection, per-ticker provider audit, daily usage ledger |
| `migrations/003_sec_edgar_fundamentals.sql` | `universe.cik` column (for EDGAR lookups) + updated fundamentals budget config for the EDGAR provider swap |
| `scripts/test_connection.py` | Phase 0 milestone script — proves DB connectivity |
| `scripts/run_universe_sync.py` | Phase 1: index constituent diffing (S&P 500 / Russell 1000) → `universe` |
| `scripts/upload_manual_tickers.py` | Phase 1: manual ticker list upload → `universe` |
| `scripts/run_ingestion_cron.py` | Phase 1: daily price + fundamentals backfill/maintenance |
| `scripts/run_factor_scoring_cron.py` | Phase 2: weekly factor scoring → `factor_scores` |
| `scripts/init_fund_metadata.py` | Phase 7: one-time fund start date and initial capital |
| `scripts/record_trade.py` | Phase 7: record an executed trade → `trades`, `positions` |
| `scripts/compute_portfolio_snapshot.py` | Phase 7: point-in-time NAV → `portfolio_snapshots`; `--rebuild` recomputes history |
| `src/providers/` | Price providers (Tiingo, yfinance) behind a shared interface + automatic fallback; SEC EDGAR fundamentals client |
| `src/universe/` | Index constituent sources + diffing/upload/liquidity-filter logic |
| `src/ingestion/` | Backfill-then-maintenance orchestration + daily/rolling-30-day budget tracking |
| `src/scoring/` | Phase 2: bulk data fetch, momentum/low-vol/quality/value raw factors, sector-relative z-scoring |
| `src/portfolio/` | Phase 7: portfolio accounting (trade replay, valuation, returns), no database access |
| `.github/workflows/hello_world.yml` | Runs the Phase 0 milestone on GitHub Actions |
| `.github/workflows/keepalive.yml` | Monthly commit preventing GitHub's 60-day scheduled-workflow disable (fix #1) |
| `.github/workflows/price_ingestion_cron.yml` | Daily price ingestion cron (scheduled — validated, provider fallback + request pacing in place) |
| `.github/workflows/fundamentals_ingestion_cron.yml` | Fundamentals ingestion cron (manual-trigger-only until the SEC EDGAR provider is validated live) |
| `.github/workflows/universe_sync.yml` | Monthly universe reconciliation cron |
| `.github/workflows/factor_scoring_cron.yml` | Weekly factor scoring cron (manual-trigger-only until validated live) |
| `requirements.txt` | Pinned exact versions (fix #6 — reproducibility across a multi-week backtest) |
| `.env.example` | Every environment variable this system needs |
| `SETUP.md` | Step-by-step Phase 0 + Phase 1 instructions |
| `DESIGN.md` | The full design spec this scaffold implements |

## Architecture

Every stage is a separate script that reads and writes Postgres; stages
never call each other directly. Rounded boxes are tables.

```mermaid
flowchart TD
    subgraph Data
        U[Universe sync] --> universe(universe)
        universe --> I[Price + fundamentals ingestion]
        I --> prices(price_history)
        I --> fundamentals(fundamentals)
    end

    subgraph Signals
        F[Factor scoring] --> scores(factor_scores)
        scores --> M[ML ranking]
        M --> rankings(ml_rankings)
        rankings --> C[Correlation + sector filter]
        C --> shortlist(correlation_filtered_shortlist)
        shortlist --> R[Risk sizing]
        R --> picks(daily_picks)
    end

    subgraph Portfolio
        T[record_trade.py] --> trades(trades)
        T --> positions(positions)
        trades --> S[compute_portfolio_snapshot.py]
        S --> snapshots(portfolio_snapshots)
        S -. re-marks prices, today only .-> positions
    end

    prices --> F
    fundamentals --> F
    picks -. executed and confirmed by hand .-> T
    prices --> S
    positions --> C
    H[Hedge sizing] --> hedge(vol_hedge_state)
    snapshots --> G[Flask GUI]
    positions --> G
    picks --> G
    hedge --> G
```

Only the main data flows are shown. Every job also logs to `job_runs`.

## Price data providers

Both Tiingo and yfinance are built into the backend behind a shared
`PriceProvider` interface (`src/providers/`). `ingestion_config.active_provider`
in Postgres picks which is tried first; if it fails with a retryable error
(rate limit, timeout, empty/throttled response), ingestion automatically
falls back to the other one for that ticker and records which provider
actually served the data in `ingestion_state.last_provider_used`. A future
GUI toggle (Phase 8) only needs to write to `active_provider` — no other
code changes required.

Default: `yfinance` (no API key needed). Switch to Tiingo by setting
`TIINGO_API_KEY` and running:
```sql
UPDATE ingestion_config SET active_provider = 'tiingo' WHERE data_type = 'price';
```

## Fundamentals data provider

Fundamentals ingestion (`src/providers/sec_edgar_provider.py`) uses **SEC
EDGAR's free XBRL API** — no key, no plan tiers, ever. This replaced FMP
(2026-07-13) after FMP's free tier turned out to plan-gate `ratios`,
`key-metrics`, *and* `income-statement` for essentially every S&P 500
ticker, confirmed via live 402 responses.

The tradeoff: EDGAR hands you raw filed numbers (net income, total
liabilities, shares outstanding, etc.), not pre-computed ratios — ROE,
debt/equity, EV/EBITDA, and FCF yield are all computed from those raw
XBRL facts in code, with the same defensive multi-candidate-tag handling
used elsewhere in this codebase for exactly the reason XBRL tagging is
inconsistent company-to-company. Needs `universe.cik` (SEC's Central
Index Key), which is captured automatically during S&P 500 universe sync
from Wikipedia's constituents table — no separate lookup step required.

Set `SEC_EDGAR_USER_AGENT` in `.env` (a descriptive string identifying
who's making requests — SEC's fair-access policy, not optional; requests
without one commonly get a 403). No other configuration needed.

## Phase 2 — Factor Scoring

`src/scoring/` computes the four factors from DESIGN.md §3 Stage 2 —
momentum, low-volatility, quality, value — as raw z-scores written to
`factor_scores` (no fixed-weight composite; that's Stage 3's job).

Two design calls made 2026-07-13 that DESIGN.md itself doesn't specify:
- **Z-scoring is sector-relative**, not universe-wide (Quality within
  Tech compared to Tech, not to Utilities).
- **Missing data excludes a ticker from that factor** (NULL), never
  imputes a neutral/zero score — an imputed "average" would tell Stage
  3's model something false about a ticker we genuinely have no data on.

Every run prints a diagnostic: how many active tickers are missing each
factor, against the total active universe — not buried in a warning.

**Known gap, flagged not silently decided:** DESIGN.md specifies Quality
as "ROE, margin stability, debt/equity," but the `fundamentals` table
(built in Phase 1) has no margin-history column. `earnings_variance`
(trailing-4-quarter EPS stdev, already computed during ingestion) is
substituted as the stability component — a genuine proxy, not the same
metric. Also, `factor_scores.decile_rank` is left NULL: DESIGN.md's
fix #5 removed the fixed-weight composite this column was presumably
built around, and no per-factor decile meaning is specified anywhere.

## Phase 7 — Portfolio snapshots

`scripts/compute_portfolio_snapshot.py` writes one `portfolio_snapshots` row
per date. The dashboard's NAV and the Returns screen both read that table.

### How a date is valued

`trades` is the permanent ledger. `positions` is only the current state, so
it is never used to value the fund:

1. Replay trades dated **on or before** the snapshot date, starting from
   `fund_metadata.initial_capital`. Buys reduce cash by amount plus
   commission; sells add amount minus commission.
2. Value long holdings at the latest `price_history.close` **on or before**
   the snapshot date, and hedge holdings at their last execution price.
3. `NAV = cash + long sleeve + hedge sleeve`. Daily return is measured
   against the previous stored snapshot, cumulative return against initial
   capital.

Trades or prices dated later therefore cannot change an earlier NAV. The
calculations are in `src/portfolio/ledger.py`, use `Decimal` throughout and
are not rounded.

| Situation | Behaviour |
|---|---|
| No close on or before the date | Uses the last execution price up to that date and logs a note in `job_runs` |
| Latest close is more than 7 days old | Uses it and logs a note |
| More sold than held at the end of any day | Stops with an error; nothing is written |
| Trade with a missing amount | Stops with an error; nothing is written |
| Live `positions` quantities disagree with `trades` | Today's run logs a note |

### Usage

```bash
python scripts/compute_portfolio_snapshot.py                              # today
python scripts/compute_portfolio_snapshot.py --date 2026-07-15            # one past date
python scripts/compute_portfolio_snapshot.py --rebuild                    # all existing snapshots
python scripts/compute_portfolio_snapshot.py --rebuild --from 2026-07-15  # that date onwards
```

Today's run also re-marks the long sleeve's prices in `positions`. Runs for
past dates, and `--rebuild`, never write to `positions`. Dates before the
fund started or in the future are rejected.

### Rebuilding history

Run `--rebuild` after recording a backdated trade or correcting past prices.
Also run it once if any snapshots were stored before point-in-time valuation
was added, because those rows may include later trades.

- Existing snapshots are recomputed oldest first, so each daily return uses
  a corrected previous NAV. Missing dates are not created.
- It is a single transaction: if one date fails, none are changed.
- Running it again on the same data gives the same result.
- With `--from`, the first daily return uses the stored snapshot before that
  date, so start early enough to cover every incorrect row.

### Example

Initial capital $10,000, no commissions:

| Date | Event |
|---|---|
| Jan 2 | Buy 10 shares at $100 |
| Jan 3 | Close at $120 |
| Jan 4 | Sell 10 shares at $150 |

Recomputing the January 3 snapshot after the January 4 sale:

| | Cash | Long sleeve | NAV |
|---|---|---|---|
| Before (current positions, all trades) | $10,500 | $0 | $10,500 |
| Now (trades and prices up to Jan 3) | $9,000 | $1,200 | **$10,200** |

To reproduce it:

```bash
python -m pytest -q tests/test_compute_portfolio_snapshot.py -k later_sale
```

### Known limitations

- Hedge positions are not marked to market between trades, and contract
  multipliers are not applied. This matches how `record_trade.py` stores them.
- Splits, dividends, mergers, and capital added or withdrawn after inception
  are not modelled. Price providers can restate past closes after a split
  while `trades` keeps the original share count, which would distort NAV.
- Prices are point-in-time by date, not by revision: if a past close is
  corrected in `price_history`, a rebuild uses the corrected value.
- Trades have a date but no time, so overselling is checked at the end of
  each day.

## Testing

```bash
pip install pytest
python -m pytest -q
```

The suite needs no network, credentials or database server. The snapshot
tests run the script's SQL against in-memory SQLite. To run only those:

```bash
python -m pytest -q tests/test_portfolio_ledger.py tests/test_compute_portfolio_snapshot.py
```

## Build sequence

Phases follow DESIGN.md §13, each with its own milestone before moving to the
next. Phases 0–2 are described above. Scripts also exist for ML ranking,
correlation filtering, risk sizing, trade tracking, hedge sizing and the GUI.
Stage 6 portfolio risk aggregation, exit rules and the backtest engine are
not built yet. Several workflows are manual-trigger-only until validated
live; check `.github/workflows/` before enabling a schedule.

## Security notes (this repo is public)

- Every credential lives in GitHub Secrets — never in code, workflow YAML, or
  anything committed. Workflow run logs are public.
- No fetched market data is ever written into this repository. `.gitignore`
  blocks common data-cache paths defensively, but the real guarantee is
  architectural: no script here writes fetched data anywhere under this
  directory. All of it goes to Supabase.
- Strategy parameters (factor weights, thresholds, exit rules) are visible in
  this repo. That's a deliberate, accepted trade-off for zero-cost compute —
  see DESIGN.md §12.

## License

MIT © 2026 aitmai
