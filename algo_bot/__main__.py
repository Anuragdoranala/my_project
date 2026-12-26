"""Start with: python -m algo_bot"""

import errno
import json
import os
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from fyers_login import (
    APP_HOST, BIND_HOST, LOCAL_ORIGIN, LOGIN_PORT, LOGIN_URL, MAX_REQUEST_SIZE, PORT,
    FyersLogin, LocalHTTPServer, RequestHandler,
)
from fyers_market import Market, SessionExpired
from backtest.app import server as strategy_control

from .broker import Broker
from .engine import POLL_SECONDS, Engine
from .tune import Tuner

FOLDER = Path(__file__).resolve().parent
FILES = {
    "/dashboard": ("dashboard.html", "text/html; charset=utf-8"),
    "/bot.js": ("bot.js", "text/javascript; charset=utf-8"),
    "/bot.css": ("bot.css", "text/css; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


class BotHandler(RequestHandler):
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/" and PORT != LOGIN_PORT:
            self.send_response(302)
            self.send_header("Location", LOGIN_URL)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        elif path == "/api/state":
            if self.headers.get("Host") != f"{APP_HOST}:{PORT}":
                self._send_json(403, {"error": "Request must come from this local app."})
                return
            state = self.server.engine.snapshot()
            state["logged_in"] = self.server.service.market is not None
            state["tune"] = self.server.tuner.state()
            state["ema"] = strategy_control.strategy_status("ema_backtest")
            self._send_json(200, state)
        elif path == "/api/ema/results":
            if self.headers.get("Host") != f"{APP_HOST}:{PORT}":
                self._send_json(403, {"error": "Request must come from this local app."})
                return
            target = strategy_control.REPORT_DIR / "results.json"
            if not target.exists():
                self._send_json(404, {"error": "No completed EMA results yet."})
                return
            content = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
        elif path.startswith("/ema/reports/"):
            if self.headers.get("Host") != f"{APP_HOST}:{PORT}":
                self._send_json(403, {"error": "Request must come from this local app."})
                return
            name = path.removeprefix("/ema/reports/")
            content_type = strategy_control.SERVED.get(name)
            target = strategy_control.REPORT_DIR / name
            if not content_type or not target.is_file():
                self._send_json(404, {"error": "Report not found."})
                return
            content = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            if name.endswith(".csv"):
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            self.wfile.write(content)
        elif path == "/market":
            # The market dashboard, which /dashboard would otherwise hide.
            self.path = "/dashboard"
            super().do_GET()
        elif path in FILES:
            filename, content_type = FILES[path]
            content = (FOLDER / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
        else:
            super().do_GET()  # the login page and its files

    def do_POST(self) -> None:
        if self.path not in ("/api/settings", "/api/mode", "/api/exit", "/api/tune",
                             "/api/ema/start", "/api/ema/stop", "/api/ema/reset"):
            super().do_POST()  # login
            return
        if (self.headers.get("Origin") != LOCAL_ORIGIN
                or self.headers.get("Host") != f"{APP_HOST}:{PORT}"
                or self.headers.get_content_type() != "application/json"):
            self._send_json(403, {"error": "Request must come from this local app."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST_SIZE:
                raise ValueError("Invalid request size.")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Invalid request data.")
            engine = self.server.engine
            if self.path == "/api/ema/start":
                if self.server.service.market is None:
                    raise ValueError("Log in to FYERS on port 5000 before starting the EMA backtest.")
                code, result = strategy_control.start("ema_backtest")
                if code != 200:
                    self._send_json(code, result)
                    return
                self._send_json(code, result)
                return
            elif self.path == "/api/ema/stop":
                code, result = strategy_control.stop("ema_backtest")
                self._send_json(code, result)
                return
            elif self.path == "/api/ema/reset":
                code, result = strategy_control.reset("ema_backtest")
                self._send_json(code, result)
                return
            elif self.path == "/api/settings":
                engine.change_settings(body)
            elif self.path == "/api/mode":
                if body.get("mode") == "live" and self.server.service.market is None:
                    raise ValueError("Log in to FYERS first.")
                engine.set_mode(body.get("mode"), body.get("confirm", ""))
            elif self.path == "/api/tune":
                market = self.server.service.market
                if market is None:
                    raise ValueError("Log in to FYERS first.")
                if engine.open_trade:
                    raise ValueError("Wait until the open trade is closed.")
                self.server.tuner.start(market, dict(engine.settings))
            else:
                engine.exit_now()
        except ValueError as error:
            self._send_json(400, {"error": str(error)})
            return
        self._send_json(200, engine.snapshot())


class BotServer(LocalHTTPServer):
    def __init__(self, address, service, engine: Engine) -> None:
        super().__init__(address, service)
        self.engine = engine
        self.tuner = Tuner()
        self.RequestHandlerClass = BotHandler


def run_engine(service, engine: Engine) -> None:
    while True:
        started = time.monotonic()
        try:
            service.refresh_saved_session()
            market = service.market
            if market is None:
                engine.broker = None
            elif engine.broker is None or engine.broker.market is not market:
                engine.broker = Broker(market)
            engine.tick()
        except SessionExpired as error:
            service.market = None
            engine.broker = None
            engine.error = str(error)
        except Exception as error:  # the loop must survive to manage an open trade
            traceback.print_exc()
            engine.error = f"Bot error: {error}. See the terminal."
        time.sleep(max(0.0, POLL_SECONDS - (time.monotonic() - started)))


def main() -> None:
    service = FyersLogin()
    token = os.getenv("FYERS_ACCESS_TOKEN", "").strip()
    if token:
        service.market = Market.connect(service.client_id, token)
        service.access_token = token
    engine = Engine(FOLDER / "data")
    try:
        server = BotServer((BIND_HOST, PORT), service, engine)
    except OSError as error:
        if error.errno not in (errno.EADDRINUSE, 10048):
            raise
        raise SystemExit(f"Port {PORT} is in use. Stop the other app first.")
    threading.Thread(target=run_engine, args=(service, engine), daemon=True).start()
    address = f"{LOCAL_ORIGIN}/dashboard" if service.market else LOGIN_URL
    print(f"FYERS dashboard running at {LOCAL_ORIGIN}/dashboard in PAPER mode.")
    print(f"Market page: {LOCAL_ORIGIN}/market. EMA 9/21 controls are on the dashboard.")
    # The backtest app starts this bot itself and shows its output there, so it sets
    # ALGO_BOT_NO_BROWSER=1 to stop a browser tab opening every time.
    if os.getenv("ALGO_BOT_NO_BROWSER", "").strip() != "1":
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        strategy_control.stop_all()
        server.server_close()


if __name__ == "__main__":
    main()
