#!/usr/bin/env python3
"""
monitor.py — read-only state-change detector + notifier for the wheel bot.

STRICTLY READ-ONLY against Alpaca: it only ever calls get_all_positions,
get_orders, and get_order_by_id. It NEVER places, cancels, or modifies an order.
It is fully independent of wheel.py (separate file, separate state file) so it
keeps working even if the trader has a bug.

Snapshot-and-diff: each run fetches current Alpaca state, diffs it against
monitor_state.json, emits an event per change (de-duped across runs), appends
events to MONITOR_EVENTS.log, and fires a macOS notification per NEW event.

CLI:
  python3 monitor.py                      # detect + notify (scheduled mode)
  python3 monitor.py --uncurated          # print events not yet curated into DEPLOYMENT_LOG.md
  python3 monitor.py --mark-curated       # advance the curation marker to now (deliberate step)
  python3 monitor.py --simulate-current F # TEST-ONLY: load "current" state from a JSON file
                                          #   instead of Alpaca (zero Alpaca calls). For forced-event tests.

Curation: this script NEVER writes DEPLOYMENT_LOG.md. MONITOR_EVENTS.log is the
raw feed; the deployment log is the human/Claude-edited story. See CURATION_PROMPT.md.
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

# Reuse the project's config/credential loading and OCC parsing — do NOT
# duplicate. (config.py loads .env; selection.parse_occ is pure.) Importing
# selection/config does not import wheel.py, so the monitor stays independent
# of the trader.
import config
from selection import parse_occ

from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass, QueryOrderStatus
from alpaca.trading.requests import GetOrdersRequest

# ── Paths ─────────────────────────────────────────────────────────────────────
STATE_FILE = Path("monitor_state.json")
EVENTS_LOG = Path("MONITOR_EVENTS.log")
_LOG_DIR = Path("logs")
_LOG_DIR.mkdir(exist_ok=True)
_TRANSITIONS_LOG = _LOG_DIR / "transitions.log"
_WHEEL_LOG = _LOG_DIR / "wheel.log"
_LAUNCHD_LOG = _LOG_DIR / "launchd.log"

# ── Logging (operational; launchd captures stdout → logs/monitor.log) ─────────
log = logging.getLogger("monitor")
log.setLevel(logging.INFO)
_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(message)s"))
log.addHandler(_h)
for _noisy in ("httpx", "httpcore", "urllib3", "selection"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# ── Priority ──────────────────────────────────────────────────────────────────
_PRIORITY_RANK = {"low": 1, "normal": 2, "high": 3}


def _rank(priority: str) -> int:
    return _PRIORITY_RANK.get(priority, 1)


@dataclass
class Event:
    id: str            # stable, deterministic → de-dupe key across runs
    type: str          # ORDER_FILLED | ORDER_CANCELED | LIKELY_ASSIGNMENT | LIKELY_CALL_AWAY | HEALTH | MONITOR_INITIALIZED
    priority: str      # low | normal | high
    message: str


# ── Notification (single swappable delivery channel) ──────────────────────────
def notify(title: str, message: str, priority: str = "normal") -> None:
    """
    Single delivery point for notifications. To add a channel later (email/SMS/
    push), add it HERE — callers never change.

    Example email channel (later):
        if getattr(config, "NOTIFY_EMAIL", ""):
            _send_email(to=config.NOTIFY_EMAIL, subject=title, body=message)
        # define _send_email() with smtplib; gate on _rank(priority) too.
    """
    if _rank(priority) < _rank(config.NOTIFY_MIN_PRIORITY):
        return

    # ── Channel 1: macOS notification (UNCHANGED; source of truth alongside the
    #    events log). Runs first and independently of any other channel. ───────
    if config.NOTIFY_MACOS:
        try:
            msg = message.replace('"', "'").replace("\\", "/")
            ttl = title.replace('"', "'")
            subprocess.run(
                ["osascript", "-e",
                 f'display notification "{msg}" with title "{ttl}"'],
                check=False, timeout=10,
            )
        except Exception as e:
            log.warning("macOS notify failed: %s", e)

    # ── Channel 2: iMessage-to-self (best-effort, ADDED alongside macOS). ─────
    #    Never replaces the macOS notification, never raises, never blocks the
    #    MONITOR_EVENTS.log entry (the caller writes that BEFORE calling notify).
    #    On Sonoma, Messages automation is often blocked from launchd/
    #    non-interactive context — we log that hint and continue.
    if config.NOTIFY_IMESSAGE and config.NOTIFY_IMESSAGE_TO:
        recipient = config.NOTIFY_IMESSAGE_TO.replace('"', "")
        imsg = f"Wheel: {message}".replace('"', "'").replace("\\", "/")
        # NOTE: use "theBuddy", not "buddy" — `buddy` is a term in the Messages
        # scripting dictionary and collides when used as a variable name (it can
        # surface as a bogus «class pres» / -10003 error).
        script = (
            'tell application "Messages"\n'
            '  set svc to 1st account whose service type = iMessage\n'
            f'  set theBuddy to participant "{recipient}" of svc\n'
            f'  send "{imsg}" to theBuddy\n'
            '  end tell'
        )
        try:
            r = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode != 0:
                log.warning(
                    "iMessage send failed (rc=%s): %s | Sonoma may block Messages "
                    "automation from non-interactive/launchd context — continuing",
                    r.returncode, (r.stderr or "").strip() or "(no stderr)",
                )
        except Exception as e:
            log.warning(
                "iMessage send error: %s | Sonoma may block Messages automation "
                "from non-interactive/launchd context — continuing", e,
            )
    elif config.NOTIFY_IMESSAGE and not config.NOTIFY_IMESSAGE_TO:
        log.warning("NOTIFY_IMESSAGE=true but NOTIFY_IMESSAGE_TO is empty — skipping iMessage")


# ── State load/save ───────────────────────────────────────────────────────────
def load_state() -> Optional[dict]:
    if not STATE_FILE.exists():
        return None
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception as e:
        log.warning("monitor_state.json unreadable (%s) — treating as first run", e)
        return None


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Live fetch (READ-ONLY) ────────────────────────────────────────────────────
def _build_client() -> TradingClient:
    # Same credential/posture source as the trader. paper=config.PAPER.
    return TradingClient(
        api_key=config.ALPACA_API_KEY,
        secret_key=config.ALPACA_SECRET_KEY,
        paper=config.PAPER,
    )


def fetch_current(tc: TradingClient, prior: Optional[dict]) -> dict:
    """
    Read-only snapshot of the account. Also pre-resolves the terminal status of
    any order that was open in the prior snapshot but is no longer open, so the
    pure diff in detect_events() needs no further Alpaca calls.
    """
    option_positions: dict[str, dict] = {}
    share_positions: dict[str, dict] = {}
    for p in tc.get_all_positions():                       # READ-ONLY
        if p.asset_class == AssetClass.US_OPTION:
            option_positions[p.symbol] = {
                "qty": float(p.qty), "avg_entry": float(p.avg_entry_price),
            }
        elif p.asset_class == AssetClass.US_EQUITY:
            share_positions[p.symbol] = {
                "qty": float(p.qty), "avg_entry": float(p.avg_entry_price),
            }

    open_orders: dict[str, dict] = {}
    for o in tc.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN)):  # READ-ONLY
        if getattr(o, "asset_class", None) == AssetClass.US_OPTION:
            open_orders[str(o.id)] = {
                "symbol": o.symbol,
                "status": str(o.status),
                "filled_qty": float(o.filled_qty or 0),
            }

    # Pre-resolve orders that vanished since the prior snapshot.
    resolved: dict[str, dict] = {}
    prior_oids = set((prior or {}).get("open_orders", {}))
    for oid in prior_oids - set(open_orders):
        try:
            o = tc.get_order_by_id(oid)                    # READ-ONLY
            resolved[oid] = {
                "symbol": o.symbol,
                "status": str(o.status),
                "filled_qty": float(o.filled_qty or 0),
                "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None,
            }
        except Exception as e:
            log.warning("Could not resolve vanished order %s: %s", oid, e)

    return {
        "open_orders": open_orders,
        "option_positions": option_positions,
        "share_positions": share_positions,
        "resolved_orders": resolved,
    }


# ── Pure diff → events ────────────────────────────────────────────────────────
def _is_short_put(occ: str, pos: dict) -> bool:
    try:
        _, _, otype, _ = parse_occ(occ)
    except Exception:
        return False
    return otype == "put" and float(pos.get("qty", 0)) < 0


def _is_short_call(occ: str, pos: dict) -> bool:
    try:
        _, _, otype, _ = parse_occ(occ)
    except Exception:
        return False
    return otype == "call" and float(pos.get("qty", 0)) < 0


def _transitions_hint(root: str, needle: str) -> str:
    """Best-effort: most recent transitions.log line mentioning root + needle."""
    if not _TRANSITIONS_LOG.exists():
        return ""
    try:
        hit = ""
        for line in _TRANSITIONS_LOG.read_text().splitlines():
            if f"[{root}]" in line and needle in line:
                hit = line.strip()
        return hit
    except Exception:
        return ""


def detect_events(prior: dict, current: dict) -> list[Event]:
    """Pure: given prior snapshot + current state, return events (no I/O)."""
    events: list[Event] = []

    prior_oo = prior.get("open_orders", {})
    cur_oo = current.get("open_orders", {})
    resolved = current.get("resolved_orders", {})

    # 1 & 2 — order fills / cancels
    for oid, snap in prior_oo.items():
        if oid in cur_oo:
            # still open: detect an INCREMENTAL (partial) fill
            cur = cur_oo[oid]
            cf, sf = float(cur.get("filled_qty", 0)), float(snap.get("filled_qty", 0))
            if cf > sf:
                events.append(Event(
                    id=f"fill:{oid}:{cf}", type="ORDER_FILLED", priority="normal",
                    message=f"{cur['symbol']}: partial fill {cf} (order still open)",
                ))
            continue
        # vanished from open orders → terminal lookup
        r = resolved.get(oid)
        if not r:
            continue  # transient/unresolvable — leave for a later run
        st = r["status"].lower()
        sym = r.get("symbol", snap.get("symbol", oid))
        if "filled" in st:  # FILLED or PARTIALLY_FILLED (terminal)
            px = r.get("filled_avg_price")
            pxs = f"${px:.2f}" if px is not None else "unverified"
            events.append(Event(
                id=f"fill:{oid}:final", type="ORDER_FILLED", priority="normal",
                message=f"{sym}: FILLED {r.get('filled_qty')} @ {pxs}",
            ))
        elif any(k in st for k in ("cancel", "expired", "rejected", "done_for_day")):
            events.append(Event(
                id=f"cancel:{oid}", type="ORDER_CANCELED", priority="normal",
                message=f"{sym}: {r['status']} with no fill (resting order gone, "
                        f"filled_qty={r.get('filled_qty')})",
            ))

    # 3 — likely assignment: short put gone AND ~100×qty shares appeared
    prior_opos = prior.get("option_positions", {})
    cur_opos = current.get("option_positions", {})
    prior_shares = prior.get("share_positions", {})
    cur_shares = current.get("share_positions", {})

    for occ, pos in prior_opos.items():
        if occ in cur_opos:
            continue  # still held
        if not _is_short_put(occ, pos):
            continue
        try:
            root = parse_occ(occ)[0]
        except Exception:
            continue
        prior_q = float(prior_shares.get(root, {}).get("qty", 0))
        cur_q = float(cur_shares.get(root, {}).get("qty", 0))
        added = cur_q - prior_q
        need = 100 * abs(float(pos["qty"]))
        if added >= need - 0.5:
            avg = cur_shares.get(root, {}).get("avg_entry", None)
            avg_s = f"${avg:.4f}" if isinstance(avg, (int, float)) else "unverified"
            hint = _transitions_hint(root, "LIKELY PUT ASSIGNMENT")
            msg = (f"{root}: LIKELY ASSIGNMENT — short put {occ} gone; "
                   f"+{added:.0f} shares @ avg_cost {avg_s}.")
            if hint:
                msg += f"  [trader log: {hint}]"
            events.append(Event(
                id=f"assign:{occ}", type="LIKELY_ASSIGNMENT", priority="high",
                message=msg,
            ))

    # 4 — likely call-away: shares reduced/gone AND a short call on that root gone
    for root, snap in prior_shares.items():
        prior_q = float(snap.get("qty", 0))
        cur_q = float(cur_shares.get(root, {}).get("qty", 0))
        if prior_q > 0 and cur_q < prior_q:
            gone_calls = [
                occ for occ, p in prior_opos.items()
                if occ not in cur_opos and _is_short_call(occ, p)
                and _safe_root(occ) == root
            ]
            if gone_calls:
                hint = _transitions_hint(root, "LIKELY CALL-AWAY")
                msg = (f"{root}: LIKELY CALL-AWAY — short call {gone_calls[0]} gone "
                       f"and shares {prior_q:.0f}→{cur_q:.0f} (called away / sold).")
                if hint:
                    msg += f"  [trader log: {hint}]"
                events.append(Event(
                    id=f"callaway:{gone_calls[0]}", type="LIKELY_CALL_AWAY",
                    priority="high", message=msg,
                ))

    return events


def _safe_root(occ: str) -> Optional[str]:
    try:
        return parse_occ(occ)[0]
    except Exception:
        return None


# ── Health / divergence (lightweight, best-effort) ────────────────────────────
def detect_health() -> list[Event]:
    """Flag if the scheduled trader appears not to have run recently."""
    events: list[Event] = []
    today = datetime.now().date()
    if today.weekday() >= 5:        # weekend — trader isn't expected to run
        return events
    last = _last_trader_run()
    if last is None:
        return events               # no log yet → don't false-alarm
    age_h = (datetime.now(timezone.utc) - last).total_seconds() / 3600.0
    if age_h > 26:
        events.append(Event(
            id=f"health:stale_trader:{today.isoformat()}",
            type="HEALTH", priority="normal",
            message=(f"Scheduled trader looks STALE: last run ~{age_h:.0f}h ago "
                     f"({last.isoformat()}). Check com.YOUR_USERNAME.wheel-options."),
        ))
    return events


def _last_trader_run() -> Optional[datetime]:
    """Most recent 'Wheel bot complete/start' timestamp from wheel/launchd logs."""
    newest: Optional[datetime] = None
    for path in (_WHEEL_LOG, _LAUNCHD_LOG):
        if not path.exists():
            continue
        try:
            for line in path.read_text().splitlines():
                if "Wheel bot" not in line:
                    continue
                # lines start "YYYY-MM-DD HH:MM:SS,mmm ..."
                stamp = line[:19]
                try:
                    dt = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if newest is None or dt > newest:
                    newest = dt
        except Exception:
            continue
    return newest


# ── Event emission (log + notify + de-dupe) ───────────────────────────────────
def _append_event_log(ev: Event) -> None:
    line = f"{_now_iso()} [{ev.priority}] {ev.type} {ev.message}\n"
    with open(EVENTS_LOG, "a") as f:
        f.write(line)


def emit(events: list[Event], state: dict) -> int:
    """Log + notify each NEW event (de-dupe via emitted ids). Returns count fired."""
    emitted = state.get("emitted_event_ids", [])
    emitted_set = set(emitted)
    fired = 0
    for ev in events:
        if ev.id in emitted_set:
            continue
        _append_event_log(ev)
        notify("Wheel Monitor", f"{ev.type}: {ev.message}", ev.priority)
        log.info("EVENT %s [%s] %s", ev.type, ev.priority, ev.message)
        emitted.append(ev.id)
        emitted_set.add(ev.id)
        fired += 1
    state["emitted_event_ids"] = emitted[-1000:]   # cap memory
    return fired


# ── Snapshot persistence helper ───────────────────────────────────────────────
def _snapshot_from_current(current: dict, state: dict) -> dict:
    """Carry forward de-dupe ids + curation marker; replace the position/order picture."""
    return {
        "open_orders": current["open_orders"],
        "option_positions": current["option_positions"],
        "share_positions": current["share_positions"],
        "emitted_event_ids": state.get("emitted_event_ids", []),
        "last_curated_timestamp": state.get("last_curated_timestamp"),
        "initialized": True,
        "last_run_utc": _now_iso(),
    }


# ── CLI handlers ──────────────────────────────────────────────────────────────
def cmd_uncurated() -> None:
    """Print MONITOR_EVENTS.log lines newer than last_curated_timestamp."""
    state = load_state() or {}
    marker = state.get("last_curated_timestamp")
    if not EVENTS_LOG.exists():
        print("(no events logged yet)")
        return
    cutoff = None
    if marker:
        try:
            cutoff = datetime.fromisoformat(marker)
        except ValueError:
            cutoff = None
    printed = 0
    for line in EVENTS_LOG.read_text().splitlines():
        if not line.strip():
            continue
        ts_str = line.split(" ", 1)[0]
        if cutoff is not None:
            try:
                if datetime.fromisoformat(ts_str) <= cutoff:
                    continue
            except ValueError:
                pass
        print(line)
        printed += 1
    if printed == 0:
        print(f"(no uncurated events since {marker or 'the beginning'})")


def cmd_mark_curated() -> None:
    """Advance the curation marker to now. The ONLY thing that moves it."""
    state = load_state()
    if state is None:
        print("No monitor_state.json yet — run monitor.py once first.")
        return
    now = _now_iso()
    state["last_curated_timestamp"] = now
    save_state(state)
    print(f"Curation marker advanced to {now}")


def cmd_snapshot() -> None:
    """
    READ-ONLY: print the current account positions/orders for context (e.g. the
    daily curation runner). Issues only get_* calls; writes nothing, does NOT
    save monitor_state.json, does NOT touch the curation marker.
    """
    tc = _build_client()
    cur = fetch_current(tc, None)   # prior=None → no get_order_by_id lookups either
    print("=== ALPACA SNAPSHOT (read-only) ===")
    print(f"timestamp: {_now_iso()}  paper={config.PAPER}")
    oo = cur["open_orders"]
    print(f"open option orders ({len(oo)}):")
    for oid, o in oo.items():
        print(f"  {o['symbol']}  status={o['status']}  filled_qty={o['filled_qty']}  id={oid}")
    op = cur["option_positions"]
    print(f"option positions ({len(op)}):")
    for sym, p in op.items():
        print(f"  {sym}  qty={p['qty']}  avg_entry={p['avg_entry']}")
    sp = cur["share_positions"]
    print(f"share positions ({len(sp)}):")
    for sym, p in sp.items():
        print(f"  {sym}  qty={p['qty']}  avg_entry={p['avg_entry']}")


def cmd_detect(simulate_current: Optional[str]) -> None:
    """Scheduled mode: snapshot-and-diff, emit + notify new events."""
    state = load_state()

    if simulate_current:
        # TEST-ONLY: load 'current' from a file; issue ZERO Alpaca calls.
        log.info("SIMULATE mode: current state from %s (no Alpaca calls)", simulate_current)
        current = json.loads(Path(simulate_current).read_text())
        current.setdefault("resolved_orders", {})
        current.setdefault("open_orders", {})
        current.setdefault("option_positions", {})
        current.setdefault("share_positions", {})
    else:
        tc = _build_client()
        current = fetch_current(tc, state)

    # FIRST RUN — baseline only, no fill/assignment alarms for pre-existing state.
    if state is None or not state.get("initialized"):
        base = _snapshot_from_current(current, state or {})
        n_oo = len(current["open_orders"])
        n_op = len(current["option_positions"])
        n_sh = len(current["share_positions"])
        init_ev = Event(
            id=f"init:{_now_iso()}", type="MONITOR_INITIALIZED", priority="low",
            message=(f"Baseline set: {n_oo} open option order(s), {n_op} option "
                     f"position(s), {n_sh} share position(s). No alarms for "
                     f"pre-existing state."),
        )
        # emit the single init event (always new on first run)
        base.setdefault("emitted_event_ids", [])
        _append_event_log(init_ev)
        notify("Wheel Monitor", f"{init_ev.type}: {init_ev.message}", init_ev.priority)
        log.info("EVENT %s [%s] %s", init_ev.type, init_ev.priority, init_ev.message)
        base["emitted_event_ids"].append(init_ev.id)
        save_state(base)
        return

    # DIFF
    events = detect_events(state, current)
    events += detect_health()
    fired = emit(events, state)

    # persist new snapshot (carry de-dupe ids + curation marker)
    new_state = _snapshot_from_current(current, state)
    save_state(new_state)
    log.info("Monitor run complete: %d new event(s).", fired)


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only wheel-bot monitor.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--uncurated", action="store_true",
                   help="print events newer than last_curated_timestamp")
    g.add_argument("--mark-curated", action="store_true",
                   help="advance the curation marker to now (deliberate step)")
    g.add_argument("--snapshot", action="store_true",
                   help="READ-ONLY: print current positions/orders; no writes, no marker change")
    ap.add_argument("--simulate-current", metavar="PATH", default=None,
                    help="TEST-ONLY: read current state from PATH instead of Alpaca")
    args = ap.parse_args()

    if args.uncurated:
        cmd_uncurated()
    elif args.mark_curated:
        cmd_mark_curated()
    elif args.snapshot:
        cmd_snapshot()
    else:
        cmd_detect(args.simulate_current)


if __name__ == "__main__":
    main()
