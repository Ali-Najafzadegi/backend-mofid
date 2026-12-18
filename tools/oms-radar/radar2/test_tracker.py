"""Causal checks for the entry tracker and the truth extractor.

Synthetic shots only. This file does not read the production book and does
not call the loader, so the 2026-12-14 hold-out is never opened.
"""

from __future__ import annotations

import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tracker
import truth


def _shot(date, symbol, send, kind, stamp, account="A1", rank=100):
    row = {
        "date": date,
        "symbol": symbol,
        "account": account,
        "class": kind,
        "sent_gate_ms": float(send),
        "shot": 1,
    }
    row["rt_ms"] = float(stamp) - float(send) + 9.0
    if kind == "ok":
        row["create_gate_ms"] = float(stamp)
        row["wait_ms"] = float(stamp) - float(send)
        row["rank"] = rank
        row["rank_captured"] = rank > 0
    else:
        row["create_gate_ms"] = None
        row["wait_ms"] = None
        row["rank"] = None
        row["rank_captured"] = False
    return row


def _tight(date, symbol, send_rej=-210.0, send_ok=-200.0, stamp_rej=60.0, stamp_ok=80.0):
    """A 10 ms bracket whose gate midpoint is 70. Interpolated s* is the send midpoint when stamps are symmetric."""
    return [
        _shot(date, symbol, send_rej, "11000", stamp_rej),
        _shot(date, symbol, send_rej - 30.0, "11000", stamp_rej - 15.0),
        _shot(date, symbol, send_ok, "ok", stamp_ok, rank=80),
        _shot(date, symbol, send_ok + 20.0, "ok", stamp_ok + 25.0, rank=400),
    ]


def _wide(date, symbol):
    """Rejects near send -500 and accepts near send -100. The bracket is hundreds of milliseconds."""
    shots = []
    for send, stamp in ((-520.0, 5.0), (-500.0, 15.0), (-480.0, 20.0)):
        shots.append(_shot(date, symbol, send, "11000", stamp))
    for send, stamp in ((-100.0, 400.0), (-80.0, 430.0)):
        shots.append(_shot(date, symbol, send, "ok", stamp, rank=500))
    return shots


class TruthTests(unittest.TestCase):
    def test_wide_bracket_is_not_tight(self):
        rows = truth.build_truth(_wide("2026-04-02", "WIDE"))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertGreater(row["bracket_width"], truth.TIGHT_WIDTH_MS)
        self.assertNotEqual(row["quality"], "tight")
        self.assertEqual(row["quality"], "loose")
        self.assertEqual(row["method"], "curve")
        self.assertGreaterEqual(row["s_star_err"], truth.MIN_ERR_MS)
        self.assertGreaterEqual(row["s_star_err"], row["bracket_width"] / 2.0 - 0.05)

    def test_narrow_bracket_is_tight(self):
        rows = truth.build_truth(_tight("2026-04-01", "NARROW"))
        row = rows[0]
        self.assertLessEqual(row["bracket_width"], truth.TIGHT_WIDTH_MS)
        self.assertEqual(row["quality"], "tight")
        self.assertEqual(row["method"], "bracket")
        self.assertGreaterEqual(row["s_star_err"], truth.MIN_ERR_MS)
        self.assertAlmostEqual(row["s_star"], -205.0, delta=0.6)
        self.assertEqual(row["day_index"], 1)

    def test_truth_does_not_use_later_mornings(self):
        day1 = _tight("2026-04-01", "ALPHA")
        day2 = _wide("2026-04-02", "ALPHA")
        day3 = _tight("2026-04-03", "BETA", send_rej=-320.0, send_ok=-300.0, stamp_rej=100.0, stamp_ok=120.0)
        full = truth.build_truth(day1 + day2 + day3)
        prefix = truth.build_truth(day1 + day2)
        self.assertEqual(full[0], prefix[0])
        self.assertEqual(full[1], prefix[1])
        altered = []
        for shot in day3:
            shot = dict(shot)
            shot["sent_gate_ms"] = float(shot["sent_gate_ms"]) + 250.0
            if shot["class"] == "ok":
                shot["create_gate_ms"] = 900.0
            else:
                shot["rt_ms"] = 50.0
            altered.append(shot)
        again = truth.build_truth(day1 + day2 + altered)
        self.assertEqual(again[0], full[0])
        self.assertEqual(again[1], full[1])

    def test_plan_date_refuses_shots_on_or_after_that_date(self):
        with self.assertRaises(RuntimeError):
            truth.assert_shots_before([{"date": "2026-12-15", "symbol": "X"}], "2026-12-15")
        with self.assertRaises(RuntimeError):
            truth.assert_shots_before([{"date": "2026-12-16"}], "2026-12-15")
        shots = truth.load_shots("2026-12-15")
        self.assertTrue(shots)
        self.assertTrue(all(shot["date"] < "2026-12-15" for shot in shots))
        self.assertTrue(any(shot["date"] == "2026-12-14" for shot in shots))


class FilterTests(unittest.TestCase):
    def test_kalman_matches_hand_calculation(self):
        mean, var = tracker.kalman_predict(0.0, 25.0, drift=1.5, innov_var=9.0)
        self.assertAlmostEqual(mean, 1.5)
        self.assertAlmostEqual(var, 34.0)
        posterior, post_var = tracker.kalman_update(mean, var, measurement=10.0, meas_var=4.0)
        gain = 34.0 / (34.0 + 4.0)
        self.assertAlmostEqual(posterior, 1.5 + gain * (10.0 - 1.5))
        self.assertAlmostEqual(post_var, (1.0 - gain) * 34.0)

    def test_filter_tracks_synthetic_random_walk(self):
        rng = random.Random(7)
        level = -250.0
        mean, var = 0.0, 10_000.0
        innov = 0.0
        noise = 25.0
        hand_mean, hand_var = mean, var
        for _ in range(40):
            measurement = level + rng.gauss(0.0, 5.0)
            mean, var = tracker.kalman_predict(mean, var, drift=0.0, innov_var=innov)
            mean, var = tracker.kalman_update(mean, var, measurement, noise)
            hand_mean, hand_var = hand_mean + 0.0, hand_var + innov
            gain = hand_var / (hand_var + noise)
            hand_mean = hand_mean + gain * (measurement - hand_mean)
            hand_var = (1.0 - gain) * hand_var
            self.assertAlmostEqual(mean, hand_mean, places=9)
            self.assertAlmostEqual(var, hand_var, places=9)
        self.assertAlmostEqual(mean, level, delta=3.0)
        self.assertLess(var, 2.0)

    def test_early_cliff_costs_more_than_the_same_lateness(self):
        # Truth -200, error bar 5. Ten milliseconds early is a reject.
        early = tracker.entry_cost(-210.0, -200.0, 5.0, 2.0)
        late = tracker.entry_cost(-190.0, -200.0, 5.0, 2.0)
        inside = tracker.entry_cost(-204.0, -200.0, 5.0, 2.0)
        self.assertEqual(early, 10000.0)
        self.assertAlmostEqual(late, 22.0 * 2.0 * 10.0)
        self.assertEqual(inside, 0.0)
        self.assertGreater(early, late)
        # A retry that is still early also pays the cap, not a negative cost.
        self.assertEqual(tracker.entry_cost(-600.0, -200.0, 5.0, 2.0), 10000.0)


class PredictTests(unittest.TestCase):
    def _params(self):
        return {
            "innov_std": 30.0,
            "drift": 0.0,
            "center_quantile": 0.50,
            "prior_std": 100.0,
            "day2_jump": 0.0,
            "gap_var_scale": False,
            "wait_coef": 0.0,
            "rank_coef": 0.0,
            "steep_coef": 0.0,
            "saturday_coef": 0.0,
            "prior_fallback": -300.0,
        }

    def test_predict_ignores_future_rows(self):
        params = self._params()
        target = "2026-04-02"
        past = _tight("2026-04-01", "ALPHA")
        same_day = _tight("2026-04-02", "ALPHA", send_rej=-420.0, send_ok=-400.0, stamp_rej=55.0, stamp_ok=85.0)
        future = _wide("2026-04-03", "ZED")
        full = past + same_day + future
        original = tracker.predict(target, full, params)
        trimmed = [shot for shot in full if shot["date"] < target]
        self.assertEqual(tracker.predict(target, trimmed, params), original)
        altered = []
        for shot in full:
            if shot["date"] >= target:
                shot = dict(shot)
                shot["sent_gate_ms"] = 12345.0
                shot["symbol"] = "OTHER"
                shot["class"] = "ok"
                shot["create_gate_ms"] = 999.0
                shot["rt_ms"] = 10.0
                shot["wait_ms"] = 1.0
                shot["rank"] = 1
                shot["rank_captured"] = True
            altered.append(shot)
        self.assertEqual(tracker.predict(target, altered, params), original)
        self.assertEqual(original["symbol"], "ALPHA")
        self.assertEqual(original["day_index"], 2)
        self.assertEqual(original["basis"], "local_level")
        # The same-day bracket sits near -410. Using it would move the center.
        # The forecast may only see 2026-04-01, whose entry is -205.
        self.assertAlmostEqual(original["center"], -205.0, delta=0.6)

    def test_day1_prior_ignores_that_symbols_own_shots(self):
        params = self._params()
        alpha = _tight("2026-04-01", "ALPHA")
        beta = _wide("2026-04-02", "BETA")
        row = tracker.predict("2026-04-02", alpha + beta, params, symbol="BETA")
        self.assertEqual(row["basis"], "day1_prior")
        self.assertEqual(row["day_index"], 1)
        self.assertEqual(row["symbol"], "BETA")
        # One earlier symbol, entry -205, prior width 100, decision at the median.
        self.assertAlmostEqual(row["center"], -205.0, delta=0.6)
        self.assertAlmostEqual(row["sigma"], 100.0, delta=0.05)
        beta_alt = []
        for shot in beta:
            shot = dict(shot)
            shot["sent_gate_ms"] = float(shot["sent_gate_ms"]) - 300.0
            if shot["class"] == "ok":
                shot["create_gate_ms"] = 50.0
            altered_stamp = 10.0
            shot["rt_ms"] = altered_stamp - shot["sent_gate_ms"] + 9.0
            beta_alt.append(shot)
        self.assertEqual(tracker.predict("2026-04-02", alpha + beta_alt, params, symbol="BETA"), row)
        # The next morning of the known symbol is a local-level step, not another prior.
        follow = tracker.predict("2026-04-03", alpha, params, symbol="ALPHA")
        self.assertEqual(follow["basis"], "local_level")
        self.assertEqual(follow["day_index"], 2)
        self.assertAlmostEqual(follow["center"], -205.0, delta=0.6)
        self.assertAlmostEqual(follow["sigma"], math.sqrt(25.0 + 30.0 ** 2), delta=0.05)


if __name__ == "__main__":
    unittest.main()
