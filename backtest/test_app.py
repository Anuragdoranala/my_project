"""Tests for the strategy web app (backtest/app/server.py). Run from the project folder:

    .venv\\Scripts\\python.exe -m unittest discover -s backtest -p "test_*.py" -t backtest
"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from app import server as srv

REAL_STRATEGIES = srv.STRATEGIES  # captured before any test patches it


class AppCase(unittest.TestCase):
    """Points the app at a temp folder and stand-in scripts, never the real strategies."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.reports = self.tmp / "reports"
        self.reports.mkdir()
        slow = self.tmp / "slow.py"
        slow.write_text("import time\nprint('>>> Phase 1/5: fake', flush=True)\ntime.sleep(30)\n", encoding="utf-8")
        failing = self.tmp / "failing.py"
        failing.write_text("import sys\nprint('>>> Phase 2/5: boom', flush=True)\nsys.exit(3)\n", encoding="utf-8")
        self.fake = {
            "ema_backtest": {**srv.STRATEGIES["ema_backtest"], "command": ["python", str(slow)],
                             "log": self.tmp / "run.log", "env": {}},
            "algo_bot": {**srv.STRATEGIES["algo_bot"], "command": ["python", str(failing)],
                         "log": self.tmp / "bot.log", "env": {"ALGO_BOT_PAPER_ONLY": "1"}},
        }
        self.patches = [
            mock.patch.object(srv, "REPORT_DIR", self.reports),
            mock.patch.object(srv, "STRATEGIES", self.fake),
            mock.patch.object(srv, "_procs", {}),
            mock.patch.object(srv, "_started", {}),
            mock.patch.object(srv, "_handles", {}),
            mock.patch.object(srv, "_last", {}),
        ]
        for p in self.patches:
            p.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        srv.stop_all()
        self.httpd.shutdown()
        self.httpd.server_close()
        for p in self.patches:
            p.stop()

    def get(self, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def post(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST", data=b"")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def strategy(self, key):
        return next(s for s in json.loads(self.get("/api/strategies")[1])["strategies"] if s["id"] == key)

    def wait_for(self, key, states, seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            if self.strategy(key)["state"] in states:
                return self.strategy(key)
            time.sleep(0.2)
        self.fail(f"{key} never reached {states}: {self.strategy(key)['state']}")


class PageAndResults(AppCase):
    def test_page_is_served(self):
        code, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Strategy control", body)

    def test_both_strategies_are_listed_with_names(self):
        names = [s["name"] for s in json.loads(self.get("/api/strategies")[1])["strategies"]]
        self.assertEqual(names, ["EMA 9/21 options backtest", "Opening range breakout bot"])

    def test_results_404_until_a_run_writes_them(self):
        self.assertEqual(self.get("/api/results")[0], 404)
        (self.reports / "results.json").write_text(json.dumps({"generated": "x", "metrics": {}}), encoding="utf-8")
        code, body = self.get("/api/results")
        self.assertEqual((code, json.loads(body)["generated"]), (200, "x"))
        self.assertTrue(self.strategy("ema_backtest")["has_results"])
        self.assertFalse(self.strategy("algo_bot")["has_results"])

    def test_only_whitelisted_report_files_are_served(self):
        (self.reports / "secret.txt").write_text("nope", encoding="utf-8")
        (self.reports / "hero.png").write_bytes(b"\x89PNG")
        self.assertEqual(self.get("/reports/secret.txt")[0], 404)
        self.assertEqual(self.get("/reports/../run.log")[0], 404)
        self.assertEqual(self.get("/reports/hero.png"), (200, b"\x89PNG"))

    def test_unknown_strategy_and_route_are_refused(self):
        self.assertEqual(self.post("/api/strategies/nope/start")[0], 404)
        self.assertEqual(self.post("/api/strategies/nope/stop")[0], 404)
        self.assertEqual(self.get("/api/anything")[0], 404)


class SwitchTests(AppCase):
    def test_each_strategy_switches_on_and_off_independently(self):
        self.assertEqual(self.post("/api/strategies/ema_backtest/start")[0], 200)
        self.wait_for("ema_backtest", {"running"})
        self.assertEqual(self.strategy("algo_bot")["state"], "idle")
        self.assertEqual(self.post("/api/strategies/ema_backtest/start")[0], 409)  # already on
        self.assertEqual(self.post("/api/strategies/ema_backtest/stop")[0], 200)
        self.assertNotEqual(self.strategy("ema_backtest")["state"], "running")
        self.assertEqual(self.post("/api/strategies/ema_backtest/stop")[0], 409)  # already off

    def test_running_output_shows_phase_and_log(self):
        self.post("/api/strategies/ema_backtest/start")
        status = self.wait_for("ema_backtest", {"running"})
        for _ in range(50):
            if status["phase"]:
                break
            time.sleep(0.2)
            status = self.strategy("ema_backtest")
        self.assertEqual(status["phase"], "Phase 1/5: fake")
        self.assertIn(">>> Phase 1/5: fake", status["log"])

    def test_failed_run_is_reported_with_its_exit_code(self):
        self.post("/api/strategies/algo_bot/start")
        status = self.wait_for("algo_bot", {"failed"})
        self.assertEqual(status["returncode"], 3)
        self.assertIn(">>> Phase 2/5: boom", status["log"])

    def test_stop_during_one_run_leaves_the_other_running(self):
        self.post("/api/strategies/ema_backtest/start")
        self.post("/api/strategies/algo_bot/start")  # fails at once
        self.wait_for("algo_bot", {"failed"})
        self.assertEqual(self.strategy("ema_backtest")["state"], "running")
        self.post("/api/strategies/ema_backtest/stop")


class PaperOnlyTests(AppCase):
    def test_bot_is_always_started_with_paper_only_and_no_browser(self):
        spec = REAL_STRATEGIES["algo_bot"]
        self.assertEqual(spec["env"]["ALGO_BOT_PAPER_ONLY"], "1")
        self.assertEqual(spec["env"]["ALGO_BOT_NO_BROWSER"], "1")
        self.assertIn("-m", spec["command"])
        self.assertIn("algo_bot", spec["command"])

    def test_bot_command_cannot_be_changed_from_the_browser(self):
        # The page sends only an id and an action; there is no field to pass a command.
        code, _ = self.post("/api/strategies/algo_bot/start?mode=live")
        self.assertEqual(code, 200)
        self.wait_for("algo_bot", {"failed"})
        self.assertEqual(self.fake["algo_bot"]["env"], {"ALGO_BOT_PAPER_ONLY": "1"})


if __name__ == "__main__":
    unittest.main()
