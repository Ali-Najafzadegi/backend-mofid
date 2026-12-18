"""Synthetic-shot tests for the rank-600 target. No logs and no broker."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import target


def _draws(n, floors, slopes, s_star, steep, gate, eps, n_accounts):
    return {
        "n": n,
        "n_accounts": n_accounts,
        "s": list(s_star),
        "steep": list(steep),
        "gate": list(gate),
        "slope": list(slopes),
        "floor": list(floors),
        "eps": list(eps),
    }


class TargetTests(unittest.TestCase):
    def test_gate_bracket_uses_reject_estimate_and_drops_late_rejects(self) -> None:
        shots = [
            {"class": "11000", "sent_gate_ms": -100.0, "rt_ms": 50.0},  # -59
            {"class": "11000", "sent_gate_ms": -80.0, "rt_ms": 40.0},  # -49
            {"class": "11000", "sent_gate_ms": -10.0, "rt_ms": 200.0},  # 181, after the accept
            {"class": "ok", "create_gate_ms": 90.0},
            {"class": "ok", "create_gate_ms": 70.0},
            {"class": "http_429", "sent_gate_ms": 0.0, "rt_ms": 10.0},
        ]
        bracket = target.gate_bracket(shots)
        self.assertAlmostEqual(bracket["g_lo"], -49.0)
        self.assertAlmostEqual(bracket["g_hi"], 70.0)
        self.assertAlmostEqual(bracket["raw_latest_reject"], 181.0)
        self.assertAlmostEqual(bracket["gap"], 119.0)
        self.assertEqual(bracket["n_accept"], 2)
        self.assertEqual(bracket["n_reject"], 3)

    def test_floor_slope_fit_recovers_a_line(self) -> None:
        gate = 70.0
        points = [(70.0, 100.0), (80.0, 300.0), (90.0, 500.0), (100.0, 700.0)]
        fit = target.fit_floor_slope(points, gate)
        self.assertIsNotNone(fit)
        self.assertAlmostEqual(fit["slope"], 20.0, places=6)
        self.assertAlmostEqual(fit["floor"], 100.0, places=6)
        self.assertEqual(fit["n"], 4)
        self.assertAlmostEqual(fit["resid_sd"], 0.0, places=6)
        self.assertIsNone(target.fit_floor_slope([(70.0, 100.0)], gate))

    def test_reject_goes_to_the_next_shot(self) -> None:
        # Key is 10 ms before s*, steepness 1, so the key stamp is 10 ms before the gate.
        landed = target.land_account(
            key=-10.0,
            s_star=0.0,
            steep=1.0,
            gate=80.0,
            floor=100.0,
            slope=10.0,
            eps=(0.0, 0.0, 0.0, 0.0),
        )
        self.assertTrue(landed["key_rejected"])
        self.assertEqual(landed["shot"], 1)
        self.assertAlmostEqual(landed["off"], 330.0)
        self.assertAlmostEqual(landed["stamp"], 410.0)
        self.assertAlmostEqual(landed["rank"], 100.0 + 10.0 * 330.0)
        on_time = target.land_account(0.0, 0.0, 1.0, 80.0, 100.0, 10.0, (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(on_time["shot"], 0)
        self.assertFalse(on_time["key_rejected"])
        self.assertAlmostEqual(on_time["rank"], 100.0)

    def test_monte_carlo_is_deterministic(self) -> None:
        kwargs = dict(
            median=-550.0,
            sigma=75.0,
            knots=((0.05, -680.0), (0.50, -550.0), (0.95, -430.0)),
            gates=(60.0, 70.0, 80.0),
            slopes=(18.0, 22.0),
            deltas=(0.0, -100.0),
            best_rank=3128.0,
            best_stamp=117.0,
            n_accounts=4,
        )
        first = target.make_draws(40, 20261215, **kwargs)
        second = target.make_draws(40, 20261215, **kwargs)
        other = target.make_draws(40, 7, **kwargs)
        self.assertEqual(first["s"], second["s"])
        self.assertEqual(first["floor"], second["floor"])
        self.assertEqual(first["eps"], second["eps"])
        self.assertEqual(first["steep"], second["steep"])
        self.assertNotEqual(first["s"], other["s"])
        keys = [-560.0 + 6.0 * i for i in range(4)]
        a, _ = target.score_both(keys, first)
        b, _ = target.score_both(keys, second)
        self.assertEqual(a, b)

    def test_floor_at_least_600_makes_the_target_impossible(self) -> None:
        n = 50
        n_accounts = 3
        # Every key is exactly on s*, so the stamp offset is 0 when noise is 0.
        # Rank equals the floor. 600 is not below 600; 0 is.
        draws = _draws(
            n,
            floors=[600.0] * n,
            slopes=[20.0] * n,
            s_star=[0.0] * n,
            steep=[2.0] * n,
            gate=[70.0] * n,
            eps=[0.0] * (n * n_accounts * target.N_SHOTS),
            n_accounts=n_accounts,
        )
        keys = [0.0, 6.0, 12.0]
        real, zero = target.score_both(keys, draws)
        self.assertEqual(real["e_n_600"], 0.0)
        self.assertEqual(real["p_any_600"], 0.0)
        self.assertEqual(real["p_all_600"], 0.0)
        self.assertGreater(zero["e_n_600"], 0.0)
        self.assertGreater(zero["p_all_600"], 0.0)
        # A floor strictly above 600 is the same dead end, including when the
        # key is rejected and the next shot is the one that gets in.
        above = _draws(
            n,
            floors=[2500.0] * n,
            slopes=[20.0] * n,
            s_star=[0.0] * n,
            steep=[2.0] * n,
            gate=[70.0] * n,
            eps=[0.0] * (n * n_accounts * target.N_SHOTS),
            n_accounts=n_accounts,
        )
        # Keys 30 ms early: shot 0 offset = 2*(-30) = -60, shot 1 offset = 2*310 = 620.
        early = target.score_both([-30.0, -24.0, -18.0], above)
        self.assertEqual(early[0]["e_n_600"], 0.0)
        self.assertEqual(early[0]["p_any_600"], 0.0)
        self.assertEqual(early[0]["p_all_600"], 0.0)
        self.assertGreater(early[0]["p_hit"], 0.0)


if __name__ == "__main__":
    unittest.main()
