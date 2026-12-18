"""Walk-forward checks: no look-ahead, a linear day, silence hold, ledger rewrite."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, "/root/sarkhati-final-chanse/tools/oms-radar")

import backtest
import estimator
import ledger

DAY = "2026-01-06"
LATER = "2026-01-07"
K_SLOPE = 0.27
# W(s) = 335 + 0.27*s, so stamp(s) = s + W(s) = 1.27*s + 335.
# stamp = 80 at s* = (80 - 335) / 1.27. stamp = 81 at s = -200.


def _w(send: float) -> float:
    return 335.0 + K_SLOPE * send


def _rt(send: float) -> float:
    return _w(send) + 9.0


def _stamp(send: float) -> float:
    return send + _w(send)


def _shot(
    account: str,
    send: float,
    cls: str,
    *,
    date: str = DAY,
    index: int = 0,
    rt: float | None = None,
    create: float | None = None,
) -> dict:
    row = {
        "date": date,
        "account": account,
        "shot": index,
        "class": cls,
        "symbol": "SYN",
        "sent_gate_ms": send,
        "rt_ms": _rt(send) if rt is None else rt,
        "create_gate_ms": create,
        "wait_ms": None if create is None else create - send,
    }
    return row


def _linear_book() -> tuple[list[dict], float]:
    """Probes on the line, one late plan at -140, one accept stamped at 80."""
    s_star = (80.0 - 335.0) / (1.0 + K_SLOPE)
    shots = [
        _shot("P", -500.0, "11000", index=0),
        _shot("P", -460.0, "11000", index=1),
        _shot("U", -400.0, "11000", index=0),
        _shot("O", s_star, "ok", index=0, create=_stamp(s_star)),
        _shot("K", -140.0, "ok", index=0, create=_stamp(-140.0)),
        _shot("Z", -100.0, "11000", index=0, date=LATER, rt=50.0),
    ]
    return shots, s_star


def _num(value: object) -> float | None:
    return backtest._num(value)


class KeyAndCurveTests(unittest.TestCase):
    def test_imputed_ok_can_be_the_key(self) -> None:
        shots = [
            {"account": "A", "shot": 0, "class": "11000", "sent_gate_ms": -500.0, "rt_ms": 200.0},
            {"account": "A", "shot": 1, "class": "ok", "sent_gate_ms": -200.0, "rt_ms": 300.0, "create_gate_ms": None},
        ]
        # reject stamp = -309; imputed ok stamp = 91. Gate at 80. The ok is closer.
        key = backtest.select_key(shots, 80.0)
        self.assertIsNotNone(key)
        assert key is not None
        self.assertEqual(key["shot"], 1)
        self.assertTrue(backtest.stamp_is_imputed(shots[1]))

    def test_tie_goes_to_the_later_send(self) -> None:
        shots = [
            {"account": "A", "shot": 0, "class": "11000", "sent_gate_ms": -300.0, "rt_ms": 189.0},
            {"account": "A", "shot": 1, "class": "11000", "sent_gate_ms": -100.0, "rt_ms": 189.0},
        ]
        # stamps: -300+189-9 = -120; -100+189-9 = 80. Not a tie.
        # Force a tie around 80: stamps 70 and 90 are both 10 ms away. Later send wins.
        shots = [
            {"account": "A", "shot": 0, "class": "11000", "sent_gate_ms": -200.0, "rt_ms": 159.0},
            {"account": "A", "shot": 2, "class": "11000", "sent_gate_ms": -50.0, "rt_ms": 129.0},
        ]
        # -200+159-9 = -50, distance to 80 is 130. Wrong.
        # stamp = sent+rt-9 = 70 and 90.
        shots = [
            {"account": "A", "shot": 0, "class": "ok", "sent_gate_ms": -400.0, "rt_ms": 10.0, "create_gate_ms": 70.0},
            {"account": "A", "shot": 1, "class": "ok", "sent_gate_ms": -100.0, "rt_ms": 10.0, "create_gate_ms": 90.0},
        ]
        key = backtest.select_key(shots, 80.0)
        assert key is not None
        self.assertEqual(key["sent_gate_ms"], -100.0)


class LinearDayTests(unittest.TestCase):
    def test_oracle_miss_is_about_one_and_radar_recovers_s_star(self) -> None:
        shots, s_star = _linear_book()
        morning = backtest.score_morning([s for s in shots if s["date"] == DAY], DAY, K_SLOPE)
        oracle_miss = morning["accounts"][0]["oracle"]["miss"]
        self.assertAlmostEqual(oracle_miss, 1.0, delta=0.05)
        self.assertAlmostEqual(morning["oracle_send"], -200.0, delta=0.05)
        key = next(row for row in morning["accounts"] if row["account"] == "K")
        # Tolerance: 1 ms on the send that solves stamp(s) = 80.
        self.assertAlmostEqual(key["s_release"], s_star, delta=1.0)
        self.assertEqual(key["reason"], "pull")
        self.assertLess(key["s_release"], key["plan_s"])
        # The recovered send lands on the gate, not 80 ms early of the plan.
        self.assertAlmostEqual(key["radar"]["miss"], 0.0, delta=1.0)


class LookaheadTests(unittest.TestCase):
    def test_future_answers_and_later_dates_do_not_change_the_release(self) -> None:
        shots, s_star = _linear_book()
        plan_s = -140.0
        t_dec = plan_s - backtest.PULL_MS
        base = backtest.radar_release(plan_s, shots, K_SLOPE, t_dec, date=DAY)
        self.assertAlmostEqual(base["s_release"], s_star, delta=1.0)

        mutated = []
        for shot in shots:
            if shot["date"] > DAY:
                continue
            send = _num(shot.get("sent_gate_ms"))
            rt = _num(shot.get("rt_ms"))
            if send is None or send >= t_dec:
                continue
            answered = rt is not None and send + rt <= t_dec
            if answered:
                mutated.append(shot)
                continue
            scrambled = dict(shot)
            scrambled["rt_ms"] = 1.0e9
            scrambled["class"] = "13021"
            scrambled["create_gate_ms"] = 1.0e9
            scrambled["wait_ms"] = 1.0e9
            scrambled["rank"] = 999999
            mutated.append(scrambled)
        # A later morning with a ridiculous slope, and a not-yet-sent shot.
        mutated.append(_shot("Z", 0.0, "11000", date=LATER, rt=1.0, create=None))
        mutated.append(_shot("K", plan_s, "ok", create=12345.0, rt=1.0))
        again = backtest.radar_release(plan_s, mutated, K_SLOPE, t_dec, date=DAY)
        self.assertEqual(again["reason"], base["reason"])
        self.assertAlmostEqual(again["s_release"], base["s_release"], delta=1e-6)
        self.assertAlmostEqual(again["W"], base["W"], delta=1e-6)
        self.assertAlmostEqual(again["s_pt"], base["s_pt"], delta=1e-6)

        # The same window does use answers that are already back.
        poisoned = []
        for shot in shots:
            if shot["date"] != DAY:
                continue
            send = _num(shot.get("sent_gate_ms"))
            rt = _num(shot.get("rt_ms"))
            if send is not None and rt is not None and send + rt <= t_dec and shot.get("class") == "11000":
                row = dict(shot)
                row["rt_ms"] = 5000.0
                poisoned.append(row)
            else:
                poisoned.append(shot)
        moved = backtest.radar_release(plan_s, poisoned, K_SLOPE, t_dec, date=DAY)
        self.assertNotAlmostEqual(moved["s_release"], base["s_release"], delta=5.0)

    def test_later_dates_do_not_change_an_earlier_morning(self) -> None:
        shots, _s_star = _linear_book()
        # Second morning: two far-apart stamps so doppler_k is large, plus noise.
        later = [
            _shot("Q", -800.0, "11000", date=LATER, index=0, rt=20.0),
            _shot("Q", -200.0, "ok", date=LATER, index=1, rt=400.0, create=400.0),
        ]
        full = backtest.run_book(shots + later)
        early_only = backtest.run_book([s for s in shots if s["date"] == DAY])
        full_day = next(day for day in full["days"] if day["date"] == DAY)
        early_day = early_only["days"][0]
        self.assertAlmostEqual(full_day["k"], 0.27)
        self.assertAlmostEqual(early_day["k"], full_day["k"])
        full_k = {row["account"]: (row["reason"], row["s_release"]) for row in full_day["accounts"]}
        early_k = {row["account"]: (row["reason"], row["s_release"]) for row in early_day["accounts"]}
        self.assertEqual(set(full_k), set(early_k))
        for account, decision in early_k.items():
            self.assertEqual(full_k[account][0], decision[0])
            self.assertAlmostEqual(full_k[account][1], decision[1], delta=1e-6)

    def test_real_book_release_ignores_future_answers(self) -> None:
        shots = backtest.load_shots()
        self.assertGreater(len(shots), 0)
        book = backtest.run_book(shots)
        by_date: dict[str, list[dict]] = {}
        for shot in shots:
            by_date.setdefault(shot["date"], []).append(shot)
        dates = sorted(by_date)
        # Future mornings do not move today's k or today's releases.
        for index, date in enumerate(dates):
            prefix = [shot for shot in shots if shot["date"] <= date]
            today = next(day for day in book["days"] if day["date"] == date)
            again = next(day for day in backtest.run_book(prefix)["days"] if day["date"] == date)
            self.assertAlmostEqual(today["k"], again["k"], delta=1e-9)
            left = {row["account"]: row for row in today["accounts"]}
            right = {row["account"]: row for row in again["accounts"]}
            self.assertEqual(set(left), set(right))
            for account, row in left.items():
                self.assertEqual(row["reason"], right[account]["reason"])
                self.assertAlmostEqual(row["s_release"], right[account]["s_release"], delta=1e-6)
            # One account on this morning: scramble every answer that is not back yet,
            # and drop every shot that has not been sent by t_dec.
            row = today["accounts"][0]
            plan_s = row["plan_s"]
            t_dec = row["t_dec"]
            base = backtest.radar_release(plan_s, shots, today["k"], t_dec, date=date)
            kept = []
            for shot in shots:
                if shot.get("date") != date:
                    continue
                send = _num(shot.get("sent_gate_ms"))
                rt = _num(shot.get("rt_ms"))
                if send is None or send >= t_dec:
                    continue
                if rt is not None and send + rt <= t_dec:
                    kept.append(shot)
                    continue
                scrambled = dict(shot)
                scrambled["rt_ms"] = 1.0e9
                scrambled["class"] = "13021"
                scrambled["create_gate_ms"] = 1.0e9
                scrambled["wait_ms"] = None
                scrambled["rank"] = None
                kept.append(scrambled)
            check = backtest.radar_release(plan_s, kept, today["k"], t_dec, date=date)
            self.assertEqual(check["reason"], base["reason"], msg=date)
            self.assertAlmostEqual(check["s_release"], base["s_release"], delta=1e-6, msg=date)
            self.assertEqual(check["reason"], row["reason"])
            self.assertAlmostEqual(check["s_release"], row["s_release"], delta=1e-6)


class SilenceTests(unittest.TestCase):
    def test_no_returned_probes_hold_the_plan(self) -> None:
        plan_s = -140.0
        t_dec = plan_s - 80.0
        shots = [
            _shot("K", plan_s, "ok", create=150.0),
            _shot("U", -400.0, "11000", rt=1.0e9),
        ]
        decision = backtest.radar_release(plan_s, shots, K_SLOPE, t_dec, date=DAY)
        self.assertEqual(decision["s_release"], plan_s)
        self.assertEqual(decision["reason"], "hold_plan")
        self.assertEqual(decision["detail"], "no_wave")

        # A single returned reject is still not a wave.
        alone = [
            _shot("P", -500.0, "11000", rt=30.0),
            _shot("K", plan_s, "ok", create=150.0),
        ]
        # answer = -470, which is before t_dec=-220, so it has returned, but it is one shot.
        decision = backtest.radar_release(plan_s, alone, K_SLOPE, t_dec, date=DAY)
        self.assertEqual(decision["reason"], "hold_plan")
        self.assertEqual(decision["s_release"], plan_s)


class LedgerTests(unittest.TestCase):
    def test_rewrite_does_not_duplicate_a_date(self) -> None:
        path = Path("/root/sarkhati-final-chanse/tools/oms-radar/out/_ledger_idempotency.jsonl")
        if path.exists():
            path.unlink()
        try:
            first = [
                {"date": "2026-12-01", "symbol": "SYN", "n_accounts": 2, "k": 0.27},
                {"date": "2026-12-02", "symbol": "SYN", "n_accounts": 3, "k": 0.3},
            ]
            ledger.write_ledger(path, first)
            ledger.write_ledger(path, first)
            text = path.read_text(encoding="utf-8")
            lines = [line for line in text.splitlines() if line.strip()]
            self.assertEqual(len(lines), 2)
            dates = [json.loads(line)["date"] for line in lines]
            self.assertEqual(dates, ["2026-12-01", "2026-12-02"])
            again = path.read_text(encoding="utf-8")
            ledger.write_ledger(path, list(reversed(first)))
            self.assertEqual(path.read_text(encoding="utf-8"), again)

            # A duplicate date in one call, plus an update, still one line per date.
            updated = {"date": "2026-12-01", "symbol": "SYN", "n_accounts": 9, "k": 0.27}
            ledger.write_ledger(path, [updated, updated])
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual([row["date"] for row in rows], ["2026-12-01", "2026-12-02"])
            self.assertEqual(rows[0]["n_accounts"], 9)
            # The untouched date is still there.
            self.assertEqual(rows[1]["n_accounts"], 3)
            self.assertFalse(path.with_name(path.name + ".tmp").exists())
        finally:
            if path.exists():
                path.unlink()


class EstimatorHookTests(unittest.TestCase):
    def test_release_uses_estimator_identity(self) -> None:
        # Guards the wiring: solve_release of the returned wave is the aim
        # when silence is not binding.
        shots, s_star = _linear_book()
        plan_s = -140.0
        t_dec = plan_s - 80.0
        returned = [s for s in shots if s["account"] == "P"]
        wait, s_wave = estimator.wave_level(returned)
        aim = estimator.solve_release(wait, s_wave, K_SLOPE, T=80.0)
        self.assertAlmostEqual(aim, s_star, delta=1e-6)
        decision = backtest.radar_release(plan_s, shots, K_SLOPE, t_dec, date=DAY)
        self.assertAlmostEqual(decision["s_release"], aim, delta=1e-6)


class GateAndCostTests(unittest.TestCase):
    def test_gate_interval_classification(self) -> None:
        tight = [
            {"date": "2026-03-02", "class": "11000", "sent_gate_ms": -300.0, "rt_ms": 389.0},
            {"date": "2026-03-02", "class": "ok", "sent_gate_ms": -50.0, "rt_ms": 160.0, "create_gate_ms": 100.0},
        ]
        # reject stamp = -300 + 389 - 9 = 80. gap = 20. Observed, T_gate = g_hi.
        g_lo, g_hi = backtest.gate_bounds(tight)
        self.assertAlmostEqual(g_lo, 80.0)
        self.assertAlmostEqual(g_hi, 100.0)
        self.assertEqual(backtest.classify_gate(g_lo, g_hi), "gate_observed")
        self.assertAlmostEqual(backtest.resolve_t_gate(g_lo, g_hi, 80.0, "gate_observed"), 100.0)
        # exactly 30 ms is still observed
        self.assertEqual(backtest.classify_gate(70.0, 100.0), "gate_observed")
        self.assertEqual(backtest.classify_gate(69.9, 100.0), "gate_unobserved")

        wide = [
            {"date": "2026-03-03", "class": "11000", "sent_gate_ms": -400.0, "rt_ms": 449.0},
            {"date": "2026-03-03", "class": "ok", "sent_gate_ms": 0.0, "rt_ms": 400.0, "create_gate_ms": 200.0},
        ]
        # reject stamp = -400 + 449 - 9 = 40. gap = 160.
        g_lo, g_hi = backtest.gate_bounds(wide)
        self.assertAlmostEqual(g_lo, 40.0)
        self.assertAlmostEqual(g_hi, 200.0)
        self.assertEqual(backtest.classify_gate(g_lo, g_hi), "gate_unobserved")
        self.assertAlmostEqual(backtest.resolve_t_gate(g_lo, g_hi, 80.0, "gate_unobserved"), 80.0)
        self.assertAlmostEqual(backtest.resolve_t_gate(g_lo, g_hi, 100.0, "gate_unobserved"), 100.0)
        self.assertEqual(backtest.classify_gate(None, 200.0), "gate_unobserved")

    def test_reject_cost_uses_the_insurance_shot(self) -> None:
        curve = backtest.StampCurve([(0.0, 70.0), (340.0, 90.0), (680.0, 120.0)])
        landed = backtest.rank_cost(curve, 0.0, 80.0, first_send=0.0)
        self.assertFalse(landed["flagged"])
        self.assertEqual(landed["step"], 1)
        self.assertAlmostEqual(landed["send"], 340.0)
        self.assertAlmostEqual(landed["cost"], 22.0 * (90.0 - 80.0))
        # The rejected key alone is not the cost.
        self.assertGreater(landed["cost"], 0.0)
        self.assertNotAlmostEqual(landed["cost"], 22.0 * (70.0 - 80.0))

        flat = backtest.StampCurve([(0.0, 10.0), (1020.0, 10.0)])
        missed = backtest.rank_cost(flat, 0.0, 80.0, first_send=0.0)
        self.assertTrue(missed["flagged"])
        self.assertFalse(missed["landed"])
        self.assertAlmostEqual(missed["send"], 1020.0)
        self.assertAlmostEqual(missed["cost"], 10000.0)

    def test_prior_gate_ignores_later_and_unobserved_mornings(self) -> None:
        def day(date: str, reject_stamp: float, accept: float) -> list[dict]:
            # stamp = sent + rt - 9, with sent = reject_stamp - 100 so rt = 109.
            sent = reject_stamp - 100.0
            return [
                {
                    "date": date, "account": "A", "shot": 0, "class": "11000", "symbol": "SYN",
                    "sent_gate_ms": sent, "rt_ms": 109.0, "create_gate_ms": None,
                },
                {
                    "date": date, "account": "A", "shot": 1, "class": "ok", "symbol": "SYN",
                    "sent_gate_ms": sent + 200.0, "rt_ms": 50.0, "create_gate_ms": accept,
                    "wait_ms": accept - (sent + 200.0),
                },
            ]

        # Day 1 observed (gap 20). Day 2 unobserved (gap 360). Day 3 observed (gap 20).
        shots = (
            day("2026-04-01", 80.0, 100.0)
            + day("2026-04-02", 40.0, 400.0)
            + day("2026-04-03", 180.0, 200.0)
        )
        gates = backtest.walk_forward_gates(shots)
        by_date = {row["date"]: row for row in gates}
        self.assertEqual(by_date["2026-04-01"]["gate_group"], "gate_observed")
        self.assertAlmostEqual(by_date["2026-04-01"]["G"], 80.0)
        self.assertAlmostEqual(by_date["2026-04-01"]["T_gate"], 100.0)
        self.assertEqual(by_date["2026-04-02"]["gate_group"], "gate_unobserved")
        # Day 2 must not fold its own 400 ms accept, or day 3, into G.
        self.assertAlmostEqual(by_date["2026-04-02"]["G"], 100.0)
        self.assertAlmostEqual(by_date["2026-04-02"]["T_gate"], 100.0)
        self.assertEqual(by_date["2026-04-03"]["gate_group"], "gate_observed")
        self.assertAlmostEqual(by_date["2026-04-03"]["G"], 100.0)
        self.assertAlmostEqual(by_date["2026-04-03"]["T_gate"], 200.0)

        # A later observed gate does not move earlier G or T_gate.
        shifted = (
            day("2026-04-01", 80.0, 100.0)
            + day("2026-04-02", 40.0, 400.0)
            + day("2026-04-03", 180.0, 195.0)
        )
        again = {row["date"]: row for row in backtest.walk_forward_gates(shifted)}
        self.assertAlmostEqual(again["2026-04-01"]["G"], by_date["2026-04-01"]["G"])
        self.assertAlmostEqual(again["2026-04-01"]["T_gate"], by_date["2026-04-01"]["T_gate"])
        self.assertAlmostEqual(again["2026-04-02"]["G"], by_date["2026-04-02"]["G"])
        self.assertAlmostEqual(again["2026-04-02"]["T_gate"], by_date["2026-04-02"]["T_gate"])
        self.assertAlmostEqual(again["2026-04-03"]["T_gate"], 195.0)
        self.assertNotAlmostEqual(again["2026-04-03"]["T_gate"], by_date["2026-04-03"]["T_gate"])


if __name__ == "__main__":
    unittest.main()
