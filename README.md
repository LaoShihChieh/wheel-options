# Monthly Multi-Underlying Wheel Bot

Automated **monthly** wheel strategy (cash-secured puts → covered calls) on
Alpaca, run over a **basket** of underlyings via `UNDERLYINGS` (currently
`F VALE XLF`). Works for both stocks and ETFs. _(It began as a single-name
weekly wheel on BTG and evolved — see [BUILD_HISTORY.md](BUILD_HISTORY.md) for
the origin story and why.)_

> 📒 **[Deployment Log](DEPLOYMENT_LOG.md)** — chronological live paper-trading
> history (fills, schedule, assignments, open items).
> 🔧 **[PROJECT_STATE.md](PROJECT_STATE.md)** — current technical state (config,
> modules, gates).
> 🧭 **[BUILD_HISTORY.md](BUILD_HISTORY.md)** — the "how & why it was built"
> narrative (origin, key decisions + rationale, known limitations, lessons).

---

## Prerequisites

- Alpaca paper (or live) account with **options trading enabled**
- Python 3.10+
- `alpaca-py` and `python-dotenv` (see `requirements.txt`)

---

## Setup

```bash
# 1. Create and activate a virtual environment (already done if venv/ exists)
python3 -m venv venv
source venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create your .env from the template
cp .env.example .env
# Edit .env and paste your Alpaca API key and secret
```

---

## How to run

### Dry run (safe — no orders are placed)

`DRY_RUN=true` is the default.  Just run:

```bash
source venv/bin/activate
python wheel.py
```

You'll see the full decision log in your terminal and in `logs/wheel.log`.
The line flagged `[DRY RUN]` shows exactly what order *would* be submitted.

### One real run (paper account)

Make sure `ALPACA_PAPER=true` (it already is by default), then set
`DRY_RUN=false` in `.env`:

```bash
DRY_RUN=false python wheel.py
```

Or edit `.env` and run `python wheel.py`.

### Switch to a live account

Set **both** of these in `.env`:

```
ALPACA_PAPER=false
DRY_RUN=false
```

> ⚠️  Double-check your buying power and position sizes before going live.

---

## Scheduling on macOS (launchd, three agents)

The system runs as **three independent launchd agents** at different cadences.
Templates ship in [`launchd/`](launchd/) — only the **trader** places orders; the
**monitor** and **curation** jobs are read-only. (See
[BUILD_HISTORY.md](BUILD_HISTORY.md) for why they're separated.)

| Agent | Template | Cadence (local time) | Role |
|-------|----------|----------------------|------|
| Trader | `com.YOUR_USERNAME.wheel-options.plist.example` | Weekdays 9:30am | Runs `wheel.py` — the only component that places orders |
| Monitor | `com.YOUR_USERNAME.wheel-monitor.plist.example` | Weekdays hourly, ~market hours | Runs `monitor.py` (read-only) — detects fills/assignments, notifies |
| Curation | `com.YOUR_USERNAME.wheel-curation.plist.example` | Weekdays 1:30pm | Runs `scripts/daily_curation.sh` — drafts a Deployment Log entry for review |

Each template uses absolute paths (launchd has no shell/`PATH`, and `source
activate` doesn't work in that context). To install:

```bash
# 1. Edit each template: replace /Users/YOUR_USERNAME with your real home path,
#    and the com.YOUR_USERNAME.* labels with your own (e.g. com.<you>.wheel-*).
#    In scripts/daily_curation.sh, set CLAUDE to your absolute `claude` path
#    (find it with: command -v claude).

# 2. Copy each into ~/Library/LaunchAgents/ without the .example suffix:
cp launchd/com.YOUR_USERNAME.wheel-options.plist.example \
   ~/Library/LaunchAgents/com.YOUR_USERNAME.wheel-options.plist
#    ...repeat for wheel-monitor and wheel-curation.

# 3. Validate, load, and (optionally) trigger a one-off run:
plutil -lint  ~/Library/LaunchAgents/com.YOUR_USERNAME.wheel-options.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.YOUR_USERNAME.wheel-options.plist
launchctl kickstart gui/$(id -u)/com.YOUR_USERNAME.wheel-options

# Check it's loaded / see next run / stop it:
launchctl list | grep wheel
launchctl print  gui/$(id -u)/com.YOUR_USERNAME.wheel-options
launchctl bootout gui/$(id -u)/com.YOUR_USERNAME.wheel-options
```

> **Edit the schedule** by changing the `Hour`/`Minute`/`Weekday` entries in the
> plist. launchd weekday convention is `0/7=Sun, 1=Mon … 5=Fri, 6=Sat`, so
> **Mon–Fri = 1,2,3,4,5**.
>
> **Note:** the monitor's iMessage channel only sends from launchd once Messages
> automation is permitted; the macOS notification and the event log are the
> source of truth regardless. See BUILD_HISTORY.md.

---

## State machine summary

| Shares | Short put | Short call | Action |
|--------|-----------|------------|--------|
| < 100  | No        | —          | Sell cash-secured put |
| any    | Yes       | —          | Hold (wait for expiry/assignment) |
| ≥ 100  | No        | No         | Sell covered call |
| any    | —         | Yes        | Hold (wait for expiry/assignment) |

---

## Config reference

All variables can be set in `.env` or as shell environment variables.

| Variable | Default | Description |
|----------|---------|-------------|
| `UNDERLYING` | `BTG` | Ticker symbol |
| `MIN_DTE` | `2` | Min calendar days to expiration |
| `PUT_TARGET_DELTA` | `0.30` | Target delta for put selection |
| `CALL_TARGET_DELTA` | `0.30` | Target delta for call selection |
| `PUT_PCT_OTM` | `0.05` | % OTM fallback for put (no greeks) |
| `CALL_PCT_OTM` | `0.05` | % OTM fallback for call (no greeks) |
| `NUM_CONTRACTS` | `1` | Contracts per leg |
| `MIN_PREMIUM` | `0.05` | Min bid to accept a contract |
| `MAX_SPREAD_PCT` | `0.25` | Max (ask−bid)/mid spread |
| `DRY_RUN` | `true` | Log-only mode, no orders submitted |
| `ALPACA_PAPER` | `true` | Use paper account |
