"""Tries many settings on past candles and recommends one. Changes nothing itself."""

import threading
import traceback
from datetime import datetime, timedelta
from itertools import product

from fyers_market import IST, Market

from . import ema, strategy
from .broker import INDEX

HISTORY_DAYS = 365
TRAIN_SHARE = 0.7    # settings are picked on the oldest 70% of days
MIN_TRADES = 30      # fewer trades than this say very little
MIN_TEST_TRADES = 10

GRID = {
    "range_minutes": (15, 30, 45, 60),
    "buffer_percent": (0.0, 10.0, 20.0, 30.0, 40.0, 50.0),
    "stop": (("range", 50.0), ("middle", 50.0), ("points", 30.0), ("points", 60.0)),
    "exit_time": ("14:30", "15:15", "15:25"),
}


def combinations(current: dict):
    for minutes, buffer, (stop, points), leave in product(*GRID.values()):
        yield {**current, "range_minutes": minutes, "buffer_percent": buffer,
               "stop_type": stop, "stop_points": points,
               "exit_time": leave}


def by_day(candles: list) -> list[list]:
    days: dict = {}
    for candle in sorted(candles):
        days.setdefault(datetime.fromtimestamp(candle[0], IST).date(), []).append(candle)
    return [days[day] for day in sorted(days)]


def day_points(candles: list, settings: dict) -> float | None:
    """Index points the rules would have made that day, or None for no trade."""
    end = datetime.fromtimestamp(candles[0][0], IST).replace(hour=15, minute=30, second=0)
    box = strategy.opening_range(candles, end, settings)
    if not box:
        return None
    trade = strategy.find_signal(candles, box, end, settings, None)
    if not trade or trade["time"] >= strategy.last_entry_time(end, settings):
        return None
    close_at = strategy.at(end, settings["exit_time"])
    # The price at the exit time: that candle's open, or the last one before it.
    price = next((c[1] for c in candles if c[0] >= close_at), candles[-1][4])
    _, level = strategy.index_exit(trade, candles, price, end, settings)
    sign = 1 if trade["direction"] == "buy" else -1
    return sign * (level - trade["entry"]) - strategy.COST_POINTS


def summary(points: list) -> dict:
    taken = [p for p in points if p is not None]
    return {"trades": len(taken), "points": round(sum(taken), 2),
            "wins": sum(p > 0 for p in taken)}


def tune(candles: list, current: dict, settings_list=None, progress=None) -> dict:
    days = by_day(candles)
    cut = int(len(days) * TRAIN_SHARE)
    older, recent = days[:cut], days[cut:]
    if not older or not recent:
        raise ValueError("Not enough past data to test.")
    settings_list = list(settings_list or combinations(current))

    ranked = []
    for number, settings in enumerate(settings_list, 1):
        train = summary([day_points(day, settings) for day in older])
        if train["trades"] >= MIN_TRADES:
            ranked.append((train["points"], number, settings, train))
        if progress:
            progress(number, len(settings_list))
    ranked.sort(key=lambda item: item[0], reverse=True)

    def row(settings, train=None):
        return {"settings": settings,
                "train": train or summary([day_points(d, settings) for d in older]),
                "test": summary([day_points(d, settings) for d in recent])}

    now = row(current)
    best = [row(settings, train) for _, _, settings, train in ranked[:5]]
    # Only the winner on older data is judged: choosing among the five by their
    # recent results would use up the check.
    winner = best[0] if best else None
    good = (winner is not None
            and winner["train"]["points"] > 0
            and winner["test"]["trades"] >= MIN_TEST_TRADES
            and winner["test"]["points"] > max(0, now["test"]["points"]))
    if good:
        verdict = ("The best settings on older data also made money on recent data "
                   "and beat yours there.")
    else:
        verdict = ("No recommendation: nothing held up on recent data better than "
                   "your settings. Keep them.")
    return {"kind": "orb", "days": len(days), "tested": len(settings_list), "current": now,
            "best": best, "verdict": verdict,
            "recommended": winner["settings"] if good else None}


class Tuner:
    """Runs one tuning job in the background."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status, self.message, self.result = "idle", "", None

    def state(self) -> dict:
        with self.lock:
            return {"status": self.status, "message": self.message, "result": self.result}

    def start(self, market: Market, current: dict) -> None:
        with self.lock:
            if self.status == "running":
                raise ValueError("Auto-tune is already running.")
            self.status, self.result = "running", None
            self.message = "Downloading past candles..."
        threading.Thread(target=self._run, args=(market, current), daemon=True).start()

    def _progress(self, done: int, total: int) -> None:
        if done % 25 == 0:
            with self.lock:
                self.message = f"Tested {done} of {total} combinations..."

    def _run(self, market: Market, current: dict) -> None:
        try:
            yesterday = datetime.now(IST).date() - timedelta(days=1)
            is_ema = current["strategy"] == "ema"
            found = market._download(
                INDEX, "5" if is_ema else "1", yesterday - timedelta(days=HISTORY_DAYS), yesterday)
            candles = list(found.values())
            if is_ema:  # its rules are fixed: they are checked, not tuned
                result = ema.past_check(candles, current)
            else:
                result = tune(candles, current, progress=self._progress)
            with self.lock:
                self.status, self.message, self.result = "done", "", result
        except Exception as error:  # shown on the dashboard, never kills the bot
            traceback.print_exc()
            with self.lock:
                self.status, self.message = "error", f"Auto-tune failed: {error}"
