"""Synthetic checks for estimator.py, plus the 2026-12-01 reject wave."""

from __future__ import annotations

import sys
import unittest

sys.path.insert(0, "/root/sarkhati-final-chanse/tools/oms-radar")

import estimator as est


class SyntheticTests(unittest.TestCase):
    def test_wave_level_latest_cluster_and_gap_rule(self) -> None:
        shots = [
            {"sent_gate_ms": 10, "rt_ms": 29},
            {"sent_gate_ms": 0, "rt_ms": 19},
            {"sent_gate_ms": 20, "rt_ms": 39},
            {"sent_gate_ms": 30, "rt_ms": 49},
            # 190 ms after the previous send: a new cluster
            {"sent_gate_ms": 220, "rt_ms": 109},
            {"sent_gate_ms": 230, "rt_ms": 129},
            # latest cluster has one member and must be ignored
            {"sent_gate_ms": 500, "rt_ms": 400},
        ]
        wait, send = est.wave_level(shots)
        # usable wave: sends 220, 230; rt-9 = 100, 120
        self.assertAlmostEqual(wait, 110.0)
        self.assertAlmostEqual(send, 225.0)

    def test_wave_level_splits_only_past_180(self) -> None:
        joined = [
            {"sent_gate_ms": 0, "rt_ms": 19},
            {"sent_gate_ms": 180, "rt_ms": 29},
        ]
        wait, send = est.wave_level(joined)
        self.assertAlmostEqual(wait, 15.0)
        self.assertAlmostEqual(send, 90.0)
        apart = [
            {"sent_gate_ms": 0, "rt_ms": 19},
            {"sent_gate_ms": 180.1, "rt_ms": 29},
        ]
        with self.assertRaises(ValueError):
            est.wave_level(apart)

    def test_wave_level_even_median_and_split(self) -> None:
        shots = [
            {"sent_gate_ms": 0, "rt_ms": 19},
            {"sent_gate_ms": 180.0, "rt_ms": 29},
            {"sent_gate_ms": 180.1 + 180.0, "rt_ms": 40},
            {"sent_gate_ms": 180.1 + 180.0 + 10, "rt_ms": 60},
        ]
        # gap from 180.0 to 360.1 is 180.1 > 180, so the last two form the wave
        wait, send = est.wave_level(shots)
        self.assertAlmostEqual(wait, ((40 - 9) + (60 - 9)) / 2)
        self.assertAlmostEqual(send, (360.1 + 370.1) / 2)

    def test_wave_level_rejects_sparse_input(self) -> None:
        with self.assertRaises(ValueError):
            est.wave_level([])
        with self.assertRaises(ValueError):
            est.wave_level([{"sent_gate_ms": 0, "rt_ms": 10}, {"sent_gate_ms": 200, "rt_ms": 10}])

    def test_predict_and_solve_identity(self) -> None:
        self.assertAlmostEqual(est.predict_W(305, 35, 205, 0.5), 85.0)
        self.assertAlmostEqual(est.predict_W(205, 35, 205, 0.27), 35.0)
        release = est.solve_release(35, 205, 0.5, T=80)
        self.assertAlmostEqual(release, (80 - 35 + 0.5 * 205) / 1.5)
        self.assertAlmostEqual(release + est.predict_W(release, 35, 205, 0.5), 80.0)
        with self.assertRaises(ValueError):
            est.solve_release(10, 0, -1.0)

    def test_silence_bound_formula(self) -> None:
        wait_lb, send_cap = est.silence_bound(-500, -100, 0.25, T=80, lag=9)
        self.assertAlmostEqual(wait_lb, -100 - (-500) - 9)
        self.assertAlmostEqual(send_cap, -500 + (80 - (-100 - 9)) / 1.25)
        # higher floor on W moves the cap earlier
        _, tighter = est.silence_bound(-500, -50, 0.25, T=80, lag=9)
        self.assertLess(tighter, send_cap)

    def test_doppler_k_median_of_ratios_and_clip(self) -> None:
        self.assertAlmostEqual(est.doppler_k([(0.0, 0.0), (100.0, 127.0)]), 0.27)
        # ratios 1.1, 1.5, 1.7 -> median 1.5 -> k = 0.5
        # consecutive-only would be median(1.1, 1.7) - 1 = 0.4
        slope = est.doppler_k([(300.0, 450.0), (0.0, 0.0), (100.0, 110.0)])
        self.assertAlmostEqual(slope, 0.5)
        self.assertEqual(est.doppler_k([(0.0, 0.0), (100.0, 400.0)]), 2.0)
        self.assertEqual(est.doppler_k([(0.0, 0.0), (100.0, 50.0)]), 0.0)
        # |dsend| == 40 is excluded; a 10 ms chord is excluded
        self.assertEqual(est.doppler_k([(0.0, 0.0), (40.0, 200.0), (10.0, 0.0)]), 0.0)
        self.assertEqual(est.doppler_k([]), 0.0)
        just_over = est.doppler_k([(0.0, 0.0), (40.1, 40.1 * 1.25)])
        self.assertAlmostEqual(just_over, 0.25)

    def test_fit_k_median_clip_and_default(self) -> None:
        self.assertEqual(est.fit_k([]), 0.27)
        self.assertEqual(est.fit_k([], default=0.4), 0.4)
        self.assertAlmostEqual(est.fit_k([0.10, 0.40, 0.50]), 0.40)
        self.assertAlmostEqual(est.fit_k([0.20, 0.40]), 0.30)
        self.assertEqual(est.fit_k([0.05, 0.10]), 0.15)
        self.assertEqual(est.fit_k([2.5, 3.0]), 2.0)
        self.assertEqual(est.fit_k([], default=0.01), 0.15)
        self.assertEqual(est.fit_k([0.15]), 0.15)
        self.assertEqual(est.fit_k([2.0]), 2.0)

    def test_release_decision_hold_pull_and_cap(self) -> None:
        # silence not severe enough
        release, reason = est.release_decision(-200, -250, -210, 149.9)
        self.assertEqual(release, -200)
        self.assertEqual(reason, "hold_plan")
        # cap is not before the plan
        release, reason = est.release_decision(-200, -250, -200, 400)
        self.assertEqual(release, -200)
        self.assertEqual(reason, "hold_plan")
        # aim at the point estimate when it is earlier than the cap
        release, reason = est.release_decision(-200, -250, -210, 150)
        self.assertEqual(release, -250)
        self.assertEqual(reason, "pull")
        # point estimate is later than the silence cap: do not release after the cap
        release, reason = est.release_decision(-200, -180, -230, 200)
        self.assertEqual(release, -230)
        self.assertEqual(reason, "pull")
        # never more than max_pull earlier than the plan
        release, reason = est.release_decision(-200, -400, -230, 200, max_pull=80)
        self.assertEqual(release, -280)
        self.assertEqual(reason, "pull_capped")
        self.assertLessEqual(release, -200)
        self.assertGreaterEqual(release, -200 - 80)
        # a later point estimate cannot push the release past the plan
        release, reason = est.release_decision(-100, 50, -130, 200)
        self.assertEqual(release, -130)
        self.assertLessEqual(release, -100)


class DecemberFirstSanity(unittest.TestCase):
    def test_reject_wave_release_near_minus_270(self) -> None:
        sys.path.insert(0, "/root/sarkhati-final-chanse/tools/mcp-logs")
        import readers

        rows = readers.shot_params(since="2026-12-01", until="2026-12-01")
        rejects = [
            {"sent_gate_ms": row["sent_gate_ms"], "rt_ms": row["rt_ms"]}
            for row in rows
            if row.get("class") == "11000"
            and row.get("sent_gate_ms") is not None
            and row.get("rt_ms") is not None
        ]
        wait, send = est.wave_level(rejects)
        slope = est.fit_k([])
        release = est.solve_release(wait, send, slope)
        print(
            f"12-01 rejects={len(rejects)} wave_level W={wait:.3f} "
            f"s_wave={send:.3f} k={slope:.2f} solve_release s*={release:.3f}"
        )
        # Latest cluster that morning is the seven-shot wave near -303 ms,
        # not the twenty-shot wave near -600 ms.
        self.assertGreater(wait, 300.0)
        self.assertLess(wait, 360.0)
        self.assertGreater(send, -340.0)
        self.assertLess(send, -280.0)
        self.assertAlmostEqual(release, (80.0 - wait + slope * send) / (1.0 + slope))
        self.assertAlmostEqual(release, -261.179, places=2)
        self.assertLess(abs(release - (-270.0)), 15.0)


if __name__ == "__main__":
    unittest.main()
