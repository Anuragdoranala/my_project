"""Runs the rules once a second and remembers the day's trade on disk."""

import json
import threading
import time
from datetime import date, datetime
from datetime import time as clock_time
from pathlib import Path

from fyers_market import IST, SessionExpired

from . import strategy
from .broker import (BUY, INDEX, Broker, check_stop, live_entry, live_exit,
                     stop_trigger)

# Seconds between price checks: 30 requests a minute, within the FYERS limit.
POLL_SECONDS = 2
# Seconds before asking again for a candle that has not arrived yet, and for the
# first candle of a day (on a holiday there is none).
CANDLE_RETRY = 5
FIRST_CANDLE_RETRY = 30
# An entry must be made this soon after its candle opens, or it is skipped.
ENTRY_WINDOW = 20
# Seconds between looks at a resting stop-loss order (two requests each time).
STOP_CHECK = 15


def now_india() -> datetime:
    return datetime.now(IST)


class Engine:
    def __init__(self, folder: Path, clock=now_india) -> None:
        folder.mkdir(exist_ok=True)
        self.folder = folder
        self.clock = clock
        # Guards the bot's state. It is let go while waiting on FYERS, so the
        # dashboard stays responsive. Only one thread may call tick().
        self.lock = threading.RLock()
        self.broker: Broker | None = None
        self.mode = "paper"  # every start is paper; live must be chosen again
        self.settings = dict(strategy.DEFAULTS)
        saved = self._load("settings.json")
        if saved:
            self.settings = strategy.clean_settings({**strategy.DEFAULTS, **saved})
        self.day = None
        self.trades: list[dict] = []
        self.checked = 0.0  # when the bot last looked at the market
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

    def _wait(self, call, *args):
        """Run a slow FYERS call without the lock. Only for use inside tick()."""
        self.lock.release()
        try:
            return call(*args)
        finally:
            self.lock.acquire()

    def _live(self, step, trade: dict):
        """Run a live order step on a copy, so the dashboard never sees it half done."""
        working = dict(trade)
        try:
            return self._wait(step, self.broker, working)
        finally:
            trade.update(working)

    def _new_day(self, now: datetime) -> None:
        self.day = str(now.date())
        self.trades = self._load(f"trades-{self.day}.json") or []
        self.candles: list = []
        self.fetched = 0.0
        self.complete = 0.0  # when the candles held were downloaded
        self.box = None
        self.price = None
        self.option_price = None
        self.message = ""
        self.error = ""
        self.notice = ""
        self.unsettled = True  # look for trades left open on earlier days
        self.settle_tried = 0.0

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
            self.checked = now.timestamp()
            if str(now.date()) != self.day:
                self._new_day(now)
            try:
                self.problem = ""
                self._settle_old_trades(now)
                self._step(now)
                self.error = self.problem
            except SessionExpired:
                raise
            except (OSError, ValueError) as error:
                self.error = str(error)

    def _settle_old_trades(self, now: datetime) -> None:
        """Give a result to trades the bot did not see close on an earlier day."""
        if not self.unsettled or now.timestamp() - self.settle_tried < 60:
            return
        self.settle_tried = now.timestamp()
        try:
            for path in sorted(self.folder.glob("trades-*.json")):
                day = path.stem.removeprefix("trades-")
                if day >= self.day:
                    continue
                trades = self._load(path.name)
                for trade in trades:
                    if trade["state"] == "closed":
                        continue
                    if trade["mode"] == "paper":
                        self._settle_paper(trade, date.fromisoformat(day))
                    else:  # never send orders for an old day
                        trade.update(state="closed", option_exit=None)
                        trade.setdefault("reason", "left open")
                        trade["note"] = "Exit not confirmed. Check your positions in FYERS."
                    self._save(path.name, trades)
                    self.notice = (f"The {trade['mode']} trade of {day} was still open. "
                                   f"Closed as: {trade['reason']}. {trade.get('note', '')}")
            self.unsettled = False
        except (OSError, ValueError) as error:  # tried again in a minute
            self.problem = f"Could not settle an earlier trade: {error}"

    def _settle_paper(self, trade: dict, day: date) -> None:
        """Work out from that day's candles when and where the trade ended."""
        candles = self._wait(self.broker.candles, day)
        if not candles:
            raise ValueError(f"no index candles for {day}")
        end = datetime.combine(day, clock_time(23, 59), IST)
        close_at = strategy.at(end, self.settings["exit_time"])
        hit = None
        if "reason" not in trade:
            price = next((c[1] for c in candles if c[0] >= close_at), candles[-1][4])
            trade["reason"], trade["index_exit"] = strategy.index_exit(
                trade, candles, price, end, self.settings)
            if trade["reason"] != "exit time":
                stop = trade["reason"] == "stop-loss"
                level = trade["stop"] if stop else trade["target"]
                below = (trade["direction"] == "buy") == stop
                hit = next(c[0] for c in candles if c[0] >= trade["time"]
                           and (c[3] <= level if below else c[2] >= level))
        try:
            option = self._wait(self.broker.candles, day, trade["symbol"])
        except ValueError:  # FYERS no longer has this contract
            option = []
        moment = hit if hit is not None else close_at
        before = [c for c in option if c[0] <= moment]
        price = None
        if before:
            last = before[-1]
            # At the exit time use that minute's open; after a touch, its close.
            price = last[1] if hit is None and last[0] == moment else last[4]
        trade.update(state="closed", option_exit=price, exit_time=int(moment))
        if price is None:
            trade["note"] = "No option price for that day."

    def _step(self, now: datetime) -> None:
        stamp = now.timestamp()
        market_open = strategy.at(now, strategy.MARKET_OPEN)
        trade = self.open_trade
        if stamp < market_open or (stamp > strategy.at(now, "15:30") and not trade):
            if self.candles or stamp < market_open:
                return

        # Fetch candles at each new minute, retrying until the newest one has arrived.
        minute = int(stamp // 60 * 60)
        current = bool(self.candles) and self.candles[-1][0] >= minute
        retry = CANDLE_RETRY if self.candles else FIRST_CANDLE_RETRY
        if not current and (self.fetched < minute or stamp - self.fetched >= retry):
            self.fetched = stamp
            try:
                self.candles = self._wait(self.broker.candles, now.date())
                self.complete = stamp
            except (OSError, ValueError) as error:
                self.problem = str(error)

        # A failed download must not stop an open trade from being exited on time.
        symbols = [INDEX] + ([trade["symbol"]] if trade else [])
        try:
            prices = self._wait(self.broker.prices, symbols)
        except (OSError, ValueError) as error:
            self.problem = str(error)
            prices = {}
        self.price = prices.get(INDEX)
        self.option_price = prices.get(trade["symbol"]) if trade else None

        self.box = strategy.opening_range(self._final(now), now, self.settings)
        if trade:
            self._manage(trade, now)
        elif not self.trades and self.box:
            self._look_for_entry(now)

    def _final(self, now: datetime) -> list:
        """Candles without any that ended after the last download: they are half made."""
        return [c for c in self.candles
                if c[0] + 60 <= self.complete or c[0] + 60 > now.timestamp()]

    def _look_for_entry(self, now: datetime) -> None:
        # Fetched ahead of time, so an entry is not delayed by the download.
        self._wait(self.broker.load_options, now.date())
        settings = self.settings
        signal = strategy.find_signal(
            self._final(now), self.box, now, self.settings, self.price)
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
        option = self._wait(
            self.broker.option, now.date(), strategy.atm_strike(signal["entry"]), kind,
            settings["expiry"])
        premium = self._wait(self.broker.prices, [option["symbol"]]).get(option["symbol"])
        if settings is not self.settings:
            return  # settings were saved meanwhile; decide again on the next tick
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
            "max_loss": self.settings["max_loss"],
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
                trade["order_id"] = self._wait(
                    self.broker.place, trade["symbol"], trade["quantity"], BUY)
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
        if "reason" not in trade and self._loss_limit_hit(trade):
            trade["reason"], trade["index_exit"] = "loss limit", self.price
            self._save_trades()
        try:
            if trade["state"] == "sending":
                self._live(live_entry, trade)
            if trade["mode"] == "live" and trade["state"] == "open" and "reason" not in trade:
                self._guard(trade, now)
            if "reason" in trade and trade["state"] != "closed":
                if trade["mode"] == "live":
                    self._live(live_exit, trade)
                elif self.option_price is not None:
                    trade.update(state="closed", option_exit=self.option_price)
            if trade["state"] == "closed":
                trade.setdefault("exit_time", int(now.timestamp()))
        finally:
            self._save_trades()

    def _loss_limit_hit(self, trade: dict) -> bool:
        entry, limit = trade.get("option_entry"), trade.get("max_loss")
        if trade["state"] != "open" or None in (entry, limit, self.option_price):
            return False
        return (entry - self.option_price) * trade["quantity"] >= limit

    def _guard(self, trade: dict, now: datetime) -> None:
        """Keep a stop-loss order at FYERS, in case this computer stops."""
        if "stop_sent" not in trade:
            entry, limit = trade.get("option_entry"), trade.get("max_loss")
            if entry is None or limit is None:
                return
            trigger = stop_trigger(entry, limit, trade["quantity"])
            if trigger is None:
                return  # the whole premium is less than the limit
            trade.update(stop_sent=time.time(), stop_trigger=trigger)
            self._save_trades()  # saved first, so a restart can't place two
            try:
                trade["stop_id"] = self._wait(
                    self.broker.place_stop, trade["symbol"], trade["quantity"], trigger)
            except (OSError, ValueError, SessionExpired) as error:
                trade["warning"] = (f"FYERS did not confirm the stop-loss order: {error} "
                                    "Check your order book.")
                if isinstance(error, ValueError):
                    trade["stop_sent"] = 0  # refused outright: no order to wait for
        elif now.timestamp() - trade.get("stop_checked", 0) >= STOP_CHECK:
            trade["stop_checked"] = now.timestamp()
            reason = self._live(check_stop, trade)
            if reason:
                trade.setdefault("reason", reason)
                trade.setdefault("index_exit", self.price)

    # ---- what the dashboard shows --------------------------------------------

    def status(self) -> str:
        if self.trades:
            trade = self.trades[-1]
            if trade["state"] != "closed":
                return trade["direction"]
            stopped = ("stop-loss", "exchange stop-loss", "loss limit")
            return "stopped out" if trade.get("reason") in stopped else "exited"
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

    def _conditions(self, now: datetime) -> list[dict]:
        """What the bot needs in order to act, for the dashboard to show."""
        stamp = now.timestamp()
        trade = self.open_trade
        in_hours = strategy.at(now, strategy.MARKET_OPEN) <= stamp <= strategy.at(now, "15:30")
        # Only meaningful during market hours: after 15:30 old candles are not 'current'.
        fresh = in_hours and bool(self.candles) and stamp - self.complete < 120
        last_entry = strategy.last_entry_time(now, self.settings)
        entry_open = self.box is not None and not self.trades and stamp < last_entry
        rows = [
            {"label": "Logged in to FYERS", "ok": self.broker is not None},
            {"label": "Market hours (9:15 to 15:30 IST)", "ok": in_hours},
            {"label": "Candles up to date", "ok": fresh},
            {"label": "Opening range ready", "ok": self.box is not None},
            {"label": "Entry window open", "ok": entry_open,
             "detail": "until " + datetime.fromtimestamp(last_entry, IST).strftime("%H:%M")},
        ]
        if trade:
            rows.append({"label": "Trade open", "ok": True,
                         "detail": f"{trade['mode']}, {trade['strike']} {trade['type']}"})
            if trade["mode"] == "live":
                rows.append({"label": "Stop-loss resting at FYERS",
                             "ok": bool(trade.get("stop_id")) and not trade.get("warning")})
        return rows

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
                "notice": self.notice,
                "error": self.error,
                "warning": (self.open_trade or {}).get("warning", ""),
                "checked": self.checked,
                "atm": strategy.atm_strike(self.price) if self.price else None,
                "conditions": self._conditions(self.clock()),
            }
