import tempfile
import unittest
from datetime import date
from pathlib import Path

from cache import CandleCache
from market import Market, SessionExpired, analyse, combine, macd_cross, rsi

DAY = 86400


def daily(closes, start=1_700_000_000):
    return [[start + i * DAY, c, c + 1, c - 1, c, 1000] for i, c in enumerate(closes)]


class FakeClient:
    def __init__(self, response):
        self.response = response

    def quotes(self, data):
        return self.response


class SignalTests(unittest.TestCase):
    def test_short_history_has_no_signals(self):
        self.assertIsNone(analyse(daily([100] * 21)))

    def test_steady_rise_is_a_breakout_and_uptrend(self):
        result = analyse(daily([100 + i for i in range(250)]))
        self.assertTrue(result["breakout"])
        self.assertTrue(result["high_1y"])
        self.assertTrue(result["uptrend"])
        self.assertEqual(result["rsi"], 100.0)
        self.assertGreater(result["atr"], 0)

    def test_year_signals_need_enough_history(self):
        result = analyse(daily([100 + i for i in range(60)]))
        self.assertFalse(result["high_1y"])
        self.assertFalse(result["uptrend"])

    def test_sharp_fall_breaks_lower_band(self):
        result = analyse(daily([100] * 40 + [80]))
        self.assertTrue(result["bb_lower"])
        self.assertFalse(result["bb_upper"])

    def test_macd_cross_direction(self):
        self.assertEqual(macd_cross([100] * 40 + [120]), 1)
        self.assertEqual(macd_cross([100] * 40 + [80]), -1)
        self.assertEqual(macd_cross([100] * 20), 0)

    def test_flat_prices_give_neutral_rsi(self):
        self.assertEqual(rsi([50.0] * 30), 50.0)

    def test_weekly_candles_join_days(self):
        monday = 1_704_047_400  # 1 January 2024, India time
        weekly = combine(daily([10, 20, 15], monday), "W")
        self.assertEqual(weekly, [[monday, 10, 21, 9, 15, 3000]])


class FyersResponseTests(unittest.TestCase):
    def test_expired_token_is_reported_separately(self):
        market = Market(FakeClient({"s": "error", "code": -15, "message": "bad token"}))
        with self.assertRaises(SessionExpired):
            market.quotes(["NSE:SBIN-EQ"])

    def test_other_errors_are_value_errors(self):
        market = Market(FakeClient({"s": "error", "code": -99, "message": "nope"}))
        with self.assertRaisesRegex(ValueError, "nope"):
            market.quotes(["NSE:SBIN-EQ"])


class HistoryLimitTests(unittest.TestCase):
    class Client:
        """Accepts only the newest requests, like FYERS with very old dates."""

        def __init__(self, allowed, message="Invalid input"):
            self.allowed, self.message, self.calls = allowed, message, 0

        def history(self, data):
            self.calls += 1
            if self.calls > self.allowed:
                return {"s": "error", "code": -50, "message": self.message}
            return {"s": "ok", "candles": [[self.calls, 1, 1, 1, 1, 1]]}

    def download(self, client):
        return Market(client)._download("X", "D", date(2016, 1, 1), date(2026, 1, 1))

    def test_keeps_newer_candles_when_old_dates_are_refused(self):
        client = self.Client(allowed=3)
        self.assertEqual(sorted(self.download(client)), [1, 2, 3])
        self.assertEqual(client.calls, 4)

    def test_refusal_of_the_newest_dates_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "Invalid input"):
            self.download(self.Client(allowed=0))

    def test_other_errors_are_not_hidden(self):
        with self.assertRaisesRegex(ValueError, "limit"):
            self.download(self.Client(allowed=2, message="request limit reached"))


class CacheTests(unittest.TestCase):
    def test_saves_and_replaces_candles(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = CandleCache(Path(folder) / "cache.db")
            today = date(2024, 1, 5)
            cache.write("X|D", {1: [1, 1, 2, 0, 1, 10]}, today, today)
            cache.write("X|D", {2: [2, 1, 2, 0, 1, 10]}, today, today, replace=True)
            self.assertEqual(list(cache.read("X|D", 0)), [2])
            self.assertEqual(cache.coverage("X|D"), (today, today))


if __name__ == "__main__":
    unittest.main()
