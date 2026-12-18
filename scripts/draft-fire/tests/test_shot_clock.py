"""Shot clock: fixed Tehran grid, 1ms fire, 2ms late skip, past skip."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shot_clock import Anchor, arrive, grid, mono_deadline, tehran_unix_ms, wait_until

TEHRAN = ZoneInfo("Asia/Tehran")


def _hms(ms: int) -> str:
    civil = datetime.fromtimestamp(ms // 1000, TEHRAN)
    return f"{civil.strftime('%H:%M:%S')}.{ms % 1000:03d}"


def _wake(deadline: float, late: float) -> str:
    state = {"t": deadline - 0.05}

    def now() -> float:
        return state["t"]

    def sleep(_seconds: float) -> None:
        state["t"] = deadline + late

    return wait_until(deadline, spin_all=False, now_fn=now, sleep_fn=sleep)


class ShotClockTest(unittest.TestCase):
    def test_morning_grid_is_four_deadlines(self) -> None:
        start = tehran_unix_ms(2026, 11, 24, 8, 44, 59, 96)
        times = grid(start, start + 1120, 340)
        self.assertEqual(times, [start + n * 340 for n in range(4)])
        self.assertEqual(
            [_hms(t) for t in times],
            ["08:44:59.096", "08:44:59.436", "08:44:59.776", "08:45:00.116"],
        )
        self.assertEqual(tehran_unix_ms(2026, 8, 31, 8, 45, 0, 0), 1_788_153_300_000)

    def test_one_ms_late_fires_and_two_ms_late_skips(self) -> None:
        deadline = 1.0
        self.assertEqual(arrive(deadline, deadline + 0.001, waited=True), "fire")
        self.assertEqual(arrive(deadline, deadline + 0.002, waited=True), "skipped_late")
        self.assertEqual(_wake(deadline, 0.001), "fire")
        self.assertEqual(_wake(deadline, 0.002), "skipped_late")

    def test_already_past_skips_without_moving_the_next_grid_point(self) -> None:
        start = tehran_unix_ms(2026, 11, 24, 8, 44, 59, 96)
        times = grid(start, start + 1120, 340)
        anchor = Anchor(wall_ms=times[0], mono=50.0)
        slept: list[float] = []
        result = wait_until(
            mono_deadline(anchor, times[0]),
            spin_all=False,
            now_fn=lambda: 50.0,
            sleep_fn=slept.append,
        )
        self.assertEqual(result, "skipped_past")
        self.assertEqual(slept, [])
        self.assertEqual(arrive(50.0, 50.0, waited=False), "skipped_past")
        self.assertEqual(times[1], start + 340)
        self.assertEqual(times, [start + n * 340 for n in range(4)])
        self.assertEqual(round((mono_deadline(anchor, times[1]) - anchor.mono) * 1000), 340)


if __name__ == "__main__":
    unittest.main()
