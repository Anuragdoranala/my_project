"""NIFTY 5-minute EMA 9/21 crossover, long CALL / long PUT, weekly ATM options.

Implements backtest/strategy.md exactly. Market data comes from the FYERS API v3
history endpoint, the same one the dashboard uses. Every fetched response is
saved under backtest/data/raw so a run that stops can resume. Run from the
project folder:

    .venv\\Scripts\\python.exe backtest\\backtest.py

Needs FYERS_APP_ID in .env and a valid FYERS access token: either
FYERS_ACCESS_TOKEN in .env, or a token saved today by `python fyers_login.py`.
The token is never printed or written into the backtest folder.
"""
from __future__ import annotations

import csv
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
RAW_DIR = HERE / "data" / "raw"
REPORT_DIR = HERE / "reports"

SPOT_SYMBOL = "NSE:NIFTY50-INDEX"  # same symbol the dashboard and algo_bot use
TOKEN_ERRORS = {-8, -15, -16, -17}  # FYERS codes meaning the access token no longer works
HISTORY_GAP = 60 / 38  # seconds between history calls; the plan allows 50 a minute
SPOT_CHUNK_DAYS = 99  # FYERS intraday history: at most 100 days per request
OPTION_CHUNK_DAYS = 7  # one weekly contract is requested over its own week

IST_OFFSET = 19800
EPOCH = date(1970, 1, 1)
FETCH_START = date(2026, 1, 1)  # Jan-Feb is EMA warm-up only
WINDOW_START = date(2026, 3, 1)
WINDOW_END = date(2026, 8, 31)

LOT = 65
CAPITAL = 100_000.0
MAX_LOSS_PER_TRADE = 10_000.0
MAX_LOTS = 10
SLIPPAGE = 0.005
DAILY_MAX_ENTRIES = 3
INITIAL_STOP_MULT = 0.70
BREAKEVEN_MULT = 1.30
TRAIL_START_MULT = 1.35
TRAIL_GAP_MULT = 0.10

SESSION_START = 9 * 3600 + 15 * 60  # bar start, IST seconds of day
SESSION_END = 15 * 3600 + 29 * 60  # last bar start kept
ENTRY_START = 10 * 3600  # confirming close, inclusive
ENTRY_END = 14 * 3600 + 30 * 60  # confirming close, inclusive
SQUAREOFF = 15 * 3600 + 10 * 60
CANDLE_SECONDS = 300
BAR_SECONDS = 60

REASONS = ["initial-stop", "breakeven-stop", "trailing-stop", "reverse-crossover", "square-off-3:10"]
NOISE_KEYS = [
    "raw_crossovers",
    "cancelled_before_confirm",
    "expired_unconfirmed_2pm",
    "confirmed_inside_window",
    "confirmed_outside_window",
    "crossover_after_cutoff",
    "ignored_in_position",
    "skipped_daily_cap",
    "skipped_sizing",
    "skipped_no_option_bar",
]


# ---------------------------------------------------------------- time helpers
def sod(ts):
    """Seconds since IST midnight. Works on ints, numpy arrays and Series."""
    return (ts + IST_OFFSET) % 86400


def day_no(ts):
    return (ts + IST_OFFSET) // 86400


def day_epoch(d_no, seconds_of_day):
    """UTC epoch for an IST wall-clock time on day number d_no."""
    return int(d_no) * 86400 + seconds_of_day - IST_OFFSET


def date_to_day(d):
    return (d - EPOCH).days


def expiry_day_no(d_no):
    """Day number of the weekly (Tuesday) expiry that a trading day belongs to.

    1970-01-01 was a Thursday; with Monday = 0 that is weekday 3.
    """
    weekday = (int(d_no) + 3) % 7
    return int(d_no) + (1 - weekday) % 7


def to_ist_str(ts):
    return (datetime(1970, 1, 1) + timedelta(seconds=int(ts) + IST_OFFSET)).strftime("%Y-%m-%d %H:%M")


def date_chunks(start, end, days):
    d = start
    while d <= end:
        e = min(d + timedelta(days=days - 1), end)
        yield d, e
        d = e + timedelta(days=1)


def atm_strike(spot):
    """Nearest 50; exactly 0.5 rounds up."""
    return int(math.floor(spot / 50.0 + 0.5) * 50)


def contract_strike(symbol: str) -> int:
    """Strike from an expired-contract symbol.

    Weekly NSE:NIFTY2680418500CE and monthly NSE:NIFTY26AUG18000CE both have a
    5-character expiry part after "NSE:NIFTY", so the strike starts at index 14.
    """
    return int(symbol[14:-2])


def contract_side(symbol: str) -> str:
    return "CALL" if symbol.endswith("CE") else "PUT"


# ---------------------------------------------------------------- data cleaning
def clean_bars(df):
    """Drop frozen or padded feed bars: O=H=L=C, equal to the previous close, same volume."""
    prev_close = df["close"].shift(1)
    prev_vol = df["volume"].shift(1)
    frozen = (
        (df["open"] == df["high"])
        & (df["high"] == df["low"])
        & (df["low"] == df["close"])
        & (df["close"] == prev_close)
        & (df["volume"] == prev_vol)
    )
    return df.loc[~frozen], int(frozen.sum())


def candles_frame(payload):
    rows = payload.get("candles") or []
    return pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])


# ---------------------------------------------------------------- FYERS access
class TokenRejected(RuntimeError):
    pass


class DailyExpiredDataLimit(RuntimeError):
    """FYERS's daily expired intraday F&O request allowance was exhausted."""


def load_credentials():
    from dotenv import load_dotenv

    load_dotenv(PROJECT / ".env")
    app_id = os.getenv("FYERS_APP_ID", "").strip()
    if not app_id:
        sys.exit("Add FYERS_APP_ID to the project .env, then run again.")
    token = os.getenv("FYERS_ACCESS_TOKEN", "").strip()
    if not token:
        sys.path.insert(0, str(PROJECT))
        from fyers_login import load_session

        token = load_session(app_id) or ""
    if not token:
        sys.exit("No FYERS access token. Run `python fyers_login.py` to log in today, "
                 "or set FYERS_ACCESS_TOKEN in .env, then run again.")
    return app_id, token


def make_client(app_id, token):
    from fyers_apiv3 import fyersModel

    log_dir = Path(tempfile.gettempdir()) / "backtest_fyers_logs"
    log_dir.mkdir(exist_ok=True)
    return fyersModel.FyersModel(client_id=app_id, token=token, is_async=False, log_path=str(log_dir))


_last_call = [0.0]


def count_empty_contracts():
    """Saved contracts that FYERS returned no candles for (counted from disk, so resumes agree)."""
    count = 0
    for path in (RAW_DIR / "contracts").glob("*.json"):
        if not json.loads(path.read_text(encoding="utf-8")).get("candles"):
            count += 1
    return count


def fyers_history(client, symbol, resolution, first, last):
    """One history request, paced under the request limit. Returns the FYERS reply."""
    data = {
        "symbol": symbol,
        "resolution": resolution,
        "date_format": "1",
        "range_from": first.isoformat(),
        "range_to": last.isoformat(),
        "cont_flag": "1",
    }
    for attempt in range(4):
        wait = _last_call[0] + HISTORY_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.monotonic()
        try:
            reply = client.history(data=data)
        except Exception:  # the SDK can raise on network trouble; retry
            reply = None
        if isinstance(reply, dict):
            if reply.get("s") in ("ok", "no_data"):
                return reply
            if reply.get("code") in TOKEN_ERRORS:
                raise TokenRejected("FYERS refused the access token. Log in again with "
                                    "`python fyers_login.py`, or refresh FYERS_ACCESS_TOKEN, then re-run; "
                                    "saved responses are reused.")
            message = str(reply.get("message", ""))
            if "requests" in message:  # request limit reached: wait a minute
                time.sleep(60)
                continue
            if "Invalid input" in message or "symbol" in message.lower():
                # Expired contract with no candles under this symbol.
                return {"s": "no_data", "candles": [], "message": message}
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"FYERS history failed after retries for {symbol} ({first} to {last})")


def cached_fetch(path: Path, fetch):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    payload = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)
    return payload


def fetch_spot(client):
    frames = []
    for s, e in date_chunks(FETCH_START, WINDOW_END, SPOT_CHUNK_DAYS):
        path = RAW_DIR / "spot" / f"{s}_{e}.json"
        payload = cached_fetch(path, lambda s=s, e=e: fyers_history(client, SPOT_SYMBOL, "5", s, e))
        df = candles_frame(payload)
        frames.append(df)
        print(f"    spot {s} to {e}: {len(df)} candles")
    return pd.concat(frames, ignore_index=True)


UNDERLYING = "NSE:NIFTY50-INDEX"
UNLISTED = []  # option contracts FYERS lists for an expiry but has no candles for


def expired_call(fn, data, path: Path):
    """One Expired F&O Data request, paced and cached. ok and no_data replies are saved;
    any other error stops the run so that quota problems are never mistaken for missing data."""
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    for attempt in range(4):
        wait = _last_call[0] + HISTORY_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.monotonic()
        try:
            reply = fn(data=data)
        except Exception:
            reply = None
        if isinstance(reply, dict):
            if reply.get("s") in ("ok", "no_data"):
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(reply), encoding="utf-8")
                tmp.replace(path)
                return reply
            if reply.get("code") in TOKEN_ERRORS:
                raise TokenRejected("FYERS refused the access token. Log in again with "
                                    "`python fyers_login.py`, or refresh FYERS_ACCESS_TOKEN, then re-run.")
            message = str(reply.get("message", ""))
            detail = reply.get("data")
            if isinstance(detail, dict):
                detail = "; ".join(str(v) for v in detail.values())
            quota_text = f"{message} {detail or ''}".lower()
            if "requests/day" in quota_text and "expired f&o intraday data" in quota_text:
                raise DailyExpiredDataLimit(
                    "FYERS's daily expired F&O request limit was reached. Successfully "
                    "downloaded data is saved; rerun after the quota resets to continue, "
                    "or use a FYERS plan with a higher limit."
                )
            if "requests" in message:  # request limit reached: wait a minute
                time.sleep(60)
                continue
            raise RuntimeError(
                f"FYERS expired-data call failed: {message or reply.get('code')}"
                + (f" ({detail})" if detail else "")
            )
        time.sleep(3 * (attempt + 1))
    raise RuntimeError("FYERS expired-data call failed after retries")


def fetch_expiries(client):
    """Weekly and monthly option expiry dates FYERS lists for NIFTY."""
    reply = expired_call(client.expiry_dates, {
        "symbol": UNDERLYING, "range_from": "2026-02-15", "range_to": "2026-09-30", "date_format": "1",
    }, RAW_DIR / "expiries.json")
    return sorted(date.fromisoformat(d) for d in reply["data"]["expiry_dates"]["options"])


def make_expiry_lookup(expiries):
    """Trading day number -> day number of the next listed expiry (None if there is none)."""
    nums = np.array(sorted(date_to_day(e) for e in expiries), dtype=np.int64)

    def lookup(d_no):
        k = int(np.searchsorted(nums, int(d_no), side="left"))
        return int(nums[k]) if k < len(nums) else None

    return lookup


def fetch_contract_symbols(client, expiry_nums):
    """{(side, strike, expiry day): FYERS symbol} from FYERS's own contract list for each expiry."""
    symbols = {}
    for e in sorted(expiry_nums):
        iso = (EPOCH + timedelta(days=int(e))).isoformat()
        reply = expired_call(client.history_underlying_symbols, {
            "symbol": UNDERLYING, "expiry_date": iso,
        }, RAW_DIR / "contract_lists" / f"{iso}.json")
        for symbol in reply["data"]["contracts"]["options"]:
            symbols[(contract_side(symbol), contract_strike(symbol), int(e))] = symbol
    return symbols


def fetch_contract(client, symbol, side, strike, expiry_no):
    """1-minute candles for one listed contract, over the days it covers inside the window."""
    expiry = EPOCH + timedelta(days=int(expiry_no))
    first = max(expiry - timedelta(days=OPTION_CHUNK_DAYS - 1), WINDOW_START)
    last = min(expiry, WINDOW_END)
    path = RAW_DIR / "contracts" / f"{symbol.replace(':', '_')}_{expiry}.json"
    payload = expired_call(client.fno_historical_data, {
        "symbol": symbol, "resolution": "1", "date_format": "1",
        "range_from": first.isoformat(), "range_to": last.isoformat(), "include_oi": 0,
    }, path)
    df = candles_frame(payload)
    df["side"], df["strike"], df["expiry"] = side, int(strike), int(expiry_no)
    return df


def sanity_check(client, spot_raw, expiries):
    """Phase 2: one real monthly expiry (25 Aug 2026), checked before the full pull."""
    expiry = date(2026, 8, 25)
    if expiry not in expiries:
        sys.exit("Sanity check FAILED: 25 Aug 2026 is not in FYERS's expiry list.")
    spot = spot_raw.assign(ist=pd.to_datetime(spot_raw["timestamp"].astype("int64") + IST_OFFSET, unit="s"))
    on_day = spot[spot["ist"].dt.date == expiry].sort_values("timestamp")
    if on_day.empty:
        sys.exit("Sanity check FAILED: no spot candles for 25 Aug 2026.")
    strike = atm_strike(float(on_day.iloc[0]["close"]))
    symbols = fetch_contract_symbols(client, {date_to_day(expiry)})
    problems = []
    for side in ("CALL", "PUT"):
        symbol = symbols.get((side, strike, date_to_day(expiry)))
        if symbol is None:
            problems.append(f"{side} {strike}: not in FYERS's contract list for 25 Aug")
            continue
        df = fetch_contract(client, symbol, side, strike, date_to_day(expiry))
        if df.empty:
            problems.append(f"{symbol}: no candles")
            continue
        df["ist"] = pd.to_datetime(df["timestamp"].astype("int64") + IST_OFFSET, unit="s")
        print(f"    {symbol}: {len(df)} one-minute candles")
        for k in np.linspace(0, len(df) - 1, 5).astype(int):
            r = df.iloc[k]
            print(f"      {r.ist:%d-%b %H:%M} IST  premium close={float(r.close):.2f}")
        day = df[df["ist"].dt.date == expiry]
        if day.empty:
            problems.append(f"{symbol}: no candles on 25 Aug")
            continue
        mins = day["ist"].dt.hour * 60 + day["ist"].dt.minute
        morning = float(day.loc[mins.between(9 * 60 + 15, 10 * 60 + 15), "close"].mean())
        afternoon = float(day.loc[mins.between(14 * 60 + 15, 15 * 60 + 15), "close"].mean())
        print(f"      25-Aug average premium 09:15-10:15: {morning:.2f}   14:15-15:15: {afternoon:.2f}")
        if float(df["close"].min()) <= 0:
            problems.append(f"{symbol}: non-positive premiums")
        if not afternoon < morning:
            problems.append(f"{symbol}: premium did not decay into the 25 Aug expiry")
    if problems:
        sys.exit("Sanity check FAILED, full pull not started:\n  - " + "\n  - ".join(problems))
    print("    Sanity check passed.")


def needed_contracts(sig, expiry_of):
    """(side, strike, expiry day) for every ATM strike at an in-window entry close."""
    day = sig["day"]
    c = sig["ts"] + CANDLE_SECONDS
    in_win = (day >= date_to_day(WINDOW_START)) & (day <= date_to_day(WINDOW_END))
    t = sod(c)
    ok = in_win & (t >= ENTRY_START) & (t <= ENTRY_END)
    needed = set()
    for close, d in zip(sig["close"][ok], day[ok]):
        strike, exp = atm_strike(float(close)), expiry_of(int(d))
        if exp is None:
            continue
        needed.add(("CALL", strike, exp))
        needed.add(("PUT", strike, exp))
    return needed


def fetch_contracts(client, needed):
    symbols = fetch_contract_symbols(client, {exp for _, _, exp in needed})
    frames, unlisted = [], 0
    ordered = sorted(needed, key=lambda x: (x[2], x[0], x[1]))
    for n, key in enumerate(ordered, 1):
        symbol = symbols.get(key)
        if symbol is None:
            unlisted += 1
            UNLISTED.append(key)
        else:
            side, strike, exp = key
            frames.append(fetch_contract(client, symbol, side, strike, exp))
        if n % 50 == 0 or n == len(ordered):
            print(f"    {n}/{len(ordered)} contracts")
    print(f"    contracts not in FYERS's list (skipped): {unlisted}")
    return pd.concat(frames, ignore_index=True)



# ---------------------------------------------------------------- signals and panel
def prepare_signals(spot_raw):
    """Clean 5-minute spot, compute continuous EMAs and 9/21 crossovers."""
    df = spot_raw.copy()
    for col in ["timestamp", "open", "high", "low", "close"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "volume" not in df:
        df["volume"] = 0.0
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
    df["timestamp"] = df["timestamp"].astype("int64")
    df = df.drop_duplicates("timestamp").sort_values("timestamp")
    s = sod(df["timestamp"])
    df = df[(s >= SESSION_START) & (s <= SESSION_END)]
    df, frozen = clean_bars(df)

    close = df["close"].astype(float).reset_index(drop=True)
    e9 = close.ewm(span=9, adjust=False).mean()
    e21 = close.ewm(span=21, adjust=False).mean()
    e50 = close.ewm(span=50, adjust=False).mean()
    diff = (e9 - e21).to_numpy()

    # Crossover = sign of (EMA9 - EMA21) flips between the last non-zero sign and this one.
    # A tie (diff == 0) keeps the previous sign, so it is not a crossover on its own.
    sign = pd.Series(np.sign(diff)).replace(0, np.nan).ffill()
    prev_sign = sign.shift(1).to_numpy()
    cu = (diff > 0) & (prev_sign < 0)
    cd = (diff < 0) & (prev_sign > 0)

    ts = df["timestamp"].to_numpy(np.int64)
    return {
        "ts": ts,
        "close": close.to_numpy(float),
        "e50": e50.to_numpy(float),
        "cu": np.nan_to_num(cu, nan=0).astype(bool),
        "cd": np.nan_to_num(cd, nan=0).astype(bool),
        "day": day_no(ts),
        "frozen_dropped": frozen,
    }


@dataclass
class OptionSeries:
    ts: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741  (bar low, named as in the spec)
    c: np.ndarray


def build_panel(raw):
    """{(side, strike, expiry day): 1-minute series}. Frozen bars dropped."""
    df = raw.copy()
    for col in ["timestamp", "open", "high", "low", "close", "strike", "expiry"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    if "volume" not in df:
        df["volume"] = 0.0
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    df = df.dropna(subset=["timestamp", "open", "high", "low", "close", "strike", "expiry"])
    df["timestamp"] = df["timestamp"].astype("int64")
    df["strike"] = df["strike"].round().astype("int64")
    df["expiry"] = df["expiry"].astype("int64")
    s = sod(df["timestamp"])
    df = df[(s >= SESSION_START) & (s <= SESSION_END)]
    df = df.drop_duplicates(["side", "strike", "expiry", "timestamp"], keep="first")
    df = df.sort_values(["side", "strike", "expiry", "timestamp"])

    panel, frozen_total = {}, 0
    for (side, strike, exp), g in df.groupby(["side", "strike", "expiry"], sort=False):
        g, frozen = clean_bars(g.sort_values("timestamp"))
        frozen_total += frozen
        if g.empty:
            continue
        panel[(side, int(strike), int(exp))] = OptionSeries(
            ts=g["timestamp"].to_numpy(np.int64),
            o=g["open"].to_numpy(float),
            h=g["high"].to_numpy(float),
            l=g["low"].to_numpy(float),
            c=g["close"].to_numpy(float),
        )
    return panel, frozen_total


# ---------------------------------------------------------------- costs
def charges(buy_value, sell_value):
    brokerage = 40.0  # Rs 20 per order, two orders per round trip
    stt = 0.001 * sell_value
    exch = 0.00003503 * (buy_value + sell_value)
    sebi = 0.000001 * (buy_value + sell_value)
    stamp = 0.00003 * buy_value
    gst = 0.18 * (brokerage + exch + sebi)
    total = brokerage + stt + exch + sebi + stamp + gst
    return {"total": total, "brokerage": brokerage, "stt": stt, "exchange": exch,
            "sebi": sebi, "stamp": stamp, "gst": gst}


# ---------------------------------------------------------------- engine
@dataclass
class Position:
    side: str
    strike: int
    series: OptionSeries
    entry_ts: int
    lots: int
    quoted: float  # quoted entry open, before slippage
    fill: float  # entry fill, quoted x 1.005
    hwm: float  # high-water mark of bar highs, starts at the entry fill
    last_ts: int  # last 1-minute bar processed

    def stop_level(self):
        e = self.fill
        if self.hwm >= TRAIL_START_MULT * e:
            return self.hwm - TRAIL_GAP_MULT * e, "trailing-stop"
        if self.hwm >= BREAKEVEN_MULT * e:
            return e, "breakeven-stop"
        return INITIAL_STOP_MULT * e, "initial-stop"

    def trailing_active(self):
        return self.hwm >= TRAIL_START_MULT * self.fill


def correct_side(side, close, e50):
    return close > e50 if side == "CALL" else close < e50


class Backtester:
    def __init__(self, panel, expiry_of=expiry_day_no):
        self.panel = panel
        self.expiry_of = expiry_of  # trading day number -> its expiry day number (None if unknown)
        self.noise = {k: 0 for k in NOISE_KEYS}
        self.trades = []
        self.missing_hold_bars = 0
        self.pending = None
        self.pos = None
        self.entries_today = 0
        self.sig = None

    def run(self, sig):
        self.sig = sig
        day = sig["day"]
        in_win = (day >= date_to_day(WINDOW_START)) & (day <= date_to_day(WINDOW_END))
        self.noise["raw_crossovers"] = int(((sig["cu"] | sig["cd"]) & in_win).sum())
        for d in np.unique(day[in_win]):
            idx = np.nonzero(day == d)[0]
            self.pending, self.pos, self.entries_today = None, None, 0
            for i in idx:
                self._candle(int(i))
            self._end_of_day(int(d))
        return self

    # one 5-minute close
    def _candle(self, i):
        s = self.sig
        c = int(s["ts"][i]) + CANDLE_SECONDS
        cu, cd = bool(s["cu"][i]), bool(s["cd"][i])
        close, e50 = float(s["close"][i]), float(s["e50"][i])
        if self.pos is not None:
            self._advance(c, cu, cd)
        if self.pos is None:
            self._flat(c, close, e50, cu, cd)

    def _advance(self, c, cu, cd):
        pos = self.pos
        sq = day_epoch(day_no(c), SQUAREOFF)
        opp = cd if pos.side == "CALL" else cu
        until, rev_ts = min(c, sq), None
        if opp and c < sq:
            arr = pos.series.ts
            k = int(np.searchsorted(arr, c, side="left"))
            if k < len(arr) and arr[k] <= c + CANDLE_SECONDS and arr[k] < sq:
                rev_ts = int(arr[k])
                until = rev_ts
        exit_ = self._monitor(pos, until, rev_ts)
        if exit_ is None and c >= sq:
            exit_ = self._square_off(pos, sq)
        if exit_ is not None:
            self._close(*exit_)
        elif opp:
            self.noise["ignored_in_position"] += 1

    def _monitor(self, pos, until, rev_ts):
        """Walk 1-minute bars after pos.last_ts up to `until`. Returns (time, ref price, reason) or None."""
        s = pos.series
        start = int(np.searchsorted(s.ts, pos.last_ts, side="right"))
        end = int(np.searchsorted(s.ts, until, side="right"))
        prev = pos.last_ts
        for k in range(start, end):
            t = int(s.ts[k])
            self.missing_hold_bars += max(0, (t - prev) // BAR_SECONDS - 1)
            prev = t
            o, h, lo = float(s.o[k]), float(s.h[k]), float(s.l[k])
            stop, reason = pos.stop_level()
            if lo <= stop:
                pos.last_ts = t
                return t, (o if o <= stop else stop), reason
            if rev_ts is not None and t == rev_ts and not pos.trailing_active():
                pos.last_ts = t
                return t, o, "reverse-crossover"
            pos.hwm = max(pos.hwm, h)
            pos.last_ts = t
        return None

    def _square_off(self, pos, sq):
        arr = pos.series.ts
        j = int(np.searchsorted(arr, sq, side="right")) - 1
        j = max(j, int(np.searchsorted(arr, pos.entry_ts, side="left")))
        return int(arr[j]), float(pos.series.o[j]), "square-off-3:10"

    def _flat(self, c, close, e50, cu, cd):
        t = (c + IST_OFFSET) % 86400
        after = t > ENTRY_END
        if self.pending is not None:
            p = self.pending
            opp = cd if p == "CALL" else cu
            if after:
                self.noise["expired_unconfirmed_2pm"] += 1
                self.pending = None
            elif opp:
                self.noise["cancelled_before_confirm"] += 1
                self.pending = None
            elif correct_side(p, close, e50):
                self.pending = None
                self._confirm(p, c, close)
                return
            else:
                return  # still waiting for the right side of EMA 50
        if cu or cd:
            side = "CALL" if cu else "PUT"
            if after:
                self.noise["crossover_after_cutoff"] += 1
            elif correct_side(side, close, e50):
                self._confirm(side, c, close)
            else:
                self.pending = side

    def _confirm(self, side, c, spot):
        if not (ENTRY_START <= (c + IST_OFFSET) % 86400 <= ENTRY_END):
            self.noise["confirmed_outside_window"] += 1
            return
        self.noise["confirmed_inside_window"] += 1
        self._enter(side, c, spot)

    def _enter(self, side, c, spot):
        if self.entries_today >= DAILY_MAX_ENTRIES:
            self.noise["skipped_daily_cap"] += 1
            return
        strike = atm_strike(spot)
        exp = self.expiry_of(int(day_no(c)))
        series = self.panel.get((side, strike, exp)) if exp is not None else None
        j = None
        if series is not None and len(series.ts):
            k = int(np.searchsorted(series.ts, c, side="left"))
            if k < len(series.ts) and series.ts[k] <= c + CANDLE_SECONDS:
                j = k
        if j is None or not series.o[j] > 0:
            self.noise["skipped_no_option_bar"] += 1
            return
        quoted = float(series.o[j])
        lots = min(MAX_LOTS, math.floor(MAX_LOSS_PER_TRADE / (0.30 * quoted * LOT)))
        if lots < 1:
            self.noise["skipped_sizing"] += 1
            return
        entry_ts = int(series.ts[j])
        fill = quoted * (1 + SLIPPAGE)
        self.entries_today += 1
        self.pos = Position(side, strike, series, entry_ts, lots, quoted, fill, fill, entry_ts - BAR_SECONDS)

    def _close(self, t, ref, reason):
        pos = self.pos
        exit_fill = ref * (1 - SLIPPAGE)
        qty = pos.lots * LOT
        buy_value, sell_value = pos.fill * qty, exit_fill * qty
        ch = charges(buy_value, sell_value)
        gross = (ref - pos.quoted) * qty
        slip = (pos.fill - pos.quoted) * qty + (ref - exit_fill) * qty
        net = (exit_fill - pos.fill) * qty - ch["total"]
        self.trades.append({
            "entry_time": to_ist_str(pos.entry_ts),
            "exit_time": to_ist_str(t),
            "exit_ts": t,
            "exit_month": to_ist_str(t)[:7],
            "direction": pos.side,
            "strike": pos.strike,
            "lots": pos.lots,
            "quoted_entry_premium": pos.quoted,
            "entry_premium": pos.fill,
            "reference_exit_premium": ref,
            "exit_premium": exit_fill,
            "points": exit_fill - pos.fill,
            "gross_pnl": gross,
            "slippage": slip,
            "charges": ch["total"],
            "net_pnl": net,
            "exit_reason": reason,
            "peak_favourable_pct": (pos.hwm / pos.fill - 1) * 100,
        })
        self.pos = None

    def _end_of_day(self, d):
        if self.pending is not None:
            self.noise["expired_unconfirmed_2pm"] += 1
            self.pending = None
        if self.pos is not None:
            sq = day_epoch(d, SQUAREOFF)
            exit_ = self._monitor(self.pos, sq, None) or self._square_off(self.pos, sq)
            self._close(*exit_)


# ---------------------------------------------------------------- metrics and reports
def compute_metrics(trades):
    net = trades["net_pnl"].to_numpy(float) if len(trades) else np.array([])
    n = len(net)
    wins, losses = net[net > 0], net[net < 0]
    equity = np.cumsum(net)
    peak = np.maximum.accumulate(np.concatenate([[0.0], equity]))[1:] if n else np.array([])
    dd_rs = peak - equity if n else np.array([])
    streak = cur = 0
    for x in net:
        cur = cur + 1 if x < 0 else 0
        streak = max(streak, cur)
    total_net = float(net.sum()) if n else 0.0
    return {
        "trades": n,
        "win_rate": float((net > 0).mean() * 100) if n else 0.0,
        "gross": float(trades["gross_pnl"].sum()) if n else 0.0,
        "slippage": float(trades["slippage"].sum()) if n else 0.0,
        "charges": float(trades["charges"].sum()) if n else 0.0,
        "net": total_net,
        "return_pct": total_net / CAPITAL * 100,
        "profit_factor": float(wins.sum() / abs(losses.sum())) if len(losses) else float("inf"),
        "expectancy": float(net.mean()) if n else 0.0,
        "avg_win": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss": float(losses.mean()) if len(losses) else 0.0,
        "max_dd_rs": float(dd_rs.max()) if n else 0.0,
        "max_dd_pct": float(dd_rs.max() / CAPITAL * 100) if n else 0.0,
        "worst_streak": streak,
        "largest_win": float(net.max()) if n else 0.0,
        "largest_loss": float(net.min()) if n else 0.0,
    }


def exit_breakdown(trades):
    rows = []
    for r in REASONS:
        g = trades[trades["exit_reason"] == r]
        rows.append({
            "reason": r,
            "count": len(g),
            "avg_net": float(g["net_pnl"].mean()) if len(g) else 0.0,
            "total_net": float(g["net_pnl"].sum()) if len(g) else 0.0,
        })
    return pd.DataFrame(rows)


def monthly_breakdown(trades):
    months = [f"2026-{m:02d}" for m in range(3, 9)]
    rows = []
    for mo in months:
        g = trades[trades["exit_month"] == mo] if len(trades) else trades
        rows.append({
            "month": mo,
            "trades": len(g),
            "win_rate": float((g["net_pnl"] > 0).mean() * 100) if len(g) else 0.0,
            "net_pnl": float(g["net_pnl"].sum()) if len(g) else 0.0,
        })
    return pd.DataFrame(rows)


def rs(x):
    return f"Rs {x:,.2f}"


def build_report_lines(m, ex, mo, noise, frozen_spot, frozen_opt, missing_bars, no_data_contracts):
    lines = []
    add = lines.append
    add("HEADLINE")
    add(f"  Trades                  {m['trades']}")
    add(f"  Win rate                {m['win_rate']:.1f}%")
    add(f"  Gross P&L (pre-costs)   {rs(m['gross'])}")
    add(f"  Total slippage cost     {rs(m['slippage'])}")
    add(f"  Total statutory charges {rs(m['charges'])}")
    add(f"  NET P&L                 {rs(m['net'])}")
    add(f"  Return on Rs 1L         {m['return_pct']:+.2f}%")
    add(f"  Profit factor           {m['profit_factor']:.2f}")
    add(f"  Expectancy per trade    {rs(m['expectancy'])}")
    add(f"  Average win             {rs(m['avg_win'])}")
    add(f"  Average loss            {rs(m['avg_loss'])}")
    add(f"  Max drawdown            {rs(m['max_dd_rs'])} ({m['max_dd_pct']:.2f}% of Rs 1L)")
    add(f"  Worst losing streak     {m['worst_streak']} trades")
    add(f"  Largest win             {rs(m['largest_win'])}")
    add(f"  Largest loss            {rs(m['largest_loss'])}")
    add("")
    add("EXIT REASONS")
    add(f"  {'reason':<18}{'count':>7}{'avg net':>16}{'total net':>18}")
    for _, r in ex.iterrows():
        add(f"  {r['reason']:<18}{int(r['count']):>7}{rs(r['avg_net']):>16}{rs(r['total_net']):>18}")
    add("")
    add("SIGNAL NOISE")
    add(f"  Raw 9/21 crossovers (window)          {noise['raw_crossovers']}")
    add(f"  Cancelled before confirmation         {noise['cancelled_before_confirm']}")
    add(f"  Expired unconfirmed by 2:30 PM        {noise['expired_unconfirmed_2pm']}")
    add(f"  Confirmed inside entry window         {noise['confirmed_inside_window']}")
    add(f"  Confirmed outside entry window        {noise['confirmed_outside_window']}")
    add(f"  Crossover after 2:30 PM (not pending) {noise['crossover_after_cutoff']}")
    add(f"  Ignored while in a position           {noise['ignored_in_position']}")
    add(f"  Skipped: 3-per-day cap                {noise['skipped_daily_cap']}")
    add(f"  Skipped: sizing (lots < 1)            {noise['skipped_sizing']}")
    add(f"  Skipped: no option bar                {noise['skipped_no_option_bar']}")
    add("")
    add("MONTHLY (by exit month)")
    add(f"  {'month':<9}{'trades':>7}{'win rate':>11}{'net P&L':>18}")
    for _, r in mo.iterrows():
        add(f"  {r['month']:<9}{int(r['trades']):>7}{r['win_rate']:>10.1f}%{rs(r['net_pnl']):>18}")
    add("")
    add("DATA NOTES")
    add(f"  Frozen spot bars dropped: {frozen_spot}")
    add(f"  Frozen option bars dropped: {frozen_opt}")
    add(f"  Option contracts with no FYERS candles: {no_data_contracts}")
    add(f"  Minute bars missing while a trade was held: {missing_bars}")
    return lines


def write_outputs(trades, m, ex, mo, lines):
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    cols = ["entry_time", "exit_time", "direction", "strike", "entry_premium", "exit_premium",
            "lots", "points", "net_pnl", "exit_reason", "peak_favourable_pct",
            "quoted_entry_premium", "reference_exit_premium", "gross_pnl", "slippage", "charges"]
    trades.sort_values("exit_ts")[cols].to_csv(
        REPORT_DIR / "trade_log.csv", index=False, quoting=csv.QUOTE_MINIMAL, float_format="%.4f"
    )


def write_results_json(trades, m, ex, mo, noise, frozen_spot, frozen_opt, missing_bars, no_data_contracts):
    """results.json for the web app: everything the results page shows."""
    def clean(value):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, (np.integer,)):
            return int(value)
        if isinstance(value, (np.floating,)):
            return None if not np.isfinite(value) else float(value)
        return value

    def records(df):
        return [{k: clean(v) for k, v in row.items()} for row in df.to_dict("records")]

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    trade_rows = records(trades.sort_values("exit_ts").drop(columns=["entry_ts", "exit_ts"], errors="ignore")) \
        if len(trades) else []
    payload = {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "window": f"{WINDOW_START} to {WINDOW_END}",
        "metrics": {k: clean(v) for k, v in m.items()},
        "exit_reasons": records(ex),
        "monthly": records(mo),
        "noise": noise,
        "data_notes": {
            "frozen_spot_bars_dropped": frozen_spot,
            "frozen_option_bars_dropped": frozen_opt,
            "contracts_without_candles": no_data_contracts,
            "minute_bars_missing_while_held": missing_bars,
        },
        "trades": trade_rows,
    }
    tmp = REPORT_DIR / "results.json.tmp"
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    tmp.replace(REPORT_DIR / "results.json")


def make_charts(trades, m, mo):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    if trades.empty:
        print("    No trades, so no charts were drawn.")
        return
    t = trades.sort_values("exit_ts")
    x = pd.to_datetime(t["exit_time"])
    eq_pct = t["net_pnl"].cumsum().to_numpy() / CAPITAL * 100
    peak_pct = np.maximum.accumulate(np.concatenate([[0.0], eq_pct]))[1:]
    dd_pct = eq_pct - peak_pct

    fig, ax = plt.subplots(figsize=(11, 5))
    ax.step(x, eq_pct, where="post", color="#1f77b4")
    ax.axhline(0, color="grey", lw=0.8)
    ax.set_title("Cumulative net equity (% of Rs 1,00,000)")
    ax.set_ylabel("% return")
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(REPORT_DIR / "net_equity.png", dpi=120)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(11, 4))
    ax.fill_between(x, dd_pct, 0, step="post", color="#d62728", alpha=0.6)
    ax.set_title("Drawdown from peak (% of Rs 1,00,000)")
    ax.set_ylabel("% drawdown")
    fig.autofmt_xdate()
    fig.tight_layout()
    fig.savefig(REPORT_DIR / "drawdown.png", dpi=120)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(9, 4.5))
    colors = ["#2ca02c" if v >= 0 else "#d62728" for v in mo["net_pnl"]]
    ax.bar(mo["month"], mo["net_pnl"], color=colors)
    ax.axhline(0, color="grey", lw=0.8)
    ax.set_title("Monthly net P&L (Rs, by exit month)")
    fig.tight_layout()
    fig.savefig(REPORT_DIR / "monthly_pnl.png", dpi=120)
    plt.close(fig)

    fig = plt.figure(figsize=(12, 6.75))
    fig.text(0.05, 0.88, f"{m['return_pct']:+.0f}% return in 6 months", fontsize=30, weight="bold",
             color="#2ca02c" if m["return_pct"] >= 0 else "#d62728")
    fig.text(0.05, 0.78, f"-{abs(m['max_dd_pct']):.0f}% max drawdown     {m['win_rate']:.0f}% win rate",
             fontsize=18, color="#333333")
    ax = fig.add_axes([0.06, 0.2, 0.9, 0.5])
    ax.step(x, eq_pct, where="post", color="#1f77b4", lw=2)
    ax.fill_between(x, eq_pct, 0, step="post", color="#1f77b4", alpha=0.12)
    ax.axhline(0, color="grey", lw=0.8)
    ax.set_ylabel("% return on Rs 1L")
    fig.autofmt_xdate()
    fig.text(0.05, 0.04, "Backtest on real historical data, Mar-Aug 2026. Illustrative - not investment advice",
             fontsize=10, color="#666666")
    fig.savefig(REPORT_DIR / "hero.png", dpi=120)
    plt.close(fig)


# ---------------------------------------------------------------- main
def main():
    print("Nifty EMA 9/21 options backtest, Mar-Aug 2026 (FYERS data)")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    app_id, token = load_credentials()
    try:
        client = make_client(app_id, token)

        print(">>> Phase 1/5: fetching spot 5-minute candles (saved chunks are reused)")
        spot_raw = fetch_spot(client)
        sig = prepare_signals(spot_raw)

        print(">>> Phase 2/5: expiry list and sanity check, 25 Aug 2026 expiry")
        expiries = fetch_expiries(client)
        expiry_of = make_expiry_lookup(expiries)
        sanity_check(client, spot_raw, expiries)

        print(">>> Phase 3/5: fetching listed option contracts for each in-window entry strike, 1-minute")
        needed = needed_contracts(sig, expiry_of)
        print(f"    {len(needed)} contracts needed")
        ladder_raw = fetch_contracts(client, needed)
    except TokenRejected as exc:
        sys.exit(str(exc))
    except DailyExpiredDataLimit as exc:
        print(f">>> PAUSED: {exc}", flush=True)
        sys.exit(75)  # app server presents this as resumable, not a code failure
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", flush=True)
        sys.exit(1)

    print(">>> Phase 4/5: running backtest")
    panel, frozen_opt = build_panel(ladder_raw)
    bt = Backtester(panel, expiry_of).run(sig)
    trades = pd.DataFrame(bt.trades)
    m = compute_metrics(trades)
    ex = exit_breakdown(trades)
    mo = monthly_breakdown(trades)
    lines = build_report_lines(m, ex, mo, bt.noise, sig["frozen_dropped"], frozen_opt,
                               bt.missing_hold_bars, count_empty_contracts() + len(UNLISTED))
    print("\n".join(lines))

    print(">>> Phase 5/5: charts and trade log")
    write_outputs(trades, m, ex, mo, lines)
    write_results_json(trades, m, ex, mo, bt.noise, sig["frozen_dropped"], frozen_opt,
                       bt.missing_hold_bars, count_empty_contracts() + len(UNLISTED))
    make_charts(trades, m, mo)
    print(f"    Saved to {REPORT_DIR}")


if __name__ == "__main__":
    main()
