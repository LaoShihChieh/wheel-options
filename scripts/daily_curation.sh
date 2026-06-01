#!/bin/bash
# daily_curation.sh — drafts a PROPOSED Deployment Log entry for human review.
#
# READ-ONLY vs Alpaca (only monitor.py's get_* fetches). Does NOT modify
# DEPLOYMENT_LOG.md and does NOT run --mark-curated. It writes a staging file
# (DEPLOYMENT_LOG.pending.md, OVERWRITTEN each run) and logs a heartbeat line.
# Finalizing is a deliberate human step (see CURATION_PROMPT.md).
#
# Absolute paths only — launchd has no shell/PATH and no `source activate`.
set -uo pipefail

# Repo root, derived from this script's location (scripts/ is one level down).
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$PROJECT/venv/bin/python3"
# Set to YOUR absolute claude path (launchd has no PATH, so `command -v` won't
# work there). Find it with: command -v claude
CLAUDE="/Users/YOUR_USERNAME/.local/bin/claude"
PENDING="$PROJECT/DEPLOYMENT_LOG.pending.md"
CURLOG="$PROJECT/logs/curation.log"
CLAUDE_ERR="$PROJECT/logs/curation_claude_err.log"

cd "$PROJECT" || { echo "FATAL: cd $PROJECT failed" >&2; exit 1; }
mkdir -p logs
ts() { date "+%Y-%m-%d %H:%M:%S %Z"; }

# 1. Uncurated events (events newer than the curation marker).
UNCURATED="$("$PY" monitor.py --uncurated 2>/dev/null)"
N=$(printf '%s\n' "$UNCURATED" | grep -cE '\[(low|normal|high)\]' || true)

# Empty-day: skip the (token-costing) Claude call entirely.
if [ "$N" -eq 0 ]; then
    echo "$(ts) | ran | no new events | Claude call skipped | DEPLOYMENT_LOG.md untouched" >> "$CURLOG"
    echo "No uncurated events — skipped Claude draft."
    exit 0
fi

# 2. Gather context (all READ-ONLY).
SNAPSHOT="$("$PY" monitor.py --snapshot 2>&1)"
WHEEL_TAIL="$(tail -n 40 logs/wheel.log       2>/dev/null)"
TRANS_TAIL="$(tail -n 20 logs/transitions.log 2>/dev/null)"
MON_TAIL="$(tail -n 30 logs/monitor.log       2>/dev/null)"
LAUNCHD_TAIL="$(tail -n 20 logs/launchd.log    2>/dev/null)"
DLOG_HEAD="$(head -n 70 DEPLOYMENT_LOG.md      2>/dev/null)"

# 3. Build the curation prompt.
read -r -d '' PROMPT <<EOF
You are drafting ONE proposed entry for DEPLOYMENT_LOG.md of an options "wheel"
trading bot on a PAPER account. Output ONLY the drafted markdown entry — no
preamble, no questions, no tool use. Your stdout is captured to a staging file
for human review; do NOT attempt to modify any file.

Write a single dated entry in the existing reverse-chronological format (shown
below). Cover: order fills with prices, non-fills, likely assignments with cost
basis, call-aways, and run health. Add brief reasoning/context (e.g. why an
order did/didn't fill, what an assignment implies for the next covered-call
step). Then propose an updated "Open Items" list. CROSS-CHECK the monitor events
against the live Alpaca snapshot; if anything does not reconcile, FLAG it
explicitly rather than guessing. Today is $(date "+%Y-%m-%d").

=== EXISTING DEPLOYMENT_LOG.md (match this format) ===
$DLOG_HEAD

=== MONITOR UNCURATED EVENTS ($N) ===
$UNCURATED

=== ALPACA SNAPSHOT (read-only ground truth) ===
$SNAPSHOT

=== wheel.log (tail) ===
$WHEEL_TAIL

=== transitions.log (tail) ===
$TRANS_TAIL

=== monitor.log (tail) ===
$MON_TAIL

=== launchd.log (tail) ===
$LAUNCHD_TAIL
EOF

# 4. Invoke headless Claude Code (print mode). Restrict tools so a
#    non-interactive run can't hang on a permission prompt.
DRAFT="$("$CLAUDE" -p "$PROMPT" --allowedTools "" 2>"$CLAUDE_ERR")"
RC=$?

if [ $RC -ne 0 ] || [ -z "$DRAFT" ]; then
    echo "$(ts) | ran | $N uncurated events | CLAUDE CALL FAILED (rc=$RC) — see $(basename "$CLAUDE_ERR")" >> "$CURLOG"
    echo "ERROR: headless claude failed (rc=$RC). See $CLAUDE_ERR" >&2
    exit 1
fi

# 5. Write the staging file (OVERWRITTEN each run — it always reflects ALL
#    currently-uncurated events, i.e. everything since the last --mark-curated).
{
    echo "<!-- PROPOSED Deployment Log entry — drafted $(ts) by daily_curation.sh."
    echo "     This is a DRAFT for review. DEPLOYMENT_LOG.md was NOT modified and the"
    echo "     curation marker was NOT advanced. To finalize: review/edit below,"
    echo "     paste into DEPLOYMENT_LOG.md, then run:"
    echo "         venv/bin/python3 monitor.py --mark-curated"
    echo "-->"
    echo
    echo "$DRAFT"
} > "$PENDING"

echo "$(ts) | ran | $N uncurated events | draft → DEPLOYMENT_LOG.pending.md | DEPLOYMENT_LOG.md untouched" >> "$CURLOG"
echo "Draft written to $PENDING ($N uncurated events)."
