"""Engine 1's wall-clock anchor is what a real draft wait uses."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from schedule import hold_for_shot, parse_fire_at, target_unix_ms  # noqa: E402
from shot_clock import tehran_unix_ms  # noqa: E402


class ScheduleClockTest(unittest.TestCase):
    def test_civil_time_matches_engine_unix_ms(self) -> None:
        target = parse_fire_at("08:44:59.096", day=datetime(2026, 11, 24).date())
        self.assertEqual(target_unix_ms(target), tehran_unix_ms(2026, 11, 24, 8, 44, 59, 96))

    def test_past_shot_is_skipped_not_fired(self) -> None:
        target = datetime.now(parse_fire_at("00:00:00").tzinfo) - timedelta(seconds=2)
        self.assertEqual(hold_for_shot(target), "skipped_past")


if __name__ == "__main__":
    unittest.main()
