"""Tests for the detection logic. Run: python3 -m unittest discover -s tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import scanner as S

P = dict(S.DEFAULT_CONFIG["pullback"])


def candles_from(closes, spread=0.2, step=900, start=1_000_000_000):
    """Build candles with high/low = close +/- spread."""
    return [{"time": start + i * step, "open": c, "high": c + spread, "low": c - spread,
             "close": c, "volume": 1} for i, c in enumerate(closes)]


def arrays(candles):
    h = [c["high"] for c in candles]
    l = [c["low"] for c in candles]
    cl = [c["close"] for c in candles]
    return h, l, cl, S.ema_series(cl, 50), S.atr_series(h, l, cl, 14)


class Indicators(unittest.TestCase):
    def test_ema_seed_and_recursion(self):
        vals = [float(i) for i in range(1, 61)]
        ema = S.ema_series(vals, 50)
        self.assertIsNone(ema[48])
        self.assertAlmostEqual(ema[49], sum(vals[:50]) / 50)
        a = 2 / 51
        self.assertAlmostEqual(ema[50], a * vals[50] + (1 - a) * ema[49])

    def test_ema_constant_series(self):
        ema = S.ema_series([7.0] * 120, 50)
        self.assertAlmostEqual(ema[-1], 7.0)

    def test_atr_constant_range(self):
        c = candles_from([100.0] * 60, spread=1.0)
        h, l, cl, _, atr = arrays(c)
        self.assertAlmostEqual(atr[-1], 2.0)

    def test_decimals(self):
        self.assertEqual(S.decimals_for("0.500000000000000000"), 1)
        self.assertEqual(S.decimals_for("0.01"), 2)
        self.assertEqual(S.decimals_for("1"), 0)
        self.assertEqual(S.decimals_for("0.00001"), 5)


class Crosses(unittest.TestCase):
    def test_cross_up_and_down(self):
        closes = [100.0] * 80 + [99.0] * 5 + [101.5] + [102.0] * 3 + [97.0]
        _, _, cl, ema, _ = arrays(candles_from(closes))
        self.assertEqual(S.cross_at(cl, ema, 85), "UP")
        self.assertIsNone(S.cross_at(cl, ema, 86))
        self.assertEqual(S.cross_at(cl, ema, 89), "DOWN")

    def test_no_cross_when_staying_one_side(self):
        closes = [100.0 + 0.1 * i for i in range(120)]
        _, _, cl, ema, _ = arrays(candles_from(closes))
        self.assertTrue(all(S.cross_at(cl, ema, i) is None for i in range(60, 120)))


def uptrend_then_pullback():
    """Flat, then a steady climb well above the EMA, then a slide back to it."""
    closes = [100.0] * 70
    for _ in range(30):
        closes.append(closes[-1] + 1.0)      # climb: far above the EMA
    return closes


def approach_ema(closes, side=1, step=1.5):
    """Slide price back toward the EMA; the final candle closes 0.1 beyond the EMA
    on the trend side (so it is inside the pullback zone but has not crossed)."""
    a = 2 / 51
    while True:
        ema = S.ema_series(closes, 50)[-1]
        nxt = closes[-1] - side * step
        if (nxt - (a * nxt + (1 - a) * ema)) * side <= 1.0:
            break
        closes.append(nxt)
    ema = S.ema_series(closes, 50)[-1]
    closes.append(ema + side * 0.1 / (1 - a))
    return closes


class Pullbacks(unittest.TestCase):
    def find_first(self, closes, spread=0.2):
        h, l, cl, ema, atr = arrays(candles_from(closes, spread))
        for i in range(60, len(cl)):
            d = S.pullback_at(h, l, cl, ema, atr, i, P)
            if d:
                return i, d, (h, l, cl, ema, atr)
        return None, None, (h, l, cl, ema, atr)

    def test_uptrend_pullback_detected_once(self):
        closes = approach_ema(uptrend_then_pullback(), side=1)
        i, d, (h, l, cl, ema, atr) = self.find_first(closes)
        self.assertEqual(d, "UP")
        self.assertEqual(i, len(closes) - 1)
        # the very next candle sitting on the EMA is the same pullback: no new alert
        closes2 = closes + [ema[-1] + 0.3]
        h, l, cl, ema2, atr2 = arrays(candles_from(closes2))
        self.assertIsNone(S.pullback_at(h, l, cl, ema2, atr2, len(closes2) - 1, P))

    def test_downtrend_pullback(self):
        closes = approach_ema([200.0 - (c - 100.0) for c in uptrend_then_pullback()], side=-1)
        i, d, _ = self.find_first(closes)
        self.assertEqual(d, "DOWN")
        self.assertEqual(i, len(closes) - 1)

    def test_hovering_near_ema_is_not_a_pullback(self):
        # price drifts just above the EMA without ever moving away from it
        closes = [100.0] * 70 + [100.0 + 0.02 * i for i in range(1, 60)]
        i, d, _ = self.find_first(closes, spread=0.5)
        self.assertIsNone(d)

    def test_broken_through_is_not_a_pullback(self):
        closes = uptrend_then_pullback() + [100.0]   # collapses far below the EMA in one candle
        h, l, cl, ema, atr = arrays(candles_from(closes))
        self.assertIsNone(S.pullback_at(h, l, cl, ema, atr, len(cl) - 1, P))


class Analyse(unittest.TestCase):
    def cfg(self):
        import json
        return json.loads(json.dumps(S.DEFAULT_CONFIG))

    def test_cross_reported_only_after_candle_closes(self):
        closes = [100.0] * 130 + [99.0] * 5 + [101.5]
        c = candles_from(closes)
        step = 900
        last_open = c[-1]["time"]
        # while the cross candle is still forming: nothing
        ev = S.analyse("X", "15m", c, last_open + 60, self.cfg())
        self.assertEqual([e["kind"] for e in ev], [])
        # once it has closed: one CROSS_UP stamped with that candle
        ev = S.analyse("X", "15m", c, last_open + step + 5, self.cfg())
        self.assertEqual([e["kind"] for e in ev], ["CROSS_UP"])
        self.assertEqual(ev[0]["candle_time"], last_open)

    def test_lookback_catches_cross_one_candle_late(self):
        closes = [100.0] * 130 + [99.0] * 5 + [101.5, 101.6]
        c = candles_from(closes)
        now = c[-1]["time"] + 900 + 5
        ev = S.analyse("X", "15m", c, now, self.cfg())
        self.assertEqual([e["kind"] for e in ev], ["CROSS_UP"])
        self.assertEqual(ev[0]["candle_time"], c[-2]["time"])
        ev = S.analyse("X", "1h", candles_from(closes, step=3600), c[0]["time"] + len(closes) * 3600 + 5, self.cfg())
        self.assertEqual(ev, [])            # 1h looks at the latest closed candle only

    def test_live_pullback_on_forming_candle(self):
        closes = approach_ema([100.0] * 60 + uptrend_then_pullback(), side=1)   # enough history
        c = candles_from(closes)
        ev = S.analyse("X", "15m", c, c[-1]["time"] + 120, self.cfg())   # last candle still forming
        self.assertEqual([(e["kind"], e["live"]) for e in ev], [("PULLBACK_UP", True)])

    def test_too_little_history_is_skipped(self):
        c = candles_from([100.0] * 60 + [101.0])
        self.assertEqual(S.analyse("X", "15m", c, c[-1]["time"] + 2000, self.cfg()), [])


class StateAndMessages(unittest.TestCase):
    def ev(self, kind="CROSS_UP", t=1000, sym="BTCUSD", tf="15m"):
        return {"symbol": sym, "tf": tf, "kind": kind, "candle_time": t, "price": 45345.5,
                "ema": 45210.25, "live": False, "choppy": 0, "turnover": 1e9, "decimals": 1}

    def test_dedupe(self):
        state = {}
        a = self.ev()
        self.assertEqual(S.filter_new([a], state), [a])
        S.mark_sent([a], state, now=2000)
        self.assertEqual(S.filter_new([a], state), [])                       # same candle: silent
        self.assertEqual(len(S.filter_new([self.ev(t=1900)], state)), 1)     # newer candle: alert
        self.assertEqual(len(S.filter_new([self.ev("CROSS_DOWN", 1000)], state)), 0)  # same slot
        self.assertEqual(len(S.filter_new([self.ev("PULLBACK_UP", 1000)], state)), 1)  # separate slot
        self.assertEqual(len(S.filter_new([self.ev(tf="1h")], state)), 1)

    def test_stale_candles_are_not_alerted(self):
        now = 100_000
        fresh_cross = self.ev(t=now - 900 - 60)                 # 15m candle closed 1 minute ago
        late_cross = self.ev(t=now - 900 - 25 * 60)             # closed 25 minutes ago: still sent
        old_4h = self.ev(tf="4h", t=now - 14400 - 3 * 3600)     # 4h candle closed 3 hours ago
        live_pb = dict(self.ev("PULLBACK_UP", tf="4h", t=now - 3 * 3600), live=True)  # forming candle
        fresh, stale = S.split_fresh([fresh_cross, late_cross, old_4h, live_pb], now, 30 * 60)
        self.assertEqual(fresh, [fresh_cross, late_cross, live_pb])
        self.assertEqual(stale, [old_4h])

    def test_old_state_is_pruned(self):
        state = {"sent": {"OLD|15m|X": 10}}
        S.mark_sent([], state, now=10 + 15 * 86400)
        self.assertEqual(state["sent"], {})

    def test_message_layout(self):
        cfg = S.DEFAULT_CONFIG
        evs = [self.ev(), self.ev("PULLBACK_DOWN", sym="ETHUSD", tf="4h"), dict(self.ev("CROSS_DOWN", sym="SOLUSD"), choppy=4)]
        msgs = S.build_messages(evs, 1_797_331_000, cfg)
        self.assertEqual(len(msgs), 1)
        text = msgs[0]
        self.assertLess(text.index("4h"), text.index("15m"))                 # bigger timeframe first
        self.assertIn("BTCUSD crossed ABOVE", text)
        self.assertIn("45,345.5", text)
        self.assertIn("choppy, 4 crosses in 20 candles", text)
        self.assertIn("ETHUSD pulled back to EMA in DOWNTREND", text)
        self.assertEqual(S.build_messages([], 0, cfg), [])

    def test_long_digest_is_split(self):
        cfg = S.DEFAULT_CONFIG
        evs = [self.ev(sym="SYM%03dUSD" % i) for i in range(200)]
        msgs = S.build_messages(evs, 1_797_331_000, cfg)
        self.assertGreater(len(msgs), 1)
        self.assertTrue(all(len(m) <= 4096 for m in msgs))
        self.assertEqual(sum(m.count("crossed ABOVE") for m in msgs), 200)


if __name__ == "__main__":
    unittest.main()
