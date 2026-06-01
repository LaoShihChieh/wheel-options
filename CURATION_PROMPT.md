# Curation Prompt

Paste this to Claude Code whenever you want to bring `DEPLOYMENT_LOG.md` up to
date from the monitor's raw events. The monitor writes `MONITOR_EVENTS.log`
(raw feed); the deployment log stays human/Claude-curated.

---

Curate a Deployment Log update from the monitor's raw events.

1. Run `python3 monitor.py --uncurated` for events not yet logged; also read the
   latest `wheel.log`, `transitions.log`, `launchd.log` for context. Cross-check
   against the live Alpaca account (READ-ONLY) so the entry reflects reality.
2. Draft a dated `DEPLOYMENT_LOG.md` entry (reverse-chronological, newest at top,
   matching existing format) that states what happened (fills w/ prices,
   non-fills, assignments w/ cost basis, call-aways, run health) AND adds brief
   reasoning/context (WHY an order didn't fill, what a price-improvement fill
   means, what an assignment implies for the next covered-call step). Update the
   "Open Items" section. Flag anything that can't be reconciled vs the account.
3. Show me the entry BEFORE finalizing; let me edit/approve.
4. ONLY after I approve, run `python3 monitor.py --mark-curated`.

---

## Automated daily draft + my review workflow

A scheduled LaunchAgent (`com.YOUR_USERNAME.wheel-curation`, weekdays 1:30pm PT,
30 min after the 1:00pm PT close) runs `scripts/daily_curation.sh`, which:

- gathers `monitor.py --uncurated` + log tails + a READ-ONLY `monitor.py
  --snapshot` of the account, and invokes headless `claude -p` to draft one entry;
- writes that draft to **`DEPLOYMENT_LOG.pending.md`** (OVERWRITTEN each run — it
  always reflects everything since the last `--mark-curated`);
- appends a heartbeat to `logs/curation.log`;
- on an empty day (no uncurated events) it skips the Claude call and just logs
  "no new events".

The job is **propose-only**. It NEVER modifies `DEPLOYMENT_LOG.md` and NEVER
advances the curation marker.

**To finalize (the only path that changes anything durable — all by me):**

1. Read `DEPLOYMENT_LOG.pending.md`; edit as needed.
2. Paste the entry into `DEPLOYMENT_LOG.md` (newest at top).
3. Run `venv/bin/python3 monitor.py --mark-curated` to advance the marker.

The marker advances **only on my explicit approval in step 3** — never by the
scheduled job. Until I do step 3, uncurated events keep accumulating and the next
daily draft will include them all.

Operational commands:

```bash
UID_N=$(id -u)
launchctl list | grep wheel-curation                                   # loaded?
launchctl print gui/$UID_N/com.YOUR_USERNAME.wheel-curation                # schedule/next run/state
launchctl kickstart gui/$UID_N/com.YOUR_USERNAME.wheel-curation            # run now
tail -f logs/curation.log                                              # heartbeat log
launchctl bootout gui/$UID_N/com.YOUR_USERNAME.wheel-curation              # stop the daily draft job
```
---
