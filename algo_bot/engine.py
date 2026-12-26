"""Runs the rules once a second and remembers the day's trade on disk."""

import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path

from fyers_market import IST, SessionExpired

from . import ema, strategy
from .broker import (BUY, INDEX, Broker, check_stop, live_entry, live_exit,
                     stop_trigger)

# Set ALGO_BOT_PAPER_ONLY=1 (the backtest app does this) to refuse live mode outright.
PAPER_ONLY = os.getenv("ALGO_BOT_PAPER_ONLY", "").strip() == "1"
# Seconds between price checks: 30 requests a minute, within the FYERS limit.
POLL_SECONDS = 2
# Seconds before asking again for a candle that has not arrived yet, and for the
# first candle of a day (on a holiday there is none).
CANDLE_RETRY = 5
FIRST_CANDLE_RETRY = 30
HISTORY_RETRY = 60
# 5-minute candles shown on the EMA chart: two trading days.
EMA_CHART = 150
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
        self.history: list = []  # earlier days' 5-minute candles, for the averages
        self.history_tried = 0.0
        self.history_error = ""
        self.rows: list[dict] = []  # 5-minute candles with their averages
        self.signals = {"signals": [], "pending": None}
        self.skipped = 0  # the EMA signal already turned down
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
            new = strategy.clean_settings({**self.settings, **values})
            if self.open_trade and new["strategy"] != self.settings["strategy"]:
                raise ValueError("Wait until the open trade is closed to change strategy.")
            self.settings = new
            self.box = None
            self.message = ""
            self._save("settings.json", self.settings)

    def set_mode(self, mode: str, confirm: str = "") -> None:
        with self.lock:
            if mode not in ("paper", "live"):
                raise ValueError("Unknown mode.")
            if mode == "live" and PAPER_ONLY:
                raise ValueError("Live trading is turned off in the app. Paper mode only.")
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
        if trade.get("strategy") == "ema":
            self._settle_ema(trade, day)
            return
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

    def _settle_ema(self, trade: dict, day: date) -> None:
        close_at = strategy.at(datetime.combine(day, clock_time(12), IST),
                               trade["rules"]["exit_time"])
        try:
            option = self._wait(self.broker.candles, day, trade["symbol"])
        except ValueError:  # FYERS no longer has this contract
            option = []
        moment, price, reason = ema.walk(trade, option, close_at)
        trade.setdefault("reason", reason)
        trade.update(state="closed", option_exit=price, exit_time=int(moment))
        trade["note"] = ("No option price for that day." if price is None else
                         "Worked out later from 1-minute candles; crossovers were not checked.")

    def _uses_ema(self) -> bool:
        trade = self.open_trade
        return (trade.get("strategy", "orb") if trade else self.settings["strategy"]) == "ema"

    def _read_ema(self, now: datetime) -> None:
        """Bring the averages and today's crossovers up to date."""
        stamp = now.timestamp()
        if not self.history and stamp - self.history_tried >= HISTORY_RETRY:
            self.history_tried = stamp
            today = now.date()
            try:
                found = ema.in_session(self._wait(
                    self.broker.history, today - timedelta(days=ema.WARM_UP_DAYS),
                    today - timedelta(days=1)))
                if len(found) < ema.MIN_WARM_UP:
                    raise ValueError("Not enough past candles for the averages yet.")
                self.history = found
            except (OSError, ValueError) as error:
                self.history_error = f"EMA history: {error}"
        if not self.history:
            self.problem = self.history_error  # shown until it has loaded
            self.rows, self.signals = [], {"signals": [], "pending": None}
            return
        self.rows = ema.read(self.history + ema.five_minutes(self._final(now), stamp))
        self.signals = ema.follow(self.rows, now, self.settings, self.trades)

    def _step(self, now: datetime) -> None:
        stamp = now.timestamp()
        if self._uses_ema() and not self.history:
            self._read_ema(now)  # also outside market hours, so the chart has something to show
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
        if self._uses_ema():
            self._read_ema(now)
        if trade:
            self._manage(trade, now)
        elif self._uses_ema():
            self._look_for_cross(now)
        elif self.box and not self._taken("orb"):
            self._look_for_entry(now)

    def _taken(self, name: str) -> list[dict]:
        """Today's trades of one strategy."""
        return [t for t in self.trades if t.get("strategy", "orb") == name]

    def _loss_room(self) -> float:
        """Rupees that can still be lost today."""
        done = sum(self._with_profit(t)["profit"] or 0
                   for t in self.trades if t["state"] == "closed")
        return max(0.0, self.settings["max_loss"] + min(0.0, done))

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

        if self._loss_room() <= 0:
            self.message = "The daily loss limit is used up; no more trades today."
            return
        self._enter({**signal, "strategy": "orb", "range": self.box}, signal["entry"], now)

    def _look_for_cross(self, now: datetime) -> None:
        """Buy when an EMA 9/21 crossover has just been confirmed."""
        settings, stamp = self.settings, now.timestamp()
        if not self.rows:
            return
        if stamp > strategy.at(now, settings["ema_end"]) + ENTRY_WINDOW:
            self.message = "No more entries today: the entry time is over."
            return
        # Fetched ahead of time, so an entry is not delayed by the download.
        self._wait(self.broker.load_options, now.date())
        if settings is not self.settings:
            return
        if len(self._taken("ema")) >= settings["ema_max_trades"]:
            self.message = "All of today's EMA trades are used."
            return
        if self._loss_room() <= 0:
            self.message = "The daily loss limit is used up; no more trades today."
            return
        found = self.signals["signals"]
        if not found or found[-1]["time"] == self.skipped:
            return
        signal = found[-1]
        if any(t["time"] == signal["time"] for t in self._taken("ema")):
            return
        if stamp - signal["time"] > ENTRY_WINDOW:
            when = datetime.fromtimestamp(signal["time"], IST).strftime("%H:%M")
            self.message = (f"The {signal['direction']} signal at {when} was missed. "
                            "Waiting for the next crossover.")
            return
        self._enter({
            "direction": signal["direction"], "time": signal["time"], "strategy": "ema",
            "entry": self.price if self.price is not None else signal["close"],
            "stop": None, "target": None, "range": None, "rules": ema.rules(settings),
        }, signal["close"], now)

    def _enter(self, signal: dict, spot: float, now: datetime) -> None:
        """Buy the at-the-money option for a signal of either strategy."""
        settings = self.settings
        kind = "CE" if signal["direction"] == "buy" else "PE"
        option = self._wait(
            self.broker.option, now.date(), strategy.atm_strike(spot), kind,
            settings["expiry"])
        premium = self._wait(self.broker.prices, [option["symbol"]]).get(option["symbol"])
        if settings is not self.settings:
            return  # settings were saved meanwhile; decide again on the next tick
        if premium is None:
            raise ValueError(f"No price yet for {option['symbol']}.")
        lots, room = settings["lots"], self._loss_room()
        if signal["strategy"] == "ema":
            stop = signal["rules"]["stop"]
            lots = ema.lots_for(premium, option["lot"], lots, room, stop)
            if lots < 1:
                self.skipped = signal["time"]
                risk = premium * stop / 100 * option["lot"]
                self.message = (f"Signal skipped: one lot at ₹{premium:,.2f} risks ₹{risk:,.0f}, "
                                f"more than the ₹{room:,.0f} left of the daily loss limit.")
                return
        trade = {
            **signal,
            "mode": self.mode,
            "symbol": option["symbol"],
            "strike": option["strike"],
            "type": kind,
            "expiry": str(option["expiry"]),
            "lots": lots,
            "quantity": lots * option["lot"],
            "max_loss": room,
            "earlier_orders": [t[key] for t in self.trades
                               for key in ("order_id", "stop_id") if t.get(key)],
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
            if trade.get("strategy") == "ema":
                decision = self._ema_exit(trade, now)
            else:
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

    def _ema_exit(self, trade: dict, now: datetime) -> tuple[str, float | None] | None:
        rule, entry, price = trade["rules"], trade.get("option_entry"), self.option_price
        if trade["state"] == "open" and entry is not None:
            peak = max(trade.get("peak", entry), entry)
            level, reason = ema.premium_stop(entry, peak, rule)
            if price is not None and price <= level:
                return reason, self.price
            trade["peak"] = peak = max(peak, price or 0)
            trade["premium_stop"], trade["stop_kind"] = ema.premium_stop(entry, peak, rule)
            crossed = ema.opposite_cross(self.rows, trade)
            # Once the stop is trailing it decides alone.
            if crossed and not ema.trailing(entry, peak, rule):
                trade["exit_signal"] = crossed
                return "opposite crossover", self.price
        if now.timestamp() >= strategy.at(now, rule["exit_time"]):
            return "exit time", self.price
        return None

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
            if trade.get("strategy") == "ema":
                limit = min(limit, entry * trade["quantity"] * trade["rules"]["stop"] / 100)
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
        if self.settings["strategy"] == "ema":
            pending = self.signals["pending"]
            return f"{pending} pending" if pending else "watching" if self.rows else "waiting"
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
        in_hours = (strategy.at(now, strategy.MARKET_OPEN) <= stamp <= strategy.at(now, "15:30")
                    # Shut at weekends, except for the rare special session.
                    and (now.weekday() < 5 or bool(self.candles)))
        # Only meaningful during market hours: after 15:30 old candles are not 'current'.
        fresh = in_hours and bool(self.candles) and stamp - self.complete < 120
        if self._uses_ema():
            return self._ema_conditions(now, in_hours, fresh)
        last_entry = strategy.last_entry_time(now, self.settings)
        entry_open = self.box is not None and not self._taken("orb") and stamp < last_entry
        rows = [
            {"label": "Logged in to FYERS", "ok": self.broker is not None},
            {"label": "Market hours (9:15 to 15:30 IST)", "ok": in_hours},
            {"label": "Candles up to date", "ok": fresh},
            {"label": "Opening range ready", "ok": self.box is not None},
            {"label": "Entry window open", "ok": entry_open,
             "detail": "until " + datetime.fromtimestamp(last_entry, IST).strftime("%H:%M")},
        ]
        return rows + self._trade_conditions()

    def _ema_conditions(self, now: datetime, in_hours: bool, fresh: bool) -> list[dict]:
        settings, stamp = self.settings, now.timestamp()
        used, most, room = len(self._taken("ema")), settings["ema_max_trades"], self._loss_room()
        in_window = (in_hours and strategy.at(now, settings["ema_start"]) <= stamp
                     <= strategy.at(now, settings["ema_end"]) + ENTRY_WINDOW)
        return [
            {"label": "Logged in to FYERS", "ok": self.broker is not None},
            {"label": "Market hours (9:15 to 15:30 IST)", "ok": in_hours},
            {"label": "Candles up to date", "ok": fresh},
            {"label": "EMA history loaded", "ok": bool(self.history),
             "detail": f"{len(self.history)} candles" if self.history else ""},
            {"label": "Entry window open", "ok": in_window,
             "detail": f"{settings['ema_start']} to {settings['ema_end']}"},
            {"label": "Trades left today", "ok": used < most, "detail": f"{used} of {most} used"},
            {"label": "Daily loss room", "ok": room > 0, "detail": f"₹{room:,.0f} left"},
        ] + self._trade_conditions()

    def _trade_conditions(self) -> list[dict]:
        rows, trade = [], self.open_trade
        if trade:
            rows.append({"label": "Trade open", "ok": True,
                         "detail": f"{trade['mode']}, {trade['strike']} {trade['type']}"})
            if trade["mode"] == "live":
                rows.append({"label": "Stop-loss resting at FYERS",
                             "ok": bool(trade.get("stop_id")) and not trade.get("warning")})
        return rows

    def _ema_view(self, now: datetime) -> dict:
        """The averages and signals for the dashboard's EMA panel and chart."""
        rows = self.rows
        chart = [[*r["candle"], round(r["fast"], 2), round(r["slow"], 2), round(r["trend"], 2),
                  r["cross"]] for r in rows[-EMA_CHART:]]
        last = rows[-1] if rows else None
        crossed = next((r for r in reversed(rows) if r["cross"]), None)
        return {
            "chart": chart,
            "last": last and {"time": last["time"] + ema.STEP, "close": last["close"],
                              "fast": round(last["fast"], 2), "slow": round(last["slow"], 2),
                              "trend": round(last["trend"], 2)},
            "crossed": crossed and {"direction": crossed["cross"],
                                    "time": crossed["time"] + ema.STEP},
            "pending": self.signals["pending"],
            "signals": self.signals["signals"],
            "used": len(self._taken("ema")),
            "room": round(self._loss_room(), 2),
        }

    def snapshot(self) -> dict:
        with self.lock:
            trades = [self._with_profit(t) for t in self.trades]
            orb = self._taken("orb")
            return {
                "strategy": self.settings["strategy"],
                "cross": self._ema_view(self.clock()) if self._uses_ema() else None,
                "day": self.day,
                "status": self.status(),
                "mode": self.mode,
                "settings": self.settings,
                "range": orb[-1]["range"] if orb else self.box,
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
