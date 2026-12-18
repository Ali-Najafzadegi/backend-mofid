"""Checks for the v2.1 interval tracker. Synthetic shots only, plus the loader guard.

The guard raises before any hold-out file is opened.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tracker21
import truth


Q_NAMES = (
    "q05", "q10", "q20", "q25", "q30", "q40", "q50",
    "q60", "q70", "q75", "q80", "q90", "q95",
)


def _shot(date, symbol, send, kind, stamp, account="A1", rank=80):
    row = {
        "date": date,
        "symbol": symbol,
        "account": account,
        "class": kind,
        "sent_gate_ms": float(send),
        "shot": 1,
        "rt_ms": float(stamp) - float(send) + 9.0,
    }
    if kind == "ok":
        row["create_gate_ms"] = float(stamp)
        row["wait_ms"] = float(stamp) - float(send)
        row["rank"] = rank
        row["rank_captured"] = True
    else:
        row["create_gate_ms"] = None
        row["wait_ms"] = None
        row["rank"] = None
        row["rank_captured"] = False
    return row


def _tight(date, symbol, center=-200.0):
    return [
        _shot(date, symbol, center - 5.0, "11000", 60.0),
        _shot(date, symbol, center - 35.0, "11000", 45.0),
        _shot(date, symbol, center + 5.0, "ok", 80.0),
        _shot(date, symbol, center + 25.0, "ok", 110.0, rank=400),
    ]


def _wide(date, symbol, rej=-500.0, ok=-250.0):
    return [
        _shot(date, symbol, rej - 20.0, "11000", 20.0),
        _shot(date, symbol, rej, "11000", 40.0),
        _shot(date, symbol, ok, "ok", 200.0, rank=500),
        _shot(date, symbol, ok + 30.0, "ok", 260.0, rank=800),
    ]


def _params():
    return {
        "sd_diff": 35.0,
        "p_early": 0.25,
        "scale_early": 160.0,
        "tilt": 0.5,
        "clearance": 1.0,
        "stamp_noise": 18.0,
        "decision_quantile": 0.50,
    }


class SchemaTests(unittest.TestCase):
    def test_quantiles_are_top_level_and_monotone(self):
        row = tracker21.predict("2026-05-02", _tight("2026-05-01", "ALPHA"), _params())
        for name in Q_NAMES:
            self.assertIn(name, row)
            self.assertEqual(row[name], row["quantiles"][name])
        ordered = [row[name] for name in Q_NAMES]
        self.assertEqual(ordered, sorted(ordered))
        self.assertEqual(row["center"], row["median"])
        self.assertEqual(row["q50"], row["median"])
        self.assertIn("decision_point", row)
        self.assertIn("mean", row)
        self.assertIn("sigma", row)
        self.assertIn("steepness_pred", row)
        self.assertIn("steepness_local_hi", row)
        self.assertIn("basis", row)

    def test_plan_date_refuses_shots_on_or_after_that_date(self):
        with self.assertRaises(RuntimeError):
            truth.assert_shots_before([{"date": "2026-12-15"}], "2026-12-15")
        shots = tracker21.load_shots("2026-12-15")
        self.assertTrue(all(shot["date"] < "2026-12-15" for shot in shots))
        self.assertTrue(any(shot["date"] == "2026-12-14" for shot in shots))

    def test_symbol_and_day_index_overrides(self):
        row = tracker21.predict(
            "2026-05-02", _tight("2026-05-01", "ALPHA"), _params(),
            symbol="NEWLIST", day_index=1,
        )
        self.assertEqual(row["symbol"], "NEWLIST")
        self.assertEqual(row["day_index"], 1)
        self.assertEqual(row["basis"], "day1_prior")


class CausalTests(unittest.TestCase):
    def test_future_rows_do_not_change_the_forecast(self):
        params = _params()
        target = "2026-05-11"
        past = _tight("2026-05-10", "ALPHA", center=-180.0)
        same = _tight(target, "ALPHA", center=-420.0)
        later = _wide("2026-05-12", "ZED")
        full = past + same + later
        original = tracker21.predict(target, full, params)
        trimmed = [shot for shot in full if shot["date"] < target]
        self.assertEqual(tracker21.predict(target, trimmed, params), original)
        altered = []
        for shot in full:
            if shot["date"] >= target:
                shot = dict(shot)
                shot["sent_gate_ms"] = 4000.0
                shot["symbol"] = "OTHER"
                shot["class"] = "ok"
                shot["create_gate_ms"] = 900.0
                shot["rt_ms"] = 12.0
            altered.append(shot)
        self.assertEqual(tracker21.predict(target, altered, params), original)
        self.assertEqual(original["symbol"], "ALPHA")
        self.assertEqual(original["day_index"], 2)


class JumpTests(unittest.TestCase):
    def test_wide_bracket_moves_the_next_median_at_least_half_the_jump(self):
        params = _params()
        level = -200.0
        rej, ok = -500.0, -250.0
        shots = (
            _tight("2026-06-01", "JUMP", center=level)
            + _tight("2026-06-02", "JUMP", center=level)
            + _wide("2026-06-03", "JUMP", rej=rej, ok=ok)
        )
        seen = truth.build_truth(shots)
        wide = seen[-1]
        self.assertGreater(wide["bracket_width"], 200.0)
        self.assertNotEqual(wide["quality"], "tight")
        midpoint = 0.5 * (rej + ok)
        jump = level - midpoint
        self.assertGreater(jump, 100.0)
        nxt = tracker21.predict("2026-06-04", shots, params, symbol="JUMP")
        self.assertEqual(nxt["day_index"], 4)
        self.assertLessEqual(nxt["median"], level - 0.5 * jump)
        ordered = [nxt[name] for name in Q_NAMES]
        self.assertEqual(ordered, sorted(ordered))


class RollTests(unittest.TestCase):
    def test_roll_is_deterministic(self):
        with tempfile.TemporaryDirectory() as left, tempfile.TemporaryDirectory() as right:
            first = tracker21.roll("2026-12-15", out_dir=left)
            second = tracker21.roll("2026-12-15", out_dir=right)
            raw_a = (Path(left) / "pred_holdout_v21.jsonl").read_bytes()
            raw_b = (Path(right) / "pred_holdout_v21.jsonl").read_bytes()
            rows = [
                json.loads(line)
                for line in (Path(left) / "truth.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        self.assertEqual(raw_a, raw_b)
        self.assertEqual(first, second)
        self.assertEqual(first["date"], "2026-12-15")
        self.assertEqual(first["center"], first["median"])
        lines = [line for line in raw_b.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        day = [row for row in rows if row["date"] == "2026-12-14"]
        self.assertEqual(len(day), 1)
        self.assertEqual(day[0]["quality"], "tight")
        self.assertLess(abs(day[0]["bracket"][0] - (-549.05)), 2.0)
        self.assertLess(abs(day[0]["bracket"][1] - (-538.51)), 2.0)

    def test_roll_refuses_overwrite_and_after_the_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            holdout = folder / "pred_holdout_v21.jsonl"
            holdout.write_text("{}\n", encoding="utf-8")
            before = datetime(2026, 12, 15, 8, 0, tzinfo=tracker21.TEHRAN)
            after = datetime(2026, 12, 15, 8, 41, tzinfo=tracker21.TEHRAN)
            with self.assertRaises(RuntimeError):
                tracker21.roll("2026-12-15", out_dir=folder, now=before)
            with self.assertRaises(RuntimeError):
                tracker21.roll("2026-12-15", out_dir=folder, force=True, now=after)
            self.assertEqual(holdout.read_text(encoding="utf-8"), "{}\n")


if __name__ == "__main__":
    unittest.main()
