import json
import sys
import tempfile
import threading
import unittest
import unittest.mock
from datetime import date, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

# Lets this file also be run on its own, not only through unittest discover.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from algo_bot import strategy, tune
from algo_bot.__main__ import BotServer
from algo_bot.broker import BUY, FILLED, PENDING, REJECTED, SELL, Broker, read_options
from algo_bot.engine import Engine
from backtest import runner
from fyers_login import LOCAL_ORIGIN
from fyers_market import IST, Market

DAY = datetime(2026, 12, 28, 9, 15, tzinfo=IST)
OPTION = "NSE:NIFTYTEST"


def stamp(minute):
    """Start time of the candle `minute` minutes after 9:15."""
    return int((DAY + timedelta(minutes=minute)).timestamp())


def candle(minute, close, low=None, high=None, opening=None):
    opening = close if opening is None else opening
    return [stamp(minute), opening, high or max(opening, close),
            low or min(opening, close), close, 0]


# Range 25000 to 25100, so the lines are 25140 and 24960.
RANGE = [candle(m, 25050, low=25000, high=25100) for m in range(30)]
BREAKOUT = RANGE + [candle(30, 25150)]


class FakeBroker:
    def __init__(self):
        self.data, self.index, self.premium = list(BREAKOUT), 25160.0, 100.0
        self.orders_placed, self.book, self.held = [], [], 0
        self.fill = True
        self.fail_history = False
        self.option_data = []
        self.stops = []
        self.fail_stop = False

    def candles(self, day, symbol=None):
        if self.fail_history:
            raise ConnectionError("offline")
        return list(self.option_data if symbol else self.data)

    def prices(self, symbols):
        return {s: (self.premium if s == OPTION else self.index) for s in symbols}

    def load_options(self, day):
        pass

    def option(self, day, strike, kind, expiry):
        return {"symbol": OPTION, "strike": strike, "lot": 65, "expiry": date(2026, 12, 29)}

    def orders(self, symbol, side):
        return [o for o in self.book if o["side"] == side]

    def net_quantity(self, symbol):
        return self.held

    def place(self, symbol, quantity, side):
        self.orders_placed.append((side, quantity))
        order = {"id": str(len(self.orders_placed)), "side": side,
                 "status": FILLED if self.fill else PENDING,
                 "filledQty": quantity if self.fill else 0, "tradedPrice": self.premium}
        self.book.append(order)
        if self.fill:
            self.held += quantity * side
        return order["id"]

    def place_stop(self, symbol, quantity, trigger):
        if self.fail_stop:
            raise ValueError("FYERS: stop refused")
        order = {"id": f"S{len(self.stops) + 1}", "side": SELL, "status": PENDING,
                 "type": 4, "qty": quantity, "stopPrice": trigger, "filledQty": 0}
        self.stops.append((quantity, trigger))
        self.book.append(order)
        return order["id"]

    def fill_stop(self):
        order = next(o for o in self.book if o["id"] == "S1")
        order.update(status=FILLED, filledQty=order["qty"], tradedPrice=order["stopPrice"])
        self.held -= order["qty"]

    def cancel(self, order_id):
        for order in self.book:
            if order["id"] == order_id:
                order["status"] = REJECTED


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(strategy.DEFAULTS)
        self.now = DAY + timedelta(minutes=31, seconds=2)
        self.box = strategy.opening_range(BREAKOUT, self.now, self.settings)

    def signal(self, candles, price=25160):
        return strategy.find_signal(candles, self.box, self.now, self.settings, price)

    def test_range_and_lines(self):
        self.assertEqual((self.box["high"], self.box["low"]), (25100, 25000))
        self.assertEqual((self.box["buy"], self.box["sell"]), (25140, 24960))

    def test_no_range_until_its_last_minute_ends(self):
        early = DAY + timedelta(minutes=29, seconds=30)
        self.assertIsNone(strategy.opening_range(RANGE, early, self.settings))

    def test_buy_has_stop_at_range_low_and_three_times_target(self):
        found = self.signal(BREAKOUT)
        self.assertEqual(found["direction"], "buy")
        self.assertEqual((found["entry"], found["stop"], found["target"]),
                         (25160, 25000, 25640))

    def test_sell_is_mirrored(self):
        found = self.signal(RANGE + [candle(30, 24950)], price=24940)
        self.assertEqual((found["direction"], found["stop"], found["target"]),
                         ("sell", 25100, 24460))

    def test_a_wick_beyond_the_line_is_not_a_signal(self):
        self.assertIsNone(self.signal(RANGE + [candle(30, 25130, high=25200)]))

    def test_wrong_side_stop_is_skipped(self):
        self.assertIsNone(self.signal(BREAKOUT, price=24990))

    def test_stop_wins_when_one_candle_touches_both(self):
        trade = {"direction": "buy", "time": stamp(31), "entry": 25160,
                 "stop": 25000, "target": 25640}
        wide = [candle(32, 25160, low=24990, high=25700)]
        self.assertEqual(strategy.index_exit(trade, wide, 25160, self.now, self.settings),
                         ("stop-loss", 25000))

    def test_target_cannot_be_changed_from_three_times_the_risk(self):
        settings = strategy.clean_settings({**strategy.DEFAULTS, "target_ratio": 1})
        self.assertNotIn("target_ratio", settings)
        self.assertEqual(strategy.target_price("buy", 100, 90), 130)

    def test_settings_are_checked(self):
        for bad in ({"lots": 0}, {"exit_time": "16:00"}, {"buffer_percent": "nan"}):
            with self.assertRaises(ValueError):
                strategy.clean_settings({**strategy.DEFAULTS, **bad})


class EngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = DAY + timedelta(minutes=31, seconds=2)
        self.broker = FakeBroker()
        self.engine = self.start()

    def start(self):
        engine = Engine(self.folder, clock=lambda: self.now)
        engine.broker = self.broker
        return engine

    def later(self, seconds=60):
        self.now += timedelta(seconds=seconds)
        self.engine.tick()

    def trade(self):
        return self.engine.trades[-1]

    def test_paper_trade_to_target_places_no_orders(self):
        self.engine.tick()
        self.assertEqual(self.engine.status(), "buy")
        self.assertEqual((self.trade()["strike"], self.trade()["quantity"]), (25150, 65))
        self.broker.index, self.broker.premium = 25650.0, 350.0
        self.later()
        row = self.engine.snapshot()["trades"][0]
        self.assertEqual((self.engine.status(), row["reason"]), ("exited", "target"))
        self.assertEqual(row["profit"], (350 - 100 - 1.5) * 65)
        self.assertEqual(self.broker.orders_placed, [])

    def test_only_one_trade_a_day_even_after_restart(self):
        self.engine.tick()
        self.broker.index = 24990.0
        self.later()
        self.assertEqual(self.engine.status(), "stopped out")
        self.engine = self.start()
        self.broker.index = 25160.0
        self.later()
        self.assertEqual(len(self.engine.trades), 1)

    def test_late_start_does_not_chase_the_entry(self):
        self.later(300)
        self.assertEqual(self.engine.trades, [])
        self.assertIn("missed", self.engine.message)

    def test_exit_time_closes_the_trade_even_if_history_fails(self):
        self.engine.tick()
        self.broker.fail_history = True
        self.now = DAY.replace(hour=15, minute=15, second=1)
        self.engine.tick()
        self.assertEqual(self.trade()["reason"], "exit time")
        self.assertEqual(self.trade()["state"], "closed")

    def test_live_needs_confirmation_and_no_open_trade(self):
        with self.assertRaisesRegex(ValueError, "confirmation"):
            self.engine.set_mode("live")
        self.engine.tick()
        with self.assertRaisesRegex(ValueError, "open trade"):
            self.engine.set_mode("live", "LIVE")

    def test_paper_only_refuses_live_even_with_confirmation(self):
        import algo_bot.engine as engine_module
        with unittest.mock.patch.object(engine_module, "PAPER_ONLY", True):
            with self.assertRaisesRegex(ValueError, "Paper mode only"):
                self.engine.set_mode("live", "LIVE")
            self.assertEqual(self.engine.mode, "paper")

    def go_live(self):
        self.engine.set_mode("live", "LIVE")
        self.engine.tick()

    def test_live_trade_buys_once_and_sells_once(self):
        self.go_live()
        self.later(1)
        self.broker.index = 24990.0
        for _ in range(5):
            self.later(6)
            self.broker.held = 65  # FYERS positions lagging behind the sell
        self.assertEqual(self.broker.orders_placed, [(BUY, 65), (SELL, 65)])
        self.assertEqual(self.trade()["state"], "closed")

    def test_pending_sell_is_not_repeated(self):
        self.go_live()
        self.later(1)
        self.broker.fill = False
        self.broker.index = 24990.0
        for _ in range(4):
            self.later(6)
        self.assertEqual(self.broker.orders_placed, [(BUY, 65), (SELL, 65)])

    def test_restart_keeps_an_open_live_trade_live(self):
        self.go_live()
        self.later(1)
        self.engine = self.start()
        self.assertEqual(self.engine.mode, "paper")
        self.broker.index = 24990.0
        self.later()  # cancels the resting stop-loss first
        self.later()
        self.assertEqual(self.broker.orders_placed[-1], (SELL, 65))

    def test_unfilled_buy_is_cancelled_at_the_stop(self):
        self.broker.fill = False
        self.go_live()
        self.broker.index = 24990.0
        for _ in range(3):
            self.later(12)
        self.assertEqual(self.trade()["state"], "closed")
        self.assertEqual(self.broker.orders_placed, [(BUY, 65)])
        self.assertEqual(self.engine.snapshot()["total"], 0)


class SafetyTests(EngineTests.__base__):
    setUp, start, later = EngineTests.setUp, EngineTests.start, EngineTests.later
    trade, go_live = EngineTests.trade, EngineTests.go_live

    def open_live(self):
        self.go_live()
        self.later(1)
        self.assertEqual(self.broker.stops, [(65, 23.1)])  # about 5000 rupees below 100

    def stop_status(self):
        return next(o for o in self.broker.book if o["id"] == "S1")["status"]

    def sells(self):
        return [o for o in self.broker.orders_placed if o[0] == SELL]

    def test_paper_mode_places_no_stop_order(self):
        self.engine.tick()
        self.later()
        self.assertEqual(self.broker.stops, [])

    def test_stop_is_placed_once_even_after_restart(self):
        self.open_live()
        self.engine = self.start()
        self.later(30)
        self.assertEqual(len(self.broker.stops), 1)

    def test_stop_is_cancelled_before_the_bot_sells(self):
        self.open_live()
        self.broker.index = 25650.0  # target
        for _ in range(4):
            self.later(6)
        self.assertNotEqual(self.stop_status(), PENDING)
        self.assertEqual(self.sells(), [(SELL, 65)])
        self.assertEqual(self.trade()["state"], "closed")

    def test_filled_exchange_stop_is_not_sold_again(self):
        self.open_live()
        self.broker.fill_stop()
        for _ in range(3):
            self.later(16)
        self.assertEqual(self.sells(), [])
        self.assertEqual((self.trade()["state"], self.trade()["reason"], self.trade()["option_exit"]),
                         ("closed", "exchange stop-loss", 23.1))
        self.assertEqual(self.engine.status(), "stopped out")

    def test_stop_filled_as_the_bot_exits_is_not_sold_again(self):
        self.open_live()
        self.broker.fill_stop()
        self.broker.index = 24990.0
        for _ in range(3):
            self.later(6)
        self.assertEqual(self.sells(), [])
        self.assertEqual(self.trade()["option_exit"], 23.1)

    def test_selling_by_hand_cancels_the_resting_stop(self):
        self.open_live()
        self.broker.held = 0
        self.trade()["sent"] -= 60  # positions are trusted only after half a minute
        for _ in range(4):
            self.later(16)
        self.assertNotEqual(self.stop_status(), PENDING)
        self.assertEqual(self.sells(), [])
        self.assertEqual(self.trade()["state"], "closed")

    def test_refused_stop_warns_and_bot_still_exits(self):
        self.broker.fail_stop = True
        self.go_live()
        self.later(1)
        self.assertIn("stop-loss", self.engine.snapshot()["warning"])
        self.broker.index = 24990.0
        for _ in range(4):
            self.later(6)
        self.assertEqual(self.sells(), [(SELL, 65)])

    def test_loss_limit_exits_a_paper_trade(self):
        self.engine.tick()
        self.broker.premium = 20.0
        self.later()
        self.assertEqual((self.trade()["reason"], self.trade()["state"]), ("loss limit", "closed"))

    def test_loss_limit_is_checked(self):
        with self.assertRaises(ValueError):
            strategy.clean_settings({**strategy.DEFAULTS, "max_loss": 0})


class RunConditionTests(EngineTests.__base__):
    setUp, start = EngineTests.setUp, EngineTests.start

    def test_candles_are_not_current_after_market_hours(self):
        self.engine.tick()
        rows = {c["label"]: c["ok"] for c in self.engine._conditions(DAY.replace(hour=21, minute=20))}
        self.assertFalse(rows["Candles up to date"])
        self.assertFalse(rows["Market hours (9:15 to 15:30 IST)"])


class CandleTimingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = DAY + timedelta(minutes=30, seconds=59)
        self.broker = FakeBroker()
        self.downloads = 0

        def candles(day, symbol=None):
            self.downloads += 1
            return list(self.broker.data)
        self.broker.candles = candles
        self.engine = Engine(Path(folder.name), clock=lambda: self.now)
        self.engine.broker = self.broker

    def later(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.engine.tick()

    def test_a_half_made_candle_is_not_a_signal(self):
        # At 9:45:59 the candle is above the line; it closes back inside.
        self.broker.data = RANGE + [candle(30, 25150)]
        self.engine.tick()
        self.broker.fail_history = True
        self.broker.candles = lambda day: (_ for _ in ()).throw(ConnectionError("offline"))
        self.later(2)
        self.assertEqual(self.engine.trades, [])

    def test_a_day_without_candles_is_not_asked_for_constantly(self):
        self.broker.data = []
        for _ in range(30):
            self.later(2)
        self.assertLessEqual(self.downloads, 3)


class SlowFyersTests(unittest.TestCase):
    """The dashboard must not wait while the bot waits on FYERS."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.waiting, self.answer = threading.Event(), threading.Event()
        self.broker = FakeBroker()
        self.engine = Engine(
            Path(folder.name), clock=lambda: DAY + timedelta(minutes=31, seconds=2))
        self.engine.broker = self.broker

    def hold(self, name):
        """Make one broker call hang until the test lets it answer."""
        real = getattr(self.broker, name)

        def slow(*args):
            self.waiting.set()
            self.answer.wait(5)
            return real(*args)
        setattr(self.broker, name, slow)

    def while_waiting(self, action):
        ticking = threading.Thread(target=self.engine.tick)
        ticking.start()
        self.assertTrue(self.waiting.wait(5))
        other = threading.Thread(target=action)
        other.start()
        other.join(2)
        finished = not other.is_alive()
        self.answer.set()
        ticking.join(5)
        self.assertTrue(finished, "blocked while waiting on FYERS")

    def test_screen_and_exit_button_answer_during_a_slow_call(self):
        self.engine.tick()
        self.hold("prices")
        self.while_waiting(lambda: (self.engine.snapshot(), self.engine.exit_now()))
        self.assertEqual(self.engine.trades[0]["reason"], "manual exit")
        self.assertEqual(self.engine.trades[0]["state"], "closed")

    def test_screen_answers_while_an_order_is_being_sent(self):
        self.engine.set_mode("live", "LIVE")
        self.hold("place")
        self.while_waiting(self.engine.snapshot)
        self.assertEqual(self.broker.orders_placed, [(BUY, 65)])

    def test_settings_saved_during_an_entry_are_used(self):
        self.hold("option")
        self.while_waiting(
            lambda: self.engine.change_settings({**strategy.DEFAULTS, "lots": 2}))
        self.assertEqual(self.engine.trades, [])
        self.engine.tick()
        self.assertEqual(self.engine.trades[0]["quantity"], 130)


class OvernightTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = DAY + timedelta(minutes=31, seconds=2)
        self.broker = FakeBroker()

    def next_day(self, mode="paper"):
        engine = Engine(self.folder, clock=lambda: self.now)
        engine.broker = self.broker
        if mode == "live":
            engine.set_mode("live", "LIVE")
        engine.tick()
        self.now += timedelta(days=1)
        engine = Engine(self.folder, clock=lambda: self.now)
        engine.broker = self.broker
        return engine

    def saved(self):
        return json.loads((self.folder / "trades-2026-12-28.json").read_text())[0]

    def test_paper_trade_gets_the_result_from_its_own_day(self):
        engine = self.next_day()
        self.broker.data = BREAKOUT + [candle(35, 25650)]
        self.broker.option_data = [candle(35, 340)]
        engine.tick()
        trade = self.saved()
        self.assertEqual((trade["state"], trade["reason"]), ("closed", "target"))
        self.assertEqual((trade["index_exit"], trade["option_exit"]), (25640, 340))
        self.assertIn("2026-12-28", engine.snapshot()["notice"])

    def test_without_a_touch_it_closes_at_the_exit_time(self):
        engine = self.next_day()
        self.broker.option_data = [candle(360, 120, opening=110)]  # 15:15
        engine.tick()
        trade = self.saved()
        self.assertEqual((trade["reason"], trade["option_exit"]), ("exit time", 110))

    def test_missing_option_history_still_closes(self):
        engine = self.next_day()
        engine.tick()
        self.assertEqual(self.saved()["state"], "closed")
        self.assertIsNone(self.saved()["option_exit"])

    def test_a_failed_download_is_tried_again(self):
        engine = self.next_day()
        self.broker.fail_history = True
        engine.tick()
        self.assertEqual(self.saved()["state"], "open")
        self.broker.fail_history = False
        self.now += timedelta(seconds=61)
        engine.tick()
        self.assertEqual(self.saved()["state"], "closed")

    def test_old_live_trade_sends_no_order(self):
        engine = self.next_day("live")
        engine.tick()
        self.assertEqual(self.broker.orders_placed, [(BUY, 65)])
        self.assertEqual(self.saved()["reason"], "left open")
        self.assertIn("Check your positions", engine.notice)


class FyersDataTests(unittest.TestCase):
    ROW = ("1,NIFTY 29 Dec 26 25150 CE,14,65,0.05,,0915,2026-12-24,1798538400,"
           "NSE:NIFTY26DEC25150CE,10,11,1,NIFTY,26000,25150.0,CE,101,None,0,0.0")

    def test_reads_the_symbol_file(self):
        self.assertEqual(read_options(self.ROW), [{
            "symbol": "NSE:NIFTY26DEC25150CE", "lot": 65, "expiry": date(2026, 12, 29),
            "strike": 25150, "type": "CE"}])

    def test_picks_this_week_or_next(self):
        broker = Broker(Market(SimpleNamespace()))
        broker.options_day = DAY.date()
        broker.options = [{"expiry": date(2026, 12, d), "strike": 25150, "type": "CE",
                           "symbol": str(d), "lot": 65} for d in (31, 29)]
        for choice, symbol in (("current", "29"), ("next", "31")):
            self.assertEqual(
                broker.option(DAY.date(), 25150, "CE", choice)["symbol"], symbol)

    def test_positions_is_called_without_data(self):
        class Client:
            def positions(self):
                return {"s": "ok", "netPositions": [
                    {"symbol": "A", "netQty": 65, "productType": "INTRADAY"}]}
        self.assertEqual(Broker(Market(Client())).net_quantity("A"), 65)


def past_days(count, after, end=None):
    """`count` days that break out upwards, move to `after`, then close at `end`."""
    days = []
    for d in range(count):
        last = [candle(33, end, opening=end)] if end else []
        for c in BREAKOUT + [candle(31, 25160), candle(32, after, opening=25160)] + last:
            days.append([c[0] + d * 86400, *c[1:]])
    return days


class TuneTests(unittest.TestCase):
    CURRENT = dict(strategy.DEFAULTS)
    # A 50 point stop puts the 1:3 target 150 points away.
    NEAR_TARGET = {**strategy.DEFAULTS, "stop_type": "points", "stop_points": 50.0}

    def run_tune(self, candles):
        return tune.tune(candles, self.CURRENT, [self.NEAR_TARGET])

    def test_a_day_is_scored_like_the_live_rules(self):
        # Entry 25160, stop 25110, so the 1:3 target is 25310.
        self.assertEqual(tune.day_points(past_days(1, 25400), self.NEAR_TARGET), 148.5)
        self.assertEqual(tune.day_points(past_days(1, 24900), self.NEAR_TARGET), -51.5)

    def test_exit_time_uses_the_price_then(self):
        self.assertEqual(tune.day_points(past_days(1, 25200), self.CURRENT), 38.5)

    def test_recommends_what_also_works_on_recent_days(self):
        # The near target is reached, then the price falls back.
        result = self.run_tune(past_days(60, 25400, end=25100))
        self.assertEqual(result["recommended"]["stop_type"], "points")
        self.assertEqual(result["current"]["settings"], self.CURRENT)

    def test_no_recommendation_when_recent_days_lose(self):
        older = past_days(42, 25400, end=25100)
        recent = [[c[0] + 42 * 86400, *c[1:]] for c in past_days(18, 24900)]
        result = self.run_tune(older + recent)
        self.assertIsNone(result["recommended"])
        self.assertIn("No recommendation", result["verdict"])

    def test_too_few_trades_are_not_ranked(self):
        self.assertEqual(self.run_tune(past_days(20, 25400))["best"], [])

    def test_every_combination_is_a_valid_setting(self):
        for settings in tune.combinations(self.CURRENT):
            strategy.clean_settings(settings)


class BotServerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        service = SimpleNamespace(market=None)
        self.server = BotServer(("127.0.0.1", 0), service, Engine(Path(folder.name)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, origin=LOCAL_ORIGIN):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={
            "Host": LOCAL_ORIGIN.removeprefix("http://"), "Origin": origin,
            "Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, response.read()

    def test_pages_and_state(self):
        for path in ("/", "/dashboard", "/bot.js", "/bot.css", "/icon.svg"):
            self.assertEqual(self.request("GET", path)[0], 200, path)
        self.assertEqual(json.loads(self.request("GET", "/api/state")[1])["mode"], "paper")
        self.assertEqual(self.request("GET", "/algo_bot/engine.py")[0], 404)

    def test_market_dashboard_is_served_beside_the_bot(self):
        status, body = self.request("GET", "/market")
        self.assertEqual(status, 200)
        self.assertIn(b"dashboard.js", body)
        self.assertIn(b"bot.js", self.request("GET", "/dashboard")[1])

    def test_state_has_run_condition_and_strike(self):
        state = json.loads(self.request("GET", "/api/state")[1])
        labels = [c["label"] for c in state["conditions"]]
        self.assertIn("Logged in to FYERS", labels)
        self.assertFalse(state["conditions"][0]["ok"])
        self.assertIsNone(state["atm"])

    def test_only_listed_backtest_reports_are_served(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "results.json").write_text('{"metrics": {}}')
            (Path(folder) / "secret.txt").write_text("no")
            with unittest.mock.patch.object(runner, "REPORT_DIR", Path(folder)):
                self.assertEqual(self.request("GET", "/ema/reports/results.json"),
                                 (200, b'{"metrics": {}}'))
                for name in ("secret.txt", "../run.log", "summary.txt"):
                    self.assertEqual(self.request("GET", f"/ema/reports/{name}")[0], 404, name)

    def test_backtest_needs_a_login_and_the_right_origin(self):
        self.assertEqual(self.request("POST", "/api/ema/start", {})[0], 400)
        self.assertEqual(
            self.request("POST", "/api/ema/start", {}, origin="https://evil.example")[0], 403)
        self.assertEqual(self.request("POST", "/api/ema/stop", {})[0], 409)

    def test_tuning_needs_a_login(self):
        status, body = self.request("POST", "/api/tune", {})
        self.assertEqual(status, 400)
        self.assertIn("Log in", json.loads(body)["error"])

    def test_live_switch_is_protected(self):
        body = {"mode": "live", "confirm": "LIVE"}
        self.assertEqual(
            self.request("POST", "/api/mode", body, origin="https://evil.example")[0], 403)
        self.assertEqual(self.request("POST", "/api/mode", body)[0], 400)  # not logged in


if __name__ == "__main__":
    unittest.main()
