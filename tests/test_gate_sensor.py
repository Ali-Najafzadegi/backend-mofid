"""Offline tests for scripts/gate-sensor.py. No network, no real engine."""

from __future__ import annotations

import importlib.util
import json
import stat
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gate_sensor", ROOT / "scripts" / "gate-sensor.py")
gs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gs)
ft = gs.ft

SS = ("ESTAB 0      0      94.182.91.168:{port} {ip}:443 {users}cubic wscale:0,7 rto:204 rtt:{rtt}/0.045 ato:40 "
      "mss:1448 cwnd:10 bytes_sent:25148 bytes_acked:{acked} bytes_received:43722 segs_out:67 segs_in:59 "
      "data_segs_out:38 data_segs_in:36 send 65706183bps lastsnd:56 lastrcv:48 lastack:48 "
      "pacing_rate 131412360bps delivered:39 app_limited busy:12ms rcv_space:14480 minrtt:1.631")

FAKE_SS = """#!/bin/bash
# stands in for ss: two broker connections whose numbers move on every call, and one stranger
n=$(cat "$FAKE_SS_DIR/n" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$FAKE_SS_DIR/n"
users=""; [ "$1" = pids ] && users='users:(("sarkhati-fire-e",pid=1,fd=9)) '
echo "ESTAB 0 0 10.0.0.1:5001 45.0.0.1:443 ${users}cubic rtt:1.7$((n % 10))/0.04 bytes_acked:$((n * 100)) bytes_received:5 data_segs_out:$n data_segs_in:1 minrtt:1.6"
echo "ESTAB 0 0 10.0.0.1:5002 45.0.0.2:443 ${users}cubic rtt:1.800/0.04 bytes_acked:7 bytes_received:5 data_segs_out:1 data_segs_in:1 minrtt:1.6"
echo "ESTAB 0 0 10.0.0.1:5003 8.8.8.8:443 ${users}cubic rtt:90.0/4.0 bytes_acked:$n bytes_received:5 data_segs_out:$n data_segs_in:1 minrtt:80"
"""

FAKE_ENGINE = """#!/bin/bash
# stands in for `sarkhati-fire-engine-sensor sense`
echo "$*" > "$FAKE_SS_DIR/engine-args"
while [ $# -gt 0 ]; do [ "$1" = --out ] && out=$2; shift; done
echo '{"t_us": 1, "tag": "time", "status": 200, "ms": 8.0}' > "$out"
echo '{"tags": {"time": {"n": 1, "p50": 8.0, "max": 8.0, "status": {"200": 1}}}}'
"""


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_ss_line_is_read_in_microseconds():
    row = gs.parse_ss_line(SS.format(port=52870, ip="45.156.200.129", rtt="1.763", acked=25149, users=""))
    assert row["lport"] == 52870 and row["rip"] == "45.156.200.129" and row["rport"] == 443
    assert (row["rtt_us"], row["var_us"], row["min_us"]) == (1763, 45, 1631)
    assert (row["out"], row["in"], row["acked"], row["rcvd"]) == (38, 36, 25149, 43722)
    assert row["pids"] == []
    row = gs.parse_ss_line(SS.format(port=1, ip="[2001:db8::1]", rtt="2.5", acked=1,
                                     users='users:(("node",pid=61977,fd=59)) '))
    assert row["rip"] == "2001:db8::1" and row["pids"] == [("node", 61977)]
    assert gs.parse_ss_line("") is None
    assert gs.parse_ss_line("LISTEN 0 128 0.0.0.0:22 0.0.0.0:*") is None


def test_only_connections_whose_numbers_moved_are_written():
    a = gs.parse_ss_line(SS.format(port=1, ip="45.0.0.1", rtt="1.700", acked=10, users=""))
    b = gs.parse_ss_line(SS.format(port=2, ip="45.0.0.1", rtt="1.800", acked=10, users=""))
    last = {}
    assert len(gs.kernel_changes([a, b], last, 100)) == 2
    assert gs.kernel_changes([a, b], last, 200) == []
    a2 = gs.parse_ss_line(SS.format(port=1, ip="45.0.0.1", rtt="1.950", acked=20, users=""))
    rows = gs.kernel_changes([a2, b], last, 300)
    assert [(r["t_us"], r["lport"], r["rtt_us"], r["acked"]) for r in rows] == [(300, 1, 1950, 20)]
    assert "pids" not in rows[0]


def test_owner_is_the_account_of_a_fire_engine(tmp_path, monkeypatch):
    import os
    assert gs.owner_of(os.getpid(), "python3") == "python3"
    assert gs.owner_of(2 ** 30, "gone") == "gone"


def test_kernel_recorder_writes_changes_and_owners(tmp_path, monkeypatch):
    monkeypatch.setenv("SENSOR_SS_CMD", str(executable(tmp_path / "ss", FAKE_SS)))
    monkeypatch.setenv("FAKE_SS_DIR", str(tmp_path))
    out = tmp_path / "k.jsonl"
    start = time.time_ns() + 50_000_000
    n = gs.record_kernel(out, {"45.0.0.1", "45.0.0.2"}, start, start + 400_000_000, 20, threading.Event())
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert "owners" in rows[0] and "owners" in rows[-1]
    assert set(rows[0]["owners"]) == {"5001", "5002"}            # the stranger on 8.8.8.8 is not ours
    data = [r for r in rows if "rtt_us" in r]
    assert n == len(data) >= 5
    assert {r["lport"] for r in data} == {5001, 5002}
    assert sum(1 for r in data if r["lport"] == 5002) == 1       # its numbers never moved again
    assert all(start // 1000 <= r["t_us"] <= start // 1000 + 500_000 for r in data)


def test_record_runs_both_recorders_and_refuses_bad_input(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FIRE_ROOT", str(tmp_path))
    monkeypatch.setenv("FIRE_TODAY", "2026-11-14")
    monkeypatch.setenv("SENSOR_SS_CMD", str(executable(tmp_path / "ss", FAKE_SS)))
    monkeypatch.setenv("FAKE_SS_DIR", str(tmp_path))
    monkeypatch.setenv("SENSOR_BROKER_IPS", "45.0.0.1,45.0.0.2")
    monkeypatch.setenv("FIRE_BIN_SENSOR", str(executable(tmp_path / "engine", FAKE_ENGINE)))
    monkeypatch.setenv("FIRE_ACCTS", str(tmp_path / "accts"))
    (tmp_path / "accts" / "A9").mkdir(parents=True)
    (tmp_path / "accts" / "A9" / "token-cache").write_text("not-a-real-token")
    assert gs.main(["record", "--seconds", "0.3", "--account", "A9", "--spacing-ms", "25"]) == 0
    out = capsys.readouterr().out
    assert "not-a-real-token" not in out
    assert (tmp_path / "logs" / "sensor-2026-11-14-kernel.jsonl").stat().st_size > 0
    assert json.loads((tmp_path / "logs" / "sensor-2026-11-14-http.jsonl").read_text())["tag"] == "time"
    assert not (tmp_path / "logs" / "sensor-2026-11-14-http.jsonl.part").exists()
    args = (tmp_path / "engine-args").read_text().split()
    assert args[0] == "sense" and args[args.index("--spacing-ms") + 1] == "25"
    assert [args[i + 1].split("=")[0] for i, a in enumerate(args) if a == "--path"] == ["time", "core"]
    assert "order" not in " ".join(a for a in args if "v2" in a)
    # an account without a session, and a kernel-only run
    assert gs.main(["record", "--seconds", "0.2", "--account", "A3"]) == 1
    assert "no session" in capsys.readouterr().out
    assert gs.main(["record", "--seconds", "0.2"]) == 0
    with pytest.raises(SystemExit):
        gs.main(["record", "--spacing-ms", "10"])
    with pytest.raises(SystemExit):
        gs.main(["record", "--account", "root"])


def test_report_puts_the_recording_next_to_the_shots(tmp_path, monkeypatch, capsys):
    day = "2026-11-12"
    gate = ft.gate_epoch_ms(day, ft.tod_ms("08:45:00"))
    logs = tmp_path / "logs"
    logs.mkdir()
    kernel = [{"t_us": 1, "owners": {"5001": "A1"}}]
    http = []
    for rel in range(-3000, 600, 50):
        kernel.append({"t_us": (gate + rel) * 1000, "lport": 5001, "rip": "45.0.0.1", "rtt_us": 1700 + (300 if rel >= 0 else 0),
                       "var_us": 40, "min_us": 1600, "out": 1, "in": 1, "acked": 1, "rcvd": 1})
        http.append({"t_us": (gate + rel) * 1000, "tag": "time", "status": 200, "ms": 8.0})
        # the core GET slows down as the gate comes closer
        http.append({"t_us": (gate + rel + 25) * 1000, "tag": "core", "status": 200,
                     "ms": 10.0 if rel < -400 else 10.0 + (rel + 400) / 4})
    http.append({"t_us": (gate - 100) * 1000, "tag": "core", "skip": "in_flight"})
    (logs / f"sensor-{day}-kernel.jsonl").write_text("\n".join(json.dumps(r) for r in kernel) + "\nnot json\n")
    (logs / f"sensor-{day}-http.jsonl").write_text("\n".join(json.dumps(r) for r in http) + "\n")
    shots, sits = [], []
    for i, (rel, d) in enumerate([(-760, 60), (-420, 64), (-380, 70), (-300, 90), (-200, 110), (-80, 140)]):
        shots.append({"index": i, "class": "11000", "sent_ms": gate + rel, "response_ms": gate + rel + d})
    shots.append({"index": 9, "class": "ok", "sent_ms": gate - 60, "response_ms": gate + 200})
    sits.append({"order_id": "X", "sent_ms": gate - 60, "rank": 500, "oms_create_us": (gate + 85) * 1000})
    (tmp_path / "reports" / "A1").mkdir(parents=True)
    (tmp_path / "reports" / "A1" / f"fire-{day}.json").write_text(
        json.dumps({"raw_offset_ms": -4.0, "shots": shots, "sits": sits}))

    rep = gs.build_report(tmp_path, day, "08:45:00", -1500, 1000, 50)
    assert rep["owners"] == {"5001": "A1"}
    assert set(rep["quiet_net"]) == {1.7} and max(rep["gate_net"]) == 2.0
    assert rep["early_reject"] == [60, 64, 70] and rep["gate_reject"] == [90, 110, 140]
    assert rep["accept"] == [145.0]
    assert rep["pairs"]["core"] == 7 and rep["r"]["core"] > 0.9      # this made-up core GET follows the wait
    assert rep["r"]["time"] is None                                   # a flat line says nothing
    row = next(b for b in rep["bins"] if b["from"] == -100)
    assert row["reject_ms"] == [140] and row["accept_ms"] == [145.0] and row["net_ms"] == [1.7]

    monkeypatch.setenv("FIRE_ROOT", str(tmp_path))
    assert gs.main(["report", day]) == 0
    out = capsys.readouterr().out
    assert "core GET         against the order wait at the same moment: r = +0.9" in out
    assert "  -100..-50 " in out
    assert gs.main(["report", "2026-11-13"]) == 1
