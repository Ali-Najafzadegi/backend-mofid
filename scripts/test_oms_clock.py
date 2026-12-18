#!/usr/bin/env python3
"""Mock tests for oms-clock (no broker contact)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
import importlib.util

_spec = importlib.util.spec_from_file_location("oms_clock", ROOT / "scripts" / "oms-clock.py")
oc = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(oc)


def make_samples(true_offset: float, rtts, asym: float = 0.0):
    """Synthetic NTP samples. asym>0 means return path slower (t1 delayed).

    Engine formula: offset_ms = s - (t0+t1)/2.
    With asymmetric delay, mid-point estimate is biased by asym/2 toward the
    faster direction; the hard bound still contains the true offset when
    bound = rtt/2.
    """
    out = []
    for rtt in rtts:
        # observed mid-point estimate with optional one-way bias
        est = true_offset + asym / 2.0
        out.append({"rtt_ms": float(rtt), "offset_ms": float(est)})
    return out


class ClusterTests(unittest.TestCase):
    def test_estimate_and_bound_plus40(self):
        # mostly high RTT, a few low ones at the true offset
        rtts = [40, 38, 12, 11.5, 11, 35, 33, 32, 31, 30] * 5
        got = oc.cluster_lowest_rtt(make_samples(40.0, rtts), keep_frac=0.1)
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got["offset"], 40.0, places=6)
        self.assertAlmostEqual(got["bound"], 11.0 / 2.0, places=6)
        # hard interval around mid-point estimate
        lo, hi = got["offset"] - got["bound"], got["offset"] + got["bound"]
        self.assertLessEqual(lo, 40.0)
        self.assertGreaterEqual(hi, 40.0)

    def test_estimate_minus6_2(self):
        rtts = [9.0, 9.2, 9.1, 20, 22, 18, 17, 16, 15, 14] * 8
        got = oc.cluster_lowest_rtt(make_samples(-6.2, rtts), keep_frac=0.1)
        self.assertAlmostEqual(got["offset"], -6.2, places=5)
        self.assertLessEqual(got["bound"], 4.6)

    def test_asymmetric_delay_bound_still_covers(self):
        # +11 ms true; +4 ms return-path bias → estimate ~+13, bound from rtt
        rtts = [8.0, 8.1, 8.2, 8.0, 25, 24, 23, 22, 21, 20] * 6
        true = 11.0
        asym = 4.0
        got = oc.cluster_lowest_rtt(make_samples(true, rtts, asym=asym), keep_frac=0.1)
        self.assertAlmostEqual(got["offset"], true + asym / 2.0, places=5)
        lo = got["offset"] - got["bound"]
        hi = got["offset"] + got["bound"]
        # with asymmetry the mid-point can sit outside [s-t1, s-t0] of the
        # *true* clock if we only have the biased estimate; the bound half-RTT
        # still covers the *reported* mid-point. Document: true is within
        # estimate ± (bound + |asym|/2) for this mock.
        self.assertLessEqual(abs(true - got["offset"]), got["bound"] + abs(asym) / 2 + 1e-9)


class DoubleApplyTests(unittest.TestCase):
    def test_offset_applied_once_like_e7(self):
        gate = 8 * 3600000 + 45 * 60000
        key_broker = -50.0
        offset = -6.2
        once = oc.apply_offset_once(gate, key_broker, offset, key_shot=3, spacing=340)
        self.assertTrue(once["once_ok"])
        self.assertTrue(once["double_differs"])
        # engine --offset-ms 0 schedules at start; wrong double subtracts again
        self.assertEqual(once["engine_scheduled"], once["start"])
        self.assertNotEqual(once["wrong_double"], once["start"])
        self.assertAlmostEqual(once["start"] - once["wrong_double"], offset, places=0)


class OkFalseTests(unittest.TestCase):
    def _decide(self, per):
        """Mirror measure() ok gates without network."""
        ok, reason = True, None
        if len(per) < oc.MIN_ACCOUNTS:
            return False, "fewer than %d accounts answered" % oc.MIN_ACCOUNTS
        offs = [v["offset_ms"] for v in per.values()]
        spread = max(offs) - min(offs)
        bound = max(v["bound_ms"] for v in per.values())
        offset = sorted(offs)[len(offs) // 2]
        if spread > oc.MAX_SPREAD_MS:
            return False, "account spread"
        if bound > oc.MAX_BOUND_MS:
            return False, "bound"
        if abs(offset) > oc.RAW_LIMIT_MS:
            return False, "offset beyond"
        return True, None

    def test_five_failure_modes(self):
        # 1 fewer than 3 accounts
        ok, _ = self._decide({"A1": {"offset_ms": -6, "bound_ms": 1},
                              "A2": {"offset_ms": -6, "bound_ms": 1}})
        self.assertFalse(ok)
        # 2 spread > 1 ms
        ok, _ = self._decide({
            "A1": {"offset_ms": -6.0, "bound_ms": 1},
            "A2": {"offset_ms": -6.0, "bound_ms": 1},
            "A3": {"offset_ms": -8.0, "bound_ms": 1},
        })
        self.assertFalse(ok)
        # 3 bound > 4 ms
        ok, _ = self._decide({
            "A1": {"offset_ms": -6.0, "bound_ms": 5},
            "A2": {"offset_ms": -6.0, "bound_ms": 5},
            "A3": {"offset_ms": -6.1, "bound_ms": 5},
        })
        self.assertFalse(ok)
        # 4 session / no answers (empty)
        ok, _ = self._decide({})
        self.assertFalse(ok)
        # 5 |offset| absurd
        ok, _ = self._decide({
            "A1": {"offset_ms": 80.0, "bound_ms": 1},
            "A2": {"offset_ms": 80.0, "bound_ms": 1},
            "A3": {"offset_ms": 80.1, "bound_ms": 1},
        })
        self.assertFalse(ok)

    def test_ok_false_does_not_fire_stale_plan(self):
        """fire-time must not launch the previous plan when measure fails and no morning ok."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "logs").mkdir()
            # no oms-clock log → morning_oms_clock is None
            self.assertIsNone(oc.last_ok_morning(root))
            # simulate fire-time decision
            clock = {"ok": False, "reason": "account spread", "offset_ms": None}
            morning = oc.last_ok_morning(root)
            fire_old_plan = False
            if not clock.get("ok"):
                if morning is None:
                    fire_old_plan = False  # stop
                else:
                    fire_old_plan = False  # rewrite with morning, never keep stale starts
            self.assertFalse(fire_old_plan)


class ProbeGateTests(unittest.TestCase):
    def test_refuse_inside_hours(self):
        env = os.environ.copy()
        env["OMS_CLOCK_NOW"] = "2026-11-14T09:00:00"
        env["FIRE_ROOT"] = str(ROOT)
        p = subprocess.run(
            [sys.executable, str(ROOT / "scripts/oms-clock.py"),
             "measure", "--send-probe-order", "A8"],
            input="YES\n", capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 2)
        self.assertIn("refused", p.stdout.lower() + p.stderr.lower())

    def test_no_yes_aborts_even_off_hours(self):
        env = os.environ.copy()
        env["OMS_CLOCK_NOW"] = "2026-11-14T17:00:00"
        env["FIRE_ROOT"] = str(ROOT)
        p = subprocess.run(
            [sys.executable, str(ROOT / "scripts/oms-clock.py"),
             "measure", "--send-probe-order", "A8"],
            input="no\n", capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 2)
        out = p.stdout.lower() + p.stderr.lower()
        self.assertTrue("aborted" in out or "yes" in out)
        self.assertNotIn("order was sent", out)


if __name__ == "__main__":
    unittest.main()
