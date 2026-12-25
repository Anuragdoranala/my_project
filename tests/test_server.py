import json
import sys
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

# Lets this file also be run on its own, not only through unittest discover.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fyers_login import LocalHTTPServer
from market import SessionExpired

HOST = "localhost:5000"  # the Host header the app insists on


class ExpiredMarket:
    def quotes(self, symbols):
        raise SessionExpired("Your FYERS login expired. Log in again.")


class OfflineMarket:
    def quotes(self, symbols):
        raise ConnectionError("Could not reach FYERS.")


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.service = SimpleNamespace(market=None)
        # Port 0 picks a free port, so a running app is left alone.
        self.server = LocalHTTPServer(("127.0.0.1", 0), self.service)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path, host=HOST):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", path, headers={"Host": host})
        response = connection.getresponse()
        return response, response.read()

    def test_pages_are_served_with_security_headers(self):
        for path in ("/", "/dashboard", "/dashboard.js", "/indicators.js"):
            response, _ = self.get(path)
            self.assertEqual(response.status, 200, path)
            self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])

    def test_private_files_are_not_served(self):
        for path in ("/.env", "/market_cache.db", "/market.py"):
            self.assertEqual(self.get(path)[0].status, 404, path)

    def test_data_needs_the_local_host_and_a_login(self):
        self.assertEqual(self.get("/api/quotes", host="evil.example")[0].status, 403)
        self.assertEqual(self.get("/api/quotes")[0].status, 401)

    def test_offline_is_reported_and_keeps_the_login(self):
        self.service.market = OfflineMarket()
        response, body = self.get("/api/quotes?symbols=NSE:SBIN-EQ")
        self.assertEqual(response.status, 502)
        self.assertIn("Check your internet", json.loads(body)["error"])
        self.assertIsNotNone(self.service.market)

    def test_expired_login_is_forgotten(self):
        self.service.market = ExpiredMarket()
        response, body = self.get("/api/quotes?symbols=NSE:SBIN-EQ")
        self.assertEqual(response.status, 401)
        self.assertIn("expired", json.loads(body)["error"])
        self.assertIsNone(self.service.market)


if __name__ == "__main__":
    unittest.main()
