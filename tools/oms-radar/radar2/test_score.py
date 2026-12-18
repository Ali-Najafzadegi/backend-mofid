#!/usr/bin/env python3
"""Synthetic tests for the morning-after scorer.

No log access, no broker, no plan files from disk. Shots are built in memory.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import score


def _shot(**kwargs) -> dict:
    row = {
        "date": "2026-01-01",
        "slot": "A1",
        "shot": 0,
        "class": "ok",
        "sent_gate_ms": 0.0,
        "rt_ms": None,
        "create_gate_ms": None,
        "rank": None,
    }
    row.update(kwargs)
    return row


def _reject(slot: str, send: float, stamp: float, shot: int = 0) -> dict:
    return _shot(
        slot=slot,
        shot=shot,
        sent_gate_ms=send,
        rt_ms=(stamp - send) + score.STAMP_LAG_MS,
        create_gate_ms=None,
        rank=None,
        **{"class": "11000"},
    )


def _accept(slot: str, send: float, stamp: float, rank: float, shot: int = 0) -> dict:
    return _shot(
        slot=slot,
        shot=shot,
        sent_gate_ms=send,
        create_gate_ms=stamp,
        rt_ms=999.0,
        rank=rank,
        **{"class": "ok"},
    )


STRUCT = """\
radar test plan
family: quantile
center_ms: -10
symbol: ختوسعه
slot role key_ms grid_ms
1 quantile -100.0 -100.0,-50.0,0.0,50.0
2 quantile -40.0 -40.0,300.0,640.0,980.0
Times are milliseconds on the broker clock relative to 08:45:00.000.
"""


class CurveTests(unittest.TestCase):
    def test_interp_interior_knots_and_exterior_slope(self):
        xs = [0.0, 10.0, 20.0]
        ys = [0.0, 10.0, 5.0]
        self.assertAlmostEqual(score.interp(xs, ys, 10.0, 1.0, 1.0), 10.0)
        self.assertAlmostEqual(score.interp(xs, ys, 15.0, 1.0, 1.0), 7.5)
        self.assertAlmostEqual(score.interp(xs, ys, -10.0, 1.0, 1.0), -10.0)
        self.assertAlmostEqual(score.interp(xs, ys, 30.0, 1.0, 1.0), 15.0)

    def test_stamp_uses_create_for_ok_and_rt_minus_9_for_reject(self):
        shots = [
            _reject("A1", -10.0, 11.0),
            _accept("A2", 0.0, 20.0, 100.0),
            _shot(
                slot="A3",
                shot=2,
                **{"class": "post-sit"},
                sent_gate_ms=5.0,
                create_gate_ms=999.0,
                rt_ms=50.0,
                rank=1.0,
            ),
        ]
        morning = score.build_morning(shots)
        self.assertAlmostEqual(morning.stamp(-10.0), 11.0)
        self.assertAlmostEqual(morning.stamp(0.0), 20.0)
        # The post-sit create is not a knot, so the send is interpolated.
        self.assertNotAlmostEqual(morning.stamp(5.0), 999.0)
        self.assertAlmostEqual(morning.stamp(5.0), 20.0 + 5.0)

    def test_rank_extrapolates_with_local_slope(self):
        morning = score.Morning([0.0, 10.0], [0.0, 10.0], [100.0, 200.0], [1000.0, 3000.0])
        self.assertAlmostEqual(morning.rank_slope, 20.0)
        self.assertAlmostEqual(morning.rank(80.0), 600.0)
        self.assertAlmostEqual(morning.rank(150.0), 2000.0)
        self.assertAlmostEqual(morning.rank(250.0), 4000.0)


class AcceptTests(unittest.TestCase):
    def _line_morning(self) -> score.Morning:
        # stamp = send + 500 on every knot, so the whole line has slope 1.
        shots = [
            _reject("A0", -500.0, 0.0),
            _accept("A1", -400.0, 100.0, 2000.0),
            _accept("A2", 0.0, 500.0, 10000.0),
        ]
        return score.build_morning(shots)

    def test_reject_falls_through_to_the_next_shot(self):
        morning = self._line_morning()
        # Rank slope from stamps 100->500 and ranks 2000->10000 is 20 per ms.
        self.assertAlmostEqual(morning.rank_slope, 20.0)
        early = [-460.0, -120.0, 220.0, 560.0]
        late = [-430.0, -90.0, 250.0, 590.0]
        scored = score.score_rungs(morning, [early, late], gate=65.0, closed=True)
        self.assertEqual(scored["shot_index"], [1, 0])
        self.assertEqual(scored["first_shot"], 1)
        self.assertAlmostEqual(morning.stamp(-460.0), 40.0)
        self.assertAlmostEqual(morning.stamp(-120.0), 380.0)
        self.assertAlmostEqual(scored["ranks"][0], 7600.0)
        self.assertAlmostEqual(morning.stamp(-430.0), 70.0)
        self.assertAlmostEqual(scored["ranks"][1], 1400.0)
        self.assertAlmostEqual(scored["day_best"], 1400.0)

    def test_low_gate_keeps_the_defining_reject_rejected(self):
        shots = [
            _reject("A0", -450.0, 50.0),
            _accept("A1", -420.0, 80.0, 1600.0),
            _accept("A2", -300.0, 200.0, 4000.0),
        ]
        morning = score.build_morning(shots)
        gate_lo, gate_hi = score.gate_bracket(shots)
        self.assertAlmostEqual(gate_lo, 50.0)
        self.assertAlmostEqual(gate_hi, 80.0)
        on_the_reject = [-450.0, -110.0, 230.0, 570.0]
        just_after = [-449.0, -109.0, 231.0, 571.0]
        low = score.score_rungs(morning, [on_the_reject, just_after], gate_lo, closed=False)
        self.assertEqual(low["shot_index"][0], 1)
        self.assertEqual(low["shot_index"][1], 0)
        # A stamp exactly on the earliest accept is accepted; one millisecond earlier is not.
        on_gate = [-420.0, -80.0, 260.0, 600.0]
        just_below = [-421.0, -81.0, 259.0, 599.0]
        self.assertEqual(score.score_rungs(morning, [on_gate], gate_hi, closed=True)["shot_index"][0], 0)
        self.assertEqual(score.score_rungs(morning, [just_below], gate_hi, closed=True)["shot_index"][0], 1)

    def test_total_miss_uses_the_penalty_rank(self):
        morning = self._line_morning()
        missed = score.score_rungs(morning, [[-460.0, -120.0, 220.0, 560.0]], gate=100000.0, closed=True)
        self.assertEqual(missed["ranks"], [score.MISS_RANK])
        self.assertIsNone(missed["shot_index"][0])


class PlanParserTests(unittest.TestCase):
    def test_structured_plan_uses_the_grid_and_skips_prose(self):
        rungs = score.parse_plan(STRUCT)
        self.assertEqual(rungs, [[-100.0, -50.0, 0.0, 50.0], [-40.0, 300.0, 640.0, 980.0]])

    def test_bare_keys_one_per_line_and_comma_separated(self):
        lines = score.parse_plan("-100\n-40\nnot a number\n")
        commas = score.parse_plan("-100, -40\n")
        expected = [
            [-100.0, 240.0, 580.0, 920.0],
            [-40.0, 300.0, 640.0, 980.0],
        ]
        self.assertEqual(lines, expected)
        self.assertEqual(commas, expected)

    def test_empty_plan_is_rejected(self):
        with self.assertRaises(ValueError):
            score.parse_plan("family: none\nTimes are milliseconds.\n")


class ScoreboardTests(unittest.TestCase):
    def _row(self, date: str, plan: str, label: str, plan_best: float, real_best: float = 1000.0) -> dict:
        return {
            "date": date,
            "plan": plan,
            "label": label,
            "real_day_best": real_best,
            "real_mean": 2000,
            "model_ok": True,
            "blind": True,
            "blind_note": "plan mtime is earlier than 08:40 Asia/Tehran",
            "n_accounts": 2,
            "gate_low": 40.0,
            "gate_mid": 70.0,
            "gate_high": 100.0,
            "send_bracket": [-300.0, -200.0],
            "self_check": {"day_best_rel": 0.0, "mean_rel": 0.0},
            "fired_model": {"mid": {"day_best": real_best, "mean": 2000, "first_shot": 1, "n": 2}, "noise": {}},
            "plan_model": {
                "low": {"day_best": plan_best},
                "mid": {"day_best": plan_best, "mean": 1800, "first_shot": 1, "n": 2},
                "high": {"day_best": plan_best},
                "noise": {"day_best_p10": plan_best - 10, "day_best_p90": plan_best + 10},
            },
            "diff_day_best": plan_best - real_best,
        }

    def test_dedup_replaces_the_same_date_and_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            paper = Path(tmp)
            first = self._row("2026-12-14", "/plans/a.txt", "alpha", 900.0)
            other = self._row("2026-12-14", "/plans/b.txt", "beta", 1100.0)
            score.write_scoreboard(paper, [first, other])
            replacement = self._row("2026-12-14", "/plans/a.txt", "alpha", 800.0)
            later = self._row("2026-12-15", "/plans/a.txt", "alpha", 700.0)
            merged = score.write_scoreboard(paper, [replacement, later])
            lines = (paper / "scoreboard.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual([json.loads(line)["plan"] for line in lines], [
                "/plans/a.txt",
                "/plans/b.txt",
                "/plans/a.txt",
            ])
            self.assertEqual(json.loads(lines[0])["plan_model"]["mid"]["day_best"], 800.0)
            self.assertEqual(merged[0]["diff_day_best"], -200.0)
            text = (paper / "SCOREBOARD.md").read_text(encoding="utf-8")
            self.assertIn("alpha", text)
            self.assertNotIn("| 900", text)

    def test_sign_test_appears_at_five_days(self):
        rows = [
            self._row(f"2026-12-{day:02d}", f"/plans/{day}.txt", "same", 900.0)
            for day in range(10, 15)
        ]
        rows.append(self._row("2026-12-10", "/plans/other.txt", "short", 900.0))
        text = score.render_scoreboard(rows)
        self.assertIn("| same | 5 | 5 | 0 | 0 | 0.0625 |", text)
        self.assertIn("| short | 1 | 1 | 0 | 0 | — |", text)
        self.assertIsNone(score.sign_test_p(4, 0))
        self.assertAlmostEqual(score.sign_test_p(5, 0), 0.0625)
        self.assertAlmostEqual(score.sign_test_p(1, 4), 0.375)


class BlindTests(unittest.TestCase):
    def test_deadline_is_open_at_0840_and_assert_overrides(self):
        deadline = score.blind_deadline("2026-12-14")
        self.assertEqual(deadline.hour, 8)
        self.assertEqual(deadline.minute, 40)
        self.assertEqual(deadline.utcoffset(), timedelta(hours=3, minutes=30))
        early, early_note = score.classify_blind(deadline - timedelta(seconds=1), "2026-12-14", False)
        on_time, on_note = score.classify_blind(deadline, "2026-12-14", False)
        forced, forced_note = score.classify_blind(deadline, "2026-12-14", True)
        self.assertTrue(early)
        self.assertIn("earlier", early_note)
        self.assertFalse(on_time)
        self.assertNotIn("asserted", on_note)
        self.assertTrue(forced)
        self.assertIn("asserted", forced_note)

    def test_file_mtime_sets_the_blind_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.txt"
            path.write_text("-10\n", encoding="utf-8")
            deadline = score.blind_deadline("2026-12-14").timestamp()
            os.utime(path, (deadline - 5, deadline - 5))
            early = score.blind_status(path, "2026-12-14", assert_blind=False)
            self.assertTrue(early["blind"])
            os.utime(path, (deadline + 5, deadline + 5))
            late = score.blind_status(path, "2026-12-14", assert_blind=False)
            self.assertFalse(late["blind"])
            self.assertIn("not earlier", late["blind_note"])
            forced = score.blind_status(path, "2026-12-14", assert_blind=True)
            self.assertTrue(forced["blind"])
            self.assertIn("asserted", forced["blind_note"])


class SelfCheckTests(unittest.TestCase):
    def test_tolerance_boundaries(self):
        self.assertTrue(score.model_matches(100.0, 1000.0, 100.0, 1000.0))
        self.assertTrue(score.model_matches(101.0, 1030.0, 100.0, 1000.0))
        self.assertFalse(score.model_matches(101.1, 1000.0, 100.0, 1000.0))
        self.assertFalse(score.model_matches(100.0, 1031.0, 100.0, 1000.0))

    def test_knot_grid_passes_and_off_grid_best_fails(self):
        passing = [
            _reject("A0", -300.0, 40.0),
            _accept("A0", 40.0, 340.0, 5800.0, shot=1),
            _accept("A1", -200.0, 100.0, 1000.0),
            _accept("A2", -100.0, 200.0, 3000.0),
        ]
        good = score.analyze_shots(passing)
        self.assertTrue(good["model_ok"])
        self.assertIsNone(good["alarm"])
        self.assertEqual(good["real_day_best"], 1000.0)
        self.assertAlmostEqual(good["fired"]["mid"]["day_best"], 1000.0)

        failing = [
            _reject("A0", -300.0, 40.0),
            _accept("A0", -290.0, 55.0, 100.0, shot=1),
            _accept("A1", -200.0, 100.0, 1000.0),
            _accept("A2", -100.0, 200.0, 5000.0),
        ]
        bad = score.analyze_shots(failing)
        self.assertFalse(bad["model_ok"])
        self.assertEqual(bad["real_day_best"], 100.0)
        self.assertGreater(bad["fired"]["mid"]["day_best"], 100.0 * 1.01)
        self.assertIn("MODEL SELF-CHECK FAILED", bad["alarm"])
        self.assertIn("model_ok: false", bad["alarm"])

    def test_noise_band_is_deterministic_and_collapses_without_scatter(self):
        shots = [
            _reject("A0", -500.0, 0.0),
            _accept("A1", -400.0, 100.0, 2000.0),
            _accept("A2", 0.0, 500.0, 10000.0),
        ]
        morning = score.build_morning(shots)
        rungs = [[-430.0, -90.0, 250.0, 590.0], [-460.0, -120.0, 220.0, 560.0]]
        quiet = score.score_bundle(
            morning, rungs, 50.0, 80.0, -450.0, -420.0, draws=30, scatter=0.0, seed=19
        )
        self.assertEqual(quiet["noise"]["day_best_p10"], quiet["mid"]["day_best"])
        self.assertEqual(quiet["noise"]["day_best_p90"], quiet["mid"]["day_best"])
        first = score.noise_band(morning, rungs, 65.0, draws=25, scatter=19.0, seed=19)
        second = score.noise_band(morning, rungs, 65.0, draws=25, scatter=19.0, seed=19)
        self.assertEqual(first, second)
        other = score.noise_band(morning, rungs, 65.0, draws=25, scatter=19.0, seed=20)
        self.assertNotEqual(first["day_best_p50"], other["day_best_p50"])


if __name__ == "__main__":
    unittest.main()
