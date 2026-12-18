"""Scheduler invariants for the key-first scout / key / insurance layout."""

from __future__ import annotations

import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import schedule


def _format_tod(ms_from_gate: float) -> str:
    """Broker or local time. ms_from_gate is already the clock instant to print."""
    ticks = int(round(schedule.GATE_TOD_MS + ms_from_gate))
    if ticks < 0:
        raise AssertionError("time of day went before midnight")
    whole, milli = divmod(ticks, 1000)
    hour, rem = divmod(whole, 3600)
    minute, second = divmod(rem, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}.{milli:03d}"


def _parse_tod(text: str) -> int:
    hour, minute, rest = text.split(":")
    second, milli = rest.split(".")
    return ((int(hour) * 60 + int(minute)) * 60 + int(second)) * 1000 + int(milli)


def _data_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        if len(line) >= 2 and line[0] == "A" and line[1].isdigit():
            rows.append(line.split())
    return rows


class ScheduleTests(unittest.TestCase):
    def test_keys_within_spread_of_target(self) -> None:
        spread = 60.0
        rows = schedule.make_schedule(
            n_accounts=17, target_release=-545.0, spread_ms=spread
        )
        self.assertEqual(len(rows), 17)
        for row in rows:
            self.assertLessEqual(abs(row["key_ms"] - row["target_release"]), spread + 1e-6)
            self.assertEqual(row["target_release"], -545.0)

    def test_gaps_and_window(self) -> None:
        rows = schedule.make_schedule()
        self.assertEqual(len(rows), 17)
        for row in rows:
            shots = row["shots"]
            self.assertEqual(shots[0]["role"], "scout")
            self.assertTrue(shots[0]["sent"])
            self.assertEqual(shots[0]["ms"], row["scout_ms"])
            first = shots[0]["ms"]
            sent = []
            for shot in shots:
                delta = shot["ms"] - first
                if shot["sent"]:
                    self.assertGreaterEqual(delta, -1e-6)
                    self.assertLessEqual(delta, schedule.WINDOW_MS + 1e-6)
                    sent.append(shot["ms"])
                else:
                    self.assertGreater(delta, schedule.WINDOW_MS + 1e-6)
            self.assertGreaterEqual(len(sent), 1)
            self.assertLessEqual(len(sent), schedule.BURST_SHOTS)
            for left, right in zip(sent, sent[1:]):
                self.assertGreaterEqual(right - left, schedule.RULE_MS - 1e-6)
            self.assertAlmostEqual(
                row["scout_ms"], row["key_ms"] - row["m"] * row["spacing"], places=3
            )
            self.assertAlmostEqual(row["ins_ms"], row["key_ms"] + row["spacing"], places=3)
            self.assertAlmostEqual(row["ins2_ms"], row["key_ms"] + 2 * row["spacing"], places=3)
            if row["m"] == 2:
                self.assertAlmostEqual(row["probe_ms"], row["key_ms"] - row["spacing"], places=3)
                self.assertTrue(row["probe_sent"])
                self.assertTrue(row["ins_sent"])
                self.assertFalse(row["ins2_sent"])
                self.assertEqual(row["key_idx"], 2)
            else:
                self.assertEqual(row["m"], 1)
                self.assertIsNone(row["probe_ms"])
                self.assertTrue(row["ins_sent"])
                self.assertTrue(row["ins2_sent"])
                self.assertEqual(row["key_idx"], 1)

    def test_seventeen_accounts_concentrate_on_target(self) -> None:
        target = -545.0
        rows = schedule.make_schedule(n_accounts=17, target_release=target, spread_ms=60)
        within = [row for row in rows if abs(row["key_ms"] - target) <= 60.0 + 1e-6]
        # The old scout-grid layout put 4 of 17 keys within 65 ms of -545.
        self.assertGreaterEqual(len(within), 15)
        self.assertEqual(len(within), 17)
        expected = [round(target - 60.0 + 7.5 * i, 3) for i in range(17)]
        self.assertEqual([row["key_ms"] for row in rows], expected)
        self.assertAlmostEqual(rows[0]["key_ms"], -605.0, places=3)
        self.assertAlmostEqual(rows[-1]["key_ms"], -485.0, places=3)

    def test_scout_depths_match_fraction(self) -> None:
        rows = schedule.make_schedule(n_accounts=17, m2_fraction=0.5)
        depths = [row["m"] for row in rows]
        m2 = depths.count(2)
        m1 = depths.count(1)
        self.assertEqual(m1 + m2, 17)
        self.assertGreater(m2, 0)
        self.assertGreater(m1, 0)
        self.assertAlmostEqual(m2 / 17, 0.5, delta=0.06)
        self.assertEqual(depths, [2, 1] * 8 + [2])
        for row in rows:
            if row["m"] == 2:
                self.assertEqual(row["group"], "early")
            else:
                self.assertEqual(row["group"], "near")

        quarter = schedule.make_schedule(n_accounts=17, m2_fraction=0.25)
        q_m2 = sum(row["m"] == 2 for row in quarter)
        q_m1 = sum(row["m"] == 1 for row in quarter)
        self.assertGreater(q_m2, 0)
        self.assertGreater(q_m1, 0)
        self.assertAlmostEqual(q_m2 / 17, 0.25, delta=0.1)
        self.assertEqual(q_m2, 4)

    def test_clock_offset_positive_crosses_gate(self) -> None:
        offset = 3.2
        rows = schedule.make_schedule(
            n_accounts=1,
            target_release=2.0,
            spread_ms=0.0,
            m2_fraction=0.0,
        )
        self.assertEqual(rows[0]["m"], 1)
        self.assertAlmostEqual(rows[0]["key_ms"], 2.0, places=3)
        text = schedule.render_schedule(rows, offset_ms=offset)
        self.assertIn("not fire-plan.conf", text)
        fields = _data_rows(text)[0]
        self.assertEqual(len(fields), 18)
        self._assert_clocks(fields, rows[0], offset)
        self.assertEqual(fields[14], "08:45:00.002")
        self.assertEqual(fields[15], "08:44:59.999")
        gate = _parse_tod("08:45:00.000")
        self.assertGreaterEqual(_parse_tod(fields[14]), gate)
        self.assertLess(_parse_tod(fields[15]), gate)

    def test_clock_offset_negative_crosses_gate(self) -> None:
        offset = -11.9
        rows = schedule.make_schedule(
            n_accounts=1,
            target_release=-5.0,
            spread_ms=0.0,
            m2_fraction=0.0,
        )
        self.assertAlmostEqual(rows[0]["key_ms"], -5.0, places=3)
        text = schedule.render_schedule(rows, offset_ms=offset)
        fields = _data_rows(text)[0]
        self._assert_clocks(fields, rows[0], offset)
        self.assertEqual(fields[14], "08:44:59.995")
        self.assertEqual(fields[15], "08:45:00.007")
        self.assertLess(_parse_tod(fields[14]), _parse_tod("08:45:00.000"))
        self.assertGreaterEqual(_parse_tod(fields[15]), _parse_tod("08:45:00.000"))

    def _assert_clocks(self, fields: list[str], row: dict, offset: float) -> None:
        pairs = (
            (3, 12, 13, row["scout_ms"]),
            (5, 14, 15, row["key_ms"]),
            (6, 16, 17, row["ins_ms"]),
        )
        for ms_index, broker_index, local_index, ms in pairs:
            self.assertAlmostEqual(float(fields[ms_index]), ms, places=3)
            broker = _format_tod(ms)
            local = _format_tod(ms - offset)
            self.assertEqual(fields[broker_index], broker)
            self.assertEqual(fields[local_index], local)
            self.assertLess(abs(_parse_tod(local) - (_parse_tod(broker) - offset)), 1.0)

    def test_multi_target_counts_follow_weights(self) -> None:
        groups = [(-280.0, 1.0), (-420.0, 1.0), (-545.0, 1.0)]
        rows = schedule.make_schedule(n_accounts=17, targets=groups, spread_ms=60)
        self.assertEqual(len(rows), 17)
        counts = Counter(row["target_release"] for row in rows)
        self.assertEqual(sum(counts.values()), 17)
        self.assertEqual(counts[-280.0], 6)
        self.assertEqual(counts[-420.0], 6)
        self.assertEqual(counts[-545.0], 5)
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)
        for row in rows:
            self.assertLessEqual(abs(row["key_ms"] - row["target_release"]), 60.0 + 1e-6)
        self.assertEqual(rows[0]["target_release"], -280.0)
        self.assertEqual(rows[6]["target_release"], -420.0)
        self.assertEqual(rows[12]["target_release"], -545.0)
        for target, count in ((-280.0, 6), (-420.0, 6), (-545.0, 5)):
            keys = [row["key_ms"] for row in rows if row["target_release"] == target]
            self.assertEqual(len(keys), count)
            self.assertEqual(keys, sorted(keys))
            self.assertAlmostEqual(keys[0], target - 60.0, places=3)
            self.assertAlmostEqual(keys[-1], target + 60.0, places=3)

        skewed = schedule.make_schedule(
            n_accounts=17, targets=[(-280.0, 1.0), (-545.0, 4.0)]
        )
        skewed_counts = Counter(row["target_release"] for row in skewed)
        self.assertEqual(sum(skewed_counts.values()), 17)
        self.assertEqual(skewed_counts[-280.0], 3)
        self.assertEqual(skewed_counts[-545.0], 14)

    def test_bias_shifts_ladder_earlier(self) -> None:
        base = schedule.make_schedule(bias_early_ms=0)
        early = schedule.make_schedule(bias_early_ms=15)
        self.assertEqual(len(base), len(early))
        for left, right in zip(base, early):
            self.assertAlmostEqual(right["key_ms"], left["key_ms"] - 15.0, places=3)
            self.assertAlmostEqual(right["scout_ms"], left["scout_ms"] - 15.0, places=3)

    def test_positional_signature_still_builds(self) -> None:
        rows = schedule.make_schedule(17, -545.0, 340.0, 320.0)
        self.assertEqual(len(rows), 17)
        self.assertEqual(render_accounts(rows), [f"A{i}" for i in range(1, 18)])
        self.assertEqual(schedule.render_schedule([]), "")

    def test_writer_refuses_outside_out(self) -> None:
        outside = [
            Path("/tmp/oms-schedule-preview-refuse.txt"),
            Path("/tmp/oms-radar-schedule-refuse/nested.txt"),
            schedule.MODULE_DIR / "schedule_preview.txt",
            schedule.MODULE_DIR / "fire-plan.conf",
            schedule.OUT_DIR / ".." / "schedule_escape.txt",
            schedule.OUT_DIR / "subdir" / ".." / ".." / "escape.txt",
        ]
        for path in outside:
            resolved = path.resolve()
            existed = resolved.exists()
            with self.assertRaises(ValueError, msg=str(path)):
                schedule.write_preview(path=path)
            self.assertEqual(resolved.exists(), existed)
            self.assertFalse(Path("/tmp/oms-radar-schedule-refuse").exists())

    def test_writer_preview_stays_inside_out(self) -> None:
        text = schedule.write_preview()
        self.assertTrue(schedule.PREVIEW_PATH.is_file())
        self.assertEqual(schedule.PREVIEW_PATH.parent.resolve(), schedule.OUT_DIR.resolve())
        self.assertEqual(schedule.PREVIEW_PATH.read_text(encoding="utf-8"), text)
        self.assertIn("This file is a preview. It is not fire-plan.conf", text)
        self.assertIn("not fire-plan.conf", text)
        self.assertIn("target_release=-545", text)
        self.assertIn("-280", text)
        self.assertIn("-420", text)
        preview_rows = _data_rows(text)
        self.assertEqual(len(preview_rows), 34)


def render_accounts(rows: list[dict]) -> list[str]:
    return [row["account"] for row in rows]


if __name__ == "__main__":
    unittest.main()
