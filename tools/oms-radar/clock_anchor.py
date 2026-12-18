#!/usr/bin/env python3
"""Offline OMS clock anchor.

Reads an existing logs/oms-clock.json. Does not open a socket, does not spawn
scripts/oms-clock.py, and does not refresh the anchor.

offset = OMS - local (ms), the same definition as docs/oms-clock.md.
A gate at OMS-time T falls on the local clock at T - offset
(scripts/oms-clock.py apply_offset_once: key_local = gate + key_broker - offset).

LIVE entrypoint — commented, NOT called. Refreshing the file contacts the
broker. The USER runs it, outside the pre-open window:

#   scripts/oms-clock.py measure --write

This module never invokes that command.
"""

from __future__ import annotations

import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CLOCK = ROOT / "logs" / "oms-clock.json"
FROZEN_PATH = Path(__file__).resolve().parent / "out" / "anchor_frozen.json"
FRESH_MAX_S = 30 * 60
# The bound is about rtt_min/2 (3.48 ms at rtt_min 6.96 ms). Live measurements on
# 2026-12-13, 12-14 morning, and 12-14 evening gave 3.644, 3.554, and 3.5415, so a
# 3.5 limit failed every real measurement. 4.0 passes a normal path and still
# fails a degraded one.
BOUND_FRESH_MAX_MS = 4.0


def _age_s(measured_at: object, measured_at_local_ms: object) -> float | None:
    now = datetime.now(timezone.utc)
    if isinstance(measured_at, str) and measured_at:
        try:
            stamped = datetime.fromisoformat(measured_at)
        except ValueError:
            stamped = None
        if stamped is not None and stamped.tzinfo is not None:
            return (now - stamped.astimezone(timezone.utc)).total_seconds()
    if isinstance(measured_at_local_ms, (int, float)):
        return (now.timestamp() * 1000.0) - float(measured_at_local_ms)
    return None


def load_anchor(path: Path | None = None) -> dict:
    """Return offset_ms, bound_ms, measured_at, and fresh (age < 30 min)."""
    src = path or DEFAULT_CLOCK
    data = json.loads(src.read_text(encoding="utf-8"))
    offset_ms = data.get("offset_ms")
    bound_ms = data.get("bound_ms")
    rtt_min_ms = data.get("rtt_min_ms")
    measured_at = data.get("measured_at")
    if not isinstance(offset_ms, (int, float)) or isinstance(offset_ms, bool):
        raise ValueError("oms-clock.json missing numeric offset_ms")
    if not isinstance(bound_ms, (int, float)) or isinstance(bound_ms, bool):
        raise ValueError("oms-clock.json missing numeric bound_ms")
    if not isinstance(rtt_min_ms, (int, float)) or isinstance(rtt_min_ms, bool):
        raise ValueError("oms-clock.json missing numeric rtt_min_ms")
    if not isinstance(measured_at, str) or not measured_at:
        raise ValueError("oms-clock.json missing measured_at")
    for name, value in (("offset_ms", offset_ms), ("bound_ms", bound_ms), ("rtt_min_ms", rtt_min_ms)):
        if not math.isfinite(float(value)):
            raise ValueError("oms-clock.json %s is not finite" % name)
    age = _age_s(measured_at, data.get("measured_at_local_ms"))
    fresh = age is not None and 0 <= age < FRESH_MAX_S
    return {
        "offset_ms": float(offset_ms),
        "bound_ms": float(bound_ms),
        "measured_at": measured_at,
        "fresh": fresh,
    }


def fresh_bound_ok(anchor: dict, limit_ms: float = BOUND_FRESH_MAX_MS) -> bool | None:
    """None when stale. When fresh, True iff bound_ms <= limit_ms (default 4.0)."""
    if not anchor.get("fresh"):
        return None
    return float(anchor["bound_ms"]) <= float(limit_ms)


def freeze(offset_ms: float, bound_ms: float) -> Path:
    """Write tools/oms-radar/out/anchor_frozen.json. Offline; no broker I/O."""
    FROZEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "offset_ms": float(offset_ms),
        "bound_ms": float(bound_ms),
        "frozen_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds"),
    }
    FROZEN_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return FROZEN_PATH


def gate_on_local_clock(offset_ms: float, T_open_oms: float = 80.0) -> dict:
    """Local-clock position of OMS-time +T_open_oms ms for this offset.

    local_ms and t_open_oms_ms share one gate origin (08:45:00.000 when the
    plan's gate is 08:45). local_ms = T_open_oms - offset_ms.
    """
    local_ms = float(T_open_oms) - float(offset_ms)
    return {
        "t_open_oms_ms": float(T_open_oms),
        "offset_ms": float(offset_ms),
        "local_ms": local_ms,
    }


def self_test() -> int:
    anchor = load_anchor()
    verdict = fresh_bound_ok(anchor)
    gate = gate_on_local_clock(anchor["offset_ms"])
    assert fresh_bound_ok({"fresh": True, "bound_ms": 4.0}) is True
    assert fresh_bound_ok({"fresh": True, "bound_ms": 4.001}) is False
    assert fresh_bound_ok({"fresh": True, "bound_ms": 3.5415}) is True
    assert fresh_bound_ok({"fresh": False, "bound_ms": 9.0}) is None
    sample = gate_on_local_clock(6.356, 80.0)
    assert sample["local_ms"] == 80.0 - 6.356
    assert set(anchor) == {"offset_ms", "bound_ms", "measured_at", "fresh"}
    if anchor["fresh"]:
        freeze(anchor["offset_ms"], anchor["bound_ms"])
        if verdict is not True:
            print(
                "FAIL fresh bound_ms=%.4f exceeds %.1f"
                % (anchor["bound_ms"], BOUND_FRESH_MAX_MS)
            )
            return 1
        bound_word = "pass"
    else:
        bound_word = "skipped_stale"
    print(
        "offset_ms=%.4f bound_ms=%.4f measured_at=%s fresh=%s "
        "bound_le_4.0=%s local_ms_at_oms_plus_80=%.4f"
        % (
            anchor["offset_ms"],
            anchor["bound_ms"],
            anchor["measured_at"],
            str(anchor["fresh"]).lower(),
            bound_word,
            gate["local_ms"],
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(self_test())
