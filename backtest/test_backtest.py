"""Synthetic-data tests for backtest.py. Run from the project folder:

    .venv\\Scripts\\python.exe -m unittest discover -s backtest -p "test_*.py"
"""
import unittest
from datetime import date

import numpy as np
import pandas as pd

import backtest as bt

D = bt.date_to_day(date(2026, 3, 2))  # a Monday inside the window
EXP = bt.expiry_day_no(D)  # its weekly expiry, Tuesday 3 Mar 2026


def T(hh, mm):
    return bt.day_epoch(D, hh * 3600 + mm * 60)


def series(rows):
    """rows: list of (ts, o, h, l, c)."""
    a = np.array(rows, dtype=float)
    return bt.OptionSeries(ts=a[:, 0].astype(np.int64), o=a[:, 1], h=a[:, 2], l=a[:, 3], c=a[:, 4])


def minute_bars(start, end, o=100, h=100, l=100, c=100):
    return [(t, o, h, l, c) for t in range(start, end + 60, 60)]


def sig_from(candles):
    """candles: list of (start_hhmm, close, e50, cu, cd) on day D, 5-minute spacing."""
    ts = np.array([T(h, m) for h, m, *_ in candles], dtype=np.int64)
    return {
        "ts": ts,
        "close": np.array([c[2] for c in candles], dtype=float),
        "e50": np.array([c[3] for c in candles], dtype=float),
        "cu": np.array([c[4] for c in candles], dtype=bool),
        "cd": np.array([c[5] for c in candles], dtype=bool),
        "day": bt.day_no(ts),
    }


def candle_grid(overrides=None, close=22525.0, e50=22000.0):
    """Full day of 5-minute candles 09:15..15:25 with no crossovers unless overridden."""
    overrides = overrides or {}
    rows = []
    h, m = 9, 15
    while (h, m) <= (15, 25):
        cu, cd, cl, e = overrides.get((h, m), (False, False, close, e50))
        rows.append((h, m, cl, e, cu, cd))
        m += 5
        if m == 60:
            h, m = h + 1, 0
    return rows


class EmaAndStrikeTests(unittest.TestCase):
    def test_atm_rounds_to_nearest_50_with_half_up(self):
        self.assertEqual(bt.atm_strike(22525.0), 22550)
        self.assertEqual(bt.atm_strike(22524.99), 22500)
        self.assertEqual(bt.atm_strike(22500.0), 22500)

    def test_sizing_caps_at_10_and_skips_below_1(self):
        # 0.30 x 100 x 65 = 1950 -> floor(10000 / 1950) = 5 lots
        self.assertEqual(min(bt.MAX_LOTS, int(10000 // (0.30 * 100 * 65))), 5)
        # premium 600 -> 11700 per lot at 30% -> 0 lots -> skipped
        self.assertLess(int(10000 // (0.30 * 600 * 65)), 1)

    def test_crossover_fires_once_on_rising_ema9_over_ema21(self):
        n = 120
        # 60 candles from 09:15 stay inside the 09:15-15:29 session
        closes = np.concatenate([np.linspace(100, 80, 20), np.linspace(80, 120, 20), np.linspace(120, 90, 20)])
        n = len(closes)
        ts = np.array([T(9, 15) + 300 * k for k in range(n)], dtype=np.int64)
        spot = pd.DataFrame({"timestamp": ts, "open": closes, "high": closes + 0.1,
                             "low": closes - 0.1, "close": closes, "volume": np.arange(n) + 1.0})
        sig = bt.prepare_signals(spot)
        self.assertEqual(int(sig["cu"].sum()), 1)
        self.assertEqual(int(sig["cd"].sum()), 1)
        self.assertLess(np.argmax(sig["cu"]), np.argmax(sig["cd"]))  # down, up, then down again

    def test_expiry_is_the_tuesday_of_the_trading_week(self):
        mon = bt.date_to_day(date(2026, 3, 2))
        tue = bt.date_to_day(date(2026, 3, 3))
        wed = bt.date_to_day(date(2026, 3, 4))
        self.assertEqual(bt.expiry_day_no(mon), tue)
        self.assertEqual(bt.expiry_day_no(tue), tue)  # expiry day trades that expiry
        self.assertEqual(bt.expiry_day_no(wed), bt.date_to_day(date(2026, 3, 10)))

    def test_contract_symbols_parse_strike_and_side(self):
        self.assertEqual(bt.contract_strike("NSE:NIFTY2680418500CE"), 18500)  # weekly, 4 Aug 2026
        self.assertEqual(bt.contract_strike("NSE:NIFTY26AUG18000CE"), 18000)  # monthly naming
        self.assertEqual(bt.contract_strike("NSE:NIFTY2631022000PE"), 22000)
        self.assertEqual(bt.contract_side("NSE:NIFTY26AUG18000CE"), "CALL")
        self.assertEqual(bt.contract_side("NSE:NIFTY26AUG18000PE"), "PUT")

    def test_expiry_lookup_uses_next_listed_expiry(self):
        lookup = bt.make_expiry_lookup([date(2026, 3, 2), date(2026, 3, 10)])
        self.assertEqual(lookup(bt.date_to_day(date(2026, 3, 2))), bt.date_to_day(date(2026, 3, 2)))
        self.assertEqual(lookup(bt.date_to_day(date(2026, 3, 3))), bt.date_to_day(date(2026, 3, 10)))
        self.assertIsNone(lookup(bt.date_to_day(date(2026, 3, 11))))

    def test_charges_match_the_spec_formula(self):
        buy, sell = 32662.5, 32337.5
        expected = (40 + 0.001 * sell + 0.00003503 * (buy + sell) + 0.000001 * (buy + sell)
                    + 0.00003 * buy + 0.18 * (40 + 0.00003503 * (buy + sell) + 0.000001 * (buy + sell)))
        self.assertAlmostEqual(bt.charges(buy, sell)["total"], expected, places=6)


class EngineTests(unittest.TestCase):
    def test_square_off_at_310_fills_at_open_with_slippage(self):
        # CALL signal at the 10:00 close, quoted open 100, strike 22550, flat premium
        sig = sig_from(candle_grid({(9, 55): (True, False, 22525.0, 22000.0)}))
        panel = {("CALL", 22550, EXP): series(minute_bars(T(10, 0), T(15, 10)))}
        b = bt.Backtester(panel).run(sig)
        self.assertEqual(len(b.trades), 1)
        tr = b.trades[0]
        self.assertEqual(tr["exit_reason"], "square-off-3:10")
        self.assertEqual(tr["lots"], 5)
        self.assertAlmostEqual(tr["entry_premium"], 100.5, places=6)
        self.assertAlmostEqual(tr["exit_premium"], 99.5, places=6)
        self.assertEqual(b.noise["confirmed_inside_window"], 1)

    def test_trailing_stop_is_not_reversed_and_fills_at_trail_level(self):
        e = 100.5  # fill
        sig = sig_from(candle_grid({
            (9, 55): (True, False, 22525.0, 22000.0),  # CALL entry at 10:00
            (10, 0): (False, True, 22525.0, 22000.0),  # opposite cross on the 10:05 close, trailing active
        }))
        bars = [
            (T(10, 0), 100, 100, 100, 100),
            (T(10, 1), 100, 140, 100, 139),  # HWM -> 140, trailing active (>= 135.675)
            (T(10, 5), 138, 139, 137, 138),  # reverse candidate, ignored: trailing active
            (T(10, 7), 135, 136, 128, 130),  # low 128 breaches trail 140 - 10.05 = 129.95, gap-free
        ]
        b = bt.Backtester({("CALL", 22550, EXP): series(bars)}).run(sig)
        self.assertEqual(len(b.trades), 1)
        tr = b.trades[0]
        self.assertEqual(tr["exit_reason"], "trailing-stop")
        self.assertAlmostEqual(tr["reference_exit_premium"], 140 - 0.10 * e, places=6)
        self.assertLess(tr["reference_exit_premium"], 140)  # never fills at the peak
        self.assertEqual(b.noise["ignored_in_position"], 1)

    def test_reverse_crossover_exits_then_flips_to_put(self):
        sig = sig_from(candle_grid({
            (9, 55): (True, False, 22525.0, 22000.0),   # CALL at 10:00
            (10, 0): (False, True, 22525.0, 22600.0),   # opposite cross at 10:05, close < EMA50 -> PUT now
        }))
        call = [(T(10, 0), 100, 105, 100, 104), (T(10, 5), 102, 103, 101, 102)] + \
               [(t, 102, 102, 102, 102) for t in range(T(10, 10), T(15, 10) + 60, 60)]
        put = [(t, 50, 50, 50, 50) for t in range(T(10, 5), T(15, 10) + 60, 60)]
        b = bt.Backtester({("CALL", 22550, EXP): series(call), ("PUT", 22550, EXP): series(put)}).run(sig)
        self.assertEqual(len(b.trades), 2)
        first, second = b.trades
        self.assertEqual(first["exit_reason"], "reverse-crossover")
        self.assertAlmostEqual(first["reference_exit_premium"], 102.0, places=6)
        self.assertEqual(first["direction"], "CALL")
        self.assertEqual(second["direction"], "PUT")
        self.assertEqual(second["exit_reason"], "square-off-3:10")
        self.assertEqual(second["lots"], 10)

    def test_gap_below_stop_fills_at_open(self):
        sig = sig_from(candle_grid({(9, 55): (True, False, 22525.0, 22000.0)}))
        bars = [(T(10, 0), 100, 100, 100, 100), (T(10, 1), 60, 61, 59, 60)]  # opens below 70.35
        bars += [(t, 60, 60, 60, 60) for t in range(T(10, 2), T(15, 10) + 60, 60)]
        b = bt.Backtester({("CALL", 22550, EXP): series(bars)}).run(sig)
        tr = b.trades[0]
        self.assertEqual(tr["exit_reason"], "initial-stop")
        self.assertAlmostEqual(tr["reference_exit_premium"], 60.0, places=6)

    def test_signal_outside_entry_window_is_discarded(self):
        # cross at the 09:50 candle (close 09:55): before 10:00, so discarded
        sig = sig_from(candle_grid({(9, 50): (True, False, 22525.0, 22000.0)}))
        b = bt.Backtester({}).run(sig)
        self.assertEqual(b.trades, [])
        self.assertEqual(b.noise["confirmed_outside_window"], 1)

    def test_metrics_drawdown_and_profit_factor(self):
        trades = pd.DataFrame({
            "net_pnl": [100.0, -50.0, -50.0, 200.0],
            "gross_pnl": [0.0] * 4, "slippage": [0.0] * 4, "charges": [0.0] * 4,
        })
        m = bt.compute_metrics(trades)
        self.assertAlmostEqual(m["net"], 200.0)
        self.assertAlmostEqual(m["max_dd_rs"], 100.0)
        self.assertAlmostEqual(m["profit_factor"], 300.0 / 100.0)
        self.assertEqual(m["worst_streak"], 2)


if __name__ == "__main__":
    unittest.main()
