# Build History & Decision Rationale

_Why this bot is the way it is — written for future-me, six months from now,
about to change something without remembering why it's set that way._

This is the **reasoning** record. It is deliberately separate from:
- **[PROJECT_STATE.md](PROJECT_STATE.md)** — current technical state (config, modules, gates). *What is true now.*
- **[DEPLOYMENT_LOG.md](DEPLOYMENT_LOG.md)** — live paper-trading history (fills, schedule, assignments). *What happened.*

This file is *why we chose what we chose, what the evidence was, and what we rejected* — including the wrong turns. Where a figure is cited, its source is named; anything I couldn't verify from a live artifact is **flagged**.

---

## 1. Origin & how the goal evolved

**Started as:** a single-name **weekly** wheel on **BTG**. The README still bears the original title (`# BTG Wheel Bot`, "Automated weekly-options wheel strategy … single-underlying stock by changing `UNDERLYING`"), and `config.py`'s seed watchlist still contains the original sub-$10 high-IV cohort (`NIO, LCID, BTG, PLUG, VALE`). That was the premise: harvest fat IV premium on a cheap, volatile single name, weekly.

**Evolved to:** a **monthly**, **multi-name** wheel on **liquid** underlyings — current `UNDERLYINGS=F VALE XLF` (verified in `.env` via PROJECT_STATE.md). The premise changed twice, each time because evidence overruled the original idea:

1. **BTG / sub-$10 high-IV → liquid names + ETFs.** The screener was built to rank candidates and it showed the cheap high-IV names failing the liquidity filter: tiny *absolute* premiums mean any tick of bid-ask is a huge *percentage* spread, so they tripped `MAX_SPREAD_PCT` (0.25) and/or `MIN_PREMIUM` (0.05). The fix was to move to liquid names where the spread is a small fraction of premium, and to add ETFs (XLF), which also removes single-name earnings-gap risk. *(Caveat: the specific BTG screener spread numbers are not preserved — `screen.py` overwrites `screen_results.csv` each run — but the mechanism is captured in `config.py`'s `PUT_TARGET_DELTA` comment: "further-OTM puts have smaller premiums, so lower delta will trip the `MIN_PREMIUM` filter more often on lower-priced names." The current watchlist `ET,AAPL,F,FXI,XLF,IWM` is the post-pivot liquid set.)*
2. **Weekly → monthly.** Once a weekly-vs-monthly backtest existed, monthly won on risk-adjusted terms (section 2). Weekly stayed *implemented* (`TENOR=weekly` still works) but is not the chosen default.

The through-line: **the premise was a hunch; the screener and backtester were built to test it, and they overruled it.**

---

## 2. Key decisions & rationale

| # | Decision | Why | Evidence | Alternative rejected |
|---|----------|-----|----------|----------------------|
| 1 | **Liquid names + ETFs** (`F VALE XLF`) | Tradeable spreads; ETFs cut single-name gap risk | Screener: sub-$10 high-IV names tripped `MAX_SPREAD_PCT`/`MIN_PREMIUM` | Original BTG / sub-$10 high-IV cohort |
| 2 | **Monthly tenor** | Better risk-adjusted return; far fewer assignments | Compare backtests (below) | Weekly (higher raw return, worse Sharpe/Sortino, 1.7–5.5× assignments) |
| 3 | **`PUT_TARGET_DELTA=0.20`** (was 0.30) | Lower assignment probability | Further-OTM = lower P(assignment), accepted less premium | 0.30 (more premium, more assignment) |
| 4 | **Cost-basis floor ON** (`ALLOW_CALLS_BELOW_BASIS=false`) | Don't lock in losses selling calls below cost | Both-ways backtest: floor-OFF collected more premium but realized larger losses → net worse in the recovery window | Floor OFF (sell calls below basis) |
| 5 | **Vol gates exist, default OFF** (`IV_HV_MIN`, `IV_RANK_MIN`) | "Get paid fairly for vol" — optional throttle | Forward-test only; IV-rank not backtestable | Hard-coding them ON (untested) |
| 6 | **Earnings filter, expiry-relative** | Avoid earnings-gap assignment on single stocks | ETFs exempt; check is "earnings within holding window," not a fixed window | Fixed N-day blackout; or no filter |
| 7 | **Claude builds, isn't in the trading loop** | Determinism + auditability of the trader | Trader is plain Python under launchd; Claude only drafts curation (read-only, propose-only) | Claude making live trade decisions |
| 8 | **Indicative (~15-min delayed) data** | Free tier; avoids OPRA-subscription error | Real-time OPRA request returned "agreement not signed" | Paying for OPRA / real-time (not justified for paper) |
| 9 | **Native iMessage alerts from launchd** | Push alerts with no extra service | Works after `buddy`→`theBuddy` fix | ntfy/Pushover/email (detour — turned out unnecessary) |

### Decision 2 — Monthly over weekly (the central one; read this before reverting to weekly)

Two `BACKTEST_TENOR=compare` runs over **2024-02 → 2026-05** (reproduce with `BACKTEST_SYMBOLS=… BACKTEST_TENOR=compare venv/bin/python3 backtest.py`; artifacts: `bt_weekly_*_equity.csv`, `bt_monthly_*_equity.csv`).

The cleanest single comparison is **XLF**, which had the best weekly data coverage (~34% of Fridays):
- **XLF: weekly total return +11.1% vs monthly +9.4%**, but **monthly Sharpe 0.83 > weekly 0.68** and **monthly Sortino 1.16 > weekly 0.94**, and weekly took **5.5× the assignments (11 vs 2)**. So weekly's extra raw return came with far more time underwater absorbing assigned stock.
- The pattern repeats on FXI (~30% coverage): monthly Sharpe **1.32 vs 0.85**, weekly **2.0×** assignments.
- Portfolio (F/FXI/XLF run): weekly +10.5% / monthly +8.0% return, but **monthly Sharpe 1.25 > weekly 0.99** and **Sortino 1.93 > 1.50**.

**The honest nuance (don't let future-me misread this):** weekly's Sharpe looked *better* on **F (7% coverage)** and **VALE (8% coverage)** — but those coverages are flagged UNRELIABLE (PROJECT_STATE.md confirms F ~7%, FXI ~30%, XLF ~34%), so weekly "winning" there is noise, not signal. In the *first* compare run (F/VALE/XLF) that noise even pushed the **weekly portfolio Sharpe above monthly** — the conclusion only holds because the reliably-covered names (FXI, XLF) and the assignment counts favor monthly. **Decision rests on: reliably-covered names favor monthly risk-adjusted + weekly's 1.7–5.5× assignment load + weekly data being too thin to trust where it "wins."** Weekly is viable on *spread* for liquid names; it loses on *risk-adjusted return*.
*(Source: printed `compare` summaries from those runs, cited from the run output / DEPLOYMENT context — not recomputed in this document. Coverage % corroborated by PROJECT_STATE.md.)*

### Decision 3 — PUT_TARGET_DELTA 0.20

Lowered from 0.30 → 0.20 (verified `config.py:73`). Lower delta = further OTM = lower assignment probability, at the cost of less premium. `CALL_TARGET_DELTA` was deliberately **kept at 0.30** (asymmetry is intentional, per the `config.py` comment): on the call side, getting called away is the *good* exit that completes the cycle, so we don't push it further OTM. Trade-off noted in code: lower-delta puts trip `MIN_PREMIUM`/spread filters more often on lower-priced names — expected, the entry path skips-and-logs rather than erroring.

### Decision 4 — Cost-basis floor ON

The both-ways backtest showed floor-OFF (allowing calls below basis) collected **more premium** but **locked in larger realized losses** when assigned stock was sold below cost during the recovery window → **net worse**. So the floor stays ON. **This is regime-dependent**: in a sharp, non-recovering downtrend, refusing to sell below basis means holding a depreciating position longer. The decision assumes assigned names tend to recover (true in the 2024-02+ sample — see limitations).

### Decision 5 — Vol gates default OFF

`IV_HV_MIN` (contract IV / realized HV) and `IV_RANK_MIN` (IV percentile from the screener's forward-built cache) exist to skip puts when you're not paid enough for the vol. Both default OFF so behavior is unchanged until deliberately enabled. **Key honesty point:** `IV_RANK_MIN` is **not backtestable** — Alpaca has no historical option IV and `iv_history.json` is built forward in real time, so it can't be replayed. `IV_HV_MIN` *is* backtested but only by **Black-Scholes-inverting the option's historical close** to recover an implied vol (labeled "BS-implied IV" everywhere, never presented as vendor IV). So the gates' real benefit is **forward-test-only** — don't trust a backtest to prove they help.

### Decision 6 — Earnings filter

Blocks selling a new CSP when an earnings date falls **within the contract's holding window** (expiry-relative, not a fixed N-day window) — the risk being an overnight earnings gap that assigns you at a loss. ETFs are exempt (no earnings). Backtest application is honest: only applied if a real historical earnings file is supplied, otherwise logged as not-applied.

### Decision 8 — Data feed (the OPRA fix)

Free Alpaca tier can't request real-time OPRA option data → "OPRA agreement is not signed." Fix: request the **indicative** feed (`OPTION_DATA_FEED=indicative`, ~15-min delayed; verified `config.py:28-30`). Because limit prices are then derived from stale quotes, there's an explicit **interlock**: if `DRY_RUN=false` AND `PAPER=false` AND feed is delayed, the bot logs a loud "LIVE TRADING ON DELAYED/INDICATIVE DATA" warning. Fine for paper; would want real-time before real money.

### Decision 9 — iMessage notifications (documented so the dead ends aren't re-explored)

iMessage push from the monitor **works from launchd**. Getting there involved a wrong diagnosis worth recording so nobody repeats it:
- **Symptom:** `osascript` send failed with `-10003 Access not allowed`.
- **Wrong conclusion (mine):** "this is a macOS TCC/Automation permission wall; launchd can never send." I chased **Automator Full Disk Access** (wrong permission category) and **Terminal Automation reset** (`tccutil reset AppleEvents com.apple.Terminal`) — neither helped — and proposed an **ntfy/Pushover/email** detour as the only headless-viable path.
- **Actual root cause:** the AppleScript used `buddy` as a variable name, which **collides with a term in the Messages scripting dictionary**, surfacing as a bogus `«class pres» … Access not allowed (-10003)`. Renaming to **`theBuddy`** fixed it immediately — confirmed sending from **both manual and launchd** contexts.
- **Lesson for future-me:** `-10003` was *not* proof of a permission wall. Don't re-explore Automator FDA, Terminal Automation grants, or the ntfy/Pushover detour — iMessage works; the fix is the variable name (`monitor.py` `notify()`).

---

## 3. Known limitations & honest caveats (so future-me doesn't over-trust)

- **The backtest window is a rising market.** Coverage starts ~2024-02 (Alpaca option history floor) and runs into 2026 — **predominantly up**. It *under-samples* the sharp-drawdown regime that actually stresses a wheel (puts assigned en masse, calls capped below a falling basis). Every backtest summary prints this caveat for a reason.
- **Small sample.** ~27 monthly cycles per name over the window, and **far fewer for some** — and the cost-basis-floor conclusion (Decision 4) is *specifically* the thing that behaves differently in a non-recovering market.
- **Weekly backtest data is sparse/unreliable.** F ~7%, FXI ~30%, XLF ~34% of Fridays had option-bar data (PROJECT_STATE.md). The backtester prints LOUD coverage warnings; weekly metrics on thin-coverage names are noise.
- **Backtest fills flatter reality.** Fills use `bar_close × (1 − HIST_SPREAD_HAIRCUT) − SLIPPAGE_TICKS` as a bid proxy (no historical bid/ask). **Live evidence it's optimistic:** on 2026-06-01, XLF's $0.25 mid-priced sell **never filled** and expired as a DAY order (bid $0.21 / ask $0.26) — exactly the case the close-as-bid proxy would have counted as a fill. (DEPLOYMENT_LOG.md, 2026-06-01.)
- **This is a volatility-reducer, not a return-enhancer.** State it plainly: the wheel **trails buy-and-hold on return** and **wins on drawdown**. Verified figures: XLF wheel monthly +9.4% vs **B&H +32.9%**; FXI +11.6% vs **+60.3%**; F +3.2% vs **+44.3%**. If the goal is max return in a bull market, this is the wrong tool; its value is smoother equity / lower drawdown.
- **The monitor misses fill *events* that complete before its baseline.** On 2026-06-01 the F/VALE fills were real in the account but never emitted as `ORDER_FILLED` events (monitor baselined after they filled). **Reconcile against broker positions, not monitor event count.**
- **Paper only.** Everything below "proven" is *paper*. No real-money fills, no bear-market cycle, no real assignment yet.

---

## 4. What's proven vs still pending

**Proven live (paper):**
- Order placement and real fills — F filled @ **$0.22** (a price-improvement fill above its $0.20 limit), VALE @ **$0.15** (DEPLOYMENT_LOG.md, 2026-06-01).
- The monitor catching real events — it caught XLF's **DAY-order expiry** (`ORDER_CANCELED … EXPIRED`) on the 13:30 PT scheduled run.
- Native **iMessage alerting from launchd** (after the `theBuddy` fix).
- The **curation loop on real data** — `monitor.py --uncurated` → Claude draft → human review → `--mark-curated`.
- launchd scheduling + idempotency (re-running holds existing positions, zero duplicate orders).

**Still pending:**
- **The assignment → covered-call leg on a REAL event.** The `LONG_SHARES → COVERED` path has only run in simulation/unit tests. Awaits a **2026-06-18** ITM expiry to assign stock, then a real covered call sold at/above basis. *(The 2026-05-29 `LIKELY PUT ASSIGNMENT` lines in `transitions.log` are a unit-test artifact, not a real assignment — PROJECT_STATE.md flags this.)*
- **Whether the vol gates help** — forward-test only (Decision 5).
- **Whether mid-pricing needs tuning** (`LIMIT_AGGRESSION_TICKS`) — 1 data point so far (XLF non-fill); watch the fill rate.

---

## 5. File / component map (one-liner each; detail in PROJECT_STATE.md)

- **`config.py`** — all env-driven knobs (tenor, underlyings, deltas, gates, floor, feed, filters).
- **`selection.py`** — shared, order-free contract selection + expiry helpers + HV/IV-rank/earnings helpers. Never places orders.
- **`wheel.py`** — the trader. Per-symbol state machine, BP guard, vol gates, basis floor. The only component that places orders.
- **`screen.py`** — read-only candidate screener (W vs M tenor, collateral/FIT, simultaneous-wheel basket).
- **`backtest.py`** — pure historical sim (weekly/monthly/compare), honest coverage + fill-haircut reporting.
- **`monitor.py`** — read-only state-change detector + notifier (events, macOS + iMessage, `--snapshot`, `--uncurated`, `--mark-curated`). Zero Alpaca mutation calls.
- **`state_store.py`** — JSON persistence for per-symbol wheel state.
- **launchd plists** (all three present in `~/Library/LaunchAgents/`):
  - `com.YOUR_USERNAME.wheel-options` — trader, weekdays 9:30am PT.
  - `com.YOUR_USERNAME.wheel-monitor` — read-only monitor, hourly during market hours.
  - `com.YOUR_USERNAME.wheel-curation` — daily curation draft (headless `claude -p`), weekdays 1:30pm PT.
- **Docs:** `PROJECT_STATE.md` (state), `DEPLOYMENT_LOG.md` (history), `CURATION_PROMPT.md` (review workflow), this file (rationale).

---

## 6. Lessons / principles that emerged

1. **Let evidence overrule the premise.** The two biggest pivots — BTG→ETF/liquid and weekly→monthly — were the *opposite* of the starting hunch. The screener and backtester existed precisely to be allowed to win the argument. Build the measurement before committing to the bet.
2. **Backtests can lie three ways — and each was addressed:**
   - *Path dependence* (a rising-market sample flatters a wheel) → every summary prints the rising-market caveat; conclusions lean on risk-adjusted metrics and assignment counts, not raw return.
   - *Fills at mid* (assuming you transact at the midpoint) → modeled a spread haircut + slippage, and the live XLF non-fill confirms even that is optimistic.
   - *No benchmark* (a number means nothing alone) → every run prints **buy-and-hold** beside the wheel, which is how we know this is a volatility-reducer, not an alpha source.
3. **An ambiguous error code is not proof of its apparent cause.** `-10003 "Access not allowed"` *looked* like a permission wall and I confidently called it one — twice — and chased FDA/TCC dead ends. It was a variable-name collision. **Test the actual hypothesis; don't pattern-match the error text.**
4. **Autonomous components stay read-only; only the trader acts.** The monitor and curation jobs run unattended but can only *read* Alpaca and *propose* text. The single component that can move money (`wheel.py`) is plain, deterministic, human-scheduled Python — not an LLM in the loop. Claude built it and drafts the journal; Claude does not trade.

---

_If you're about to change a default: find its row in §2, re-read the evidence and the rejected alternative, and check §3 in case the reason was a caveat you're now hitting for real._
