"""Run the bot LIVE until the Arena round ends. Works on Windows and macOS.

  Windows:  .venv\\Scripts\\python run_bot.py
  macOS:    bash run_mac.sh   (same thing, plus caffeinate)

- keeps a Windows PC awake while it runs
- restarts the bot if it exits early
- watchdog: kills and restarts the bot if it freezes (no loop finished for FREEZE_SECS)
- stops at STOP_ET, then cancels every open order on the account
Stop early with Ctrl+C. Don't close the window: that can leave orders open (fix: `tmbot cancel-all`).
"""

from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from tmbot.keepawake import KeepAwake
from tmbot.sessions import ET, now_et

STOP_ET = datetime(2026, 12, 31, 23, 55, tzinfo=ET)  # Round 2 ends 23:59 ET
RESTART_DELAY = 60
FREEZE_SECS = 300
CHECK_SECS = 5
HEARTBEAT = Path("state/heartbeat")  # the bot touches this every loop
RUNLOG = Path("logs/runner.log")


def say(msg: str) -> None:
    line = f"[{now_et():%Y-%m-%d %H:%M:%S} ET] {msg}"
    print(line, flush=True)
    RUNLOG.parent.mkdir(parents=True, exist_ok=True)
    with RUNLOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def bot_cmd(minutes: int) -> list[str]:
    return [sys.executable, "-m", "tmbot", "run", "--live", "--yes", "--minutes", str(minutes)]


CANCEL_CMD = [sys.executable, "-m", "tmbot", "cancel-all"]


def cancel_all(cmd: list[str]) -> None:
    for _ in range(3):
        try:
            if subprocess.run(cmd, timeout=120).returncode == 0:
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(2)
    say("!! could not cancel orders: run `python -m tmbot cancel-all` yourself")


def stop_bot(p: subprocess.Popen, wait: float) -> None:
    """Stop the bot, forcing it if needed."""
    try:
        p.wait(wait)
        return
    except subprocess.TimeoutExpired:
        p.terminate()
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def supervise(stop: datetime, make_cmd=bot_cmd, cancel_cmd=None, restart_delay: float = RESTART_DELAY,
              freeze_secs: float = FREEZE_SECS, check_secs: float = CHECK_SECS) -> None:
    cancel_cmd = cancel_cmd or CANCEL_CMD
    left = lambda: (stop - datetime.now(ET)).total_seconds()
    say(f"runner started; will stop at {stop:%Y-%m-%d %H:%M} ET")
    p = None
    try:
        while left() > 0:
            HEARTBEAT.parent.mkdir(parents=True, exist_ok=True)
            HEARTBEAT.touch()
            say("starting bot")
            p = subprocess.Popen(make_cmd(int(left() // 60) + 1))
            while p.poll() is None:
                time.sleep(check_secs)
                age = time.time() - HEARTBEAT.stat().st_mtime
                if p.poll() is None and age > freeze_secs:
                    say(f"WATCHDOG: bot frozen for {age:.0f}s; restarting it")
                    stop_bot(p, 0)
                    cancel_all(cancel_cmd)
                elif p.poll() is None and left() < -60:  # it should have stopped by itself
                    stop_bot(p, 0)
            say(f"bot exited (code {p.returncode})")
            if left() > 0:
                say(f"restarting in {restart_delay:.0f}s (Ctrl+C to stop)")
                time.sleep(restart_delay)
        say("reached the stop time")
    except KeyboardInterrupt:
        say("Ctrl+C received")
    finally:
        try:
            if p is not None and p.poll() is None:
                stop_bot(p, 30)  # Ctrl+C reached the bot too: give it time to cancel its orders
        finally:
            say("stopping: cancelling all open orders on the account")
            cancel_all(cancel_cmd)
            say("done")


if __name__ == "__main__":
    with KeepAwake():
        supervise(STOP_ET)
