#!/usr/bin/env python3
"""
Wheel strategy bot — sell cash-secured puts / covered calls on each symbol in UNDERLYINGS.
Run once per trading day (e.g., 30 min after the open).

State machine per symbol each invocation:
  no shares + no short put   → sell cash-secured PUT
  short put open             → hold
  ≥100 shares + no short call → sell covered CALL
  short call open            → hold
"""
from __future__ import annotations

import logging
import logging.handlers
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from alpaca.data.historical.option import OptionHistoricalDataClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import (
    AssetClass,
    OrderSide,
    OrderType,
    PositionSide,
    QueryOrderStatus,
    TimeInForce,
)
from alpaca.trading.requests import GetOrdersRequest, LimitOrderRequest

import config
import state_store
from selection import (
    Contract as _Contract,
    EARNINGS_EXEMPT as _EARNINGS_EXEMPT,
    compute_hv as _compute_hv,
    fetch_chain as _fetch_chain,
    find_contract as _find_contract,
    get_all_expirations as _get_all_expirations,
    iv_rank as _iv_rank,
    load_iv_history as _load_iv_history,
    next_earnings_date as _next_earnings_date,
    option_type as _option_type,
    parse_occ as _parse_occ,
    select_expiry as _select_expiry,
    select_monthly as _select_monthly,
    underlying_price as _underlying_price,
)

# ── Logging ───────────────────────────────────────────────────────────────────
_LOG_DIR = Path("logs")
_LOG_DIR.mkdir(exist_ok=True)

log = logging.getLogger("wheel")
log.setLevel(logging.DEBUG)
_fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s")

_ch = logging.StreamHandler()
_ch.setLevel(logging.INFO)
_ch.setFormatter(_fmt)
log.addHandler(_ch)

_fh = logging.handlers.RotatingFileHandler(
    _LOG_DIR / "wheel.log", maxBytes=1_000_000, backupCount=5
)
_fh.setLevel(logging.DEBUG)
_fh.setFormatter(_fmt)
log.addHandler(_fh)

# Append-only audit trail for state transitions (never rotated/truncated)
_audit_fh = logging.FileHandler(_LOG_DIR / "transitions.log", mode="a")
_audit_fh.setLevel(logging.DEBUG)
_audit_fh.setFormatter(_fmt)
_audit_log = logging.getLogger("transitions")
_audit_log.setLevel(logging.DEBUG)
_audit_log.addHandler(_audit_fh)
_audit_log.propagate = False

# Route selection module logs through wheel's handlers
_sel_log = logging.getLogger("selection")
_sel_log.setLevel(logging.DEBUG)
_sel_log.addHandler(_ch)
_sel_log.addHandler(_fh)
_sel_log.propagate = False

# state_store logs through wheel's handlers too
_ss_log = logging.getLogger("state_store")
_ss_log.setLevel(logging.DEBUG)
_ss_log.addHandler(_ch)
_ss_log.addHandler(_fh)
_ss_log.propagate = False

# Quiet noisy HTTP libraries
for _lib in ("httpx", "httpcore", "urllib3"):
    logging.getLogger(_lib).setLevel(logging.WARNING)


# ── Tick rounding (order-specific) ───────────────────────────────────────────
def _round_tick(price: float) -> float:
    """
    Snap to standard option tick ($0.05 below $3, $0.10 at/above $3).
    Floors so sell limit prices are slightly below mid (more likely to fill).
    """
    if price <= 0:
        return 0.0
    tick = 0.05 if price < 3.00 else 0.10
    return round(math.floor(price / tick) * tick, 2)


# ── Client factory ────────────────────────────────────────────────────────────
def _build_clients() -> tuple[TradingClient, OptionHistoricalDataClient, StockHistoricalDataClient]:
    tc = TradingClient(
        api_key=config.ALPACA_API_KEY,
        secret_key=config.ALPACA_SECRET_KEY,
        paper=config.PAPER,
    )
    oc = OptionHistoricalDataClient(
        api_key=config.ALPACA_API_KEY,
        secret_key=config.ALPACA_SECRET_KEY,
    )
    sc = StockHistoricalDataClient(
        api_key=config.ALPACA_API_KEY,
        secret_key=config.ALPACA_SECRET_KEY,
    )
    return tc, oc, sc


# ── Account buying power ──────────────────────────────────────────────────────
def _fetch_buying_power(tc: TradingClient) -> float:
    """Fetch options buying power, falling back to total buying power."""
    try:
        acct = tc.get_account()
        bp = getattr(acct, "options_buying_power", None)
        if bp is None or float(bp) <= 0:
            bp = acct.buying_power
        val = float(bp)
        log.info("Account buying power: $%.2f", val)
        return val
    except Exception as e:
        log.error("get_account failed: %s", e)
        return 0.0


# ── State queries ─────────────────────────────────────────────────────────────
def _stock_position(tc: TradingClient, symbol: str) -> tuple[float, float]:
    """Return (qty, avg_entry_price); (0, 0) if not held."""
    try:
        p = tc.get_open_position(symbol)
        return float(p.qty), float(p.avg_entry_price)
    except Exception:
        return 0.0, 0.0


def _open_option_positions(tc: TradingClient, underlying: str) -> list:
    """All open option positions whose OCC symbol starts with *underlying*."""
    try:
        return [
            p for p in tc.get_all_positions()
            if p.asset_class == AssetClass.US_OPTION
            and p.symbol.upper().startswith(underlying.upper())
        ]
    except Exception as e:
        log.error("[%s] get_all_positions failed: %s", underlying, e)
        return []


def _open_option_orders(tc: TradingClient, underlying: str) -> list:
    """All open option orders whose OCC symbol starts with *underlying*."""
    try:
        orders = tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN))
        return [
            o for o in orders
            if getattr(o, "asset_class", None) == AssetClass.US_OPTION
            and o.symbol.upper().startswith(underlying.upper())
        ]
    except Exception as e:
        log.error("[%s] get_orders failed: %s", underlying, e)
        return []


# ── Expiry selection ──────────────────────────────────────────────────────────
def _pick_expiry(oc: OptionHistoricalDataClient, symbol: str) -> Optional[date]:
    """Select expiry based on TENOR config; logs tenor, expiry, and DTE."""
    if config.TENOR == "monthly":
        expirations = _get_all_expirations(oc, symbol)
        expiry = _select_monthly(expirations, config.MONTHLY_MIN_DTE)
    else:
        expiry = _select_expiry(oc, symbol)

    if expiry is not None:
        dte = (expiry - date.today()).days
        log.info("[%s] tenor=%s  expiry=%s  DTE=%d", symbol, config.TENOR, expiry, dte)
    else:
        log.warning("[%s] tenor=%s: no qualifying expiry found", symbol, config.TENOR)
    return expiry


# ── Filters ───────────────────────────────────────────────────────────────────
def _liquidity_ok(contract: _Contract) -> bool:
    q = contract.snapshot.latest_quote
    if not q:
        log.warning("%s: no quote data — skip", contract.symbol)
        return False

    bid = float(q.bid_price or 0)
    ask = float(q.ask_price or 0)

    if bid < config.MIN_PREMIUM:
        log.warning(
            "%s: bid $%.2f < MIN_PREMIUM $%.2f — skip",
            contract.symbol, bid, config.MIN_PREMIUM,
        )
        return False

    if contract.mid > 0:
        spread_pct = (ask - bid) / contract.mid
        if spread_pct > config.MAX_SPREAD_PCT:
            log.warning(
                "%s: spread %.1f%% > MAX_SPREAD_PCT %.1f%% — skip",
                contract.symbol, spread_pct * 100, config.MAX_SPREAD_PCT * 100,
            )
            return False

    return True


# ── Order submission ──────────────────────────────────────────────────────────
def _quote_ts(contract: _Contract):
    """Timestamp of the quote the limit price is derived from (or None)."""
    q = getattr(contract.snapshot, "latest_quote", None)
    return getattr(q, "timestamp", None) if q is not None else None


def _submit_sell(
    tc: TradingClient, symbol: str, mid: float, qty: int, quote_ts=None
) -> None:
    limit_price = _round_tick(mid)
    if limit_price <= 0:
        log.error("Mid $%.4f rounds to $0 after tick snap — skip", mid)
        return

    # The limit price is derived from the quote mid, which on the indicative
    # (free) feed may be ~15 min stale. Log the quote timestamp alongside it so
    # the staleness of the price the order is based on is always visible.
    ts_str = quote_ts.isoformat() if quote_ts is not None else "n/a"
    tag = "[DRY RUN] " if config.DRY_RUN else ""
    log.info(
        "%sSELL %d × %s  limit=$%.2f  (mid=$%.4f, quote_ts=%s)  DAY",
        tag, qty, symbol, limit_price, mid, ts_str,
    )

    if config.DRY_RUN:
        return

    try:
        order = tc.submit_order(LimitOrderRequest(
            symbol=symbol,
            qty=qty,
            side=OrderSide.SELL,
            type=OrderType.LIMIT,
            time_in_force=TimeInForce.DAY,
            limit_price=limit_price,
        ))
        log.info("Order submitted: id=%s  status=%s", order.id, order.status)
    except Exception as e:
        log.error("submit_order failed: %s", e)


# ── Observability: state detection + transition logging ───────────────────────

def _detect_wheel_state(
    symbol: str,
    shares: float,
    short_puts: list[str],
    short_calls: list[str],
) -> tuple[str, Optional[str], Optional[str], Optional[float], Optional[str]]:
    """
    Classify the current position into a wheel state label.
    Returns (state, option_symbol, option_type, strike, expiry_iso).
    """
    if short_puts and short_calls:
        # Ambiguous — both sides open simultaneously
        return state_store.UNKNOWN, None, None, None, None

    if short_puts:
        sym = short_puts[0]
        try:
            _, expiry, _, strike = _parse_occ(sym)
            return state_store.SHORT_PUT, sym, "put", strike, expiry.isoformat()
        except Exception:
            return state_store.SHORT_PUT, sym, "put", None, None

    if short_calls:
        sym = short_calls[0]
        try:
            _, expiry, _, strike = _parse_occ(sym)
            return state_store.COVERED, sym, "call", strike, expiry.isoformat()
        except Exception:
            return state_store.COVERED, sym, "call", None, None

    if shares >= 100 * config.NUM_CONTRACTS:
        return state_store.LONG_SHARES, None, None, None, None

    if shares > 0:
        return state_store.PARTIAL, None, None, None, None

    return state_store.CASH, None, None, None, None


def _log_state_transition(
    symbol: str,
    prior: Optional[dict],
    current_state: str,
    shares: float,
    avg_cost: float,
    option_symbol: Optional[str],
    strike: Optional[float],
    expiry_iso: Optional[str],
) -> None:
    """
    Compare current state to the persisted prior state and emit transition
    logs.  No-ops when state is unchanged (idempotent).
    All transitions are appended to transitions.log regardless of level.
    """
    if prior is None:
        msg = f"[{symbol}] INITIAL STATE: {current_state}"
        log.info(msg)
        _audit_log.info(msg)
        return

    prior_state = prior.get("state", state_store.UNKNOWN)

    if prior_state == current_state:
        return  # state unchanged — do not spam

    # ── Named loud transitions ────────────────────────────────────────────────
    if prior_state == state_store.SHORT_PUT and current_state == state_store.LONG_SHARES:
        prior_strike = prior.get("strike") or "?"
        prior_expiry = prior.get("expiry") or "?"
        msg = (
            f"[{symbol}] LIKELY PUT ASSIGNMENT: "
            f"short put {prior_strike}/{prior_expiry} gone; "
            f"now long {shares:.0f} sh @ avg_cost {avg_cost:.4f}."
        )
        log.warning(msg)
        _audit_log.warning(msg)
        return

    if (
        prior_state in (state_store.COVERED, state_store.LONG_SHARES)
        and current_state == state_store.CASH
    ):
        msg = (
            f"[{symbol}] LIKELY CALL-AWAY: "
            f"short call gone and shares gone; wheel cycle complete."
        )
        log.warning(msg)
        _audit_log.warning(msg)
        return

    # ── All other state changes ───────────────────────────────────────────────
    msg = f"[{symbol}] TRANSITION: {prior_state} → {current_state}"
    log.info(msg)
    _audit_log.info(msg)


# ── Volatility gates (PUT ENTRY ONLY) ────────────────────────────────────────
def _tenor_key() -> str:
    """Map the bot's TENOR to the screener's iv_history tenor key."""
    return "M" if config.TENOR == "monthly" else "W"


def _put_vol_gates_ok(
    sc: StockHistoricalDataClient,
    symbol: str,
    contract: _Contract,
) -> bool:
    """
    Evaluate the optional volatility gates for a NEW cash-secured put.

    Returns True if every ENABLED gate passes (and True when a gate's input
    can't be computed — fail OPEN, never shut). Returns False only when an
    enabled gate has a valid input that fails its threshold.

    Put-entry only; never called from the covered-call leg. When both gates are
    disabled this is a no-op (no extra work, no extra logging) so default
    behavior is unchanged.
    """
    if config.IV_HV_MIN <= 0 and config.IV_RANK_MIN <= 0:
        return True  # gates disabled — behavior unchanged

    # Contract IV from the option snapshot
    try:
        raw_iv = contract.snapshot.implied_volatility
    except Exception:
        raw_iv = None
    iv = float(raw_iv) if raw_iv else None

    # Realized HV only needed for the IV/HV gate (reused from selection.py)
    hv = _compute_hv(sc, symbol) if config.IV_HV_MIN > 0 else None
    iv_hv = (iv / hv) if (iv is not None and hv not in (None, 0)) else None

    # IV rank only needed for the IV-rank gate (from the screener's cache)
    tkey = _tenor_key()
    iv_rank_pct: Optional[float] = None
    coverage = 0
    if config.IV_RANK_MIN > 0 and iv is not None:
        hist = _load_iv_history()
        r01, coverage = _iv_rank(hist, symbol, tkey, iv)
        iv_rank_pct = r01 * 100 if r01 is not None else None

    # Gate-input dump so any skip is explainable from the log
    log.info(
        "[%s] put gate inputs: IV=%s  HV=%s  IV/HV=%s  IV-rank=%s "
        "(coverage=%dd, tenor=%s)",
        symbol,
        f"{iv:.3f}" if iv is not None else "n/a",
        f"{hv:.3f}" if hv is not None else "n/a",
        f"{iv_hv:.2f}" if iv_hv is not None else "n/a",
        f"{iv_rank_pct:.0f}" if iv_rank_pct is not None else "n/a",
        coverage, tkey,
    )

    # ── Gate 1: IV / realized-HV ─────────────────────────────────────────────
    if config.IV_HV_MIN > 0:
        if iv_hv is None:
            log.warning(
                "[%s] IV/HV gate ENABLED but uncomputable (IV=%s, HV=%s) — "
                "allowing trade (fail open)", symbol, iv, hv,
            )
        elif iv_hv < config.IV_HV_MIN:
            log.info(
                "[%s] IV/HV gate: %.2f < IV_HV_MIN %.2f — skip",
                symbol, iv_hv, config.IV_HV_MIN,
            )
            return False
        else:
            log.info(
                "[%s] IV/HV gate: %.2f >= IV_HV_MIN %.2f — pass",
                symbol, iv_hv, config.IV_HV_MIN,
            )

    # ── Gate 2: IV rank (cache-warmup aware) ─────────────────────────────────
    if config.IV_RANK_MIN > 0:
        if iv is None:
            log.warning(
                "[%s] IV-rank gate ENABLED but contract IV unavailable — "
                "allowing trade (fail open)", symbol,
            )
        elif coverage < config.IV_RANK_MIN_COVERAGE:
            log.warning(
                "[%s] IV-rank gate SKIPPED: cache coverage %dd < "
                "IV_RANK_MIN_COVERAGE %dd — rank untrustworthy, allowing trade "
                "(cache needs warmup; run screen.py daily to build it)",
                symbol, coverage, config.IV_RANK_MIN_COVERAGE,
            )
        elif iv_rank_pct is None:
            log.warning(
                "[%s] IV-rank gate ENABLED but rank uncomputable despite %dd "
                "coverage — allowing trade (fail open)", symbol, coverage,
            )
        elif iv_rank_pct < config.IV_RANK_MIN:
            log.info(
                "[%s] IV-rank gate: %.0f < IV_RANK_MIN %.0f — skip",
                symbol, iv_rank_pct, config.IV_RANK_MIN,
            )
            return False
        else:
            log.info(
                "[%s] IV-rank gate: %.0f >= IV_RANK_MIN %.0f — pass",
                symbol, iv_rank_pct, config.IV_RANK_MIN,
            )

    return True


# ── Earnings-proximity gate (PUT ENTRY ONLY) ─────────────────────────────────
def _earnings_clear_for_put(symbol: str, expiry: date) -> bool:
    """
    Earnings-proximity gate for a NEW cash-secured put. Returns True if clear to
    sell (or filter disabled / earnings unverifiable → fail OPEN).

    Blocks only when an earnings date falls within the holding period:
    today <= D <= expiry + EARNINGS_BUFFER_DAYS. Earnings after that window is
    fine — the short put has already expired by then.

    PUT ENTRY ONLY. Never applied to covered calls: on the call leg an earnings
    gap-up just calls you away (the good exit), and a gap-down is cushioned by
    the call premium — so earnings is not the risk to manage there.
    """
    if not config.EARNINGS_FILTER_ENABLED:
        return True

    ed = _next_earnings_date(symbol)

    if ed == _EARNINGS_EXEMPT:
        log.info("[%s] earnings filter: ETF, exempt", symbol)
        return True

    if ed is None:
        log.warning(
            "[%s] earnings filter: could not verify earnings date — "
            "allowing trade (fail open)", symbol,
        )
        return True

    window_end = expiry + timedelta(days=config.EARNINGS_BUFFER_DAYS)
    buf = f" (+{config.EARNINGS_BUFFER_DAYS}d buffer)" if config.EARNINGS_BUFFER_DAYS else ""
    if date.today() <= ed <= window_end:
        log.info(
            "[%s] earnings %s falls before expiry %s%s — skip",
            symbol, ed, expiry, buf,
        )
        return False

    log.info(
        "[%s] earnings %s after expiry %s%s — clear",
        symbol, ed, expiry, buf,
    )
    return True


# ── Strategy legs ─────────────────────────────────────────────────────────────
def _sell_csp(
    tc: TradingClient,
    oc: OptionHistoricalDataClient,
    sc: StockHistoricalDataClient,
    symbol: str,
    remaining_bp: float,
) -> float:
    """
    Sell a cash-secured put for *symbol*.
    Checks collateral against remaining_bp and decrements it on success (even in DRY_RUN).
    Returns updated remaining_bp.
    """
    log.info("[%s] ─── Leg: cash-secured put ───", symbol)

    try:
        px = _underlying_price(sc, symbol)
    except Exception as e:
        log.error("[%s] Cannot read price: %s", symbol, e)
        return remaining_bp
    if px <= 0:
        log.error("[%s] Zero price returned — abort", symbol)
        return remaining_bp
    log.info("[%s] Price: $%.4f", symbol, px)

    expiry = _pick_expiry(oc, symbol)
    if not expiry:
        return remaining_bp

    chain = _fetch_chain(oc, symbol, "put", expiry)
    if not chain:
        log.error("[%s] Empty put chain for %s — abort", symbol, expiry)
        return remaining_bp
    log.debug("[%s] Put contracts fetched: %d", symbol, len(chain))

    contract = _find_contract(
        chain, "put",
        config.PUT_TARGET_DELTA, px, config.PUT_PCT_OTM,
    )
    if not contract:
        log.warning("[%s] No suitable put contract — abort", symbol)
        return remaining_bp

    if not _liquidity_ok(contract):
        return remaining_bp

    # Optional volatility gates (put entry only). A gated skip is normal data,
    # not an error: sell nothing, stay CASH, reserve no BP.
    if not _put_vol_gates_ok(sc, symbol, contract):
        log.info("[%s] put entry gated by volatility filter — no order this cycle", symbol)
        return remaining_bp

    # Optional earnings-proximity gate (put entry only). Same skip semantics.
    if not _earnings_clear_for_put(symbol, contract.expiry):
        log.info("[%s] put entry gated by earnings filter — no order this cycle", symbol)
        return remaining_bp

    collateral = (contract.strike * 100 - contract.mid * 100) * config.NUM_CONTRACTS
    log.info(
        "[%s] CSP collateral required: $%.2f  remaining BP: $%.2f",
        symbol, collateral, remaining_bp,
    )
    if collateral > remaining_bp:
        log.warning(
            "[%s] Insufficient buying power ($%.2f available < $%.2f required) — skip",
            symbol, remaining_bp, collateral,
        )
        return remaining_bp

    log.info(
        "[%s] Placing CSP: %s  strike=$%.2f  expiry=%s  mid=$%.3f  contracts=%d",
        symbol, contract.symbol, contract.strike, contract.expiry, contract.mid, config.NUM_CONTRACTS,
    )
    _submit_sell(tc, contract.symbol, contract.mid, config.NUM_CONTRACTS, _quote_ts(contract))
    remaining_bp -= collateral
    log.info("[%s] Remaining BP after CSP reservation: $%.2f", symbol, remaining_bp)
    return remaining_bp


def _sell_covered_call(
    tc: TradingClient,
    oc: OptionHistoricalDataClient,
    sc: StockHistoricalDataClient,
    symbol: str,
    shares: float,
    avg_cost: float,
) -> None:
    log.info("[%s] ─── Leg: covered call ───", symbol)

    if shares < 100 * config.NUM_CONTRACTS:
        log.error(
            "[%s] Only %.0f shares; need %d for %d contract(s) — abort",
            symbol, shares, 100 * config.NUM_CONTRACTS, config.NUM_CONTRACTS,
        )
        return

    try:
        px = _underlying_price(sc, symbol)
    except Exception as e:
        log.error("[%s] Cannot read price: %s", symbol, e)
        return
    if px <= 0:
        log.error("[%s] Zero price returned — abort", symbol)
        return
    log.info("[%s] Price: $%.4f  avg_cost: $%.4f", symbol, px, avg_cost)

    if avg_cost <= 0:
        log.warning(
            "[%s] cost basis unavailable; covered-call floor cannot be verified",
            symbol,
        )

    expiry = _pick_expiry(oc, symbol)
    if not expiry:
        return

    chain = _fetch_chain(oc, symbol, "call", expiry)
    if not chain:
        log.error("[%s] Empty call chain for %s — abort", symbol, expiry)
        return
    log.debug("[%s] Call contracts fetched: %d", symbol, len(chain))

    # ── Determine the strike floor based on basis-floor config ───────────────
    if not config.ALLOW_CALLS_BELOW_BASIS:
        # Default: hard floor at avg_cost (original behavior)
        min_strike: Optional[float] = avg_cost
        log.info(
            "[%s] floor ON: cheapest qualifying call >= basis $%.4f",
            symbol, avg_cost,
        )
    else:
        # Floor relaxed — compute cap from MAX_BASIS_LOSS_PCT if set
        if config.MAX_BASIS_LOSS_PCT > 0 and avg_cost > 0:
            min_strike = avg_cost * (1.0 - config.MAX_BASIS_LOSS_PCT)
            log.info(
                "[%s] floor RELAXED (ALLOW_CALLS_BELOW_BASIS=True): "
                "min_strike=%.4f  (basis=%.4f × (1−%.0f%% cap))",
                symbol, min_strike, avg_cost, config.MAX_BASIS_LOSS_PCT * 100,
            )
        else:
            min_strike = None
            log.info(
                "[%s] floor OFF (ALLOW_CALLS_BELOW_BASIS=True, no cap): "
                "any strike allowed  (basis=%.4f)",
                symbol, avg_cost,
            )

    contract = _find_contract(
        chain, "call",
        config.CALL_TARGET_DELTA, px, config.CALL_PCT_OTM,
        min_strike=min_strike,
    )
    if not contract:
        if not config.ALLOW_CALLS_BELOW_BASIS:
            log.warning(
                "[%s] No call with strike >= avg_cost $%.4f — abort",
                symbol, avg_cost,
            )
        elif min_strike is not None:
            log.warning(
                "[%s] No call with strike >= MAX_BASIS_LOSS floor $%.4f — abort",
                symbol, min_strike,
            )
        else:
            log.warning("[%s] No qualifying call found — abort", symbol)
        return

    if not _liquidity_ok(contract):
        return

    # ── Floor check log + below-basis WARNING ────────────────────────────────
    if avg_cost > 0:
        below_basis = contract.strike < avg_cost
        if not below_basis:
            log.info(
                "[%s] CC floor check: chosen strike $%.2f >= basis $%.4f → SATISFIED",
                symbol, contract.strike, avg_cost,
            )
        else:
            # Strike is below cost basis — make the consequences explicit
            qty = config.NUM_CONTRACTS
            stock_loss   = (contract.strike - avg_cost) * 100 * qty   # negative
            call_premium = contract.mid * 100 * qty
            net_if_away  = stock_loss + call_premium
            msg = (
                f"[{symbol}] SELLING CALL BELOW BASIS: "
                f"strike ${contract.strike:.2f} < cost ${avg_cost:.4f}; "
                f"if assigned, realized stock loss ${stock_loss:.2f} "
                f"plus ${call_premium:.2f} premium = net ${net_if_away:.2f} per cycle."
            )
            log.warning(msg)
            _audit_log.warning(msg)
            log.info(
                "[%s] Per-share P&L if called away: "
                "stock=%.4f + premium=%.4f/sh = net %.4f/sh",
                symbol,
                contract.strike - avg_cost,
                contract.mid,
                (contract.strike - avg_cost) + contract.mid,
            )
    else:
        log.info(
            "[%s] CC floor check: chosen strike $%.2f / cost_basis UNKNOWN",
            symbol, contract.strike,
        )

    log.info(
        "[%s] Placing CC: %s  strike=$%.2f  expiry=%s  mid=$%.3f  contracts=%d",
        symbol, contract.symbol, contract.strike, contract.expiry, contract.mid,
        config.NUM_CONTRACTS,
    )
    _submit_sell(tc, contract.symbol, contract.mid, config.NUM_CONTRACTS, _quote_ts(contract))


# ── Per-symbol state machine ──────────────────────────────────────────────────
def _run_symbol(
    tc: TradingClient,
    oc: OptionHistoricalDataClient,
    sc: StockHistoricalDataClient,
    symbol: str,
    remaining_bp: float,
    store: dict,
) -> float:
    """
    Run the wheel state machine for one symbol.
    Returns updated remaining_bp (only the CSP leg decrements it).
    Mutates *store* in-place with the detected state for this symbol.
    """
    log.info("[%s] ── Symbol start ──", symbol)

    shares, avg_cost = _stock_position(tc, symbol)
    opt_positions = _open_option_positions(tc, symbol)
    opt_orders = _open_option_orders(tc, symbol)

    log.info("[%s] Shares: %.0f  avg_cost: $%.4f", symbol, shares, avg_cost)
    log.info(
        "[%s] Open option positions: %d  open option orders: %d",
        symbol, len(opt_positions), len(opt_orders),
    )

    short_puts: list[str] = []
    short_calls: list[str] = []

    for pos in opt_positions:
        ot = _option_type(pos.symbol)
        if pos.side == PositionSide.SHORT:
            (short_puts if ot == "put" else short_calls).append(pos.symbol)

    for order in opt_orders:
        ot = _option_type(order.symbol)
        if order.side == OrderSide.SELL:
            (short_puts if ot == "put" else short_calls).append(order.symbol)

    if short_puts:
        log.info("[%s] Short puts:  %s", symbol, short_puts)
    if short_calls:
        log.info("[%s] Short calls: %s", symbol, short_calls)

    # ── Observability block (instrumentation only — no order logic) ───────────

    wheel_state, opt_sym, opt_type, opt_strike, opt_expiry = _detect_wheel_state(
        symbol, shares, short_puts, short_calls
    )

    opt_dte: Optional[int] = None
    if opt_expiry:
        try:
            opt_dte = (date.fromisoformat(opt_expiry) - date.today()).days
        except Exception:
            pass

    # Per-symbol state dump (one line per run)
    log.info(
        "[%s] STATE=%s shares=%.0f avg_cost=%.4f option=%s strike=%s expiry=%s dte=%s",
        symbol,
        wheel_state,
        shares,
        avg_cost,
        opt_sym or "none",
        f"${opt_strike:.2f}" if opt_strike is not None else "-",
        opt_expiry or "-",
        str(opt_dte) if opt_dte is not None else "-",
    )

    # Cost-basis warning when holding shares but basis is missing
    if wheel_state in (state_store.LONG_SHARES, state_store.COVERED) and avg_cost <= 0:
        log.warning(
            "[%s] cost basis unavailable; covered-call floor cannot be verified",
            symbol,
        )

    # Transition detection (compare to persisted prior state)
    _log_state_transition(
        symbol,
        store.get(symbol),
        wheel_state,
        shares,
        avg_cost,
        opt_sym,
        opt_strike,
        opt_expiry,
    )

    # Persist detected state for next run
    store[symbol] = state_store.make_entry(
        state=wheel_state,
        shares=shares,
        avg_cost=avg_cost,
        option_symbol=opt_sym,
        option_type=opt_type,
        strike=opt_strike,
        expiry=opt_expiry,
        dte=opt_dte,
    )

    # ── State machine (behavior unchanged) ───────────────────────────────────
    if short_puts:
        log.info("[%s] STATE: short put open → hold, nothing to do", symbol)
        return remaining_bp

    if short_calls:
        log.info("[%s] STATE: short call open → hold, nothing to do", symbol)
        return remaining_bp

    if shares >= 100 * config.NUM_CONTRACTS:
        log.info("[%s] STATE: %.0f shares held, no short call → sell covered call", symbol, shares)
        _sell_covered_call(tc, oc, sc, symbol, shares, avg_cost)
        return remaining_bp

    log.info("[%s] STATE: no covered position, no short put → sell cash-secured put", symbol)
    return _sell_csp(tc, oc, sc, symbol, remaining_bp)


# ── Data-posture safety interlock ─────────────────────────────────────────────
def _data_posture_interlock() -> None:
    """
    HARD SAFETY INTERLOCK: real live trading on delayed/indicative option data
    means limit prices come off stale quotes — exactly the silent failure Alpaca
    warns about. Does NOT block (the user may accept it), but makes it unmissable.
    """
    if (not config.DRY_RUN) and (not config.PAPER) and config.OPTION_DATA_FEED != "opra":
        log.warning("!" * 72)
        log.warning(
            "LIVE TRADING ON DELAYED/INDICATIVE DATA — limit prices are computed "
            "off stale quotes; real-time OPRA (Algo Trader Plus) is recommended "
            "before live. (OPTION_DATA_FEED=%s, DRY_RUN=false, PAPER=false)",
            config.OPTION_DATA_FEED,
        )
        log.warning("!" * 72)


# ── Entry point ───────────────────────────────────────────────────────────────
def run() -> None:
    log.info("=" * 60)
    log.info(
        "Wheel bot start  underlyings=%s  tenor=%s  paper=%s  dry_run=%s  option_feed=%s",
        config.UNDERLYINGS, config.TENOR, config.PAPER, config.DRY_RUN,
        config.OPTION_DATA_FEED,
    )

    _data_posture_interlock()

    tc, oc, sc = _build_clients()
    remaining_bp = _fetch_buying_power(tc)

    store = state_store.load()

    for symbol in config.UNDERLYINGS:
        try:
            remaining_bp = _run_symbol(tc, oc, sc, symbol, remaining_bp, store)
        except Exception as e:
            log.error("[%s] Unexpected error — skipping symbol: %s", symbol, e)

    state_store.save(store)
    log.info("Wheel bot complete  remaining_bp=$%.2f", remaining_bp)


if __name__ == "__main__":
    run()
