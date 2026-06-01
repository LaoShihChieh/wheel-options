"""
Persistent per-symbol wheel state for cross-run observability.

wheel_state.json schema:
  { "<SYMBOL>": { state, shares, avg_cost, option_symbol, option_type,
                  strike, expiry, dte, last_seen_utc } }

Never raises — a missing or corrupt file is treated as empty and logged.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("state_store")

_STATE_FILE = Path("wheel_state.json")

# Wheel state labels
CASH = "CASH"              # no shares, no short options
SHORT_PUT = "SHORT_PUT"    # short put open (position or pending sell order)
LONG_SHARES = "LONG_SHARES"  # >= 100 shares, no short options
COVERED = "COVERED"        # short call open
PARTIAL = "PARTIAL"        # 0 < shares < 100, no short options
UNKNOWN = "UNKNOWN"        # e.g. both short put and short call simultaneously


def load() -> dict:
    """Return the full state dict keyed by symbol; {} on any error."""
    if not _STATE_FILE.exists():
        return {}
    try:
        raw = _STATE_FILE.read_text()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("top-level JSON is not an object")
        return data
    except Exception as e:
        log.warning("wheel_state.json unreadable (%s) — treating as empty", e)
        return {}


def save(state: dict) -> None:
    """Write full state dict to wheel_state.json; logs on error, never raises."""
    try:
        _STATE_FILE.write_text(json.dumps(state, indent=2, default=str))
    except Exception as e:
        log.error("Failed to write wheel_state.json: %s", e)


def make_entry(
    state: str,
    shares: float,
    avg_cost: float,
    option_symbol: Optional[str],
    option_type: Optional[str],
    strike: Optional[float],
    expiry: Optional[str],
    dte: Optional[int],
) -> dict:
    return {
        "state": state,
        "shares": shares,
        "avg_cost": avg_cost,
        "option_symbol": option_symbol,
        "option_type": option_type,
        "strike": strike,
        "expiry": expiry,
        "dte": dte,
        "last_seen_utc": datetime.now(timezone.utc).isoformat(),
    }
