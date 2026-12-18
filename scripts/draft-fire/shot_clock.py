"""Fixed-grid shot clock from engine 1.

Deadlines stay on ``start + n * spacing`` until the first time at or after
``end``. Asia/Tehran civil time is unix milliseconds with no broker offset.
One anchor maps a deadline onto ``perf_counter``. A deadline already due is
``skipped_past`` and does not move later shots. After a wait, more than 1ms
late is ``skipped_late``; 1ms or less is ``fire``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")

# src/barrage.rs: LATE_LIMIT 1ms, APPROACH 2ms, SPIN_TAIL 200us, sleep chunks 50ms.
_LATE_LIMIT_S = 0.001
_APPROACH_S = 0.002
_SPIN_TAIL_S = 0.0002
_SLEEP_CHUNK_S = 0.050

__all__ = [
    "Anchor",
    "arrive",
    "grid",
    "mono_deadline",
    "tehran_unix_ms",
    "wait_until",
]


def tehran_unix_ms(year: int, month: int, day: int, h: int, m: int, s: int, ms: int) -> int:
    """Unix milliseconds for a civil Asia/Tehran time. Offset stays 0."""
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59 and 0 <= ms <= 999):
        raise ValueError(f"time out of range: {h:02d}:{m:02d}:{s:02d}.{ms:03d}")
    local = datetime(year, month, day, h, m, s, ms * 1000, tzinfo=TEHRAN)
    utc = local.astimezone(timezone.utc)
    delta = utc - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000


def grid(start_ms: int, end_ms: int, spacing_ms: int) -> list[int]:
    """Shot ``n`` is due at ``start_ms + n * spacing_ms`` while that is ``< end_ms``."""
    if spacing_ms <= 0:
        return []
    times: list[int] = []
    n = 0
    while True:
        due = start_ms + n * spacing_ms
        if due >= end_ms:
            break
        times.append(due)
        n += 1
    return times


@dataclass(frozen=True, slots=True)
class Anchor:
    """One paired sample: wall unix ms, and monotonic seconds (``perf_counter``)."""

    wall_ms: int
    mono: float

    @classmethod
    def now(cls) -> Anchor:
        mono = time.perf_counter()
        wall_ms = time.time_ns() // 1_000_000
        return cls(wall_ms=wall_ms, mono=mono)


def mono_deadline(anchor: Anchor, deadline_ms: int) -> float:
    """Monotonic seconds for a unix-ms deadline. No broker offset is added."""
    return anchor.mono + (deadline_ms - anchor.wall_ms) / 1000.0


def arrive(deadline_mono: float, now_mono: float, waited: bool) -> str:
    """``skipped_past`` if already due before a wait; else the 1ms wake rule.

    Not waited and ``now >= deadline`` → ``skipped_past``.
    Waited and lateness ``> 0.001`` s → ``skipped_late``.
    Otherwise ``fire`` (on time, early, or at most 1ms late).
    """
    if not waited and now_mono >= deadline_mono:
        return "skipped_past"
    if waited and (now_mono - deadline_mono) > _LATE_LIMIT_S:
        return "skipped_late"
    return "fire"


def wait_until(
    deadline_mono: float,
    *,
    spin_all: bool = False,
    sleep_fn: Callable[[float], None] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> str:
    """Wait until ``deadline_mono``, then return :func:`arrive`.

    Production (no injected clock): ``spin_all`` busy-waits the whole gap.
    Otherwise sleep at most 50ms at a time until 2ms remain, spin that
    approach, and tight-spin the last 200us. Injected ``now_fn`` / ``sleep_fn``
    never busy-waits; the spin region is slept so tests can move a fake clock.
    """
    now = now_fn if now_fn is not None else time.perf_counter
    sleep = sleep_fn if sleep_fn is not None else time.sleep
    injected = now_fn is not None or sleep_fn is not None

    opened = now()
    if deadline_mono <= opened:
        return arrive(deadline_mono, opened, False)

    while True:
        t = now()
        if t >= deadline_mono:
            break
        left = deadline_mono - t
        if injected:
            if spin_all or left <= _APPROACH_S:
                step = left
            else:
                step = left - _APPROACH_S
                if step > _SLEEP_CHUNK_S:
                    step = _SLEEP_CHUNK_S
            if step <= 0:
                step = left
            before = t
            sleep(step)
            if now() <= before:
                raise RuntimeError("sleep_fn did not advance the monotonic clock")
            continue
        if left <= _SPIN_TAIL_S:
            while now() < deadline_mono:
                pass
            break
        if left <= _APPROACH_S or spin_all:
            continue
        step = left - _APPROACH_S
        if step > _SLEEP_CHUNK_S:
            step = _SLEEP_CHUNK_S
        sleep(step)

    return arrive(deadline_mono, now(), True)
