#!/usr/bin/env python3
"""OMS create time of every order, the rejected ones included.

  scripts/oms-history.py pull                    today, every account in /root/accts
  scripts/oms-history.py pull --since 2026-10-21 every day from then on
  scripts/oms-history.py report [YYYY-MM-DD]     the shots of that day with their create times
  scripts/oms-history.py gate                    all saved days: where the gate was in create time
  scripts/oms-history.py model                   does the probes' answer time tell where to send the key shot?

The broker's order list only shows orders that are still on the board. Its
"orders history" report lists every order, and a rejected one (11000) has its
`createDateTime` there too. `pull` reads that report (the same read-only query
the web app sends when you open the history page; it places nothing) and keeps
one line per order in logs/oms-history-<date>.jsonl:

  {"acct","order_id","create","create_rel_ms","state","error","isin",
   "partition","consumer_index","side","qty","price"}

Customer number and IP address are not kept.

`report` joins those lines with the shots in reports/: for every shot, when it
was sent, when the OMS created it, when the answer came back, the result, and
the instrument (ISIN and symbol). A single-symbol day keeps one gate line.
When the day has more than one ISIN, the gate is printed per ISIN and the
shot table is grouped by account and ISIN. Two sits of one account on
different ISINs are both matched (by order id, and by leg when the report
has legs). `gate` shows, per day and ISIN, the latest create time that was
still rejected and the earliest one that was accepted.

`model` puts every shot it can find (reports/ of this server and, when the file
is there, the shots of all servers in dashboard.db) next to its create time and
asks, day by day: the probes sent 560..380 ms before the gate were answered in
d ms (median over the accounts) - where was that day's boundary (the send time
that the OMS stamped --target-create)? It prints the straight line through those
days and how far it was off on each day when that day is left out of the fit,
next to simply taking the day before.

Times are Tehran time; "rel" is milliseconds after the gate (08:45:00.000).
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import importlib.util
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("fire_time", HERE / "fire-time.py")
ft = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ft)

PAGE_SIZE = 200          # the broker returns at most this many rows per page
MAX_PAGES = 40
PAGE_GAP_S = 0.7
NEWEST_FIRST = 1
ZONE_MS = 1500
STAMP_LIMIT_MS = 5000   # a create stamp further than this from the send is not the OMS's
REJECTED = ("11000", "1003")   # both say: the group does not allow this now
FILE_NAME = "oms-history-%s.jsonl"


def engine_path(root: Path) -> Path:
    return Path(os.environ.get("FIRE_BIN_HISTORY") or root / "target/release/sarkhati-fire-engine-sensor")


def accounts_dir() -> Path:
    return Path(os.environ.get("FIRE_ACCTS", "/root/accts"))


def account_ids(base: Path) -> list:
    ids = [p.name for p in base.iterdir() if re.fullmatch(r"A[1-9][0-9]?", p.name) and (p / "token-cache").exists()]
    return sorted(ids, key=lambda name: int(name[1:]))


def create_rel_ms(create: str, gate_ms: int) -> float:
    """`2026-11-11T08:45:00.0500378[+03:30]` -> ms after the gate on that day."""
    clock = create[11:].split("+")[0].rstrip("Z")
    hours, minutes, seconds = clock.split(":")
    us = round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1_000_000)
    return (us - gate_ms * 1000) / 1000.0


def error_code(error) -> str:
    """`11000: text` -> `11000`; no error -> empty."""
    if not error:
        return ""
    match = re.match(r"\s*(\d+)", str(error))
    return match.group(1) if match else str(error)[:24]


def reduce_record(record: dict, acct: str, gate_ms: int) -> dict | None:
    order = record.get("orderReport") or {}
    create, order_id = order.get("createDateTime"), order.get("orderId")
    if not create or not order_id:
        return None
    return {
        "acct": acct,
        "order_id": order_id,
        "create": create,
        "create_rel_ms": round(create_rel_ms(create, gate_ms), 4),
        "state": order.get("orderState"),
        "error": error_code(order.get("error")),
        "isin": order.get("symbolIsin"),
        "partition": order.get("partition"),
        "consumer_index": order.get("consumerIndex"),
        "side": order.get("side"),
        "qty": order.get("quantity"),
        "price": order.get("price"),
    }


def fetch_page(engine: Path, token: Path, page: int) -> list:
    """One page of the report, newest first. The raw answer is not kept."""
    with tempfile.TemporaryDirectory(prefix="oms-history-") as tmp:
        out = Path(tmp) / "page.json"
        done = subprocess.run(
            [str(engine), "order-history", "--token-cache", str(token), "--sort-dir", str(NEWEST_FIRST),
             "--page-size", str(PAGE_SIZE), "--page", str(page), "--out", str(out)],
            capture_output=True, text=True, timeout=60,
        )
        if done.returncode != 0 or not out.exists():
            raise RuntimeError((done.stderr or done.stdout).strip().splitlines()[-1:] or ["no answer"])
        if "status=200" not in done.stdout:
            raise RuntimeError(done.stdout.strip())
        return json.loads(out.read_text()).get("records") or []


def pull_account(engine: Path, token: Path, acct: str, since: str, gate_ms: int, gap_s: float = PAGE_GAP_S) -> list:
    rows = []
    for page in range(1, MAX_PAGES + 1):
        records = fetch_page(engine, token, page)
        kept = [reduce_record(r, acct, gate_ms) for r in records]
        rows += [r for r in kept if r and r["create"][:10] >= since]
        oldest = min((r["create"][:10] for r in kept if r), default="")
        if len(records) < PAGE_SIZE or (oldest and oldest < since):
            break
        time.sleep(gap_s)
    return rows


def history_path(root: Path, date: str) -> Path:
    return root / "logs" / (FILE_NAME % date)


def read_history(root: Path, date: str) -> dict:
    path = history_path(root, date)
    rows = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                rows[row["order_id"]] = row
    return rows


def save_rows(root: Path, rows: list) -> dict:
    """Merge into the per-day files; returns {date: rows in the file}."""
    by_day = {}
    for row in rows:
        by_day.setdefault(row["create"][:10], []).append(row)
    counts = {}
    for date, fresh in by_day.items():
        merged = read_history(root, date)
        for row in fresh:
            merged[row["order_id"]] = row
        path = history_path(root, date)
        path.parent.mkdir(parents=True, exist_ok=True)
        ordered = sorted(merged.values(), key=lambda r: (r["create"], r["order_id"]))
        tmp = path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ordered))
        tmp.replace(path)
        counts[date] = len(ordered)
    return counts


def cmd_pull(args) -> int:
    root, base = ft.root_dir(), accounts_dir()
    engine = engine_path(root)
    since = args.since or args.date or ft.today()
    ids = args.accounts.split(",") if args.accounts else account_ids(base)
    gate_ms = ft.tod_ms(args.gate)
    rows, failed = [], []
    for acct in ids:
        try:
            got = pull_account(engine, base / acct / "token-cache", acct, since, gate_ms)
        except Exception as error:  # one account must not stop the others
            failed.append(acct)
            print(f"{acct}: not read ({error})")
            continue
        near = sum(1 for r in got if abs(r["create_rel_ms"]) <= ZONE_MS)
        print(f"{acct}: {len(got)} orders since {since}, {near} within {ZONE_MS} ms of the gate")
        rows += got
    counts = save_rows(root, rows)
    for date in sorted(counts):
        print(f"  {history_path(root, date).relative_to(root)}  {counts[date]} orders")
    if failed:
        print("not read: " + ", ".join(failed) + "  (session expired? log in and run again)")
    return 1 if failed and not rows else 0


def _leg_num(value):
    """Integer leg, or None when this shot is from a single-symbol report."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _shot_instrument(shot: dict, report: dict) -> tuple:
    """(leg, isin, symbol). leg is None when the report has no leg on the shot."""
    leg = _leg_num(shot.get("leg"))
    isin = shot.get("isin") if isinstance(shot.get("isin"), str) and shot.get("isin").strip() else None
    symbol = shot.get("symbol") if isinstance(shot.get("symbol"), str) and shot.get("symbol").strip() else None
    if leg is not None:
        for rec in report.get("legs") or []:
            if isinstance(rec, dict) and _leg_num(rec.get("leg")) == leg:
                if not isin and isinstance(rec.get("isin"), str) and rec.get("isin").strip():
                    isin = rec["isin"].strip()
                if not symbol and isinstance(rec.get("symbol"), str) and rec.get("symbol").strip():
                    symbol = rec["symbol"].strip()
                break
    size = report.get("size") if isinstance(report.get("size"), dict) else {}
    if not isin and isinstance(size.get("isin"), str) and size.get("isin").strip():
        isin = size["isin"].strip()
    if not symbol and isinstance(size.get("symbol"), str) and size.get("symbol").strip():
        symbol = size["symbol"].strip()
    return leg, isin, symbol


def day_shots(root: Path, date: str, gate_ms: int) -> list:
    """Every shot of that day in reports/, with our send and answer times.

    Single-symbol shots are still deduped by order id. A second leg (or a
    different ISIN on the same order id) is kept, so two sits are both matched.
    """
    gate = ft.gate_epoch_ms(date, gate_ms)
    shots, seen = [], set()
    names = glob.glob(str(root / "reports" / f"fire-{date}.json")) + glob.glob(str(root / "reports" / "A*" / f"fire-{date}.json*"))
    for name in sorted(names):
        try:
            report = json.loads(Path(name).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(report, dict):
            continue
        for shot in report.get("shots") or []:
            if not isinstance(shot, dict):
                continue
            sent = shot.get("sent_local_ms") or shot.get("sent_ms")
            answered = shot.get("response_local_ms") or shot.get("response_ms")
            order_id = shot.get("order_id")
            leg, isin, symbol = _shot_instrument(shot, report)
            # No leg and no ISIN: the historical order-id dedupe, including .prev files.
            seen_key = order_id if leg is None and not isin else (order_id, leg, isin)
            if sent is None or not order_id or seen_key in seen:
                continue
            seen.add(seen_key)
            row = {
                "order_id": order_id, "index": shot.get("index"), "class": shot.get("class"),
                "sent_rel": sent - gate, "resp_rel": None if answered is None else answered - gate,
                "raw": report.get("raw_offset_ms"), "leg": leg,
            }
            if isin:
                row["isin"] = isin
            if symbol:
                row["symbol"] = symbol
            shots.append(row)
    return shots


def joined(root: Path, date: str, gate_ms: int) -> list:
    history = read_history(root, date)
    rows = []
    for shot in day_shots(root, date, gate_ms):
        order = history.get(shot["order_id"])
        if not order:
            continue
        shot_isin = shot.get("isin")
        order_isin = order.get("isin")
        if shot_isin and order_isin and shot_isin != order_isin:
            continue
        merged = {**order, **shot}
        if not merged.get("isin"):
            merged["isin"] = order_isin
        if not merged.get("symbol"):
            merged["symbol"] = shot.get("symbol")
        rows.append(merged)
    return sorted(rows, key=lambda r: (r["sent_rel"], r.get("leg") if isinstance(r.get("leg"), int) else -1))


def gate_bracket(orders) -> tuple:
    """(latest create still rejected, earliest create accepted) among buy orders near the gate."""
    near = [o for o in orders if o.get("side") == 0 and abs(o["create_rel_ms"]) <= ZONE_MS]
    rejected = [o["create_rel_ms"] for o in near if o["error"] in REJECTED]
    accepted = [o["create_rel_ms"] for o in near if not o["error"]]
    return (max(rejected) if rejected else None, min(accepted) if accepted else None, len(near))


def result_word(error: str) -> str:
    return "accepted" if not error else ("rejected " + error if error in REJECTED else "error " + error)


_REPORT_HEAD = "acct shot   sent    create   answer |  wait   back  result          part  isin            symbol"


def _report_line(r) -> tuple:
    """(line, create was hidden). create is hidden when the stamp is not the OMS create time."""
    create = r["create_rel_ms"]
    hidden = False
    if abs(create - r["sent_rel"]) > STAMP_LIMIT_MS:
        # e.g. 13021: the order never reached the OMS; the stamp is when the report row was written
        create, hidden = None, True
    back = None if None in (create, r["resp_rel"]) else r["resp_rel"] - create
    wait = None if create is None else create - r["sent_rel"]
    line = "%-4s %3s %7.0f %8s %8s | %5s %6s  %-15s p%-4s %-14s %s" % (
        r["acct"], r["index"], r["sent_rel"], ft.fmt(create, "%.1f"), ft.fmt(r["resp_rel"], "%.0f"),
        ft.fmt(wait, "%.0f"), ft.fmt(back, "%.1f"), result_word(r["error"]), r["partition"],
        r.get("isin") or "-", r.get("symbol") or "-")
    return line, hidden


def _report_groups(rows: list) -> list:
    """Rows in send order, grouped by (account, ISIN) when there is more than one pair."""
    groups = []
    index = {}
    for row in rows:
        key = (row.get("acct"), row.get("isin") or "")
        if key not in index:
            index[key] = len(groups)
            groups.append((key, []))
        groups[index[key]][1].append(row)
    return groups


def cmd_report(args) -> int:
    root = ft.root_dir()
    date = args.date or ft.today()
    gate_ms = ft.tod_ms(args.gate)
    history = read_history(root, date)
    if not history:
        print(f"no logs/{FILE_NAME % date}; run: scripts/oms-history.py pull --date {date}")
        return 1
    rows = [r for r in joined(root, date, gate_ms) if abs(r["sent_rel"]) <= ZONE_MS]
    last_rejected, first_accepted, near = gate_bracket(history.values())
    near_buys = [o for o in history.values()
                 if o.get("side") == 0 and abs(o.get("create_rel_ms", 1e9)) <= ZONE_MS]
    isins = sorted({(o.get("isin") or "") for o in near_buys})
    print(f"{date}: {near} buy orders created within {ZONE_MS} ms of the gate (all servers), {len(rows)} sent from this server")
    if len(isins) <= 1:
        print(f"gate in OMS create time: latest rejected {ft.fmt(last_rejected)} ms, earliest accepted {ft.fmt(first_accepted)} ms")
    else:
        print("gate in OMS create time, per ISIN:")
        for isin in isins:
            subset = [o for o in history.values() if (o.get("isin") or "") == isin]
            last_r, first_a, n_near = gate_bracket(subset)
            print("  %s  %d buy orders  latest rejected %s ms, earliest accepted %s ms" % (
                isin or "-", n_near, ft.fmt(last_r), ft.fmt(first_a)))
    if rows:
        groups = _report_groups(rows)
        late = 0
        for (acct, isin), group in groups:
            print()
            if len(groups) > 1:
                symbol = next((r.get("symbol") for r in group if r.get("symbol")), None)
                print("%s  %s  %s" % (acct, isin or "-", symbol or "-"))
            print(_REPORT_HEAD)
            for r in group:
                line, hidden = _report_line(r)
                if hidden:
                    late += 1
                print(line)
        if late:
            print(f"({late} shot(s) without an OMS create time: their stamp is minutes later, the order never reached the OMS)")
        print()
        print("sent, answer: our clock.  create: the OMS's stamp.  wait = create - sent.  back = answer - create.")
        backs = [r["resp_rel"] - r["create_rel_ms"] for r in rows if r["error"] in REJECTED and r["resp_rel"] is not None]
        if len(backs) >= 3:
            mid = statistics.median(backs)
            close = sum(1 for b in backs if abs(b - mid) <= 3)
            print(f"rejected shots: the answer came {mid:.1f} ms after the create stamp (median, n={len(backs)}; {close} within 3 ms of that)")
    return 0


def cmd_gate(args) -> int:
    root = ft.root_dir()
    names = sorted(glob.glob(str(root / "logs" / (FILE_NAME % "*"))))
    if not names:
        print("no saved history; run: scripts/oms-history.py pull --since YYYY-MM-DD")
        return 1
    print("day          orders  latest rejected  earliest accepted   (OMS create time, ms after 08:45:00)")
    top_rejected, low_accepted = [], []
    for name in names:
        date = re.search(r"(\d{4}-\d{2}-\d{2})", Path(name).name).group(1)
        if args.since and date < args.since:
            continue
        by_symbol = {}
        for order in read_history(root, date).values():
            by_symbol.setdefault(order["isin"], []).append(order)
        for isin, orders in sorted(by_symbol.items()):
            last_rejected, first_accepted, near = gate_bracket(orders)
            if not near or (last_rejected is None and first_accepted is None):
                continue
            flag = "  <- rejected after accepted" if None not in (last_rejected, first_accepted) and last_rejected > first_accepted else ""
            print("%s %6d %16s %18s   %s%s" % (date, near, ft.fmt(last_rejected), ft.fmt(first_accepted), isin, flag))
            if last_rejected is not None:
                top_rejected.append((last_rejected, date))
            if first_accepted is not None:
                low_accepted.append((first_accepted, date))
    if top_rejected and low_accepted:
        print()
        print("over these days: latest rejected create %+.1f ms (%s), earliest accepted create %+.1f ms (%s)" % (*max(top_rejected), *min(low_accepted)))
    return 0


DASH_TABLES = ("cat1_ok_ranked", "cat2_rejected_11000", "cat3_ok_no_rank", "cat4_third_shot_11000")
PROBE_WINDOW = (-560, -380)   # probes sent in here are back before any key shot has to leave
MIN_PROBES = 3


def dashboard_shots(path: Path) -> list:
    """Shots of every server from dashboard.db (read-only); [] when the file is not there."""
    if not path.is_file():
        return []
    rows = []
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for table in DASH_TABLES:
            try:
                found = db.execute(f"select day, order_id, sent_rel, rtt_ms, host_group from {table}").fetchall()
            except sqlite3.Error:
                continue
            rows += [{"day": day, "order_id": oid, "sent_rel": sent, "d": rtt, "group": group}
                     for day, oid, sent, rtt, group in found if oid and sent is not None]
    finally:
        db.close()
    return rows


def all_shots(root: Path, gate_ms: int) -> dict:
    """day -> shots {sent_rel, d, create} of this server and of dashboard.db, each order once."""
    by_id = {}
    for row in dashboard_shots(Path(os.environ.get("FIRE_DASHBOARD") or root / "dashboard.db")):
        by_id[row["order_id"]] = row
    for date, day in ft.load_days(root, gate_ms).items():
        for shot in day["shots"]:
            if shot.get("order_id"):
                by_id[shot["order_id"]] = {"day": date, "order_id": shot["order_id"], "sent_rel": shot["rel"],
                                           "d": shot["d"], "group": "this server"}
    days, history = {}, {}
    for row in by_id.values():
        date = row["day"]
        if date not in history:
            history[date] = read_history(root, date)
        order = history[date].get(row["order_id"])
        if not order or order["error"] not in ("",) + REJECTED:
            continue
        if abs(order["create_rel_ms"] - row["sent_rel"]) > STAMP_LIMIT_MS:
            continue
        days.setdefault(date, []).append({
            **row, "create": order["create_rel_ms"], "error": order["error"],
            "isin": order.get("isin") or "",
        })
    return days


def day_point(shots: list, target: float, slope: float):
    """(boundary, shots it came from, median probe answer, probes, latest probe answer) or None."""
    near = [s for s in shots if abs(s["create"] - target) <= ft.CREATE_WINDOW_MS and -400 < s["sent_rel"] < 100]
    probes = [s for s in shots if PROBE_WINDOW[0] <= s["sent_rel"] <= PROBE_WINDOW[1] and s["d"] is not None]
    if len(near) < 2 or len(probes) < MIN_PROBES:
        return None
    boundary = ft.weighted_median([(s["sent_rel"] + (target - s["create"]) / slope,
                                    1.0 / (1.0 + abs(s["create"] - target) / ft.CREATE_NEAR_MS)) for s in near])
    return {"b": boundary, "near": len(near), "d": statistics.median(s["d"] for s in probes), "probes": len(probes),
            "back": max(s["sent_rel"] + s["d"] for s in probes)}


def line_fit(xs: list, ys: list) -> tuple:
    mx, my = statistics.mean(xs), statistics.mean(ys)
    spread = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / spread if spread else 0.0
    return my - slope * mx, slope


def _model_from_days(days: dict, args) -> int:
    points = {}
    for date in sorted(days):
        if args.since and date < args.since:
            continue
        point = day_point(days[date], args.target_create, args.slope)
        if point:
            points[date] = point
    if len(points) < 4:
        print(f"only {len(points)} day(s) have both probes at {PROBE_WINDOW[0]}..{PROBE_WINDOW[1]} ms and shots near the gate "
              "with a create time; at least 4 are needed (scripts/oms-history.py pull --since <date>)")
        return 1
    names = list(points)
    xs, ys = [points[n]["d"] for n in names], [points[n]["b"] for n in names]
    a, b = line_fit(xs, ys)
    print(f"probes = shots sent {PROBE_WINDOW[0]}..{PROBE_WINDOW[1]} ms; d = their answer time, median over the accounts")
    print(f"boundary = the send time the OMS stamped {args.target_create:+g} ms that day (from the shots stamped near it)")
    print()
    print("day         probes   d  last answer  boundary (shots) |  line without this day   miss |  day before   miss")
    line_miss, prev_miss = [], []
    for i, name in enumerate(names):
        p = points[name]
        rest = [j for j in range(len(names)) if j != i]
        a_i, b_i = line_fit([xs[j] for j in rest], [ys[j] for j in rest])
        guess = a_i + b_i * p["d"]
        line_miss.append(abs(guess - p["b"]))
        before = "-"
        if i:
            prev_miss.append(abs(ys[i - 1] - p["b"]))
            before = "%+9.1f %6.0f" % (ys[i - 1], ys[i - 1] - p["b"])
        print("%s %6d %4.0f %+12.0f %+9.1f (%2d)   | %+21.1f %6.0f | %s" % (
            name, p["probes"], p["d"], p["back"], p["b"], p["near"], guess, guess - p["b"], before))
    print()
    print("line through all %d days:  key send time = %+.1f %+.3f x d   (ms after the gate, sender's clock)" % (len(names), a, b))
    for d in (60, 90, 120, 150, 180):
        print("   probes answered in %3d ms  ->  boundary %+.0f ms" % (d, a + b * d))
    print()
    print("average miss, each day predicted without itself:  the line %.0f ms (worst %.0f)   the day before %.0f ms (worst %.0f)" % (
        statistics.mean(line_miss), max(line_miss), statistics.mean(prev_miss), max(prev_miss)))
    late = max(p["back"] for p in points.values())
    print("the latest probe answer came back at %+.0f ms: a key shot earlier than that cannot use it" % late)
    return 0


def cmd_model(args) -> int:
    """One fit when the saved shots share one ISIN. One fit per ISIN when they do not."""
    root = ft.root_dir()
    days = all_shots(root, ft.tod_ms(args.gate))
    isins = sorted({s.get("isin") for shots in days.values() for s in shots if s.get("isin")})
    if len(isins) <= 1:
        return _model_from_days(days, args)
    code = 1
    for isin in isins:
        part = {}
        for date, shots in days.items():
            kept = [s for s in shots if s.get("isin") == isin]
            if kept:
                part[date] = kept
        print(f"instrument {isin}")
        if _model_from_days(part, args) == 0:
            code = 0
        print()
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    pull = sub.add_parser("pull", help="read the broker's order history (read-only) into logs/")
    pull.add_argument("--date", help="that day only (default today)")
    pull.add_argument("--since", help="every day from this date on")
    pull.add_argument("--accounts", help="A1,A2,... (default: all)")
    pull.add_argument("--gate", default="08:45:00")
    pull.set_defaults(func=cmd_pull)
    report = sub.add_parser("report", help="shots of one day with their OMS create time")
    report.add_argument("date", nargs="?")
    report.add_argument("--gate", default="08:45:00")
    report.set_defaults(func=cmd_report)
    gate = sub.add_parser("gate", help="per day: where the gate was in OMS create time")
    gate.add_argument("--since")
    gate.set_defaults(func=cmd_gate)
    model = sub.add_parser("model", help="probe answer time against the day's boundary, all days")
    model.add_argument("--since")
    model.add_argument("--gate", default="08:45:00")
    model.add_argument("--target-create", type=float, default=75.0)
    model.add_argument("--slope", type=float, default=2.5)
    model.set_defaults(func=cmd_model)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
