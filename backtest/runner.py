"""Runs the EMA 9/21 options backtest as a child process for the dashboard.

The process has its own log file, and stopping it touches nothing else. The command
is fixed here; the browser can only ask for start, stop or reset.
"""

import subprocess
import sys
import threading
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
REPORT_DIR = FOLDER / "reports"
LOG = FOLDER / "run.log"
COMMAND = [sys.executable, "-u", str(FOLDER / "backtest.py")]
PAUSED = 75       # backtest.py's exit code when FYERS's daily limit is reached
LOG_LINES = 150

# Report files the dashboard may show. Nothing else in reports/ is served.
SERVED = {
    "results.json": "application/json; charset=utf-8",
    "trade_log.csv": "text/csv; charset=utf-8",
    "summary.txt": "text/plain; charset=utf-8",
    "hero.png": "image/png",
    "net_equity.png": "image/png",
    "drawdown.png": "image/png",
    "monthly_pnl.png": "image/png",
}

_lock = threading.Lock()
_process: subprocess.Popen | None = None
_last: tuple[str, int | None] = ("idle", None)  # how the previous run ended


def _state() -> tuple[str, int | None]:
    """idle, running, finished, paused, failed or stopped. Call with the lock held."""
    global _process, _last
    if _process is not None:
        code = _process.poll()
        if code is None:
            return "running", None
        _process = None
        _last = ({0: "finished", PAUSED: "paused"}.get(code, "failed"), code)
    return _last


def start() -> tuple[int, dict]:
    global _process
    with _lock:
        if _state()[0] == "running":
            return 409, {"error": "The backtest is already running."}
        try:
            # The child keeps its own copy of the log handle.
            with open(LOG, "w", encoding="utf-8") as log:
                _process = subprocess.Popen(
                    COMMAND, cwd=FOLDER.parent, stdout=log, stderr=subprocess.STDOUT)
        except OSError as error:
            return 500, {"error": f"Could not start the backtest: {error}"}
        return 200, {"started": True}


def stop() -> tuple[int, dict]:
    global _process, _last
    with _lock:
        if _state()[0] != "running":
            return 409, {"error": "The backtest is not running."}
        _process.terminate()
        try:
            _process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _process.kill()
            _process.wait()
        _last = ("stopped", _process.returncode)
        _process = None
        return 200, {"stopped": True}


def reset() -> tuple[int, dict]:
    """Clear the last run's status, log and reports. Downloaded data is kept."""
    global _last
    with _lock:
        if _state()[0] == "running":
            return 409, {"error": "Stop the backtest before resetting it."}
        _last = ("idle", None)
        for path in (LOG, *(REPORT_DIR / name for name in SERVED)):
            path.unlink(missing_ok=True)
        return 200, {"reset": True}


def status() -> dict:
    with _lock:
        state, code = _state()
    log = (LOG.read_text("utf-8", errors="replace").splitlines()[-LOG_LINES:]
           if LOG.exists() else [])

    def latest(prefix: str) -> str:
        return next((line.removeprefix(prefix) for line in reversed(log)
                     if line.startswith(prefix)), "")

    results = REPORT_DIR / "results.json"
    return {"state": state, "returncode": code, "phase": latest(">>> "),
            "error": latest("ERROR: "), "log": log,
            "results_mtime": results.stat().st_mtime_ns if results.exists() else None}
