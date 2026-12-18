#!/usr/bin/env python3
"""Parser tests for pre-fire timings. No network, no live reports."""

import json
import unittest

import prefire


LOG = """\
core=2 argv=--read-delay-ms 30000 --burst-start 08:44:59.350 --orders 1
burst_start 08:44:59.350 = 1 (2026-12-01 08:44:59.350)
tls_handshake_ms=12.5
tcp_connect_ms=4.0
size read warm buying-power 11 ms
size read warm symbol 22 ms
CLOCK offset barrage: raw=-3.250ms -> final=+0.000ms source=forced reason=forced_cli (limit ±50ms)
ntp_rtt_min_ms=6.5
ntp_rtt_jitter_ms=0.4
size read ready buying-power 20 ms
size read ready symbol 29 ms
ping_rtt_ms=8.0
drive enter ahead_us=1 policy=other late_limit_us=25000 pump=block
size read warm buying-power 999 ms
tls_handshake_ms=999
sit order_id=SECRET-ORDER shot=0 sent_ms=1 response_ms=2
rank read in 27.6 s
{
  "order_id": "SECRET-ORDER",
  "handoff_us": {"p50": 888},
  "size_read_warm_buying_ms": 11,
  "shots": [{"rt_ms": 500, "wait_ms": 400, "sent_ms": 9}]
}
"""

REPORT = """\
{
  "order_id": "SECRET-ORDER",
  "handoff_us": {"p50": 888},
  "flush_lag_ms": {"p50": 1.2},
  "rank_read": {"read_ms": 1797138930378, "after_ms": 30000},
  "raw_offset_ms": -3.25,
  "size_read_warm_buying_ms": 11,
  "size_read_warm_symbol_ms": 22,
  "size_read_ready_buying_ms": 20,
  "size_read_ready_symbol_ms": 29,
  "shots": [{"class": "ok", "rt_ms": 500, "wait_ms": 400, "sent_ms": 9, "order_id": "SECRET-ORDER"}]
}
"""

CLOCK = """\
{"measured_at": "2026-12-13T13:52:25.000+03:30", "rtt_min_ms": 99.0, "bound_ms": 9.0, "spread_ms": 1.0, "event": "measure"}
{"measured_at": "2026-12-13T08:26:47.000+03:30", "rtt_min_ms": 6.1, "bound_ms": 3.1, "spread_ms": 0.2, "tcp_rtt_ms": 1.5, "offset_ms": -1.0, "per_account": {"A1": {"rtt_min_ms": 6.0, "bound_ms": 3.0}, "A2": {"rtt_min_ms": 8.0, "bound_ms": 4.0}}, "event": "measure"}
{"measured_at": "2026-12-13T08:38:10.000+03:30", "rtt_min_ms": 5.5, "bound_ms": 2.8, "spread_ms": 0.1, "tcp_rtt_ms": 1.6, "offset_ms": -0.5, "per_account": {"A9": {"rtt_min_ms": 5.4, "bound_ms": 2.7}, "A10": {"rtt_min_ms": 7.4, "bound_ms": 3.7}}, "event": "measure"}
"""


class PreambleTests(unittest.TestCase):
    def test_preamble_keeps_pre_shot_timings(self):
        rec = prefire.parse_preamble(LOG)
        self.assertEqual(rec["warm_buying_ms"], 11)
        self.assertEqual(rec["warm_symbol_ms"], 22)
        self.assertEqual(rec["ready_buying_ms"], 20)
        self.assertEqual(rec["ready_symbol_ms"], 29)
        self.assertEqual(rec["raw_offset_ms"], -3.25)
        self.assertEqual(rec["tls_ms"], 12.5)
        self.assertEqual(rec["tcp_ms"], 4.0)
        self.assertEqual(rec["ping_ms"], 8.0)
        self.assertEqual(rec["ntp_rtt_min_ms"], 6.5)
        self.assertEqual(rec["ntp_jitter_ms"], 0.4)
        self.assertEqual(rec["burst_tod"], "08:44:59.350")
        # 120s warm lead minus the 30s read-delay stagger.
        self.assertAlmostEqual(rec["warm_lead_s"], 90.0)
        self.assertAlmostEqual(rec["ntp_lead_s"], 30.0)
        self.assertAlmostEqual(rec["ready_lead_s"], 3.0)

    def test_nothing_after_the_first_shot_is_used(self):
        rec = prefire.parse_preamble(LOG)
        blob = json.dumps(rec)
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("order_id", blob)
        self.assertNotEqual(rec["warm_buying_ms"], 999)
        self.assertNotEqual(rec["tls_ms"], 999)
        for value in rec.values():
            if isinstance(value, (int, float)):
                self.assertNotEqual(value, 999)
                self.assertNotEqual(value, 888)
                self.assertNotEqual(value, 500)
                self.assertNotEqual(value, 400)
        # The stop is the first shot line, before the embedded report.
        kept = prefire.preamble_lines(LOG)
        self.assertTrue(any(line.startswith("size read ready symbol 29") for line in kept))
        self.assertFalse(any("999" in line for line in kept))
        self.assertFalse(any(line.startswith("sit ") for line in kept))
        self.assertFalse(any(line.startswith("{") for line in kept))

    def test_stop_markers(self):
        for marker in ("drive enter", "late_send index=0", "sit ", "oms ", "rank ", "ADAPT", "{"):
            text = "size read warm buying-power 11 ms\n" + marker + "\nsize read warm buying-power 999 ms\n"
            rec = prefire.parse_preamble(text)
            self.assertEqual(rec["warm_buying_ms"], 11, marker)

    def test_allowlist_ignores_post_shot_keys(self):
        scanned = prefire.allowlist_scan(REPORT)
        self.assertEqual(set(scanned), set(prefire.PREFIRE_REPORT_KEYS))
        self.assertEqual(scanned["size_read_warm_buying_ms"], 11)
        self.assertEqual(scanned["size_read_ready_symbol_ms"], 29)
        self.assertEqual(scanned["raw_offset_ms"], -3.25)
        blob = json.dumps(scanned)
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("handoff", blob)
        self.assertNotIn("rank_read", blob)
        self.assertTrue(prefire.POST_SHOT_FIELDS.isdisjoint(scanned))
        self.assertTrue(prefire.POST_SHOT_FIELDS.isdisjoint(prefire.TESTED_FEATURES))
        self.assertTrue(prefire.POST_SHOT_FIELDS.isdisjoint(prefire.PREFIRE_REPORT_KEYS))
        self.assertNotIn(888, scanned.values())
        self.assertNotIn(500, scanned.values())

    def test_account_fill_does_not_pick_up_shot_fields(self):
        # Preamble is missing the ready symbol; the allowlist may fill that key only.
        text = "size read warm buying-power 11 ms\n" + REPORT
        rec = prefire.account_from_log(text)
        self.assertEqual(rec["warm_buying_ms"], 11)
        self.assertEqual(rec["ready_symbol_ms"], 29)
        self.assertNotIn("handoff_us", rec)
        self.assertNotIn("order_id", rec)
        self.assertNotIn("rt_ms", rec)
        self.assertNotIn("SECRET", json.dumps(rec))


class ClockTests(unittest.TestCase):
    def test_last_pre_burst_sample_only(self):
        parsed = prefire.parse_oms_clock(CLOCK)
        self.assertEqual(parsed["rtt_min"], 5.5)
        self.assertEqual(parsed["bound"], 2.8)
        self.assertEqual(parsed["spread"], 0.1)
        self.assertEqual(parsed["tcp_rtt"], 1.6)
        self.assertEqual(parsed["offset"], -0.5)
        self.assertEqual(parsed["n_measures"], 2)  # the 13:52 sample is after the burst window
        self.assertEqual(parsed["acct_rtt_median"], 6.4)
        self.assertEqual(parsed["acct_rtt_max"], 7.4)
        blob = json.dumps(parsed)
        self.assertNotIn("A1", blob)
        self.assertNotIn("A9", blob)
        self.assertNotIn("A10", blob)


class StatsTests(unittest.TestCase):
    def test_spearman_perfect(self):
        rho, n = prefire.spearman([1, 2, 3, 4, 5], [5, 4, 3, 2, 1])
        self.assertEqual(n, 5)
        self.assertAlmostEqual(rho, -1.0)

    def test_percentile_interpolates(self):
        self.assertEqual(prefire.percentile([10, 20, 30], 0.5), 20)
        self.assertAlmostEqual(prefire.percentile([10, 20, 30, 40], 0.9), 37.0)

    def test_usable_requires_a_strict_out_of_sample_win(self):
        self.assertTrue(prefire.is_usable(10, 20, 15))
        self.assertFalse(prefire.is_usable(20, 30, 15))
        self.assertFalse(prefire.is_usable(15, 15, 15))
        self.assertFalse(prefire.is_usable(None, None, 15))

    def test_holdout_cutoff_refuses_blind_morning(self):
        with self.assertRaises(ValueError):
            prefire.assert_train_date("2026-12-14")
        prefire.assert_train_date("2026-12-13")


if __name__ == "__main__":
    unittest.main()
