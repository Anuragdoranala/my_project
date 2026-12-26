import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

# Lets this file also be run on its own, not only through unittest discover.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from algo_bot import ema, strategy
from algo_bot.broker import BUY, SELL, live_entry
from algo_bot.engine import Engine
from tests.test_algo_bot import DAY, FakeBroker, stamp

RULE = ema.rules(strategy.DEFAULTS)


def flat_minutes(prices, start=0):
    """Five 1-minute candles at each price."""
    return [[stamp(start + i * 5 + m), p, p, p, p, 0]
            for i, p in enumerate(prices) for m in range(5)]


def past_days(price=25000.0, count=8):
    """Earlier 5-minute candles drifting down, so EMA 9 < EMA 21 < EMA 50."""
    rows = []
    for day in range(count, 0, -1):
        for i in range(75):
            price -= 0.5
            rows.append([stamp(i * 5) - day * 86400, price, price, price, price, 0])
    return rows


PAST = past_days()
LOW = PAST[-1][4]
# Low until 10:00, then a jump: the candle closing at 10:05 confirms a buy.
MORNING = [LOW - 1] * 9
JUMP = LOW + 100


class EmaBroker(FakeBroker):
    def __init__(self):
        super().__init__()
        self.data, self.index = flat_minutes(MORNING + [JUMP]), JUMP
        self.past, self.asked = PAST, 0

    def history(self, first, last):
        self.asked += 1
        return list(self.past)


class RuleTests(unittest.TestCase):
    def rows(self, *items):
        """(minute, close, trend, cross) as rows."""
        return [{"time": stamp(m), "close": c, "trend": t, "cross": x, "candle": [0] * 5}
                for m, c, t, x in items]

    def follow(self, *items, trades=()):
        return ema.follow(self.rows(*items), DAY, strategy.DEFAULTS, list(trades))

    def test_average_starts_from_the_first_close(self):
        self.assertEqual(ema.averages([10, 20], 9), [10, 12])

    def test_unfinished_and_half_downloaded_candles_are_left_out(self):
        minutes = flat_minutes([100, 101])
        self.assertEqual(len(ema.five_minutes(minutes, stamp(10) - 1)), 1)
        self.assertEqual(len(ema.five_minutes(minutes, stamp(10))), 2)
        self.assertEqual(len(ema.five_minutes(minutes[:-1], stamp(10))), 1)

    def test_five_minute_candle_is_built_correctly(self):
        minutes = [[stamp(m), 100 + m, 110 + m, 90 - m, 101 + m, 0] for m in range(5)]
        self.assertEqual(ema.five_minutes(minutes, stamp(5)), [[stamp(0), 100, 114, 86, 105]])

    def test_confirmed_signal_is_stamped_with_the_candle_close(self):
        found = self.follow((60, 110, 100, "buy"))["signals"]
        self.assertEqual([(s["direction"], s["time"]) for s in found], [("buy", stamp(65))])

    def test_wrong_side_of_ema50_waits_then_confirms(self):
        waiting = self.follow((60, 90, 100, "buy"))
        self.assertEqual((waiting["signals"], waiting["pending"]), ([], "buy"))
        done = self.follow((60, 90, 100, "buy"), (65, 101, 100, None))
        self.assertEqual(done["signals"][0]["time"], stamp(70))

    def test_opposite_crossover_cancels_a_waiting_signal(self):
        found = self.follow((60, 90, 100, "buy"), (65, 110, 100, "sell"), (70, 110, 100, None))
        self.assertEqual((found["signals"], found["pending"]), ([], "sell"))

    def test_signals_outside_the_entry_window_are_dropped(self):
        self.assertEqual(self.follow((35, 110, 100, "buy"), (50, 111, 100, None))["signals"], [])
        self.assertEqual(self.follow((315, 110, 100, "buy"))["signals"], [])  # closes 14:35
        self.assertEqual(len(self.follow((310, 110, 100, "buy"))["signals"]), 1)  # 14:30

    def test_crossover_while_a_trade_is_open_is_ignored(self):
        held = {"time": stamp(50), "state": "open"}
        self.assertEqual(self.follow((60, 110, 100, "buy"), trades=[held])["signals"], [])
        held.update(state="closed", exit_signal=stamp(65), exit_time=stamp(65) + 4)
        self.assertEqual(len(self.follow((60, 110, 100, "buy"), trades=[held])["signals"]), 1)

    def test_stop_moves_to_breakeven_then_trails(self):
        for peak, expected in ((100, (70, "stop-loss")), (129, (70, "stop-loss")),
                               (130, (100, "breakeven stop")), (135, (125, "trailing stop")),
                               (200, (190, "trailing stop"))):
            level, reason = ema.premium_stop(100, peak, RULE)
            self.assertEqual((round(level, 6), reason), expected, peak)

    def test_lots_fit_the_loss_left(self):
        self.assertEqual(ema.lots_for(100, 65, 10, 5000, 30), 2)  # 1950 a lot
        self.assertEqual(ema.lots_for(100, 65, 1, 5000, 30), 1)
        self.assertEqual(ema.lots_for(100, 65, 10, 1900, 30), 0)

    def test_settings_are_checked(self):
        for bad in ({"strategy": "x"}, {"ema_start": "15:00"}, {"ema_stop": 0},
                    {"ema_stop": "nan"}, {"ema_max_trades": 0}, {"ema_breakeven": 40},
                    {"ema_trail_gap": 36}, {"ema_exit_time": "15:26"}):
            with self.assertRaises(ValueError, msg=bad):
                strategy.clean_settings({**strategy.DEFAULTS, **bad})

    def test_past_check_counts_points_after_cost(self):
        today = [[stamp(i * 5), p, p, p, p, 0] for i, p in enumerate(
            MORNING + [JUMP] + [JUMP + 50] * 65)]
        result = ema.past_check(PAST + today, strategy.DEFAULTS)
        # In at the open after 10:05 (JUMP + 50), out at the same price.
        self.assertEqual((result["trades"], result["points"]), (1, -1.5))
        self.assertIn("LOST", result["verdict"])


class EmaEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = DAY + timedelta(minutes=50, seconds=2)
        self.broker = EmaBroker()
        self.engine = self.start()
        self.engine.change_settings({"strategy": "ema"})

    def start(self):
        engine = Engine(self.folder, clock=lambda: self.now)
        engine.broker = self.broker
        return engine

    def later(self, seconds=2):
        self.now += timedelta(seconds=seconds)
        self.engine.tick()

    def trade(self):
        return self.engine.trades[-1]

    def to_candle(self, prices, seconds=2):
        """Move to just after the close of the last of `prices`."""
        self.broker.data = flat_minutes(prices)
        self.broker.index = prices[-1]
        self.now = DAY + timedelta(minutes=5 * len(prices), seconds=seconds)
        self.engine.tick()

    def test_buys_a_call_on_a_confirmed_crossover(self):
        self.engine.tick()
        trade = self.trade()
        self.assertEqual((trade["direction"], trade["type"], trade["quantity"]), ("buy", "CE", 65))
        self.assertEqual(trade["strike"], strategy.atm_strike(JUMP))
        self.assertEqual(self.broker.orders_placed, [])
        self.assertEqual(self.engine.snapshot()["cross"]["used"], 1)

    def test_strategy_choice_is_remembered_and_orb_does_not_trade(self):
        self.engine = self.start()
        self.assertEqual(self.engine.settings["strategy"], "ema")
        self.engine.tick()
        self.assertEqual({t["strategy"] for t in self.engine.trades}, {"ema"})

    def test_a_late_start_does_not_chase(self):
        self.later(60)
        self.assertEqual(self.engine.trades, [])
        self.assertIn("missed", self.engine.message)

    def test_first_stop_breakeven_and_trailing_stop(self):
        for prices, reason in (((100, 69), "stop-loss"), ((100, 131, 99), "breakeven stop"),
                               ((100, 160, 151, 149), "trailing stop")):
            with self.subTest(reason):
                self.setUp()
                for price in prices:
                    self.broker.premium = price
                    self.later()
                self.assertEqual((self.trade()["state"], self.trade()["reason"]),
                                 ("closed", reason))

    def test_opposite_crossover_exits_and_buys_the_put(self):
        self.engine.tick()
        self.to_candle(MORNING + [JUMP, LOW - 300])
        self.assertEqual(self.trade()["reason"], "opposite crossover")
        self.later()
        self.assertEqual([t["type"] for t in self.engine.trades], ["CE", "PE"])

    def test_opposite_crossover_is_ignored_once_trailing(self):
        self.engine.tick()
        self.broker.premium = 160
        self.later()
        self.to_candle(MORNING + [JUMP, LOW - 300])
        self.assertEqual((len(self.engine.trades), self.trade()["state"]), (1, "open"))

    def test_exit_time(self):
        self.engine.tick()
        self.now = DAY.replace(hour=15, minute=10, second=1)
        self.engine.tick()
        self.assertEqual((self.trade()["state"], self.trade()["reason"]), ("closed", "exit time"))

    def test_restart_keeps_the_highest_price(self):
        self.engine.tick()
        self.broker.premium = 160
        self.later()
        self.engine = self.start()
        self.broker.premium = 149
        self.later()
        self.assertEqual(self.trade()["reason"], "trailing stop")

    def test_trade_limit(self):
        self.engine.change_settings({"ema_max_trades": 1})
        self.engine.tick()
        self.to_candle(MORNING + [JUMP, LOW - 300])
        self.later()
        self.assertEqual(len(self.engine.trades), 1)
        self.assertIn("are used", self.engine.message)

    def test_losses_count_towards_the_daily_limit(self):
        self.engine.change_settings({"max_loss": 3000})
        self.engine.tick()
        self.broker.premium = 69
        self.later()  # loses about 2100 rupees
        self.broker.premium = 100
        self.to_candle(MORNING + [JUMP, LOW - 300])
        self.assertEqual(len(self.engine.trades), 1)
        self.assertIn("skipped", self.engine.message)

    def test_strategy_is_locked_while_a_trade_is_open(self):
        self.engine.tick()
        with self.assertRaisesRegex(ValueError, "open trade"):
            self.engine.change_settings({"strategy": "orb"})
        self.engine.change_settings({"lots": 2})

    def test_missing_history_stops_entries_and_is_not_asked_constantly(self):
        self.broker.past = []
        for _ in range(10):
            self.later()
        self.assertEqual((self.engine.trades, self.broker.asked), ([], 1))
        self.assertIn("EMA history", self.engine.error)

    def test_live_stop_order_rests_at_the_ema_stop(self):
        self.engine.set_mode("live", "LIVE")
        self.engine.tick()
        self.later()
        self.assertEqual(self.broker.stops, [(65, 70.0)])
        self.broker.premium = 65
        for _ in range(4):
            self.later(6)
        self.assertEqual(self.broker.orders_placed, [(BUY, 65), (SELL, 65)])
        self.assertEqual(self.trade()["state"], "closed")

    def test_second_live_trade_in_the_same_option(self):
        self.engine.set_mode("live", "LIVE")
        self.engine.tick()
        self.later()
        self.to_candle(MORNING + [JUMP, LOW - 300])
        for _ in range(4):
            self.later(4)
        self.assertEqual([t["state"] for t in self.engine.trades], ["closed", "open"])
        self.later(300)
        self.now = DAY.replace(hour=15, minute=10, second=1)
        for _ in range(4):
            self.later(6)
        self.assertEqual(self.trade()["state"], "closed")
        self.assertEqual((self.broker.held, len(self.broker.orders_placed)), (0, 4))

    def test_an_earlier_order_is_not_taken_for_a_lost_one(self):
        self.broker.place("X", 65, BUY)
        self.broker.held = 0
        trade = {"symbol": "X", "state": "sending", "sent": 0, "quantity": 65,
                 "earlier_orders": ["1"]}
        live_entry(self.broker, trade)
        self.assertEqual((trade["state"], trade["reason"]), ("closed", "order failed"))

    def test_paper_trade_left_overnight_is_settled_from_option_candles(self):
        self.engine.tick()
        self.broker.option_data = [[stamp(50), 100, 101, 99, 100, 0],
                                   [stamp(51), 100, 160, 100, 155, 0],
                                   [stamp(52), 155, 156, 140, 141, 0]]
        self.now += timedelta(days=1)
        self.engine.tick()
        saved = self.engine._load("trades-2026-12-28.json")[0]
        self.assertEqual((saved["reason"], saved["option_exit"], saved["exit_time"]),
                         ("trailing stop", 150, stamp(52)))

    def test_weekend_is_not_market_hours(self):
        self.broker.data = []
        self.now = datetime(2026, 12, 26, 11, 0, tzinfo=DAY.tzinfo)
        self.engine.tick()
        rows = {c["label"]: c["ok"] for c in self.engine.snapshot()["conditions"]}
        self.assertFalse(rows["Market hours (9:15 to 15:30 IST)"])
        self.assertTrue(rows["EMA history loaded"])
        self.assertTrue(self.engine.snapshot()["cross"]["chart"])


if __name__ == "__main__":
    unittest.main()
