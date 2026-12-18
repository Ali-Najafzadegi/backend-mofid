"""Light extract of the *pure* clock helpers from collector/server_clock.py.

No Transport, login, NTP, or credentials. Canonical live code stays in
``collector/server_clock.py``. This file is the golden-vector source for the
Rust port in ``src/clock.rs``.
"""

from __future__ import annotations

import math
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")
RTT_TRIM_P = 0.90


@dataclass
class MofidClockSample:
    client_ms: int
    server_timestamp_ms: int
    diff_ms: int
    rtt_ms: float
    curl_timing: dict[str, float] | None = None


@dataclass
class InfraClockReport:
    n_samples: int
    min_index: int
    python_rtt_ms: float
    network_rtt_ms: float
    one_way_ms: float
    ntp_drift_ms: float
    mofid_diff_ms: float
    note: str = (
        "observability only — ntp_drift is mofid diff minus one_way of the "
        "min-delay sample. Do NOT subtract one_way again from fire_early; "
        "the live offset already bundles one_way."
    )


def sample_network_rtt_ms(sample: MofidClockSample) -> float:
    ct = sample.curl_timing or {}
    start = ct.get("starttransfer_ms")
    pre = ct.get("pretransfer_ms")
    if start is not None and pre is not None:
        return max(0.0, float(start) - float(pre))
    return float(sample.rtt_ms)


def min_delay_sample(batch: list[MofidClockSample]) -> MofidClockSample:
    if not batch:
        raise ValueError("empty clock samples")
    return min(batch, key=sample_network_rtt_ms)


def infra_clock_from_samples(batch: list[MofidClockSample]) -> InfraClockReport:
    if not batch:
        raise ValueError("empty clock samples")
    winner = min_delay_sample(batch)
    min_index = batch.index(winner) + 1
    network = sample_network_rtt_ms(winner)
    one_way = network / 2.0
    return InfraClockReport(
        n_samples=len(batch),
        min_index=min_index,
        python_rtt_ms=round(float(winner.rtt_ms), 3),
        network_rtt_ms=round(network, 3),
        one_way_ms=round(one_way, 3),
        ntp_drift_ms=round(float(winner.diff_ms) - one_way, 3),
        mofid_diff_ms=float(winner.diff_ms),
    )


def server_now_ms(offset_ms: float) -> int:
    return int(time.time() * 1000) + int(offset_ms)


def server_now_ns(offset_ms: float) -> int:
    return time.time_ns() + int(float(offset_ms) * 1_000_000)


def ms_past_tehran_hms(
    hms: str,
    offset_ms: float,
    *,
    now_ms: int | None = None,
    day: datetime | None = None,
) -> float:
    target = tehran_hms_to_server_ms(hms, offset_ms, day=day)
    now = int(now_ms) if now_ms is not None else server_now_ms(offset_ms)
    return float(now - target)


def tehran_hms_to_server_ms(
    hms: str, offset_ms: float, *, day: datetime | None = None
) -> int:
    parts = hms.split(":")
    h, m = int(parts[0]), int(parts[1])
    s = int(parts[2]) if len(parts) > 2 else 0
    now = day if day is not None else datetime.now(TEHRAN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TEHRAN)
    target = now.replace(hour=h, minute=m, second=s, microsecond=0)
    return int(target.timestamp() * 1000)


def observe_gate_window_ms(
    *,
    from_hms: str,
    until_hms: str,
    now: datetime | None = None,
    next_session: bool = False,
) -> tuple[int, int]:
    now = now or datetime.now(TEHRAN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TEHRAN)
    start = tehran_hms_to_server_ms(from_hms, 0.0, day=now)
    end = tehran_hms_to_server_ms(until_hms, 0.0, day=now)
    if start >= end:
        raise ValueError(f"--from {from_hms} must be before --until {until_hms}")
    now_ms = int(now.timestamp() * 1000)
    if next_session and now_ms >= end:
        nxt = now + timedelta(days=1)
        start = tehran_hms_to_server_ms(from_hms, 0.0, day=nxt)
        end = tehran_hms_to_server_ms(until_hms, 0.0, day=nxt)
    return start, end


def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        raise ValueError("empty samples")
    xs = sorted(float(x) for x in samples)
    if len(xs) == 1:
        return xs[0]
    idx = (len(xs) - 1) * p
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return xs[lo]
    w = idx - lo
    return xs[lo] * (1 - w) + xs[hi] * w


def robust_offset_from_samples(
    batch: list[MofidClockSample],
    *,
    rtt_trim_p: float = RTT_TRIM_P,
) -> tuple[float, float, int]:
    if not batch:
        raise ValueError("empty clock samples")
    if len(batch) == 1:
        s = batch[0]
        return float(s.diff_ms), float(s.rtt_ms), 1
    p90 = _percentile([s.rtt_ms for s in batch], rtt_trim_p)
    kept = [s for s in batch if s.rtt_ms <= p90]
    if not kept:
        kept = list(batch)
    return (
        float(statistics.median(s.diff_ms for s in kept)),
        float(statistics.median(s.rtt_ms for s in kept)),
        len(kept),
    )


def wait_until_server_ms(
    target_server_ms: int,
    offset_ms: float,
    *,
    fire_early_ms: float = 0.0,
    on_final_seconds=None,
    resync_thresholds_s: tuple[float, ...] = (5.0, 0.3),
    resync_budget_ms: float = 200.0,
) -> tuple[float, float]:
    """Same wait math as collector; GC pause omitted (Rust has no CPython GC)."""
    t0 = time.perf_counter()
    current_offset = offset_ms
    fired_resync: set[float] = set()
    while True:
        early_ns = int(float(fire_early_ms) * 1_000_000.0)
        deadline_ns = int(target_server_ms) * 1_000_000 - early_ns
        now_ns = server_now_ns(current_offset)
        remaining_ns = deadline_ns - now_ns
        if remaining_ns <= 0:
            break
        remaining_ms = remaining_ns / 1_000_000.0
        if on_final_seconds:
            sec_left = remaining_ms / 1000.0
            for thr in resync_thresholds_s:
                if thr in fired_resync:
                    continue
                if 0 < sec_left <= thr:
                    fired_resync.add(thr)
                    if remaining_ms < float(resync_budget_ms) + 50.0:
                        break
                    updated = on_final_seconds(sec_left)
                    if updated is not None:
                        current_offset = float(updated)
                    break
        if remaining_ms > 20:
            time.sleep(min(remaining_ms / 1000.0 - 0.015, 0.05))
        else:
            off_ns = int(float(current_offset) * 1_000_000.0)
            _time_ns = time.time_ns
            while _time_ns() + off_ns < deadline_ns:
                pass
            break
    return (time.perf_counter() - t0) * 1000.0, float(current_offset)
