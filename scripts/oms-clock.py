#!/usr/bin/env python3
"""OMS clock offset: measure, verify, never touch the system clock.

  scripts/oms-clock.py analyze              offline Stage 1 from logs/ + reports/
  scripts/oms-clock.py measure              live read-only server-time (default)
  scripts/oms-clock.py measure --write      also write logs/oms-clock.json
  scripts/oms-clock.py verify [YYYY-MM-DD]  after a fire: back_true vs reference
  scripts/oms-clock.py measure --send-probe-order A8
                                            Stage 3: one rejected order, only with YES,
                                            only outside trading hours. Not run unless asked.

offset = OMS clock − local clock (ms).
  For one request with t0=send local, t1=answer local, s=server stamp:
    s − t1  ≤  offset  ≤  s − t0          (width = that request's round trip)
    estimate: offset ≈ s − (t0+t1)/2      (engine warm-probe / NTP mid-point)

The system clock is never changed. Applying the offset means writing it into
logs/oms-clock.json for fire-time.py to read when it lays the ladder. The fire
engine keeps --offset-ms 0 so the offset is applied once.

Outputs never contain tokens, order ids, national ids, or person names.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import statistics as st
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))
SERVER_TIME_PATH = "/easy/api/account/server-time/{client_ms}"
REJECTED = ("11000", "1003")
ZONE_MS = 1500
STAMP_LIMIT_MS = 5000
KEEP_FRAC = 0.10
MAX_SPREAD_MS = 1.0
MAX_BOUND_MS = 4.0
MIN_ACCOUNTS = 3
SAMPLES_DEFAULT = 200
SPACING_MS = 50
RAW_LIMIT_MS = 50.0
MORNING_MAX_AGE_S = 30 * 60
BACK_TRUE_REF_DEFAULT = 7.2  # median of clean fire days; analyze refreshes this

# Stage 3: Tehran civil times when a probe order is allowed (outside pre-open + session)
PROBE_FORBIDDEN = (dt.time(8, 30), dt.time(12, 35))


def root_dir() -> Path:
    return Path(os.environ.get("FIRE_ROOT") or Path(__file__).resolve().parents[1])


def today() -> str:
    return os.environ.get("FIRE_TODAY") or dt.datetime.now(TEHRAN).strftime("%Y-%m-%d")


def now_ms() -> int:
    fake = os.environ.get("FIRE_NOW_MS")
    if fake:
        return int(fake)
    return int(time.time() * 1000)


def tehran_now() -> dt.datetime:
    fake = os.environ.get("OMS_CLOCK_NOW")  # ISO local Tehran, tests only
    if fake:
        return dt.datetime.fromisoformat(fake).replace(tzinfo=TEHRAN)
    return dt.datetime.now(TEHRAN)


def gate_epoch_ms(date: str, gate_ms: int = 8 * 3600000 + 45 * 60000) -> int:
    day = dt.datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=TEHRAN)
    return int(day.timestamp() * 1000) + gate_ms


def create_epoch_ms(create: str) -> int:
    clock = create.split("+")[0].rstrip("Z")
    if "." in clock:
        main, frac = clock.split(".", 1)
        frac = (frac + "000000")[:6]
        clock = main + "." + frac
    else:
        clock = clock + ".000000"
    t = dt.datetime.strptime(clock, "%Y-%m-%dT%H:%M:%S.%f").replace(tzinfo=TEHRAN)
    return int(t.timestamp() * 1000)


def load_history(root: Path) -> dict:
    found = {}
    for path in sorted((root / "logs").glob("oms-history-*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                found[row["order_id"]] = row
            except (ValueError, KeyError, TypeError):
                continue
    return found


def joined_rejects(root: Path) -> list:
    """11000 (and 1003) shots near the gate with local answer + OMS create + day raw."""
    hist = load_history(root)
    rows, seen = [], set()
    reports = list((root / "reports").glob("fire-*.json"))
    reports += [p for d in (root / "reports").iterdir() if d.is_dir() for p in d.glob("fire-*.json*")]
    for path in sorted(reports):
        m = re.search(r"fire-(\d{4}-\d{2}-\d{2})", path.name)
        if not m:
            continue
        date = m.group(1)
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = rep.get("raw_offset_ms")
        if not isinstance(raw, (int, float)):
            continue
        gate = gate_epoch_ms(date)
        for shot in rep.get("shots") or []:
            oid = shot.get("order_id")
            sent = shot.get("sent_local_ms") or shot.get("sent_ms")
            resp = shot.get("response_local_ms") or shot.get("response_ms")
            if not oid or sent is None or resp is None or abs(sent - gate) > ZONE_MS:
                continue
            order = hist.get(oid)
            if not order or order.get("error") not in REJECTED:
                continue
            create = order.get("create_rel_ms")
            if create is None or abs((gate + create) - sent) > STAMP_LIMIT_MS:
                continue
            key = (date, order.get("acct"), round(sent - gate, 1))
            if key in seen:
                continue
            seen.add(key)
            back_raw = (resp - gate) - create
            rows.append({
                "day": date,
                "slot": order.get("acct"),
                "part": order.get("partition"),
                "raw": float(raw),
                "back_raw": back_raw,
                "back_true": back_raw + float(raw),
                "post_cdt": bool(shot.get("oms_create_datetime") or shot.get("createDateTime")),
            })
    return rows


def iqr(values: list) -> float:
    if len(values) < 4:
        return max(values) - min(values) if values else 0.0
    qs = st.quantiles(values, n=4)
    return qs[2] - qs[0]


def cmd_analyze(args) -> int:
    root = root_dir()
    rows = joined_rejects(root)
    if not rows:
        print("analyze: no joined rejected shots (need logs/oms-history-*.jsonl and reports/)")
        return 1
    print("=== rejected shots: back_raw = answer_local − create; back_true = back_raw + day raw_offset ===")
    print("%-12s %4s %10s %8s %8s %10s" % ("day", "n", "back_raw", "IQR", "offset", "back_true"))
    by_day = {}
    for row in rows:
        by_day.setdefault(row["day"], []).append(row)
    day_true = []
    for day in sorted(by_day):
        group = by_day[day]
        backs = [r["back_raw"] for r in group]
        raw = group[0]["raw"]
        med = st.median(backs)
        bt = med + raw
        day_true.append(bt)
        print("%-12s %4d %10.2f %8.2f %8.2f %10.2f" % (day, len(group), med, iqr(backs), raw, bt))
    print()
    print("back_true days: median %.2f  mean %.2f  min %.2f  max %.2f  spread %.2f  (n=%d)" % (
        st.median(day_true), st.mean(day_true), min(day_true), max(day_true),
        max(day_true) - min(day_true), len(day_true)))
    clean = [v for v in day_true if 5.0 <= v <= 10.0]
    ref = st.median(clean) if len(clean) >= 3 else st.median(day_true)
    print("reference back_true_ref (median of days in 5..10 ms): %.2f  (n_clean=%d)" % (ref, len(clean)))
    print("interpretation: if back_true is stable near ~7 ms, server-time and OMS share a clock.")

    print()
    print("=== by OMS partition (pod) ===")
    by_p = {}
    for row in rows:
        by_p.setdefault(row["part"], []).append(row["back_true"])
    for part in sorted(x for x in by_p if x is not None):
        vals = by_p[part]
        print("  partition %s: n=%3d  median=%6.2f  mean=%6.2f  min=%6.2f  max=%6.2f" % (
            part, len(vals), st.median(vals), st.mean(vals), min(vals), max(vals)))
    meds = [st.median(v) for v in by_p.values() if v]
    if len(meds) >= 2:
        print("  spread of partition medians: %.2f ms" % (max(meds) - min(meds)))

    print()
    print("=== POST reply createDateTime on fire report shot rows ===")
    n_rej = sum(1 for r in rows)
    n_post = sum(1 for r in rows if r["post_cdt"])
    print("  rejected joined shots with createDateTime on the POST shot row: %d / %d" % (n_post, n_rej))
    print("  (accepted sits get createDateTime from GET /core/api/order, not from the reject POST)")

    print()
    print("=== off-hours rejects (8702) in order history ===")
    hist = load_history(root)
    off = [h for h in hist.values() if h.get("error") == "8702"]
    print("  8702 rows with createDateTime in history: %d" % len(off))
    by_d = {}
    for h in off:
        by_d.setdefault(h["create"][:10], []).append(h)
    for day in sorted(by_d)[-6:]:
        hours = sorted({h["create"][11:16] for h in by_d[day]})
        print("  %s  n=%d  sample_times %s" % (day, len(by_d[day]), hours[:6]))
    # join 8702 with reports
    n8702 = 0
    backs8702 = []
    for path in reports_iter(root):
        m = re.search(r"fire-(\d{4}-\d{2}-\d{2})", path.name)
        if not m:
            continue
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = rep.get("raw_offset_ms")
        for shot in rep.get("shots") or []:
            order = hist.get(shot.get("order_id") or "")
            if not order or order.get("error") != "8702":
                continue
            sent = shot.get("sent_local_ms") or shot.get("sent_ms")
            resp = shot.get("response_local_ms") or shot.get("response_ms")
            if sent is None or resp is None:
                continue
            try:
                cabs = create_epoch_ms(order["create"])
            except ValueError:
                continue
            n8702 += 1
            br = resp - cabs
            bt = br + (float(raw) if isinstance(raw, (int, float)) else 0.0)
            backs8702.append(bt)
    print("  8702 joinable with local answer times: %d" % n8702)
    if backs8702:
        print("  their back_true median: %.2f ms" % st.median(backs8702))
    print()
    print("Stage 3 readiness: history has createDateTime for 8702 rejects; the POST body in")
    print("reports never carried createDateTime on reject shots. A live probe would need the")
    print("history report after the reject (not the POST alone).")
    print()
    print("BACK_TRUE_REF=%.3f" % ref)
    return 0


def reports_iter(root: Path):
    base = root / "reports"
    if not base.is_dir():
        return
    yield from base.glob("fire-*.json")
    for sub in base.iterdir():
        if sub.is_dir():
            yield from sub.glob("fire-*.json*")


def cluster_lowest_rtt(samples: list, keep_frac: float = KEEP_FRAC) -> dict | None:
    """samples: {rtt_ms, offset_ms}. Keep the lowest-RTT fraction; median offset."""
    rows = [s for s in samples if isinstance(s.get("rtt_ms"), (int, float))
            and isinstance(s.get("offset_ms"), (int, float))]
    if len(rows) < 5:
        return None
    rows = sorted(rows, key=lambda s: s["rtt_ms"])
    keep_n = max(5, int(math.ceil(len(rows) * keep_frac)))
    kept = rows[:keep_n]
    rtt_min = kept[0]["rtt_ms"]
    offsets = [s["offset_ms"] for s in kept]
    return {
        "offset": st.median(offsets),
        "bound": rtt_min / 2.0,
        "rtt_min": rtt_min,
        "kept": len(kept),
        "n": len(rows),
        "lo": min(offsets),
        "hi": max(offsets),
    }


def tcp_rtt_ms_to_broker() -> float | None:
    """Best-effort kernel TCP RTT to the broker (ms), via `ss`. None if unavailable."""
    try:
        out = subprocess.run(
            ["ss", "-tinHO", "dport", "=", ":443"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    # look for rtt:X/Y in ms (ss prints microseconds sometimes as float ms)
    rtts = []
    for m in re.finditer(r"rtt:([0-9.]+)/", out):
        try:
            rtts.append(float(m.group(1)))
        except ValueError:
            continue
    return min(rtts) if rtts else None


def probe_account(engine: Path, token: Path, samples: int, spacing_ms: int) -> dict | None:
    duration_s = max(2, int(math.ceil(samples * spacing_ms / 1000)) + 1)
    with tempfile.NamedTemporaryFile(prefix="oms-clock.", suffix=".json", delete=False) as tmp:
        report = Path(tmp.name)
    try:
        done = subprocess.run(
            [str(engine), "warm-probe", "--warm-path", SERVER_TIME_PATH, "--ntp",
             "--samples", str(samples), "--spacing-ms", str(spacing_ms),
             "--duration-s", str(duration_s), "--conns", "2",
             "--token-cache", str(token), "--report", str(report)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=max(90, duration_s + 30),
        )
        if done.returncode != 0 or not report.exists():
            return None
        table = json.loads(report.read_text())["ntp"]["samples_table"]
        got = cluster_lowest_rtt(table)
        if got is None:
            return None
        return got
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None
    finally:
        report.unlink(missing_ok=True)


def load_back_true_ref(root: Path) -> float:
    env = os.environ.get("OMS_CLOCK_BACK_TRUE_REF")
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    # derive from joined history when available
    rows = joined_rejects(root)
    if not rows:
        return BACK_TRUE_REF_DEFAULT
    by_day = {}
    for r in rows:
        by_day.setdefault(r["day"], []).append(r["back_true"])
    day_meds = [st.median(v) for v in by_day.values()]
    clean = [v for v in day_meds if 5.0 <= v <= 10.0]
    return st.median(clean) if clean else st.median(day_meds)


def session_usable(token_path: Path, margin_s: float = 60.0) -> bool:
    """True when token-cache exists and expires_at (ms) is still ahead by margin_s."""
    if not token_path.is_file() or token_path.stat().st_size <= 0:
        return False
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    exp = data.get("expires_at")
    if isinstance(exp, str):
        try:
            exp = float(exp)
        except ValueError:
            return False
    if not isinstance(exp, (int, float)):
        # no expiry field: treat as usable if the file is non-empty (legacy)
        return True
    return float(exp) > now_ms() + margin_s * 1000.0


def account_slots(accounts_dir: Path, only: list | None = None) -> list:
    """Slots with a non-expired session. `only` restricts to those ids (e.g. plan accounts)."""
    ids = []
    for p in accounts_dir.iterdir():
        if not re.fullmatch(r"A[1-9][0-9]?", p.name):
            continue
        if only is not None and p.name not in only:
            continue
        if session_usable(p / "token-cache"):
            ids.append(p.name)
    return sorted(ids, key=lambda n: int(n[1:]))


def choose_slots(ids: list, want: int) -> list:
    """Spread `want` picks across ids; keep order stable."""
    if not ids:
        return []
    want = max(1, min(want, len(ids)))
    if want == 1:
        return [ids[0]]
    step = (len(ids) - 1) / (want - 1)
    return list(dict.fromkeys(ids[round(i * step)] for i in range(want)))


def expand_candidates(ids: list, first_picks: list, need: int) -> list:
    """After first_picks, append the remaining ids so a failed probe can fall through."""
    rest = [i for i in ids if i not in first_picks]
    # enough extras to still reach `need` answers if some fail
    return first_picks + rest


def append_day_log(root: Path, row: dict) -> None:
    path = root / "logs" / f"oms-clock-{today()}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_clock_file(root: Path, row: dict) -> Path:
    path = root / "logs" / "oms-clock.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def read_clock_file(root: Path) -> dict | None:
    path = root / "logs" / "oms-clock.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def last_ok_morning(root: Path, max_age_s: float = MORNING_MAX_AGE_S) -> dict | None:
    """Last ok measurement from today's oms-clock log within max_age_s."""
    path = root / "logs" / f"oms-clock-{today()}.log"
    if not path.is_file():
        return None
    now = now_ms()
    last = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not row.get("ok"):
            continue
        measured = row.get("measured_at_local_ms")
        if not isinstance(measured, (int, float)):
            continue
        if now - measured > max_age_s * 1000:
            continue
        last = row
    return last


def cmd_measure(args) -> int:
    root = root_dir()
    if args.send_probe_order:
        return cmd_probe_order(args)

    # refuse extra broker traffic in the fire minute window unless forced
    now = tehran_now().time()
    if dt.time(8, 41) <= now <= dt.time(8, 46) and not args.force_in_fire_window:
        print("measure: refused between 08:41 and 08:46 Tehran (no extra broker traffic). "
              "Pass --force-in-fire-window only if you mean it.")
        return 2

    engine = Path(os.environ.get("FIRE_BIN") or args.engine or root / "target/release/sarkhati-fire-engine-11")
    if not engine.is_absolute():
        engine = root / engine
    accounts_dir = Path(os.environ.get("FIRE_ACCTS") or args.accounts_dir or "/root/accts")
    only = None
    if getattr(args, "slots", None):
        only = [x.strip() for x in args.slots.split(",") if x.strip()]
    slots = account_slots(accounts_dir, only=only)
    if not slots:
        print("measure: no account has a usable (non-expired) session"
              + (" among %s" % ",".join(only) if only else ""))
        row = {
            "measured_at_local_ms": now_ms(),
            "offset_ms": None, "bound_ms": None, "n": 0, "ok": False,
            "reason": "no usable session", "method": "server-time",
            "per_account": {}, "back_true_ref_ms": round(load_back_true_ref(root), 3),
        }
        append_day_log(root, {**row, "event": "measure"})
        if args.write or args.out:
            out = Path(args.out) if args.out else root / "logs" / "oms-clock.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 1
    first = choose_slots(slots, args.accounts)
    # If a pick fails (expired race / broker blip), fall through the rest of the
    # usable pool instead of stopping at the three spread picks (today: A10 dead
    # → only A1+A5 answered → fire-time refused to start).
    candidates = expand_candidates(slots, first, MIN_ACCOUNTS)
    ref = load_back_true_ref(root)
    per = {}
    reason = None
    failed = []
    for slot in candidates:
        if len(per) >= max(args.accounts, MIN_ACCOUNTS):
            break
        if per:
            time.sleep(args.spacing_ms / 1000.0)
        got = probe_account(engine, accounts_dir / slot / "token-cache", args.samples, args.spacing_ms)
        if got is None:
            failed.append(slot)
            continue
        per[slot] = {
            "offset_ms": round(got["offset"], 4),
            "bound_ms": round(got["bound"], 4),
            "rtt_min_ms": round(got["rtt_min"], 4),
            "kept": got["kept"],
            "n": got["n"],
        }
    tcp = tcp_rtt_ms_to_broker()
    measured_at = now_ms()
    ok = True
    if len(per) < MIN_ACCOUNTS:
        ok, reason = False, "fewer than %d accounts answered" % MIN_ACCOUNTS
    else:
        offs = [v["offset_ms"] for v in per.values()]
        spread = max(offs) - min(offs)
        offset = st.median(offs)
        bound = max(v["bound_ms"] for v in per.values())  # conservative
        rtt_min = min(v["rtt_min_ms"] for v in per.values())
        if spread > MAX_SPREAD_MS:
            ok, reason = False, "account spread %.3f ms > %.1f ms" % (spread, MAX_SPREAD_MS)
        elif bound > MAX_BOUND_MS:
            ok, reason = False, "bound %.3f ms > %.1f ms" % (bound, MAX_BOUND_MS)
        elif abs(offset) > RAW_LIMIT_MS:
            ok, reason = False, "offset %.3f ms beyond ±%.0f ms" % (offset, RAW_LIMIT_MS)
        else:
            spread = spread
    if not ok:
        offset = None
        bound = None
        rtt_min = None
        spread = None
        if per:
            offs = [v["offset_ms"] for v in per.values()]
            spread = max(offs) - min(offs) if offs else None
            rtt_min = min(v["rtt_min_ms"] for v in per.values())
            bound = max(v["bound_ms"] for v in per.values())
            offset = st.median(offs)

    row = {
        "measured_at_local_ms": measured_at,
        "measured_at": dt.datetime.fromtimestamp(measured_at / 1000, TEHRAN).isoformat(timespec="milliseconds"),
        "offset_ms": None if offset is None else round(float(offset), 4),
        "bound_ms": None if bound is None else round(float(bound), 4),
        "n": sum(v["n"] for v in per.values()),
        "rtt_min_ms": None if rtt_min is None else round(float(rtt_min), 4),
        "tcp_rtt_ms": None if tcp is None else round(tcp, 4),
        "per_account": per,
        "spread_ms": None if spread is None else round(float(spread), 4),
        "back_true_ref_ms": round(ref, 3),
        "method": "server-time",
        "ok": ok,
        "reason": reason,
        "candidates": candidates,
        "failed_slots": failed,
    }
    append_day_log(root, {**row, "event": "measure"})
    if args.write or args.out:
        out = Path(args.out) if args.out else root / "logs" / "oms-clock.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, out)
        print("wrote", out)
    print("ok=%s offset=%s bound=%s spread=%s rtt_min=%s tcp_rtt=%s accounts=%d reason=%s" % (
        row["ok"], row["offset_ms"], row["bound_ms"], row["spread_ms"],
        row["rtt_min_ms"], row["tcp_rtt_ms"], len(per), row["reason"]))
    return 0 if ok else 1


def inside_probe_forbidden(now: dt.datetime) -> bool:
    t = now.timetz().replace(tzinfo=None) if now.tzinfo else now.time()
    lo, hi = PROBE_FORBIDDEN
    return lo <= t <= hi


def cmd_probe_order(args) -> int:
    """Stage 3 — never sends unless YES, and never during trading hours."""
    root = root_dir()
    slot = args.send_probe_order
    if not re.fullmatch(r"A[1-9][0-9]?", slot or ""):
        print("probe: need --send-probe-order A<n>")
        return 2
    if inside_probe_forbidden(tehran_now()) and not args.force_hours:
        print("probe: refused inside 08:30–12:35 Tehran. Off-hours only.")
        return 2
    # POST replies in our reports never carried createDateTime for rejects.
    print("probe: Stage 1 showed reject POST bodies in reports have no createDateTime;")
    print("       createDateTime exists in the order-history report after the fact.")
    print("probe: this run will NOT send. Re-run only when explicitly instructed, with")
    print("       a future path that reads history after one reject (not implemented as send).")
    print("probe: dry description of what would be sent (no credentials):")
    print("  POST /core/api/v2/order   slot=%s   qty=minimum   outside hours → expect 8702" % slot)
    if not args.yes:
        print("probe: type YES to acknowledge the dry-run (nothing is sent either way today).")
        line = sys.stdin.readline().strip() if not args.yes else "YES"
        if line != "YES":
            print("probe: aborted (no YES).")
            return 2
    print("probe: acknowledged; no order was sent.")
    append_day_log(root, {
        "event": "probe-refused-or-dry",
        "measured_at_local_ms": now_ms(),
        "ok": False,
        "reason": "POST createDateTime not available; send not implemented",
        "slot": slot,
    })
    return 1


def cmd_verify(args) -> int:
    root = root_dir()
    date = args.date or today()
    rows = [r for r in joined_rejects(root) if r["day"] == date]
    clock = read_clock_file(root)
    ref = (clock or {}).get("back_true_ref_ms") or load_back_true_ref(root)
    plan_offset = (clock or {}).get("offset_ms")
    print("verify %s" % date)
    if not rows:
        print("  no rejected shots joined for this day")
        return 1
    backs = [r["back_true"] for r in rows]
    med = st.median(backs)
    delta = med - float(ref)
    print("  back_true median %.2f ms (n=%d)  ref %.2f ms  delta %+.2f ms" % (med, len(backs), ref, delta))
    if abs(delta) > 1.5:
        print("  WARNING: morning offset likely wrong by about %+.1f ms (sign: positive => OMS ahead of plan)" % delta)
    else:
        print("  morning offset looks consistent (|delta| ≤ 1.5 ms)")
    # engine raw vs plan
    raws = []
    for path in reports_iter(root):
        if date not in path.name:
            continue
        try:
            rep = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(rep.get("raw_offset_ms"), (int, float)):
            raws.append(float(rep["raw_offset_ms"]))
        plan_ms = rep.get("plan_offset_ms")
        if plan_ms is not None and plan_offset is None:
            plan_offset = plan_ms
    if raws and plan_offset is not None:
        eng = st.median(raws)
        print("  engine raw_offset median %.3f ms  plan_offset %.3f ms  diff %+.3f ms" % (
            eng, float(plan_offset), eng - float(plan_offset)))
    elif raws:
        print("  engine raw_offset median %.3f ms  (no plan_offset on file)" % st.median(raws))
    return 0 if abs(delta) <= 1.5 else 1


def apply_offset_once(gate_ms: int, key_broker: float, offset_ms: float, key_shot: int, spacing: int) -> dict:
    """Pure function used by tests: plan applies offset; engine forced 0 does not again."""
    key_local = gate_ms + key_broker - offset_ms
    start = round(key_local) - (key_shot - 1) * spacing
    # engine with --offset-ms 0 schedules on wall clock = start
    engine_scheduled = start
    # if someone wrongly also subtracted offset in the engine:
    double = round(key_local - offset_ms) - (key_shot - 1) * spacing
    return {
        "start": start,
        "engine_scheduled": engine_scheduled,
        "wrong_double": double,
        "once_ok": engine_scheduled == start,
        "double_differs": double != start,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("analyze", help="Stage 1 offline")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("measure", help="Stage 2 live read-only (or Stage 3 with --send-probe-order)")
    p.add_argument("--write", action="store_true", help="write logs/oms-clock.json")
    p.add_argument("--out", help="override output path")
    p.add_argument("--samples", type=int, default=SAMPLES_DEFAULT)
    p.add_argument("--spacing-ms", type=int, default=SPACING_MS)
    p.add_argument("--accounts", type=int, default=MIN_ACCOUNTS,
                   help="how many usable sessions to probe (default 3)")
    p.add_argument("--slots", help="comma list of slots to prefer, e.g. A8,A2,A1 (skips expired)")
    p.add_argument("--engine", help="path to sarkhati-fire-engine")
    p.add_argument("--accounts-dir", default="/root/accts")
    p.add_argument("--force-in-fire-window", action="store_true")
    p.add_argument("--send-probe-order", metavar="A<n>",
                   help="Stage 3: require YES; refused in trading hours; does not send unless implemented")
    p.add_argument("--yes", action="store_true", help="non-interactive YES (tests only)")
    p.add_argument("--force-hours", action="store_true", help="tests only: skip hour gate")
    p.set_defaults(func=cmd_measure)

    p = sub.add_parser("verify", help="Stage 5 after a fire")
    p.add_argument("date", nargs="?")
    p.set_defaults(func=cmd_verify)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
