#!/usr/bin/env python3
"""Offline experiments E1..E7 against mock_oms.py. Loopback only."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path("/root/sarkhati-final-chanse")
BIN = ROOT / "target/release/sarkhati-fire-engine"
BIN11 = ROOT / "target/release/sarkhati-fire-engine-11"
OUT = ROOT / "docs/engine-book/experiments/out"
MOCK = ROOT / "docs/engine-book/experiments/mock_oms.py"
TEHRAN = timezone(timedelta(hours=3, minutes=30))


def hms(delta_s: float) -> str:
    t = datetime.now(TEHRAN) + timedelta(seconds=delta_s)
    return t.strftime("%H:%M:%S.") + f"{t.microsecond // 1000:03d}"


def start_mock(mode: str, extra: dict | None = None) -> tuple[subprocess.Popen, int, Path]:
    log = OUT / f"mock-{mode}-{time.time_ns()}.jsonl"
    env = os.environ.copy()
    env["MOCK_MODE"] = mode
    env["MOCK_LOG"] = str(log)
    if extra:
        env.update(extra)
    proc = subprocess.Popen(
        ["python3", str(MOCK)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line.startswith("PORT "):
        err = proc.stderr.read() if proc.stderr else ""
        raise SystemExit(f"mock failed: {line!r} {err}")
    return proc, int(line.split()[1]), log


def load_jsonl(path: Path) -> list:
    if not path.is_file():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def run_engine(port: int, tag: str, **kw) -> dict:
    start = kw.pop("burst_start", None) or hms(2.2)
    end = kw.pop("burst_end", None) or hms(4.5)
    # recompute end relative if start was explicit and end not
    report = OUT / f"{tag}.json"
    log = OUT / f"{tag}.log"
    bin_path = kw.pop("bin", BIN)
    cmd = [
        str(bin_path),
        "fire",
        "--confirm",
        "--allow-late",
        "--base-url",
        f"http://127.0.0.1:{port}",
        "--isin",
        "IRO1TEST0001",
        "--symbol",
        "LAB",
        "--token-cache",
        "/tmp/sarkhati-engine-book-no-session.json",
        "--orders",
        str(kw.pop("orders", 1)),
        "--reserve-pct",
        "0",
        "--conns",
        str(kw.pop("conns", 1)),
        "--spare-conns",
        "0",
        "--warm-ahead-ms",
        "250",
        "--ntp-ahead-ms",
        "180",
        "--ready-ahead-ms",
        "60",
        "--samples",
        "8",
        "--ntp-spacing-ms",
        "5",
        "--keepalive-ms",
        "60000",
        "--warm-path",
        "/health",
        "--max-consecutive-unknown",
        str(kw.pop("max_unknown", 0)),
        "--spacing-ms",
        str(kw.pop("spacing", 40)),
        "--max-shots",
        str(kw.pop("shots", 1)),
        "--offset-ms",
        str(kw.pop("offset", 0)),
        "--burst-start",
        start,
        "--burst-end",
        end,
        "--report",
        str(report),
    ]
    if kw:
        raise SystemExit(f"unused {kw}")
    t0 = time.time()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    log.write_text(proc.stderr + "\n--- stdout truncated ---\n" + proc.stdout[:2000])
    summary = {
        "tag": tag,
        "rc": proc.returncode,
        "elapsed_s": round(time.time() - t0, 3),
        "burst_start": start,
        "burst_end": end,
    }
    clock = [ln for ln in proc.stderr.splitlines() if "CLOCK offset" in ln or ln.startswith("burst_")]
    summary["lines"] = clock
    if report.is_file() and proc.returncode == 0:
        data = json.loads(report.read_text())
        shots = []
        for s in data.get("shots") or []:
            shots.append(
                {
                    "index": s.get("index"),
                    "class": s.get("class"),
                    "http_status": s.get("http_status"),
                    "scheduled_ms": s.get("scheduled_ms"),
                    "sent_ms": s.get("sent_ms"),
                    "response_ms": s.get("response_ms"),
                    "sent_local_ms": s.get("sent_local_ms"),
                    "response_local_ms": s.get("response_local_ms"),
                    "has_order_id": bool(s.get("order_id")),
                    "lag_ms": (
                        None
                        if s.get("sent_ms") is None or s.get("scheduled_ms") is None
                        else s["sent_ms"] - s["scheduled_ms"]
                    ),
                    "resp_minus_sent": (
                        None
                        if s.get("response_ms") is None or s.get("sent_ms") is None
                        else s["response_ms"] - s["sent_ms"]
                    ),
                }
            )
        summary.update(
            {
                "engine_build": data.get("engine_build"),
                "offset_ms": data.get("offset_ms"),
                "offset_source": data.get("offset_source"),
                "raw_offset_ms": data.get("raw_offset_ms"),
                "stop_reason": data.get("stop_reason"),
                "outcome": data.get("outcome"),
                "alpn": data.get("alpn"),
                "handoff_us": data.get("handoff_us"),
                "send_return_us": data.get("send_return_us"),
                "flush_lag_ms": data.get("flush_lag_ms"),
                "drive": data.get("drive"),
                "counts": data.get("counts"),
                "shots": shots,
                "handoff_eq_send_return": data.get("handoff_us") == data.get("send_return_us"),
            }
        )
    else:
        err = [ln for ln in proc.stderr.splitlines() if ln.startswith("Error") or "error" in ln.lower()]
        summary["err"] = err[-8:]
    return summary


def e6() -> dict:
    src = OUT / "e6.c"
    src.write_text(
        r"""
#include <stdio.h>
#include <stdint.h>
#include <time.h>
#define N 200000
static inline int64_t ns(void){
  struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
  return (int64_t)ts.tv_sec*1000000000LL + ts.tv_nsec;
}
int main(void){
  int64_t a=ns();
  volatile int64_t sink=0;
  for(int i=0;i<N;i++){ sink += 1; }
  int64_t b=ns();
  int64_t *buf = calloc(N, sizeof(int64_t));
  int64_t c=ns();
  for(int i=0;i<N;i++){
    int64_t t0=ns();
    sink += 1;
    int64_t t1=ns();
    buf[i]=t1-t0;
  }
  int64_t d=ns();
  /* percentiles of the stamp delta */
  /* insertion sort is too slow; count buckets of 50ns */
  int buckets[400]={0};
  int over=0;
  for(int i=0;i<N;i++){
    int64_t v=buf[i];
    if(v<0) v=0;
    int k=(int)(v/50);
    if(k>=400) over++; else buckets[k]++;
  }
  int need50=N/2, need99=(N*99)/100, seen=0, p50=-1, p99=-1;
  for(int k=0;k<400;k++){
    seen += buckets[k];
    if(p50<0 && seen>=need50) p50=k*50;
    if(p99<0 && seen>=need99) p99=k*50;
  }
  double plain=(b-a)/(double)N;
  double stamped=(d-c)/(double)N;
  printf("plain_ns_per %.1f stamped_ns_per %.1f delta_ns_per %.1f p50_stamp_ns %d p99_stamp_ns %d over %d\n",
         plain, stamped, stamped-plain, p50, p99, over);
  return 0;
}
"""
    )
    # fix missing include
    text = src.read_text().replace("#include <time.h>", "#include <time.h>\n#include <stdlib.h>")
    src.write_text(text)
    binp = OUT / "e6"
    subprocess.check_call(["gcc", "-O2", "-o", str(binp), str(src)])
    out = subprocess.check_output([str(binp)], text=True)
    return {"raw": out.strip()}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    results = {}

    proc, port, log = start_mock("split")
    try:
        results["E1"] = run_engine(port, "e1", shots=1, spacing=40)
        results["E1"]["mock"] = load_jsonl(log)
    finally:
        proc.kill()

    proc, port, log = start_mock("fast")
    try:
        results["E2_fast"] = run_engine(port, "e2fast", shots=1)
    finally:
        proc.kill()
    proc, port, log = start_mock("slowread")
    try:
        results["E2_slow"] = run_engine(port, "e2slow", shots=1)
        results["E2_slow"]["mock"] = load_jsonl(log)
    finally:
        proc.kill()

    # E3: tcpdump beside a split run
    proc, port, log = start_mock("split")
    pcap = OUT / "e3.pcap"
    dump = subprocess.Popen(
        ["tcpdump", "-i", "lo", "-n", "-tt", "-c", "40", "-w", str(pcap), "tcp", "port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    time.sleep(0.3)
    try:
        results["E3"] = run_engine(port, "e3", shots=1)
        results["E3"]["mock"] = load_jsonl(log)
    finally:
        proc.kill()
        time.sleep(0.2)
        dump.terminate()
        try:
            dump.wait(timeout=2)
        except subprocess.TimeoutExpired:
            dump.kill()
    text = subprocess.run(
        ["tcpdump", "-tt", "-nn", "-r", str(pcap)],
        capture_output=True,
        text=True,
    )
    # keep only relative notes: lengths and timestamps, strip addresses
    rows = []
    for line in text.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        rows.append({"t": parts[0], "rest_len": len(line)})
    results["E3"]["pcap_lines"] = len(text.stdout.splitlines())
    results["E3"]["pcap_err"] = text.stderr[-300:]
    results["E3"]["pcap_t0"] = rows[0]["t"] if rows else None
    results["E3"]["pcap_t_last"] = rows[-1]["t"] if rows else None

    proc, port, log = start_mock("fast")
    try:
        # fractional second tokens, not sub-ms
        results["E4_parse4"] = run_engine(
            port, "e4p4", burst_start="08:44:59.4", burst_end="08:45:00.0", shots=1, offset=0
        )
    finally:
        proc.kill()
    proc, port, log = start_mock("fast")
    try:
        results["E4_parse6"] = run_engine(
            port, "e4p6", burst_start="08:44:59.6", burst_end="08:45:00.2", shots=1, offset=0
        )
    finally:
        proc.kill()
    proc, port, log = start_mock("fast")
    try:
        start = hms(2.0)
        # 10000 shots at 1 ms need a window longer than 10 s.
        end = hms(14.0)
        results["E4_grid"] = run_engine(
            port,
            "e4grid",
            shots=10000,
            spacing=1,
            conns=4,
            orders=20,
            max_unknown=0,
            burst_start=start,
            burst_end=end,
        )
        g = results["E4_grid"]
        lags = [s["lag_ms"] for s in g.get("shots") or [] if s["lag_ms"] is not None]
        sched = [s["scheduled_ms"] for s in g.get("shots") or [] if s["scheduled_ms"] is not None]
        diffs = [sched[i + 1] - sched[i] for i in range(len(sched) - 1)]
        g["grid_summary"] = {
            "n": len(sched),
            "lag_min": min(lags) if lags else None,
            "lag_max": max(lags) if lags else None,
            "spacing_unique": sorted(set(diffs))[:8],
            "all_int": all(isinstance(x, int) for x in sched),
        }
        # drop per-shot dump from the saved summary
        shots = g.get("shots") or []
        g["shots"] = shots[:2] + shots[-1:]
    finally:
        proc.kill()

    cycle = "11000,13021,8006,1003,8702,unknown-code,ok-empty,502,ok-noid,ok"
    proc, port, log = start_mock("cycle", {"MOCK_CYCLE": cycle, "MOCK_MODE": "cycle"})
    try:
        results["E5"] = run_engine(
            port, "e5", shots=10, spacing=40, orders=20, max_unknown=0
        )
        results["E5"]["mock_kinds"] = [
            row.get("kind") for row in load_jsonl(log) if row.get("ev") == "order_out"
        ]
    finally:
        proc.kill()

    for kind, tag in (("7002", "e5-7002"), ("429", "e5-429"), ("ok", "e5-half")):
        mode = "half" if tag.endswith("half") else "fast"
        extra = {"MOCK_ORDER": kind, "MOCK_MODE": mode}
        proc, port, log = start_mock(mode, extra)
        try:
            results[tag] = run_engine(port, tag, shots=1, orders=1, max_unknown=0)
        finally:
            proc.kill()

    results["E6"] = e6()
    # absolute handoff from E4 grid (recording always on)
    results["E6"]["engine_handoff"] = results.get("E4_grid", {}).get("handoff_us")

    proc, port, log = start_mock("fast", {"MOCK_DIFF_MS": "0"})
    try:
        results["E7_zero"] = run_engine(port, "e7zero", offset=0, shots=1)
        results["E7_zero"]["mock"] = [r for r in load_jsonl(log) if r.get("ev") == "order_in"]
    finally:
        proc.kill()
    proc, port, log = start_mock("fast", {"MOCK_DIFF_MS": "0"})
    try:
        # same wall schedule, forced +40 ms (server clock ahead => fire earlier)
        # Use a start far enough that both can be compared: now+3s, and record mock arrival.
        start = hms(3.0)
        end = hms(5.0)
        results["E7_plus"] = run_engine(
            port, "e7plus", offset=40, shots=1, burst_start=start, burst_end=end
        )
        results["E7_plus"]["mock"] = [r for r in load_jsonl(log) if r.get("ev") == "order_in"]
        results["E7_plus"]["planned_start"] = start
    finally:
        proc.kill()

    # fire-time arithmetic only (no probe)
    import importlib.util
    spec = importlib.util.spec_from_file_location("ft", ROOT / "scripts/fire-time.py")
    ft = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ft)
    gate = ft.tod_ms("08:45:00")
    raw = 40.0
    key = 2.0  # ms after a zero of 0
    key_local = gate + key - raw
    start_ms = round(key_local) - (3 - 1) * 340
    results["E7_formula"] = {
        "gate_ms": gate,
        "raw": raw,
        "key_broker_ms": key,
        "key_local": key_local,
        "start_ms": start_ms,
        "start_hms": ft.tod_text(start_ms),
        "shift_vs_no_raw_ms": start_ms - (round(gate + key) - 680),
    }
    text = (ROOT / "scripts/fire-tmux.sh").read_text()
    results["E7_tmux_forces_zero"] = "--offset-ms" in text and '"$core" --offset-ms 0' in text or "--offset-ms 0" in text

    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print("WROTE", OUT / "results.json")


if __name__ == "__main__":
    main()
