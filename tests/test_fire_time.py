"""Offline tests for scripts/fire-time.py. No network, no real engine, no real plan file."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fire_time", ROOT / "scripts" / "fire-time.py")
ft = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ft)

GATE = ft.tod_ms("08:45:00")

PLAN = """# plan
isin    = IRO1TEST0001
symbol  = تست
spacing = 340     # ms between shots
window  = 1120
bin = {bin}
accounts_dir = {accts}

# account   burst start      [burst end]
A1    08:44:59.240
A2    08:44:59.239   08:45:00.400   # with an end
# A3  08:44:59.100
A4    08:44:59.250
"""

FAKE_ENGINE = """#!/bin/bash
# stands in for `sarkhati-fire-engine warm-probe`: writes the report the real one writes
while [ $# -gt 0 ]; do
    case "$1" in
        --report) report=$2; shift ;;
        --token-cache) token=$2; shift ;;
    esac
    shift
done
dir=$(dirname "$token")
[ -f "$dir/fail" ] && exit 1
off=$(cat "$dir/offset")
python3 - "$report" "$off" <<'PY'
import json, sys
off = float(sys.argv[2])
rows = [{"rtt_ms": 7.0 + 0.1 * i, "offset_ms": off + (0.2 if i % 2 else -0.2)} for i in range(12)]
rows += [{"rtt_ms": 30.0, "offset_ms": off + 9.0}, {"rtt_ms": 700.0, "offset_ms": off - 300.0}]
json.dump({"ntp": {"samples_table": rows}}, open(sys.argv[1], "w"))
PY
"""

FAKE_TMUX = """#!/bin/bash
echo "$*" >> "$FAKE_TMUX_LOG"
[ "$3" = start ] && cp "$2" "$FAKE_TMUX_LOG.plan"
[ "$3" = stop ] && [ -f "$FAKE_TMUX_LOG.running" ] && { echo "still running: A1" >&2; exit 1; }
exit 0
"""


def shot(date, rel, cls, d=100, index=0):
    sent = ft.gate_epoch_ms(date, GATE) + rel
    return {"index": index, "class": cls, "sent_ms": sent, "response_ms": sent + d}


def report(root, date, acct, raw, shots, sits=(), name=None):
    folder = root / "reports" / acct if acct else root / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    body = {"raw_offset_ms": raw, "shots": shots, "sits": list(sits)}
    (folder / (name or f"fire-{date}.json")).write_text(json.dumps(body))


def executable(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A repo root with two fire days, three accounts with a session, a fake engine and a fake launcher."""
    root = tmp_path / "repo"
    accts = tmp_path / "accts"
    for a, off in (("A1", -6.0), ("A2", -6.2), ("A4", -5.9)):
        (accts / a).mkdir(parents=True)
        (accts / a / "token-cache").write_text("not-a-real-token")
        (accts / a / "offset").write_text(str(off))
    engine = executable(tmp_path / "engine", FAKE_ENGINE)
    tmux = executable(tmp_path / "fire-tmux", FAKE_TMUX)
    root.mkdir()
    plan = root / "fire-plan.conf"
    plan.write_text(PLAN.format(bin=engine, accts=accts))
    # day 1, offset +2: rejected at -107, accepted at -81  -> broker -105 / -79
    report(root, "2026-11-10", "A1", 2.0, [shot("2026-11-10", -421, "11000"), shot("2026-11-10", -81, "ok")])
    report(root, "2026-11-10", "A2", 2.0, [shot("2026-11-10", -447, "11000"), shot("2026-11-10", -107, "11000")])
    # day 2, offset -4: rejected at -76, accepted at -69  -> broker -80 / -73
    report(root, "2026-11-11", "A1", -4.0, [shot("2026-11-11", -416, "11000"), shot("2026-11-11", -76, "11000"),
                                            shot("2026-11-11", 264, "ok")])
    report(root, "2026-11-11", "A2", -4.0, [shot("2026-11-11", -409, "11000"), shot("2026-11-11", -69, "ok")])
    log = tmp_path / "tmux.log"
    monkeypatch.setenv("FIRE_ROOT", str(root))
    monkeypatch.setenv("FIRE_TMUX_CMD", str(tmux))
    monkeypatch.setenv("FAKE_TMUX_LOG", str(log))
    monkeypatch.setenv("FIRE_TODAY", "2026-11-14")
    monkeypatch.setenv("FIRE_NOW", "08:40:00")
    monkeypatch.delenv("FIRE_BIN", raising=False)
    monkeypatch.delenv("FIRE_ACCTS", raising=False)
    return {"root": root, "accts": accts, "plan": plan, "log": log, "tmp": tmp_path}


def starts_of(plan_path):
    return {a["id"]: ft.tod_text(a["start"]) for a in ft.read_plan(plan_path)["accounts"]}


def calls(lab):
    return [ln.split()[-1] for ln in lab["log"].read_text().splitlines()] if lab["log"].exists() else []


# ------------------------------------------------------------------ helpers
def test_time_of_day_round_trip():
    assert ft.tod_ms("08:44:59.2") == ft.tod_ms("08:44:59.200") == 31499200
    assert ft.tod_text(31499200) == "08:44:59.200"
    assert ft.tod_text(GATE - 79.04, 4) == "08:44:59.9210"
    assert ft.tod_text(GATE - 0.0004, 4) == "08:45:00.0000"
    with pytest.raises(ValueError):
        ft.tod_ms("8:45")


def test_cluster_offset_keeps_only_the_fast_samples():
    rows = [{"rtt_ms": 7.0 + 0.1 * i, "offset_ms": -5.0 + 0.1 * i} for i in range(9)]
    rows += [{"rtt_ms": 25.0, "offset_ms": 40.0}, {"rtt_ms": 760.0, "offset_ms": -380.0}]
    got = ft.cluster_offset(rows)
    assert got["kept"] == 9 and got["n"] == 11
    assert got["raw"] == pytest.approx(-4.6)
    assert got["rtt"] == 7.0
    assert ft.cluster_offset(rows[:3]) is None          # too few fast samples
    assert ft.cluster_offset([]) is None


# ------------------------------------------------------------------ history
def test_days_are_read_in_the_broker_clock(lab):
    days = ft.load_days(lab["root"], GATE)
    assert sorted(days) == ["2026-11-10", "2026-11-11"]
    assert days["2026-11-10"]["raw"] == 2.0
    assert ft.day_bracket(days["2026-11-10"]) == (-105.0, -79.0)
    assert ft.day_bracket(days["2026-11-11"]) == (-80.0, -73.0)


def test_afternoon_test_and_broken_files_are_ignored_and_prev_files_are_read(lab):
    root = lab["root"]
    late = ft.gate_epoch_ms("2026-11-11", ft.tod_ms("17:55:00"))
    report(root, "2026-11-11", "A4", -22.0, [{"index": 0, "class": "11000", "sent_ms": late, "response_ms": late + 20}])
    (root / "reports" / "A4" / "fire-2026-11-12.json").write_text("{ not json")
    report(root, "2026-11-11", "A4", -4.2, [shot("2026-11-11", -74, "11000")], name="fire-2026-11-11.json.prev-175340")
    days = ft.load_days(root, GATE)
    assert sorted(days) == ["2026-11-10", "2026-11-11"]
    assert days["2026-11-11"]["raw"] == -4.0            # median of -4, -4, -4.2; the -22 test is out
    assert ft.day_bracket(days["2026-11-11"]) == (-78.0, -73.0)


def test_boundary_is_the_gap_between_rejected_and_accepted(lab):
    days = ft.load_days(lab["root"], GATE)
    est = ft.estimate_boundary(days, ft.recent_days(days, 5, None))
    assert (est["lo"], est["hi"], est["conflicts"]) == (-80.0, -79.0, 0)
    assert est["zero"] == -79.5
    assert ft.ladder(est["zero"], 2, 2, 3) == [-77.5, -75.5, -73.5]


def test_wide_gap_is_not_split_in_the_middle(lab):
    days = ft.load_days(lab["root"], GATE)
    est = ft.estimate_boundary(days, ["2026-11-10"])
    assert (est["lo"], est["hi"]) == (-105.0, -79.0)
    assert est["zero"] == -81.0                         # 2 ms before the first accepted, not -92


def test_conflicting_days_recent_day_wins_and_ties_go_late(lab):
    root = lab["root"]
    # a newer day on which -75 (broker) was still rejected and -70 accepted
    report(root, "2026-11-14", "A1", 0.0, [shot("2026-11-14", -75, "11000"), shot("2026-11-14", -70, "ok")])
    days = ft.load_days(root, GATE)
    est = ft.estimate_boundary(days, ft.recent_days(days, 5, None))
    assert (est["lo"], est["hi"]) == (-75.0, -73.0)
    assert est["conflicts"] == 1                        # the old accept at -79 is now on the wrong side
    only_one_kind = {"d": {"raw": 0.0, "shots": [{"brk": -80.0, "class": "11000"}], "sits": []}}
    assert ft.estimate_boundary(only_one_kind, ["d"]) is None


def test_since_and_days_limit_the_history(lab):
    days = ft.load_days(lab["root"], GATE)
    assert ft.recent_days(days, 1, None) == ["2026-11-11"]
    assert ft.recent_days(days, 5, "2026-11-11") == ["2026-11-11"]
    report(lab["root"], "2026-11-12", "A1", None, [shot("2026-11-12", -80, "ok")])
    days = ft.load_days(lab["root"], GATE)
    assert "2026-11-12" not in ft.recent_days(days, 5, None)   # no broker clock offset that day


def test_oms_create_time_comes_from_the_report_or_the_backfill_file(lab):
    root = lab["root"]
    gate = ft.gate_epoch_ms("2026-11-11", GATE)
    sit_a = {"order_id": "ID-A", "sent_ms": gate - 69, "rank": 764, "oms_create_us": (gate + 72) * 1000 + 152}
    sit_b = {"order_id": "ID-B", "sent_ms": gate - 61, "rank": 2668}
    report(root, "2026-11-11", "A4", -4.0, [shot("2026-11-11", -69, "ok")], sits=[sit_a])
    report(root, "2026-11-11", "A5", -4.0, [shot("2026-11-11", -61, "ok")], sits=[sit_b])
    (root / "logs").mkdir()
    (root / "logs" / "oms-create-2026-11-11.log").write_text(
        "# note\nA5 oms order_id=ID-B create_datetime=x create_us=%d sent_ms=1 oms_minus_sent_us=2\n"
        "A6 oms order_id=ID-C create_datetime=null create_us=null sent_ms=1 oms_minus_sent_us=null\n"
        % ((gate + 127) * 1000))
    sits = {s["acct"]: s for s in ft.load_days(root, GATE)["2026-11-11"]["sits"]}
    assert sits["A4"]["oms_rel"] == pytest.approx(72.152)
    assert sits["A5"]["oms_rel"] == pytest.approx(127.0)
    assert sits["A4"]["brk"] == -73.0 and sits["A4"]["rank"] == 764


def test_learn_prints_the_table(lab, capsys):
    assert ft.main(["learn"]) == 0
    out = capsys.readouterr().out
    assert "between -80.0 (rejected) and -79.0 (accepted)" in out
    assert "ladder zero -79.5 ms = 08:44:59.9205" in out
    assert "2026-11-11  ladder zero -81.0" in out       # walk forward used day 1 only


def test_learn_without_history(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FIRE_ROOT", str(tmp_path))
    assert ft.main(["learn"]) == 1
    assert "no fire report" in capsys.readouterr().out


# ------------------------------------------------------------------ plan file
def test_plan_is_read_like_the_launcher_reads_it(lab):
    plan = ft.read_plan(lab["plan"])
    assert [a["id"] for a in plan["accounts"]] == ["A1", "A2", "A4"]      # the commented A3 is not there
    assert plan["settings"]["spacing"] == "340"
    assert plan["accounts"][1]["end"] == ft.tod_ms("08:45:00.400")


def test_write_plan_changes_only_the_times_and_keeps_a_backup(lab):
    before = lab["plan"].read_text()
    plan = ft.read_plan(lab["plan"])
    starts = {"A1": ft.tod_ms("08:44:59.260"), "A2": ft.tod_ms("08:44:59.249"), "A4": ft.tod_ms("08:44:59.250")}
    backup = ft.write_plan(lab["plan"], plan, starts, "first note")
    assert backup.read_text() == before
    after = lab["plan"].read_text()
    assert "A1    08:44:59.260\n" in after
    assert "A2    08:44:59.249   08:45:00.410   # with an end\n" in after   # the end moved with the start
    assert "# A3  08:44:59.100\n" in after
    assert "spacing = 340     # ms between shots\n" in after
    assert after.count(ft.NOTE_PREFIX) == 1
    # a second write replaces the note instead of adding one, and nothing else drifts
    ft.write_plan(lab["plan"], ft.read_plan(lab["plan"]), starts, "second note")
    again = lab["plan"].read_text()
    assert again.count(ft.NOTE_PREFIX) == 1 and "second note" in again
    assert again.replace("second note", "first note") == after
    changed = [ln for ln in after.split("\n") if ln not in before.split("\n")]
    assert len(changed) == 3                            # the note, A1 and A2; A4 kept its time


# ------------------------------------------------------------------ live
def test_live_prints_and_changes_nothing(lab, capsys):
    before = lab["plan"].read_text()
    assert ft.main(["live"]) == 0
    out = capsys.readouterr().out
    assert lab["plan"].read_text() == before
    assert "Nothing was changed" in out
    assert "broker clock offset      -6.00 ms now" in out
    assert not list(lab["root"].glob("fire-plan.conf.bak-*"))
    assert calls(lab) == []
    line = json.loads((lab["root"] / "logs" / "fire-time-2026-11-14.log").read_text().splitlines()[-1])
    assert line["result"] == "printed only" and line["raw"] == -6.0 and line["zero"] == -79.5
    assert "not-a-real-token" not in json.dumps(line) + out


def test_live_write_puts_the_ladder_into_the_plan(lab, capsys):
    assert ft.main(["live", "--write"]) == 0
    # zero -79.5, first +2, step 2, offset -6.0, key shot 3 (start + 680), order = order of the old start times
    #   A2: -77.5 + 6.0 = -71.5 -> key 59.928 (rounded) -> start 59.248
    assert starts_of(lab["plan"]) == {"A2": "08:44:59.248", "A1": "08:44:59.250", "A4": "08:44:59.252"}
    assert calls(lab) == []
    assert len(list(lab["root"].glob("fire-plan.conf.bak-*"))) == 1


def test_live_follows_the_broker_clock(lab):
    for a in ("A1", "A2", "A4"):
        (lab["accts"] / a / "offset").write_text("-16.0")
    assert ft.main(["live", "--write"]) == 0
    # the broker clock is 10 ms further behind ours than in the test above: every shot goes 10 ms later
    assert starts_of(lab["plan"]) == {"A2": "08:44:59.258", "A1": "08:44:59.260", "A4": "08:44:59.262"}


def test_live_options_order_first_step_key_shot_and_raw(lab):
    assert ft.main(["live", "--write", "--raw", "0", "--order", "A4,A1,A2", "--first", "-1",
                    "--step", "4", "--key-shot", "2"]) == 0
    # keys (broker = ours) -80.5, -76.5, -72.5; start = key - 340
    assert starts_of(lab["plan"]) == {"A4": "08:44:59.580", "A1": "08:44:59.584", "A2": "08:44:59.588"}
    assert ft.main(["live", "--order", "A1,A2"]) == 2


def test_bad_measurements_leave_the_plan_alone(lab, capsys):
    before = lab["plan"].read_text()
    (lab["accts"] / "A2" / "offset").write_text("-9.5")           # accounts disagree by more than 2 ms
    assert ft.main(["live", "--write"]) == 1
    assert "disagree" in capsys.readouterr().out
    (lab["accts"] / "A2" / "offset").write_text("-6.0")
    for a in ("A1", "A2"):
        (lab["accts"] / a / "fail").write_text("")                # the probe fails for two of three
    assert ft.main(["live", "--write"]) == 1
    assert "answered for 1 of 3" in capsys.readouterr().out
    for a in ("A1", "A2", "A4"):
        (lab["accts"] / a / "fail").unlink(missing_ok=True)
        (lab["accts"] / a / "offset").write_text("80")            # beyond the believable limit
    assert ft.main(["live", "--write"]) == 1
    for a in ("A1", "A2", "A4"):
        (lab["accts"] / a / "token-cache").unlink()               # nobody is logged in
    assert ft.main(["live", "--write"]) == 1
    assert "log in first" in capsys.readouterr().out
    assert lab["plan"].read_text() == before
    assert not list(lab["root"].glob("fire-plan.conf.bak-*"))


def test_no_history_leaves_the_plan_alone(lab, capsys):
    before = lab["plan"].read_text()
    for p in (lab["root"] / "reports").rglob("*.json"):
        p.unlink()
    assert ft.main(["live", "--write"]) == 1
    assert "no boundary" in capsys.readouterr().out
    assert lab["plan"].read_text() == before


def test_fire_writes_then_stops_the_old_session_then_starts(lab):
    assert ft.main(["live", "--fire"]) == 0
    assert calls(lab) == ["stop", "start"]
    # the launcher saw the new times
    started = ft.read_plan(Path(str(lab["log"]) + ".plan"))
    assert {a["id"]: ft.tod_text(a["start"]) for a in started["accounts"]}["A2"] == "08:44:59.248"


def test_fire_with_a_bad_measurement_does_not_fire_the_old_plan(lab, capsys):
    before = lab["plan"].read_text()
    for a in ("A1", "A2", "A4"):
        (lab["accts"] / a / "fail").write_text("")
    assert ft.main(["live", "--fire"]) == 1
    out = capsys.readouterr().out
    assert "NOT STARTED" in out
    assert "not fired" in out
    assert calls(lab) == []
    assert lab["plan"].read_text() == before

    log_dir = lab["root"] / "logs"
    log_dir.mkdir(exist_ok=True)
    (log_dir / "clock-2026-11-14.log").write_text(
        json.dumps({"time": "2026-11-14T08:30:20+03:30", "raw": None}) + "\n"
        + json.dumps({"time": "2026-11-14T08:31:20+03:30", "raw": -16.0}) + "\n"
    )
    assert ft.main(["live", "--fire"]) == 0
    assert "morning" in capsys.readouterr().out
    assert calls(lab) == ["stop", "start"]
    started = ft.read_plan(Path(str(lab["log"]) + ".plan"))
    assert {a["id"]: ft.tod_text(a["start"]) for a in started["accounts"]} == {
        "A2": "08:44:59.258", "A1": "08:44:59.260", "A4": "08:44:59.262",
    }


def test_fire_too_early_does_nothing(lab, monkeypatch, capsys):
    before = lab["plan"].read_text()
    monkeypatch.setenv("FIRE_NOW", "08:10:00")
    assert ft.main(["live", "--fire"]) == 1
    assert "NOT STARTED" in capsys.readouterr().out
    assert calls(lab) == [] and lab["plan"].read_text() == before


def test_fire_too_late_to_measure_fires_the_unchanged_plan(lab, monkeypatch, capsys):
    before = lab["plan"].read_text()
    monkeypatch.setenv("FIRE_NOW", "08:42:30")
    assert ft.main(["live", "--fire"]) == 0
    assert "no time left to measure" in capsys.readouterr().out
    assert calls(lab) == ["stop", "start"] and lab["plan"].read_text() == before


def test_fire_does_not_start_over_running_engines(lab, capsys):
    Path(str(lab["log"]) + ".running").write_text("")
    assert ft.main(["live", "--fire"]) == 1
    assert "NOT STARTED" in capsys.readouterr().out
    assert calls(lab) == ["stop"]


def test_learn_says_how_far_the_boundary_moved(lab, capsys):
    # an older day on which a much earlier shot was accepted
    report(lab["root"], "2026-10-31", "", -15.0, [shot("2026-10-31", -509, "11000"), shot("2026-10-31", -169, "ok")])
    assert ft.main(["learn", "--days", "40"]) == 0
    out = capsys.readouterr().out
    assert "moved by at least 104 ms: accepted at -184.0 on 2026-10-31, rejected at -80.0 on 2026-11-11" in out
    assert "was answered later than +24 ms after it" in out      # the reject sent at -76 came back at +24


def test_fire_can_start_the_sensor(lab, monkeypatch, tmp_path):
    seen = tmp_path / "sensor-args"
    sensor = tmp_path / "sensor"
    sensor.write_text('#!/bin/bash\necho "$*" > %s\n' % seen)
    sensor.chmod(sensor.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FIRE_SENSOR_CMD", str(sensor))
    assert ft.main(["live", "--fire", "--sensor", "A2"]) == 0
    for _ in range(50):
        if seen.exists() and seen.read_text():
            break
        time.sleep(0.05)
    assert seen.read_text().split() == ["record", "--account", "A2"]
    seen.unlink()
    lab["log"].unlink()
    assert ft.main(["live", "--fire", "--sensor", "kernel"]) == 0
    for _ in range(50):
        if seen.exists() and seen.read_text():
            break
        time.sleep(0.05)
    assert seen.read_text().split() == ["record"]
    with pytest.raises(SystemExit):
        ft.main(["live", "--fire", "--sensor", "all"])


def test_sensor_is_not_started_when_the_fire_did_not_start(lab, monkeypatch, tmp_path):
    seen = tmp_path / "sensor-args"
    sensor = tmp_path / "sensor"
    sensor.write_text('#!/bin/bash\necho "$*" > %s\n' % seen)
    sensor.chmod(sensor.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FIRE_SENSOR_CMD", str(sensor))
    Path(str(lab["log"]) + ".running").write_text("")
    assert ft.main(["live", "--fire", "--sensor", "kernel"]) == 1
    time.sleep(0.3)
    assert not seen.exists()


def test_fire_after_the_start_time_does_nothing(lab, monkeypatch, capsys):
    before = lab["plan"].read_text()
    monkeypatch.setenv("FIRE_NOW", "12:21:00")
    assert ft.main(["live", "--fire"]) == 1
    assert "already passed today" in capsys.readouterr().out
    assert calls(lab) == [] and lab["plan"].read_text() == before
    monkeypatch.setenv("FIRE_NOW", "08:44:59.000")
    assert ft.main(["live", "--fire"]) == 1
    assert calls(lab) == []


# ------------------------------------------------------------------ OMS create times and scouts
def history(root, date, rows):
    """rows: (order_id, create_rel_ms, error)."""
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    (logs / f"oms-history-{date}.jsonl").write_text("".join(
        json.dumps({"order_id": oid, "create_rel_ms": rel, "error": err, "acct": "A1"}) + "\n" for oid, rel, err in rows))


def shot_id(date, rel, cls, oid):
    return dict(shot(date, rel, cls), order_id=oid)


@pytest.fixture
def created(lab):
    """The lab's two days again, now with order ids and the OMS stamp of every shot.

    2026-11-10 (offset +2): sent -107 -> stamped +40 (rejected); sent -81 -> stamped +105 (accepted)
    2026-11-11 (offset -4): sent -76 -> stamped +50 (rejected); sent -69 -> stamped +72.5 (accepted)
    """
    root = lab["root"]
    report(root, "2026-11-10", "A1", 2.0, [shot_id("2026-11-10", -421, "11000", "a"), shot_id("2026-11-10", -81, "ok", "b")])
    report(root, "2026-11-10", "A2", 2.0, [shot_id("2026-11-10", -447, "11000", "c"), shot_id("2026-11-10", -107, "11000", "d")])
    report(root, "2026-11-11", "A1", -4.0, [shot_id("2026-11-11", -416, "11000", "e"), shot_id("2026-11-11", -76, "11000", "f"),
                                            shot_id("2026-11-11", 264, "ok", "g")])
    report(root, "2026-11-11", "A2", -4.0, [shot_id("2026-11-11", -409, "11000", "h"), shot_id("2026-11-11", -69, "ok", "i")])
    history(root, "2026-11-10", [("a", -360.0, "11000"), ("b", 105.0, ""), ("c", -390.0, "11000"), ("d", 40.0, "11000")])
    history(root, "2026-11-11", [("e", -360.0, "11000"), ("f", 50.0, "11000"), ("g", 450.0, ""), ("h", -350.0, "11000"),
                                 ("i", 72.5, "")])
    return lab


def test_each_shot_gets_its_oms_stamp(created):
    days = ft.load_days(created["root"], GATE)
    stamps = {s["order_id"]: s["create"] for s in days["2026-11-11"]["shots"]}
    assert stamps == {"e": -360.0, "f": 50.0, "g": 450.0, "h": -350.0, "i": 72.5}


def test_a_stamp_that_is_not_the_oms_create_time_is_not_used(created):
    history(created["root"], "2026-11-11", [("f", 421441.5, "13021"), ("i", 72.5, ""), ("e", 9000.0, "11000")])
    days = ft.load_days(created["root"], GATE)
    stamps = {s["order_id"]: s["create"] for s in days["2026-11-11"]["shots"]}
    assert stamps["f"] is None and stamps["e"] is None and stamps["i"] == 72.5


def test_day_boundary_from_create_times(created):
    days = ft.load_days(created["root"], GATE)
    # 2026-11-11, broker clock = ours - 4, target +75, slope 2.5:
    #   f: -80 + (75 - 50) / 2.5 = -70      i: -73 + (75 - 72.5) / 2.5 = -72   (i is nearer the target, it wins)
    got = ft.day_create_boundary(days["2026-11-11"], 75.0, 2.5)
    assert got["n"] == 2 and got["b"] == pytest.approx(-72.0) and (got["lo"], got["hi"]) == (pytest.approx(-72.0), pytest.approx(-70.0))
    # shots stamped far from the target (the probes at -360, the late one at +450) say nothing
    assert ft.day_create_boundary({"shots": [{"brk": -400.0, "create": -360.0}]}, 75.0, 2.5) is None


def test_newest_day_counts_most(created):
    days = ft.load_days(created["root"], GATE)
    # 2026-11-10, broker = ours + 2:  d: -105 + 35 / 2.5 = -91   b: -79 - 30 / 2.5 = -91
    est = ft.estimate_create_boundary(days, ["2026-11-10", "2026-11-11"], 75.0, 2.5)
    assert est["per_day"][0][1]["b"] == pytest.approx(-91.0)
    assert est["zero"] == pytest.approx((-72.0 + 0.3 * -91.0) / 1.3)
    assert est["newest"] == "2026-11-11" and est["points"] == 4


def test_live_uses_create_times_when_there_are_any(created, capsys):
    assert ft.main(["live", "--write"]) == 0
    out = capsys.readouterr().out
    assert "from OMS create times" in out and "should be stamped +75 ms" in out
    # zero -76.38, first +2, offset -6.0 -> first key -68.38 ours -> 59.932 -> start 59.252
    assert starts_of(created["plan"]) == {"A2": "08:44:59.252", "A1": "08:44:59.254", "A4": "08:44:59.256"}
    line = json.loads((created["root"] / "logs" / "fire-time-2026-11-14.log").read_text().splitlines()[-1])
    assert line["method"] == "create" and line["zero"] == pytest.approx(-76.38)
    assert "OMS create target +75" in created["plan"].read_text()


def test_target_create_moves_the_ladder(created):
    assert ft.main(["live", "--write", "--target-create", "85"]) == 0      # 10 ms later stamp = 4 ms later send
    assert starts_of(created["plan"]) == {"A2": "08:44:59.256", "A1": "08:44:59.258", "A4": "08:44:59.260"}


def test_boundary_sends_ignores_the_create_times(created, capsys):
    assert ft.main(["live", "--write", "--boundary", "sends"]) == 0
    assert starts_of(created["plan"]) == {"A2": "08:44:59.248", "A1": "08:44:59.250", "A4": "08:44:59.252"}
    assert "from OMS create times" not in capsys.readouterr().out


def test_boundary_create_without_history_leaves_the_plan_alone(lab, capsys):
    before = lab["plan"].read_text()
    assert ft.main(["live", "--write", "--boundary", "create"]) == 1
    assert lab["plan"].read_text() == before
    assert "oms-history.py pull" in capsys.readouterr().out


def test_live_warns_when_the_last_fire_day_has_no_create_times(created, capsys):
    (created["root"] / "logs" / "oms-history-2026-11-11.jsonl").unlink()
    assert ft.main(["live"]) == 0
    assert "no OMS create times for 2026-11-11" in capsys.readouterr().out


def test_learn_shows_the_create_boundary(created, capsys):
    assert ft.main(["learn"]) == 0
    out = capsys.readouterr().out
    assert "2026-11-11    -72.0   (2 shots" in out
    assert "ladder zero from these: -76.4 ms" in out


def test_scouts_leave_the_ladder_and_get_their_own_time(created, capsys):
    assert ft.main(["live", "--write", "--boundary", "sends", "--scouts", "A1:-300"]) == 0
    out = capsys.readouterr().out
    # ladder: A2 then A4 (2 ms apart). scout A1: shot 2 at -300 broker = -294 ours -> 59.706, start 340 earlier
    assert starts_of(created["plan"]) == {"A2": "08:44:59.248", "A4": "08:44:59.250", "A1": "08:44:59.366"}
    assert "scouts: shot 2" in out and "+40 ms" in out
    assert "; scouts A1 -300" in created["plan"].read_text()
    line = json.loads((created["root"] / "logs" / "fire-time-2026-11-14.log").read_text().splitlines()[-1])
    assert line["scouts"] == {"A1": -300.0}


@pytest.mark.parametrize("bad", ["A9:-300", "A1", "A1:-50", "A1:-700", "A1:-300,A1:-200", "A1:-300,A2:-250,A4:-200"])
def test_bad_scouts_change_nothing(created, bad, capsys):
    before = created["plan"].read_text()
    assert ft.main(["live", "--write", "--scouts", bad]) == 2
    assert created["plan"].read_text() == before
    assert "--scouts" in capsys.readouterr().out


# ------------------------------------------------------------------ sym lines
MULTI = """\
# header
isin    = IRO1TEST0001
symbol  = تست
leg_mode = rotate
spacing = 340     # ms between shots

sym IRO3AWRZ0001  آب     max
sym IRO5MYKT0001  مایکت  2500   # default

A1    08:44:59.240
  sym IRO1KVAN0001\tکاوان\t500
A2    08:44:59.239   08:45:00.400   # with an end
oops this line is unknown
"""


def test_sym_lines_round_trip_keeps_their_bytes(tmp_path):
    path = tmp_path / "plan.conf"
    path.write_text(MULTI, encoding="utf-8")
    plan = ft.read_plan(path)
    assert [a["id"] for a in plan["accounts"]] == ["A1", "A2"]
    assert [(leg["isin"], leg["symbol"], leg["qty"]) for leg in plan["default_legs"]] == [
        ("IRO3AWRZ0001", "آب", "max"),
        ("IRO5MYKT0001", "مایکت", "2500"),
    ]
    assert plan["accounts"][0]["legs"][0] == {
        "isin": "IRO1KVAN0001", "symbol": "کاوان", "qty": "500", "line": 11,
    }
    assert "legs" not in plan["accounts"][1]
    assert plan["settings"]["leg_mode"] == "rotate"
    assert plan["accounts"][1]["end"] == ft.tod_ms("08:45:00.400")
    before = path.read_text(encoding="utf-8")
    starts = {"A1": ft.tod_ms("08:44:59.260"), "A2": ft.tod_ms("08:44:59.249")}
    ft.write_plan(path, plan, starts, "sym note")
    after = path.read_text(encoding="utf-8")
    for line in (
        "leg_mode = rotate\n",
        "sym IRO3AWRZ0001  آب     max\n",
        "sym IRO5MYKT0001  مایکت  2500   # default\n",
        "  sym IRO1KVAN0001\tکاوان\t500\n",
        "oops this line is unknown\n",
        "spacing = 340     # ms between shots\n",
    ):
        assert line in after
    assert "A1    08:44:59.260\n" in after
    assert "A2    08:44:59.249   08:45:00.410   # with an end\n" in after
    assert after.count(ft.NOTE_PREFIX) == 1
    # sym lines were not rewritten; only the note and the two times differ
    kept = [ln for ln in before.split("\n") if not ln.startswith("A1") and not ln.startswith("A2")]
    written = [ln for ln in after.split("\n") if not ln.startswith(ft.NOTE_PREFIX)
               and not ln.startswith("A1") and not ln.startswith("A2")]
    assert written == kept


def test_production_plan_reads_as_legacy_and_rewrite_keeps_every_line(tmp_path):
    src = ROOT / "fire-plan.conf"
    original = src.read_text(encoding="utf-8")
    path = tmp_path / "fire-plan.conf"
    path.write_text(original, encoding="utf-8")
    plan = ft.read_plan(path)
    assert plan["default_legs"] == []
    assert all("legs" not in acc for acc in plan["accounts"])
    assert [acc["id"] for acc in plan["accounts"]][0] == "A9"
    assert len(plan["accounts"]) == 20
    assert plan["settings"]["isin"] == "IRO3AWRZ0001"
    starts = {acc["id"]: acc["start"] for acc in plan["accounts"]}
    ft.write_plan(path, plan, starts, "same times")
    body = [ln for ln in path.read_text(encoding="utf-8").split("\n") if not ln.startswith(ft.NOTE_PREFIX)]
    assert body == original.split("\n")
    assert src.read_text(encoding="utf-8") == original


def test_malformed_sym_is_an_error_and_other_unknown_lines_stay_ignored(tmp_path):
    path = tmp_path / "plan.conf"
    path.write_text("isin = IRO1TEST0001\nsymbol = تست\nhello there\nA1 08:44:59.100\n", encoding="utf-8")
    plan = ft.read_plan(path)
    assert [a["id"] for a in plan["accounts"]] == ["A1"]
    path.write_text("sym only-one\nA1 08:44:59.100\nisin = IRO1TEST0001\nsymbol = تست\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"line 1:.*sym line wants"):
        ft.read_plan(path)
    path.write_text("# sym this is a comment\nA1 08:44:59.100\nisin = IRO1TEST0001\nsymbol = x\n", encoding="utf-8")
    assert ft.read_plan(path)["default_legs"] == []


def test_sym_list_limits_leg_mode_and_slot_refusal(tmp_path):
    path = tmp_path / "plan.conf"

    def write(text):
        path.write_text(text, encoding="utf-8")

    write(
        "sym IRO3AWRZ0001 آب 1\n"
        "sym IRO5MYKT0001 مایکت 1\n"
        "sym IRO1KVAN0001 کاوان 1\n"
        "sym IRO1TEST0001 تست 1\n"
        "A1 08:44:59.100\n"
    )
    with pytest.raises(ValueError, match=r"line 4: default symbol list: has more than 3 symbols"):
        ft.read_plan(path)

    write("A1 08:44:59.100\nsym IRO3AWRZ0001 آب 1\nsym IRO3AWRZ0001 آب 2\n")
    with pytest.raises(ValueError, match=r"line 3: A1: lists ISIN IRO3AWRZ0001 twice"):
        ft.read_plan(path)

    write("A1 08:44:59.100\nsym NOTANISIN آب 10\n")
    with pytest.raises(ValueError, match=r"line 2: A1: bad ISIN"):
        ft.read_plan(path)

    write("A1 08:44:59.100\nsym IRO3AWRZ0001 آب 0\n")
    with pytest.raises(ValueError, match=r"line 2: A1: bad qty '0'"):
        ft.read_plan(path)

    write("A1 08:44:59.100\nsym IRO3AWRZ0001 آب:x 10\n")
    with pytest.raises(ValueError, match=r"cannot contain|without ':'"):
        ft.read_plan(path)

    write("leg_mode = sideways\nisin = IRO1TEST0001\nsymbol = x\nA1 08:44:59.100\n")
    with pytest.raises(ValueError, match=r"leg_mode must be all or rotate"):
        ft.read_plan(path)

    write("A1 08:44:59.100\nsym IRO3AWRZ0001 آب max\nA2 08:44:59.200\n")
    with pytest.raises(ValueError, match=r"line \d+: A2 has no symbol"):
        ft.read_plan(path)

    write("A1-AB A1 IRO3AWRZ0001 آب 500 08:44:59.096\n")
    with pytest.raises(ValueError, match=(
        "refusing slot lines such as A12-AB; "
        "the morning plan must be legacy lines like 'A1 08:44:59.096' only"
    )):
        ft.read_plan(path)

    # A slot-shaped line is refused even when its first token is sym.
    write("sym A1 IRO3AWRZ0001 آب 500 08:44:59.096\n")
    with pytest.raises(ValueError, match="refusing slot lines such as A12-AB"):
        ft.read_plan(path)

    write("sym IRO3AWRZ0001 آب max\nA1 08:44:59.100\nA2 08:44:59.110\n")
    plan = ft.read_plan(path)
    assert "legs" not in plan["accounts"][0] and "legs" not in plan["accounts"][1]
    assert plan["default_legs"][0]["qty"] == "max"


def _leg_shot(date, rel, cls, leg, isin, index=0):
    sent = ft.gate_epoch_ms(date, GATE) + rel
    return {
        "index": index, "class": cls, "sent_ms": sent, "response_ms": sent + 40,
        "leg": leg, "isin": isin, "symbol": "S%d" % leg, "order_id": "o-%s-%s" % (leg, rel),
    }


def test_multi_symbol_boundary_uses_only_leg_0(tmp_path, monkeypatch, capsys):
    """Leg 1 opening earlier must not move the ladder. A report without legs is unchanged."""
    root = tmp_path / "repo"
    (root / "reports" / "A1").mkdir(parents=True)
    (root / "reports" / "A2").mkdir(parents=True)
    date = "2026-11-20"
    gate = ft.gate_epoch_ms(date, GATE)
    multi = {
        "raw_offset_ms": 0.0,
        "size_read_mode": "warm",
        "extra_sits": [{"ignored": True}],
        "double_sit_legs": [1],
        "legs": [
            {"leg": 0, "isin": "IRO1LEG00001", "symbol": "AAA", "qty": 10, "outcome": "sit"},
            {"leg": 1, "isin": "IRO1LEG00002", "symbol": "BBB", "qty": 10, "outcome": "sit"},
        ],
        "shots": [
            _leg_shot(date, -120, "11000", 0, "IRO1LEG00001"),
            _leg_shot(date, -80, "ok", 0, "IRO1LEG00001", index=1),
            # Earlier accept on leg 1 would become the day's first accept if it were pooled.
            _leg_shot(date, -200, "ok", 1, "IRO1LEG00002"),
            {"index": 2, "class": "held", "leg": 0, "isin": "IRO1LEG00001", "symbol": "AAA",
             "scheduled_ms": gate - 50},
        ],
        "sits": [
            {"index": 1, "leg": 0, "isin": "IRO1LEG00001", "symbol": "AAA", "qty": 10,
             "sent_ms": gate - 80, "rank": 4, "order_id": "o-0--80"},
            {"index": 0, "leg": 1, "isin": "IRO1LEG00002", "symbol": "BBB", "qty": 10,
             "sent_ms": gate - 200, "rank": 1, "order_id": "o-1--200"},
        ],
    }
    (root / "reports" / "A1" / f"fire-{date}.json").write_text(json.dumps(multi))
    # No legs: both shots count, same as before this rule.
    report(root, date, "A2", 0.0, [shot(date, -90, "11000"), shot(date, -70, "ok")])
    monkeypatch.setenv("FIRE_ROOT", str(root))
    days = ft.load_days(root, GATE)
    rels = sorted((s["class"], s["rel"], s["acct"]) for s in days[date]["shots"])
    assert ("ok", -200, "A1") not in rels
    assert ("11000", -120, "A1") in rels and ("ok", -80, "A1") in rels
    assert ("11000", -90, "A2") in rels and ("ok", -70, "A2") in rels
    # Last rejected is A2 at -90 (later than leg 0's -120). First accepted is leg 0 at -80,
    # not A2's -70 and not leg 1's -200.
    assert ft.day_bracket(days[date]) == (-90.0, -80.0)
    assert [s["rank"] for s in days[date]["sits"]] == [4]
    assert any("multi-symbol report: boundary from leg 0 IRO1LEG00001" in n
               for n in days[date]["boundary_notes"])
    assert ft.main(["learn", "--days", "3"]) == 0
    out = capsys.readouterr().out
    assert "multi-symbol report: boundary from leg 0 IRO1LEG00001" in out


def test_report_without_legs_keeps_every_near_gate_shot(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    date = "2026-11-21"
    report(root, date, "A1", 1.5, [shot(date, -100, "11000"), shot(date, -60, "ok")])
    monkeypatch.setenv("FIRE_ROOT", str(root))
    days = ft.load_days(root, GATE)
    assert sorted(s["rel"] for s in days[date]["shots"]) == [-100, -60]
    assert days[date]["boundary_notes"] == []
    assert ft.day_bracket(days[date]) == (-98.5, -58.5)
