"""Offline multi-leg checks for tools/mcp-logs. No broker, no real reports/ or logs/."""
from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CASES = Path("/tmp/multi-symbol/review/cases")
BACKUP = Path("/root/sarkhati-backup-pre-multisym-20261201/tools/readers.py")

spec = importlib.util.spec_from_file_location("mcp_readers_multileg", ROOT / "tools" / "mcp-logs" / "readers.py")
rd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rd)

ADDED_SHOT = {"leg", "isin", "symbol"}
ADDED_DAY = {"isin", "symbol", "outcome", "qty", "dropped_reason", "n_held"}
ADDED_SUMMARY = {"leg", "isin", "symbol", "qty", "dropped_reason"}
ADDED_FIRE_SHOT = {"leg", "isin", "symbol"}
ADDED_OMS = {"leg", "isin", "symbol"}


def _load_backup():
    spec_old = importlib.util.spec_from_file_location("mcp_readers_backup_multileg", BACKUP)
    old = importlib.util.module_from_spec(spec_old)
    spec_old.loader.exec_module(old)
    return old


def _strip(rows, added):
    return [{k: v for k, v in row.items() if k not in added} for row in rows]


def _install(tmp_path, case, account, date):
    report = CASES / f"{case}.json"
    log = CASES / f"{case}.log"
    (tmp_path / "reports" / account).mkdir(parents=True)
    (tmp_path / "logs" / account).mkdir(parents=True)
    shutil.copy(report, tmp_path / "reports" / account / f"fire-{date}.json")
    if log.is_file():
        shutil.copy(log, tmp_path / "logs" / account / f"fire-{date}.log")
    return json.loads(report.read_text())


def test_shared_index_stays_two_rows_and_sits_join_by_leg(tmp_path):
    body = _install(tmp_path, "case-a", "A1", "2026-12-02")
    shots = rd.fire_shots(tmp_path, "2026-12-02")
    by_index = {}
    for row in shots:
        by_index.setdefault(row["shot"], []).append(row)
    assert len(by_index[0]) == 3 and len(by_index[1]) == 3
    assert {r["leg"] for r in by_index[0]} == {0, 1, 2}
    assert {r["isin"] for r in shots} == {"IRO1LEG00001", "IRO1LEG00002", "IRO1LEG00003"}
    params = rd.shot_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    rank_by_leg = {r["leg"]: r["rank"] for r in params if r["class"] == "ok"}
    # case-a sits: leg 0 rank 1, leg 1 no rank, leg 2 rank 3. Same index on all three.
    assert rank_by_leg[0] == 1
    assert rank_by_leg[1] in (None, 0)
    assert rank_by_leg[2] == 3
    qty = {r["leg"]: r["qty"] for r in params if r["class"] == "ok"}
    assert qty[0] == 1000 and qty[1] == 500 and qty[2] == 800
    assert body["legs"][0]["isin"] == "IRO1LEG00001"


def test_summary_is_per_leg_including_a_dropped_leg(tmp_path):
    _install(tmp_path, "case-d", "A3", "2026-12-02")
    rows = rd.fire_summary(tmp_path, "2026-12-02")
    assert [(r["leg"], r["isin"], r["outcome"], r["dropped_reason"]) for r in rows] == [
        (0, "IRO1LEG00001", "sit", None),
        (1, "IRO1LEG00002", "sit", None),
        (2, "IRO1LEG00003", "dropped", "zero quantity"),
    ]
    dropped = rows[2]
    assert dropped["qty"] == 0 and dropped["shots_n"] == 0 and dropped["sits_n"] == 0
    assert rd.fire_summary(tmp_path, "2026-12-02", isin="IRO1LEG00002") == [rows[1]]
    assert rd.fire_summary(tmp_path, "2026-12-02", symbol="CCC") == [rows[2]]
    params = rd.shot_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    assert {r["isin"] for r in params} == {"IRO1LEG00001", "IRO1LEG00002"}
    days = rd.day_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    assert {r["isin"] for r in days} == {"IRO1LEG00001", "IRO1LEG00002"}
    assert all(r["outcome"] == "sit" for r in days)


def test_one_leg_report_is_one_summary_row(tmp_path):
    _install(tmp_path, "case-f", "A4", "2026-12-02")
    rows = rd.fire_summary(tmp_path, "2026-12-02")
    assert len(rows) == 1
    assert rows[0]["leg"] == 0 and rows[0]["isin"] == "IRO1LEG00001" and rows[0]["symbol"] == "AAA"
    assert rows[0]["outcome"] == "sit" and rows[0]["qty"] == 1000 and rows[0]["dropped_reason"] is None
    shots = rd.fire_shots(tmp_path, "2026-12-02")
    assert len(shots) == 1 and shots[0]["leg"] == 0


def test_single_symbol_report_keeps_leg_null_and_old_columns(tmp_path):
    body = _install(tmp_path, "case-g-13", "A5", "2026-12-02")
    _install(tmp_path, "case-g-12", "A6", "2026-12-02")
    rows = rd.fire_summary(tmp_path, "2026-12-02")
    assert len(rows) == 2
    for row in rows:
        assert row["leg"] is None and row["isin"] is None and row["symbol"] is None
        assert row["dropped_reason"] is None
        assert row["outcome"] == "sit"
        assert row["qty"] == body["size"]["qty_each"]
    shots = rd.fire_shots(tmp_path, "2026-12-02", accounts=["A5"])
    assert len(shots) == 1 and shots[0]["leg"] is None and shots[0]["isin"] is None
    if not BACKUP.is_file():
        pytest.skip("pre-change readers are not on disk")
    old = _load_backup()
    new_shots = _strip(rd.fire_shots(tmp_path, "2026-12-02"), ADDED_FIRE_SHOT)
    old_shots = old.fire_shots(tmp_path, "2026-12-02")
    assert new_shots == old_shots
    new_sum = _strip(rd.fire_summary(tmp_path, "2026-12-02"), ADDED_SUMMARY)
    old_sum = old.fire_summary(tmp_path, "2026-12-02")
    assert new_sum == old_sum
    new_params = _strip(
        rd.shot_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False),
        ADDED_SHOT,
    )
    old_params = old.shot_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    assert new_params == old_params
    new_days = _strip(
        rd.day_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False),
        ADDED_DAY,
    )
    old_days = old.day_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    assert new_days == old_days


def test_held_and_unknown_keys_do_not_break_readers(tmp_path):
    body = json.loads((CASES / "case-a.json").read_text())
    body["size_read_mode"] = "ready"
    body["extra_sits"] = [{"order_id": "ignored"}]
    body["double_sit_legs"] = [0]
    body["shots"].append({
        "index": 2, "leg": 1, "isin": "IRO1LEG00002", "symbol": "BBB", "class": "held",
        "scheduled_ms": body["shots"][0]["scheduled_ms"],
    })
    (tmp_path / "reports" / "A7").mkdir(parents=True)
    (tmp_path / "reports" / "A7" / "fire-2026-12-02.json").write_text(json.dumps(body))
    shots = rd.fire_shots(tmp_path, "2026-12-02")
    held = [r for r in shots if r["class"] == "held"]
    assert len(held) == 1 and held[0]["leg"] == 1 and held[0]["isin"] == "IRO1LEG00002"
    params = rd.shot_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    assert any(r["class"] == "held" and r["rank"] is None for r in params)
    days = rd.day_params(tmp_path, since="2026-12-02", until="2026-12-02", production_only=False)
    bbb = next(r for r in days if r["isin"] == "IRO1LEG00002")
    assert bbb["n_held"] == 1
    names = {row["name"] for row in rd.param_glossary()}
    assert {"leg", "isin", "symbol", "n_held", "dropped_reason"} <= names
    held_def = next(row["definition"] for row in rd.param_glossary() if row["name"] == "class")
    assert "held" in held_def


def test_oms_join_matches_both_isins(tmp_path):
    date = "2026-12-02"
    gate = rd._fire_time().gate_epoch_ms(date, rd._fire_time().tod_ms("08:45:00"))
    (tmp_path / "reports" / "A8").mkdir(parents=True)
    (tmp_path / "logs").mkdir()
    (tmp_path / "reports" / "A8" / f"fire-{date}.json").write_text(json.dumps({
        "raw_offset_ms": 0,
        "legs": [
            {"leg": 0, "isin": "IRO1AAA00001", "symbol": "AAA", "qty": 1000, "outcome": "sit"},
            {"leg": 1, "isin": "IRO1BBB00001", "symbol": "BBB", "qty": 500, "outcome": "sit"},
        ],
        "shots": [
            {"index": 0, "leg": 0, "isin": "IRO1AAA00001", "symbol": "AAA", "class": "ok",
             "order_id": "ord-a", "sent_ms": gate + 20, "sent_local_ms": gate + 20,
             "response_ms": gate + 50},
            {"index": 0, "leg": 1, "isin": "IRO1BBB00001", "symbol": "BBB", "class": "ok",
             "order_id": "ord-b", "sent_ms": gate + 22, "sent_local_ms": gate + 22,
             "response_ms": gate + 55},
        ],
    }))
    (tmp_path / "logs" / f"oms-history-{date}.jsonl").write_text(
        json.dumps({"acct": "A8", "order_id": "ord-a", "create_rel_ms": 30.0, "error": "",
                    "isin": "IRO1AAA00001", "partition": 1, "side": 0}) + "\n"
        + json.dumps({"acct": "A8", "order_id": "ord-b", "create_rel_ms": 40.0, "error": "",
                      "isin": "IRO1BBB00001", "partition": 2, "side": 0}) + "\n"
    )
    rows = rd.oms_shots(tmp_path, date)
    assert {(r["leg"], r["isin"], r["symbol"], r["shot"]) for r in rows} == {
        (0, "IRO1AAA00001", "AAA", 0),
        (1, "IRO1BBB00001", "BBB", 0),
    }
    only = rd.oms_shots(tmp_path, date, symbol="BBB")
    assert len(only) == 1 and only[0]["isin"] == "IRO1BBB00001"
