"""Offline tests for scripts/oms-history.py: a fake engine stands in for the broker."""
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "oms-history.py"
spec = importlib.util.spec_from_file_location("oms_history", SCRIPT)
oh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oh)

GATE = 8 * 3600000 + 45 * 60000
DAY = "2026-11-11"

FAKE_ENGINE = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
assert args[0] == "order-history", args
opt = dict(zip(args[1::2], args[2::2]))
acct = os.path.basename(os.path.dirname(opt["--token-cache"]))
pages = json.load(open(os.environ["FAKE_PAGES"]))
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write("%s %s %s\n" % (acct, opt["--page"], opt["--page-size"]))
if acct in os.environ.get("FAKE_FAIL", "").split(","):
    print("order-history status=401 bytes=0 out=x")
    sys.exit(0)
records = pages.get(acct, {}).get(opt["--page"], [])
open(opt["--out"], "w").write(json.dumps({"records": records, "totalRecords": 999}))
print("order-history status=200 bytes=1 out=%s" % opt["--out"])
'''


def record(order_id, create, error=None, state=2, partition=0, side=0, isin="IRO1TBRZ0001"):
    return {
        "orderReport": {
            "createDateTime": create, "orderId": order_id, "customerIsin": "SECRET-CUSTOMER",
            "symbolIsin": isin, "price": 87290, "quantity": 30000, "side": side,
            "orderState": state, "error": error, "partition": partition, "consumerIndex": 7,
        },
        "orderSources": [{"actionType": 0, "createDateTime": create[:19], "ip": "10.9.8.7", "orderFrom": 34}],
    }


REJECT = "11000: وضعیت گروه اجازه فعالیت نمی‌دهد"


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "root"
    accts = tmp_path / "accts"
    (root / "logs").mkdir(parents=True)
    (root / "reports" / "A1").mkdir(parents=True)
    for name in ("A1", "A2"):
        (accts / name).mkdir(parents=True)
        (accts / name / "token-cache").write_text("{}")
    engine = tmp_path / "engine.py"
    engine.write_text(FAKE_ENGINE)
    engine.chmod(engine.stat().st_mode | stat.S_IEXEC)
    pages = tmp_path / "pages.json"
    calls = tmp_path / "calls.txt"
    monkeypatch.setenv("FIRE_ROOT", str(root))
    monkeypatch.setenv("FIRE_ACCTS", str(accts))
    monkeypatch.setenv("FIRE_BIN_HISTORY", str(engine))
    monkeypatch.setenv("FIRE_TODAY", DAY)
    monkeypatch.setenv("FAKE_PAGES", str(pages))
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    monkeypatch.setattr(oh, "PAGE_GAP_S", 0)
    monkeypatch.setattr(oh.time, "sleep", lambda s: None)

    def set_pages(data):
        pages.write_text(json.dumps(data))

    set_pages({
        "A1": {"1": [
            record("a1-ok", f"{DAY}T08:45:00.4400262", None, state=13, partition=2),
            record("a1-rej", f"{DAY}T08:45:00.0500378", REJECT, partition=2),
            record("a1-old", "2026-11-10T08:45:00.1240000", None, state=13, partition=2),
        ]},
        "A2": {"1": [record("a2-ok", f"{DAY}T08:45:00.0721522+03:30", None, state=13, partition=2)]},
    })
    return type("W", (), {"root": root, "accts": accts, "calls": calls, "set_pages": staticmethod(set_pages)})


def rows_of(root, date=DAY):
    return [json.loads(line) for line in (root / "logs" / f"oms-history-{date}.jsonl").read_text().splitlines()]


def test_create_rel_ms_reads_seven_digits_and_an_offset():
    assert oh.create_rel_ms("2026-11-11T08:45:00.0500378", GATE) == pytest.approx(50.038, abs=1e-6)
    assert oh.create_rel_ms("2026-11-11T08:45:00.0721522+03:30", GATE) == pytest.approx(72.152, abs=1e-6)
    assert oh.create_rel_ms("2026-11-11T08:44:59.6351437", GATE) == pytest.approx(-364.856, abs=1e-6)


def test_error_code():
    assert oh.error_code(REJECT) == "11000"
    assert oh.error_code(None) == ""
    assert oh.error_code("1003: x") == "1003"


def test_pull_keeps_rejected_orders_and_drops_personal_fields(world, capsys):
    assert oh.main(["pull"]) == 0
    rows = rows_of(world.root)
    assert [r["order_id"] for r in rows] == ["a1-rej", "a2-ok", "a1-ok"]
    rejected = rows[0]
    assert rejected["error"] == "11000" and rejected["acct"] == "A1" and rejected["partition"] == 2
    assert rejected["create_rel_ms"] == pytest.approx(50.038)   # kept to the microsecond
    text = (world.root / "logs" / f"oms-history-{DAY}.jsonl").read_text()
    assert "SECRET-CUSTOMER" not in text and "10.9.8.7" not in text
    assert not (world.root / "logs" / "oms-history-2026-11-10.jsonl").exists()   # older than today
    assert "A1: 2 orders" in capsys.readouterr().out


def test_pull_since_writes_one_file_per_day_and_merges(world):
    assert oh.main(["pull", "--since", "2026-11-10"]) == 0
    assert [r["order_id"] for r in rows_of(world.root, "2026-11-10")] == ["a1-old"]
    assert oh.main(["pull", "--since", "2026-11-10"]) == 0          # again: no duplicates
    assert len(rows_of(world.root)) == 3


def test_pull_pages_until_a_short_page_or_an_older_day(world):
    full = [record(f"n{i}", f"{DAY}T10:00:00.{i:07d}") for i in range(oh.PAGE_SIZE)]
    older = [record(f"o{i}", f"2026-11-09T10:00:00.{i:07d}") for i in range(oh.PAGE_SIZE)]
    world.set_pages({"A1": {"1": full, "2": older, "3": older}, "A2": {"1": []}})
    assert oh.main(["pull"]) == 0
    calls = world.calls.read_text().split("\n")
    assert [c for c in calls if c.startswith("A1")] == ["A1 1 200", "A1 2 200"]   # page 3 is not asked for
    assert len(rows_of(world.root)) == oh.PAGE_SIZE


def test_one_account_that_cannot_be_read_does_not_stop_the_rest(world, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_FAIL", "A1")
    assert oh.main(["pull"]) == 0
    assert [r["order_id"] for r in rows_of(world.root)] == ["a2-ok"]
    assert "not read: A1" in capsys.readouterr().out


def test_report_joins_shots_with_create_times(world, capsys):
    oh.main(["pull"])
    gate = oh.ft.gate_epoch_ms(DAY, GATE)
    (world.root / "reports" / "A1" / f"fire-{DAY}.json").write_text(json.dumps({
        "raw_offset_ms": -5.0,
        "shots": [
            {"index": 2, "order_id": "a1-rej", "class": "11000", "sent_ms": gate - 80, "response_ms": gate + 62},
            {"index": 3, "order_id": "a1-ok", "class": "ok", "sent_ms": gate + 263, "response_ms": gate + 832},
            {"index": 4, "order_id": "not-in-history", "class": "13021", "sent_ms": gate + 300, "response_ms": gate + 310},
        ],
    }))
    capsys.readouterr()
    assert oh.main(["report"]) == 0
    out = capsys.readouterr().out
    assert "latest rejected +50.0 ms, earliest accepted +72.2 ms" in out
    line = next(l for l in out.splitlines() if l.startswith("A1 ") and "rejected 11000" in l)
    assert line.split()[:5] == ["A1", "2", "-80", "50.0", "62"]
    assert "130" in line and "12.0" in line          # wait and back
    assert "not-in-history" not in out


def test_report_hides_a_stamp_that_is_not_the_oms_create_time(world, capsys):
    world.set_pages({"A1": {"1": [record("late", f"{DAY}T08:52:01.4415000", "13021: x")]}, "A2": {"1": []}})
    oh.main(["pull"])
    gate = oh.ft.gate_epoch_ms(DAY, GATE)
    (world.root / "reports" / "A1" / f"fire-{DAY}.json").write_text(json.dumps({
        "shots": [{"index": 1, "order_id": "late", "class": "13021", "sent_ms": gate - 425, "response_ms": gate - 357}],
    }))
    capsys.readouterr()
    assert oh.main(["report"]) == 0
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if l.startswith("A1 "))
    assert line.split()[:5] == ["A1", "1", "-425", "-", "-357"] and "error 13021" in line
    assert "1 shot(s) without an OMS create time" in out


def test_report_keeps_two_isins_of_one_account(world, capsys):
    """Two sits on different ISINs are both matched, and the gate is not one mixed bracket."""
    gate = oh.ft.gate_epoch_ms(DAY, GATE)
    (world.root / "logs" / f"oms-history-{DAY}.jsonl").write_text("".join(
        json.dumps(row) + "\n" for row in (
            {"acct": "A1", "order_id": "leg-a", "create": f"{DAY}T08:45:00.0500000",
             "create_rel_ms": 50.0, "state": 13, "error": "", "isin": "IRO1AAA00001",
             "partition": 1, "side": 0, "qty": 1000, "price": 10},
            {"acct": "A1", "order_id": "leg-b", "create": f"{DAY}T08:45:00.0800000",
             "create_rel_ms": 80.0, "state": 13, "error": "", "isin": "IRO1BBB00001",
             "partition": 2, "side": 0, "qty": 500, "price": 10},
        )
    ))
    (world.root / "reports" / "A1" / f"fire-{DAY}.json").write_text(json.dumps({
        "raw_offset_ms": 0,
        "legs": [
            {"leg": 0, "isin": "IRO1AAA00001", "symbol": "AAA", "qty": 1000},
            {"leg": 1, "isin": "IRO1BBB00001", "symbol": "BBB", "qty": 500},
        ],
        "shots": [
            {"index": 1, "leg": 0, "isin": "IRO1AAA00001", "symbol": "AAA",
             "order_id": "leg-a", "class": "ok", "sent_ms": gate + 10, "response_ms": gate + 40},
            {"index": 1, "leg": 1, "isin": "IRO1BBB00001", "symbol": "BBB",
             "order_id": "leg-b", "class": "ok", "sent_ms": gate + 12, "response_ms": gate + 44},
        ],
    }))
    assert oh.main(["report"]) == 0
    out = capsys.readouterr().out
    assert "gate in OMS create time, per ISIN:" in out
    assert "IRO1AAA00001" in out and "IRO1BBB00001" in out
    assert "AAA" in out and "BBB" in out
    assert "A1  IRO1AAA00001  AAA" in out
    assert "A1  IRO1BBB00001  BBB" in out
    # The single mixed gate line is not used once two instruments are present.
    assert "gate in OMS create time: latest rejected" not in out
    aaa = next(l for l in out.splitlines() if l.startswith("A1 ") and "accepted" in l and "IRO1AAA00001" in l)
    bbb = next(l for l in out.splitlines() if l.startswith("A1 ") and "accepted" in l and "IRO1BBB00001" in l)
    assert aaa.split()[1] == "1" and bbb.split()[1] == "1"


def test_day_shots_keeps_legs_that_share_an_order_id(world):
    gate = oh.ft.gate_epoch_ms(DAY, GATE)
    (world.root / "reports" / "A1" / f"fire-{DAY}.json").write_text(json.dumps({
        "shots": [
            {"index": 0, "leg": 0, "isin": "IRO1AAA00001", "symbol": "AAA",
             "order_id": "same", "class": "ok", "sent_ms": gate + 1, "response_ms": gate + 2},
            {"index": 0, "leg": 1, "isin": "IRO1BBB00001", "symbol": "BBB",
             "order_id": "same", "class": "ok", "sent_ms": gate + 1, "response_ms": gate + 3},
        ],
    }))
    shots = oh.day_shots(world.root, DAY, GATE)
    assert {(s["leg"], s["isin"], s["symbol"]) for s in shots} == {
        (0, "IRO1AAA00001", "AAA"), (1, "IRO1BBB00001", "BBB"),
    }


def test_report_without_history_says_how_to_get_it(world, capsys):
    assert oh.main(["report", "2026-11-09"]) == 1
    assert "pull --date 2026-11-09" in capsys.readouterr().out


def test_gate_lists_days_and_flags_a_rejection_after_an_accept(world, capsys):
    world.set_pages({"A1": {"1": [
        record("x1", f"{DAY}T08:45:00.0900000", REJECT),
        record("x2", f"{DAY}T08:45:00.0700000", None, state=13),
        record("x3", "2026-11-10T08:45:00.0640000", "1003: x"),
        record("x4", "2026-11-10T08:45:00.0856000", None, state=13),
        record("x5", "2026-11-10T12:00:00.0000000", None, state=13),        # not near the gate
        record("x6", "2026-11-10T08:45:00.0100000", None, state=13, side=1),  # a sell
    ]}, "A2": {"1": []}})
    oh.main(["pull", "--since", "2026-11-10"])
    capsys.readouterr()
    assert oh.main(["gate"]) == 0
    out = capsys.readouterr().out
    day10 = next(l for l in out.splitlines() if l.startswith("2026-11-10"))
    assert "+64.0" in day10 and "+85.6" in day10 and "<-" not in day10
    assert "<- rejected after accepted" in next(l for l in out.splitlines() if l.startswith(DAY))
    assert "latest rejected create +90.0 ms (2026-11-11), earliest accepted create +70.0 ms (2026-11-11)" in out


# ------------------------------------------------------------------ model
def model_world(world, days):
    """days: {date: (probe answer ms, boundary)}; three accounts each, in a dashboard.db."""
    import sqlite3
    db = sqlite3.connect(world.root / "dashboard.db")
    db.execute("create table cat2_rejected_11000(day, order_id, sent_rel, rtt_ms, host_group)")
    db.execute("create table cat1_ok_ranked(day, order_id, sent_rel, rtt_ms, host_group, rank)")
    for date, (d, boundary) in days.items():
        lines = []
        for n in range(3):
            probe, key = f"{date}-p{n}", f"{date}-k{n}"
            db.execute("insert into cat2_rejected_11000 values(?,?,?,?,?)", (date, probe, -420 - n, d + n - 1, "g"))
            lines.append({"order_id": probe, "create_rel_ms": -420 - n + d - 10, "error": "11000"})
            # a key shot sent 2n ms after the boundary is stamped 2.5 x 2n ms after +75
            db.execute("insert into cat1_ok_ranked values(?,?,?,?,?,?)", (date, key, boundary + 2 * n, 200, "g", 100))
            lines.append({"order_id": key, "create_rel_ms": 75 + 5.0 * n, "error": ""})
        (world.root / "logs" / f"oms-history-{date}.jsonl").write_text("".join(json.dumps(l) + "\n" for l in lines))
    db.commit()
    db.close()


def test_model_finds_the_line_between_probe_answer_and_boundary(world, capsys):
    # boundary = -20 - 0.8 x d exactly
    model_world(world, {"2026-11-01": (150, -140), "2026-11-02": (100, -100), "2026-11-03": (50, -60),
                        "2026-11-04": (125, -120), "2026-11-05": (75, -80)})
    assert oh.main(["model"]) == 0
    out = capsys.readouterr().out
    assert "line through all 5 days:  key send time = -20.0 -0.800 x d" in out
    assert "probes answered in  90 ms  ->  boundary -92 ms" in out
    assert "the line 0 ms (worst 0)" in out and "the day before 45 ms (worst 60)" in out
    assert "the latest probe answer came back at -271 ms" in out


def test_model_needs_four_days(world, capsys):
    model_world(world, {"2026-11-01": (150, -140), "2026-11-02": (100, -100)})
    assert oh.main(["model"]) == 1
    assert "only 2 day(s)" in capsys.readouterr().out
