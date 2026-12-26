"""Local app for the trading strategies: switch each one on or off and see its output.

Optional standalone strategy controls. The integrated page is /dashboard in algo_bot.
To run this page by itself from the project folder:

    .venv\\Scripts\\python.exe backtest\\app\\server.py      # open http://127.0.0.1:5002/

Strategies:
  * EMA 9/21 options backtest: runs once, writes reports/ (historical data only).
  * Opening range breakout bot: runs as its own process, always in PAPER mode.
    The app sets ALGO_BOT_PAPER_ONLY=1, so the bot refuses live mode even if asked.
    Its dashboard is at http://localhost:5001/dashboard; log in at http://localhost:5000/.

Each strategy is a separate child process with its own log file. Switching one off
stops only that process. Binds to 127.0.0.1 only.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
BACKTEST_DIR = APP_DIR.parent
PROJECT = BACKTEST_DIR.parent
REPORT_DIR = BACKTEST_DIR / "reports"
HOST, PORT = "127.0.0.1", 5002
BOT_DASHBOARD = "http://localhost:5001/dashboard"

# Child processes per strategy. Each is a fixed command; the browser cannot change it.
STRATEGIES = {
    "ema_backtest": {
        "name": "EMA 9/21 options backtest",
        "kind": "Backtest",
        "description": ("Runs on FYERS expired F&O history, Mar-Aug 2026. Standard plan allows 10 expired intraday requests/day; "
                        "saved data is reused if you rerun it on later days. Higher quota is needed to finish in one day."),
        "command": [sys.executable, "-u", str(BACKTEST_DIR / "backtest.py")],
        "log": BACKTEST_DIR / "run.log",
        "env": {},
        "url": None,
    },
    "algo_bot": {
        "name": "Opening range breakout bot",
        "kind": "Paper trading",
        "description": "NIFTY options, 30-minute range, 1:3 target. Paper only: no real orders from this app.",
        "command": [sys.executable, "-u", "-m", "algo_bot"],
        "log": PROJECT / "algo_bot" / "data" / "bot_output.log",
        "env": {"ALGO_BOT_PAPER_ONLY": "1", "ALGO_BOT_NO_BROWSER": "1",
                "FYERS_BIND_PORT": "5001"},
        "url": BOT_DASHBOARD,
    },
}

_lock = threading.Lock()
_procs: dict[str, subprocess.Popen] = {}
_started: dict[str, str] = {}
_handles: dict[str, object] = {}
_last: dict[str, tuple[str, int | None]] = {}  # how the previous run ended


def _state(key: str) -> tuple[str, int | None]:
    """idle | running | finished | paused | failed | stopped. Call under _lock."""
    proc = _procs.get(key)
    if proc is None:
        return _last.get(key, ("idle", None))
    code = proc.poll()
    if code is None:
        return "running", None
    if key in _handles:  # the run has ended; release its log file
        _handles.pop(key).close()
    del _procs[key]
    if code == 0:
        _last[key] = ("finished", code)
    elif key == "ema_backtest" and code == 75:
        _last[key] = ("paused", code)
    else:
        _last[key] = (("stopped" if code < 0 else "failed"), code)
    return _last[key]


def _tail(path: Path, lines: int = 150) -> list[str]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return text[-lines:]


def _phase(log: list[str]) -> str:
    for line in reversed(log):
        if line.startswith(">>> "):
            return line[4:]
    return ""


def start(key: str) -> tuple[int, dict]:
    if key not in STRATEGIES:
        return 404, {"error": "Unknown strategy."}
    spec = STRATEGIES[key]
    with _lock:
        if _state(key)[0] == "running":
            return 409, {"error": "Already running."}
        spec["log"].parent.mkdir(parents=True, exist_ok=True)
        _last.pop(key, None)
        handle = open(spec["log"], "w", encoding="utf-8")
        env = {**os.environ, **spec["env"]}
        try:
            _procs[key] = subprocess.Popen(
                spec["command"], cwd=str(PROJECT), env=env,
                stdout=handle, stderr=subprocess.STDOUT,
            )
        except OSError as error:
            handle.close()
            return 500, {"error": f"Could not start: {error}"}
        _handles[key] = handle
        _started[key] = datetime.now().isoformat(timespec="seconds")
        return 200, {"started": _started[key]}


def stop(key: str) -> tuple[int, dict]:
    if key not in STRATEGIES:
        return 404, {"error": "Unknown strategy."}
    with _lock:
        if _state(key)[0] != "running":
            return 409, {"error": "Not running."}
        proc = _procs.pop(key)
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if key in _handles:
            _handles.pop(key).close()
        return 200, {"stopped": True}


def reset(key: str) -> tuple[int, dict]:
    """Clear EMA run state and reports without deleting reusable market data."""
    if key != "ema_backtest":
        return 404, {"error": "Reset is only available for the EMA backtest."}
    with _lock:
        if _state(key)[0] == "running":
            return 409, {"error": "Stop the EMA backtest before resetting it."}
        _last.pop(key, None)
        _started.pop(key, None)
        log_path = STRATEGIES[key]["log"]
        if log_path.exists():
            log_path.unlink()
        for name in RESET_FILES:
            target = REPORT_DIR / name
            if target.exists():
                target.unlink()
    return 200, {"reset": True}


def strategy_status(key: str) -> dict:
    spec = STRATEGIES[key]
    with _lock:
        state, code = _state(key)
        started = _started.get(key)
    log = _tail(spec["log"])
    error = next((line.removeprefix("ERROR: ") for line in reversed(log)
                  if line.startswith("ERROR: ")), "")
    results_path = REPORT_DIR / "results.json"
    results_mtime = results_path.stat().st_mtime_ns if key == "ema_backtest" and results_path.exists() else None
    return {
        "id": key,
        "name": spec["name"],
        "kind": spec["kind"],
        "description": spec["description"],
        "url": spec["url"],
        "state": state,
        "returncode": code,
        "started": started if state == "running" else None,
        "phase": _phase(log),
        "error": error,
        "log": log,
        "has_results": results_mtime is not None,
        "results_mtime": results_mtime,
    }


def all_status() -> dict:
    return {"strategies": [strategy_status(k) for k in STRATEGIES]}


# Report files the page may download. Nothing else in reports/ is served.
SERVED = {
    "results.json": "application/json",
    "trade_log.csv": "text/csv",
    "summary.txt": "text/plain; charset=utf-8",
    "hero.png": "image/png",
    "net_equity.png": "image/png",
    "drawdown.png": "image/png",
    "monthly_pnl.png": "image/png",
}
RESET_FILES = tuple(SERVED)


class Handler(BaseHTTPRequestHandler):
    server_version = "StrategyApp/2.0"

    def log_message(self, fmt, *args):  # keep the console quiet
        return

    def _send(self, code: int, body: bytes, content_type: str, filename: str | None = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: dict):
        self._send(code, json.dumps(data).encode("utf-8"), "application/json")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._send(200, (APP_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/strategies":
            return self._json(200, all_status())
        if path == "/api/results":
            target = REPORT_DIR / "results.json"
            if not target.exists():
                return self._json(404, {"error": "No results yet. Run the backtest first."})
            return self._send(200, target.read_bytes(), "application/json")
        if path.startswith("/reports/"):
            name = path[len("/reports/"):]
            if name in SERVED and (REPORT_DIR / name).exists():
                download = name if name.endswith(".csv") else None
                return self._send(200, (REPORT_DIR / name).read_bytes(), SERVED[name], download)
            return self._json(404, {"error": "Not available."})
        return self._json(404, {"error": "Not found."})

    def do_POST(self):
        parts = self.path.split("?", 1)[0].strip("/").split("/")
        # POST /api/strategies/<key>/start, /stop or /reset
        if len(parts) == 4 and parts[:2] == ["api", "strategies"] and parts[3] in ("start", "stop", "reset"):
            action = {"start": start, "stop": stop, "reset": reset}[parts[3]]
            return self._json(*action(parts[2]))
        return self._json(404, {"error": "Not found."})


def stop_all() -> None:
    for key in list(STRATEGIES):
        if _state(key)[0] == "running":
            stop(key)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    server = ThreadingHTTPServer((HOST, args.port), Handler)
    print(f"Strategy app: http://{HOST}:{args.port}/   (Ctrl+C quits and stops any running strategy)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_all()
        server.server_close()


if __name__ == "__main__":
    main()
