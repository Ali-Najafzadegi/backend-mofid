"""Group, rapid, and per-draft fire_at on the same clock as engine 1.

Engine 1 (`src/clock.rs` `wall_time_ms`, `tehran_hms_to_server_ms`, and
`src/barrage.rs` `mono_at` / `wait_out`) aims a shot at local
`CLOCK_REALTIME` milliseconds. `--offset-ms 0` keeps the broker sample out
of the deadline. One monotonic anchor is taken at the start of the wait.
A shot already due is skipped. After the wait, more than 1ms late is skipped.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable
from zoneinfo import ZoneInfo

from config import DraftCfg, GroupCfg
from redact import prefix_id
from shot_clock import Anchor, mono_deadline, tehran_unix_ms
from shot_clock import wait_until as mono_wait

TEHRAN = ZoneInfo("Asia/Tehran")


@dataclass
class ShotPlan:
    group: str
    account: str
    index: int
    draft: DraftCfg
    fire_at: str
    fire_at_dt: datetime
    draft_id: str | None = None
    slot: str = ""
    schedule: str = "group"
    spacing_ms: int = 0
    # Index of the group entry in the config. Same display name must stay separate.
    group_ordinal: int = 0


def parse_fire_at(value: str, day: date | None = None, tz: ZoneInfo = TEHRAN) -> datetime:
    """Parse HH:MM[:SS[.mmm]] on the given day (default today in tz)."""
    day = day or datetime.now(tz).date()
    parts = value.strip().split(":")
    if len(parts) < 2 or len(parts) > 3:
        raise ValueError(f"bad fire_at: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    sec = 0
    ms = 0
    if len(parts) == 3:
        sec_part = parts[2]
        if "." in sec_part:
            s, frac = sec_part.split(".", 1)
            sec = int(s)
            ms = int((frac + "000")[:3])
        else:
            sec = int(sec_part)
    return datetime(day.year, day.month, day.day, hour, minute, sec, ms * 1000, tzinfo=tz)


def send_style(schedule: str, mode: str) -> str:
    """batch, rapid, or per_draft.

    schedule group + mode batchCreate → one batch at the group fire_at.
    schedule group + mode sequential, or schedule rapid → one-by-one with spacing_ms.
    schedule per_draft → each draft's own fire_at. spacing_ms is ignored.
    """
    if mode == "batchCreate":
        return "batch"
    if schedule == "per_draft":
        return "per_draft"
    return "rapid"


def build_shot_plans(
    groups: list[GroupCfg],
    *,
    day: date | None = None,
    tz_name: str = "Asia/Tehran",
    id_by_key: dict[str, str] | None = None,
) -> list[ShotPlan]:
    """Build shots. `id_by_key` is slot → draft id (the id-map by_slot)."""
    tz = ZoneInfo(tz_name)
    day = day or datetime.now(tz).date()
    lookup = id_by_key or {}
    plans: list[ShotPlan] = []
    for gi, g in enumerate(groups):
        for i, d in enumerate(g.drafts):
            slot = d.slot or f"{g.name}:{i}"
            if g.schedule == "per_draft":
                fa = d.fire_at
                if not fa:
                    raise ValueError(f"group {g.name!r} draft[{i}] missing fire_at")
            else:
                fa = g.fire_at
                if not fa:
                    raise ValueError(f"group {g.name!r} missing fire_at")
            plans.append(
                ShotPlan(
                    group=g.name,
                    account=g.account,
                    index=i,
                    draft=d,
                    fire_at=str(fa),
                    fire_at_dt=parse_fire_at(str(fa), day=day, tz=tz),
                    draft_id=lookup.get(slot),
                    slot=slot,
                    schedule=g.schedule,
                    spacing_ms=int(g.spacing_ms or 0),
                    group_ordinal=gi,
                )
            )
    plans.sort(key=lambda p: (p.fire_at_dt, p.account, p.group, p.index))
    return plans


def target_unix_ms(target: datetime) -> int:
    """Unix ms for a Tehran civil time. The broker offset is not added."""
    local = target.astimezone(TEHRAN)
    return tehran_unix_ms(
        local.year,
        local.month,
        local.day,
        local.hour,
        local.minute,
        local.second,
        local.microsecond // 1000,
    )


def hold_for_shot(target: datetime, *, spin_all: bool = False) -> str:
    """Wait the way engine 1 waits. Returns ``fire``, ``skipped_past``, or ``skipped_late``."""
    deadline_ms = target_unix_ms(target)
    anchor = Anchor.now()
    return mono_wait(mono_deadline(anchor, deadline_ms), spin_all=spin_all)


def due_delta(target: datetime, now: datetime) -> float:
    """Seconds until target. Negative means already past. Zero means due now."""
    if now.tzinfo is None and target.tzinfo is not None:
        now = now.replace(tzinfo=target.tzinfo)
    return (target - now).total_seconds()


def wait_until(
    target: datetime,
    *,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    announce: Callable[[float], None] | None = None,
) -> None:
    """Wait until target on engine 1's clock.

    Injected ``now_fn`` / ``sleep_fn`` keep the test double. The real wait
    uses ``hold_for_shot`` and raises unless the arrival is ``fire``.
    """
    if now_fn is None and sleep_fn is None:
        result = hold_for_shot(target)
        if result != "fire":
            raise RuntimeError(f"{result}: {target.isoformat()} not fired")
        return
    now_fn = now_fn or (lambda: datetime.now(target.tzinfo or TEHRAN))
    sleep_fn = sleep_fn or time.sleep
    while True:
        remaining = due_delta(target, now_fn())
        if remaining <= 0:
            return
        if announce:
            announce(remaining)
        sleep_fn(min(remaining, 1.0))


def format_plan_line(p: ShotPlan) -> str:
    did = prefix_id(p.draft_id) if p.draft_id else "(no-id)"
    return (
        f"{p.fire_at}  {p.account}/{p.group}[{p.index}] slot={p.slot}  "
        f"{p.draft.symbol_isin} qty={p.draft.quantity} px={p.draft.price}  draft={did}"
    )
