# Deployment Log (EXAMPLE / TEMPLATE)

This is a **format template with fake data**. Copy it to `DEPLOYMENT_LOG.md`
(gitignore it if you don't want your real trades public) and replace the sample
entries with your own. It's the operational journal — what actually happened
(fills, schedule, assignments) — kept separate from PROJECT_STATE.md (technical
state) and BUILD_HISTORY.md (rationale).

**Ordering:** reverse-chronological — newest entry at the top.
**Account:** Alpaca **paper** (`ALPACA_PAPER=true`).

---

## Open Items

- **(example) Mid-priced sells may not fill.** Sample: a rounded-mid DAY sell on
  TICKER expired unfilled; watch the fill rate and consider a
  `LIMIT_AGGRESSION_TICKS` knob if it recurs.
- **(example) First assignment test pending.** Covered-call leg unproven until a
  real ITM expiry assigns stock.

---

## 20XX-01-02 — example entry: CSP fills + one non-fill (EOD)

Sample end-of-day reconciliation. All numbers below are FAKE. Cross-checked
monitor events against a read-only Alpaca snapshot.

| Symbol | Contract | Δ | mid | limit | Outcome |
|--------|----------|------|-------|-------|---------|
| ABC  | ABC200117P00010000  | −0.20 | $0.40 | $0.38 | **FILLED @ $0.41** |
| DEF  | DEF200117P00020000  | −0.21 | $0.55 | $0.50 | **FILLED @ $0.50** |
| GHI  | GHI200117P00030000  | −0.19 | $0.30 | $0.30 | **EXPIRED unfilled** (DAY) |

- **ABC — price-improvement fill.** Sold above the limit; net credit recorded.
- **GHI — non-fill.** The mid-priced sell sat inside the spread and expired as a
  DAY order. First data point toward mid-pricing tuning.
- **Run health:** trader ran clean (exit 0, idempotent — re-runs held existing
  positions, zero duplicate orders).

---

## 20XX-01-01 — example entry: go-live

Installed the launchd schedule and ran the first live (paper) cycle. Sold
cash-secured puts on the configured `UNDERLYINGS`; positions opened as expected.

---

## How to append an entry

Add a new dated section directly **below "Open Items"** (newest first), and
update Open Items as things resolve. Suggested prompt to paste after a notable
run is in `CURATION_PROMPT.md`.
