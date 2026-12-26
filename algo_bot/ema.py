"""EMA 9/21 crossover rules on 5-minute Nifty candles, as set out in backtest/strategy.md.

A crossover counts only on a finished candle and needs the close on the right side
of EMA 50. If it is not there yet the signal waits (pending) until it is, or until the
opposite crossover or the end of the entry window cancels it.
"""

import math
from datetime import datetime

from fyers_market import IST

from . import strategy

STEP = 300              # seconds in a candle
FAST, SLOW, FILTER = 9, 21, 50
WARM_UP_DAYS = 45       # calendar days of candles loaded before today
MIN_WARM_UP = 500       # fewer earlier candles than this leave EMA 50 unreliable
SESSION_SECONDS = 375 * 60


def session_start(stamp: float) -> int:
    return strategy.at(datetime.fromtimestamp(stamp, IST), strategy.MARKET_OPEN)


def in_session(candles: list) -> list:
    """Sorted candles from 9:15 up to 15:30 only."""
    return [c for c in sorted(candles)
            if 0 <= c[0] - session_start(c[0]) < SESSION_SECONDS]


def five_minutes(minutes: list, now: float) -> list:
    """Finished 5-minute candles built from one day's 1-minute candles."""
    minutes = in_session(minutes)
    if not minutes:
        return []
    start = session_start(minutes[0][0])
    groups: dict[int, list] = {}
    for candle in minutes:
        groups.setdefault(start + (candle[0] - start) // STEP * STEP, []).append(candle)
    newest = minutes[-1][0]
    return [[time, group[0][1], max(c[2] for c in group), min(c[3] for c in group), group[-1][4]]
            for time, group in groups.items()
            # Its last minute, or a later one, must have arrived.
            if time + STEP <= now and newest >= time + STEP - 60]


def averages(closes: list, period: int) -> list:
    """Standard EMA started from the first close, the same as the backtest."""
    result, alpha = [], 2 / (period + 1)
    for close in closes:
        result.append(close if not result else result[-1] + alpha * (close - result[-1]))
    return result


def read(candles: list) -> list[dict]:
    """Each candle with its averages and, where the averages crossed, the direction."""
    closes = [c[4] for c in candles]
    rows, side = [], 0
    for candle, fast, slow, trend in zip(
            candles, averages(closes, FAST), averages(closes, SLOW), averages(closes, FILTER)):
        now = (fast > slow) - (fast < slow)  # a tie keeps the previous side
        cross = ("buy" if now > 0 else "sell") if now and side and now != side else None
        side = now or side
        rows.append({"time": candle[0], "candle": candle[:5], "close": candle[4],
                     "fast": fast, "slow": slow, "trend": trend, "cross": cross})
    return rows


class Signals:
    """Follows one day's candles. step() returns the direction once confirmed."""

    def __init__(self, day: datetime, settings: dict) -> None:
        self.first = strategy.at(day, settings["ema_start"])
        self.last = strategy.at(day, settings["ema_end"])
        self.pending: str | None = None

    def step(self, row: dict, in_position: bool = False) -> str | None:
        closed = row["time"] + STEP
        if in_position or closed > self.last:
            self.pending = None
            return None
        if row["cross"]:  # also cancels an opposite signal that was waiting
            self.pending = row["cross"]
        if not self.pending:
            return None
        right_side = (row["close"] > row["trend"] if self.pending == "buy"
                      else row["close"] < row["trend"])
        if not right_side:
            return None
        direction, self.pending = self.pending, None
        # Confirmed too early in the day: thrown away, not kept for later.
        return direction if closed >= self.first else None


def held_at(trades: list, moment: int) -> bool:
    """Whether a trade was open at a candle close. One closed by that candle was not."""
    for trade in trades:
        end = trade.get("exit_signal") or trade.get("exit_time")
        if trade["time"] < moment and (trade["state"] != "closed" or (end or 0) > moment):
            return True
    return False


def follow(rows: list, now: datetime, settings: dict, trades: list) -> dict:
    """Today's signals so far, given the trades already taken."""
    signals, found = Signals(now, settings), []
    start = strategy.at(now, strategy.MARKET_OPEN)
    for row in rows:
        if row["time"] < start:
            continue
        closed = row["time"] + STEP
        direction = signals.step(row, held_at(trades, closed))
        if direction:
            found.append({"direction": direction, "time": closed, "close": row["close"]})
    return {"signals": found, "pending": signals.pending}


def opposite_cross(rows: list, trade: dict) -> int | None:
    """Close time of the first crossover against the trade since it was entered."""
    return next((r["time"] + STEP for r in rows if r["time"] + STEP > trade["time"]
                 and r["cross"] and r["cross"] != trade["direction"]), None)


# ---- the option: size, stop and trailing stop ----------------------------------

def rules(settings: dict) -> dict:
    """Exit rules, saved in the trade so later setting changes don't move its stop."""
    return {"stop": settings["ema_stop"], "breakeven": settings["ema_breakeven"],
            "trail_start": settings["ema_trail_start"], "trail_gap": settings["ema_trail_gap"],
            "exit_time": settings["ema_exit_time"]}


def lots_for(premium: float, lot: int, most: int, room: float, stop_percent: float) -> int:
    """Lots whose loss at the stop fits in what is left of the daily loss limit."""
    risk = premium * stop_percent / 100 * lot
    return max(0, min(most, math.floor(room / risk))) if risk > 0 else 0


def trailing(entry: float, peak: float, rule: dict) -> bool:
    return peak >= entry * (1 + rule["trail_start"] / 100)


def premium_stop(entry: float, peak: float, rule: dict) -> tuple[float, str]:
    """The option price to leave at, given its highest price so far."""
    if trailing(entry, peak, rule):
        return peak - entry * rule["trail_gap"] / 100, "trailing stop"
    if peak >= entry * (1 + rule["breakeven"] / 100):
        return entry, "breakeven stop"
    return entry * (1 - rule["stop"] / 100), "stop-loss"


def walk(trade: dict, candles: list, close_at: int) -> tuple[int, float | None, str]:
    """When, at what price and why a trade ended, from the option's 1-minute candles."""
    entry = peak = trade["option_entry"]
    price = None
    for time, opening, high, low, close, *_ in candles:
        if time < trade["time"]:
            continue
        if time >= close_at:
            return close_at, opening if time == close_at or price is None else price, "exit time"
        level, reason = premium_stop(entry, peak, trade["rules"])
        if low <= level:
            return time, min(opening, level), reason
        peak, price = max(peak, high), close
    return close_at, price, "exit time"


# ---- the past year -------------------------------------------------------------

def past_check(candles: list, settings: dict) -> dict:
    """What the crossovers alone made in index points: no option prices, no stops.

    In at the next candle's open; out at the opposite crossover or the exit time.
    """
    days: dict = {}
    for row in read(in_session(candles)):
        days.setdefault(session_start(row["time"]), []).append(row)
    ordered = sorted(days)
    results = []
    seen = 0
    for start in ordered:
        rows = days[start]
        if seen >= MIN_WARM_UP:
            results += [(start, p) for p in _day_points(rows, settings)]
        seen += len(rows)
    points = [p for _, p in results]
    total = peak = drop = 0.0
    months: dict = {}
    for start, value in results:
        total += value
        peak = max(peak, total)
        drop = max(drop, peak - total)
        month = months.setdefault(datetime.fromtimestamp(start, IST).strftime("%Y-%m"),
                                  {"trades": 0, "wins": 0, "points": 0.0})
        month["trades"] += 1
        month["wins"] += value > 0
        month["points"] = round(month["points"] + value, 2)
    wins = sum(p > 0 for p in points)
    verdict = "No trades were found in the past data."
    if points:
        verdict = (
            f"{len(points)} trades over {len(ordered)} trading days, {wins / len(points):.0%} winners, "
            f"{total:+,.0f} index points in total ({total / len(points):+.1f} a trade). "
            + ("The crossovers made money in this period, before option decay and brokerage."
               if total > 0 else
               "The crossovers LOST money in this period, even before option decay and brokerage."))
    return {"kind": "ema", "days": len(ordered), "trades": len(points), "wins": wins,
            "points": round(total, 2), "drawdown": round(drop, 2), "verdict": verdict,
            "months": [{"month": name, **row} for name, row in months.items()]}


def _day_points(rows: list, settings: dict) -> list[float]:
    day = datetime.fromtimestamp(rows[0]["time"], IST)
    close_at = strategy.at(day, settings["ema_exit_time"])
    signals, found = Signals(day, settings), []
    held = None  # (direction, entry)

    def leave(price: float) -> None:
        sign = 1 if held[0] == "buy" else -1
        found.append(sign * (price - held[1]) - strategy.COST_POINTS)

    for row, after in zip(rows, rows[1:]):
        if held and row["time"] >= close_at:
            leave(row["candle"][1])
            return found
        if held and row["cross"] and row["cross"] != held[0]:
            leave(after["candle"][1])
            held = None
        direction = signals.step(row, held is not None)
        if direction and len(found) < settings["ema_max_trades"]:
            held = (direction, after["candle"][1])
    if held:
        leave(rows[-1]["close"])
    return found
