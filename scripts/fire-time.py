#!/usr/bin/env python3
"""Fire time from the past fires plus a live measurement of the broker clock.

  scripts/fire-time.py learn             what the past fires say: the boundary, waits, ranks
  scripts/fire-time.py live              measure the broker clock now, print the times; changes nothing
  scripts/fire-time.py live --write      the same, and write the start times into fire-plan.conf
  scripts/fire-time.py live --fire       the same, and start the fire (scripts/fire-tmux.sh start)
  scripts/fire-time.py live --fire --sensor kernel     ... and record the network around the gate

The idea
  A shot is rejected (11000, group closed) when it is sent too early and accepted
  when it is sent late enough. Every fire leaves both kinds in reports/. In the
  broker's clock (our send time + the broker clock offset the engine measured that
  morning) the last rejected and the first accepted send time of the recent days
  give the boundary, and from it the zero of the ladder.
  `live` measures the broker clock offset via scripts/oms-clock.py (read-only
  server-time; the order endpoint is never touched), turns the boundary back
  into our clock, lays the accounts on a ladder that starts just after it, and
  writes the start times. The fire engine stays at --offset-ms 0 so the offset
  is applied once, in this plan.

  If the history is not good enough, the plan file is left as it is and --fire
  still starts that plan. If the live oms-clock measurement itself fails
  (ok=false), the previous plan is not fired: the start times are laid out with
  the last ok offset from this morning's oms-clock log (at most 30 minutes old),
  or the run stops. When --fire starts more than five minutes early, a second
  measurement at T−180 s rewrites the plan if the offset moved by more than 0.5 ms.

OMS create times
  When logs/oms-history-<date>.jsonl exists for the recent days (written by
  scripts/oms-history.py pull), every shot near the gate also has the time the
  OMS stamped on it, the rejected ones included. Then each shot says how far its
  send time was from the one that would have been stamped at --target-create
  (default +75 ms; the gate has been between +62 and +78 in that clock), and the
  ladder zero comes from that instead of from accepted/rejected alone.

Scouts
  --scouts A9:-300,A8:-220 takes those accounts off the ladder. Their second shot
  is sent that many ms before the gate (broker clock), to measure the wait closer
  to the gate than the other accounts' probes do. Their next shot comes 340 ms
  later, after the gate, so a scout does not get a good rank that day.

All times in the output are Tehran time. "rel" is milliseconds after the gate
(08:45:00.000), so -79.0 means 08:44:59.921.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import statistics as st
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))
SERVER_TIME_PATH = "/easy/api/account/server-time/{client_ms}"
REPORT_NAME = re.compile(r"^fire-(\d{4}-\d{2}-\d{2})\.json(\.prev-\d+)?$")
# Legacy: A1  start [end]
ACCOUNT_LINE = re.compile(r"^(\s*)(A[1-9][0-9]?)(\s+)(\S+)(?:(\s+)(\S+))?(\s*)$")
# Multi-symbol slot: A1-MYKT  A1  IRO5…  مایکت  500  start [end]
SLOT_LINE = re.compile(
    r"^(\s*)([A-Za-z0-9_-]+)(\s+)(A[1-9][0-9]?)(\s+)(\S+)(\s+)(\S+)(\s+)(\d+)(\s+)(\S+)(?:(\s+)(\S+))?(\s*)$"
)
SETTING_LINE = re.compile(r"^\s*([a-z_]+)\s*=\s*(.*?)\s*$")
SYM_START = re.compile(r"^sym(?:\s|$)")
SYM_LINE = re.compile(r"^sym\s+(\S+)\s+(\S+)\s+(\S+)\s*$")
ISIN_RE = re.compile(r"IR[A-Z0-9]{10}")
REPORT_DIR = re.compile(r"^A[1-9][0-9]?(?:-[A-Za-z0-9_-]+)?$")
# create_us is required. leg= is optional and present only on a multi-leg line.
OMS_LINE = re.compile(
    r"\boms order_id=(\S+) create_datetime=\S+ create_us=(\d+)\b(?:.*?\bleg=(\d+))?"
)
NOTE_PREFIX = "# fire-time.py: "

ZONE_MS = 1500          # shots further than this from the gate are not gate shots
RAW_LIMIT_MS = 50.0     # the engine's own limit for a believable broker clock offset
CLUSTER_MS = 1.5        # samples within this of the smallest round trip are kept
MIN_KEPT = 5
MAX_SPREAD_MS = 2.0     # accounts must agree on the broker clock this well
GAP_CAP_MS = 4.0        # a wider gap between rejected and accepted is not split in the middle
CREATE_WINDOW_MS = 80.0 # a shot stamped further than this from the target says little about the boundary
CREATE_NEAR_MS = 20.0   # shots stamped within this of the target count most
STAMP_LIMIT_MS = 5000   # a stamp further than this from the send is not the OMS's create time
SCOUT_RANGE_MS = (-600, -100)
OMS_REJECTED = ("11000", "1003")


def root_dir() -> Path:
    return Path(os.environ.get("FIRE_ROOT") or Path(__file__).resolve().parents[1])


# ------------------------------------------------------------------ time helpers
def tod_ms(text: str) -> int:
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d{1,3}))?", text)
    if not m:
        raise ValueError(f"'{text}' is not a time like 08:44:59.200")
    frac = (m.group(4) or "").ljust(3, "0")
    return int(m.group(1)) * 3600000 + int(m.group(2)) * 60000 + int(m.group(3)) * 1000 + int(frac)


def tod_text(ms: float, digits: int = 3) -> str:
    """Milliseconds of the day -> HH:MM:SS.mmm (digits=4 adds a tenth of a millisecond)."""
    scale = 10 ** (digits - 3)
    ticks = round(ms * scale)
    whole, part = divmod(ticks, 1000 * scale)
    return "%02d:%02d:%02d.%0*d" % (whole // 3600, whole // 60 % 60, whole % 60, digits, part)


def gate_epoch_ms(date: str, gate_ms: int) -> int:
    day = dt.datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=TEHRAN)
    return int(day.timestamp() * 1000) + gate_ms


def now_tod_ms() -> int:
    fake = os.environ.get("FIRE_NOW")
    if fake:
        return tod_ms(fake)
    now = dt.datetime.now(TEHRAN)
    return now.hour * 3600000 + now.minute * 60000 + now.second * 1000 + now.microsecond // 1000


def today() -> str:
    return os.environ.get("FIRE_TODAY") or dt.datetime.now(TEHRAN).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ history
def _leg_number(value):
    """Integer leg, or None when the report did not record one."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def oms_backfill(root: Path, date: str) -> dict:
    """OMS create time (us) from logs/oms-create-<date>.log, when that file exists.

    A line without leg= is stored under the order id, as before. A line with
    leg= is stored under (order id, leg) so two legs that reused an order id
    do not overwrite each other.
    """
    found = {}
    path = root / "logs" / f"oms-create-{date}.log"
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = OMS_LINE.search(line)
            if not m:
                continue
            order_id, us, leg = m.group(1), int(m.group(2)), m.group(3)
            if leg is None:
                found[order_id] = us
            else:
                found[(order_id, int(leg))] = us
    return found


def _oms_us(found: dict, order_id, leg):
    if not found or not order_id:
        return None
    if leg is not None and (order_id, leg) in found:
        return found[(order_id, leg)]
    if leg is None:
        return found.get(order_id)
    return None


def _boundary_legs(rep: dict) -> tuple:
    """(use only leg 0, that leg's ISIN) when the report has a legs array."""
    legs = rep.get("legs")
    if not isinstance(legs, list) or not any(isinstance(leg, dict) for leg in legs):
        return False, None
    isin = None
    for leg in legs:
        if isinstance(leg, dict) and _leg_number(leg.get("leg")) == 0:
            isin = leg.get("isin")
            break
    if not isin:
        for leg in legs:
            if isinstance(leg, dict) and leg.get("isin"):
                isin = leg.get("isin")
                break
    return True, isin


def oms_history(root: Path, date: str) -> dict:
    """order id -> row of logs/oms-history-<date>.jsonl (scripts/oms-history.py pull), or {}."""
    found = {}
    path = root / "logs" / f"oms-history-{date}.jsonl"
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
                found[row["order_id"]] = row
            except (ValueError, KeyError, TypeError):
                continue
    return found


def load_days(root: Path, gate_ms: int) -> dict:
    """date -> {'raw': broker clock offset of that morning, 'shots': [...], 'sits': [...]}.

    Only shots within ZONE_MS of the gate count, so an afternoon test is ignored.
    """
    days: dict = {}
    reports = root / "reports"
    files = []
    if reports.is_dir():
        files += [(p, "-") for p in reports.iterdir() if p.is_file()]
        for sub in reports.iterdir():
            if sub.is_dir() and REPORT_DIR.fullmatch(sub.name):
                # Label by account folder when slot_id is A1-MYKT → A1; else the dir name.
                acct = sub.name.split("-", 1)[0] if "-" in sub.name else sub.name
                files += [(p, acct) for p in sub.iterdir() if p.is_file()]
    for path, acct in sorted(files):
        m = REPORT_NAME.match(path.name)
        if not m:
            continue
        date = m.group(1)
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rep, dict):
            continue
        gate = gate_epoch_ms(date, gate_ms)
        # A report with legs[] mixes instruments that may open at different
        # instants. The boundary uses only leg 0, the highest-priority symbol.
        # Reports without legs are read exactly as before.
        multi, leg0_isin = _boundary_legs(rep)
        shots = []
        for s in rep.get("shots") or []:
            if not isinstance(s, dict):
                continue
            if multi and _leg_number(s.get("leg")) != 0:
                continue
            sent = s.get("sent_local_ms") or s.get("sent_ms")
            back = s.get("response_local_ms") or s.get("response_ms")
            if sent is None or abs(sent - gate) > ZONE_MS:
                continue
            shots.append({
                "acct": acct, "index": s.get("index"), "class": str(s.get("class")),
                "rel": sent - gate, "d": None if back is None else back - sent,
                "order_id": s.get("order_id"), "create": None,
            })
        if not shots:
            continue
        day = days.setdefault(date, {"raws": [], "shots": [], "sits": [], "oms": None, "hist": None,
                                     "boundary_notes": []})
        if multi:
            note = f"{acct} multi-symbol report: boundary from leg 0 {leg0_isin or '?'}"
            if note not in day["boundary_notes"]:
                day["boundary_notes"].append(note)
        if day["hist"] is None:
            day["hist"] = oms_history(root, date)
        for row in shots:
            order = day["hist"].get(row["order_id"])
            if (order and isinstance(order.get("create_rel_ms"), (int, float))
                    and (order.get("error") or "") in ("",) + OMS_REJECTED
                    and abs(order["create_rel_ms"] - row["rel"]) <= STAMP_LIMIT_MS):
                row["create"] = float(order["create_rel_ms"])
        if isinstance(rep.get("raw_offset_ms"), (int, float)):
            day["raws"].append(float(rep["raw_offset_ms"]))
        day["shots"] += shots
        if day["oms"] is None:
            day["oms"] = oms_backfill(root, date)
        for s in rep.get("sits") or []:
            if not isinstance(s, dict):
                continue
            if multi and _leg_number(s.get("leg")) != 0:
                continue
            sent = s.get("sent_ms")
            if sent is None or abs(sent - gate) > ZONE_MS:
                continue
            created = s.get("oms_create_us") or _oms_us(day["oms"], s.get("order_id"), _leg_number(s.get("leg")))
            oms_rel = None if created is None else (int(created) - gate * 1000) / 1000.0
            if oms_rel is None and s.get("order_id") in day["hist"]:
                oms_rel = day["hist"][s["order_id"]].get("create_rel_ms")
            day["sits"].append({
                "acct": acct, "rel": sent - gate, "rank": s.get("rank") or None,
                "oms_rel": oms_rel,
            })
    for day in days.values():
        day["raw"] = st.median(day["raws"]) if day["raws"] else None
        for row in day["shots"] + day["sits"]:
            row["brk"] = None if day["raw"] is None else row["rel"] + day["raw"]
    return days


def recent_days(days: dict, count: int, since: str | None, before: str | None = None) -> list:
    """The last `count` fire days that have a broker clock offset, oldest first."""
    names = [d for d in sorted(days) if days[d]["raw"] is not None
             and (since is None or d >= since) and (before is None or d < before)]
    return names[-count:]


def estimate_boundary(days: dict, names: list, decay: float = 0.7):
    """The send time (broker clock, ms after the gate) that best splits rejected from accepted.

    Recent days weigh more. With no conflict the boundary lies in the gap between
    the last rejected and the first accepted shot. With conflicts (a day whose
    boundary moved) the gap is the split with the least weighted disagreement, and
    of equal splits the latest one, because being early costs far more than late.

    'zero' is where the ladder is counted from: the middle of the gap, but never
    more than GAP_CAP_MS / 2 before the first accepted send time. A wide gap only
    says that nobody has tried the time in between yet.
    """
    points = []
    for age, name in enumerate(reversed(names)):
        for s in days[name]["shots"]:
            if s["brk"] is not None and s["class"] in ("11000", "ok"):
                points.append((s["brk"], s["class"] == "ok", decay ** age))
    if not any(ok for _, ok, _ in points) or all(ok for _, ok, _ in points):
        return None
    xs = sorted({x for x, _, _ in points})
    best = None
    for lo, hi in zip(xs, xs[1:]):
        cut = (lo + hi) / 2
        wrong = [(x, ok, w) for x, ok, w in points if (x < cut) == ok]
        cost = sum(w for _, _, w in wrong)
        if best is None or cost <= best["cost"] + 1e-12:
            best = {"b": cut, "lo": lo, "hi": hi, "cost": cost, "conflicts": len(wrong)}
    best["zero"] = best["hi"] - min(best["hi"] - best["lo"], GAP_CAP_MS) / 2
    best["days"] = list(names)
    best["points"] = len(points)
    return best


def weighted_median(pairs: list) -> float:
    """pairs of (value, weight)."""
    pairs = sorted(pairs)
    half = sum(w for _, w in pairs) / 2
    run = 0.0
    for value, weight in pairs:
        run += weight
        if run >= half:
            return value
    return pairs[-1][0]


def day_create_boundary(day: dict, target: float, slope: float):
    """The send time (broker clock) that the OMS would have stamped at `target` on that day.

    Every shot stamped within CREATE_WINDOW_MS of the target gives one estimate:
    its send time moved by (target - its stamp) / slope, where slope is how many
    ms later the stamp gets for each ms the send is later (about 2.5 near the gate).
    Shots stamped close to the target count most.
    """
    points = []
    for s in day["shots"]:
        if s["brk"] is None or s.get("create") is None or abs(s["create"] - target) > CREATE_WINDOW_MS:
            continue
        weight = 1.0 / (1.0 + abs(s["create"] - target) / CREATE_NEAR_MS)
        points.append((s["brk"] + (target - s["create"]) / slope, weight))
    if not points:
        return None
    values = [v for v, _ in points]
    return {"b": weighted_median(points), "n": len(points), "lo": min(values), "hi": max(values)}


def estimate_create_boundary(days: dict, names: list, target: float, slope: float, decay: float = 0.3):
    """Ladder zero from the OMS create times of the recent days; None when no day has them.

    The newest day with create times counts most, each older one `decay` as much:
    on the days we have, the day before predicted a day better than an average
    of several days did.
    """
    per_day = [(name, day_create_boundary(days[name], target, slope)) for name in names]
    usable = [(name, d) for name, d in per_day if d is not None]
    if not usable:
        return None
    pairs = [(d["b"], decay ** age) for age, (_, d) in enumerate(reversed(usable))]
    total = sum(w for _, w in pairs)
    zero = sum(v * w for v, w in pairs) / total
    return {"zero": zero, "per_day": usable, "days": [n for n, _ in usable],
            "points": sum(d["n"] for _, d in usable), "target": target, "slope": slope,
            "newest": usable[-1][0], "spread": max(v for v, _ in pairs) - min(v for v, _ in pairs)}


def boundary_note_lines(days: dict, names: list) -> list:
    """Lines to print when a multi-symbol report contributed only leg 0."""
    lines = []
    for name in names:
        day = days.get(name) or {}
        for note in day.get("boundary_notes") or []:
            lines.append(f"{name} {note}")
    return lines


def choose_boundary(days: dict, names: list, args):
    """(zero, 'create' or 'sends', the estimate) or (None, None, None)."""
    if args.boundary != "sends":
        est = estimate_create_boundary(days, names, args.target_create, args.slope)
        if est is not None and -400.0 <= est["zero"] <= 0.0:
            return est["zero"], "create", est
        if args.boundary == "create":
            return None, None, None
    est = estimate_boundary(days, names)
    if est is None:
        return None, None, None
    return est["zero"], "sends", est


def parse_scouts(text: str | None, ids: list) -> dict:
    """'A9:-300,A8:-220' -> {'A9': -300.0, 'A8': -220.0}; raises ValueError with the reason."""
    scouts = {}
    for part in [p.strip() for p in (text or "").split(",") if p.strip()]:
        m = re.fullmatch(r"(A[1-9][0-9]?):(-?\d+(?:\.\d+)?)", part)
        if not m:
            raise ValueError(f"'{part}' is not like A9:-300")
        acct, at = m.group(1), float(m.group(2))
        if acct not in ids:
            raise ValueError(f"{acct} is not in the plan")
        if acct in scouts:
            raise ValueError(f"{acct} is named twice")
        if not SCOUT_RANGE_MS[0] <= at <= SCOUT_RANGE_MS[1]:
            raise ValueError(f"{acct}: a scout shot must be between {SCOUT_RANGE_MS[0]} and {SCOUT_RANGE_MS[1]} ms")
        scouts[acct] = at
    if scouts and len(scouts) >= len(ids):
        raise ValueError("at least one account must stay on the ladder")
    return scouts


def day_bracket(day: dict):
    rej = [s["brk"] for s in day["shots"] if s["class"] == "11000" and s["brk"] is not None]
    acc = [s["brk"] for s in day["shots"] if s["class"] == "ok" and s["brk"] is not None]
    return (max(rej) if rej else None, min(acc) if acc else None)


def ladder(b: float, first: float, step: float, count: int) -> list:
    return [b + first + i * step for i in range(count)]


# ------------------------------------------------------------------ learn
def fmt(value, spec="%+.1f", none="-"):
    return none if value is None else spec % value


def cmd_learn(args) -> int:
    root = root_dir()
    gate_ms = tod_ms(args.gate)
    days = load_days(root, gate_ms)
    names = recent_days(days, args.days, args.since)
    if not names:
        print("no fire report near the gate with a broker clock offset was found in", root / "reports")
        return 1
    print(f"gate {args.gate}   rel = ms after the gate   broker = our send time + that morning's broker clock offset")
    print()
    print("%-10s %7s %5s  %-19s %-19s" % ("day", "offset", "accts", "last rejected", "first accepted"))
    print("%-10s %7s %5s  %-9s %-9s %-9s %-9s" % ("", "ms", "", "ours", "broker", "ours", "broker"))
    for name in names:
        day = days[name]
        rej = [s for s in day["shots"] if s["class"] == "11000"]
        acc = [s for s in day["shots"] if s["class"] == "ok"]
        last = max(rej, key=lambda s: s["rel"]) if rej else None
        first = min(acc, key=lambda s: s["rel"]) if acc else None
        print("%-10s %+7.2f %5d  %-9s %-9s %-9s %-9s" % (
            name, day["raw"], len({s["acct"] for s in day["shots"]}),
            fmt(last and last["rel"], "%+d"), fmt(last and last["brk"]),
            fmt(first and first["rel"], "%+d"), fmt(first and first["brk"])))
    notes = boundary_note_lines(days, names)
    if notes:
        print()
        for line in notes:
            print(line)
    created = estimate_create_boundary(days, names, args.target_create, args.slope)
    if created is not None:
        print()
        print("from the OMS create times (logs/oms-history-*.jsonl): the send time, broker clock, that would have been stamped %+g ms" % args.target_create)
        for name, d in created["per_day"]:
            print("  %s  %+7.1f   (%d shot%s, their estimates %+.0f..%+.0f)" % (
                name, d["b"], d["n"], "" if d["n"] == 1 else "s", d["lo"], d["hi"]))
        print("  ladder zero from these: %+.1f ms = %s   (newest day counts most; the days differ by %.0f ms)" % (
            created["zero"], tod_text(gate_ms + created["zero"], 4), created["spread"]))
        every_c = [n for n in recent_days(days, 10 ** 6, args.since)
                   if day_create_boundary(days[n], args.target_create, args.slope)]
        misses = []
        for i, name in enumerate(every_c):
            prior = estimate_create_boundary(days, every_c[max(0, i - args.days):i], args.target_create, args.slope) if i else None
            if prior is not None:
                misses.append(abs(prior["zero"] - day_create_boundary(days[name], args.target_create, args.slope)["b"]))
        if len(misses) >= 3:
            print("  from one fire day to the next this moved by %.0f ms on average (median %.0f, most %.0f; %d days):"
                  " a ladder narrower than that misses on many days" % (
                      st.mean(misses), st.median(misses), max(misses), len(misses)))
    est = estimate_boundary(days, names)
    print()
    if est is None:
        print("boundary: cannot be estimated, the days above do not have both a rejected and an accepted shot")
        return 1
    print("boundary (broker clock): between %+.1f (rejected) and %+.1f (accepted);  ladder zero %+.1f ms = %s" % (
        est["lo"], est["hi"], est["zero"], tod_text(gate_ms + est["zero"], 4)))
    print("  from %d shots on %d days, %d of them on the wrong side of it" % (
        est["points"], len(names), est["conflicts"]))
    if est["conflicts"]:
        print("  the boundary moved between these days; the ladder has to be wider than the movement")
    every = recent_days(days, 10 ** 6, args.since)
    brackets = [(day_bracket(days[n]), n) for n in every]
    rej = max(((b[0], n) for b, n in brackets if b[0] is not None), default=None)
    acc = min(((b[1], n) for b, n in brackets if b[1] is not None), default=None)
    if rej and acc and acc[0] < rej[0]:
        print("  over all %d fire days it moved by at least %.0f ms: accepted at %+.1f on %s, rejected at %+.1f on %s" % (
            len(every), rej[0] - acc[0], acc[0], acc[1], rej[0], rej[1]))
    back = [s["rel"] + s["d"] for n in days for s in days[n]["shots"]
            if s["class"] == "11000" and s["d"] is not None and s["rel"] >= -300 and len(days[n]["shots"]) <= 60]
    if back:
        print("  no order rejected in the last 300 ms before the gate was answered later than %+d ms after it (n=%d, all days)" % (
            max(back), len(back)))

    # waits near the gate
    print()
    print("wait near the gate (ms)")
    for name in names:
        day = days[name]
        early = [s["d"] for s in day["shots"] if s["class"] == "11000" and s["d"] is not None
                 and s["brk"] < est["zero"] - 250]
        near = [s["d"] for s in day["shots"] if s["class"] == "11000" and s["d"] is not None
                and s["brk"] >= est["zero"] - 60]
        inside = [s["oms_rel"] - s["rel"] for s in day["sits"] if s["oms_rel"] is not None]
        print("  %s  answer to early probes: %s   answer to the last rejected shots: %s   send -> OMS create: %s" % (
            name,
            "median %d (n=%d)" % (st.median(early), len(early)) if early else "-",
            "median %d, %d..%d (n=%d)" % (st.median(near), min(near), max(near), len(near)) if near else "-",
            "%d..%d (n=%d)" % (min(inside), max(inside), len(inside)) if inside else "-"))

    # rank against lateness
    rows = [(name, s) for name in names for s in days[name]["sits"] if s["rank"] and s["brk"] is not None]
    if rows:
        print()
        print("rank of the accepted orders")
        print("  %-10s %-4s %14s %12s %8s" % ("day", "acct", "sent (broker)", "after zero", "rank"))
        for name, s in sorted(rows, key=lambda r: (r[0], r[1]["brk"])):
            print("  %-10s %-4s %+14.1f %+12.1f %8d" % (name, s["acct"], s["brk"], s["brk"] - est["zero"], s["rank"]))
    for name in names:
        pts = [(s["oms_rel"], s["rank"]) for s in days[name]["sits"] if s["rank"] and s["oms_rel"] is not None]
        if len(pts) >= 2 and max(p[0] for p in pts) > min(p[0] for p in pts):
            mx, my = st.mean(p[0] for p in pts), st.mean(p[1] for p in pts)
            slope = sum((x - mx) * (y - my) for x, y in pts) / sum((x - mx) ** 2 for x, _ in pts)
            print("  %s  queue grows about %.0f orders per ms of OMS time (n=%d)" % (name, slope, len(pts)))

    # walk forward: what the ladder of each day would have met, using only the days before it
    print()
    print("walk forward (ladder first=%+g step=%g, %d accounts, ladder zero from the earlier days only)" % (
        args.first, args.step, args.accounts))
    shown = False
    for i, name in enumerate(names):
        if i == 0:
            continue
        prior = estimate_boundary(days, names[max(0, i - args.days):i])
        if prior is None:
            continue
        last_rej, first_acc = day_bracket(days[name])
        keys = ladder(prior["zero"], args.first, args.step, args.accounts)
        early = sum(1 for k in keys if last_rej is not None and k <= last_rej)
        fine = sum(1 for k in keys if first_acc is not None and k >= first_acc)
        print("  %s  ladder zero %+.1f   that day: rejected up to %s, accepted from %s"
              "   ->  %d too early, %d in, %d unknown" % (
                  name, prior["zero"], fmt(last_rej), fmt(first_acc), early, fine, len(keys) - early - fine))
        shown = True
    if not shown:
        print("  not enough days yet")
    return 0


# ------------------------------------------------------------------ plan file
def _qty_ok(qty: str) -> bool:
    if qty == "max":
        return True
    if not re.fullmatch(r"[0-9]+", qty):
        return False
    return any(ch != "0" for ch in qty)


def _take_leg(legs: list, who: str, path: Path, line_no: int, isin: str, sym: str, qty: str) -> None:
    if not ISIN_RE.fullmatch(isin):
        raise ValueError(f"{path} line {line_no}: {who}: bad ISIN '{isin}' (want IR and 10 letters or digits)")
    if (not sym) or (":" in sym):
        raise ValueError(f"{path} line {line_no}: {who}: symbol '{sym}' must be one token without ':'")
    if not _qty_ok(qty):
        raise ValueError(f"{path} line {line_no}: {who}: bad qty '{qty}' (want a positive integer or max)")
    if any(existing["isin"] == isin for existing in legs):
        raise ValueError(f"{path} line {line_no}: {who}: lists ISIN {isin} twice")
    if len(legs) >= 3:
        raise ValueError(f"{path} line {line_no}: {who}: has more than 3 symbols")
    legs.append({"isin": isin, "symbol": sym, "qty": qty, "line": line_no})


def read_plan(path: Path) -> dict:
    """Settings, legacy account lines, and sym lines of fire-plan.conf.

    A multi-symbol slot line is refused. Sym lines before the first account are
    the default leg list; later sym lines belong to the account above them and
    replace that default. A line that starts with sym but is not
    `sym ISIN symbol qty` is an error. Any other unrecognized line is ignored,
    as it was before sym lines existed, so an old plan still loads. Each entry
    has id=account=A{n}. `legs` is set only when that account has its own sym
    lines. `default_legs` is the list from before the first account.
    """
    settings = {"spacing": "340", "window": "1120", "session": "acc",
                "bin": "target/release/sarkhati-fire-engine-11", "accounts_dir": "/root/accts"}
    accounts = []
    default_legs: list = []
    seen_account = False
    lines = path.read_text(encoding="utf-8").split("\n")
    for number, line in enumerate(lines):
        body = line.split("#", 1)[0].replace("\r", "")
        if not body.strip():
            continue
        if SLOT_LINE.match(body):
            raise ValueError(
                f"{path}: refusing slot lines such as A12-AB; "
                "the morning plan must be legacy lines like 'A1 08:44:59.096' only"
            )
        m = ACCOUNT_LINE.match(body)
        if m:
            start = tod_ms(m.group(4))
            end = tod_ms(m.group(6)) if m.group(6) else None
            accounts.append({
                "id": m.group(2),
                "account": m.group(2),
                "start": start,
                "end": end,
                "line": number,
                "kind": "legacy",
            })
            seen_account = True
            continue
        m = SETTING_LINE.match(body)
        if m:
            settings[m.group(1)] = m.group(2)
            continue
        stripped = body.strip()
        if SYM_START.match(stripped):
            got = SYM_LINE.match(stripped)
            if not got:
                who = accounts[-1]["id"] if seen_account else "default symbol list"
                raise ValueError(
                    f"{path} line {number + 1}: {who}: sym line wants "
                    "'sym <ISIN> <symbol> <qty>' (qty is a positive integer or max), "
                    f"got {stripped!r}"
                )
            who = accounts[-1]["id"] if seen_account else "default symbol list"
            dest = accounts[-1].setdefault("legs", []) if seen_account else default_legs
            _take_leg(dest, who, path, number + 1, got.group(1), got.group(2), got.group(3))
            continue
    ids = [a["id"] for a in accounts]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: a slot/account is listed twice")
    mode = settings.get("leg_mode")
    if mode is not None and mode not in ("all", "rotate"):
        raise ValueError(f"{path}: leg_mode must be all or rotate, got {mode!r}")
    if default_legs or any("legs" in a for a in accounts):
        for acc in accounts:
            if "legs" not in acc and not default_legs:
                if not settings.get("isin") or not settings.get("symbol"):
                    raise ValueError(
                        f"{path} line {acc['line'] + 1}: {acc['id']} has no symbol "
                        "(no sym lines, no default list, and global isin/symbol is empty)"
                    )
    return {"settings": settings, "accounts": accounts, "lines": lines, "default_legs": default_legs}


def write_plan(path: Path, plan: dict, starts: dict, note: str) -> Path:
    """Replace only the start (and a given end) of the account/slot lines. The old file is kept beside it."""
    lines = list(plan["lines"])
    for acc in plan["accounts"]:
        new = starts[acc["id"]]
        body, hash_, comment = lines[acc["line"]].partition("#")
        raw = body.replace("\r", "")
        if acc.get("kind") == "slot":
            m = SLOT_LINE.match(raw)
            # groups: 1 indent, 2 slot, 3 ws, 4 acct, 5 ws, 6 isin, 7 ws, 8 sym, 9 ws, 10 qty, 11 ws, 12 start, 13 ws, 14 end, 15 trail
            text = (
                m.group(1) + m.group(2) + m.group(3) + m.group(4) + m.group(5)
                + m.group(6) + m.group(7) + m.group(8) + m.group(9) + m.group(10)
                + m.group(11) + tod_text(new)
            )
            if acc["end"] is not None:
                text += m.group(13) + tod_text(acc["end"] + new - acc["start"])
            lines[acc["line"]] = text + m.group(15) + hash_ + comment
        else:
            m = ACCOUNT_LINE.match(raw)
            text = m.group(1) + m.group(2) + m.group(3) + tod_text(new)
            if acc["end"] is not None:
                text += m.group(5) + tod_text(acc["end"] + new - acc["start"])
            lines[acc["line"]] = text + m.group(7) + hash_ + comment
    lines = [ln for ln in lines if not ln.startswith(NOTE_PREFIX)]
    first = min(a["line"] for a in plan["accounts"])
    first -= sum(1 for ln in plan["lines"][:first] if ln.startswith(NOTE_PREFIX))
    lines.insert(first, NOTE_PREFIX + note)
    backup = path.with_name(path.name + ".bak-" + dt.datetime.now(TEHRAN).strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    os.replace(tmp, path)
    return backup


# ------------------------------------------------------------------ live measurement
def cluster_offset(table: list):
    """Broker clock minus ours from one account's samples: the median over the samples
    whose round trip is within CLUSTER_MS of the smallest. Same quantity as the
    engine's "CLOCK offset ... raw=" (which keeps the single smallest round trip)."""
    rows = [r for r in table if isinstance(r.get("rtt_ms"), (int, float))
            and isinstance(r.get("offset_ms"), (int, float))]
    if not rows:
        return None
    low = min(r["rtt_ms"] for r in rows)
    kept = [r["offset_ms"] for r in rows if r["rtt_ms"] <= low + CLUSTER_MS]
    if len(kept) < MIN_KEPT:
        return None
    return {"raw": st.median(kept), "rtt": low, "kept": len(kept), "n": len(rows)}


def probe_account(engine: Path, token: Path, samples: int):
    with tempfile.NamedTemporaryFile(prefix="fire-time.", suffix=".json", delete=False) as tmp:
        report = Path(tmp.name)
    try:
        done = subprocess.run(
            [str(engine), "warm-probe", "--warm-path", SERVER_TIME_PATH, "--ntp",
             "--samples", str(samples), "--spacing-ms", "100", "--duration-s", "2", "--conns", "2",
             "--token-cache", str(token), "--report", str(report)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        if done.returncode != 0:
            return None
        return cluster_offset(json.loads(report.read_text())["ntp"]["samples_table"])
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None
    finally:
        report.unlink(missing_ok=True)


def measure_broker_clock(engine: Path, accounts_dir: Path, ids: list, want: int, samples: int):
    """(offset or None, per-account results, reason when None)."""
    with_session = [i for i in ids if (accounts_dir / i / "token-cache").is_file()
                    and (accounts_dir / i / "token-cache").stat().st_size > 0]
    if not with_session:
        return None, {}, "no account has a session (log in first)"
    want = max(1, min(want, len(with_session)))
    step = (len(with_session) - 1) / (want - 1) if want > 1 else 0
    chosen = list(dict.fromkeys(with_session[round(i * step)] for i in range(want)))
    results = {}
    for acct in chosen:
        got = probe_account(engine, accounts_dir / acct / "token-cache", samples)
        if got is not None:
            results[acct] = got
    need = 2 if len(chosen) >= 2 else 1
    if len(results) < need:
        return None, results, "the server-time probe answered for %d of %d accounts" % (len(results), len(chosen))
    raws = [r["raw"] for r in results.values()]
    if max(raws) - min(raws) > MAX_SPREAD_MS:
        return None, results, "the accounts disagree on the broker clock by %.2f ms" % (max(raws) - min(raws))
    raw = st.median(raws)
    if abs(raw) > RAW_LIMIT_MS:
        return None, results, "broker clock offset %+.2f ms is beyond %.0f ms" % (raw, RAW_LIMIT_MS)
    return raw, results, None


def morning_oms_clock(root: Path, max_age_s: float = 30 * 60) -> dict | None:
    """Last ok oms-clock row from today's log, within max_age_s of now."""
    path = root / "logs" / f"oms-clock-{today()}.log"
    if not path.is_file():
        return None
    now = int(time.time() * 1000) if not os.environ.get("FIRE_NOW_MS") else int(os.environ["FIRE_NOW_MS"])
    last = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not obj.get("ok"):
            continue
        raw = obj.get("offset_ms")
        measured = obj.get("measured_at_local_ms")
        if not isinstance(raw, (int, float)) or abs(float(raw)) > RAW_LIMIT_MS:
            continue
        if isinstance(measured, (int, float)) and now - measured > max_age_s * 1000:
            continue
        last = obj
    return last


def measure_oms_clock(root: Path, samples: int, accounts: int, write: bool = True,
                      slots: list | None = None) -> dict:
    """Run scripts/oms-clock.py measure; return the parsed oms-clock.json (or failure dict)."""
    script = root / "scripts" / "oms-clock.py"
    out = root / "logs" / "oms-clock.json"
    cmd = [sys.executable, str(script), "measure",
           "--samples", str(samples), "--accounts", str(accounts), "--out", str(out)]
    if slots:
        cmd += ["--slots", ",".join(slots)]
    if write:
        cmd.append("--write")
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=max(180, samples * accounts // 5 + 60))
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "reason": "oms-clock could not be run: %s" % e, "offset_ms": None}
    if out.is_file():
        try:
            row = json.loads(out.read_text(encoding="utf-8"))
            row["_stdout"] = (done.stdout or "").strip()
            return row
        except (OSError, ValueError) as e:
            return {"ok": False, "reason": "oms-clock.json unreadable: %s" % e, "offset_ms": None}
    return {"ok": False,
            "reason": (done.stderr or done.stdout or "oms-clock wrote nothing").strip()[:200],
            "offset_ms": None}


def write_plan_offset_stamp(root: Path, offset_ms: float, measured_at_ms: int | None) -> Path:
    """Sidecar that fire-tmux merges into each account's fire report."""
    path = root / "logs" / "plan-offset.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "plan_offset_ms": round(float(offset_ms), 4),
        "plan_offset_measured_at": (
            None if measured_at_ms is None
            else dt.datetime.fromtimestamp(measured_at_ms / 1000, TEHRAN).isoformat(timespec="milliseconds")
        ),
        "plan_offset_measured_at_ms": measured_at_ms,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def chrony_note() -> str | None:
    try:
        out = subprocess.run(["chronyc", "-n", "-c", "tracking"], capture_output=True, text=True, timeout=5).stdout
        f = out.strip().split(",")
        if len(f) < 14:
            return "chrony did not answer"
        if f[13] != "Normal":
            return "chrony leap status is " + f[13]
        if abs(float(f[4])) * 1000 >= 1.0:
            return "this server is %.2f ms from NTP time" % (abs(float(f[4])) * 1000)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "chrony could not be asked"
    return None


# ------------------------------------------------------------------ live
def cmd_live(args) -> int:
    root = root_dir()
    gate_ms = tod_ms(args.gate)
    plan_path = Path(args.plan) if args.plan else root / "fire-plan.conf"
    tmux_cmd = os.environ.get("FIRE_TMUX_CMD") or str(root / "scripts" / "fire-tmux.sh")
    write = args.write or args.fire
    record = {"time": dt.datetime.now(TEHRAN).isoformat(timespec="milliseconds"), "plan": str(plan_path),
              "write": write, "fire": args.fire}

    def finish(code: int) -> int:
        try:
            log_dir = root / "logs"
            log_dir.mkdir(exist_ok=True)
            with open(log_dir / f"fire-time-{today()}.log", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as e:
            print("warning: the log line could not be written:", e)
        return code

    def launch() -> int:
        if not args.fire:
            return 0
        print()
        stop = subprocess.run([tmux_cmd, "-f", str(plan_path), "stop"], capture_output=True, text=True)
        print((stop.stdout + stop.stderr).strip())
        if stop.returncode != 0:
            record["launch"] = "not started: engines are still running"
            print("NOT STARTED: engines of an earlier start are still running.")
            return 1
        rc = subprocess.run([tmux_cmd, "-f", str(plan_path), "start"]).returncode
        record["launch"] = "start exit %d" % rc
        if rc == 0 and args.sensor:
            sensor = [os.environ.get("FIRE_SENSOR_CMD") or str(root / "scripts" / "gate-sensor.py"), "record"]
            if args.sensor != "kernel":
                sensor += ["--account", args.sensor]
            try:
                (root / "logs").mkdir(exist_ok=True)
                out = open(root / "logs" / f"sensor-{today()}.out", "a")
                subprocess.Popen(sensor, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
                record["sensor"] = args.sensor
                print("sensor started (%s); its output: logs/sensor-%s.out" % (args.sensor, today()))
            except OSError as e:
                print("warning: the sensor could not be started:", e)
        return rc

    def keep_plan(reason: str) -> int:
        record["result"] = "plan unchanged: " + reason
        print()
        print("PLAN NOT CHANGED:", reason)
        if args.fire:
            print("Firing the plan as it is in", plan_path)
        return finish(launch() if args.fire else 1)

    try:
        plan = read_plan(plan_path)
    except (OSError, ValueError) as e:
        print("ERROR:", e)
        record["result"] = "plan unreadable"
        return finish(2)
    if not plan["accounts"]:
        print("ERROR:", plan_path, "lists no account")
        record["result"] = "plan lists no account"
        return finish(2)
    try:
        spacing = int(plan["settings"]["spacing"])
    except ValueError:
        return keep_plan("spacing in the plan is not a number")
    ids = [a["id"] for a in sorted(plan["accounts"], key=lambda a: a["start"])]
    # oms-clock probes real account folders; collapse multi-symbol slots to unique A{n}.
    probe_slots = list(dict.fromkeys(
        a.get("account") or a["id"] for a in sorted(plan["accounts"], key=lambda a: a["start"])
    ))
    if args.order:
        order = [x.strip() for x in args.order.split(",") if x.strip()]
        if sorted(order) != sorted(ids):
            print("ERROR: --order must name exactly the slots/accounts of the plan:", " ".join(ids))
            record["result"] = "bad --order"
            return finish(2)
        ids = order
    try:
        scouts = parse_scouts(args.scouts, ids)
    except ValueError as e:
        print("ERROR: --scouts:", e)
        record["result"] = "bad --scouts"
        return finish(2)
    if scouts and args.scout_shot == args.key_shot:
        print("ERROR: --scout-shot must not be the key shot")
        record["result"] = "bad --scout-shot"
        return finish(2)
    ladder_ids = [i for i in ids if i not in scouts]

    # how much time is left: measuring takes about 10 s per account
    now = now_tod_ms()
    left_s = (min(a["start"] for a in plan["accounts"]) - now) / 1000.0
    if args.fire:
        if left_s <= 3:
            print("NOT STARTED: the first start time in the plan (%s) has already passed today." % tod_text(
                min(a["start"] for a in plan["accounts"])))
            record["result"] = "start time passed"
            return finish(1)
        if left_s > args.max_ahead_min * 60:
            print("NOT STARTED: the first start is %.0f minutes away. Run this again within %d minutes of it"
                  " (or pass --max-ahead-min)." % (left_s / 60, args.max_ahead_min))
            record["result"] = "too early"
            return finish(1)
        if left_s < 120 + 45 + 12 * args.probe_accounts:
            return keep_plan("only %.0f s to the first start, no time left to measure" % left_s)

    # 1. the boundary, from the reports
    days = load_days(root, gate_ms)
    names = recent_days(days, args.days, args.since, before=None)
    zero, method, est = choose_boundary(days, names, args) if names else (None, None, None)
    if zero is None:
        if args.boundary == "create":
            return keep_plan("no OMS create times for the recent fire days (scripts/oms-history.py pull --since <date>)")
        return keep_plan("no boundary can be read from the reports (needs a rejected and an accepted shot)")
    last_raw = days[names[-1]]["raw"]
    record.update(zero=round(zero, 2), method=method, days=names)
    if method == "create":
        record.update(target_create=args.target_create, slope=args.slope, create_days=est["days"])
        print("boundary (broker clock)  from OMS create times: a shot sent at %+.1f = %s should be stamped %+g ms" % (
            zero, tod_text(gate_ms + zero, 4), args.target_create))
        print("                         %s" % ",  ".join("%s %+.1f (n=%d)" % (n[5:], d["b"], d["n"]) for n, d in est["per_day"]))
        if est["newest"] != names[-1]:
            print("  warning: no OMS create times for %s, the last fire day (scripts/oms-history.py pull --date %s)" % (
                names[-1], names[-1]))
    else:
        record.update(boundary_lo=round(est["lo"], 2), boundary_hi=round(est["hi"], 2), conflicts=est["conflicts"])
        print("boundary (broker clock)  rejected up to %+.1f, accepted from %+.1f  (%d days, %d conflicts);  ladder zero %+.1f = %s" % (
            est["lo"], est["hi"], len(names), est["conflicts"], zero, tod_text(gate_ms + zero, 4)))
    for line in boundary_note_lines(days, names):
        print(line)

    # 2. the broker clock, now (via oms-clock; offset applied once in this plan)
    measured_at_ms = None
    if args.raw is not None:
        raw, results, why = args.raw, {}, None
        print("broker clock offset      %+.2f ms (given with --raw, not measured)" % raw)
        record["raw_source"] = "cli --raw"
    else:
        clock = measure_oms_clock(root, args.samples, args.probe_accounts, write=True, slots=probe_slots)
        results = clock.get("per_account") or {}
        record["probes"] = results
        record["oms_clock"] = {k: clock.get(k) for k in (
            "ok", "offset_ms", "bound_ms", "spread_ms", "rtt_min_ms", "tcp_rtt_ms",
            "back_true_ref_ms", "method", "reason", "measured_at_local_ms")}
        detail = ", ".join(
            "%s %+.2f (rtt_min %.1f)" % (k, v.get("offset_ms", 0), v.get("rtt_min_ms", 0))
            for k, v in results.items())
        if clock.get("ok") and isinstance(clock.get("offset_ms"), (int, float)):
            raw = float(clock["offset_ms"])
            measured_at_ms = clock.get("measured_at_local_ms")
            record["raw_source"] = "oms-clock"
            print("broker clock offset      %+.2f ms now   bound ±%.2f  [%s]   last fire day %s: %+.2f" % (
                raw, float(clock.get("bound_ms") or 0), detail or "—", names[-1], last_raw))
            if clock.get("tcp_rtt_ms") is not None:
                print("  tcp_rtt (kernel floor) %.2f ms   rtt_min sample %.2f ms" % (
                    clock["tcp_rtt_ms"], float(clock.get("rtt_min_ms") or 0)))
            slow = [k for k, v in results.items()
                    if isinstance(v.get("rtt_min_ms"), (int, float)) and v["rtt_min_ms"] > args.rtt_warn]
            if slow:
                print("  warning: round trip above %.0f ms for %s; the path to the broker is slower than usual" % (
                    args.rtt_warn, " ".join(slow)))
            note = chrony_note()
            if note:
                print("  warning:", note, "(scripts/clock-check.sh shows the details)")
        else:
            why = clock.get("reason") or "oms-clock ok=false"
            if detail:
                print("broker clock offset      not usable:", detail, "—", why)
            else:
                print("broker clock offset      not usable:", why)
            morning = morning_oms_clock(root)
            if morning is None or not isinstance(morning.get("offset_ms"), (int, float)):
                record["result"] = "stopped: " + why
                print()
                print("NOT STARTED:", why)
                print("No usable oms-clock offset from this morning within 30 minutes "
                      "(logs/oms-clock-%s.log)." % today())
                print("The previous plan was not fired.")
                return finish(1)
            raw = float(morning["offset_ms"])
            measured_at_ms = morning.get("measured_at_local_ms")
            record["raw_source"] = "morning-oms-clock-log"
            print("broker clock offset      %+.2f ms from this morning's oms-clock log "
                  "(live measurement failed: %s)" % (raw, why))
    if abs(raw - last_raw) > 10:
        print("  warning: the broker clock moved %.1f ms against ours since the last fire day" % abs(raw - last_raw))
    record["raw"] = round(raw, 3)
    record["plan_offset_ms"] = round(raw, 4)
    record["plan_offset_measured_at_ms"] = measured_at_ms

    def lay_ladder(offset: float):
        back = (args.key_shot - 1) * spacing
        keys = ladder(zero, args.first, args.step, len(ladder_ids))
        starts, rows = {}, []
        old = {a["id"]: a["start"] for a in plan["accounts"]}
        for acct, key in zip(ladder_ids, keys):
            key_local = gate_ms + key - offset
            starts[acct] = round(key_local) - back
            rows.append((acct, key, key_local, starts[acct], old[acct]))
        scout_rows = []
        for acct, at in scouts.items():
            at_local = gate_ms + at - offset
            starts[acct] = round(at_local) - (args.scout_shot - 1) * spacing
            scout_rows.append((acct, at, at_local, starts[acct], old[acct]))
        return starts, rows, scout_rows, back

    # 3. the ladder, in our clock
    starts, rows, scout_rows, back = lay_ladder(raw)
    if min(starts.values()) < 0 or max(starts.values()) >= 86400000:
        return keep_plan("a computed start time falls outside the day")
    record["starts"] = {a: tod_text(s) for a, s in starts.items()}
    print()
    print("key shot = shot %d of each account (start + %d ms); ladder first %+g ms after the ladder zero, step %g ms" % (
        args.key_shot, back, args.first, args.step))
    print("%-4s %-16s %-14s %-14s %-14s %s" % ("acct", "key (broker)", "key (ours)", "start", "start now", "change"))
    for acct, key, key_local, start, was in rows:
        print("%-4s %-16s %-14s %-14s %-14s %+d ms" % (
            acct, "%s %+.1f" % (tod_text(gate_ms + key, 4)[6:], key), tod_text(key_local, 4)[6:],
            tod_text(start), tod_text(was), start - was))
    if scout_rows:
        record["scouts"] = scouts
        print()
        print("scouts: shot %d is sent this long before the gate; their next shot is %d ms later (no good rank today)" % (
            args.scout_shot, spacing))
        print("%-4s %-16s %-14s %-14s %-14s %s" % ("acct", "scout (broker)", "scout (ours)", "start", "start now", "next shot"))
        for acct, at, at_local, start, was in scout_rows:
            print("%-4s %-16s %-14s %-14s %-14s %+.0f ms" % (
                acct, "%s %+.1f" % (tod_text(gate_ms + at, 4)[6:], at), tod_text(at_local, 4)[6:],
                tod_text(start), tod_text(was), at + spacing))

    if not write:
        record["result"] = "printed only"
        print()
        print("Nothing was changed. --write puts these start times into", plan_path.name + ", --fire also starts.")
        return finish(0)

    def plan_note(offset: float) -> str:
        text = ("start times written %s; ladder zero %+.1f ms (broker clock, %s, days %s..%s), "
                "plan_offset_ms %+.3f (oms-clock, once; engine --offset-ms 0), "
                "ladder first %+g step %g, key shot %d" % (
                    dt.datetime.now(TEHRAN).strftime("%Y-%m-%d %H:%M:%S"), zero,
                    "OMS create target %+g" % args.target_create if method == "create" else "accepted/rejected",
                    names[0], names[-1], offset, args.first, args.step, args.key_shot))
        if scouts:
            text += "; scouts " + " ".join("%s %+g" % (a, at) for a, at in scouts.items())
        return text

    try:
        backup = write_plan(plan_path, plan, starts, plan_note(raw))
        write_plan_offset_stamp(root, raw, measured_at_ms)
    except OSError as e:
        return keep_plan("the plan file could not be written: %s" % e)
    record["result"] = "written"
    record["backup"] = str(backup)
    print()
    print("written to", plan_path, "  (the file before this:", backup.name + ")")

    # Second measurement at T−180 s when --fire was started more than 5 minutes early.
    first_start = min(starts.values())
    left_after = (first_start - now_tod_ms()) / 1000.0
    if args.fire and left_after > 5 * 60 and args.raw is None:
        wait_s = left_after - 180
        if wait_s > 0:
            print()
            print("waiting %.0f s for a second oms-clock measure at T−180 s …" % wait_s)
            time.sleep(wait_s)
        clock2 = measure_oms_clock(root, args.samples, args.probe_accounts, write=True, slots=probe_slots)
        record["oms_clock_t180"] = {k: clock2.get(k) for k in (
            "ok", "offset_ms", "bound_ms", "spread_ms", "reason", "measured_at_local_ms")}
        if clock2.get("ok") and isinstance(clock2.get("offset_ms"), (int, float)):
            raw2 = float(clock2["offset_ms"])
            delta = abs(raw2 - raw)
            print("T−180 oms-clock offset  %+.3f ms  (earlier %+.3f, Δ %.3f)" % (raw2, raw, delta))
            if delta > 0.5:
                raw = raw2
                measured_at_ms = clock2.get("measured_at_local_ms")
                starts, rows, scout_rows, back = lay_ladder(raw)
                try:
                    plan = read_plan(plan_path)
                    backup = write_plan(plan_path, plan, starts, plan_note(raw) + "; remeasured at T−180")
                    write_plan_offset_stamp(root, raw, measured_at_ms)
                    record["raw"] = round(raw, 3)
                    record["plan_offset_ms"] = round(raw, 4)
                    record["remeasured"] = True
                    print("plan rewritten with the T−180 offset (before engines start)")
                except OSError as e:
                    print("WARNING: could not rewrite plan at T−180:", e)
            else:
                print("offset stable within 0.5 ms; plan left as written")
        else:
            print("T−180 measure not ok (%s); keeping the earlier plan offset" % (
                clock2.get("reason") or "unknown"))

    if now_tod_ms() + 3000 >= min(starts.values()) and not args.fire:
        print("note: these times have already passed today; the broker clock is measured again at the next live run")
    return finish(launch())


    return finish(launch())


# ------------------------------------------------------------------ main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--days", type=int, default=5, help="how many recent fire days to read (default 5)")
        p.add_argument("--since", help="ignore fire days before this date (YYYY-MM-DD)")
        p.add_argument("--gate", default="08:45:00", help="gate time (default 08:45:00)")
        p.add_argument("--first", type=float, default=2.0,
                       help="key shot of the first account, ms after the ladder zero (default +2)")
        p.add_argument("--step", type=float, default=2.0, help="ms between the key shots of two accounts (default 2)")
        p.add_argument("--boundary", choices=("auto", "create", "sends"), default="auto",
                       help="ladder zero from OMS create times, from accepted/rejected send times, "
                            "or create times when there are any (default)")
        p.add_argument("--target-create", type=float, default=75.0,
                       help="the OMS create stamp the ladder zero aims at, ms after the gate (default +75)")
        p.add_argument("--slope", type=float, default=2.5,
                       help="ms the OMS stamp moves per ms of send time near the gate (default 2.5)")

    p = sub.add_parser("learn", help="what the past fires say")
    common(p)
    p.add_argument("--accounts", type=int, default=10, help="ladder length for the walk-forward table (default 10)")
    p.set_defaults(func=cmd_learn)

    p = sub.add_parser("live", help="measure the broker clock now and compute the start times")
    common(p)
    p.add_argument("--write", action="store_true", help="write the start times into the plan file")
    p.add_argument("--fire", action="store_true", help="write, then scripts/fire-tmux.sh stop (old session) and start")
    p.add_argument("--plan", help="plan file (default fire-plan.conf in the repo root)")
    p.add_argument("--order", help="accounts from the earliest key shot to the latest, e.g. A8,A10,A4 "
                                   "(default: the order of the start times now in the plan)")
    p.add_argument("--key-shot", type=int, default=3, help="which shot of each account is aimed at the boundary (default 3)")
    p.add_argument("--probe-accounts", type=int, default=3, help="how many accounts measure the broker clock (default 3)")
    p.add_argument("--samples", type=int, default=200, help="server-time samples per account (default 200)")
    p.add_argument("--raw", type=float, help="use this broker clock offset (ms) instead of measuring")
    p.add_argument("--rtt-warn", type=float, default=12.0, help="warn when the round trip is above this (default 12 ms)")
    p.add_argument("--sensor", metavar="kernel|A<n>",
                   help="with --fire: also start scripts/gate-sensor.py record. 'kernel' only reads the kernel's "
                        "network numbers; an account name also sends read-only GETs with that account's session")
    p.add_argument("--scouts", metavar="A9:-300,A8:-220",
                   help="accounts taken off the ladder; their shot --scout-shot is sent this many ms "
                        "before the gate (broker clock)")
    p.add_argument("--scout-shot", type=int, default=2, help="which shot of a scout is placed (default 2)")
    p.add_argument("--max-ahead-min", type=int, default=15,
                   help="--fire refuses when the first start is further away than this (default 15 min)")
    p.set_defaults(func=cmd_live)

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    if args.step <= 0 or args.days < 1 or args.slope <= 0:
        ap.error("--step, --days and --slope must be positive")
    if args.cmd == "live" and args.scout_shot < 1:
        ap.error("--scout-shot must be at least 1")
    if args.cmd == "live" and args.sensor and not re.fullmatch(r"kernel|A[1-9][0-9]?", args.sensor):
        ap.error("--sensor must be 'kernel' or an account like A9")
    if args.cmd == "live" and (args.key_shot < 1 or args.probe_accounts < 1 or args.samples < MIN_KEPT):
        ap.error("--key-shot and --probe-accounts must be at least 1, --samples at least %d" % MIN_KEPT)
    try:
        tod_ms(args.gate)
    except ValueError as e:
        ap.error(str(e))
    try:
        os.sched_setaffinity(0, {0, 1} & os.sched_getaffinity(0) or os.sched_getaffinity(0))
    except (AttributeError, OSError):
        pass
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
