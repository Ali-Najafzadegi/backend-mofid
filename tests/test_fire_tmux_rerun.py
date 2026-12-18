"""Rerun safety, per-leg status, and sym-list warnings for scripts/fire-tmux.sh.

`one` is only invoked with `--dry`, which prints the argv and does not fire.
check uses a fake engine whose only subcommand is `sync`. FIRE_ROOT points at
the temp tree, so reports and logs stay out of the repo.
"""

from __future__ import annotations

import os
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NEW = ROOT / "scripts" / "fire-tmux.sh"
BACKUP = Path("/root/sarkhati-backup-pre-multisym-20261201/scripts/fire-tmux.sh")
PROD = ROOT / "fire-plan.conf"
TEHRAN = timezone(timedelta(hours=3, minutes=30))

HELP = """\
Usage: sarkhati-fire-engine fire
      --isin <ISIN>
      --symbol <SYMBOL>
      --late-limit-ms <MS>
      --io-cpus <LIST>
      --pump <MODE>
      --leg <ISIN>:<SYMBOL>:<QTY>
      --leg-mode <all|rotate>
"""

A = ("IRO3AWRZ0001", "آب")
K = ("IRO1KVAN0001", "کاوان")
M = ("IRO5MYKT0001", "مایکت")
MAX_WARN = (
    "max takes all remaining cash unless the broker's max order volume caps it; "
    "later symbols may get nothing"
)


def tehran_day() -> str:
    return datetime.now(TEHRAN).strftime("%Y-%m-%d")


def future_start() -> str:
    start = datetime.now(TEHRAN) + timedelta(minutes=90)
    if start.date() != datetime.now(TEHRAN).date():
        pytest.skip("too close to midnight for a same-day burst")
    return start.strftime("%H:%M:%S.") + f"{start.microsecond // 1000:03d}"


def write_engine(path: Path) -> None:
    path.write_text(
        "#!/bin/bash\n"
        "printf '%s\\n' \"$*\" >> \"${CANARY_LOG:-/dev/null}\"\n"
        "if [ \"$1\" = sync ]; then echo 'A1 env=x token=ok'; exit 0; fi\n"
        "exit 99\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def env_for(root: Path, help_path: Path, canary: Path) -> dict:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TZ": "Asia/Tehran",
        "FIRE_ROOT": str(root),
        "FIRE_NPROC": "24",
        "FIRE_HELP_FILE": str(help_path),
        "CANARY_LOG": str(canary),
    }


def plan_text(bin_path: Path, accts: Path, start: str, *, syms: bool, extra: str = "") -> str:
    body = [
        f"bin = {bin_path}",
        f"accounts_dir = {accts}",
        "orders = 1",
        "conns = 4",
        "spare = 1",
        "spacing = 340",
        "window = 1120",
        "isin = IRO3AWRZ0001",
        "symbol = آب",
    ]
    if extra:
        body.append(extra)
    if syms:
        body += [
            "sym IRO3AWRZ0001 آب 50000",
            "sym IRO1KVAN0001 کاوان 1000",
            "sym IRO5MYKT0001 مایکت 2500",
        ]
    body.append(f"A1 {start}")
    body.append("")
    return "\n".join(body)


def write_report(root: Path, name: str, doc: dict) -> Path:
    import json
    day = tehran_day()
    directory = root / "reports" / "A1"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name.format(day=day)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def report_doc(rows: list[dict], sits=None, outcome=None) -> dict:
    if outcome is None:
        outcome = "sit" if any(r["outcome"] == "sit" for r in rows) or sits else "window_end"
    return {"outcome": outcome, "legs": rows, "sits": sits or []}


def row(isin, symbol, outcome, stop=None, dropped=None) -> dict:
    return {
        "isin": isin,
        "symbol": symbol,
        "outcome": outcome,
        "stop_reason": stop,
        "dropped_reason": dropped,
        "qty": 10 if outcome == "sit" else 0,
        "ok_count": 1 if outcome == "sit" else 0,
    }


def run(script: Path, root: Path, plan: Path, args: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(script), "-f", str(plan), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def legs_of(argv_line: str) -> list[str]:
    parts = argv_line.split()
    out = []
    for i, part in enumerate(parts):
        if part == "--leg" and i + 1 < len(parts):
            out.append(parts[i + 1])
    return out


def prepare(tmp: Path, *, syms: bool, extra: str = "", start: str | None = None):
    root = tmp / "root"
    root.mkdir(parents=True)
    accts = tmp / "accts" / "A1"
    accts.mkdir(parents=True)
    (accts / ".env").write_text("x=1\n", encoding="utf-8")
    (accts / "token-cache").write_text("{}\n", encoding="utf-8")
    engine = tmp / "engine"
    write_engine(engine)
    help_path = tmp / "help.txt"
    help_path.write_text(HELP, encoding="utf-8")
    canary = tmp / "canary.log"
    plan = tmp / "plan.conf"
    plan.write_text(
        plan_text(engine, tmp / "accts", start or future_start(), syms=syms, extra=extra),
        encoding="utf-8",
    )
    return root, plan, env_for(root, help_path, canary), canary


def test_all_sat_refuses_check_and_again(tmp_path):
    root, plan, env, canary = prepare(tmp_path, syms=True)
    write_report(root, "fire-{day}.json", report_doc([
        row(*A, "sit", stop="sits"),
        row(*K, "sit", stop="sits"),
        row(*M, "sit", stop="sits"),
    ]))
    check = run(NEW, root, plan, ["check"], env)
    assert check.returncode != 0
    assert (
        "PROBLEM: already sat every symbol today "
        "(IRO3AWRZ0001 آب, IRO1KVAN0001 کاوان, IRO5MYKT0001 مایکت)"
    ) in check.stdout
    assert "fires anyway" not in check.stdout

    again = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert again.returncode != 0
    assert "Nothing left to fire" in again.stderr
    assert "argv=" not in again.stdout
    assert canary.read_text(encoding="utf-8").strip().startswith("sync ")
    assert all(not line.startswith("fire") for line in canary.read_text(encoding="utf-8").splitlines())

    plain = run(NEW, root, plan, ["one", "--dry", "A1"], env)
    assert plain.returncode != 0
    assert "Nothing left to fire" in plain.stderr
    assert "argv=" not in plain.stdout


def test_some_sat_again_keeps_remaining_legs_in_order(tmp_path):
    root, plan, env, _canary = prepare(tmp_path, syms=True)
    # Canonical run did not sit. An earlier run today, kept as .prev, did.
    write_report(root, "fire-{day}.json", report_doc([
        row(*A, "window_end", stop="window_end"),
        row(*K, "hard", stop="hard"),
        row(*M, "window_end", stop="window_end"),
    ], outcome="window_end"))
    write_report(root, "fire-{day}.json.prev-120000", report_doc(
        [row(*A, "hard", stop="hard"), row(*K, "window_end"), row(*M, "window_end")],
        sits=[{"isin": A[0], "symbol": A[1], "qty": 10, "leg": 0}],
        outcome="sit",
    ))
    before = (root / "reports" / "A1" / f"fire-{tehran_day()}.json").read_bytes()

    check = run(NEW, root, plan, ["check"], env)
    assert check.returncode != 0
    assert (
        "PROBLEM: already sat IRO3AWRZ0001 آب; not yet IRO1KVAN0001 کاوان, "
        "IRO5MYKT0001 مایکت (one A1 --again will fire only the remaining symbols)"
    ) in check.stdout

    layout = run(NEW, root, plan, ["layout"], env)
    assert layout.returncode == 0, layout.stderr
    laid = next(ln for ln in layout.stdout.splitlines() if ln.startswith("ord="))
    assert legs_of(laid) == [
        "IRO3AWRZ0001:آب:50000",
        "IRO1KVAN0001:کاوان:1000",
        "IRO5MYKT0001:مایکت:2500",
    ]

    dry = run(NEW, root, plan, ["one", "--dry", "A1", "--again"], env)
    assert dry.returncode == 0, dry.stderr
    assert dry.stdout.splitlines()[0] == (
        "A1: skipping IRO3AWRZ0001 آب (sat today), firing 2 remaining"
    )
    assert legs_of(dry.stdout) == [
        "IRO1KVAN0001:کاوان:1000",
        "IRO5MYKT0001:مایکت:2500",
    ]
    assert "IRO3AWRZ0001:آب:50000" not in dry.stdout
    assert "--isin" not in dry.stdout
    assert (root / "reports" / "A1" / f"fire-{tehran_day()}.json").read_bytes() == before
    assert list((root / "logs").glob("**/*")) == [] if (root / "logs").exists() else True

    blocked = run(NEW, root, plan, ["one", "A1", "--dry"], env)
    assert blocked.returncode != 0
    assert "To fire only the remaining symbols:" in blocked.stderr
    assert "one A1 --again" in blocked.stderr
    assert "argv=" not in blocked.stdout


def test_none_sat_fires_every_leg(tmp_path):
    root, plan, env, canary = prepare(tmp_path, syms=True)
    write_report(root, "fire-{day}.json", report_doc([
        row(*A, "window_end", stop="window_end"),
        row(*K, "hard", stop="hard"),
        row(*M, "dropped", dropped="zero quantity"),
    ], outcome="window_end"))
    check = run(NEW, root, plan, ["check"], env)
    assert check.returncode == 0, check.stderr + check.stdout
    assert "already sat" not in check.stdout
    assert "OK: 1 slot(s) ready" in check.stdout

    dry = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert dry.returncode == 0, dry.stderr
    assert "skipping" not in dry.stdout
    assert legs_of(dry.stdout) == [
        "IRO3AWRZ0001:آب:50000",
        "IRO1KVAN0001:کاوان:1000",
        "IRO5MYKT0001:مایکت:2500",
    ]
    assert all(not line.startswith("fire") for line in canary.read_text(encoding="utf-8").splitlines())


def test_unparsable_report_refuses_instead_of_firing_all(tmp_path):
    root, plan, env, _canary = prepare(tmp_path, syms=True)
    day = tehran_day()
    directory = root / "reports" / "A1"
    directory.mkdir(parents=True)
    bad = directory / f"fire-{day}.json"
    bad.write_text("{", encoding="utf-8")
    # A good earlier file must not override a file we cannot read.
    write_report(root, "fire-{day}.json.prev-120000", report_doc([
        row(*A, "window_end"), row(*K, "window_end"), row(*M, "window_end"),
    ], outcome="window_end"))

    check = run(NEW, root, plan, ["check"], env)
    assert check.returncode != 0
    assert "cannot read today's report" in check.stdout
    assert "refusing to fire" in check.stdout
    assert "OK:" not in check.stdout

    dry = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert dry.returncode != 0
    assert "refusing to fire" in dry.stderr
    assert "argv=" not in dry.stdout
    assert "--leg" not in dry.stdout

    bare = directory / f"fire-{day}.json"
    bare.write_text('{"outcome": "sit"}', encoding="utf-8")
    unnamed = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert unnamed.returncode != 0
    assert "refusing to fire" in unnamed.stderr
    assert "argv=" not in unnamed.stdout


def test_legacy_sit_matches_backup_and_again_keeps_isin(tmp_path):
    assert BACKUP.is_file()
    root, plan, env, _canary = prepare(tmp_path, syms=False)
    write_report(root, "fire-{day}.json", {"outcome": "sit", "stop_reason": "sits"})
    log_dir = root / "logs" / "A1"
    log_dir.mkdir(parents=True)
    (log_dir / f"fire-{tehran_day()}.log").write_text(
        "sit order_id=1 shot=0 scheduled_ms=1 sent_ms=1 response_ms=1 qty=10\n"
        "sit order_id=2 shot=1 scheduled_ms=2 sent_ms=2 response_ms=2 qty=99\n"
        "rank order_id=1 rank=2 volume_ahead=50\n",
        encoding="utf-8",
    )

    def same_second(args: list[str]):
        import threading
        last = None
        for _ in range(6):
            frac = time.time() % 1
            if frac > 0.05:
                time.sleep(1.02 - frac)
            box = {}

            def go(which, script):
                box[which] = run(script, root, plan, args, env)

            threads = [
                threading.Thread(target=go, args=("old", BACKUP)),
                threading.Thread(target=go, args=("new", NEW)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            old, new = box["old"], box["new"]
            last = (old, new)
            if (
                old.returncode == new.returncode
                and old.stdout == new.stdout
                and old.stderr == new.stderr
            ):
                return old, new
        return last

    old_check, new_check = same_second(["check"])
    assert new_check.stdout == old_check.stdout
    assert new_check.stderr == old_check.stderr
    assert new_check.returncode == old_check.returncode != 0
    assert "PROBLEM: already sat an order today (one A1 --again fires anyway)" in new_check.stdout
    assert "every symbol" not in new_check.stdout
    assert "warning:" not in new_check.stdout

    old_status, new_status = same_second(["status"])
    assert new_status.stdout == old_status.stdout, (old_status.stdout, new_status.stdout)
    assert new_status.stderr == old_status.stderr
    assert "qty=10" in new_status.stdout
    assert "qty=99" not in new_status.stdout
    assert "rank=2" in new_status.stdout
    assert "symbols:" not in new_status.stdout

    blocked = run(NEW, root, plan, ["one", "A1", "--dry"], env)
    assert blocked.returncode != 0
    assert "already sat an order today. To fire again:" in blocked.stderr
    assert "--again" in blocked.stderr
    assert "argv=" not in blocked.stdout

    layout = run(NEW, root, plan, ["layout"], env)
    again = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert again.returncode == 0, again.stderr
    laid = next(ln for ln in layout.stdout.splitlines() if "argv=" in ln)
    argv = again.stdout.strip().split("argv=", 1)[1]
    assert argv == laid.split("argv=", 1)[1]
    assert "--isin" in argv and "--leg" not in argv.split()


def test_status_lists_every_sit_and_each_leg_outcome(tmp_path):
    root, plan, env, _canary = prepare(tmp_path, syms=True)
    write_report(root, "fire-{day}.json", report_doc([
        row(*A, "sit", stop="sits"),
        row(*K, "window_end", stop="13021"),
        row(*M, "dropped", dropped="order value below min"),
    ]))
    log_dir = root / "logs" / "A1"
    log_dir.mkdir(parents=True)
    (log_dir / f"fire-{tehran_day()}.log").write_text(
        "sit order_id=1 shot=0 scheduled_ms=1 sent_ms=1 response_ms=1 qty=10 "
        "leg=0 isin=IRO3AWRZ0001 symbol=آب\n"
        "sit order_id=2 shot=1 scheduled_ms=2 sent_ms=2 response_ms=2 qty=20 "
        "leg=0 isin=IRO3AWRZ0001 symbol=آب\n"
        "rank order_id=1 rank=4 volume_ahead=10 leg=0 isin=IRO3AWRZ0001 symbol=آب\n",
        encoding="utf-8",
    )
    status = run(NEW, root, plan, ["status"], env)
    assert status.returncode == 0, status.stderr
    assert (
        "آب sit rank=4 | کاوان 13021/window_end | مایکت dropped (order value below min)"
    ) in status.stdout
    sit_lines = [ln for ln in status.stdout.splitlines() if ln.startswith("  sit ")]
    assert len(sit_lines) == 2
    assert all("symbol=آب" in ln for ln in sit_lines)
    assert "qty=10" in sit_lines[0] and "qty=20" in sit_lines[1]


def test_warnings_for_max_rotate_and_saturated(tmp_path):
    root, plan, env, _canary = prepare(
        tmp_path,
        syms=False,
        extra="\n".join([
            "leg_mode = rotate",
            "conns = 1",
            "window = 400",
            "spacing = 340",
            "sym IRO3AWRZ0001 آب max",
            "sym IRO1KVAN0001 کاوان 2",
            "sym IRO5MYKT0001 مایکت 3",
        ]),
    )
    # prepare(syms=False) still emits isin/symbol. extra adds the list. Good.
    for cmd in ("layout", "check"):
        done = run(NEW, root, plan, [cmd], env)
        assert done.returncode == 0, done.stderr + done.stdout
        text = done.stdout
        assert f"warning: A1 آب: {MAX_WARN}" in text
        assert (
            "warning: A1 leg_mode rotate has 2 deadlines for 3 symbols: "
            "آب 1, کاوان 1, مایکت 0"
        ) in text
        assert (
            "warning: A1 3 symbols x 2 deadlines = 6 streams > "
            "1 connections x max-inflight 4 = 4; orders may be saturated"
        ) in text

    # A last-leg max, all mode, and enough inflight stay quiet.
    quiet_root, quiet_plan, quiet_env, _ = prepare(
        tmp_path / "quiet",
        syms=False,
        extra="\n".join([
            "leg_mode = all",
            "sym IRO3AWRZ0001 آب 1",
            "sym IRO1KVAN0001 کاوان 2",
            "sym IRO5MYKT0001 مایکت max",
        ]),
    )
    quiet = run(NEW, quiet_root, quiet_plan, ["layout"], quiet_env)
    assert quiet.returncode == 0, quiet.stderr
    assert "warning:" not in quiet.stdout

    # extra --max-inflight raises the cap the engine would use.
    capped_root, capped_plan, capped_env, _ = prepare(
        tmp_path / "cap",
        syms=False,
        extra="\n".join([
            "conns = 1",
            "window = 400",
            "extra = --max-inflight 100",
            "sym IRO3AWRZ0001 آب 1",
            "sym IRO1KVAN0001 کاوان 2",
            "sym IRO5MYKT0001 مایکت 3",
        ]),
    )
    capped = run(NEW, capped_root, capped_plan, ["layout"], capped_env)
    assert capped.returncode == 0, capped.stderr
    assert "saturated" not in capped.stdout


def test_production_plan_check_and_status_match_backup(tmp_path):
    """Account lines from today's plan. bin and accounts_dir point at fakes.

    check runs sync, so this is not pointed at /root/accts or the real engine.
    """
    assert BACKUP.is_file()
    original = PROD.read_bytes()
    root = tmp_path / "root"
    root.mkdir()
    accts = tmp_path / "accts"
    accts.mkdir()
    engine = tmp_path / "engine"
    write_engine(engine)
    help_path = tmp_path / "help.txt"
    help_path.write_text(HELP, encoding="utf-8")
    plan = tmp_path / "fire-plan.conf"
    plan.write_text(
        f"bin = {engine}\naccounts_dir = {accts}\n" + PROD.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    env = env_for(root, help_path, tmp_path / "canary.log")

    def same_second(args: list[str]):
        import threading
        last = None
        for _ in range(6):
            frac = time.time() % 1
            if frac > 0.05:
                time.sleep(1.02 - frac)
            box = {}

            def go(which, script):
                box[which] = run(script, root, plan, args, env)

            threads = [
                threading.Thread(target=go, args=("old", BACKUP)),
                threading.Thread(target=go, args=("new", NEW)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            old, new = box["old"], box["new"]
            last = (old, new)
            if (
                old.returncode == new.returncode
                and old.stdout == new.stdout
                and old.stderr == new.stderr
            ):
                return new
        old, new = last
        assert new.returncode == old.returncode
        assert new.stdout == old.stdout
        assert new.stderr == old.stderr
        return new

    status = same_second(["status"])
    assert "not started" in status.stdout
    assert "symbols:" not in status.stdout
    assert "--leg" not in status.stdout
    check = same_second(["check"])
    assert "already sat" not in check.stdout
    assert "warning:" not in check.stdout
    layout_old = run(BACKUP, root, plan, ["layout"], env)
    layout_new = run(NEW, root, plan, ["layout"], env)
    assert layout_new.returncode == 0, layout_new.stderr
    assert layout_new.stdout == layout_old.stdout
    assert layout_new.stderr == layout_old.stderr
    assert "--leg" not in layout_new.stdout
    assert PROD.read_bytes() == original


HELP_HOLD = HELP + "      --leg-hold-inflight\n      --leg-hold-max-ms <MS>\n"


def test_leg_hold_flags_only_for_sym_accounts_when_set(tmp_path):
    root, plan, env, _canary = prepare(
        tmp_path,
        syms=False,
        extra="\n".join([
            "leg_hold = on",
            "leg_hold_max = 700",
            "A2 23:10:00.000",
            "  sym IRO1KVAN0001 کاوان 5",
        ]),
    )
    # prepare() already wrote A1 with the global symbol and no sym list.
    env["FIRE_HELP_FILE"] = str(tmp_path / "help-hold.txt")
    (tmp_path / "help-hold.txt").write_text(HELP_HOLD, encoding="utf-8")
    # The start written by prepare is in the future; A2 above may be past.
    # Rewrite the plan so both bursts are the same future start.
    start = future_start()
    plan.write_text(
        "\n".join([
            f"bin = {tmp_path / 'engine'}",
            f"accounts_dir = {tmp_path / 'accts'}",
            "isin = IRO3AWRZ0001",
            "symbol = آب",
            "leg_hold = on",
            "leg_hold_max = 700",
            f"A1 {start}",
            f"A2 {start}",
            "  sym IRO1KVAN0001 کاوان 5",
            "",
        ]),
        encoding="utf-8",
    )
    done = run(NEW, root, plan, ["layout"], env)
    assert done.returncode == 0, done.stderr
    assert "leg_mode=all leg_hold=on" in done.stdout
    lines = {ln.split("account=", 1)[1].split()[0]: ln for ln in done.stdout.splitlines() if ln.startswith("ord=")}
    legacy = lines["A1"].split("argv=", 1)[1].split()
    held = lines["A2"].split("argv=", 1)[1].split()
    assert "--leg-hold-inflight" not in legacy
    assert "--leg-hold-max-ms" not in legacy
    assert "--isin" in legacy and "--leg" not in legacy
    mode = held.index("--leg-mode")
    assert held[mode + 1] == "all"
    assert held[mode + 2] == "--leg-hold-inflight"
    assert held[mode + 3] == "--leg-hold-max-ms"
    assert held[mode + 4] == "700"
    assert held[mode + 5] == "--confirm"

    off_plan = tmp_path / "off.conf"
    off_plan.write_text(plan.read_text(encoding="utf-8").replace("leg_hold = on\n", "leg_hold = off\n").replace("leg_hold_max = 700\n", ""), encoding="utf-8")
    off = run(NEW, root, off_plan, ["layout"], env)
    assert off.returncode == 0, off.stderr
    assert "leg_hold=off" in off.stdout
    assert "--leg-hold-inflight" not in off.stdout
    assert "--leg-hold-max-ms" not in off.stdout


def test_leg_hold_without_engine_flag_is_refused(tmp_path):
    root, plan, env, _canary = prepare(tmp_path, syms=True, extra="leg_hold = on")
    done = run(NEW, root, plan, ["layout"], env)
    assert done.returncode != 0
    assert "does not list --leg-hold-inflight" in done.stderr
    assert "bin = target/release/sarkhati-fire-engine-13" in done.stderr
    assert done.stdout == ""

    bad = tmp_path / "max-only.conf"
    bad.write_text(plan.read_text(encoding="utf-8").replace("leg_hold = on", "leg_hold = off\nleg_hold_max = 700"), encoding="utf-8")
    refused = run(NEW, root, bad, ["layout"], env)
    assert refused.returncode != 0
    assert "leg_hold_max is only valid with leg_hold = on" in refused.stderr


def test_log_sit_skips_symbol_and_bare_sit_refuses(tmp_path):
    root, plan, env, _canary = prepare(tmp_path, syms=True)
    day = tehran_day()
    log_dir = root / "logs" / "A1"
    log_dir.mkdir(parents=True)
    (log_dir / f"fire-{day}.log").write_text(
        "sit order_id=9 shot=0 scheduled_ms=1 sent_ms=1 response_ms=1 qty=10 "
        "leg=0 isin=IRO3AWRZ0001 symbol=آب\n",
        encoding="utf-8",
    )
    dry = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert dry.returncode == 0, dry.stderr
    assert dry.stdout.splitlines()[0] == (
        "A1: skipping IRO3AWRZ0001 آب (sat today), firing 2 remaining"
    )
    assert legs_of(dry.stdout) == [
        "IRO1KVAN0001:کاوان:1000",
        "IRO5MYKT0001:مایکت:2500",
    ]

    (log_dir / f"fire-{day}.log").unlink()
    (log_dir / f"fire-{day}.log.prev-120000").write_text(
        "sit order_id=9 shot=1 scheduled_ms=1 sent_ms=1 response_ms=1 qty=4 "
        "leg=1 isin=IRO1KVAN0001 symbol=کاوان\n",
        encoding="utf-8",
    )
    prev = run(NEW, root, plan, ["one", "--dry", "--again", "A1"], env)
    assert prev.returncode == 0, prev.stderr
    assert "skipping IRO1KVAN0001 کاوان" in prev.stdout
    assert legs_of(prev.stdout) == [
        "IRO3AWRZ0001:آب:50000",
        "IRO5MYKT0001:مایکت:2500",
    ]

    bare = log_dir / f"fire-{day}.log"
    bare.write_text(
        "sit order_id=1 shot=0 scheduled_ms=1 sent_ms=1 response_ms=1 qty=10\n",
        encoding="utf-8",
    )
    refused = run(NEW, root, plan, ["one", "A1", "--again", "--dry"], env)
    assert refused.returncode != 0
    assert f"sit line has no isin= in {bare}" in refused.stderr
    assert "the operator must decide" in refused.stderr
    assert "argv=" not in refused.stdout
    check = run(NEW, root, plan, ["check"], env)
    assert check.returncode != 0
    assert f"sit line has no isin= in {bare}" in check.stdout
    assert "refusing to fire (the operator must decide)" in check.stdout
