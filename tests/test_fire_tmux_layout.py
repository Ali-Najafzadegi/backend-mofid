"""Offline layout tests for scripts/fire-tmux.sh.

`layout` is the only subcommand this file runs. It does not sync, open tmux,
or exec the engine when FIRE_HELP_FILE is set. The pre-change launcher is the
read-only backup used as the legacy-argv oracle.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NEW = ROOT / "scripts" / "fire-tmux.sh"
BACKUP = Path("/root/sarkhati-backup-pre-multisym-20261201/scripts/fire-tmux.sh")
PROD = ROOT / "fire-plan.conf"
EXAMPLE = ROOT / "fire-plan.multi-symbol.example.conf"

HELP_OLD = """\
Usage: sarkhati-fire-engine fire
      --isin <ISIN>
      --symbol <SYMBOL>
      --orders <N>
      --late-limit-ms <MS>
      --scheduler-fifo <N>
      --io-cpus <LIST>
      --pump <MODE>
      --qty-each <N>
      --legacy-fire
"""

HELP_NEW = HELP_OLD + """\
      --leg <ISIN>:<SYMBOL>:<QTY>
      --leg-mode <all|rotate>
"""

SLOT_REFUSAL = (
    "refusing slot lines such as A12-AB; "
    "the morning plan must be legacy lines like 'A1 08:44:59.096' only"
)
BIN_HINT = "bin = target/release/sarkhati-fire-engine-13"


def _env(help_path: Path, root: Path) -> dict:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/root"),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TZ": "Asia/Tehran",
        "FIRE_ROOT": str(root),
        "FIRE_NPROC": "24",
        "FIRE_HELP_FILE": str(help_path),
    }


def layout(script: Path, plan: Path, help_text: str, tmp: Path, root: Path | None = None):
    help_path = tmp / "help.txt"
    help_path.write_text(help_text, encoding="utf-8")
    return subprocess.run(
        [str(script), "-f", str(plan), "layout"],
        env=_env(help_path, root or ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def write_plan(tmp: Path, name: str, body: str) -> Path:
    path = tmp / name
    path.write_text(body, encoding="utf-8")
    return path


def ord_lines(stdout: str) -> list[str]:
    return [ln for ln in stdout.splitlines() if ln.startswith("ord=")]


def field(line: str, key: str) -> str:
    for part in line.split():
        if part.startswith(key + "="):
            return part.split("=", 1)[1]
    raise AssertionError(f"no {key} in {line}")


def argv_tail(line: str) -> str:
    argv = line.split(" argv=", 1)[1]
    return argv.split(" --confirm ", 1)[1]


def leg_flags(line: str) -> list[str]:
    argv = line.split(" argv=", 1)[1].split()
    out = []
    i = 0
    while i < len(argv):
        if argv[i] == "--leg":
            out.append(argv[i + 1])
            i += 2
            continue
        i += 1
    return out


def cpu_of(line: str) -> tuple:
    return (
        field(line, "ord"),
        field(line, "account"),
        field(line, "sched"),
        field(line, "io"),
        field(line, "taskset"),
        field(line, "read_delay_ms"),
    )


BASE = """\
isin    = IRO3AWRZ0001
symbol  = آب
orders  = 1
conns   = 4
spare   = 1
spacing = 340
window  = 1120
accounts_dir = {accts}
"""


def legacy_body(accts: Path, rows: list[tuple[str, str]]) -> str:
    lines = [BASE.format(accts=accts), ""]
    for acc, start in rows:
        lines.append(f"{acc}    {start}")
    lines.append("")
    return "\n".join(lines)


def test_layout_does_not_execute_the_engine(tmp_path):
    canary = tmp_path / "canary-engine"
    canary.write_text("#!/bin/bash\necho EXECUTED >> \"$CANARY_LOG\"\nexit 99\n")
    canary.chmod(canary.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "canary.log"
    plan = write_plan(tmp_path, "legacy.conf", legacy_body(tmp_path / "accts", [("A1", "08:44:59.428")]) + f"bin = {canary}\n")
    # bin must be a setting the parser sees. legacy_body already ended; append is inside the file
    # but settings after accounts are still settings. Rewrite cleanly.
    plan.write_text(
        f"bin = {canary}\n" + legacy_body(tmp_path / "accts", [("A1", "08:44:59.428")]),
        encoding="utf-8",
    )
    env_help = tmp_path / "help.txt"
    env_help.write_text(HELP_OLD, encoding="utf-8")
    env = _env(env_help, ROOT)
    env["CANARY_LOG"] = str(log)
    done = subprocess.run(
        [str(NEW), "-f", str(plan), "layout"],
        env=env, capture_output=True, text=True, encoding="utf-8",
    )
    assert done.returncode == 0, done.stderr
    assert not log.exists()
    assert "EXECUTED" not in done.stdout + done.stderr


def test_legacy_layout_matches_backup_pair_and_dense(tmp_path):
    """(1) legacy argv is byte-identical to the pre-change launcher."""
    assert BACKUP.is_file()
    accts = tmp_path / "accts"
    pair_rows = [("A2", "08:44:59.421"), ("A1", "08:44:59.428")]
    dense_rows = [(f"A{i}", f"08:44:59.{300 + i:03d}") for i in range(1, 13)]
    for help_text, label in ((HELP_OLD, "old-help"), (HELP_NEW, "new-help")):
        for kind, rows in (("pair", pair_rows), ("dense", dense_rows)):
            plan = write_plan(tmp_path, f"{kind}-{label}.conf", legacy_body(accts, rows))
            old = layout(BACKUP, plan, help_text, tmp_path)
            new = layout(NEW, plan, help_text, tmp_path)
            assert old.returncode == 0, old.stderr
            assert new.returncode == 0, new.stderr
            assert new.stdout == old.stdout, f"{kind} {label} stdout diverged"
            assert new.stderr == old.stderr
            assert "--leg" not in new.stdout
            assert "--isin" in new.stdout


def test_production_plan_layout_matches_backup(tmp_path):
    """(5) today's fire-plan.conf, copied, layout-identical before and after."""
    original = PROD.read_bytes()
    plan = tmp_path / "fire-plan.conf"
    shutil.copyfile(PROD, plan)
    old = layout(BACKUP, plan, HELP_OLD, tmp_path)
    new = layout(NEW, plan, HELP_OLD, tmp_path)
    assert old.returncode == 0, old.stderr
    assert new.returncode == 0, new.stderr
    assert new.stdout == old.stdout
    assert new.stderr == old.stderr
    assert len(ord_lines(new.stdout)) == 20
    assert PROD.read_bytes() == original
    # Same plan against help that already lists --leg must stay on --isin.
    old_newhelp = layout(BACKUP, plan, HELP_NEW, tmp_path)
    new_newhelp = layout(NEW, plan, HELP_NEW, tmp_path)
    assert new_newhelp.returncode == 0, new_newhelp.stderr
    assert new_newhelp.stdout == old_newhelp.stdout
    assert " --leg " not in new_newhelp.stdout
    assert "--isin" in new_newhelp.stdout


def test_mixed_plan_legs_and_same_cpus(tmp_path):
    """(2) legs in priority order, one process per account, cpus unchanged."""
    accts = tmp_path / "accts"
    rows = [
        ("A9", "08:44:59.352"),
        ("A2", "08:44:59.421"),
        ("A1", "08:44:59.428"),
        ("A3", "08:44:59.440"),
    ]
    legacy = write_plan(tmp_path, "leg-base.conf", legacy_body(accts, rows))
    mixed = write_plan(tmp_path, "mixed.conf", legacy_body(accts, []) + """
sym IRO3AWRZ0001  آب     max
sym IRO5MYKT0001  مایکت  2500

A9    08:44:59.352
A2    08:44:59.421
A1    08:44:59.428
  sym IRO3AWRZ0001  آب     50000
  sym IRO1KVAN0001  کاوان  max
  sym IRO5MYKT0001  مایکت  1000
A3    08:44:59.440
  sym IRO5MYKT0001  مایکت  max
leg_mode = rotate
""")
    base = layout(NEW, legacy, HELP_NEW, tmp_path)
    got = layout(NEW, mixed, HELP_NEW, tmp_path)
    assert base.returncode == 0, base.stderr
    assert got.returncode == 0, got.stderr
    b_lines = ord_lines(base.stdout)
    g_lines = ord_lines(got.stdout)
    assert len(g_lines) == len(b_lines) == 4
    assert [cpu_of(ln) for ln in g_lines] == [cpu_of(ln) for ln in b_lines]
    by_acct = {field(ln, "account"): ln for ln in g_lines}
    # A9 has no sym lines: the default list, not the global --isin path.
    assert leg_flags(by_acct["A9"]) == [
        "IRO3AWRZ0001:آب:max",
        "IRO5MYKT0001:مایکت:2500",
    ]
    assert leg_flags(by_acct["A2"]) == leg_flags(by_acct["A9"])
    assert leg_flags(by_acct["A1"]) == [
        "IRO3AWRZ0001:آب:50000",
        "IRO1KVAN0001:کاوان:max",
        "IRO5MYKT0001:مایکت:1000",
    ]
    assert leg_flags(by_acct["A3"]) == ["IRO5MYKT0001:مایکت:max"]
    for acct in ("A9", "A2", "A1", "A3"):
        argv = by_acct[acct].split(" argv=", 1)[1].split()
        assert "--isin" not in argv
        assert "--symbol" not in argv
        assert "--qty-each" not in argv
        assert "--price" not in argv
        assert "--leg-mode" in argv
        mode_at = argv.index("--leg-mode")
        assert argv[mode_at + 1] == "rotate"
        assert argv_tail(by_acct[acct]) == argv_tail(
            next(ln for ln in b_lines if field(ln, "account") == acct)
        )
    # 20 accounts, 3 symbols each: still 20 processes and the same cpus.
    wide_rows = [(f"A{i}", f"08:44:59.{300 + i:03d}") for i in range(1, 21)]
    wide_legacy = write_plan(tmp_path, "wide-legacy.conf", legacy_body(accts, wide_rows))
    syms = []
    for acc, start in wide_rows:
        syms.append(f"{acc}    {start}")
        syms.append("  sym IRO3AWRZ0001 آب 1")
        syms.append("  sym IRO5MYKT0001 مایکت 2")
        syms.append("  sym IRO1KVAN0001 کاوان max")
    wide_mixed = write_plan(
        tmp_path, "wide-mixed.conf",
        BASE.format(accts=accts) + "\n" + "\n".join(syms) + "\n",
    )
    w_base = layout(NEW, wide_legacy, HELP_NEW, tmp_path)
    w_got = layout(NEW, wide_mixed, HELP_NEW, tmp_path)
    assert w_base.returncode == 0, w_base.stderr
    assert w_got.returncode == 0, w_got.stderr
    assert len(ord_lines(w_got.stdout)) == 20
    assert [cpu_of(ln) for ln in ord_lines(w_got.stdout)] == [cpu_of(ln) for ln in ord_lines(w_base.stdout)]
    assert all(len(leg_flags(ln)) == 3 for ln in ord_lines(w_got.stdout))
    assert "pack=dense" in w_got.stdout


def test_validation_errors(tmp_path):
    """(3) every plan error names the line and stops layout."""
    accts = tmp_path / "accts"

    def run(body: str, help_text: str = HELP_NEW):
        plan = write_plan(tmp_path, "bad.conf", body)
        return layout(NEW, plan, help_text, tmp_path)

    cases = [
        (
            "sym IRO3AWRZ0001 آب 1\nsym IRO5MYKT0001 مایکت 1\n"
            "sym IRO1KVAN0001 کاوان 1\nsym IRO1TEST0001 تست 1\n"
            "A1 08:44:59.100\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 4: default symbol list: has more than 3 symbols",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب 1\nsym IRO5MYKT0001 مایکت 1\n"
            "sym IRO1KVAN0001 کاوان 1\nsym IRO1TEST0001 تست 1\n"
            "isin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 5: A1: has more than 3 symbols",
        ),
        (
            "sym IRO3AWRZ0001 آب 1\nsym IRO3AWRZ0001 آب 2\n"
            "A1 08:44:59.100\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 2: default symbol list: lists ISIN IRO3AWRZ0001 twice",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب 1\nsym IRO3AWRZ0001 کاوان 2\n"
            "isin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 3: A1: lists ISIN IRO3AWRZ0001 twice",
        ),
        (
            "A1 08:44:59.100\nsym NOTANISIN آب 10\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 2: A1: bad ISIN 'NOTANISIN'",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 2: A1: sym line wants",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب 0\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 2: A1: bad qty '0'",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب maxx\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 2: A1: bad qty 'maxx'",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب:x 10\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            "line 2: A1: symbol 'آب:x' cannot contain ':'",
        ),
        (
            "A1 08:44:59.100\nsym IRO3AWRZ0001 آب max\nA2 08:44:59.200\n",
            "line 3: A2 has no symbol",
        ),
        (
            "leg_mode = sideways\nisin = IRO3AWRZ0001\nsymbol = آب\nA1 08:44:59.100\n",
            "leg_mode must be all or rotate",
        ),
        (
            "A1-AB A1 IRO3AWRZ0001 آب 500 08:44:59.096\nisin = IRO3AWRZ0001\nsymbol = آب\n",
            SLOT_REFUSAL,
        ),
        (
            "hello there\nisin = IRO3AWRZ0001\nsymbol = آب\nA1 08:44:59.100\n",
            "line 1: cannot read 'hello there'",
        ),
        (
            "isin = IRO3AWRZ0001\nA1 08:44:59.100\n",
            "symbol is empty (required for legacy account lines)",
        ),
        (
            "symbol = آب\nA1 08:44:59.100\n",
            "isin is empty (required for legacy account lines)",
        ),
    ]
    for body, needle in cases:
        done = run(body)
        assert done.returncode != 0, body
        assert needle in done.stderr, (needle, done.stderr, body)
        assert done.stdout == ""

    # Own list replaces the default: the account's duplicate of a default ISIN is fine.
    ok = run(
        "sym IRO3AWRZ0001 آب max\n"
        "A1 08:44:59.100\n"
        "  sym IRO3AWRZ0001 آب 10\n"
        f"accounts_dir = {accts}\n"
    )
    assert ok.returncode == 0, ok.stderr
    assert leg_flags(ord_lines(ok.stdout)[0]) == ["IRO3AWRZ0001:آب:10"]

    # One explicit sym still uses --leg, not --isin. Omitted leg_mode is all.
    one = run(
        "A1 08:44:59.100\n  sym IRO5MYKT0001 مایکت max\n"
        f"accounts_dir = {accts}\n"
    )
    assert one.returncode == 0, one.stderr
    line = ord_lines(one.stdout)[0]
    argv = line.split(" argv=", 1)[1].split()
    assert leg_flags(line) == ["IRO5MYKT0001:مایکت:max"]
    assert "--isin" not in argv
    assert argv[argv.index("--leg-mode") + 1] == "all"

    # Global account beside a sym account keeps --isin and the same tail.
    mixed = run(
        "isin = IRO3AWRZ0001\nsymbol = آب\n"
        f"accounts_dir = {accts}\n"
        "A1 08:44:59.100\n"
        "A2 08:44:59.200\n  sym IRO1KVAN0001 کاوان 5\n"
    )
    assert mixed.returncode == 0, mixed.stderr
    lines = {field(ln, "account"): ln for ln in ord_lines(mixed.stdout)}
    a1 = lines["A1"].split(" argv=", 1)[1].split()
    assert "--isin" in a1 and "--leg" not in a1 and "--leg-mode" not in a1
    assert "IRO3AWRZ0001" in a1 and "آب" in a1
    assert leg_flags(lines["A2"]) == ["IRO1KVAN0001:کاوان:5"]


def test_legs_without_flag_in_help_are_refused(tmp_path):
    """(4) sym lines and a binary whose help has no --leg."""
    plan = write_plan(
        tmp_path, "needs-leg.conf",
        "sym IRO3AWRZ0001 آب max\nA1 08:44:59.100\nA2 08:44:59.200\n",
    )
    done = layout(NEW, plan, HELP_OLD, tmp_path)
    assert done.returncode != 0
    assert "does not list --leg" in done.stderr
    assert BIN_HINT in done.stderr
    assert done.stdout == ""

    help_leg_only = HELP_OLD + "      --leg <ISIN>:<SYMBOL>:<QTY>\n"
    done_mode = layout(NEW, plan, help_leg_only, tmp_path)
    assert done_mode.returncode != 0
    assert "does not list --leg-mode" in done_mode.stderr
    assert BIN_HINT in done_mode.stderr


def test_example_plan_layout(tmp_path):
    done = layout(NEW, EXAMPLE, HELP_NEW, tmp_path)
    assert done.returncode == 0, done.stderr
    lines = ord_lines(done.stdout)
    assert len(lines) == 20
    by_acct = {field(ln, "account"): ln for ln in lines}
    assert leg_flags(by_acct["A2"]) == [
        "IRO3AWRZ0001:آب:max",
        "IRO5MYKT0001:مایکت:2500",
    ]
    assert leg_flags(by_acct["A1"]) == [
        "IRO3AWRZ0001:آب:50000",
        "IRO1KVAN0001:کاوان:max",
        "IRO5MYKT0001:مایکت:1000",
    ]
    assert leg_flags(by_acct["A3"]) == ["IRO5MYKT0001:مایکت:max"]
    assert leg_flags(by_acct["A13"]) == [
        "IRO5MYKT0001:مایکت:500",
        "IRO3AWRZ0001:آب:20000",
    ]
    assert "leg_mode=all" in done.stdout
    for ln in lines:
        argv = ln.split(" argv=", 1)[1].split()
        assert "--isin" not in argv
        assert "--leg" in argv
