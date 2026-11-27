#!/usr/bin/env bash
# Run the bot LIVE on a Mac until the Arena round ends.
#   - keeps the Mac awake (caffeinate) for as long as this script runs
#   - restarts the bot if it exits early (crash, network error, daily-loss halt, ...)
#   - stops at STOP_ET (US-Eastern), then cancels every open order on the account
#
# Usage (from the repo folder):   bash run_mac.sh
# Stop early: Ctrl+C (the bot cancels its own orders; this script then runs cancel-all).

set -u

STOP_ET="2026-11-30 23:50"   # US-Eastern. NOTE: config.yaml says the round ends 2026-11-30 23:59 UTC (= 18:59 ET).
RESTART_DELAY=60             # seconds to wait before restarting after the bot exits

cd "$(dirname "$0")" || exit 1
PY=".venv/bin/python"
[ -x "$PY" ] || { echo "No .venv found. Create it: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"; exit 1; }

STOP_TS=$(TZ=America/New_York date -j -f "%Y-%m-%d %H:%M" "$STOP_ET" +%s) || { echo "Bad STOP_ET: $STOP_ET"; exit 1; }
mkdir -p logs
RUNLOG="logs/run_mac.log"
say() { echo "[$(TZ=America/New_York date '+%Y-%m-%d %H:%M:%S ET')] $*" | tee -a "$RUNLOG"; }

# Keep the Mac awake (no idle/system sleep) while this script is alive.
caffeinate -ims -w $$ &

finish() {
    say "stopping: cancelling all open orders on the account"
    "$PY" -m tmbot cancel-all 2>&1 | tee -a "$RUNLOG"
    say "done"
    exit 0
}
STOPPING=0
trap 'STOPPING=1' INT TERM

say "runner started; will stop at $STOP_ET ET (Mac kept awake by caffeinate)"
while [ "$STOPPING" -eq 0 ]; do
    now=$(date +%s)
    left=$(( STOP_TS - now ))
    if [ "$left" -le 0 ]; then
        say "reached $STOP_ET ET"
        break
    fi
    minutes=$(( (left + 59) / 60 ))
    say "starting bot: tmbot run --live --yes --minutes $minutes"
    "$PY" -m tmbot run --live --yes --minutes "$minutes" &
    BOT=$!
    wait "$BOT"; code=$?
    if [ "$STOPPING" -eq 1 ]; then
        kill -TERM "$BOT" 2>/dev/null; wait "$BOT" 2>/dev/null   # bot cancels its own orders on SIGTERM
        say "Ctrl+C received"
        break
    fi
    say "bot exited (code $code)"
    [ $(( STOP_TS - $(date +%s) )) -le 0 ] && break
    say "restarting in ${RESTART_DELAY}s (Ctrl+C to stop)"
    for _ in $(seq "$RESTART_DELAY"); do
        [ "$STOPPING" -eq 1 ] && break
        sleep 1
    done
done
finish
