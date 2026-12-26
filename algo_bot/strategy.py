"""The trading rules as plain functions. Candle: [time, open, high, low, close, ...]."""

from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

MARKET_OPEN = "09:15"
LAST_ENTRY = "15:00"  # rule 6
COST_POINTS = 1.5     # rule 8
STRIKE_STEP = 50
TARGET_RATIO = 3      # rule 5: fixed, in paper and live alike

DEFAULTS = {
    "strategy": "orb",     # orb (opening range breakout) or ema (EMA 9/21 crossover)
    "range_minutes": 30,
    "buffer_percent": 40.0,
    "stop_type": "range",  # range (other side), middle, or points
    "stop_points": 50.0,
    "exit_time": "15:15",
    "lots": 1,
    "expiry": "current",   # current or next week
    "max_loss": 5000,      # rupees on the option; the day's loss limit (one trade a day)
    # EMA 9/21 only. Percentages are of the option price paid; see backtest/strategy.md.
    "ema_start": "10:00",
    "ema_end": "14:30",
    "ema_exit_time": "15:10",
    "ema_max_trades": 3,
    "ema_stop": 30.0,
    "ema_breakeven": 30.0,
    "ema_trail_start": 35.0,
    "ema_trail_gap": 10.0,
}


def clean_ema(values: dict) -> dict:
    """The EMA half of the settings; anything left out gets its default."""
    values = {**DEFAULTS, **values}
    try:
        result = {name: datetime.strptime(values[name], "%H:%M").strftime("%H:%M")
                  for name in ("ema_start", "ema_end", "ema_exit_time")}
        result["ema_max_trades"] = int(values["ema_max_trades"])
        for name in ("ema_stop", "ema_breakeven", "ema_trail_start", "ema_trail_gap"):
            result[name] = float(values[name])
    except (TypeError, ValueError):
        raise ValueError("Fill in every EMA setting with a valid value.") from None
    if not "09:20" <= result["ema_start"] < result["ema_end"] < result["ema_exit_time"] <= "15:25":
        raise ValueError("EMA times must run in order: entries from, entries until, exit "
                         "(09:20 to 15:25).")
    if not 1 <= result["ema_max_trades"] <= 10:
        raise ValueError("EMA trades a day must be 1 to 10.")
    if not 5 <= result["ema_stop"] <= 90:
        raise ValueError("EMA stop-loss must be 5 to 90%.")
    if not 1 <= result["ema_breakeven"] <= result["ema_trail_start"] <= 500:
        raise ValueError("Breakeven must be at least 1% and not above the trailing start.")
    if not 1 <= result["ema_trail_gap"] <= result["ema_trail_start"]:
        raise ValueError("Trailing gap must be at least 1% and not above the trailing start.")
    return result


def clean_settings(values: dict) -> dict:
    """Check settings typed on the dashboard; raises ValueError."""
    try:
        result = {
            "strategy": str(values.get("strategy", DEFAULTS["strategy"])),
            "range_minutes": int(values["range_minutes"]),
            "buffer_percent": float(values["buffer_percent"]),
            "stop_type": str(values["stop_type"]),
            "stop_points": float(values["stop_points"]),
            "exit_time": datetime.strptime(values["exit_time"], "%H:%M").strftime("%H:%M"),
            "lots": int(values["lots"]),
            "expiry": str(values["expiry"]),
            "max_loss": int(values.get("max_loss", DEFAULTS["max_loss"])),
        }
    except (KeyError, TypeError, ValueError):
        raise ValueError("Fill in every setting with a valid value.") from None
    if result["strategy"] not in ("orb", "ema"):
        raise ValueError("Unknown strategy.")
    if not 1 <= result["range_minutes"] <= 240:
        raise ValueError("Opening range must be 1 to 240 minutes.")
    if not 0 <= result["buffer_percent"] <= 200:
        raise ValueError("Buffer must be 0 to 200%.")
    if result["stop_type"] not in ("range", "middle", "points"):
        raise ValueError("Unknown stop-loss type.")
    if not 1 <= result["stop_points"] <= 1000:
        raise ValueError("Stop points must be 1 to 1000.")
    if not "09:16" <= result["exit_time"] <= "15:25":
        raise ValueError("Exit time must be between 09:16 and 15:25.")
    if not 1 <= result["lots"] <= 50:
        raise ValueError("Lots must be 1 to 50.")
    if result["expiry"] not in ("current", "next"):
        raise ValueError("Unknown expiry choice.")
    if not 500 <= result["max_loss"] <= 500000:
        raise ValueError("Daily loss limit must be ₹500 to ₹5,00,000.")
    return {**result, **clean_ema(values)}


def at(now: datetime, clock: str) -> int:
    """Timestamp of an India clock time on the same day as `now`."""
    hour, minute = map(int, clock.split(":"))
    return int(now.astimezone(IST).replace(
        hour=hour, minute=minute, second=0, microsecond=0).timestamp())


def range_end(now: datetime, settings: dict) -> int:
    return at(now, MARKET_OPEN) + settings["range_minutes"] * 60


def opening_range(candles: list, now: datetime, settings: dict) -> dict | None:
    """High, low and trade lines, once every minute of the range has finished."""
    start, end = at(now, MARKET_OPEN), range_end(now, settings)
    inside = [c for c in candles if start <= c[0] < end]
    finished = any(c[0] >= end - 60 and c[0] + 60 <= now.timestamp() for c in candles)
    # A few missing minutes are tolerated, a large gap is not.
    if not finished or len(inside) < 0.9 * settings["range_minutes"]:
        return None
    high, low = max(c[2] for c in inside), min(c[3] for c in inside)
    buffer = (high - low) * settings["buffer_percent"] / 100
    return {"start": start, "end": end, "high": high, "low": low,
            "buy": high + buffer, "sell": low - buffer}


def stop_price(direction: str, entry: float, box: dict, settings: dict) -> float:
    if settings["stop_type"] == "points":
        sign = 1 if direction == "buy" else -1
        return entry - sign * settings["stop_points"]
    if settings["stop_type"] == "middle":
        return (box["high"] + box["low"]) / 2
    return box["low"] if direction == "buy" else box["high"]


def target_price(direction: str, entry: float, stop: float) -> float | None:
    """1:3 target, or None when the stop is on the wrong side or there is no risk."""
    risk = entry - stop if direction == "buy" else stop - entry
    if risk <= 0:
        return None
    reward = TARGET_RATIO * risk
    return entry + reward if direction == "buy" else entry - reward


def find_signal(candles: list, box: dict, now: datetime, settings: dict,
                price: float | None) -> dict | None:
    """The first candle that closed beyond a line, with its planned entry."""
    opens = {c[0]: c[1] for c in candles}
    for candle in candles:
        stamp, close = candle[0], candle[4]
        if stamp < box["end"] or stamp + 60 > now.timestamp():
            continue
        if close > box["buy"]:
            direction = "buy"
        elif close < box["sell"]:
            direction = "sell"
        else:
            continue
        # Entry is the open of the next candle.
        entry = opens.get(stamp + 60, price)
        if entry is None:
            return None
        stop = stop_price(direction, entry, box, settings)
        target = target_price(direction, entry, stop)
        if target is None:
            continue
        return {"direction": direction, "time": stamp + 60, "entry": entry,
                "stop": stop, "target": target}
    return None


def last_entry_time(now: datetime, settings: dict) -> int:
    return min(at(now, LAST_ENTRY), at(now, settings["exit_time"]))


def index_exit(trade: dict, candles: list, price: float | None, now: datetime,
               settings: dict) -> tuple[str, float] | None:
    """Why and at what index level to exit, or None to stay in."""
    bullish = trade["direction"] == "buy"
    stop, target = trade["stop"], trade["target"]
    close_at = at(now, settings["exit_time"])
    # Finished and forming candles catch touches between two price checks.
    # If one candle touched both levels, the stop is assumed to have come first.
    for c in candles:
        if not trade["time"] <= c[0] < close_at:
            continue
        if (c[3] <= stop) if bullish else (c[2] >= stop):
            return "stop-loss", stop
        if (c[2] >= target) if bullish else (c[3] <= target):
            return "target", target
    if price is not None and now.timestamp() < close_at:
        if (price <= stop) if bullish else (price >= stop):
            return "stop-loss", price
        if (price >= target) if bullish else (price <= target):
            return "target", price
    if now.timestamp() >= close_at:
        return "exit time", price if price is not None else trade["entry"]
    return None


def atm_strike(price: float) -> int:
    return int(price / STRIKE_STEP + 0.5) * STRIKE_STEP
