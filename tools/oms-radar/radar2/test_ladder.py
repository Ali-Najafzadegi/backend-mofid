"""Constraint, shape, no-look-ahead, and cliff tests for the ladder allocator.

Synthetic shots only. Does not load 2026-12-14 and does not touch a broker.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))

import backtest
import ladder
import train

_CORE = {
    "family": "core_guards",
    "m": 11,
    "h_core": 0.5,
    "bias": 0.0,
    "aim": 0.0,
    "g1": 3.0,
    "g2": 5.0,
    "n_early": 2,
    "early": 2.0,
    "early_far": 3.0,
    "n_scouts": 0,
}


def _zeros(n_accounts: int, n_shots: int) -> list:
    return [[[0.0 for _ in range(n_shots)] for _ in range(n_accounts)]]


def _linear_curve() -> backtest.StampCurve:
    knots = [(float(send), 100.0 + float(send)) for send in range(-800, 801, 10)]
    return backtest.StampCurve(knots)


def _score(curve, accounts, t_gate: float) -> tuple:
    means = [tuple(curve.at(float(send)) for send in account["sends"]) for account in accounts]
    noises = _zeros(len(accounts), max(len(account["sends"]) for account in accounts))
    # Pad each account's noise to its own length. _zeros uses the max length.
    return ladder.simulate(
        means,
        [int(account["key_index"]) for account in accounts],
        t_gate,
        noises,
    )


def _synth(date: str, symbol: str, s_star: float, t_gate: float = 80.0) -> list[dict]:
    rows = []
    send = s_star - 80.0
    index = 0
    while send <= s_star + 40.0 + 1e-9:
        stamp = t_gate + (send - s_star)
        reject = send < s_star - 1e-9
        row = {
            "date": date,
            "symbol": symbol,
            "account": f"t{index % 3}",
            "shot": index,
            "sent_gate_ms": send,
            "class": "11000" if reject else "ok",
            "rt_ms": (stamp - send) + 9.0,
        }
        if not reject:
            row["create_gate_ms"] = stamp
        rows.append(row)
        send += 10.0
        index += 1
    return rows


class LadderTests(unittest.TestCase):
    def test_grid_constraints_all_families(self) -> None:
        specs = [
            {"family": "uniform", "bias": 0.3, "h": 0.4, "aim": 0.5, "n_scouts": 0},
            {"family": "quantile", "q_lo": 0.2, "q_hi": 0.9, "bias": 0.1, "aim": 0.4, "n_scouts": 0},
            dict(_CORE),
            {
                "family": "uniform",
                "bias": 0.0,
                "h": 0.3,
                "aim": 0.0,
                "n_scouts": 1,
            },
        ]
        for params in specs:
            accounts = ladder.make_ladder(-250.0, 40.0, 2.0, n_accounts=17, params=params)
            problems = ladder.validate_ladder(accounts, 17)
            self.assertEqual(problems, [], params["family"])
            for account in accounts:
                sends = account["sends"]
                self.assertLessEqual(len(sends), 4)
                self.assertGreaterEqual(min(b - a for a, b in zip(sends, sends[1:])), 300.0)
                self.assertLessEqual(max(sends) - min(sends), 1120.0)
                for left, right in zip(sends, sends[1:]):
                    self.assertAlmostEqual(right - left, 340.0, places=6)

    def test_scout_sits_one_gap_before_the_key(self) -> None:
        params = {"family": "uniform", "bias": 0.0, "h": 0.3, "aim": 0.0, "n_scouts": 1}
        accounts = ladder.make_ladder(0.0, 30.0, 2.0, params=params)
        for account in accounts:
            self.assertEqual(account["key_index"], 1)
            self.assertAlmostEqual(account["sends"][1] - account["sends"][0], 340.0, places=6)
            self.assertAlmostEqual(account["sends"][1], account["key"], places=6)

    def test_unique_when_keys_land_on_each_others_insurance(self) -> None:
        # Step 170 ms: account i's insurance is exactly account i+2's key before nudging.
        params = {"family": "uniform", "bias": 0.0, "h": 1.7, "aim": 0.0, "n_scouts": 0}
        accounts = ladder.make_ladder(0.0, 100.0, 1.0, params=params)
        self.assertEqual(ladder.validate_ladder(accounts, 17), [])

    def test_larger_sigma_widens_uniform_and_core(self) -> None:
        uniform = {"family": "uniform", "bias": 0.0, "h": 0.5, "aim": 0.0, "n_scouts": 0}
        narrow = ladder.make_ladder(0.0, 20.0, 2.0, params=uniform)
        wide = ladder.make_ladder(0.0, 40.0, 2.0, params=uniform)
        self.assertGreater(ladder.width_ms(wide), ladder.width_ms(narrow) * 1.8)

        core_narrow = ladder.make_ladder(0.0, 20.0, 2.0, params=_CORE)
        core_wide = ladder.make_ladder(0.0, 50.0, 2.0, params=_CORE)
        self.assertGreater(ladder.width_ms(core_wide), ladder.width_ms(core_narrow) * 1.5)

        quantile = {
            "family": "quantile",
            "q_lo": 0.10,
            "q_hi": 0.90,
            "bias": 0.0,
            "aim": 0.0,
            "n_scouts": 0,
        }
        q_narrow = ladder.make_ladder(0.0, 15.0, 2.0, params=quantile)
        q_wide = ladder.make_ladder(0.0, 45.0, 2.0, params=quantile)
        self.assertGreater(ladder.width_ms(q_wide), ladder.width_ms(q_narrow) * 2.0)

    def test_larger_steepness_shrinks_core_step(self) -> None:
        mild = ladder.make_ladder(0.0, 40.0, 2.0, params=_CORE)
        steep = ladder.make_ladder(0.0, 40.0, 4.0, params=_CORE)
        mild_step = ladder.core_step_ms(mild)
        steep_step = ladder.core_step_ms(steep)
        self.assertIsNotNone(mild_step)
        self.assertIsNotNone(steep_step)
        self.assertAlmostEqual(mild_step, 10.0, delta=0.2)
        self.assertAlmostEqual(steep_step, 5.0, delta=0.2)
        self.assertLess(steep_step, mild_step)

        uniform = {"family": "uniform", "bias": 0.0, "h": 0.5, "aim": 0.0, "n_scouts": 0}
        u_mild = ladder.rung_step_ms(ladder.make_ladder(0.0, 40.0, 2.0, params=uniform))
        u_steep = ladder.rung_step_ms(ladder.make_ladder(0.0, 40.0, 4.0, params=uniform))
        self.assertAlmostEqual(u_mild, 10.0, delta=0.2)
        self.assertAlmostEqual(u_steep, 5.0, delta=0.2)

    def test_quantile_is_denser_near_the_center(self) -> None:
        params = {
            "family": "quantile",
            "q_lo": 0.05,
            "q_hi": 0.95,
            "bias": 0.0,
            "aim": 0.0,
            "n_scouts": 0,
        }
        accounts = ladder.make_ladder(0.0, 30.0, 2.0, params=params)
        keys = sorted(account["key"] for account in accounts)
        gaps = [b - a for a, b in zip(keys, keys[1:])]
        self.assertLess(gaps[len(gaps) // 2], gaps[0])
        self.assertLess(gaps[len(gaps) // 2], gaps[-1])

    def test_noise_free_cost_matches_backtest_rank_cost(self) -> None:
        curve = _linear_curve()
        for send, t_gate in ((10.0, 100.0), (-50.0, 100.0), (-1100.0, 100.0)):
            expected = backtest.rank_cost(curve, send, t_gate, send)["cost"]
            accounts = ladder.grids_from_keys([send], role="probe", n_scouts=0)
            day_best, mean_account, _wipe = _score(curve, accounts, t_gate)
            self.assertAlmostEqual(day_best, expected, places=4)
            self.assertAlmostEqual(mean_account, expected, places=4)

    def test_oracle_scores_near_the_gate_and_early_ladder_is_the_cliff(self) -> None:
        curve = _linear_curve()
        t_gate = 100.0
        s_star = 0.0
        oracle = train.oracle_accounts(s_star)
        day_best, _mean, wipe = _score(curve, oracle, t_gate)
        self.assertGreaterEqual(day_best, 22.0)
        self.assertLessEqual(day_best, 60.0)
        self.assertEqual(wipe, 0.0)

        early = ladder.make_ladder(
            -60.0,
            8.0,
            1.0,
            params={"family": "uniform", "bias": 0.0, "h": 0.25, "aim": 0.0, "n_scouts": 0},
        )
        early_best, _mean, early_wipe = _score(curve, early, t_gate)
        self.assertEqual(early_wipe, 1.0)
        self.assertGreaterEqual(early_best, 5000.0)
        self.assertGreater(early_best, day_best * 20.0)

    def test_plan_ignores_rows_on_or_after_the_date(self) -> None:
        symbol = "SYN"
        day1 = "2026-11-01"
        day2 = "2026-11-02"
        day3 = "2026-11-03"
        shots = (
            _synth(day1, symbol, -200.0)
            + _synth(day2, symbol, -160.0)
            + _synth(day3, symbol, -100.0)
        )
        # A hold-out-dated row with a wild send must not move an earlier plan.
        leaked = _synth("2026-12-14", symbol, 400.0)
        for row in leaked:
            row["sent_gate_ms"] = float(row["sent_gate_ms"]) + 500.0
        params = {"family": "uniform", "bias": 0.0, "h": 0.4, "aim": 0.0, "n_scouts": 0}
        full = train.plan_for_date(shots + leaked, day2, params)
        trimmed = train.plan_for_date(
            [row for row in shots + leaked if row["date"] < day2], day2, params
        )
        full_keys = [round(account["key"], 6) for account in full["accounts"]]
        trim_keys = [round(account["key"], 6) for account in trimmed["accounts"]]
        self.assertEqual(full_keys, trim_keys)
        self.assertEqual(full["n_past"], trimmed["n_past"])
        self.assertEqual(full["prediction"]["center"], trimmed["prediction"]["center"])

        plan_day3 = train.plan_for_date(shots + leaked, day3, params)
        plan_day3_without_itself = train.plan_for_date(
            [row for row in shots if row["date"] < day3], day3, params
        )
        keys_a = [round(account["key"], 6) for account in plan_day3["accounts"]]
        keys_b = [round(account["key"], 6) for account in plan_day3_without_itself["accounts"]]
        self.assertEqual(keys_a, keys_b)

        only_day1 = train.plan_for_date(_synth(day1, symbol, -200.0), day3, params)
        keys_c = [round(account["key"], 6) for account in only_day1["accounts"]]
        self.assertNotEqual(keys_a, keys_c)

    def test_nested_and_toplevel_quantiles_match(self) -> None:
        top = {
            "sigma": 20.0,
            "steepness_pred": 2.0,
            "center": 99.0,
            "q10": -30.0,
            "q25": -15.0,
            "q50": 0.0,
            "q75": 15.0,
            "q90": 30.0,
        }
        nested = {
            "sigma": 20.0,
            "steepness_pred": 2.0,
            "center": 99.0,
            "quantiles": {"q10": -30.0, "q25": -15.0, "q50": 0.0, "q75": 15.0, "q90": 30.0},
        }
        left = train.normalize_pred_row(top, 1, "SYN")
        right = train.normalize_pred_row(nested, 1, "SYN")
        self.assertEqual(left["center"], 0.0)
        self.assertEqual(right["center"], 0.0)
        self.assertEqual(left["knots"], right["knots"])
        keys_left = ladder.mixture_keys(17, 0.10, 0.90, 0.0, 0.0, 20.0, left["knots"], 20.0)
        keys_right = ladder.mixture_keys(17, 0.10, 0.90, 0.0, 0.0, 20.0, right["knots"], 20.0)
        for a, b in zip(keys_left, keys_right):
            self.assertAlmostEqual(a, b, places=6)
        shape = {"family": "quantile", "q_lo": 0.10, "q_hi": 0.90, "bias": 0.0, "aim": 0.0, "n_scouts": 0}
        dist = {
            "weight": 0.0,
            "pers_mu": 0.0,
            "pers_sigma": 20.0,
            "knots": left["knots"],
            "tracker_sigma": 20.0,
            "sigma": 20.0,
            "steepness_pred": 2.0,
            "center": 0.0,
        }
        other = dict(dist)
        other["knots"] = right["knots"]
        a_keys = [row["key"] for row in train.accounts_from_forecast(dist, shape)]
        b_keys = [row["key"] for row in train.accounts_from_forecast(other, shape)]
        for a, b in zip(a_keys, b_keys):
            self.assertAlmostEqual(a, b, places=4)

    def test_missing_holdout_forecast_fails(self) -> None:
        shots = _synth("2026-11-01", "SYN", -200.0)
        shape = {"family": "uniform", "bias": 0.0, "h": 0.35, "aim": 0.0, "n_scouts": 0}
        forecaster = {"name": "tracker", "persistence_weight": 0.0, "switch": False}
        with self.assertRaises(RuntimeError):
            train.assemble_plan("2026-11-02", shots, shape, forecaster, None, "reconstruction")

    def test_bimodal_mixture_places_rungs_in_both_modes(self) -> None:
        knots = [(prob, 20.0 * ladder.norm_ppf(prob)) for prob in (0.10, 0.25, 0.50, 0.75, 0.90)]
        keys = ladder.mixture_keys(17, 0.05, 0.95, 0.5, -400.0, 20.0, knots, 20.0)
        self.assertGreaterEqual(sum(1 for key in keys if key < -300.0), 4)
        self.assertGreaterEqual(sum(1 for key in keys if key > -100.0), 4)
        ordered = sorted(keys)
        gaps = [b - a for a, b in zip(ordered, ordered[1:])]
        self.assertGreater(max(gaps), 50.0)

    def test_date_parameter_refuses_rows_on_or_after_the_plan_date(self) -> None:
        later = [{"date": "2026-12-14"}, {"date": "2026-12-15"}]
        with self.assertRaises(RuntimeError):
            train.assert_shots_before(later, "2026-12-15")
        train.assert_shots_before([{"date": "2026-12-14"}], "2026-12-15")
        self.assertEqual(train.previous_day("2026-12-15"), "2026-12-14")
        with self.assertRaises(RuntimeError):
            train.load_shots("2026-12-15", before="2026-12-15")

    def test_evaluate_is_deterministic_and_a_close_key_beats_a_late_one(self) -> None:
        worlds = {
            "s_star": [0.0, 0.0],
            "steep": [2.0, 2.0],
            "floor": [2000.0, 2000.0],
            "slope": [20.0, 20.0],
            "noise": [[[0.0, 0.0, 0.0, 0.0]], [[0.0, 0.0, 0.0, 0.0]]],
            "n_draws": 2,
            "n_accounts": 1,
        }
        close = ladder.score_keys([2.0], worlds)
        late = ladder.score_keys([32.0], worlds)
        again = ladder.score_keys([2.0], worlds)
        self.assertEqual(close["mean_day_best"], again["mean_day_best"])
        self.assertEqual(close["record_indicators"], again["record_indicators"])
        self.assertLess(close["mean_day_best"], late["mean_day_best"])
        self.assertAlmostEqual(close["mean_day_best"], 2080.0, places=3)

    def test_plan_refuses_without_a_holdout_forecast(self) -> None:
        shots = _synth("2026-11-01", "SYN", -200.0)
        shape = {"family": "quantile", "q_lo": 0.05, "q_hi": 0.95, "bias": 0.0, "aim": 0.0, "n_scouts": 0}
        forecaster = {"name": "tracker", "persistence_weight": 0.0, "switch": False}
        with self.assertRaises(RuntimeError) as caught:
            train.assemble_plan("2026-12-15", shots, shape, forecaster, None, "reconstruction")
        self.assertIn("hold-out forecast", str(caught.exception))

    def test_holdout_loader_refuses_the_blind_morning(self) -> None:
        train.assert_causal_until("2026-12-13")
        with self.assertRaises(RuntimeError):
            train.assert_causal_until("2026-12-14")
        self.assertEqual(train.data_until_for_plan("2026-12-14"), "2026-12-13")
        with self.assertRaises(RuntimeError):
            train.data_until_for_plan("2026-12-15")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    print(f"tests_run {result.testsRun} failures {len(result.failures)} errors {len(result.errors)}")
    raise SystemExit(0 if result.wasSuccessful() else 1)
