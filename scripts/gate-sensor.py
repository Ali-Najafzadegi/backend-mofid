#!/usr/bin/env python3
"""Records what the path to the broker does around the gate, many times a second.

  scripts/gate-sensor.py record                 network only: reads the kernel's numbers, sends nothing
  scripts/gate-sensor.py record --account A9    also asks the broker (read-only GETs) with A9's session
  scripts/gate-sensor.py record --seconds 10    a short run right now, to look at it
  scripts/gate-sensor.py report [YYYY-MM-DD]    the recording next to the order shots of that day

Two recorders, each writes one JSON line per sample into logs/:

  kernel  sensor-<date>-kernel.jsonl
          The kernel measures the round trip of every TCP connection itself, in
          microseconds, from the acknowledgements. This reads those numbers for
          every connection to the broker (the fire engines' own connections
          included) every 20 ms. It sends no packet. This is the network alone:
          this server <-> the broker's front door.

  http    sensor-<date>-http.jsonl   (only with --account)
          Small GET requests in turn, one every --spacing-ms:
            time  /easy/api/account/server-time   network + the broker's front door
            core  /core/api/order                 the service that also takes the orders
          Never the order endpoint; the engine refuses that path.

`record` waits for --from (default 08:44:30) and stops at --to (default 08:45:20).
`report` puts both next to the order shots in the engine reports: per 50 ms, the
network round trip, the two GET times, the time the broker took to answer the
rejected orders, and send -> OMS create of the accepted ones.

Times are Tehran time; "rel" is milliseconds after the gate (08:45:00.000).
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import signal
import socket
import statistics as st
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("fire_time", HERE / "fire-time.py")
ft = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ft)

BROKER_HOST = "api-mts.orbis.easytrader.ir"
SERVER_TIME_PATH = "time=/easy/api/account/server-time/{client_ms}"
CORE_PATH = "core=/core/api/order"
KV = re.compile(r"\b([a-z_]+):([0-9.]+)(?:/([0-9.]+))?")
USERS = re.compile(r'\("([^"]*)",pid=(\d+),fd=\d+\)')
ADDR = re.compile(r"^(.*):(\d+)$")


def root_dir() -> Path:
    return Path(os.environ.get("FIRE_ROOT") or HERE.parent)


# ------------------------------------------------------------------ kernel numbers
def parse_ss_line(line: str):
    """One `ss -tinHO` line -> the connection and the kernel's numbers for it, or None."""
    parts = line.split()
    if len(parts) < 5:
        return None
    local, remote = ADDR.match(parts[3]), ADDR.match(parts[4])
    if not local or not remote:
        return None
    vals = {m.group(1): (m.group(2), m.group(3)) for m in KV.finditer(line)}
    if "rtt" not in vals:
        return None

    def num(key):
        return int(float(vals[key][0])) if key in vals else None

    return {
        "lport": int(local.group(2)), "rip": remote.group(1).strip("[]"), "rport": int(remote.group(2)),
        "rtt_us": round(float(vals["rtt"][0]) * 1000),
        "var_us": round(float(vals["rtt"][1] or 0) * 1000),
        "min_us": round(float(vals["minrtt"][0]) * 1000) if "minrtt" in vals else None,
        "out": num("data_segs_out"), "in": num("data_segs_in"),
        "acked": num("bytes_acked"), "rcvd": num("bytes_received"),
        "pids": [(name, int(pid)) for name, pid in USERS.findall(line)],
    }


def owner_of(pid: int, name: str) -> str:
    """A1..A11 for a fire engine, 'sensor' for our own GETs, otherwise the program name."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return name
    argv = [a.decode("utf-8", "replace") for a in argv]
    if "--account-prefix" in argv[:-1]:
        return argv[argv.index("--account-prefix") + 1]
    if len(argv) > 1 and argv[1] == "sense":
        return "sensor"
    return name


def ss_command(with_pids: bool) -> list:
    custom = os.environ.get("SENSOR_SS_CMD")
    if custom:
        return [custom, "pids" if with_pids else "fast"]
    return ["ss", "-tinHO" + ("p" if with_pids else ""), "dport", "=", ":443"]


def read_sockets(ips: set, with_pids: bool = False) -> list:
    done = subprocess.run(ss_command(with_pids), capture_output=True, text=True, timeout=5)
    rows = []
    for line in done.stdout.splitlines():
        row = parse_ss_line(line)
        if row and row["rip"] in ips:
            rows.append(row)
    return rows


def kernel_changes(rows: list, last: dict, t_us: int) -> list:
    """The connections whose numbers moved since the poll before. `last` is updated."""
    out = []
    for row in rows:
        key = (row["lport"], row["rip"])
        state = (row["rtt_us"], row["var_us"], row["out"], row["in"], row["acked"], row["rcvd"])
        if last.get(key) == state:
            continue
        last[key] = state
        out.append({"t_us": t_us, "lport": row["lport"], "rip": row["rip"], "rtt_us": row["rtt_us"],
                    "var_us": row["var_us"], "min_us": row["min_us"], "out": row["out"], "in": row["in"],
                    "acked": row["acked"], "rcvd": row["rcvd"]})
    return out


def owners_row(ips: set, t_us: int) -> dict:
    owners = {}
    for row in read_sockets(ips, with_pids=True):
        if row["pids"]:
            name, pid = row["pids"][0]
            owners[str(row["lport"])] = owner_of(pid, name)
    return {"t_us": t_us, "owners": owners}


def record_kernel(path: Path, ips: set, start_ns: int, end_ns: int, every_ms: float, stop: threading.Event) -> int:
    """Poll until end_ns. Returns the number of lines written."""
    last, lines = {}, 0
    with open(path, "a", encoding="utf-8", buffering=1) as fh:
        # whose connection is whose: read just before the first poll, when the engines are already connected
        if stop.wait(max(0.0, (start_ns - time.time_ns()) / 1e9 - 0.3)):
            return 0
        fh.write(json.dumps(owners_row(ips, time.time_ns() // 1000)) + "\n")
        step = int(every_ms * 1e6)
        k = 0
        while not stop.is_set():
            due = start_ns + k * step
            now = time.time_ns()
            if due >= end_ns:
                break
            if due > now:
                if stop.wait((due - now) / 1e9):
                    break
            elif now - due > step:              # fell behind: skip the missed polls
                k = (now - start_ns) // step
            k += 1
            t_us = time.time_ns() // 1000
            try:
                rows = read_sockets(ips)
            except (OSError, subprocess.TimeoutExpired):
                continue
            for row in kernel_changes(rows, last, t_us):
                fh.write(json.dumps(row) + "\n")
                lines += 1
        fh.write(json.dumps(owners_row(ips, time.time_ns() // 1000)) + "\n")
    return lines


# ------------------------------------------------------------------ record
def broker_ips() -> set:
    fixed = os.environ.get("SENSOR_BROKER_IPS")
    if fixed:
        return set(fixed.split(","))
    return {info[4][0] for info in socket.getaddrinfo(BROKER_HOST, 443, proto=socket.IPPROTO_TCP)}


def spare_cpus() -> list:
    """Two cpus the fire engines do not use: they sit on 2, 4, ... 22 at most; 23 and 1 are free."""
    have = sorted(os.sched_getaffinity(0))
    picks = [c for c in (23, 1, 0) if c in have]
    return picks[:2] or have[:1]


def tehran_tod(epoch_ms: int) -> str:
    return ft.tod_text((epoch_ms + 12_600_000) % 86_400_000)


def cmd_record(args) -> int:
    root = root_dir()
    day = ft.today()
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    now_ms = int(time.time() * 1000)
    if args.seconds:
        start_ms, end_ms = now_ms + 1500, now_ms + 1500 + int(args.seconds * 1000)
    else:
        start_ms = ft.gate_epoch_ms(day, ft.tod_ms(args.start))
        end_ms = ft.gate_epoch_ms(day, ft.tod_ms(args.end))
        if end_ms <= now_ms:
            print("ERROR: --to %s has already passed today" % args.end)
            return 1
        if end_ms <= start_ms:
            print("ERROR: --to must be after --from")
            return 2
        start_ms = max(start_ms, now_ms + 1500)
    seconds = (end_ms - start_ms) / 1000.0
    if seconds > 175:
        print("ERROR: at most 175 seconds can be recorded (asked for %.0f)" % seconds)
        return 2
    cpus = spare_cpus()
    try:
        os.sched_setaffinity(0, {cpus[0]})
    except OSError:
        pass
    try:
        ips = broker_ips()
    except OSError as e:
        print("ERROR: the broker's address could not be looked up:", e)
        return 1
    kernel_file = logs / f"sensor-{day}-kernel.jsonl"
    http_file = logs / f"sensor-{day}-http.jsonl"
    print("recording %s .. %s (%.0f s)" % (tehran_tod(start_ms), tehran_tod(end_ms), seconds))
    print("kernel  ->", kernel_file, " every %g ms, sends nothing" % args.kernel_ms, flush=True)

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    child = None
    if args.account:
        engine = Path(os.environ.get("FIRE_BIN_SENSOR") or root / "target/release/sarkhati-fire-engine-sensor")
        token = Path(os.environ.get("FIRE_ACCTS") or "/root/accts") / args.account / "token-cache"
        if not engine.is_file():
            print("ERROR: the sensor engine", engine, "does not exist")
            return 1
        if not token.is_file():
            print("ERROR:", args.account, "has no session (log in first)")
            return 1
        paths = [SERVER_TIME_PATH] + ([] if args.no_core else [CORE_PATH])
        argv = [str(engine), "sense", "--token-cache", str(token), "--spacing-ms", str(args.spacing_ms),
                "--duration-s", str(max(1, round(seconds))), "--start-unix-ms", str(start_ms),
                "--out", str(http_file) + ".part"]
        for p in paths:
            argv += ["--path", p]
        base = os.environ.get("SENSOR_BASE_URL")
        if base:
            argv += ["--base-url", base]
        cpu = cpus[-1]
        print("http    -> %s  %s, one GET every %d ms (%s)" % (
            http_file, args.account, args.spacing_ms, " + ".join(p.split("=")[0] for p in paths)), flush=True)
        # the sensor opens its connections a few seconds ahead, not minutes
        if stop.wait(max(0.0, (start_ms - time.time() * 1000) / 1000.0 - 8)):
            return 1
        child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 preexec_fn=lambda: os.sched_setaffinity(0, {cpu}))

    lines = record_kernel(kernel_file, ips, start_ms * 1_000_000, end_ms * 1_000_000, args.kernel_ms, stop)
    print("kernel  %d lines" % lines)
    code = 0
    if child is not None:
        if stop.is_set():
            child.terminate()
        try:
            out, _ = child.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            child.kill()
            out, _ = child.communicate()
        part = Path(str(http_file) + ".part")
        if part.is_file():
            with open(http_file, "a", encoding="utf-8") as fh:
                fh.write(part.read_text(encoding="utf-8"))
            part.unlink()
        last = (out or "").strip().splitlines()[-1:] or ["no output"]
        if child.returncode == 0:
            try:
                tags = json.loads(last[0])["tags"]
                print("http    " + "   ".join("%s n=%d median %.1f ms max %.1f ms %s" % (
                    k, v["n"], v["p50"], v["max"], v["status"]) for k, v in tags.items()))
            except (ValueError, KeyError, TypeError):
                print("http    done")
        else:
            print("http    FAILED:", last[0][:200])
            code = 1
    print("look:   scripts/gate-sensor.py report", day)
    return code


# ------------------------------------------------------------------ report
def read_jsonl(path: Path) -> list:
    rows = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def med(values, spec="%.1f"):
    values = list(values)
    return "-" if not values else spec % st.median(values)


def pearson(pairs: list):
    if len(pairs) < 5:
        return None
    xs, ys = [p[0] for p in pairs], [p[1] for p in pairs]
    mx, my = st.mean(xs), st.mean(ys)
    sx = sum((x - mx) ** 2 for x in xs)
    sy = sum((y - my) ** 2 for y in ys)
    if sx == 0 or sy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in pairs) / (sx * sy) ** 0.5


def build_report(root: Path, day: str, gate: str, lo: int, hi: int, width: int) -> dict:
    """Everything the report prints, as numbers. rel = ms after the gate."""
    gate_ms = ft.gate_epoch_ms(day, ft.tod_ms(gate))

    def rel(t_us):
        return t_us / 1000.0 - gate_ms

    kernel = [dict(r, rel=rel(r["t_us"])) for r in read_jsonl(root / "logs" / f"sensor-{day}-kernel.jsonl")
              if "rtt_us" in r]
    owners = {}
    for r in read_jsonl(root / "logs" / f"sensor-{day}-kernel.jsonl"):
        owners.update(r.get("owners") or {})
    http = [dict(r, rel=rel(r["t_us"])) for r in read_jsonl(root / "logs" / f"sensor-{day}-http.jsonl")
            if "ms" in r and "status" in r]
    days = ft.load_days(root, ft.tod_ms(gate))
    shots = days.get(day, {"shots": [], "sits": []})
    rejected = [s for s in shots["shots"] if s["class"] == "11000" and s["d"] is not None]
    accepted = [s for s in shots["sits"] if s["oms_rel"] is not None]

    bins = []
    for start in range(lo, hi, width):
        def inside(rows, key="rel"):
            return [r for r in rows if start <= r[key] < start + width]
        k, h = inside(kernel), inside(http)
        bins.append({
            "from": start,
            "net_ms": [r["rtt_us"] / 1000.0 for r in k],
            "time_ms": [r["ms"] for r in h if r["tag"] == "time"],
            "core_ms": [r["ms"] for r in h if r["tag"] == "core"],
            "reject_ms": [s["d"] for s in inside(rejected)],
            "accept_ms": [s["oms_rel"] - s["rel"] for s in inside(accepted)],
        })

    def window(rows, a, b):
        return [r for r in rows if a <= r["rel"] < b]

    quiet_net = [r["rtt_us"] / 1000.0 for r in window(kernel, -1e9, -2000)]
    gate_net = [r["rtt_us"] / 1000.0 for r in window(kernel, -500, 500)]
    waits = [(s["rel"], s["d"]) for s in rejected] + [(s["rel"], s["oms_rel"] - s["rel"]) for s in accepted]
    pairs = {}
    for tag in ("time", "core"):
        samples = [r for r in http if r["tag"] == tag]
        got = []
        for sent, wait in waits:
            near = [r for r in samples if abs(r["rel"] - sent) <= 60]
            if near:
                got.append((min(near, key=lambda r: abs(r["rel"] - sent))["ms"], wait))
        pairs[tag] = got
    return {
        "day": day, "bins": bins, "owners": owners,
        "kernel_n": len(kernel), "http_n": len(http),
        "quiet_net": quiet_net, "gate_net": gate_net,
        "quiet": {t: [r["ms"] for r in window(http, -1e9, -2000) if r["tag"] == t] for t in ("time", "core")},
        "gate": {t: [r["ms"] for r in window(http, -500, 500) if r["tag"] == t] for t in ("time", "core")},
        "early_reject": [s["d"] for s in rejected if s["rel"] < -300],
        "gate_reject": [s["d"] for s in rejected if s["rel"] >= -300],
        "accept": [s["oms_rel"] - s["rel"] for s in accepted],
        "r": {t: pearson(p) for t, p in pairs.items()}, "pairs": {t: len(p) for t, p in pairs.items()},
        "bad_status": sorted({r["status"] for r in http if r["status"] != 200}),
    }


def cmd_report(args) -> int:
    root = root_dir()
    day = args.date or ft.today()
    rep = build_report(root, day, args.gate, args.lo, args.hi, args.bin)
    if not rep["kernel_n"] and not rep["http_n"]:
        print("no recording for", day, "in", root / "logs")
        return 1
    print("%s   gate %s   rel = ms after the gate" % (day, args.gate))
    print()
    print("                                  quiet (2 s before the gate and earlier)    around the gate (-500..+500)")
    print("network round trip (kernel)       %-42s %s" % (
        "median %s ms (n=%d)" % (med(rep["quiet_net"], "%.2f"), len(rep["quiet_net"])),
        "median %s, max %s ms (n=%d)" % (med(rep["gate_net"], "%.2f"),
                                         "%.2f" % max(rep["gate_net"]) if rep["gate_net"] else "-",
                                         len(rep["gate_net"]))))
    for tag, name in (("time", "server-time GET"), ("core", "core GET (order list)")):
        q, g = rep["quiet"][tag], rep["gate"][tag]
        print("%-33s %-42s %s" % (name, "median %s ms (n=%d)" % (med(q), len(q)),
                                  "median %s, max %s ms (n=%d)" % (med(g), "%.1f" % max(g) if g else "-", len(g))))
    print("answer to a rejected order        %-42s %s" % (
        "median %s ms (n=%d)" % (med(rep["early_reject"], "%d"), len(rep["early_reject"])),
        "median %s ms (n=%d)" % (med(rep["gate_reject"], "%d"), len(rep["gate_reject"]))))
    print("accepted order: send -> OMS       %-42s %s" % ("", "median %s ms (n=%d)" % (med(rep["accept"], "%d"), len(rep["accept"]))))
    if rep["bad_status"]:
        print("warning: GET answers with status", rep["bad_status"], "(session expired?)")
    print()
    for tag, name in (("time", "server-time GET"), ("core", "core GET")):
        r = rep["r"][tag]
        if r is None:
            print("%-16s against the order wait at the same moment: too few pairs (%d)" % (name, rep["pairs"][tag]))
        else:
            print("%-16s against the order wait at the same moment: r = %+.2f (n=%d)" % (name, r, rep["pairs"][tag]))
    print()
    print("%-13s %-12s %-14s %-14s %-16s %s" % ("rel", "network ms", "time GET ms", "core GET ms", "rejected ms", "accepted ms"))
    for b in rep["bins"]:
        cells = [("net_ms", "%.2f"), ("time_ms", "%.1f"), ("core_ms", "%.1f"), ("reject_ms", "%d"), ("accept_ms", "%d")]
        if not any(b[k] for k, _ in cells):
            continue
        text = ["%s(%d)" % (med(b[k], spec), len(b[k])) if b[k] else "-" for k, spec in cells]
        print("%+6d..%+-6d %-12s %-14s %-14s %-16s %s" % (b["from"], b["from"] + args.bin, *text))
    print()
    print("each cell: median (number of samples). network = the kernel's smoothed round trip of the")
    print("connections that carried data in that slice; rejected = send -> answer of an order the broker")
    print("refused; accepted = send -> OMS create time.")
    return 0


# ------------------------------------------------------------------ main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("record", help="record around the gate")
    p.add_argument("--account", help="also send read-only GETs with this account's session (A1..A11)")
    p.add_argument("--from", dest="start", default="08:44:30", help="start (default 08:44:30)")
    p.add_argument("--to", dest="end", default="08:45:20", help="end (default 08:45:20)")
    p.add_argument("--seconds", type=float, help="record for this long starting now, instead of --from/--to")
    p.add_argument("--spacing-ms", type=int, default=50, help="one GET every this many ms (default 50, least 20)")
    p.add_argument("--kernel-ms", type=float, default=20, help="read the kernel every this many ms (default 20)")
    p.add_argument("--no-core", action="store_true", help="with --account: only the server-time GET")
    p.set_defaults(func=cmd_record)
    p = sub.add_parser("report", help="the recording next to the order shots")
    p.add_argument("date", nargs="?", help="YYYY-MM-DD (default today)")
    p.add_argument("--gate", default="08:45:00")
    p.add_argument("--lo", type=int, default=-1500, help="first slice, ms after the gate (default -1500)")
    p.add_argument("--hi", type=int, default=1000, help="end of the last slice (default +1000)")
    p.add_argument("--bin", type=int, default=50, help="slice width in ms (default 50)")
    p.set_defaults(func=cmd_report)
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 2
    if args.cmd == "record":
        if args.account and not re.fullmatch(r"A[1-9][0-9]?", args.account):
            ap.error("--account must look like A9")
        if args.spacing_ms < 20 or args.kernel_ms < 5:
            ap.error("--spacing-ms must be 20 or more, --kernel-ms 5 or more")
        for t in (args.start, args.end):
            try:
                ft.tod_ms(t)
            except ValueError as e:
                ap.error(str(e))
    elif args.bin < 1 or args.hi <= args.lo:
        ap.error("--bin must be positive and --hi above --lo")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
