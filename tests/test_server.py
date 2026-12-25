import json
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# Lets this file also be run on its own, not only through unittest discover.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from datetime import datetime

from fyers_login import (APP_HOST, DEFAULT_PORT, PORT, LocalHTTPServer, load_session,
                         port_from, public_origin_from, save_session)
from fyers_market import IST, SessionExpired

HOST = f"{APP_HOST}:{PORT}"  # the Host header the app insists on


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
        for path in ("/", "/dashboard", "/dashboard.js", "/indicators.js", "/icon.svg"):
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


class PortTests(unittest.TestCase):
    def test_port_comes_from_the_redirect_uri(self):
        self.assertEqual(port_from("http://localhost:5001/"), 5001)
        self.assertEqual(port_from("http://localhost:8080/"), 8080)

    def test_other_addresses_keep_the_default_port(self):
        for uri in ("", "http://localhost/", "http://example.com:5001/",
                    "http://localhost:80/", "http://localhost:abc/"):
            self.assertEqual(port_from(uri), DEFAULT_PORT, uri)


class TunnelTests(unittest.TestCase):
    def test_https_tunnel_address_is_accepted(self):
        self.assertEqual(public_origin_from("https://qdftr6s6-5000.inc1.devtunnels.ms/"),
                         "https://qdftr6s6-5000.inc1.devtunnels.ms")

    def test_other_addresses_are_not_tunnels(self):
        for uri in ("", "http://example.com/", "https://user@example.com/",
                    "https://example.com/callback", "https://example.com/?x=1",
                    "https://example.com:bad/", "http://localhost:5000/"):
            self.assertIsNone(public_origin_from(uri), uri)


class SessionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = mock.patch("fyers_login.SESSION_FILE", Path(folder.name) / "session.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.today = str(datetime.now(IST).date())

    def test_login_is_kept_for_the_same_day_and_client(self):
        save_session("APP-1", "token-1")
        self.assertEqual(load_session("APP-1", day=self.today), "token-1")

    def test_old_day_or_other_client_is_not_reused(self):
        save_session("APP-1", "token-1")
        self.assertIsNone(load_session("APP-1", day="2000-01-01"))
        self.assertIsNone(load_session("APP-2", day=self.today))

    def test_missing_file_means_login_is_needed(self):
        self.assertIsNone(load_session("APP-1"))


if __name__ == "__main__":
    unittest.main()
