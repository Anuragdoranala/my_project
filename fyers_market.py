"""Read-only FYERS market data for the dashboard. Nothing here places orders."""

import csv
import tempfile
import threading
import time
from collections import Counter, deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import pstdev

import requests
from fyers_apiv3 import fyersModel

from fyers_cache import CandleCache

IST = timezone(timedelta(hours=5, minutes=30))
SYMBOL_URL = "https://public.fyers.in/sym_details/{}_CM.csv"

# FYERS error codes that mean the access token no longer works.
TOKEN_ERRORS = {-8, -15, -16, -17}

# Seconds to wait for FYERS to connect or to send more data.
TIMEOUT = 15

# The FYERS Standard plan allows 50 requests a minute. Stay below it, and keep
# some of that back so that an order is never held up by price requests.
RATE_WINDOW = 60
READ_LIMIT = 38
ORDER_LIMIT = 48
ORDER_METHODS = {"place_order", "cancel_order", "orderbook", "positions"}

# Index members change a few times a year; edit these lists when they do.
NIFTY50 = """ADANIENT ADANIPORTS APOLLOHOSP ASIANPAINT AXISBANK BAJAJ-AUTO BAJFINANCE
BAJAJFINSV BEL BHARTIARTL CIPLA COALINDIA DRREDDY EICHERMOT ETERNAL GRASIM HCLTECH
HDFCBANK HDFCLIFE HINDALCO HINDUNILVR ICICIBANK ITC INFY INDIGO JSWSTEEL JIOFIN
KOTAKBANK LT M&M MARUTI MAXHEALTH NTPC NESTLEIND ONGC POWERGRID RELIANCE SBILIFE
SHRIRAMFIN SBIN SUNPHARMA TCS TATACONSUM TMPV TATASTEEL TECHM TITAN TRENT
ULTRACEMCO WIPRO""".split()
SENSEX = """ADANIPORTS ASIANPAINT AXISBANK BAJFINANCE BAJAJFINSV BEL BHARTIARTL ETERNAL
HCLTECH HDFCBANK HINDUNILVR ICICIBANK INDIGO INFY ITC KOTAKBANK LT M&M MARUTI NTPC
POWERGRID RELIANCE SBIN SUNPHARMA TCS TATASTEEL TECHM TITAN TRENT ULTRACEMCO""".split()
BANKS = """HDFCBANK ICICIBANK SBIN KOTAKBANK AXISBANK INDUSINDBK BANKBARODA PNB CANBK
AUBANK FEDERALBNK IDFCFIRSTB YESBANK UNIONBANK""".split()

# list id -> (exchange, index symbol, members or None for every stock)
LISTS = {
    "NIFTY50": ("NSE", "NSE:NIFTY50-INDEX", NIFTY50),
    "BANKNIFTY": ("NSE", "NSE:NIFTYBANK-INDEX", BANKS),
    "NSEALL": ("NSE", None, None),
    "SENSEX": ("BSE", "BSE:SENSEX-INDEX", SENSEX),
    "BANKEX": ("BSE", "BSE:BANKEX-INDEX", BANKS),
    "BSEALL": ("BSE", None, None),
}

# timeframe -> (FYERS resolution, days of history)
TIMEFRAMES = {
    "1": ("1", 365), "3": ("3", 365), "5": ("5", 365), "10": ("10", 365), "15": ("15", 30),
    "30": ("30", 45), "60": ("60", 90), "120": ("120", 100), "240": ("240", 100),
    "D": ("D", 3653), "W": ("D", 3653), "M": ("D", 3653),  # 10 years
}


class SessionExpired(Exception):
    """The FYERS login is no longer valid; the user has to log in again."""


class FyersSession(requests.Session):
    """Gives every request a time limit and remembers network failures.

    The FYERS SDK sets no timeout and turns network errors into an ordinary
    "Bad request" reply, so both have to be handled here.
    """

    def __init__(self, timeout: float = TIMEOUT) -> None:
        super().__init__()
        self.timeout = timeout
        self.failed = False

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        try:
            return super().request(method, url, **kwargs)
        except requests.RequestException:
            self.failed = True
            raise


class Market:
    def __init__(self, client, cache: CandleCache | None = None) -> None:
        self.client = client
        self.cache = cache
        self.lock = threading.Lock()
        self.symbol_lock = threading.Lock()
        self.last_call = 0.0
        self.recent: deque[float] = deque()  # times of the calls in the last minute
        self.master: dict[str, dict[str, dict]] = {}
        self.daily_cache: dict[str, tuple[float, list]] = {}
        # The SDK sends its requests through client.service.session.
        self.session = FyersSession()
        service = getattr(client, "service", None)
        if service is not None:
            service.session = self.session

    @classmethod
    def connect(cls, client_id: str, token: str) -> "Market":
        # The SDK writes request logs; keep them out of the project folder.
        log_dir = Path(tempfile.gettempdir()) / "fyers_dashboard_logs"
        log_dir.mkdir(exist_ok=True)
        client = fyersModel.FyersModel(
            client_id=client_id, token=token, is_async=False, log_path=str(log_dir)
        )
        return cls(client, CandleCache(Path(__file__).with_name("market_cache.db")))

    def _call(self, method: str, data: dict | None) -> dict:
        limit = ORDER_LIMIT if method in ORDER_METHODS else READ_LIMIT
        while True:
            with self.lock:
                wait = self._wait_time(limit)
                if wait <= 0:
                    response = self._send(method, data)
                    break
            # Waiting without the lock lets an order go ahead of a price request.
            time.sleep(wait)
        if isinstance(response, dict) and response.get("code") in TOKEN_ERRORS:
            raise SessionExpired("Your FYERS login expired. Log in again.")
        if not isinstance(response, dict) or response.get("s") not in ("ok", "no_data"):
            message = response.get("message") if isinstance(response, dict) else None
            if "requests/minute" in str(message):
                # Something else used the allowance: pause price requests.
                with self.lock:
                    self.recent.extend([time.monotonic()] * READ_LIMIT)
            raise ValueError(f"FYERS: {message or 'unexpected response'}")
        return response

    def _wait_time(self, limit: int) -> float:
        """Seconds until another request fits under `limit` for the last minute."""
        now = time.monotonic()
        while self.recent and self.recent[0] <= now - RATE_WINDOW:
            self.recent.popleft()
        if len(self.recent) < limit:
            return 0.0
        return self.recent[len(self.recent) - limit] + RATE_WINDOW - now

    def _send(self, method: str, data: dict | None):
        # Spaced out, so that there are never many requests in one second.
        time.sleep(max(0.0, self.last_call + 0.15 - time.monotonic()))
        self.session.failed = False
        try:
            call = getattr(self.client, method)
            # A few SDK methods, such as positions(), take no data.
            response = call() if data is None else call(data=data)
        finally:
            self.last_call = time.monotonic()
            self.recent.append(self.last_call)
        if self.session.failed:
            raise ConnectionError("Could not reach FYERS.")
        return response

    def symbols(self, exchange: str) -> dict[str, dict]:
        with self.symbol_lock:
            if exchange not in self.master:
                reply = requests.get(SYMBOL_URL.format(exchange), timeout=60)
                reply.raise_for_status()
                found = {}
                for row in csv.reader(reply.text.splitlines()):
                    if len(row) < 14 or row[2] not in ("0", "50"):
                        continue
                    symbol, ticker = row[9], row[13]
                    series = symbol.rsplit("-", 1)[-1]
                    if series in (("EQ",) if exchange == "NSE" else ("A", "B", "T", "X", "XT")):
                        found[ticker] = {"symbol": symbol, "ticker": ticker, "name": row[1]}
                self.master[exchange] = found
            return self.master[exchange]

    def stocks(self, list_id: str, search: str) -> dict:
        if list_id not in LISTS:
            raise ValueError("Unknown list.")
        exchange, index_symbol, members = LISTS[list_id]
        master = self.symbols(exchange)
        if members is None:
            rows = sorted(master.values(), key=lambda row: row["ticker"])
        else:
            rows = [master[ticker] for ticker in members if ticker in master]
        search = search.strip().upper()
        if search:
            rows = [r for r in rows if search in r["ticker"] or search in r["name"].upper()]
        return {"index": index_symbol, "total": len(rows), "stocks": rows[:50]}

    def quotes(self, symbols: list[str]) -> dict:
        if not symbols or len(symbols) > 50:
            raise ValueError("Ask for 1 to 50 symbols.")
        response = self._call("quotes", {"symbols": ",".join(symbols)})
        result = {}
        for item in response.get("d", []):
            values = item.get("v", {})
            if item.get("s") == "ok" and "lp" in values:
                result[item["n"]] = {
                    "price": values["lp"],
                    "change": values.get("ch", 0),
                    "percent": values.get("chp", 0),
                    "volume": values.get("volume", 0),
                }
        return result

    def candles(self, symbol: str, timeframe: str, since: int | None = None) -> list:
        if timeframe not in TIMEFRAMES:
            raise ValueError("Unknown timeframe.")
        resolution, days = TIMEFRAMES[timeframe]
        today = date.today()
        start = today - timedelta(days=days)
        if since is not None:
            start = max(start, datetime.fromtimestamp(since, IST).date())
        # Refreshes of the latest candles go straight to FYERS.
        refresh = since is not None and since > time.time() - 30 * 86400
        if self.cache and not refresh:
            found = self._cached(symbol, resolution, start, today)
        else:
            found = self._download(symbol, resolution, start, today)
        if since is not None:
            found = {key: candle for key, candle in found.items() if key >= since}
        candles = [found[key] for key in sorted(found)]
        # Weekly and monthly candles are built from the daily ones.
        return combine(candles, timeframe) if timeframe in ("W", "M") else candles

    def _download(self, symbol: str, resolution: str, start: date, end: date) -> dict:
        # FYERS allows 100 days per intraday request and 366 per daily request.
        longest = 366 if resolution == "D" else 100
        found = {}
        # Newest first: FYERS rejects dates that are too old with "Invalid input".
        while start <= end:
            first = max(start, end - timedelta(days=longest - 1))
            try:
                response = self._call(
                    "history",
                    {
                        "symbol": symbol,
                        "resolution": resolution,
                        "date_format": "1",
                        "range_from": str(first),
                        "range_to": str(end),
                        "cont_flag": "1",
                    },
                )
            except ValueError as error:
                # Keep the newer candles already received; other errors still count.
                if found and "Invalid input" in str(error):
                    break
                raise
            for candle in response.get("candles", []):
                found[candle[0]] = candle
            end = first - timedelta(days=1)
        return found

    def _cached(self, symbol: str, resolution: str, start: date, today: date) -> dict:
        series = f"{symbol}|{resolution}"

        def stamp(day: date) -> int:
            return int(datetime(day.year, day.month, day.day, tzinfo=IST).timestamp())

        covered = self.cache.coverage(series)
        if covered and covered[0] <= start:
            # Download only what is new, overlapping a few days to check the saved data.
            begin = max(covered[0], covered[1] - timedelta(days=10))
            fresh = self._download(symbol, resolution, begin, today)
            saved = self.cache.read(series, stamp(begin))
            finished = [
                key for key in fresh.keys() & saved.keys() if key < stamp(covered[1])
            ]
            # A split or bonus rewrites past prices; then everything is downloaded again.
            if (finished or not saved) and all(
                fresh[key][1:5] == saved[key][1:5] for key in finished
            ):
                self.cache.write(series, fresh, covered[0], today)
                return self.cache.read(series, stamp(start))

        found = self._download(symbol, resolution, start, today)
        self.cache.write(series, found, start, today, replace=True)
        return found

    def scan(self, symbols: list[str]) -> dict:
        if not symbols or len(symbols) > 50:
            raise ValueError("Scan 1 to 50 symbols.")
        rows, reasons = [], Counter()
        for symbol in symbols:
            cached = self.daily_cache.get(symbol)
            if cached and time.monotonic() - cached[0] < 300:
                candles = cached[1]
            else:
                try:
                    # The scanner only needs the last year, not all ten.
                    year_ago = int(time.time()) - 365 * 86400
                    candles = self.candles(symbol, "D", year_ago)
                except ValueError as error:
                    reasons[str(error)] += 1
                    continue
                self.daily_cache[symbol] = (time.monotonic(), candles)
            metrics = analyse(candles)
            if metrics:
                rows.append({"symbol": symbol, **metrics})
            else:
                reasons["Not enough history"] += 1
        return {"rows": rows, "skipped": reasons.total(), "reasons": dict(reasons)}


def combine(daily: list, timeframe: str) -> list:
    """Join daily candles into calendar weeks or months, stamped with the first day."""
    result, current = [], None
    for stamp, opening, high, low, close, volume in daily:
        day = datetime.fromtimestamp(stamp, IST).date()
        period = day.isocalendar()[:2] if timeframe == "W" else (day.year, day.month)
        if period != current:
            current = period
            result.append([stamp, opening, high, low, close, volume])
        else:
            candle = result[-1]
            candle[2] = max(candle[2], high)
            candle[3] = min(candle[3], low)
            candle[4] = close
            candle[5] += volume
    return result


def rsi(closes: list[float], period: int = 14) -> float:
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = sum(max(c, 0) for c in changes[:period]) / period
    loss = sum(max(-c, 0) for c in changes[:period]) / period
    for change in changes[period:]:
        gain = (gain * (period - 1) + max(change, 0)) / period
        loss = (loss * (period - 1) + max(-change, 0)) / period
    if loss == 0:
        return 100.0 if gain else 50.0
    return 100 - 100 / (1 + gain / loss)


def ema(values: list[float], period: int) -> list[float]:
    """Exponential average, seeded with the simple average of the first period."""
    if len(values) < period:
        return []
    result = [sum(values[:period]) / period]
    for value in values[period:]:
        result.append(result[-1] + (value - result[-1]) * 2 / (period + 1))
    return result


def macd_cross(closes: list[float]) -> int:
    """1 if MACD (12, 26, 9) crossed above its signal today, -1 if below, else 0."""
    slow = ema(closes, 26)
    if not slow:
        return 0
    line = [fast - s for fast, s in zip(ema(closes, 12)[14:], slow)]
    signal = ema(line, 9)
    if len(signal) < 2:
        return 0
    before, now = line[-2] - signal[-2], line[-1] - signal[-1]
    if before <= 0 < now:
        return 1
    return -1 if before >= 0 > now else 0


def atr(candles: list, period: int = 14) -> float:
    """Average true range: how far the price typically moves in a day."""
    ranges = [
        max(c[2] - c[3], abs(c[2] - p[4]), abs(c[3] - p[4]))
        for p, c in zip(candles, candles[1:])
    ]
    value = sum(ranges[:period]) / period
    for true_range in ranges[period:]:
        value = (value * (period - 1) + true_range) / period
    return value


def analyse(candles: list) -> dict | None:
    """Daily-candle signals. Candle: [time, open, high, low, close, volume]."""
    if len(candles) < 22:
        return None
    closes = [c[4] for c in candles]
    volumes = [c[5] for c in candles]
    last, previous = closes[-1], closes[-2]
    average = sum(closes[-20:]) / 20
    previous_average = sum(closes[-21:-1]) / 20
    average_volume = sum(volumes[-21:-1]) / 20
    deviation = pstdev(closes[-20:])
    cross = macd_cross(closes)
    return {
        "price": last,
        "percent": (last / previous - 1) * 100 if previous else 0,
        "rsi": rsi(closes),
        "volume": volumes[-1] / average_volume if average_volume else 0,
        "breakout": last > max(closes[-21:-1]),
        "cross": previous <= previous_average and last > average,
        "macd_up": cross == 1,
        "macd_down": cross == -1,
        "bb_upper": last > average + 2 * deviation,
        "bb_lower": last < average - 2 * deviation,
        "atr": atr(candles) / last * 100 if last else 0,
        # These two need most of a year of candles.
        "high_1y": len(closes) >= 200 and last >= max(closes),
        "uptrend": len(closes) >= 200
        and last > sum(closes[-50:]) / 50 > sum(closes[-200:]) / 200,
    }
