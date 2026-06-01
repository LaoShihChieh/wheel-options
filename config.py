"""
All tunable parameters for the wheel bot and screener.
Values are read from environment / .env at import time.
"""
import json
import os
import re
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ── Broker ────────────────────────────────────────────────────────────────────
ALPACA_API_KEY: str = os.environ["ALPACA_API_KEY"]
ALPACA_SECRET_KEY: str = os.environ["ALPACA_SECRET_KEY"]
# Paper mode is ON unless ALPACA_PAPER is explicitly set to "false"
PAPER: bool = os.getenv("ALPACA_PAPER", "true").lower() != "false"

# ── Option data feed posture ──────────────────────────────────────────────────
# Which Alpaca options feed the LIVE bot/screener request (the backtest uses
# historical bars and is unaffected).
#   "indicative" (DEFAULT) — free indicative/delayed feed (~15 min). Fine for
#       PAPER validation. Alpaca warns indicative prices "should not be used for
#       live trading decisions" — i.e. NOT for live order pricing.
#   "opra" — real-time OPRA. Requires an Algo Trader Plus subscription; without
#       it the API returns "OPRA agreement is not signed".
# Anything else falls back to the safe free default ("indicative").
OPTION_DATA_FEED: str = os.getenv("OPTION_DATA_FEED", "indicative").lower()
if OPTION_DATA_FEED not in ("indicative", "opra"):
    OPTION_DATA_FEED = "indicative"

# ── Strategy ──────────────────────────────────────────────────────────────────

# Tenor: "weekly" uses the nearest Friday expiry; "monthly" uses standard OPEX.
TENOR: str = os.getenv("TENOR", "monthly").lower()
if TENOR not in ("weekly", "monthly"):
    raise ValueError(f"TENOR must be 'weekly' or 'monthly', got {TENOR!r}")

# Minimum DTE for the monthly expiry selector.
MONTHLY_MIN_DTE: int = int(os.getenv("MONTHLY_MIN_DTE", "14"))

# List of underlyings to wheel.
# Priority: UNDERLYINGS env > UNDERLYING env (legacy single-symbol) > default.
def _parse_underlyings() -> list[str]:
    env_multi = os.getenv("UNDERLYINGS", "").strip()
    if env_multi:
        return [t for t in re.split(r"[,\s]+", env_multi) if t]
    env_single = os.getenv("UNDERLYING", "").strip()
    if env_single:
        return [env_single]
    return ["VALE"]

UNDERLYINGS: list[str] = _parse_underlyings()
UNDERLYING: str = UNDERLYINGS[0]  # legacy alias

# Minimum calendar days to expiration when selecting a weekly contract
MIN_DTE: int = int(os.getenv("MIN_DTE", "2"))

# Delta targets for contract selection (absolute value; puts have negative delta).
#
# PUT_TARGET_DELTA: lower delta = further OTM = ~lower assignment probability,
#   but less premium collected. Default 0.20 (was 0.30) to take less assignment
#   risk per cycle. Tunable via env.
#   Note: further-OTM puts have smaller premiums, so lower delta will trip the
#   MIN_PREMIUM filter more often on lower-priced names — that is expected;
#   the entry path skips-and-logs that cycle, it does not error.
#
# CALL_TARGET_DELTA: deliberately NOT lowered, and asymmetric to the put side.
#   On the put side, assignment is the risk we want to reduce. On the
#   covered-call side, getting called away is the GOOD outcome — it completes
#   the wheel cycle at a profit and frees capital — so we don't push call delta
#   further OTM the way we do for puts.
PUT_TARGET_DELTA: float = float(os.getenv("PUT_TARGET_DELTA", "0.20"))
CALL_TARGET_DELTA: float = float(os.getenv("CALL_TARGET_DELTA", "0.30"))

# Percent-OTM fallback when greeks are unavailable (0.05 = 5%)
PUT_PCT_OTM: float = float(os.getenv("PUT_PCT_OTM", "0.05"))
CALL_PCT_OTM: float = float(os.getenv("CALL_PCT_OTM", "0.05"))

# How many contracts to trade each leg
NUM_CONTRACTS: int = int(os.getenv("NUM_CONTRACTS", "1"))

# ── Volatility gates on NEW put entry (optional; PUT ENTRY ONLY) ──────────────
# Two INDEPENDENT gates that block opening a new cash-secured put when you are
# not being paid enough for the volatility. Both default OFF, so existing
# behavior is unchanged. A new put must pass ALL enabled gates. These never
# gate covered calls (those manage existing shares — a different decision).

# IV/HV gate: only sell a put if (contract IV / realized HV) >= IV_HV_MIN.
# 0.0 = disabled. Realized HV = annualized stdev of daily log returns over ~252
# bars (selection.compute_hv, the same formula the screener uses). Works day one.
IV_HV_MIN: float = float(os.getenv("IV_HV_MIN", "0.0"))

# IV-rank gate: only sell a put if IV rank (0-100) >= IV_RANK_MIN, read from
# iv_history.json (the forward-built cache the screener maintains). 0 = disabled.
# Needs cache warmup — see IV_RANK_MIN_COVERAGE.
IV_RANK_MIN: float = float(os.getenv("IV_RANK_MIN", "0"))
if not 0.0 <= IV_RANK_MIN <= 100.0:
    raise ValueError(f"IV_RANK_MIN must be in [0, 100], got {IV_RANK_MIN}")

# Minimum days of IV history for the symbol+tenor before the IV-rank gate is
# trusted. If IV_RANK_MIN is enabled but coverage is below this, DO NOT block:
# allow the trade and log a loud WARNING. (Blocking every trade for the first
# ~20 days because the cache is empty would be a broken-by-default footgun.)
IV_RANK_MIN_COVERAGE: int = int(os.getenv("IV_RANK_MIN_COVERAGE", "20"))

# ── Earnings-proximity filter on NEW put entry (optional; PUT ENTRY ONLY) ─────
# Blocks selling a new CSP when an earnings announcement falls within the
# holding period. Targets overnight earnings-gap assignment risk on single
# stocks. Default OFF, fail-open. Never gates covered calls.
EARNINGS_FILTER_ENABLED: bool = (
    os.getenv("EARNINGS_FILTER_ENABLED", "false").lower() in ("true", "1", "yes")
)

# Manual ticker -> next earnings date (ISO). The RELIABLE core source: always
# consulted, no network needed, ALWAYS takes precedence over the API. Parsed
# from env as JSON, e.g. EARNINGS_BLACKOUT='{"F": "2026-07-29", "VALE": "2026-07-30"}'.
def _parse_earnings_blackout() -> dict[str, str]:
    raw = os.getenv("EARNINGS_BLACKOUT", "").strip()
    if not raw:
        return {}
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            return {str(k).upper(): str(v) for k, v in d.items()}
    except Exception:
        pass
    return {}

EARNINGS_BLACKOUT: dict[str, str] = _parse_earnings_blackout()

# Also skip if earnings falls within this many days AFTER expiry (cushion for
# assignment + holding across the event).
EARNINGS_BUFFER_DAYS: int = int(os.getenv("EARNINGS_BUFFER_DAYS", "0"))

# Optional free earnings-calendar API fallback (Finnhub) for symbols not in the
# manual dict. Manual dict always wins. Key from EARNINGS_API_KEY in .env.
EARNINGS_API_ENABLED: bool = (
    os.getenv("EARNINGS_API_ENABLED", "false").lower() in ("true", "1", "yes")
)
EARNINGS_API_KEY: str = os.getenv("EARNINGS_API_KEY", "")

# ETFs have no earnings → treated as EXEMPT (explicitly cleared, never
# fail-open by accident). Built-in set, extendable via EARNINGS_ETFS env
# (comma/space separated) for any other symbol the user tags as an ETF.
_DEFAULT_ETFS = {
    "XLF", "XLE", "XLU", "XLK", "XLV", "XLI", "XLP", "XLY", "XLB", "XLRE", "XLC",
    "SLV", "GLD", "GDX", "GDXJ", "IWM", "QQQ", "SPY", "DIA", "FXI", "EEM", "EFA",
    "VTI", "VOO", "TLT", "HYG", "ARKK", "SMH", "KRE",
}
def _parse_etfs() -> set[str]:
    extra = os.getenv("EARNINGS_ETFS", "")
    extras = {t.strip().upper() for t in re.split(r"[,\s]+", extra) if t.strip()}
    return _DEFAULT_ETFS | extras

KNOWN_ETFS: set[str] = _parse_etfs()

# ── Covered-call basis floor ─────────────────────────────────────────────────
# When False (default): strike >= avg_cost is required. Behavior unchanged.
# When True: the floor is relaxed; the bot may sell a call below cost basis.
# This is a real-money strategy decision — change deliberately.
ALLOW_CALLS_BELOW_BASIS: bool = (
    os.getenv("ALLOW_CALLS_BELOW_BASIS", "false").lower() in ("true", "1", "yes")
)

# Cap on per-share locked-in loss when selling a call below basis.
# 0.0 = disabled (no cap; any strike above the option-chain minimum is fine).
# Example: avg_cost=10.00, MAX_BASIS_LOSS_PCT=0.05 → min_strike=9.50.
# Ignored when ALLOW_CALLS_BELOW_BASIS=False.
MAX_BASIS_LOSS_PCT: float = float(os.getenv("MAX_BASIS_LOSS_PCT", "0.0"))
if not 0.0 <= MAX_BASIS_LOSS_PCT < 1.0:
    raise ValueError(
        f"MAX_BASIS_LOSS_PCT must be in [0, 1), got {MAX_BASIS_LOSS_PCT}"
    )

# ── Risk filters ──────────────────────────────────────────────────────────────
# Skip if option bid is below this amount (protects against illiquid junk)
MIN_PREMIUM: float = float(os.getenv("MIN_PREMIUM", "0.05"))

# Skip if (ask − bid) / mid exceeds this fraction (0.25 = 25%)
MAX_SPREAD_PCT: float = float(os.getenv("MAX_SPREAD_PCT", "0.25"))

# When True, log the intended order instead of submitting it
DRY_RUN: bool = os.getenv("DRY_RUN", "true").lower() != "false"

# ── Screener ──────────────────────────────────────────────────────────────────
# Watchlist: reads watchlist.txt (one ticker per line, # comments ok) if present;
# falls back to WATCHLIST env var (comma-separated) or the built-in seed list.
def _load_watchlist() -> list[str]:
    wl_file = Path("watchlist.txt")
    if wl_file.exists():
        return [
            t.strip() for t in wl_file.read_text().splitlines()
            if t.strip() and not t.strip().startswith("#")
        ]
    env_val = os.getenv("WATCHLIST", "")
    if env_val:
        return [t.strip() for t in env_val.split(",") if t.strip()]
    return ["NIO", "LCID", "BTG", "PLUG", "VALE"]

WATCHLIST: list[str] = _load_watchlist()

# Optional price band for screener PASS/FAIL (0 = disabled)
SCREEN_MIN_PRICE: float = float(os.getenv("SCREEN_MIN_PRICE", "0"))
SCREEN_MAX_PRICE: float = float(os.getenv("SCREEN_MAX_PRICE", "0"))

# Cash available to secure puts — drives collateral sizing and FIT flags.
SCREEN_CAPITAL: float = float(os.getenv("SCREEN_CAPITAL", "10000"))

# When True, attempt a read-only fetch of the live account's options_buying_power
# (falls back to buying_power, then to SCREEN_CAPITAL). Never crashes.
SCREEN_BP_FROM_ACCOUNT: bool = (
    os.getenv("SCREEN_BP_FROM_ACCOUNT", "false").lower() in ("true", "1", "yes")
)

# A position is "TIGHT" if its collateral uses more than this fraction of capital.
SCREEN_TIGHT_PCT: float = float(os.getenv("SCREEN_TIGHT_PCT", "0.80"))

# ── Monitor (read-only watcher; see monitor.py) ───────────────────────────────
# Native macOS notifications for monitor events. Delivery channel is swappable
# inside monitor.notify() — add email/SMS there without touching callers.
NOTIFY_MACOS: bool = os.getenv("NOTIFY_MACOS", "true").lower() in ("true", "1", "yes")
# Mute events below this priority. One of: low | normal | high.
NOTIFY_MIN_PRIORITY: str = os.getenv("NOTIFY_MIN_PRIORITY", "low").lower()

# iMessage-to-self channel (best-effort; ADDED alongside the macOS notification,
# never replaces it). Requires an existing self-thread + yourself in Contacts —
# AppleScript can only message established "buddies". On Sonoma, Messages
# automation may be blocked from non-interactive/launchd context; failures are
# logged and ignored (macOS notification + MONITOR_EVENTS.log stay source of truth).
NOTIFY_IMESSAGE: bool = os.getenv("NOTIFY_IMESSAGE", "false").lower() in ("true", "1", "yes")
# Your own phone number ("+15551234567") or Apple ID email.
NOTIFY_IMESSAGE_TO: str = os.getenv("NOTIFY_IMESSAGE_TO", "")
