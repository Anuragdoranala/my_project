"""Runs the rules once a second and remembers the day's trade on disk."""

import json
import threading
import time
from datetime import datetime
from pathlib import Path

from market import IST, SessionExpired

from . import strategy
from .broker import BUY, INDEX, Broker, live_entry, live_exit

# An entry must be made this soon after its candle opens, or it is skipped.
ENTRY_WINDOW = 20


def now_india() -> datetime:
    return datetime.now(IST)


class Engine:
    def __init__(self, folder: Path, clock=now_india) -> None:
        folder.mkdir(exist_ok=True)
        self.folder = folder
        self.clock = clock
        self.lock = threading.RLock()
        self.broker: Broker | None = None
        self.mode = "paper"  # every start is paper; live must be chosen again
        self.settings = dict(strategy.DEFAULTS)
        saved = self._load("settings.json")
        if saved:
            self.settings = strategy.clean_settings({**strategy.DEFAULTS, **saved})
        self.day = None
        self.trades: list[dict] = []
        self._new_day(clock())

    # ---- files -------------------------------------------------------------

    def _load(self, name: str):
        path = self.folder / name
        return json.loads(path.read_text("utf-8")) if path.exists() else None

    def _save(self, name: str, data) -> None:
        temporary = self.folder / (name + ".tmp")
        temporary.write_text(json.dumps(data, indent=2), "utf-8")
        temporary.replace(self.folder / name)

    def _save_trades(self) -> None:
        self._save(f"trades-{self.day}.json", self.trades)

    def _new_day(self, now: datetime) -> None:
        self.day = str(now.date())
        self.trades = self._load(f"trades-{self.day}.json") or []
        self.candles: list = []
        self.fetched = 0.0
        self.box = None
        self.price = None
        self.option_price = None
        self.message = ""
        self.error = ""

    # ---- dashboard actions ---------------------------------------------------

    @property
    def open_trade(self) -> dict | None:
        return next((t for t in self.trades if t["state"] != "closed"), None)

    def change_settings(self, values: dict) -> None:
        with self.lock:
            self.settings = strategy.clean_settings(values)
            self.box = None
            self._save("settings.json", self.settings)

    def set_mode(self, mode: str, confirm: str = "") -> None:
        with self.lock:
            if mode not in ("paper", "live"):
                raise ValueError("Unknown mode.")
            if mode == "live" and confirm != "LIVE":
                raise ValueError("Live trading needs your confirmation.")
            if self.open_trade:
                raise ValueError("Wait until the open trade is closed.")
            self.mode = mode

    def exit_now(self) -> None:
        with self.lock:
            trade = self.open_trade
            if not trade:
                raise ValueError("There is no open trade.")
            trade.setdefault("reason", "manual exit")
            trade.setdefault("index_exit", self.price)
            self._save_trades()

    # ---- the loop ------------------------------------------------------------

    def tick(self) -> None:
        with self.lock:
            if self.broker is None:
                self.error = "Log in to FYERS to start."
                return
            now = self.clock()
            if str(now.date()) != self.day:
                self._new_day(now)
            try:
                self.problem = ""
                self._step(now)
                self.error = self.problem
            except SessionExpired:
                raise
            except (OSError, ValueError) as error:
                self.error = str(error)

    def _step(self, now: datetime) -> None:
        stamp = now.timestamp()
        market_open = strategy.at(now, strategy.MARKET_OPEN)
        trade = self.open_trade
        if stamp < market_open or (stamp > strategy.at(now, "15:30") and not trade):
            if self.candles or stamp < market_open:
                return

        # Fetch candles once a minute, retrying until the newest one has arrived.
        minute = int(stamp // 60 * 60)
        current = bool(self.candles) and self.candles[-1][0] >= minute
        if not current and stamp - self.fetched >= 2:
            self.fetched = stamp
            try:
                self.candles = self.broker.candles(now.date())
            except (OSError, ValueError) as error:
                self.problem = str(error)

        # A failed download must not stop an open trade from being exited on time.
        symbols = [INDEX] + ([trade["symbol"]] if trade else [])
        try:
            prices = self.broker.prices(symbols)
        except (OSError, ValueError) as error:
            self.problem = str(error)
            prices = {}
        self.price = prices.get(INDEX)
        self.option_price = prices.get(trade["symbol"]) if trade else None

        self.box = strategy.opening_range(self.candles, now, self.settings)
        if trade:
            self._manage(trade, now)
        elif not self.trades and self.box:
            self._look_for_entry(now)

    def _look_for_entry(self, now: datetime) -> None:
        # Fetched ahead of time, so an entry is not delayed by the download.
        self.broker.load_options(now.date())
        signal = strategy.find_signal(
            self.candles, self.box, now, self.settings, self.price)
        if not signal:
            late = now.timestamp() >= strategy.last_entry_time(now, self.settings)
            self.message = "No entry today: the entry time is over." if late else ""
            return
        if signal["time"] >= strategy.last_entry_time(now, self.settings):
            self.message = "Signal came too late in the day; no trade."
            return
        if now.timestamp() - signal["time"] > ENTRY_WINDOW:
            when = datetime.fromtimestamp(signal["time"], IST).strftime("%H:%M")
            self.message = f"Today's {signal['direction']} entry at {when} was missed; no trade."
            return

        kind = "CE" if signal["direction"] == "buy" else "PE"
        option = self.broker.option(
            now.date(), strategy.atm_strike(signal["entry"]), kind, self.settings["expiry"])
        premium = self.broker.prices([option["symbol"]]).get(option["symbol"])
        if premium is None:
            raise ValueError(f"No price yet for {option['symbol']}.")
        trade = {
            **signal,
            "mode": self.mode,
            "symbol": option["symbol"],
            "strike": option["strike"],
            "type": kind,
            "expiry": str(option["expiry"]),
            "lots": self.settings["lots"],
            "quantity": self.settings["lots"] * option["lot"],
            "range": self.box,
            "option_entry": premium,
            "state": "open" if self.mode == "paper" else "sending",
            "sent": time.time(),
        }
        self.option_price = premium
        self.message = ""
        self.trades.append(trade)
        self._save_trades()  # saved before the order, so a restart can't buy twice
        if trade["mode"] == "live":
            try:
                trade["order_id"] = self.broker.place(trade["symbol"], trade["quantity"], BUY)
            except (OSError, ValueError, SessionExpired) as error:
                # It may still have reached FYERS; the order book will tell.
                trade["note"] = str(error)
            self._save_trades()

    def _manage(self, trade: dict, now: datetime) -> None:
        if "reason" not in trade:
            decision = strategy.index_exit(
                trade, self.candles, self.price, now, self.settings)
            if decision:
                trade["reason"], trade["index_exit"] = decision
                self._save_trades()
        try:
            if trade["state"] == "sending":
                live_entry(self.broker, trade)
            if "reason" in trade and trade["state"] != "closed":
                if trade["mode"] == "live":
                    live_exit(self.broker, trade)
                elif self.option_price is not None:
                    trade.update(state="closed", option_exit=self.option_price)
            if trade["state"] == "closed":
                trade.setdefault("exit_time", int(now.timestamp()))
        finally:
            self._save_trades()

    # ---- what the dashboard shows --------------------------------------------

    def status(self) -> str:
        if self.trades:
            trade = self.trades[-1]
            if trade["state"] != "closed":
                return trade["direction"]
            return "stopped out" if trade.get("reason") == "stop-loss" else "exited"
        return "range ready" if self.box else "waiting"

    def _with_profit(self, trade: dict) -> dict:
        """Profit after the 1.5 point cost, on the option and on the index."""
        row = dict(trade)
        option_now = trade.get("option_exit")
        index_now = trade.get("index_exit")
        if trade["state"] != "closed":
            option_now, index_now = self.option_price, self.price
        entry = trade.get("option_entry")
        row["profit"] = None
        row["points"] = None
        if trade.get("reason") in ("order failed", "order rejected"):
            row["profit"] = row["points"] = 0
            return row
        if entry is not None and option_now is not None:
            row["profit"] = round(
                (option_now - entry - strategy.COST_POINTS) * trade["quantity"], 2)
        if index_now is not None:
            sign = 1 if trade["direction"] == "buy" else -1
            row["points"] = round(
                sign * (index_now - trade["entry"]) - strategy.COST_POINTS, 2)
        return row

    def snapshot(self) -> dict:
        with self.lock:
            trades = [self._with_profit(t) for t in self.trades]
            return {
                "day": self.day,
                "status": self.status(),
                "mode": self.mode,
                "settings": self.settings,
                "range": trades[-1]["range"] if trades else self.box,
                "price": self.price,
                "option_price": self.option_price,
                "candles": [c[:5] for c in self.candles],
                "trades": trades,
                "total": round(sum(t["profit"] or 0 for t in trades), 2),
                "message": self.message,
                "error": self.error,
            }
