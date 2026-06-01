#!/usr/bin/env python3
"""
backtest.py — wheel strategy backtester: weekly, monthly, or side-by-side compare.

Pure simulation over historical data. Never touches TradingClient.
Reuses selection.py parse_occ / _third_friday.

BACKTEST_TENOR in {weekly, monthly, compare}.  Default: compare.
  "compare" runs BOTH over identical params and prints a 3-column table.
  Only tenor differs; all other params are shared and the assertion is logged.

Key constraints:
  - Alpaca option history starts 2024-02-01; start is clamped there.
  - Historical greeks unavailable → strike selection uses %-OTM only.
  - Fill = bar_close × (1 − HIST_SPREAD_HAIRCUT) − SLIPPAGE_TICKS × tick.
  - Option bars fetched with 5-calendar-day lookback to handle zero-volume days.
  - Weekly no_bar_data skips are expected and more frequent than monthly.
  - Dividends omitted.

Usage:
    BACKTEST_SYMBOLS=F,VALE,XLF BACKTEST_START=2024-02-01 python backtest.py
    BACKTEST_TENOR=weekly  BACKTEST_SYMBOLS=F python backtest.py
    BACKTEST_TENOR=monthly BACKTEST_SYMBOLS=F python backtest.py
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import logging.handlers
import math
import os
import re
import statistics
import time as _time_mod
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import OptionBarsRequest, StockBarsRequest
from alpaca.data.timeframe import TimeFrame

import config
from selection import _third_friday, parse_occ

# ── Constants ─────────────────────────────────────────────────────────────────
ALPACA_OPTION_MIN_DATE = date(2024, 2, 1)
_OPT_BAR_LOOKBACK_DAYS = 5

# ── Backtest config (env-driven) ──────────────────────────────────────────────
def _env_date(key: str, default: date) -> date:
    val = os.getenv(key, "").strip()
    if val:
        try:
            return date.fromisoformat(val)
        except ValueError:
            pass
    return default

def _env_symbols() -> list[str]:
    val = os.getenv("BACKTEST_SYMBOLS", "").strip()
    if val:
        return [t for t in re.split(r"[,\s]+", val) if t]
    return list(config.UNDERLYINGS)

BT_START:   date       = _env_date("BACKTEST_START", ALPACA_OPTION_MIN_DATE)
BT_END:     date       = _env_date("BACKTEST_END",   date.today())
BT_SYMBOLS: list[str]  = _env_symbols()
BT_CAPITAL: float      = float(os.getenv("BACKTEST_CAPITAL",    "10000"))
FEE_PER_CONTRACT: float = float(os.getenv("FEE_PER_CONTRACT",   "0.03"))
SLIPPAGE_TICKS: int    = int(os.getenv("SLIPPAGE_TICKS",        "0"))
HIST_SPREAD_HAIRCUT: float = float(os.getenv("HIST_SPREAD_HAIRCUT", "0.10"))
_RETRY_DAYS: int = int(os.getenv("BT_RETRY_DAYS", "5"))   # monthly cadence

# ── Tenor config ──────────────────────────────────────────────────────────────
_VALID_TENORS = ("weekly", "monthly", "compare")
BACKTEST_TENOR: str = os.getenv("BACKTEST_TENOR", "compare").lower()
if BACKTEST_TENOR not in _VALID_TENORS:
    raise ValueError(f"BACKTEST_TENOR must be one of {_VALID_TENORS}, got {BACKTEST_TENOR!r}")

# Weekly: never pick DTE < this (prevents near-0DTE gamma-bomb contracts).
BT_WEEKLY_MIN_DTE: int = int(os.getenv("BT_WEEKLY_MIN_DTE", "3"))

# ── Logging ───────────────────────────────────────────────────────────────────
_LOG_DIR = Path("logs")
_LOG_DIR.mkdir(exist_ok=True)

log = logging.getLogger("backtest")
log.setLevel(logging.DEBUG)
_fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s")

_ch = logging.StreamHandler()
_ch.setLevel(logging.INFO)
_ch.setFormatter(_fmt)
log.addHandler(_ch)

_fh = logging.handlers.RotatingFileHandler(
    _LOG_DIR / "backtest.log", maxBytes=2_000_000, backupCount=3
)
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(_fmt)
log.addHandler(_fh)

for _noisy in ("httpx", "httpcore", "urllib3", "selection"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# ── Cache ─────────────────────────────────────────────────────────────────────
_CACHE_DIR = Path(".bt_cache")
_CACHE_DIR.mkdir(exist_ok=True)

def _ck(tag: str) -> Path:
    return _CACHE_DIR / f"{hashlib.md5(tag.encode()).hexdigest()}.json"

def _cache_load(tag: str):
    p = _ck(tag)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return None

def _cache_save(tag: str, data) -> None:
    try:
        _ck(tag).write_text(json.dumps(data, default=str))
    except Exception as e:
        log.debug("Cache write failed (%s): %s", tag[:40], e)

# ── Data types ────────────────────────────────────────────────────────────────
CASH        = "CASH"
SHORT_PUT   = "SHORT_PUT"
LONG_SHARES = "LONG_SHARES"
COVERED     = "COVERED"

@dataclass
class OpenOption:
    occ_symbol: str
    opt_type: str
    strike: float
    expiry: date
    fill_price: float
    qty: int
    premium_received: float
    premium_gross: float

@dataclass
class SymState:
    cash: float
    shares: float
    avg_cost: float
    state: str
    open_option: Optional[OpenOption] = None
    last_attempt: Optional[date]  = None

@dataclass
class CycleRecord:
    symbol: str
    opt_type: str
    entry_date: date
    contract: str
    strike: float
    expiry: Optional[date]
    fill_price: float
    premium: float
    premium_gross: float
    outcome: str
    skip_reason: str
    settle_date: Optional[date]
    settle_price: float
    pnl: float
    below_basis: bool = False
    avg_cost_at_entry: float = 0.0
    gated_premium_forgone: float = 0.0   # net premium NOT collected due to an IV/HV gate skip

@dataclass
class DayRecord:
    date: date
    equity: float
    cash: float
    shares: float
    underlying_close: float

# ── OCC construction ──────────────────────────────────────────────────────────
def _build_occ(root: str, expiry: date, opt_type: str, strike: float) -> str:
    yy = expiry.year % 100
    mm, dd = expiry.month, expiry.day
    cp = "C" if opt_type == "call" else "P"
    return f"{root.upper()}{yy:02d}{mm:02d}{dd:02d}{cp}{round(strike * 1000):08d}"

def _strike_step(price: float) -> float:
    if price < 5:    return 0.50
    if price < 20:   return 0.50
    if price < 50:   return 1.00
    if price < 200:  return 2.50
    return 5.00

def _candidate_strikes(price: float, opt_type: str) -> list[float]:
    step = _strike_step(price)
    if opt_type == "put":
        lo, hi = price * 0.50, price * 1.05
    else:
        lo, hi = price * 0.95, price * 1.50
    lo_s = math.floor(lo / step) * step
    hi_s = math.ceil(hi / step) * step
    result: list[float] = []
    s = lo_s
    while s <= hi_s + step * 0.01:
        if s > 0:
            result.append(round(s, 2))
        s = round(s + step, 2)
    return result

# ── Expiry helpers ────────────────────────────────────────────────────────────
def _next_monthly_expiry(sim_date: date, min_dte: int, horizon: int = 90) -> Optional[date]:
    """Soonest third-Friday expiry with DTE >= min_dte from sim_date."""
    min_d = sim_date + timedelta(days=min_dte)
    limit = sim_date + timedelta(days=horizon)
    yr, mo = min_d.year, min_d.month
    while True:
        tf = _third_friday(yr, mo)
        if tf >= min_d:
            return tf
        if date(yr, mo, 1) > limit:
            return None
        mo += 1
        if mo > 12:
            mo, yr = 1, yr + 1
    return None

def _next_weekly_expiry(sim_date: date, min_dte: int, horizon: int = 21) -> Optional[date]:
    """
    Soonest Friday with DTE >= min_dte from sim_date.

    BT_WEEKLY_MIN_DTE (default 3) prevents near-0DTE contracts:
      Monday  → soonest valid Friday has DTE ≥ 3 (this week's Friday at DTE=4)
      Tuesday → this week's Friday at DTE=3 ✓
      Wednesday → must skip to NEXT Friday (this week's = DTE 2)

    Holiday handling: if a Friday's contracts return no bars, the fetch
    produces a no_bar_data skip — no special calendar logic needed.
    """
    min_d = sim_date + timedelta(days=min_dte)
    days_to_fri = (4 - min_d.weekday()) % 7   # 0 if min_d is already Friday
    first_fri = min_d + timedelta(days=days_to_fri)
    if first_fri > sim_date + timedelta(days=horizon):
        return None
    return first_fri

def _count_periods(start: date, end: date, tenor: str) -> int:
    """Expected cycle count: Fridays (weekly) or calendar months (monthly)."""
    if tenor == "weekly":
        count = sum(
            1 for i in range((end - start).days + 1)
            if (start + timedelta(days=i)).weekday() == 4
        )
        return max(count, 1)
    return max((end.year - start.year) * 12 + end.month - start.month, 1)

# ── Fill price ────────────────────────────────────────────────────────────────
def _fill_net(close: float) -> float:
    if close <= 0:
        return 0.0
    haircutted = close * (1.0 - HIST_SPREAD_HAIRCUT)
    tick = 0.05 if haircutted < 3.0 else 0.10
    return max(0.0, haircutted - SLIPPAGE_TICKS * tick)

# ── IV/HV gate inputs (historical) ────────────────────────────────────────────
# Alpaca has NO historical option IV, so to backtest the IV/HV gate we recover a
# historical implied vol by Black-Scholes inversion of the option's own daily
# close (r=0, European approx, no dividends). This is BS-IMPLIED IV, not vendor
# IV — labeled as such everywhere it surfaces. Realized HV uses trailing daily
# log-returns as of the decision day (no look-ahead).
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def _bs_put(S: float, K: float, T: float, sigma: float) -> float:
    """Black-Scholes put price with r=0."""
    if sigma <= 0 or T <= 0:
        return max(K - S, 0.0)
    srt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * sigma * sigma * T) / srt
    d2 = d1 - srt
    return K * _norm_cdf(-d2) - S * _norm_cdf(-d1)

def _implied_vol_put(price: float, S: float, K: float, T: float) -> Optional[float]:
    """BS-implied vol for a put from its market price; None if unrecoverable."""
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    intrinsic = max(K - S, 0.0)
    if price <= intrinsic + 1e-6:   # at/below intrinsic → no time value → IV unrecoverable
        return None
    if price >= K:                  # nonsensical for a put
        return None
    lo, hi = 1e-4, 5.0
    if _bs_put(S, K, T, hi) < price:   # price above max solvable → unrecoverable
        return None
    for _ in range(60):             # bisection
        mid = 0.5 * (lo + hi)
        if _bs_put(S, K, T, mid) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)

def _realized_hv_asof(closes: list[float], window: int = 252) -> Optional[float]:
    """
    Annualized realized vol from up to `window` trailing daily closes.
    `closes` must be only days <= the decision day (no look-ahead). None if thin.
    """
    if not closes or len(closes) < 21:
        return None
    seg = closes[-(window + 1):]
    rets = [math.log(seg[i] / seg[i - 1]) for i in range(1, len(seg)) if seg[i - 1] > 0]
    if len(rets) < 20:
        return None
    return statistics.stdev(rets) * math.sqrt(252)

# ── Earnings filter (honest: only applied with a real historical calendar) ────
# The manual EARNINGS_BLACKOUT dict holds only the NEXT date and free APIs have
# shallow 2024 history, so neither can replay the backtest faithfully. We apply
# the earnings filter ONLY when the user supplies a historical earnings-date file
# (EARNINGS_HISTORY_FILE: JSON {ticker: [ISO dates]}). Otherwise it is NOT applied
# and that is stated loudly — never silently approximated.
EARNINGS_HISTORY_FILE: str = os.getenv("EARNINGS_HISTORY_FILE", "").strip()

def _load_earnings_history() -> dict[str, list[date]]:
    if not EARNINGS_HISTORY_FILE:
        return {}
    try:
        raw = json.loads(Path(EARNINGS_HISTORY_FILE).read_text())
        out: dict[str, list[date]] = {}
        for k, v in raw.items():
            parsed: list[date] = []
            for ds in v:
                try:
                    parsed.append(date.fromisoformat(ds))
                except (ValueError, TypeError):
                    pass
            out[str(k).upper()] = sorted(parsed)
        return out
    except Exception as e:
        log.warning("Could not read EARNINGS_HISTORY_FILE %s: %s", EARNINGS_HISTORY_FILE, e)
        return {}

_EARNINGS_HISTORY: dict[str, list[date]] = _load_earnings_history()
# Applied only when the filter is on AND a usable history file was loaded.
_EARNINGS_APPLIED: bool = config.EARNINGS_FILTER_ENABLED and bool(_EARNINGS_HISTORY)

def _earnings_in_window(symbol: str, sim_date: date, expiry: date) -> Optional[date]:
    """Return an earnings date within [sim_date, expiry+buffer], else None."""
    window_end = expiry + timedelta(days=config.EARNINGS_BUFFER_DAYS)
    for d in _EARNINGS_HISTORY.get(symbol.upper(), []):
        if sim_date <= d <= window_end:
            return d
    return None

# ── Stock bars (cached) ───────────────────────────────────────────────────────
def _fetch_stock_bars(
    sc: StockHistoricalDataClient, symbol: str, start: date, end: date
) -> dict[str, float]:
    tag = f"stock|{symbol}|{start}|{end}"
    cached = _cache_load(tag)
    if cached is not None:
        return cached
    log.debug("Fetching stock bars %s [%s..%s]", symbol, start, end)
    try:
        from alpaca.data.enums import DataFeed
        resp = sc.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Day,
            start=datetime(start.year, start.month, start.day),
            end=datetime(end.year, end.month, end.day, 23, 59, 59),
            feed=DataFeed.IEX,
        ))
        raw = resp.data if hasattr(resp, "data") else {}
        bars = raw.get(symbol, [])
        result = {b.timestamp.date().isoformat(): float(b.close) for b in bars}
    except Exception as e:
        log.error("Stock bar fetch failed for %s: %s", symbol, e)
        result = {}
    _cache_save(tag, result)
    return result

# ── Option bars (cached, batched, with lookback) ──────────────────────────────
def _fetch_option_bars(
    oc: OptionHistoricalDataClient,
    occ_symbols: list[str],
    sim_date: date,
) -> dict[str, float]:
    if not occ_symbols:
        return {}
    sym_key = "|".join(sorted(occ_symbols))
    tag = f"optbars|{sim_date}|lb{_OPT_BAR_LOOKBACK_DAYS}|{sym_key}"
    cached = _cache_load(tag)
    if cached is not None:
        return cached
    from_date = sim_date - timedelta(days=_OPT_BAR_LOOKBACK_DAYS)
    log.debug("Fetching option bars: %d symbols [%s..%s]", len(occ_symbols), from_date, sim_date)
    result: dict[str, float] = {}
    try:
        resp = oc.get_option_bars(OptionBarsRequest(
            symbol_or_symbols=occ_symbols,
            timeframe=TimeFrame.Day,
            start=datetime(from_date.year, from_date.month, from_date.day),
            end=datetime(sim_date.year, sim_date.month, sim_date.day, 23, 59, 59),
        ))
        raw = resp.data if hasattr(resp, "data") else (resp or {})
        for sym, bars in raw.items():
            if bars:
                result[sym] = float(bars[-1].close)
    except Exception as e:
        log.debug("Option bar batch failed [%s..%s]: %s", from_date, sim_date, e)
    _cache_save(tag, result)
    _time_mod.sleep(0.15)
    return result

# ── Contract selection ────────────────────────────────────────────────────────
def _select_contract(
    price_by_occ: dict[str, float],
    opt_type: str,
    underlying_px: float,
    pct_otm: float,
    min_strike: Optional[float] = None,
) -> tuple[Optional[tuple[str, float, float]], str]:
    if not price_by_occ:
        return None, "no_bar_data_returned"
    target = (
        underlying_px * (1.0 - pct_otm) if opt_type == "put"
        else underlying_px * (1.0 + pct_otm)
    )
    n_below_floor = n_below_premium = 0
    best: Optional[tuple[str, float, float]] = None
    best_diff = float("inf")
    for occ_sym, close_px in price_by_occ.items():
        try:
            _, _, _, strike = parse_occ(occ_sym)
        except ValueError:
            continue
        if min_strike is not None and strike < min_strike:
            n_below_floor += 1
            continue
        net = _fill_net(close_px)
        if net < config.MIN_PREMIUM:
            n_below_premium += 1
            continue
        diff = abs(strike - target)
        if diff < best_diff:
            best_diff = diff
            best = (occ_sym, net, strike)
    if best is not None:
        return best, ""
    if n_below_floor > 0 and (n_below_premium + (len(price_by_occ) - n_below_floor)) == 0:
        return None, f"all_{len(price_by_occ)}_strikes_below_cost_floor"
    if n_below_premium == len(price_by_occ) - n_below_floor:
        return None, f"all_{len(price_by_occ)}_bars_below_min_premium_${config.MIN_PREMIUM:.2f}"
    return None, "no_contract_passes_all_filters"

# ── Mark-to-market ────────────────────────────────────────────────────────────
def _mtm(state: SymState, underlying_close: float) -> float:
    equity = state.cash + state.shares * underlying_close
    if state.open_option:
        opt = state.open_option
        if opt.opt_type == "put":
            equity -= max(opt.strike - underlying_close, 0.0) * 100 * opt.qty
        else:
            equity -= max(underlying_close - opt.strike, 0.0) * 100 * opt.qty
    return equity

# ── Settlement ────────────────────────────────────────────────────────────────
def _settle(
    state: SymState,
    symbol: str,
    underlying_close: float,
    cycles: list[CycleRecord],
) -> None:
    opt = state.open_option
    if opt is None:
        return
    if opt.opt_type == "put":
        if underlying_close < opt.strike - 0.01:
            state.cash -= opt.strike * 100 * opt.qty
            state.shares += 100.0 * opt.qty
            state.avg_cost = opt.strike
            state.state = LONG_SHARES
            unrealized = (underlying_close - opt.strike) * 100 * opt.qty
            pnl = opt.premium_received + unrealized
            outcome = "ASSIGNED"
            log.info(
                "[%s] SETTLED PUT %s: ASSIGNED @ strike=%.2f  underlying=%.2f  "
                "premium=%.2f  unrealized=%.2f  effective_cost=%.2f/sh",
                symbol, opt.occ_symbol, opt.strike, underlying_close,
                opt.premium_received, unrealized,
                opt.strike - opt.premium_received / (100 * opt.qty),
            )
        else:
            state.state = CASH
            pnl = opt.premium_received
            outcome = "WORTHLESS"
            log.info(
                "[%s] SETTLED PUT %s: WORTHLESS  underlying=%.2f  premium=%.2f",
                symbol, opt.occ_symbol, underlying_close, opt.premium_received,
            )
    else:
        if underlying_close > opt.strike + 0.01:
            stock_pnl = (opt.strike - state.avg_cost) * 100 * opt.qty
            state.cash += opt.strike * 100 * opt.qty
            state.shares = max(0.0, state.shares - 100.0 * opt.qty)
            if state.shares <= 0:
                state.avg_cost = 0.0
            state.state = CASH
            pnl = opt.premium_received + stock_pnl
            outcome = "CALLED_AWAY"
            log.info(
                "[%s] SETTLED CALL %s: CALLED_AWAY @ strike=%.2f  underlying=%.2f  "
                "premium=%.2f  stock_pnl=%.2f",
                symbol, opt.occ_symbol, opt.strike, underlying_close,
                opt.premium_received, stock_pnl,
            )
        else:
            state.state = LONG_SHARES
            pnl = opt.premium_received
            outcome = "WORTHLESS"
            log.info(
                "[%s] SETTLED CALL %s: WORTHLESS  underlying=%.2f  premium=%.2f",
                symbol, opt.occ_symbol, underlying_close, opt.premium_received,
            )
    for cr in reversed(cycles):
        if cr.contract == opt.occ_symbol and cr.outcome == "OPEN":
            cr.outcome = outcome
            cr.settle_date = opt.expiry
            cr.settle_price = underlying_close
            cr.pnl = pnl
            break
    state.open_option = None

# ── Decision helper ───────────────────────────────────────────────────────────
def _try_open(
    oc: OptionHistoricalDataClient,
    state: SymState,
    symbol: str,
    sim_date: date,
    underlying_close: float,
    opt_type: str,
    end: date,
    cycles: list[CycleRecord],
    tenor: str = "monthly",          # NEW: drives expiry selection
    trailing_closes: Optional[list[float]] = None,   # closes <= sim_date, for as-of HV
) -> None:
    """
    Attempt to open a new CSP or CC on sim_date.
    tenor controls ONLY the expiry selector; all other logic is identical.
    """
    if tenor == "weekly":
        expiry = _next_weekly_expiry(sim_date, BT_WEEKLY_MIN_DTE)
    else:
        expiry = _next_monthly_expiry(sim_date, config.MONTHLY_MIN_DTE)

    if expiry is None or expiry > end:
        log.info(
            "[%s] %s %s: no valid %s expiry in window (end=%s)",
            symbol, sim_date, state.state, tenor, end,
        )
        return

    candidates = _candidate_strikes(underlying_close, opt_type)
    occ_syms = [_build_occ(symbol, expiry, opt_type, s) for s in candidates]

    log.debug(
        "[%s] %s %s: trying %d candidates for expiry=%s  underlying=%.2f  [%s]",
        symbol, sim_date, state.state, len(occ_syms), expiry, underlying_close, tenor,
    )

    bars = _fetch_option_bars(oc, occ_syms, sim_date)

    if opt_type == "call":
        if not config.ALLOW_CALLS_BELOW_BASIS:
            min_strike: Optional[float] = state.avg_cost
        elif config.MAX_BASIS_LOSS_PCT > 0 and state.avg_cost > 0:
            min_strike = state.avg_cost * (1.0 - config.MAX_BASIS_LOSS_PCT)
        else:
            min_strike = None
    else:
        min_strike = None

    selected, reason = _select_contract(
        bars, opt_type, underlying_close,
        config.PUT_PCT_OTM if opt_type == "put" else config.CALL_PCT_OTM,
        min_strike=min_strike,
    )

    if selected is None:
        log.info(
            "[%s] %s %s → SKIP: %s  candidates=%d  bars_returned=%d  "
            "expiry=%s  underlying=%.2f  [%s]",
            symbol, sim_date, state.state, reason,
            len(occ_syms), len(bars), expiry, underlying_close, tenor,
        )
        cycles.append(CycleRecord(
            symbol=symbol, opt_type=opt_type, entry_date=sim_date,
            contract="", strike=0.0, expiry=expiry,
            fill_price=0.0, premium=0.0, premium_gross=0.0,
            outcome="SKIP", skip_reason=reason,
            settle_date=None, settle_price=underlying_close, pnl=0.0,
        ))
        return

    occ_sym, net_fill, strike = selected
    gross_close = bars[occ_sym]
    fees = FEE_PER_CONTRACT * config.NUM_CONTRACTS
    premium       = net_fill   * 100 * config.NUM_CONTRACTS - fees
    premium_gross = gross_close * 100 * config.NUM_CONTRACTS - fees
    dte = (expiry - sim_date).days

    # ── IV/HV vol gate — PUT ENTRY ONLY (identical semantics to live bot) ─────
    # IV is BS-implied from the option's own close (no vendor IV historically);
    # HV is realized vol from trailing closes as of sim_date. IV_RANK_MIN is NOT
    # applied here (cannot be replayed) — see _log_gate_status / summary.
    if opt_type == "put" and config.IV_HV_MIN > 0:
        T = dte / 365.0
        bs_iv = _implied_vol_put(gross_close, underlying_close, strike, T)
        hv = _realized_hv_asof(trailing_closes) if trailing_closes else None
        iv_hv = (bs_iv / hv) if (bs_iv is not None and hv not in (None, 0)) else None
        if iv_hv is None:
            log.warning(
                "[%s] %s IV/HV gate ENABLED but uncomputable "
                "(BS-IV=%s, HV=%s) — allowing trade (fail open) [%s]",
                symbol, sim_date, bs_iv, hv, tenor,
            )
        elif iv_hv < config.IV_HV_MIN:
            log.info(
                "[%s] %s IV/HV gate: %.2f < IV_HV_MIN %.2f — skip "
                "(BS-IV=%.3f, HV=%.3f, forgone premium=%.2f) [%s]",
                symbol, sim_date, iv_hv, config.IV_HV_MIN,
                bs_iv, hv, premium, tenor,
            )
            cycles.append(CycleRecord(
                symbol=symbol, opt_type="put", entry_date=sim_date,
                contract="", strike=strike, expiry=expiry,
                fill_price=0.0, premium=0.0, premium_gross=0.0,
                outcome="SKIP",
                skip_reason=f"iv_hv_gate_{iv_hv:.2f}<{config.IV_HV_MIN:.2f}",
                settle_date=None, settle_price=underlying_close, pnl=0.0,
                gated_premium_forgone=premium,
            ))
            return
        else:
            log.debug(
                "[%s] %s IV/HV gate: %.2f >= IV_HV_MIN %.2f — pass [%s]",
                symbol, sim_date, iv_hv, config.IV_HV_MIN, tenor,
            )

    # ── Earnings gate — PUT ENTRY ONLY (only when a historical calendar exists) ──
    if opt_type == "put" and _EARNINGS_APPLIED:
        ed = _earnings_in_window(symbol, sim_date, expiry)
        if ed is not None:
            log.info(
                "[%s] %s earnings %s within hold window (expiry %s +%dd) — skip "
                "(forgone premium=%.2f) [%s]",
                symbol, sim_date, ed, expiry, config.EARNINGS_BUFFER_DAYS,
                premium, tenor,
            )
            cycles.append(CycleRecord(
                symbol=symbol, opt_type="put", entry_date=sim_date,
                contract="", strike=strike, expiry=expiry,
                fill_price=0.0, premium=0.0, premium_gross=0.0,
                outcome="SKIP", skip_reason=f"earnings_blackout_{ed}",
                settle_date=None, settle_price=underlying_close, pnl=0.0,
                gated_premium_forgone=premium,
            ))
            return

    avg_cost_snap = state.avg_cost
    below_basis = (
        opt_type == "call"
        and config.ALLOW_CALLS_BELOW_BASIS
        and avg_cost_snap > 0
        and strike < avg_cost_snap
    )
    if below_basis:
        qty = config.NUM_CONTRACTS
        stock_loss  = (strike - avg_cost_snap) * 100 * qty
        net_if_away = stock_loss + premium
        log.warning(
            "[%s] %s BELOW-BASIS CALL: strike=%.2f < cost=%.4f; "
            "stock loss=%.2f + premium=%.2f = net=%.2f  [%s]",
            symbol, sim_date, strike, avg_cost_snap,
            stock_loss, premium, net_if_away, tenor,
        )

    state.cash += premium
    state.open_option = OpenOption(
        occ_symbol=occ_sym, opt_type=opt_type,
        strike=strike, expiry=expiry,
        fill_price=net_fill, qty=config.NUM_CONTRACTS,
        premium_received=premium,
        premium_gross=premium_gross,
    )
    state.state = SHORT_PUT if opt_type == "put" else COVERED

    log.info(
        "[%s] %s SELL %s %s  strike=%.2f  expiry=%s  DTE=%d  "
        "close=%.3f  fill=%.3f (haircut=%.0f%%)  premium=%.2f (gross=%.2f)  "
        "underlying=%.2f%s  [%s]",
        symbol, sim_date, opt_type.upper(), occ_sym, strike, expiry, dte,
        gross_close, net_fill, HIST_SPREAD_HAIRCUT * 100,
        premium, premium_gross, underlying_close,
        "  [BELOW BASIS]" if below_basis else "", tenor,
    )
    cycles.append(CycleRecord(
        symbol=symbol, opt_type=opt_type, entry_date=sim_date,
        contract=occ_sym, strike=strike, expiry=expiry,
        fill_price=net_fill, premium=premium, premium_gross=premium_gross,
        outcome="OPEN", skip_reason="",
        settle_date=None, settle_price=0.0, pnl=0.0,
        below_basis=below_basis,
        avg_cost_at_entry=avg_cost_snap,
    ))

# ── Per-symbol walk-forward simulation ───────────────────────────────────────
def run_symbol(
    symbol: str,
    start: date,
    end: date,
    oc: OptionHistoricalDataClient,
    sc: StockHistoricalDataClient,
    tenor: str = "monthly",        # NEW: weekly | monthly
) -> tuple[list[DayRecord], list[CycleRecord]]:
    """
    Walk-forward simulation for one symbol at the given tenor.
    Settlement, MTM, fills, and basis-floor logic are identical for both tenors.
    Only expiry selection and retry cadence differ.
    """
    retry_days = 1 if tenor == "weekly" else _RETRY_DAYS

    log.info(
        "[%s] ═══ Backtest [%s]  %s → %s  capital=%.0f  retry=%d days ═══",
        symbol, tenor.upper(), start, end, BT_CAPITAL, retry_days,
    )
    log.info(
        "[%s] Fill: close × (1−%.0f%% haircut) − %d slip-ticks  [%s]",
        symbol, HIST_SPREAD_HAIRCUT * 100, SLIPPAGE_TICKS, tenor,
    )

    stock_bars = _fetch_stock_bars(sc, symbol, start, end)
    if not stock_bars:
        log.error("[%s] No stock bars — skipping", symbol)
        return [], []

    trading_days = sorted(
        d for d in stock_bars if start.isoformat() <= d <= end.isoformat()
    )
    if not trading_days:
        log.error("[%s] No trading days in window", symbol)
        return [], []

    state = SymState(cash=BT_CAPITAL, shares=0.0, avg_cost=0.0, state=CASH)
    day_records: list[DayRecord] = []
    cycles: list[CycleRecord]    = []
    trailing_closes: list[float] = []   # closes up to & incl. each sim_date (as-of HV)

    for day_str in trading_days:
        sim_date = date.fromisoformat(day_str)
        underlying_close = stock_bars[day_str]
        trailing_closes.append(underlying_close)

        # 1. Settle expiring option
        if state.open_option and state.open_option.expiry <= sim_date:
            exp_str = state.open_option.expiry.isoformat()
            settle_px = stock_bars.get(exp_str, underlying_close)
            _settle(state, symbol, settle_px, cycles)
            state.last_attempt = None

        # 2. Attempt to open (tenor-aware throttle)
        days_since = (
            (sim_date - state.last_attempt).days if state.last_attempt else 999
        )
        can_attempt = days_since >= retry_days

        if state.state in (CASH, LONG_SHARES):
            if not can_attempt:
                log.debug(
                    "[%s] %s %s: throttled (last=%s, days_since=%d, retry_in=%d) [%s]",
                    symbol, sim_date, state.state,
                    state.last_attempt, days_since, retry_days - days_since, tenor,
                )
            else:
                state.last_attempt = sim_date
                opt_type = "put" if state.state == CASH else "call"
                _try_open(oc, state, symbol, sim_date, underlying_close,
                          opt_type, end, cycles, tenor, trailing_closes)

        # 3. Daily mark-to-market
        equity = _mtm(state, underlying_close)
        day_records.append(DayRecord(
            date=sim_date, equity=equity,
            cash=state.cash, shares=state.shares,
            underlying_close=underlying_close,
        ))

    # 4. Mark still-open option at end
    if state.open_option:
        final_close = stock_bars.get(trading_days[-1], 0.0)
        opt = state.open_option
        if opt.opt_type == "put":
            end_pnl = opt.premium_received - max(opt.strike - final_close, 0) * 100 * opt.qty
        else:
            end_pnl = opt.premium_received + max(final_close - opt.strike, 0) * 100 * opt.qty
        log.info(
            "[%s] END OF WINDOW [%s]: open %s %s  underlying=%.2f  "
            "intrinsic_pnl=%.2f",
            symbol, tenor, opt.opt_type, opt.occ_symbol, final_close, end_pnl,
        )
        for cr in reversed(cycles):
            if cr.contract == opt.occ_symbol and cr.outcome == "OPEN":
                cr.outcome = "OPEN"
                cr.settle_date = BT_END
                cr.settle_price = final_close
                cr.pnl = end_pnl
                break

    # 5. Sanity check (tenor-aware)
    expected = _count_periods(start, end, tenor)
    put_attempts = sum(1 for c in cycles if c.opt_type == "put")
    coverage_pct = put_attempts / expected * 100
    unit = "weeks" if tenor == "weekly" else "months"
    log.info(
        "[%s] [%s] done: %d trading days  %d cycle records  "
        "%d put attempts / %d %s → %.0f%% coverage",
        symbol, tenor.upper(), len(trading_days), len(cycles),
        put_attempts, expected, unit, coverage_pct,
    )
    if coverage_pct < 50:
        log.warning(
            "[%s] ⚠ UNDER-COVERED [%s]: %.0f%% coverage (%d/%d %s). "
            "Metrics NOT TRUSTWORTHY.",
            symbol, tenor, coverage_pct, put_attempts, expected, unit,
        )
    elif coverage_pct < 70:
        log.warning(
            "[%s] Low coverage [%s]: %.0f%% (%d/%d %s)",
            symbol, tenor, coverage_pct, put_attempts, expected, unit,
        )

    return day_records, cycles

# ── Coverage report (per tenor per symbol) ───────────────────────────────────
def _coverage_report(
    symbol: str, tenor: str,
    cycles: list[CycleRecord],
    start: date, end: date,
) -> None:
    """Print skip-reason breakdown and data-quality warnings to the log."""
    put_cycles = [c for c in cycles if c.opt_type == "put"]
    opens  = [c for c in put_cycles if c.outcome != "SKIP"]
    skips  = [c for c in put_cycles if c.outcome == "SKIP"]
    expected = _count_periods(start, end, tenor)
    unit = "weeks" if tenor == "weekly" else "months"
    attempts = len(put_cycles)

    log.info("─── Coverage: [%s] %s ───", tenor.upper(), symbol)
    log.info(
        "  %d put attempts / %d %s  (%.0f%% coverage)  |  %d opens, %d skips",
        attempts, expected, unit, attempts / expected * 100,
        len(opens), len(skips),
    )

    reason_counts: Counter = Counter(c.skip_reason for c in skips)
    for reason, count in reason_counts.most_common():
        log.info("  skip %-50s × %d", reason, count)

    no_bar_count = sum(v for k, v in reason_counts.items() if "no_bar_data" in k)
    no_bar_pct   = no_bar_count / max(expected, 1) * 100
    if no_bar_pct > 25:
        log.warning(
            "[%s] ⚠ WEEKLY COVERAGE WARNING: %.0f%% of proposed %s "
            "returned no_bar_data (%d/%d). "
            "Option bar history is thin for this name — "
            "weekly metrics are UNRELIABLE.",
            symbol, no_bar_pct, unit, no_bar_count, expected,
        )

# ── Metrics extractor ─────────────────────────────────────────────────────────
def _extract_metrics(
    day_records: list[DayRecord],
    cycles: list[CycleRecord],
    capital: float,
) -> dict:
    eq  = [r.equity for r in day_records] if day_records else [capital]
    ret = _daily_returns(eq)
    years = max(
        (day_records[-1].date - day_records[0].date).days / 365.25
        if len(day_records) > 1 else 1,
        0.01,
    )
    put_c  = [c for c in cycles if c.opt_type == "put"  and c.outcome != "SKIP"]
    call_c = [c for c in cycles if c.opt_type == "call" and c.outcome != "SKIP"]
    opened = [c for c in cycles if c.premium > 0]
    days_shares = sum(1 for r in day_records if r.shares > 0)
    return {
        "tr":         eq[-1] / capital - 1,
        "cagr":       _cagr(capital, eq[-1], years),
        "mdd":        _max_drawdown(eq),
        "vol":        _ann_vol(ret),
        "shr":        _sharpe(ret),
        "srt":        _sortino(ret),
        "cycles":     len(put_c) + len(call_c),
        "put_cycles": len(put_c),
        "assign":     sum(1 for c in put_c if c.outcome == "ASSIGNED"),
        "pct_shares": days_shares / len(day_records) if day_records else 0,
        "prem_net":   sum(c.premium       for c in opened),
        "prem_gross": sum(c.premium_gross for c in opened),
        "haircut":    sum(c.premium_gross - c.premium for c in opened),
        "gated_n":    sum(1 for c in cycles if c.skip_reason.startswith("iv_hv_gate")),
        "gated_forgone": sum(
            c.gated_premium_forgone for c in cycles
            if c.skip_reason.startswith("iv_hv_gate")
        ),
        "earn_gated_n": sum(1 for c in cycles if c.skip_reason.startswith("earnings_")),
        "earn_gated_forgone": sum(
            c.gated_premium_forgone for c in cycles
            if c.skip_reason.startswith("earnings_")
        ),
        "final_eq":   eq[-1],
    }

# ── Metrics ───────────────────────────────────────────────────────────────────
def _daily_returns(series: list[float]) -> list[float]:
    return [series[i] / series[i-1] - 1 for i in range(1, len(series)) if series[i-1] > 0]

def _max_drawdown(series: list[float]) -> float:
    peak, mdd = (series[0] if series else 1.0), 0.0
    for v in series:
        if v > peak: peak = v
        if peak > 0: mdd = max(mdd, (peak - v) / peak)
    return mdd

def _cagr(sv: float, ev: float, years: float) -> float:
    if sv <= 0 or ev <= 0 or years <= 0: return 0.0
    return (ev / sv) ** (1.0 / years) - 1.0

def _ann_vol(rets: list[float]) -> float:
    return statistics.stdev(rets) * math.sqrt(252) if len(rets) >= 2 else 0.0

def _sharpe(rets: list[float]) -> float:
    if len(rets) < 2: return 0.0
    m, s = statistics.mean(rets), statistics.stdev(rets)
    return (m / s * math.sqrt(252)) if s > 0 else 0.0

def _sortino(rets: list[float]) -> float:
    if len(rets) < 2: return 0.0
    m = statistics.mean(rets)
    dsig = math.sqrt(statistics.mean([min(r, 0)**2 for r in rets])) * math.sqrt(252)
    return (m * 252 / dsig) if dsig > 0 else 0.0

def _bah_series(
    stock_bars: dict[str, float], capital: float, start: date, end: date
) -> list[float]:
    days = sorted(d for d in stock_bars if start.isoformat() <= d <= end.isoformat())
    if not days: return []
    buy_px = stock_bars[days[0]]
    if buy_px <= 0: return []
    shares = capital / buy_px
    return [shares * stock_bars[d] for d in days]

# ── CSV output ────────────────────────────────────────────────────────────────
def _write_equity_csv(path: Path, symbol: str, records: list[DayRecord]) -> None:
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[
            "date", "symbol", "equity", "cash", "shares", "underlying_close"
        ])
        w.writeheader()
        for r in records:
            w.writerow({
                "date": r.date, "symbol": symbol,
                "equity": f"{r.equity:.2f}", "cash": f"{r.cash:.2f}",
                "shares": r.shares, "underlying_close": f"{r.underlying_close:.4f}",
            })

def _write_cycles_csv(path: Path, cycles: list[CycleRecord]) -> None:
    fields = [
        "symbol", "opt_type", "entry_date", "contract", "strike", "expiry",
        "fill_price", "premium", "premium_gross",
        "outcome", "skip_reason", "settle_date", "settle_price", "pnl",
        "below_basis", "avg_cost_at_entry", "gated_premium_forgone",
    ]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for c in cycles:
            w.writerow({
                "symbol": c.symbol, "opt_type": c.opt_type,
                "entry_date": c.entry_date, "contract": c.contract,
                "strike": c.strike, "expiry": c.expiry or "",
                "fill_price": f"{c.fill_price:.3f}",
                "premium": f"{c.premium:.2f}",
                "premium_gross": f"{c.premium_gross:.2f}",
                "outcome": c.outcome, "skip_reason": c.skip_reason,
                "settle_date": c.settle_date or "",
                "settle_price": f"{c.settle_price:.4f}",
                "pnl": f"{c.pnl:.2f}",
                "below_basis": c.below_basis,
                "avg_cost_at_entry": f"{c.avg_cost_at_entry:.4f}",
                "gated_premium_forgone": f"{c.gated_premium_forgone:.2f}",
            })

# ── Single-tenor summary (monthly or weekly standalone) ───────────────────────
def _pct(x: float) -> str: return f"{x*100:+.1f}%"

def _print_symbol_summary(
    symbol: str,
    day_records: list[DayRecord],
    cycles: list[CycleRecord],
    bah_eq: list[float],
    capital: float,
    tenor: str = "monthly",
) -> None:
    if not day_records:
        print(f"\n  [{symbol}] No data.\n")
        return

    m = _extract_metrics(day_records, cycles, capital)
    b_eq  = bah_eq or [capital]
    b_ret = _daily_returns(b_eq)
    years = max((day_records[-1].date - day_records[0].date).days / 365.25, 0.01)
    b = {
        "tr":   b_eq[-1] / capital - 1,
        "cagr": _cagr(capital, b_eq[-1], years),
        "mdd":  _max_drawdown(b_eq),
        "vol":  _ann_vol(b_ret),
        "shr":  _sharpe(b_ret),
        "srt":  _sortino(b_ret),
    }

    put_c  = [c for c in cycles if c.opt_type == "put"  and c.outcome != "SKIP"]
    call_c = [c for c in cycles if c.opt_type == "call" and c.outcome != "SKIP"]
    n_w = sum(1 for c in put_c  if c.outcome == "WORTHLESS")
    n_a = sum(1 for c in put_c  if c.outcome == "ASSIGNED")
    n_op = sum(1 for c in put_c if c.outcome == "OPEN")
    n_ps = sum(1 for c in cycles if c.opt_type == "put"  and c.outcome == "SKIP")
    n_ca = sum(1 for c in call_c if c.outcome == "CALLED_AWAY")
    n_cs = sum(1 for c in cycles if c.opt_type == "call" and c.outcome == "SKIP")
    expected = _count_periods(day_records[0].date, day_records[-1].date, tenor)
    unit = "weeks" if tenor == "weekly" else "months"
    coverage_pct = (len(put_c) + n_ps) / expected * 100
    cov_warn = "  ⚠ LOW" if coverage_pct < 70 else ""

    W = 12
    print(f"\n{'═'*60}")
    print(f"  {symbol}  [{tenor.upper()}]  {day_records[0].date} → {day_records[-1].date}")
    print(f"{'═'*60}")
    print(f"  {'Metric':<22} {'Wheel':>{W}} {'Buy-and-Hold':>{W}} {'Δ':>{W}}")
    print(f"  {'─'*22} {'─'*W} {'─'*W} {'─'*W}")

    def row(lbl, wv, bv):
        print(f"  {lbl:<22} {_pct(wv):>{W}} {_pct(bv):>{W}} {_pct(wv-bv):>{W}}")
    def frow(lbl, wv, bv):
        print(f"  {lbl:<22} {wv:>{W}.2f} {bv:>{W}.2f} {wv-bv:>+{W}.2f}")

    row("Total return",    m["tr"],   b["tr"])
    row("CAGR",            m["cagr"], b["cagr"])
    row("Max drawdown",   -m["mdd"], -b["mdd"])
    row("Ann. volatility", m["vol"],  b["vol"])
    frow("Sharpe  (Rf=0)", m["shr"],  b["shr"])
    frow("Sortino (Rf=0)", m["srt"],  b["srt"])
    print(f"  {'─'*22} {'─'*W} {'─'*W} {'─'*W}")
    print(f"  {'Put cycles':<22}  {len(put_c)} completed  "
          f"({n_w} win / {n_a} assigned / {n_op} open-at-end / {n_ps} skip)")
    print(f"  {'Call cycles':<22}  {len(call_c)} completed  "
          f"({len(call_c)-n_ca} OTM-keep / {n_ca} called-away / {n_cs} skip)")
    print(f"  {'Time in shares':<22}  {m['pct_shares']*100:.1f}%")
    print(f"  {'Final equity':<22} ${m['final_eq']:>{W-1},.2f} ${b_eq[-1]:>{W-1},.2f}")
    print(f"  {'─'*22}")
    print(f"  Coverage: {len(put_c)+n_ps} put attempts / {expected} {unit} "
          f"({coverage_pct:.0f}%){cov_warn}")
    print(f"  Premium net=${m['prem_net']:.2f}  "
          f"gross=${m['prem_gross']:.2f}  haircut=${m['haircut']:.2f}")
    if config.IV_HV_MIN > 0:
        print(f"  IV/HV gate (IV_HV_MIN={config.IV_HV_MIN:.2f}, BS-implied IV): "
              f"{m['gated_n']} put cycles gated out, "
              f"${m['gated_forgone']:,.2f} premium forgone")
    if config.IV_RANK_MIN > 0:
        print(f"  IV_RANK_MIN={config.IV_RANK_MIN:.0f} NOT applied in backtest "
              f"(no historical IV; IV-rank cannot be replayed)")
    if config.EARNINGS_FILTER_ENABLED:
        if _EARNINGS_APPLIED:
            print(f"  Earnings filter (history file): {m['earn_gated_n']} put cycles "
                  f"gated out, ${m['earn_gated_forgone']:,.2f} premium forgone")
        else:
            print(f"  Earnings filter NOT applied in backtest "
                  f"(no EARNINGS_HISTORY_FILE; cannot replay earnings dates)")
    print(f"  ⚠  2024-02+ window is predominantly a rising market.")

# ── 3-column comparison table ─────────────────────────────────────────────────
def _print_comparison(
    symbol: str,
    w_records: list[DayRecord], w_cycles: list[CycleRecord],
    m_records: list[DayRecord], m_cycles: list[CycleRecord],
    bah_eq: list[float],
    capital: float,
    start: date, end: date,
) -> None:
    """Print side-by-side WEEKLY | MONTHLY | BUY-AND-HOLD for one symbol."""
    if not w_records and not m_records:
        print(f"\n  [{symbol}] No data for either tenor.\n")
        return

    wm = _extract_metrics(w_records, w_cycles, capital)
    mm = _extract_metrics(m_records, m_cycles, capital)
    b_eq  = bah_eq or [capital]
    b_ret = _daily_returns(b_eq)
    years = max((end - start).days / 365.25, 0.01)
    bm = {
        "tr":       b_eq[-1] / capital - 1,
        "cagr":     _cagr(capital, b_eq[-1], years),
        "mdd":      _max_drawdown(b_eq),
        "vol":      _ann_vol(b_ret),
        "shr":      _sharpe(b_ret),
        "srt":      _sortino(b_ret),
        "final_eq": b_eq[-1],
    }

    w_expected = _count_periods(start, end, "weekly")
    m_expected = _count_periods(start, end, "monthly")
    w_put_att = sum(1 for c in w_cycles if c.opt_type == "put")
    m_put_att = sum(1 for c in m_cycles if c.opt_type == "put")

    C = 13  # column width
    HR = "─" * (22 + C * 3 + 4)

    print(f"\n{'═'*(22+C*3+4)}")
    print(f"  {symbol}  compare  {start} → {end}")
    print(f"{'═'*(22+C*3+4)}")
    print(f"  {'Metric':<22} {'WEEKLY':>{C}} {'MONTHLY':>{C}} {'BUY-AND-HOLD':>{C}}")
    print(f"  {HR}")

    def row3(lbl, wv, mv, bv):
        print(f"  {lbl:<22} {_pct(wv):>{C}} {_pct(mv):>{C}} {_pct(bv):>{C}}")
    def frow3(lbl, wv, mv, bv):
        print(f"  {lbl:<22} {wv:>{C}.2f} {mv:>{C}.2f} {bv:>{C}.2f}")
    def srow3(lbl, wv, mv, bv="—"):
        print(f"  {lbl:<22} {str(wv):>{C}} {str(mv):>{C}} {str(bv):>{C}}")

    row3("Total return",    wm["tr"],   mm["tr"],   bm["tr"])
    row3("CAGR",            wm["cagr"], mm["cagr"], bm["cagr"])
    row3("Max drawdown",   -wm["mdd"], -mm["mdd"], -bm["mdd"])
    row3("Ann. volatility", wm["vol"],  mm["vol"],  bm["vol"])
    frow3("Sharpe  (Rf=0)", wm["shr"],  mm["shr"],  bm["shr"])
    frow3("Sortino (Rf=0)", wm["srt"],  mm["srt"],  bm["srt"])
    print(f"  {HR}")
    srow3("Total cycles",    wm["cycles"],     mm["cycles"])
    srow3("Assignments",     wm["assign"],     mm["assign"])
    srow3(
        "Time in shares",
        f"{wm['pct_shares']*100:.1f}%", f"{mm['pct_shares']*100:.1f}%",
    )
    srow3(
        "Premium net",
        f"${wm['prem_net']:,.2f}", f"${mm['prem_net']:,.2f}",
    )
    srow3(
        "Premium gross",
        f"${wm['prem_gross']:,.2f}", f"${mm['prem_gross']:,.2f}",
    )
    srow3(
        "Haircut cost",
        f"${wm['haircut']:,.2f}", f"${mm['haircut']:,.2f}",
    )
    srow3(
        "Final equity",
        f"${wm['final_eq']:,.2f}", f"${mm['final_eq']:,.2f}", f"${bm['final_eq']:,.2f}",
    )
    print(f"  {HR}")
    srow3(
        "Cycle coverage",
        f"{w_put_att}/{w_expected} wks ({w_put_att/w_expected*100:.0f}%)",
        f"{m_put_att}/{m_expected} mo  ({m_put_att/m_expected*100:.0f}%)",
    )
    print()

    # ── Verdict ──────────────────────────────────────────────────────────────
    ret_diff = wm["tr"] - mm["tr"]
    mdd_diff = wm["mdd"] - mm["mdd"]   # positive = worse drawdown for weekly
    assign_ratio = wm["assign"] / max(mm["assign"], 1)

    verdict_parts = [
        f"W{_pct(ret_diff)} return vs M",
        f"W{_pct(-mdd_diff)} drawdown vs M",
        f"W has {assign_ratio:.1f}× assignments vs M",
    ]
    verdict = "  Verdict: " + " | ".join(verdict_parts)
    print(verdict)

    flags = []
    if ret_diff > 0.02 and mdd_diff > 0.02:
        flags.append("⚠  Higher weekly return comes with materially worse drawdown.")
    if assign_ratio >= 2:
        flags.append(f"⚠  Weekly had {assign_ratio:.1f}× more assignments — "
                     "more time underwater absorbing unrealized losses.")
    for f in flags:
        print(f"  {f}")
    if config.IV_HV_MIN > 0:
        print(f"  IV/HV gate (IV_HV_MIN={config.IV_HV_MIN:.2f}, BS-implied IV):")
        print(f"    WEEKLY : {wm['gated_n']} put cycles gated, "
              f"${wm['gated_forgone']:,.2f} premium forgone")
        print(f"    MONTHLY: {mm['gated_n']} put cycles gated, "
              f"${mm['gated_forgone']:,.2f} premium forgone")
    if config.IV_RANK_MIN > 0:
        print(f"  IV_RANK_MIN={config.IV_RANK_MIN:.0f} NOT applied in backtest "
              f"(no historical IV; IV-rank cannot be replayed)")
    if config.EARNINGS_FILTER_ENABLED:
        if _EARNINGS_APPLIED:
            print(f"  Earnings filter (history file):")
            print(f"    WEEKLY : {wm['earn_gated_n']} put cycles gated, "
                  f"${wm['earn_gated_forgone']:,.2f} forgone")
            print(f"    MONTHLY: {mm['earn_gated_n']} put cycles gated, "
                  f"${mm['earn_gated_forgone']:,.2f} forgone")
        else:
            print(f"  Earnings filter NOT applied in backtest "
                  f"(no EARNINGS_HISTORY_FILE; cannot replay earnings dates)")
    print(f"  ⚠  2024-02+ window is predominantly a rising market; "
          f"results under-sample sharp drawdowns.")
    print()


def _print_portfolio_comparison(
    w_all: list[DayRecord], w_cyc: list[CycleRecord],
    m_all: list[DayRecord], m_cyc: list[CycleRecord],
    n_symbols: int, capital: float,
) -> None:
    total_cap = capital * n_symbols

    def _portfolio_eq(records):
        by_date: dict[date, float] = {}
        for r in records:
            by_date[r.date] = by_date.get(r.date, 0.0) + r.equity
        dates = sorted(by_date)
        return [by_date[d] for d in dates], dates

    w_eq, w_dates = _portfolio_eq(w_all)
    m_eq, m_dates = _portfolio_eq(m_all)
    if not w_eq or not m_eq:
        return

    years = max((w_dates[-1] - w_dates[0]).days / 365.25, 0.01)
    wm = _extract_metrics(
        [DayRecord(d, e, 0, 0, 0) for d, e in zip(w_dates, w_eq)], w_cyc, total_cap
    )
    mm = _extract_metrics(
        [DayRecord(d, e, 0, 0, 0) for d, e in zip(m_dates, m_eq)], m_cyc, total_cap
    )

    print(f"\n{'═'*60}")
    print(f"  PORTFOLIO ({n_symbols} symbols, ${total_cap:,.0f} total capital)")
    print(f"{'═'*60}")
    print(f"  {'Metric':<22} {'WEEKLY':>14} {'MONTHLY':>14}")
    print(f"  {'─'*22} {'─'*14} {'─'*14}")

    def row2(lbl, wv, mv):
        print(f"  {lbl:<22} {_pct(wv):>14} {_pct(mv):>14}")
    def frow2(lbl, wv, mv):
        print(f"  {lbl:<22} {wv:>14.2f} {mv:>14.2f}")

    row2("Total return",    wm["tr"],   mm["tr"])
    row2("CAGR",            wm["cagr"], mm["cagr"])
    row2("Max drawdown",   -wm["mdd"], -mm["mdd"])
    frow2("Sharpe  (Rf=0)", wm["shr"],  mm["shr"])
    frow2("Sortino (Rf=0)", wm["srt"],  mm["srt"])
    print(f"  {'Total cycles':<22} {wm['cycles']:>14} {mm['cycles']:>14}")
    print(f"  {'Assignments':<22} {wm['assign']:>14} {mm['assign']:>14}")
    print(f"  {'Final equity':<22} ${wm['final_eq']:>12,.2f} ${mm['final_eq']:>12,.2f}")
    print()


# ── Entry point ───────────────────────────────────────────────────────────────
def _log_shared_config(start: date, end: date) -> None:
    """Assert that both tenor runs share identical params (only tenor differs)."""
    log.info("══ SHARED CONFIG ASSERTION (weekly and monthly use identical params) ══")
    log.info(
        "  symbols=%-30s  start=%s  end=%s",
        str(BT_SYMBOLS), start, end,
    )
    log.info(
        "  capital=%.0f  contracts=%d  put_pct_otm=%.0f%%  call_pct_otm=%.0f%%",
        BT_CAPITAL, config.NUM_CONTRACTS,
        config.PUT_PCT_OTM * 100, config.CALL_PCT_OTM * 100,
    )
    log.info(
        "  min_premium=%.3f  haircut=%.0f%%  slippage=%d  fee=%.3f",
        config.MIN_PREMIUM, HIST_SPREAD_HAIRCUT * 100, SLIPPAGE_TICKS, FEE_PER_CONTRACT,
    )
    log.info(
        "  allow_below_basis=%s  max_loss_pct=%.2f",
        config.ALLOW_CALLS_BELOW_BASIS, config.MAX_BASIS_LOSS_PCT,
    )
    log.info(
        "  iv_hv_min=%.2f (applied)  iv_rank_min=%.0f (NOT applied — no historical IV)",
        config.IV_HV_MIN, config.IV_RANK_MIN,
    )
    log.info(
        "  ── ONLY TENOR DIFFERS: weekly (min_dte=%d) vs monthly (min_dte=%d) ──",
        BT_WEEKLY_MIN_DTE, config.MONTHLY_MIN_DTE,
    )


def _log_gate_status() -> None:
    """Announce which vol gates are active in the backtest and how IV is sourced."""
    if config.IV_HV_MIN > 0:
        log.info(
            "IV/HV gate ACTIVE (IV_HV_MIN=%.2f). Historical option IV is "
            "Black-Scholes-IMPLIED from each option's daily close (r=0, European "
            "approx, no dividends); realized HV from trailing ≤252 daily "
            "log-returns as of each decision day. Faithful but approximate.",
            config.IV_HV_MIN,
        )
    if config.IV_RANK_MIN > 0:
        log.warning(
            "IV_RANK_MIN=%.0f is set but NOT applied in backtest: Alpaca has no "
            "historical IV and iv_history.json is built forward in real time, so "
            "IV-rank cannot be replayed. Only IV_HV_MIN is enforced here.",
            config.IV_RANK_MIN,
        )
    if config.EARNINGS_FILTER_ENABLED:
        if _EARNINGS_APPLIED:
            log.info(
                "Earnings filter ACTIVE in backtest from EARNINGS_HISTORY_FILE=%s "
                "(%d symbols, buffer=%dd). Expiry-relative logic, same as live.",
                EARNINGS_HISTORY_FILE, len(_EARNINGS_HISTORY), config.EARNINGS_BUFFER_DAYS,
            )
        else:
            log.warning(
                "EARNINGS_FILTER_ENABLED but NO historical earnings calendar was "
                "provided (EARNINGS_HISTORY_FILE unset/empty/unreadable) — the "
                "earnings filter is NOT applied in this backtest. The manual "
                "EARNINGS_BLACKOUT dict holds only the NEXT date and cannot be "
                "replayed. Provide a {ticker:[ISO dates]} JSON to enable it.",
            )


def main() -> None:
    start = max(BT_START, ALPACA_OPTION_MIN_DATE)
    if BT_START < ALPACA_OPTION_MIN_DATE:
        log.warning(
            "BACKTEST_START %s predates Alpaca option history (2024-02-01); clamped.",
            BT_START,
        )
    end = BT_END

    log.info(
        "══ Backtest ══  tenor=%s  symbols=%s  %s→%s  capital=%.0f  "
        "haircut=%.0f%%  slippage=%d",
        BACKTEST_TENOR.upper(), BT_SYMBOLS, start, end, BT_CAPITAL,
        HIST_SPREAD_HAIRCUT * 100, SLIPPAGE_TICKS,
    )
    _log_gate_status()

    oc = OptionHistoricalDataClient(
        api_key=config.ALPACA_API_KEY, secret_key=config.ALPACA_SECRET_KEY,
    )
    sc = StockHistoricalDataClient(
        api_key=config.ALPACA_API_KEY, secret_key=config.ALPACA_SECRET_KEY,
    )

    # ── Single-tenor path ────────────────────────────────────────────────────
    if BACKTEST_TENOR in ("weekly", "monthly"):
        tenor = BACKTEST_TENOR
        all_day: list[DayRecord]   = []
        all_cyc: list[CycleRecord] = []
        for symbol in BT_SYMBOLS:
            day_records, cycles = run_symbol(symbol, start, end, oc, sc, tenor)
            all_day.extend(day_records)
            all_cyc.extend(cycles)
            stock_bars = _fetch_stock_bars(sc, symbol, start, end)
            bah = _bah_series(stock_bars, BT_CAPITAL, start, end)
            _coverage_report(symbol, tenor, cycles, start, end)
            _print_symbol_summary(symbol, day_records, cycles, bah, BT_CAPITAL, tenor)
            prefix = f"bt_{tenor}"
            _write_equity_csv(Path(f"{prefix}_{symbol.lower()}_equity.csv"), symbol, day_records)
            log.info("[%s] Equity → %s_%s_equity.csv", symbol, prefix, symbol.lower())
        _write_cycles_csv(Path(f"bt_{tenor}_cycles.csv"), all_cyc)
        log.info("Cycles → bt_%s_cycles.csv  (%d records)", tenor, len(all_cyc))
        if len(BT_SYMBOLS) > 1:
            dummy = [DayRecord(r.date, r.equity, r.cash, r.shares, r.underlying_close)
                     for r in all_day]
            _print_portfolio_comparison(
                all_day, all_cyc, all_day, all_cyc, len(BT_SYMBOLS), BT_CAPITAL
            )
        return

    # ── Compare path ─────────────────────────────────────────────────────────
    _log_shared_config(start, end)

    w_results: dict[str, tuple] = {}
    m_results: dict[str, tuple] = {}

    for symbol in BT_SYMBOLS:
        log.info("═══ Running WEEKLY for %s ═══", symbol)
        w_day, w_cyc = run_symbol(symbol, start, end, oc, sc, tenor="weekly")
        log.info("═══ Running MONTHLY for %s ═══", symbol)
        m_day, m_cyc = run_symbol(symbol, start, end, oc, sc, tenor="monthly")
        w_results[symbol] = (w_day, w_cyc)
        m_results[symbol] = (m_day, m_cyc)

    # Coverage reports (all symbols, both tenors)
    print(f"\n{'━'*60}")
    print("  COVERAGE REPORTS")
    print(f"{'━'*60}")
    for symbol in BT_SYMBOLS:
        _coverage_report(symbol, "weekly",  w_results[symbol][1], start, end)
        _coverage_report(symbol, "monthly", m_results[symbol][1], start, end)

    # Per-symbol comparison tables
    all_w_day: list[DayRecord]   = []
    all_m_day: list[DayRecord]   = []
    all_w_cyc: list[CycleRecord] = []
    all_m_cyc: list[CycleRecord] = []

    for symbol in BT_SYMBOLS:
        w_day, w_cyc = w_results[symbol]
        m_day, m_cyc = m_results[symbol]

        stock_bars = _fetch_stock_bars(sc, symbol, start, end)
        bah = _bah_series(stock_bars, BT_CAPITAL, start, end)

        _print_comparison(
            symbol, w_day, w_cyc, m_day, m_cyc, bah, BT_CAPITAL, start, end,
        )

        _write_equity_csv(Path(f"bt_weekly_{symbol.lower()}_equity.csv"), symbol, w_day)
        _write_equity_csv(Path(f"bt_monthly_{symbol.lower()}_equity.csv"), symbol, m_day)
        log.info("[%s] CSVs → bt_weekly_%s_equity.csv  bt_monthly_%s_equity.csv",
                 symbol, symbol.lower(), symbol.lower())

        all_w_day.extend(w_day)
        all_m_day.extend(m_day)
        all_w_cyc.extend(w_cyc)
        all_m_cyc.extend(m_cyc)

    _write_cycles_csv(Path("bt_weekly_cycles.csv"),  all_w_cyc)
    _write_cycles_csv(Path("bt_monthly_cycles.csv"), all_m_cyc)
    log.info(
        "Cycles → bt_weekly_cycles.csv (%d)  bt_monthly_cycles.csv (%d)",
        len(all_w_cyc), len(all_m_cyc),
    )

    if len(BT_SYMBOLS) > 1:
        _print_portfolio_comparison(
            all_w_day, all_w_cyc, all_m_day, all_m_cyc, len(BT_SYMBOLS), BT_CAPITAL,
        )


if __name__ == "__main__":
    main()
