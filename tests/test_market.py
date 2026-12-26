import socket
import sys
import tempfile
import time
import unittest
import warnings
from datetime import date
from pathlib import Path
from unittest import mock

import requests
from fyers_apiv3 import fyersModel

# Lets this file also be run on its own, not only through unittest discover.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fyers_cache import CandleCache
from fyers_market import (
    ORDER_LIMIT, READ_LIMIT, TIMEOUT, FyersSession, Market, SessionExpired, analyse, combine, macd_cross, rsi,
)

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


class ConnectionTests(unittest.TestCase):
    """Uses the real FYERS SDK, with only the network replaced."""

    def setUp(self):
        warnings.simplefilter("ignore", ResourceWarning)
        # The SDK keeps its log files open, which Windows won't delete.
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        client = fyersModel.FyersModel(
            client_id="TEST-100", token="test", is_async=False, log_path=folder.name
        )
        self.market = Market(client)

    def send(self, **behaviour):
        return mock.patch("requests.adapters.HTTPAdapter.send", **behaviour)

    def reply(self, body):
        response = requests.Response()
        response.status_code = 200
        response._content = body
        return response

    def test_sdk_requests_have_a_time_limit(self):
        with self.send(return_value=self.reply(b'{"s": "ok", "d": []}')) as send:
            self.market.quotes(["NSE:SBIN-EQ"])
        self.assertEqual(send.call_args.kwargs["timeout"], TIMEOUT)

    def test_network_failures_are_connection_errors(self):
        for failure in (requests.ConnectionError("offline"), requests.Timeout("slow")):
            with self.send(side_effect=failure):
                with self.assertRaisesRegex(ConnectionError, "Could not reach FYERS"):
                    self.market.quotes(["NSE:SBIN-EQ"])

    def test_works_again_after_a_failure(self):
        with self.send(side_effect=requests.ConnectionError("offline")):
            with self.assertRaises(ConnectionError):
                self.market.quotes(["NSE:SBIN-EQ"])
        with self.send(return_value=self.reply(b'{"s": "ok", "d": []}')):
            self.assertEqual(self.market.quotes(["NSE:SBIN-EQ"]), {})

    def test_scan_stops_when_offline(self):
        with self.send(side_effect=requests.ConnectionError("offline")) as send:
            with self.assertRaises(ConnectionError):
                self.market.scan(["NSE:SBIN-EQ", "NSE:TCS-EQ"])
        self.assertEqual(send.call_count, 1)

    def test_silent_server_does_not_hang(self):
        with socket.create_server(("127.0.0.1", 0)) as server, FyersSession(0.2) as session:
            session.trust_env = False  # ignore any proxy settings
            with self.assertRaises(requests.Timeout):
                session.get(f"http://127.0.0.1:{server.getsockname()[1]}/")
            self.assertTrue(session.failed)


class RateLimitTests(unittest.TestCase):
    class Client:
        def __init__(self, reply=None):
            self.reply = reply or {"s": "ok"}

        def quotes(self, data):
            return self.reply

        def positions(self):
            return {"s": "ok", "netPositions": []}

    def test_limits_leave_room_under_fyers_own(self):
        self.assertLess(READ_LIMIT, ORDER_LIMIT)
        self.assertLess(ORDER_LIMIT, 50)

    def test_price_requests_wait_but_orders_still_go(self):
        market = Market(self.Client())
        market.recent.extend([time.monotonic() - 59.5] * READ_LIMIT)
        start = time.monotonic()
        market._call("positions", None)
        self.assertLess(time.monotonic() - start, 0.4)
        market._call("quotes", {})
        self.assertGreaterEqual(time.monotonic() - start, 0.4)

    def test_a_limit_reply_pauses_price_requests(self):
        message = "You've reached the Standard plan limit of 50 requests/minute."
        market = Market(self.Client({"s": "error", "code": 429, "message": message}))
        with self.assertRaisesRegex(ValueError, "requests/minute"):
            market._call("quotes", {})
        self.assertGreater(market._wait_time(READ_LIMIT), 50)
        self.assertEqual(market._wait_time(ORDER_LIMIT), 0)


class ScanTests(unittest.TestCase):
    class Client:
        def history(self, data):
            if data["symbol"] == "LIMITED":
                return {"s": "error", "code": 429, "message": "request limit reached"}
            count = 30 if data["symbol"] == "GOOD" else 5
            return {"s": "ok", "candles": daily([100] * count, int(time.time()) - 40 * DAY)}

    def test_says_why_stocks_were_skipped(self):
        result = Market(self.Client()).scan(["GOOD", "LIMITED", "NEW", "LIMITED"])
        self.assertEqual([row["symbol"] for row in result["rows"]], ["GOOD"])
        self.assertEqual(result["skipped"], 3)
        self.assertEqual(
            result["reasons"],
            {"FYERS: request limit reached": 2, "Not enough history": 1},
        )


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
