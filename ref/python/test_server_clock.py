"""Golden-vector tests for the light clock extract (no collector import)."""

from __future__ import annotations

import time
import unittest
from datetime import datetime

from clock_policy_constants import (
    CLOCK_SANITY_MAX_MS,
    FIRE_EARLY_MS,
    LIVE_PAST_GATE_ABORT_MS,
    MIN_INTERVAL_MS,
    RESYNC_SKIP_RTT_MS,
    SEQUENTIAL_RESYNC_THRESHOLDS_S,
    WAIT_RESYNC_BUDGET_MS,
    WINDOW_OFFSETS_MS,
)
from server_clock import (
    MofidClockSample,
    infra_clock_from_samples,
    min_delay_sample,
    ms_past_tehran_hms,
    observe_gate_window_ms,
    robust_offset_from_samples,
    sample_network_rtt_ms,
    wait_until_server_ms,
    TEHRAN,
)


def _s(diff: int, rtt: float) -> MofidClockSample:
    return MofidClockSample(
        client_ms=0,
        server_timestamp_ms=0,
        diff_ms=diff,
        rtt_ms=rtt,
    )


def _clk(diff: int, rtt: float, *, pre: float, start: float) -> MofidClockSample:
    return MofidClockSample(
        client_ms=1_000_000,
        server_timestamp_ms=1_000_000 + diff,
        diff_ms=diff,
        rtt_ms=rtt,
        curl_timing={
            "namelookup_ms": 0.0,
            "connect_ms": 0.0,
            "appconnect_ms": 0.0,
            "pretransfer_ms": pre,
            "starttransfer_ms": start,
            "total_ms": float(rtt),
        },
    )


class PolicyLocks(unittest.TestCase):
    def test_engine_clock_policy(self) -> None:
        self.assertEqual(SEQUENTIAL_RESYNC_THRESHOLDS_S, (5.0, 0.3))
        self.assertNotIn(2.0, SEQUENTIAL_RESYNC_THRESHOLDS_S)
        self.assertLessEqual(CLOCK_SANITY_MAX_MS, 400.0)
        self.assertEqual(RESYNC_SKIP_RTT_MS, 30.0)
        self.assertEqual(WAIT_RESYNC_BUDGET_MS, 200.0)
        self.assertEqual(LIVE_PAST_GATE_ABORT_MS, 2000.0)
        self.assertEqual(FIRE_EARLY_MS, 0.0)
        self.assertEqual(WINDOW_OFFSETS_MS, (0, 350, 700))
        self.assertEqual(MIN_INTERVAL_MS, 350)


class RobustOffsetTests(unittest.TestCase):
    def test_single_sample(self) -> None:
        offset, rtt, n = robust_offset_from_samples([_s(12, 80.0)])
        self.assertEqual(offset, 12.0)
        self.assertEqual(rtt, 80.0)
        self.assertEqual(n, 1)

    def test_drops_high_rtt_before_median(self) -> None:
        batch = [_s(10, 50.0) for _ in range(16)]
        batch.append(_s(56, 200.0))
        batch.append(_s(56, 220.0))
        offset, rtt, n_kept = robust_offset_from_samples(batch)
        self.assertEqual(n_kept, 16)
        self.assertEqual(offset, 10.0)
        self.assertEqual(rtt, 50.0)

    def test_all_equal_rtt_keeps_all(self) -> None:
        batch = [_s(7, 60.0) for _ in range(18)]
        offset, rtt, n_kept = robust_offset_from_samples(batch)
        self.assertEqual(n_kept, 18)
        self.assertEqual(offset, 7.0)
        self.assertEqual(rtt, 60.0)

    def test_empty_raises(self) -> None:
        with self.assertRaises(ValueError):
            robust_offset_from_samples([])


class WaitUntilOffsetTests(unittest.TestCase):
    def test_past_target_keeps_input_offset(self) -> None:
        past = int(time.time() * 1000) - 5_000
        elapsed, offset = wait_until_server_ms(past, 21.5, fire_early_ms=0.0)
        self.assertEqual(offset, 21.5)
        self.assertGreaterEqual(elapsed, 0.0)

    def test_returns_on_final_offset(self) -> None:
        target = int(time.time() * 1000) + 120
        elapsed, offset = wait_until_server_ms(
            target,
            10.0,
            fire_early_ms=0.0,
            on_final_seconds=lambda _rem: 44.0,
            resync_thresholds_s=(5.0,),
            resync_budget_ms=0.0,
        )
        self.assertEqual(offset, 44.0)
        self.assertGreater(elapsed, 0.0)


class ObserveGateWindowTests(unittest.TestCase):
    def test_inside_today_does_not_roll(self) -> None:
        now = datetime(2026, 8, 30, 8, 35, 0, tzinfo=TEHRAN)
        start, end = observe_gate_window_ms(
            from_hms="08:30:00",
            until_hms="08:46:00",
            now=now,
            next_session=False,
        )
        now_ms = int(now.timestamp() * 1000)
        self.assertLess(start, now_ms)
        self.assertGreater(end, now_ms)

    def test_closed_today_rolls_only_with_next_session(self) -> None:
        now = datetime(2026, 8, 29, 15, 41, 0, tzinfo=TEHRAN)
        _start, end = observe_gate_window_ms(
            from_hms="08:30:00",
            until_hms="08:46:00",
            now=now,
            next_session=False,
        )
        self.assertLess(end, int(now.timestamp() * 1000))
        start2, end2 = observe_gate_window_ms(
            from_hms="08:30:00",
            until_hms="08:46:00",
            now=now,
            next_session=True,
        )
        self.assertGreater(start2, int(now.timestamp() * 1000))
        self.assertGreater(end2, start2)
        self.assertEqual(start2, 1_788_066_000_000)
        self.assertEqual(end2, 1_788_066_960_000)


class MsPastTehranHmsTests(unittest.TestCase):
    def test_evening_is_hours_past_0845(self) -> None:
        day = datetime(2026, 8, 31, 18, 18, 43, tzinfo=TEHRAN)
        lag = ms_past_tehran_hms(
            "08:45:00", 0.0, now_ms=int(day.timestamp() * 1000), day=day
        )
        self.assertGreater(lag, 9 * 3600 * 1000)

    def test_0840_is_still_ahead_of_0845(self) -> None:
        day = datetime(2026, 8, 31, 8, 40, 0, tzinfo=TEHRAN)
        lag = ms_past_tehran_hms(
            "08:45:00", 0.0, now_ms=int(day.timestamp() * 1000), day=day
        )
        self.assertLess(lag, 0)
        self.assertGreater(lag, -6 * 60 * 1000)

    def test_hair_late_is_small_positive(self) -> None:
        day = datetime(2026, 8, 31, 8, 45, 0, 500_000, tzinfo=TEHRAN)
        lag = ms_past_tehran_hms(
            "08:45:00", 0.0, now_ms=int(day.timestamp() * 1000), day=day
        )
        self.assertGreater(lag, 0)
        self.assertLess(lag, 1000)

    def test_0845_epoch_ms(self) -> None:
        from server_clock import tehran_hms_to_server_ms

        day = datetime(2026, 8, 31, 18, 18, 43, tzinfo=TEHRAN)
        self.assertEqual(tehran_hms_to_server_ms("08:45:00", 0.0, day=day), 1_788_153_300_000)


class InfraClockMinDelayTests(unittest.TestCase):
    def test_network_rtt_is_ttfb_minus_pretransfer(self) -> None:
        s = _clk(-427, 49.0, pre=0.4, start=49.0)
        self.assertAlmostEqual(sample_network_rtt_ms(s), 48.6, places=3)

    def test_falls_back_to_python_rtt_without_curl(self) -> None:
        s = MofidClockSample(0, 0, -427, 49.0)
        self.assertEqual(sample_network_rtt_ms(s), 49.0)

    def test_min_delay_ignores_high_rtt_spike(self) -> None:
        batch = [
            _clk(-427, 49.0, pre=0.36, start=48.9),
            _clk(-426, 50.0, pre=0.36, start=50.1),
            _clk(-351, 144.0, pre=0.40, start=143.8),
        ]
        winner = min_delay_sample(batch)
        self.assertEqual(winner.diff_ms, -427)
        report = infra_clock_from_samples(batch)
        self.assertEqual(report.min_index, 1)
        self.assertAlmostEqual(report.network_rtt_ms, 48.54, places=2)
        self.assertAlmostEqual(report.one_way_ms, 24.27, places=2)
        self.assertAlmostEqual(report.ntp_drift_ms, -427 - report.one_way_ms, places=2)
        self.assertNotEqual(report.mofid_diff_ms, -351)


if __name__ == "__main__":
    unittest.main()
