"""Engine 1 buy body. No sockets."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from fire_modes import (  # noqa: E402
    ENGINE1_COMMISSION,
    ENGINE1_ORDER_MODEL_TYPE,
    ORDER_FROM,
    engine1_order,
    engine1_order_bytes,
)

TEHRAN = ZoneInfo("Asia/Tehran")
WHEN = datetime(2026, 11, 24, 17, 42, 0, 300000, tzinfo=TEHRAN)
PRICE = 255800
QTY = 1
ISIN = "IRO5MYKT0001"
NAME = "مایکت1"
CREATE_DT = "11/24/2026, 5:42:00 PM"


def _keys(obj: object):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key
            yield from _keys(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _keys(value)


class Engine1OrderBodyTest(unittest.TestCase):
    def test_fields_match_prepare_lab_buy(self) -> None:
        body = engine1_order(PRICE, QTY, ISIN, NAME, WHEN)
        order = body["order"]
        self.assertEqual(set(body), {"order"})
        self.assertEqual(
            set(order),
            {
                "price",
                "quantity",
                "side",
                "validityType",
                "createDateTime",
                "commission",
                "symbolIsin",
                "symbolName",
                "orderModelType",
                "totalValue",
                "orderFrom",
            },
        )
        self.assertEqual(order["price"], PRICE)
        self.assertEqual(order["quantity"], QTY)
        self.assertEqual(order["side"], 0)
        self.assertEqual(order["validityType"], 0)
        self.assertEqual(order["createDateTime"], CREATE_DT)
        self.assertEqual(order["commission"], ENGINE1_COMMISSION)
        self.assertEqual(order["commission"], 0.003632)
        self.assertEqual(order["symbolIsin"], ISIN)
        self.assertEqual(order["symbolName"], NAME)
        self.assertEqual(order["orderModelType"], 1)
        self.assertEqual(order["orderModelType"], ENGINE1_ORDER_MODEL_TYPE)
        self.assertEqual(order["orderFrom"], ORDER_FROM)
        self.assertEqual(order["orderFrom"], 34)
        self.assertEqual(order["totalValue"], round(255800 * 1.003632))
        self.assertIsInstance(order["totalValue"], int)
        self.assertNotIn("id", list(_keys(body)))

    def test_bytes_are_sorted_compact_and_stable(self) -> None:
        raw = engine1_order_bytes(PRICE, QTY, ISIN, NAME, WHEN)
        again = engine1_order_bytes(PRICE, QTY, ISIN, NAME, WHEN)
        self.assertEqual(raw, again)
        self.assertIsInstance(raw, bytes)
        parsed = json.loads(raw.decode("utf-8"))
        self.assertEqual(parsed, engine1_order(PRICE, QTY, ISIN, NAME, WHEN))
        expected = json.dumps(
            engine1_order(PRICE, QTY, ISIN, NAME, WHEN),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(raw, expected)
        self.assertIn(b"0.003632", raw)
        self.assertIn(CREATE_DT.encode("utf-8"), raw)
        self.assertIn(NAME.encode("utf-8"), raw)
        self.assertNotIn(b"\\u", raw)
        self.assertNotIn(b'"id"', raw)
        self.assertNotIn("id", list(_keys(parsed)))
        text = raw.decode("utf-8")
        self.assertNotIn(" ", text.replace(CREATE_DT, ""))


if __name__ == "__main__":
    unittest.main()
