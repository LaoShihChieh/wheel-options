# Wheel Options Bot — Project State

_Last updated: 2026-05-31_

A cash-secured-put / covered-call "wheel" bot for Alpaca, plus a screener and a
historical backtester. Paper mode and `DRY_RUN` are ON by default; nothing has
traded live.

---

## Files — what each does

### `config.py`
Central config, all env-driven (loaded from `.env` at import). Defines broker
keys, `PAPER`, strategy params (`TENOR`, `MONTHLY_MIN_DTE`, `UNDERLYINGS`,
delta/`%OTM` targets, `NUM_CONTRACTS`), the covered-call basis floor
(`ALLOW_CALLS_BELOW_BASIS`, `MAX_BASIS_LOSS_PCT`), risk filters (`MIN_PREMIUM`,
`MAX_SPREAD_PCT`), `DRY_RUN`, and the screener block (`WATCHLIST` from
`watchlist.txt`, `SCREEN_CAPITAL`, `SCREEN_TIGHT_PCT`, `SCREEN_BP_FROM_ACCOUNT`).

### `selection.py`
Shared, order-free contract-selection helpers used by `wheel.py`, `screen.py`,
and `backtest.py`. OCC symbol parse/build, `calc_mid`, `underlying_price`,
`fetch_chain`, `find_contract` (delta-primary, `%OTM` fallback when greeks are
absent), and the monthly/weekly expiry helpers (`_third_friday`,
`list_monthly_expiries`, `select_monthly`, `select_expiry`, `select_far_monthly`).
Also the single home for the realized-HV + IV-rank cache helpers
(`compute_hv`, `load_iv_history`, `iv_rank`, …) that both the screener and the
bot's vol gates use — one implementation, no duplication. Never places orders.

### `wheel.py`
The live bot. Per-symbol state machine over `UNDERLYINGS`:
`CASH → sell CSP`, `SHORT_PUT → hold`, `LONG_SHARES → sell covered call`,
`COVERED → hold`. Branches expiry selection on `TENOR`. Enforces a one-time
**buying-power guard** (`remaining_bp`, decremented per CSP collateral, also in
DRY_RUN). Put entry (CSP only) passes through the optional **volatility gates**
(`IV_HV_MIN`, `IV_RANK_MIN`) before ordering — default OFF, fail-open. Covered-call
leg respects the **basis floor** (`ALLOW_CALLS_BELOW_BASIS` / `MAX_BASIS_LOSS_PCT`)
with a loud below-basis WARNING. Persists per-symbol state to `wheel_state.json`
via `state_store.py`, detects state transitions, and writes assignment /
call-away transitions to `logs/transitions.log` (append-only). One symbol
failing never stops the others.

### `state_store.py`
JSON persistence for per-symbol wheel state across runs (`wheel_state.json`).
Never crashes on a missing/corrupt file. Backs the transition detection in
`wheel.py`.

### `screen.py`
Read-only screener. Ranks `WATCHLIST` tickers as CSP candidates across **weekly
(W)** and **monthly (M)** tenors side by side. Computes per-row collateral
(`strike × 100 × NUM_CONTRACTS`) and a **FIT** flag (`FITS` / `TIGHT` /
`EXCEEDS`) against `SCREEN_CAPITAL`, sinks `EXCEEDS` below affordable names, and
prints a greedy **simultaneous-wheel basket** that mirrors `wheel.py`'s
buying-power guard. Writes `screen_results.csv`; updates `iv_history.json`.
Never places orders.

### `backtest.py`
Pure historical simulation (never touches `TradingClient`). `BACKTEST_TENOR ∈
{weekly, monthly, compare}`. Reuses selection/settlement/MTM logic; only expiry
selection and re-entry cadence differ by tenor. Fills use `bar_close × (1 −
HIST_SPREAD_HAIRCUT) − SLIPPAGE_TICKS` (historical bid/ask unavailable).
Honest coverage reporting: per-tenor cycle counts, `no_bar_data` skip rates, and
LOUD warnings when weekly coverage is too thin to trust. `compare` prints a
3-column WEEKLY | MONTHLY | BUY-AND-HOLD table plus per-symbol verdicts, and
writes `bt_{weekly,monthly}_*.csv`. Honors `IV_HV_MIN` on put entry (using
BS-implied IV — see the gates section) and reports cycles-gated-out /
premium-forgone; `IV_RANK_MIN` is logged as not-backtestable.

---

## Current `.env` settings

```
ALPACA_PAPER=true
UNDERLYINGS=F VALE XLF          # bot trades these (from screener basket, M-row, $10k)
TENOR=monthly
ALLOW_CALLS_BELOW_BASIS=false   # floor ON: hold assigned names, don't sell below cost
```

Values **not** in `.env`, so running on `config.py` defaults:

| Setting | Effective value | Source |
|---|---|---|
| `DRY_RUN` | `true` | default (not set) |
| `PUT_TARGET_DELTA` | **0.20** | default (lowered from 0.30 to take less assignment risk) |
| `CALL_TARGET_DELTA` | 0.30 | default (kept higher — call-away is the good exit) |
| `MONTHLY_MIN_DTE` | 14 | default |
| `MAX_BASIS_LOSS_PCT` | 0.0 (disabled) | default |
| `MIN_PREMIUM` | 0.05 | default |
| `MAX_SPREAD_PCT` | 0.25 | default |
| `NUM_CONTRACTS` | 1 | default |
| `IV_HV_MIN` | 0.0 (disabled) | default |
| `IV_RANK_MIN` | 0 (disabled) | default |
| `IV_RANK_MIN_COVERAGE` | 20 | default |

> **`watchlist.txt` ≠ `UNDERLYINGS`.** `watchlist.txt` currently holds
> `ET, AAPL, F, FXI, XLF, IWM` and feeds the **screener only**. The **bot**
> trades `UNDERLYINGS=F VALE XLF` from `.env`.

### Volatility gates on put entry — IMPLEMENTED (default OFF)
Two independent, optional gates block opening a NEW cash-secured put when the
vol payoff is too low. Both default OFF, so default behavior is unchanged. They
gate **put entry only** — never covered calls. A new put must pass ALL enabled
gates; a gated cycle stays in CASH and is logged (normal data, not an error).
Inputs that can't be computed fail **OPEN** (allow + warn), never shut.

- **`IV_HV_MIN`** (default 0.0): require contract IV / realized HV ≥ threshold.
  Realized HV = `selection.compute_hv` (annualized stdev of ~252 daily
  log-returns) — shared with the screener.
- **`IV_RANK_MIN`** (default 0): require IV rank (0–100) ≥ threshold, read from
  `iv_history.json` (the cache the screener builds). Needs warmup.
- **`IV_RANK_MIN_COVERAGE`** (default 20): if the cache has fewer days than this
  for the symbol+tenor, the IV-rank gate is **skipped with a loud WARNING**
  (allow the trade) rather than blocking on an untrustworthy rank.

Shared helpers (`compute_hv`, `load_iv_history`, `iv_rank`, etc.) were moved from
`screen.py` into `selection.py` so `wheel.py` and `screen.py` use one
implementation (no duplication).

**Backtest parity:** `IV_HV_MIN` is wired into `backtest.py` put entry. The two
halves of the ratio have very different fidelity, and the code is explicit about
it:
- **Realized HV is exact** — computed from the historical daily closes the
  backtest already has (trailing ≤252 log-returns, as-of each decision day, no
  look-ahead).
- **IV is a documented approximation** — Alpaca has no historical option IV, so
  the backtest recovers it by **Black-Scholes inversion of each option's
  historical close** (r=0, European approx, no dividends). It is labeled
  "BS-implied IV" everywhere it appears, never presented as vendor IV.

The summary reports cycles-gated-out and premium-forgone per tenor.
**`IV_RANK_MIN` is NOT backtestable** (the forward-built `iv_history.json` cache
cannot be replayed) — when set, it is explicitly logged as skipped, never faked.

---

## Validated in dry-run / simulation

- **Wheel dry-run** (`DRY_RUN=true python3 wheel.py`, `UNDERLYINGS=F VALE XLF`):
  reads `UNDERLYINGS` from `.env`; all three select **monthly** tenor at the
  same OPEX expiry; BP guard decrements correctly across symbols; all three
  recorded `INITIAL STATE: CASH`. Contracts/strikes matched the screener's
  monthly basket.
- **Screener**: collateral uses the **selected put strike** (not spot);
  `AAPL` (~$30.7k) and `IWM` (~$28.7k) correctly flag **EXCEEDS** at $10k and
  sink below affordable names; simultaneous-wheel basket total ≤ capital; `ET`
  surfaced with its MLP/K-1 caveat.
- **Backtest weekly-vs-monthly compare** (`F, FXI, XLF`, 2024-02 →): shared-config
  assertion prints (only tenor differs); coverage report flags thin weekly data
  (F ~7%, FXI ~30%, XLF ~34% of Fridays) as UNRELIABLE before any weekly metric
  is read; monthly wins on risk-adjusted (Sharpe/Sortino) terms where coverage
  is usable.
- **Basis floor**: floor ON (default) vs OFF tested in backtest; below-basis
  sales and locked-in-loss accounting verified.
- **Vol gates** (dry-run): with both gates OFF, behavior is unchanged and no
  gate work runs. `IV_HV_MIN` logs its inputs (IV, HV, IV/HV) and skips with
  numbers when the ratio is below threshold. `IV_RANK_MIN` on a thin cache
  (coverage < `IV_RANK_MIN_COVERAGE`) warns and **allows** the trade rather than
  blocking. Backtest with `IV_HV_MIN` reports cycles-gated-out and
  premium-forgone per tenor and logs `IV_RANK_MIN` as not-backtestable.

> Note: the two `LIKELY PUT ASSIGNMENT` / `LIKELY CALL-AWAY` WARNING lines in
> `logs/transitions.log` (dated 2026-05-29) came from a **unit-test simulation**,
> not a live paper fill. No real assignment has occurred yet.

---

## Outstanding step (the one thing left)

**Flip `DRY_RUN=false` in paper and watch for the first real assignment.**

1. Set `DRY_RUN=false` in `.env` (keep `ALPACA_PAPER=true` — paper only).
2. Run `python3 wheel.py` on the monthly cadence so it sells real (paper) CSPs
   on `F, VALE, XLF`.
3. Watch `logs/transitions.log` for the first genuine
   **`SHORT_PUT → LONG_SHARES`** (`LIKELY PUT ASSIGNMENT`) line, then confirm the
   next run sells a covered call (`LONG_SHARES → COVERED`) and eventually
   **`COVERED → CASH`** (`LIKELY CALL-AWAY`) — i.e. the full wheel loop closes
   end-to-end on live paper fills rather than in simulation.

Everything is in place for this; it just hasn't been run with ordering enabled.
