"""Tests for runner.py. Run from the project folder:

    .venv\\Scripts\\python.exe -m unittest discover -s backtest -t backtest
"""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import runner


class RunnerTests(unittest.TestCase):
    """Uses a temp folder and stand-in scripts, never the real backtest."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.reports = self.folder / "reports"
        self.reports.mkdir()
        for name, value in (("REPORT_DIR", self.reports), ("LOG", self.folder / "run.log"),
                            ("_process", None), ("_last", ("idle", None))):
            patch = mock.patch.object(runner, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(runner.stop)

    def run_script(self, text):
        script = self.folder / "script.py"
        script.write_text(text, "utf-8")
        with mock.patch.object(runner, "COMMAND", [sys.executable, "-u", str(script)]):
            return runner.start()[0]

    def wait_for(self, ready):
        for _ in range(100):
            status = runner.status()
            if ready(status):
                return status
            time.sleep(0.1)
        self.fail(f"never happened: {status}")

    def test_starts_once_shows_its_phase_and_stops(self):
        slow = "import time\nprint('>>> Phase 1/5: fake')\ntime.sleep(30)\n"
        self.assertEqual(self.run_script(slow), 200)
        self.assertEqual(self.run_script(slow), 409)
        self.assertEqual(runner.reset()[0], 409)
        status = self.wait_for(lambda s: s["phase"])
        self.assertEqual((status["state"], status["phase"]), ("running", "Phase 1/5: fake"))
        self.assertEqual(runner.stop()[0], 200)
        self.assertEqual(runner.status()["state"], "stopped")
        self.assertEqual(runner.stop()[0], 409)

    def test_how_a_run_ended_is_reported(self):
        for code, state in ((0, "finished"), (runner.PAUSED, "paused"), (3, "failed")):
            with self.subTest(state):
                self.run_script(f"print('ERROR: why')\nraise SystemExit({code})\n")
                status = self.wait_for(lambda s: s["state"] != "running")
                self.assertEqual((status["state"], status["returncode"]), (state, code))
                self.assertEqual(status["error"], "why")

    def test_reset_clears_the_run_and_its_reports_only(self):
        self.run_script("print('done')\n")
        self.wait_for(lambda s: s["state"] == "finished")
        (self.reports / "results.json").write_text("{}", "utf-8")
        (self.reports / "mine.txt").write_text("keep", "utf-8")
        self.assertIsNotNone(runner.status()["results_mtime"])
        self.assertEqual(runner.reset()[0], 200)
        status = runner.status()
        self.assertEqual((status["state"], status["log"], status["results_mtime"]),
                         ("idle", [], None))
        self.assertEqual([p.name for p in self.reports.iterdir()], ["mine.txt"])

    def test_pause_code_is_the_one_the_backtest_uses(self):
        text = (runner.FOLDER / "backtest.py").read_text("utf-8")
        self.assertIn(str(runner.PAUSED), text)


if __name__ == "__main__":
    unittest.main()
