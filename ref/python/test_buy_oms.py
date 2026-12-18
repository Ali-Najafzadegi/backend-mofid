"""Golden checks for lab buy stamp + OMS classify (no collector import)."""

from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from buy_oms import (
    WINDOW_OFFSETS_MS,
    is_group_state_error,
    is_hard_oms_error,
    order_create_datetime,
)

TEHRAN = ZoneInfo("Asia/Tehran")


class BuyOmsTests(unittest.TestCase):
    def test_cdt_format(self) -> None:
        dt = datetime(2026, 8, 31, 8, 45, 0, tzinfo=TEHRAN)
        self.assertEqual(order_create_datetime(dt), "8/31/2026, 8:45:00 AM")
        eve = datetime(2026, 8, 31, 18, 18, 43, tzinfo=TEHRAN)
        self.assertEqual(order_create_datetime(eve), "8/31/2026, 6:18:43 PM")

    def test_windows(self) -> None:
        self.assertEqual(WINDOW_OFFSETS_MS, (0, 350, 700))

    def test_11000_is_not_hard(self) -> None:
        self.assertTrue(is_group_state_error("11000 GroupStateNotAllowError"))
        self.assertFalse(is_hard_oms_error("11000 GroupStateNotAllowError"))

    def test_7002_is_hard(self) -> None:
        self.assertTrue(is_hard_oms_error("7002 MoneyBalance"))
