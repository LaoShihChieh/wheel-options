"""
Shared option contract-selection helpers.
Imported by wheel.py (trading loop) and screen.py (screener).
Never places orders.
"""
from __future__ import annotations

import json
import logging
import math
import re
import statistics
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, Optional

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.models import OptionsSnapshot
from alpaca.data.enums import OptionsFeed
from alpaca.data.requests import OptionChainRequest, StockBarsRequest, StockLatestQuoteRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.enums import ContractType

import config

log = logging.getLogger("selection")


# ── Option data feed posture ──────────────────────────────────────────────────
# The free tier cannot request real-time OPRA ("OPRA agreement is not signed").
# We request the indicative (free, ~15-min delayed) feed instead. OptionChain
# requests accept a `feed` parameter, so the posture is set explicitly here.
def _option_feed() -> OptionsFeed:
    return OptionsFeed.OPRA if config.OPTION_DATA_FEED == "opra" else OptionsFeed.INDICATIVE


_posture_logged = False


def _log_data_posture() -> None:
    """Log the option-data feed/delay posture once per process run (INFO)."""
    global _posture_logged
    if _posture_logged:
        return
    _posture_logged = True
    if config.OPTION_DATA_FEED == "opra":
        log.info("[data] option feed=opra (real-time, requires Algo Trader Plus)")
    else:
        log.info(
            "[data] option feed=indicative (~15min delayed) — "
            "OK for paper, not for live pricing"
        )

# ── OCC symbol parsing ────────────────────────────────────────────────────────
# OCC format: <ROOT><YYMMDD><C|P><STRIKE×1000 zero-padded to 8>
# e.g. BTG240119P00010000 → put, BTG, 2024-01-19, strike $10.00
_OCC_RE = re.compile(r"^([A-Z\s]+?)(\d{6})([CP])(\d{8})$")


def parse_occ(symbol: str) -> tuple[str, date, str, float]:
    """Return (root, expiry_date, 'put'|'call', strike_dollars)."""
    m = _OCC_RE.match(symbol.upper().strip())
    if not m:
        raise ValueError(f"Unrecognized OCC symbol: {symbol!r}")
    root, ds, cp, sk = m.groups()
    yy, mm, dd = int(ds[:2]), int(ds[2:4]), int(ds[4:])
    return (
        root.strip(),
        date(2000 + yy, mm, dd),
        "put" if cp == "P" else "call",
        int(sk) / 1000.0,
    )


def option_type(symbol: str) -> Optional[str]:
    """Return 'put', 'call', or None if symbol can't be parsed."""
    try:
        return parse_occ(symbol)[2]
    except ValueError:
        return None


# ── Contract result ───────────────────────────────────────────────────────────
class Contract(NamedTuple):
    symbol: str
    snapshot: OptionsSnapshot
    expiry: date
    strike: float
    mid: float


# ── Helpers ───────────────────────────────────────────────────────────────────
def calc_mid(snap: OptionsSnapshot) -> float:
    q = snap.latest_quote
    if not q:
        return 0.0
    bid = float(q.bid_price or 0)
    ask = float(q.ask_price or 0)
    if bid <= 0 and ask <= 0:
        return 0.0
    if bid <= 0:
        return ask
    if ask <= 0:
        return bid
    return (bid + ask) / 2.0


def underlying_price(sc: StockHistoricalDataClient, symbol: str) -> float:
    resp = sc.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=symbol))
    q = resp[symbol]
    bid = float(q.bid_price or 0)
    ask = float(q.ask_price or 0)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return ask or bid


# ── Contract selection ────────────────────────────────────────────────────────
def select_expiry(oc: OptionHistoricalDataClient, underlying: str) -> Optional[date]:
    """
    Return the nearest weekly (Friday) expiry with at least MIN_DTE calendar
    days remaining.  Falls back to non-Friday if no Fridays are listed.
    """
    today = date.today()
    min_date = today + timedelta(days=config.MIN_DTE)
    max_date = today + timedelta(days=60)

    _log_data_posture()
    try:
        chain = oc.get_option_chain(
            OptionChainRequest(
                underlying_symbol=underlying,
                expiration_date_gte=min_date.isoformat(),
                expiration_date_lte=max_date.isoformat(),
                feed=_option_feed(),
            )
        )
    except Exception as e:
        log.error("Option chain request failed for %s: %s", underlying, e)
        return None

    if not chain:
        log.warning("Empty option chain for %s in [%s … %s]", underlying, min_date, max_date)
        return None

    expiries: set[date] = set()
    for sym in chain:
        try:
            expiries.add(parse_occ(sym)[1])
        except ValueError:
            pass

    fridays = sorted(e for e in expiries if e.isoweekday() == 5 and e >= min_date)
    if fridays:
        chosen = fridays[0]
        log.info("%s expiry: %s (%d DTE, weekly Friday)", underlying, chosen, (chosen - today).days)
        return chosen

    candidates = sorted(e for e in expiries if e >= min_date)
    if candidates:
        chosen = candidates[0]
        log.warning("%s: no Friday expiry; using nearest: %s (%d DTE)", underlying, chosen, (chosen - today).days)
        return chosen

    log.error("%s: no expiry found with >= %d DTE within 60 days", underlying, config.MIN_DTE)
    return None


def fetch_chain(
    oc: OptionHistoricalDataClient,
    underlying: str,
    opt_type: str,
    expiry: date,
) -> dict[str, OptionsSnapshot]:
    """Fetch all snapshots for one side (put or call) of a specific expiry."""
    ct = ContractType.PUT if opt_type == "put" else ContractType.CALL
    _log_data_posture()
    try:
        chain = oc.get_option_chain(
            OptionChainRequest(
                underlying_symbol=underlying,
                type=ct,
                expiration_date=expiry.isoformat(),
                feed=_option_feed(),
            )
        )
    except Exception as e:
        log.error("Chain fetch (%s %s %s) failed: %s", underlying, opt_type, expiry, e)
        return {}

    # Belt-and-suspenders: verify type from OCC symbol matches request
    return {
        sym: snap
        for sym, snap in (chain or {}).items()
        if option_type(sym) == opt_type
    }


def find_contract(
    chain: dict[str, OptionsSnapshot],
    opt_type: str,
    target_delta: float,
    price: float,
    pct_otm: float,
    min_strike: Optional[float] = None,
) -> Optional[Contract]:
    """
    Select the best contract by delta (primary) or percent-OTM (fallback).
    For covered calls, pass min_strike=avg_cost to enforce strike >= cost basis.
    """
    if not chain:
        return None

    # Parse all OCC symbols and apply min_strike filter
    candidates: dict[str, tuple[OptionsSnapshot, date, float]] = {}
    for sym, snap in chain.items():
        try:
            _, expiry, _, strike = parse_occ(sym)
        except ValueError:
            continue
        if min_strike is not None and strike < min_strike:
            continue
        candidates[sym] = (snap, expiry, strike)

    if not candidates:
        log.warning(
            "No contracts pass min_strike=%.2f filter (%d in chain)",
            min_strike or 0, len(chain),
        )
        return None

    # Delta-based selection (primary)
    with_greeks = {
        sym: v for sym, v in candidates.items() if v[0].greeks is not None
    }

    if with_greeks:
        def _diff(item: tuple) -> float:
            delta = item[1][0].greeks.delta
            return abs(abs(delta) - target_delta) if opt_type == "put" else abs(delta - target_delta)

        sym, (snap, expiry, strike) = min(with_greeks.items(), key=_diff)
        mid = calc_mid(snap)
        log.info(
            "Delta selection: %s  delta=%.3f  strike=%.2f  mid=$%.3f",
            sym, snap.greeks.delta, strike, mid,
        )
        return Contract(sym, snap, expiry, strike, mid)

    # Percent-OTM fallback
    log.info("No greeks for %s chain — using %%OTM fallback (%.1f%%)", opt_type, pct_otm * 100)
    target_strike = (
        price * (1.0 - pct_otm) if opt_type == "put" else price * (1.0 + pct_otm)
    )
    sym, (snap, expiry, strike) = min(
        candidates.items(),
        key=lambda item: abs(item[1][2] - target_strike),
    )
    mid = calc_mid(snap)
    log.info(
        "PCT-OTM selection: %s  target=%.2f  actual=%.2f  mid=$%.3f",
        sym, target_strike, strike, mid,
    )
    return Contract(sym, snap, expiry, strike, mid)


# ── Multi-tenor helpers (used by screen.py only) ──────────────────────────────

def get_all_expirations(
    oc: OptionHistoricalDataClient,
    underlying: str,
    max_days: int = 90,
) -> set[date]:
    """
    Return every listed expiry date for *underlying* within the next *max_days*.
    Provides the expiration universe that select_far_monthly searches over.
    """
    today = date.today()
    _log_data_posture()
    try:
        chain = oc.get_option_chain(
            OptionChainRequest(
                underlying_symbol=underlying,
                expiration_date_gte=today.isoformat(),
                expiration_date_lte=(today + timedelta(days=max_days)).isoformat(),
                feed=_option_feed(),
            )
        )
    except Exception as e:
        log.error("get_all_expirations failed for %s: %s", underlying, e)
        return set()

    expiries: set[date] = set()
    for sym in (chain or {}):
        try:
            expiries.add(parse_occ(sym)[1])
        except ValueError:
            pass
    log.debug("%s: %d unique expiries found in [today, +%dd]", underlying, len(expiries), max_days)
    return expiries


def _third_friday(year: int, month: int) -> date:
    """Return the third Friday of (year, month)."""
    first = date(year, month, 1)
    # weekday(): Monday=0 … Friday=4
    days_to_first_fri = (4 - first.weekday()) % 7
    return first + timedelta(days=days_to_first_fri + 14)  # +14 = two more Fridays


def list_monthly_expiries(expirations: set[date]) -> list[date]:
    """
    Return a sorted list of expiries from *expirations* that match a standard
    monthly OPEX (third Friday), within ±2 calendar days to absorb holiday shifts.
    """
    if not expirations:
        return []

    min_d = min(expirations)
    max_d = max(expirations)
    result: list[date] = []
    yr, mo = min_d.year, min_d.month

    while True:
        tf = _third_friday(yr, mo)
        close = [e for e in expirations if abs((e - tf).days) <= 2]
        if close:
            chosen = min(close, key=lambda e: (abs((e - tf).days), e))
            result.append(chosen)
        if yr == max_d.year and mo == max_d.month:
            break
        mo += 1
        if mo > 12:
            mo, yr = 1, yr + 1

    return sorted(set(result))


def select_far_monthly(expirations: set[date], near_expiry: date) -> Optional[date]:
    """
    Return the soonest standard-monthly expiry with DTE strictly greater than
    near_expiry's DTE.

    Standard monthly = third Friday of the month.  Holiday-shifted expiries
    (which land on Thursday when Friday is a holiday) are matched by accepting
    any listed expiration within ±2 calendar days of the computed third Friday.

    Returns None if the expiration universe is too sparse to find a match.
    Does NOT change select_expiry or any wheel.py call site.
    """
    if not expirations or near_expiry is None:
        return None

    pool = {e for e in expirations if e > near_expiry}
    if not pool:
        return None

    for m in list_monthly_expiries(pool):
        tf = _third_friday(m.year, m.month)
        log.info(
            "Far monthly: %s (third-Friday candidate %s, %dd gap)",
            m, tf, abs((m - tf).days),
        )
        return m

    log.debug("select_far_monthly: no match in expiration universe (near=%s)", near_expiry)
    return None


def select_monthly(expirations: set[date], min_dte: int) -> Optional[date]:
    """
    Return the soonest standard monthly expiry with DTE >= *min_dte*.
    Returns None if no qualifying expiry exists in the universe.
    """
    today = date.today()
    min_date = today + timedelta(days=min_dte)

    for m in list_monthly_expiries(expirations):
        if m >= min_date:
            dte = (m - today).days
            tf = _third_friday(m.year, m.month)
            log.info(
                "Monthly: %s  DTE=%d  (third-Friday %s, %dd gap)",
                m, dte, tf, abs((m - tf).days),
            )
            return m

    log.warning("select_monthly: no monthly expiry with DTE >= %d in universe", min_dte)
    return None


# ── Realized volatility + IV-rank cache ───────────────────────────────────────
# Shared by screen.py (which builds the cache) and wheel.py (which reads it for
# the optional put-entry vol gates). Single source of truth — no duplication.

IV_HISTORY_FILE = Path("iv_history.json")


def compute_hv(sc: StockHistoricalDataClient, ticker: str) -> Optional[float]:
    """Annualized 1-year realized vol from daily log-returns (252-day window)."""
    try:
        end = datetime.now()
        resp = sc.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=ticker,
            timeframe=TimeFrame.Day,
            start=end - timedelta(days=400),
            end=end,
        ))
        try:
            bars = resp[ticker]
        except (KeyError, Exception):
            bars = []
        if len(bars) < 20:
            log.debug("%s: only %d daily bars — HV unavailable", ticker, len(bars))
            return None
        closes = [float(b.close) for b in bars]
        log_returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        return statistics.stdev(log_returns) * math.sqrt(252)
    except Exception as e:
        log.warning("%s HV failed: %s", ticker, e)
        return None


def load_iv_history() -> dict:
    """Load iv_history.json as {ticker -> {tenor -> [{date, iv}]}}; {} if absent."""
    if not IV_HISTORY_FILE.exists():
        return {}
    try:
        raw = json.loads(IV_HISTORY_FILE.read_text())
    except Exception as e:
        log.warning("Could not read iv_history.json: %s — starting fresh", e)
        return {}

    # Migrate old flat schema {ticker: [{date,iv}]} → {ticker: {tenor: [{date,iv}]}}
    migrated = {}
    needs_migration = False
    for ticker, val in raw.items():
        if isinstance(val, list):
            migrated[ticker] = {"W": [], "M": []}
            needs_migration = True
        elif isinstance(val, dict):
            migrated[ticker] = val
    if needs_migration:
        log.info("iv_history.json: migrated to per-tenor schema (old data reset)")
    return migrated


def save_iv_history(history: dict) -> None:
    IV_HISTORY_FILE.write_text(json.dumps(history, indent=2))


def append_today_iv(history: dict, ticker: str, tenor: str, iv: float) -> None:
    today = date.today().isoformat()
    records: list[dict] = history.setdefault(ticker, {}).setdefault(tenor, [])
    if not any(r["date"] == today for r in records):
        records.append({"date": today, "iv": iv})


def iv_rank(
    history: dict, ticker: str, tenor: str, current_iv: float
) -> tuple[Optional[float], int]:
    """
    (rank 0–1, coverage_days) for this (ticker, tenor) series.
    Returns (None, n) when n < 2 — not enough history for a meaningful range.
    """
    records = history.get(ticker, {}).get(tenor, [])
    n = len(records)
    if n < 2:
        return None, n
    ivs = [r["iv"] for r in records]
    lo, hi = min(ivs), max(ivs)
    if hi <= lo:
        return 0.5, n
    return max(0.0, min(1.0, (current_iv - lo) / (hi - lo))), n


# ── Earnings calendar (shared by screen.py and wheel.py) ──────────────────────
# Single source of truth for "when does this symbol next report?" Precedence:
#   1. EARNINGS_BLACKOUT manual dict — ground truth, no network.
#   2. KNOWN_ETFS               — EXEMPT (ETFs have no earnings).
#   3. EARNINGS_API (Finnhub)   — fallback for symbols not in the dict.
#   4. otherwise                — None (caller decides; the bot fails OPEN).
EARNINGS_EXEMPT = "EXEMPT"   # sentinel: symbol is known to have no earnings


def _fetch_earnings_from_api(symbol: str) -> Optional[date]:
    """
    Look up the soonest upcoming earnings date via the Finnhub free calendar.
    Returns a date, or None on any error/timeout/missing key (logged, never raises).
    """
    key = config.EARNINGS_API_KEY
    if not key:
        log.warning(
            "EARNINGS_API_ENABLED but EARNINGS_API_KEY is missing — "
            "cannot verify earnings for %s", symbol,
        )
        return None
    try:
        import urllib.parse
        import urllib.request

        today = date.today()
        to = today + timedelta(days=120)
        qs = urllib.parse.urlencode({
            "from": today.isoformat(),
            "to": to.isoformat(),
            "symbol": symbol.upper(),
            "token": key,
        })
        url = f"https://finnhub.io/api/v1/calendar/earnings?{qs}"
        with urllib.request.urlopen(url, timeout=6) as resp:
            data = json.loads(resp.read().decode())
        cal = data.get("earningsCalendar", []) or []
        upcoming = sorted(
            date.fromisoformat(e["date"]) for e in cal if e.get("date")
        )
        for d in upcoming:
            if d >= today:
                return d
        return None
    except Exception as e:
        log.warning(
            "Earnings API lookup failed for %s: %s — cannot verify", symbol, e
        )
        return None


def next_earnings_date(symbol: str):
    """
    Return the symbol's next earnings date, or EARNINGS_EXEMPT for ETFs, or None
    when it cannot be determined (caller should fail OPEN). Never raises.
    """
    sym = symbol.upper()

    # 1. Manual dict — ground truth, always first
    if sym in config.EARNINGS_BLACKOUT:
        try:
            return date.fromisoformat(config.EARNINGS_BLACKOUT[sym])
        except ValueError:
            log.warning(
                "EARNINGS_BLACKOUT[%s] = %r is not an ISO date — ignoring",
                sym, config.EARNINGS_BLACKOUT[sym],
            )

    # 2. Known ETFs — exempt (never fail-open by accident)
    if sym in config.KNOWN_ETFS:
        return EARNINGS_EXEMPT

    # 3. API fallback for unknown single names
    if config.EARNINGS_API_ENABLED:
        return _fetch_earnings_from_api(sym)

    # 4. Nothing available
    return None
