#!/usr/bin/env python3
"""
Wheel strategy screener — ranks watchlist tickers as CSP candidates across
near (W = weekly) and far (M = monthly) tenors, side by side.

Also computes per-row collateral and FIT flags relative to available capital,
and prints a simultaneous-wheel capital summary that mirrors wheel.py's
buying-power guard.

READ-ONLY: never places orders.

Usage:  python screen.py
        SCREEN_CAPITAL=15000 python screen.py
        SCREEN_BP_FROM_ACCOUNT=true python screen.py
Output: focused table on stdout  +  screen_results.csv  +  logs/screen.log
        iv_history.json updated with today's ATM IV per (ticker, tenor).
"""
from __future__ import annotations

import csv
import json
import logging
import logging.handlers
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame

import config
from selection import (
    fetch_chain,
    find_contract,
    get_all_expirations,
    select_expiry,
    select_far_monthly,
    underlying_price,
    # Shared realized-HV + IV-rank cache helpers (moved to selection.py; the
    # bot's vol gates use the same code — single source of truth).
    compute_hv as _compute_hv,
    load_iv_history as _load_iv_history,
    save_iv_history as _save_iv_history,
    append_today_iv as _append_today_iv,
    iv_rank as _iv_rank,
    # Earnings calendar (shared single source of truth)
    next_earnings_date as _next_earnings_date,
    EARNINGS_EXEMPT as _EARNINGS_EXEMPT,
)

# ── Logging ───────────────────────────────────────────────────────────────────
_LOG_DIR = Path("logs")
_LOG_DIR.mkdir(exist_ok=True)

log = logging.getLogger("screen")
log.setLevel(logging.DEBUG)
_fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s")

_ch = logging.StreamHandler()
_ch.setLevel(logging.INFO)
_ch.setFormatter(_fmt)
log.addHandler(_ch)

_fh = logging.handlers.RotatingFileHandler(
    _LOG_DIR / "screen.log", maxBytes=1_000_000, backupCount=5
)
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(_fmt)
log.addHandler(_fh)

# Route selection logs through screen's handlers
_sel_log = logging.getLogger("selection")
_sel_log.setLevel(logging.DEBUG)
_sel_log.addHandler(_ch)
_sel_log.addHandler(_fh)
_sel_log.propagate = False

for _lib in ("httpx", "httpcore", "urllib3"):
    logging.getLogger(_lib).setLevel(logging.WARNING)


# IV-history cache + realized-HV helpers now live in selection.py and are
# imported above as _load_iv_history / _save_iv_history / _append_today_iv /
# _iv_rank / _compute_hv. Call sites below are unchanged.


# ── Capital fetch ─────────────────────────────────────────────────────────────
def _fetch_screen_capital() -> tuple[float, str]:
    """
    Return (capital, source_description).
    Tries the live account when SCREEN_BP_FROM_ACCOUNT=True; falls back safely.
    """
    if config.SCREEN_BP_FROM_ACCOUNT:
        try:
            from alpaca.trading.client import TradingClient
            tc = TradingClient(
                api_key=config.ALPACA_API_KEY,
                secret_key=config.ALPACA_SECRET_KEY,
                paper=config.PAPER,
            )
            acct = tc.get_account()
            bp = getattr(acct, "options_buying_power", None)
            if bp is not None and float(bp) > 0:
                val = float(bp)
                log.info("Screen capital from account.options_buying_power: $%.2f", val)
                return val, "live account options_buying_power"
            bp = getattr(acct, "buying_power", None)
            if bp is not None and float(bp) > 0:
                val = float(bp)
                log.info("Screen capital from account.buying_power: $%.2f", val)
                return val, "live account buying_power"
            log.warning(
                "Account returned zero/None buying power; falling back to SCREEN_CAPITAL"
            )
        except Exception as e:
            log.warning(
                "Could not fetch account buying power (%s); using SCREEN_CAPITAL", e
            )
    return config.SCREEN_CAPITAL, "SCREEN_CAPITAL (config/env)"


# ── Data model ────────────────────────────────────────────────────────────────
@dataclass
class ScreenRow:
    ticker: str
    tenor: str = "W"              # "W" = near/weekly, "M" = far/monthly
    expiry: Optional[date] = None
    price: float = 0.0
    strike: float = 0.0
    dte: int = 0
    bid: float = 0.0
    ask: float = 0.0
    mid: float = 0.0
    spread_pct: float = 0.0
    iv: Optional[float] = None
    delta: Optional[float] = None
    iv_rank: Optional[float] = None
    iv_rank_days: int = 0
    hv: Optional[float] = None
    iv_hv: Optional[float] = None
    yield_hold: float = 0.0       # mid / strike  (raw, un-annualized)
    ann_yield_mid: float = 0.0    # (mid / strike) × (365 / DTE)
    ann_yield_bid: float = 0.0    # (bid / strike) × (365 / DTE) — capturable
    passes: bool = False
    fail_reasons: list[str] = field(default_factory=list)
    skip_reason: Optional[str] = None
    # ── Capital / collateral layer ────────────────────────────────────────────
    collateral: float = 0.0         # strike × 100 × NUM_CONTRACTS
    contracts_affordable: int = 0   # floor(capital / (strike × 100))
    fit: str = ""                   # "FITS" | "TIGHT" | "EXCEEDS" | ""
    # ── Earnings layer ─────────────────────────────────────────────────────────
    earnings_date: Optional[date] = None
    earnings_flag: str = ""         # "EARN-CLEAR" | "EARN-SOON" | "EARN-NA" | "ETF"


# ── Per-tenor evaluation ──────────────────────────────────────────────────────
def _earnings_flag_for(earnings, expiry: date) -> tuple[Optional[date], str]:
    """Map a next_earnings_date() result to (date_or_None, flag) for one expiry."""
    if earnings == _EARNINGS_EXEMPT:
        return None, "ETF"
    if earnings is None:
        return None, "EARN-NA"
    window_end = expiry + timedelta(days=config.EARNINGS_BUFFER_DAYS)
    if date.today() <= earnings <= window_end:
        return earnings, "EARN-SOON"
    return earnings, "EARN-CLEAR"


def _screen_one_tenor(
    ticker: str,
    tenor: str,
    expiry: date,
    oc: OptionHistoricalDataClient,
    iv_history: dict,
    price: float,
    hv: Optional[float],
    earnings=None,
) -> ScreenRow:
    row = ScreenRow(ticker=ticker, tenor=tenor, expiry=expiry, price=price)
    today = date.today()

    # Earnings annotation (per-tenor: flag is relative to THIS expiry+buffer)
    row.earnings_date, row.earnings_flag = _earnings_flag_for(earnings, expiry)

    chain = fetch_chain(oc, ticker, "put", expiry)
    if not chain:
        row.skip_reason = f"empty put chain ({expiry})"
        return row

    contract = find_contract(
        chain, "put",
        config.PUT_TARGET_DELTA, price, config.PUT_PCT_OTM,
    )
    if contract is None:
        row.skip_reason = f"no suitable put ({expiry})"
        return row

    # Quote data
    row.strike = contract.strike
    row.dte = max(1, (expiry - today).days)
    row.mid = contract.mid

    q = contract.snapshot.latest_quote
    if q:
        row.bid = float(q.bid_price or 0)
        row.ask = float(q.ask_price or 0)

    if row.mid > 0 and row.ask >= row.bid:
        row.spread_pct = (row.ask - row.bid) / row.mid

    # Greeks and IV
    row.iv = contract.snapshot.implied_volatility
    if contract.snapshot.greeks is not None:
        row.delta = contract.snapshot.greeks.delta

    # Filters
    fail_reasons: list[str] = []
    if config.SCREEN_MIN_PRICE > 0 and price < config.SCREEN_MIN_PRICE:
        fail_reasons.append(f"px<${config.SCREEN_MIN_PRICE:.2f}")
    if config.SCREEN_MAX_PRICE > 0 and price > config.SCREEN_MAX_PRICE:
        fail_reasons.append(f"px>${config.SCREEN_MAX_PRICE:.2f}")
    if row.bid < config.MIN_PREMIUM:
        fail_reasons.append(f"bid<${config.MIN_PREMIUM:.2f}")
    if row.spread_pct > config.MAX_SPREAD_PCT:
        fail_reasons.append(f"spr>{config.MAX_SPREAD_PCT * 100:.0f}%")

    # Vol metrics
    row.hv = hv
    if row.iv is not None and hv is not None and hv > 0:
        row.iv_hv = row.iv / hv

    # IV rank (per-tenor series)
    if row.iv is not None:
        _append_today_iv(iv_history, ticker, tenor, row.iv)
        row.iv_rank, row.iv_rank_days = _iv_rank(iv_history, ticker, tenor, row.iv)

    # Yields
    if row.strike > 0:
        row.yield_hold = row.mid / row.strike
        row.ann_yield_mid = row.yield_hold * (365.0 / row.dte)
        row.ann_yield_bid = (row.bid / row.strike) * (365.0 / row.dte)

    row.fail_reasons = fail_reasons
    row.passes = len(fail_reasons) == 0
    return row


def _screen_ticker(
    ticker: str,
    oc: OptionHistoricalDataClient,
    sc: StockHistoricalDataClient,
    iv_history: dict,
) -> list[ScreenRow]:
    """
    Screen one ticker for both tenors.
    Returns 1–2 ScreenRows (W always first, M appended when found).
    A single skip-row is returned if the stock price can't be read.
    """
    try:
        price = underlying_price(sc, ticker)
    except Exception as e:
        return [ScreenRow(ticker=ticker, tenor="W", skip_reason=f"price: {e}")]
    if price <= 0:
        return [ScreenRow(ticker=ticker, tenor="W", skip_reason="zero price")]

    hv = _compute_hv(sc, ticker)

    # Earnings date is per-ticker; computed once and shared across both tenors.
    earnings = _next_earnings_date(ticker)

    near_expiry = select_expiry(oc, ticker)
    if near_expiry is None:
        return [ScreenRow(ticker=ticker, tenor="W", skip_reason="no near expiry")]

    all_expiries = get_all_expirations(oc, ticker, max_days=90)
    far_expiry = select_far_monthly(all_expiries, near_expiry)

    if far_expiry is None:
        log.info("%s: no distinct far monthly — near only", ticker)
    else:
        log.info("%s: near=%s  far=%s", ticker, near_expiry, far_expiry)

    rows: list[ScreenRow] = []
    rows.append(_screen_one_tenor(ticker, "W", near_expiry, oc, iv_history, price, hv, earnings))
    if far_expiry is not None:
        rows.append(_screen_one_tenor(ticker, "M", far_expiry, oc, iv_history, price, hv, earnings))

    return rows


# ── Console table ─────────────────────────────────────────────────────────────
# Columns: TICKER TEN EXPIRY DTE STRIKE SPR% Y-BID% IV/HV COLLAT FIT EARN STATUS
_FMT = "{:<6}  {:>3}  {:>10}  {:>3}  {:>7}  {:>6}  {:>7}  {:>5}  {:>10}  {:>7}  {:>10}  {}"


def _earn_cell(r: ScreenRow) -> str:
    """Compact EARN column: flag, with the date appended for SOON/CLEAR."""
    if not r.earnings_flag:
        return "—"
    if r.earnings_date and r.earnings_flag in ("EARN-SOON", "EARN-CLEAR"):
        return f"{r.earnings_flag.replace('EARN-','')}·{r.earnings_date}"
    return r.earnings_flag


def _status(row: ScreenRow) -> str:
    if row.skip_reason:
        return f"SKIP ({row.skip_reason})"
    if row.passes:
        return "PASS"
    short = ",".join(
        r.replace("bid<$", "bid").replace("spr>", "spr").replace("px", "px")
        for r in row.fail_reasons
    )
    return f"FAIL({short})"


def _row_str(r: ScreenRow) -> str:
    collat_str = f"${r.collateral:,.0f}" if r.collateral > 0 else "—"
    fit_str    = r.fit if r.fit else "—"
    if r.skip_reason:
        return _FMT.format(
            r.ticker, r.tenor,
            str(r.expiry) if r.expiry else "—",
            "—", "—", "—", "—", "—",
            collat_str, fit_str, _earn_cell(r),
            _status(r),
        )
    return _FMT.format(
        r.ticker,
        r.tenor,
        str(r.expiry),
        r.dte,
        f"${r.strike:.2f}",
        f"{r.spread_pct * 100:.1f}%",
        f"{r.ann_yield_bid * 100:.1f}%",
        f"{r.iv_hv:.2f}" if r.iv_hv is not None else "—",
        collat_str,
        fit_str,
        _earn_cell(r),
        _status(r),
    )


def _comparison_note(rows: list[ScreenRow]) -> str:
    near = next((r for r in rows if r.tenor == "W"), None)
    far  = next((r for r in rows if r.tenor == "M"), None)

    if far is None:
        return "  (near only — no distinct far monthly listed for this chain)"

    if near is None or near.skip_reason or far.skip_reason:
        return ""

    spread_pp = (far.spread_pct - near.spread_pct) * 100
    yield_chg = (far.ann_yield_bid - near.ann_yield_bid) * 100
    s_sign = "+" if spread_pp >= 0 else ""
    y_sign = "+" if yield_chg >= 0 else ""
    return (
        f"  └─ M vs W: spread {s_sign}{spread_pp:.1f}pp  "
        f"capturable yield {y_sign}{yield_chg:.1f}%"
    )


def _print_table(
    ordered_tickers: list[str],
    grouped: dict[str, list[ScreenRow]],
) -> None:
    HDR = _FMT.format(
        "TICKER", "TEN", "EXPIRY", "DTE", "STRIKE",
        "SPR%", "Y-BID%", "IV/HV", "COLLAT", "FIT", "EARN", "STATUS",
    )
    SEP = _FMT.format(
        "------", "---", "----------", "---", "-------",
        "------", "-------", "-----", "----------", "-------", "----------", "------",
    )

    print()
    print(HDR)
    print(SEP)

    for ticker in ordered_tickers:
        rows = sorted(grouped[ticker], key=lambda r: (0 if r.tenor == "W" else 1))
        for row in rows:
            print(_row_str(row))
        print(_comparison_note(grouped[ticker]))
        print()

    print("Y-BID% = (bid/strike)×(365/DTE) — annualized capturable yield (conservative)")
    print("IV/HV  > 1.2 = options pricing more vol than stock realized (premium-rich)")
    print("COLLAT = strike×100×NUM_CONTRACTS  |  FIT: FITS/TIGHT/EXCEEDS vs capital")
    print("EARN: SOON·date = earnings within expiry(+buffer) | CLEAR·date | ETF (exempt) | EARN-NA (unknown)")
    if config.EARNINGS_FILTER_ENABLED:
        print("      earnings filter ON → EARN-SOON rows are sunk in ranking (soft fail), still shown")
    print("Full details (IV rank, mid yield, delta, HV) → screen_results.csv")


# ── Capital summary ───────────────────────────────────────────────────────────
def _print_capital_summary(
    capital: float,
    capital_source: str,
    ordered_tickers: list[str],
    grouped: dict[str, list[ScreenRow]],
) -> None:
    """
    Print available capital, per-position affordability, and a greedy
    simultaneous-wheel basket that mirrors wheel.py's remaining_bp logic.
    """
    tight_threshold = capital * config.SCREEN_TIGHT_PCT

    print()
    print("─" * 68)
    print("  CAPITAL SUMMARY")
    print(f"  Capital : ${capital:,.2f}  (source: {capital_source})")
    print(
        f"  TIGHT threshold : collateral > {config.SCREEN_TIGHT_PCT*100:.0f}% "
        f"of capital = ${tight_threshold:,.0f}"
    )
    print("─" * 68)

    # Build candidates: prefer the M (monthly) row per ticker, since the live
    # bot trades monthly tenor — the W row collateral is a different number.
    # Fall back to W only when no M row is PASS + affordable.
    # When the earnings filter is on, exclude EARN-SOON rows — the bot wouldn't
    # open them, so they don't belong in "what wheel.py would open today".
    def _earn_ok(r: ScreenRow) -> bool:
        return not (config.EARNINGS_FILTER_ENABLED and r.earnings_flag == "EARN-SOON")

    candidates: list[ScreenRow] = []
    for ticker in ordered_tickers:
        rows = grouped[ticker]
        m_ok = [
            r for r in rows
            if r.tenor == "M" and r.passes and not r.skip_reason
            and r.fit in ("FITS", "TIGHT") and _earn_ok(r)
        ]
        w_ok = [
            r for r in rows
            if r.tenor == "W" and r.passes and not r.skip_reason
            and r.fit in ("FITS", "TIGHT") and _earn_ok(r)
        ]
        pool = m_ok or w_ok      # M preferred; W as fallback
        if pool:
            best = max(pool, key=lambda r: r.ann_yield_bid)
            candidates.append(best)

    # Sort by ann_yield_bid descending
    candidates.sort(key=lambda r: r.ann_yield_bid, reverse=True)

    # Greedy fill
    basket: list[ScreenRow] = []
    remaining = capital
    for row in candidates:
        if row.collateral <= remaining:
            basket.append(row)
            remaining -= row.collateral

    if not basket:
        print(f"  No PASS + affordable positions found at ${capital:,.0f}.")
        print()
        return

    print(f"  Simultaneous wheel — greedy fill (mirrors wheel.py buying-power guard):")
    print()
    hdr = (
        f"  {'Ticker':<8} {'T':<2} {'Strike':>7} {'DTE':>4} "
        f"{'Collateral':>11} {'Y-bid%':>7} {'FIT':<7} {'BP remaining':>13}"
    )
    sep = (
        f"  {'─'*8} {'─'*2} {'─'*7} {'─'*4} "
        f"{'─'*11} {'─'*7} {'─'*7} {'─'*13}"
    )
    print(hdr)
    print(sep)

    running = capital
    for row in basket:
        running -= row.collateral
        print(
            f"  {row.ticker:<8} {row.tenor:<2} ${row.strike:>6.2f} "
            f"{row.dte:>4} ${row.collateral:>10,.0f} "
            f"{row.ann_yield_bid * 100:>6.1f}% {row.fit:<7} ${running:>12,.0f}"
        )

    total_committed = capital - remaining
    print(sep)
    print(f"  {'Total collateral committed':>44}: ${total_committed:>12,.0f}")
    print(f"  {'Idle cash':>44}: ${remaining:>12,.0f}")
    print()
    basket_tickers = [r.ticker for r in basket]
    print(
        f"  This basket is what wheel.py's BP guard would open today\n"
        f"  given UNDERLYINGS = {basket_tickers}.\n"
        f"  Total collateral ${total_committed:,.0f} <= capital ${capital:,.0f}  ✓"
    )
    print()


# ── CSV ───────────────────────────────────────────────────────────────────────
_CSV_FILE = Path("screen_results.csv")

_CSV_FIELDS = [
    "ticker", "tenor", "expiry", "price", "strike", "dte",
    "bid", "ask", "mid", "spread_pct",
    "iv_pct", "delta", "iv_rank_pct", "iv_rank_days",
    "hv_pct", "iv_hv",
    "yield_hold_pct", "ann_yield_mid_pct", "ann_yield_bid_pct",
    "collateral", "contracts_affordable", "fit",
    "earnings_date", "earnings_flag",
    "passes", "fail_reasons", "skip_reason",
]


def _write_csv(rows: list[ScreenRow]) -> None:
    def _f(v: Optional[float], mult: float = 1.0) -> str:
        return f"{v * mult:.4f}" if v is not None else ""

    with open(_CSV_FILE, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=_CSV_FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "ticker":               r.ticker,
                "tenor":                r.tenor,
                "expiry":               str(r.expiry) if r.expiry else "",
                "price":                f"{r.price:.4f}",
                "strike":               f"{r.strike:.2f}",
                "dte":                  r.dte,
                "bid":                  f"{r.bid:.4f}",
                "ask":                  f"{r.ask:.4f}",
                "mid":                  f"{r.mid:.4f}",
                "spread_pct":           _f(r.spread_pct, 100),
                "iv_pct":               _f(r.iv, 100),
                "delta":                _f(r.delta),
                "iv_rank_pct":          _f(r.iv_rank, 100),
                "iv_rank_days":         r.iv_rank_days,
                "hv_pct":               _f(r.hv, 100),
                "iv_hv":                _f(r.iv_hv),
                "yield_hold_pct":       _f(r.yield_hold, 100),
                "ann_yield_mid_pct":    _f(r.ann_yield_mid, 100),
                "ann_yield_bid_pct":    _f(r.ann_yield_bid, 100),
                "collateral":           f"{r.collateral:.2f}",
                "contracts_affordable": r.contracts_affordable,
                "fit":                  r.fit,
                "earnings_date":        str(r.earnings_date) if r.earnings_date else "",
                "earnings_flag":        r.earnings_flag,
                "passes":               r.passes,
                "fail_reasons":         "; ".join(r.fail_reasons),
                "skip_reason":          r.skip_reason or "",
            })
    log.info("Results written to %s", _CSV_FILE)


# ── Entry point ───────────────────────────────────────────────────────────────
def run() -> None:
    log.info("=" * 60)
    log.info(
        "Screener start (2-tenor)  watchlist=%s  paper=%s",
        config.WATCHLIST, config.PAPER,
    )

    # Fetch capital once — needed for FIT flags and capital summary
    capital, capital_source = _fetch_screen_capital()
    log.info(
        "Screen capital: $%.2f  (source: %s)  tight_pct=%.0f%%",
        capital, capital_source, config.SCREEN_TIGHT_PCT * 100,
    )

    oc = OptionHistoricalDataClient(
        api_key=config.ALPACA_API_KEY, secret_key=config.ALPACA_SECRET_KEY,
    )
    sc = StockHistoricalDataClient(
        api_key=config.ALPACA_API_KEY, secret_key=config.ALPACA_SECRET_KEY,
    )

    iv_history = _load_iv_history()
    all_rows: list[ScreenRow] = []

    for ticker in config.WATCHLIST:
        log.info("── Screening %s ──", ticker)
        try:
            rows = _screen_ticker(ticker, oc, sc, iv_history)
        except Exception as e:
            log.error("%s: unexpected error: %s", ticker, e)
            rows = [ScreenRow(ticker=ticker, tenor="W", skip_reason=f"unexpected: {e}")]
        all_rows.extend(rows)
        for r in rows:
            if r.skip_reason:
                log.warning("%s [%s] skipped: %s", ticker, r.tenor, r.skip_reason)
            else:
                log.info(
                    "%s [%s] px=%.2f  strike=%.2f  DTE=%d  "
                    "spr=%.0f%%  y-bid=%.1f%%  pass=%s",
                    ticker, r.tenor, r.price, r.strike, r.dte,
                    r.spread_pct * 100, r.ann_yield_bid * 100, r.passes,
                )

    _save_iv_history(iv_history)

    # ── Post-process: collateral + FIT per row ────────────────────────────────
    for row in all_rows:
        if row.strike > 0 and not row.skip_reason:
            row.collateral = row.strike * 100 * config.NUM_CONTRACTS
            row.contracts_affordable = max(0, int(capital // (row.strike * 100)))
            if row.collateral > capital:
                row.fit = "EXCEEDS"
            elif capital > 0 and row.collateral / capital > config.SCREEN_TIGHT_PCT:
                row.fit = "TIGHT"
            else:
                row.fit = "FITS"

    # ── Group by ticker ───────────────────────────────────────────────────────
    grouped: dict[str, list[ScreenRow]] = defaultdict(list)
    for row in all_rows:
        grouped[row.ticker].append(row)

    # ── Rank tickers ──────────────────────────────────────────────────────────
    # Priority:
    #   0: has a PASS + FITS/TIGHT (+ earnings-clear, if filter on) row — actionable
    #   1: has a PASS but ALL rows EXCEED capital (still shown, sunk below affordable)
    #   2: no PASS, but some affordable rows (FAIL/SKIP/EARN-SOON tickers)
    #   3: no PASS and everything EXCEEDS
    # When EARNINGS_FILTER_ENABLED, an EARN-SOON row is a soft FAIL: excluded from
    # tier 0 so the ticker sinks, but never hidden.
    def _earn_ok(r: ScreenRow) -> bool:
        return not (config.EARNINGS_FILTER_ENABLED and r.earnings_flag == "EARN-SOON")

    def _ticker_sort_key(t: str) -> tuple:
        t_rows = grouped[t]
        passing_affordable = [
            r for r in t_rows
            if r.passes and not r.skip_reason and r.fit in ("FITS", "TIGHT")
            and _earn_ok(r)
        ]
        if passing_affordable:
            return (0, -max(r.ann_yield_bid for r in passing_affordable))

        passing_any = [r for r in t_rows if r.passes and not r.skip_reason]
        if passing_any:
            return (1, -max(r.ann_yield_bid for r in passing_any))

        affordable_any = [
            r for r in t_rows
            if not r.skip_reason and r.fit in ("FITS", "TIGHT")
        ]
        if affordable_any:
            any_y = [r.ann_yield_bid for r in affordable_any]
            return (2, -(max(any_y) if any_y else 0.0))

        any_y_all = [r.ann_yield_bid for r in t_rows if not r.skip_reason]
        return (3, -(max(any_y_all) if any_y_all else 0.0))

    ordered = sorted(grouped.keys(), key=_ticker_sort_key)

    n_pass = sum(1 for r in all_rows if r.passes)
    n_fail = sum(1 for r in all_rows if not r.passes and not r.skip_reason)
    n_skip = sum(1 for r in all_rows if r.skip_reason)
    n_exceeds = sum(1 for r in all_rows if r.fit == "EXCEEDS")
    log.info(
        "Screen complete: %d PASS / %d FAIL / %d SKIP tenor-rows  "
        "(%d tickers)  %d EXCEEDS capital",
        n_pass, n_fail, n_skip, len(grouped), n_exceeds,
    )

    _print_table(ordered, grouped)

    _print_capital_summary(capital, capital_source, ordered, grouped)

    # CSV rows in display order (W then M within each ticker)
    csv_rows = [
        r
        for t in ordered
        for r in sorted(grouped[t], key=lambda r: (0 if r.tenor == "W" else 1))
    ]
    _write_csv(csv_rows)


if __name__ == "__main__":
    run()
