"""Offline tests for analyze.py — no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

# Repo root on sys.path via conftest / import path.
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analyze import (  # noqa: E402
    analyze_report,
    parse_order_place_snippet,
    real_unix_ms,
    tehran_hms,
)


def test_real_unix_ms_prefers_sent_local():
    assert real_unix_ms(1000, offset_ms=500, sent_local_ms=999) == 999.0


def test_real_unix_ms_undoes_offset_when_no_local():
    # offset_ms = +582, sent_ms is corrupted server-shifted stamp.
    assert real_unix_ms(1_000_582, offset_ms=582.0, sent_local_ms=None) == 1_000_000.0


def test_tehran_hms_known_epoch():
    # 2026-09-30 08:44:59.399 Tehran == 1790745299399
    assert tehran_hms(1790745299399) == "08:44:59.399"


def test_parse_order_place_snippet_ranks():
    snippet = json.dumps(
        {
            "orderPlaces": [
                {"orderId": "A", "orderPlace": 156, "volumeAhead": 4007140},
                {"orderId": "B", "orderPlace": 0, "volumeAhead": 0},
            ]
        }
    )
    got = parse_order_place_snippet(snippet)
    assert got["A"]["rank"] == 156
    assert got["A"]["volume_ahead"] == 4007140
    assert got["B"]["rank"] == 0
    assert got["B"]["volume_ahead"] == 0


def test_gate_interval_and_real_tehran_from_synthetic(tmp_path: Path):
    # Wall times (real): last 13021 at 08:44:59.800, first ok at 08:45:00.050 Tehran
    # on 2026-10-04. offset_ms=+582, no sent_local_ms → sent_ms = real + offset.
    offset = 582.0
    real_rej = 1791090899800  # 08:44:59.800
    real_ok = 1791090900050  # 08:45:00.050
    report = {
        "offset_ms": offset,
        "engine_build": "test-build",
        "offset_source": "ntp",
        "symbol": "فنقره",
        "counts": {"13021": 2, "ok": 1},
        "shots": [
            {
                "index": 0,
                "class": "13021",
                "scheduled_ms": real_rej - 1 + offset,
                "sent_ms": real_rej - 1 + offset,
                "response_ms": real_rej - 1 + offset + 10,
            },
            {
                "index": 1,
                "class": "13021",
                "scheduled_ms": real_rej + offset,
                "sent_ms": real_rej + offset,
                "response_ms": real_rej + offset + 12,
            },
            {
                "index": 2,
                "class": "ok",
                "order_id": "ORD1",
                "scheduled_ms": real_ok + offset,
                "sent_ms": real_ok + offset,
                "response_ms": real_ok + offset + 40,
            },
        ],
        "sits": [
            {
                "order_id": "ORD1",
                "rank": 7,
                "volume_ahead": 99,
                "order_place_snippet": json.dumps(
                    {
                        "orderPlaces": [
                            {"orderId": "ORD1", "orderPlace": 7, "volumeAhead": 99}
                        ]
                    }
                ),
            }
        ],
    }
    path = tmp_path / "fire-2026-10-04.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    day = analyze_report(path, report)

    assert day.first_accept_tehran == "08:45:00.050"
    assert day.last_13021_before_tehran == "08:44:59.800"
    assert day.gate_interval_ms == pytest.approx(250.0)
    assert day.first_accept_rtt_ms == pytest.approx(40.0)
    assert day.best_rank == 7
    assert len(day.accepted_orders) == 1
    assert day.accepted_orders[0].rank == 7
    assert day.accepted_orders[0].volume_ahead == 99
    # Recovered via sent_ms - offset (no sent_local_ms).
    assert day.first_accept_real_ms == pytest.approx(float(real_ok))


def test_offset_582_recovers_without_sent_local_ms(tmp_path: Path):
    offset = 582.0
    real = 1791090900000  # 08:45:00.000 Tehran 2026-10-04
    report = {
        "offset_ms": offset,
        "counts": {"ok": 1},
        "shots": [
            {
                "class": "ok",
                "order_id": "X",
                "scheduled_ms": real + offset,
                "sent_ms": real + offset,
                "response_ms": real + offset + 5,
            }
        ],
        "sits": [],
    }
    path = tmp_path / "fire-2026-10-04.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    day = analyze_report(path, report)
    assert day.first_accept_real_ms == pytest.approx(float(real))
    assert day.first_accept_tehran == "08:45:00.000"
