#!/usr/bin/env python3
"""Heavy loopback dry-run of sarkhati-fire-engine.

Adapted from docs/engine-book/experiments/run_experiments.py. Paths point at
/tmp/oms-radar-mock (OUT, logs, reports) and the binary built under
CARGO_TARGET_DIR=/tmp/oms-radar-mock/target. Fire is --dry-run only.
Nothing here dials a host other than 127.0.0.1.
"""
from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path("/root/sarkhati-final-chanse")
OUT = Path("/tmp/oms-radar-mock")
BIN = OUT / "target/release/sarkhati-fire-engine"
STOCK = ROOT / "docs/engine-book/experiments/mock_oms.py"
QUEUE = ROOT / "tools/oms-radar/mock/queue_mock.py"
REPORT_MD = ROOT / "tools/oms-radar/mock/MOCK_E2E_REPORT.md"
TEHRAN = timezone(timedelta(hours=3, minutes=30))
TOKEN = OUT / "no-session.json"
TOOL_DIR = ROOT / "tools/oms-radar"

# Engine invocations. A "wave" is one mock gate with `accounts` processes.
FAST_N = 30
SPLIT_N = 24
SLOW_N = 16
CYCLE_N = 25
INTERVAL_N = 20
GATE_MID_N = 24
GATE_NEVER_N = 20
MULTI_WAVES = 10
CROSS_WAVES = 8
DIE_N = 16
QUEUE_WAVES = 100

CHILDREN: list[subprocess.Popen] = []


def safe_env(extra: dict | None = None) -> dict:
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH", "LIBRARY_PATH")
    env = {key: os.environ[key] for key in keep if key in os.environ and os.environ[key]}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = str(OUT / "home")
    if extra:
        for key, value in extra.items():
            if key.startswith("LIVE_"):
                raise SystemExit(f"refusing env {key}")
            env[key] = value
    return env


def hms(ms: int) -> str:
    dt = datetime.fromtimestamp(ms // 1000, TEHRAN)
    return dt.strftime("%H:%M:%S.") + f"{ms % 1000:03d}"


def pct(values: list[float], p: float):
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    idx = (len(xs) - 1) * (p / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(xs) - 1)
    w = idx - lo
    return xs[lo] * (1.0 - w) + xs[hi] * w


def fmt(value, nd: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{nd}f}"
    return str(value)


def kill_all() -> None:
    for proc in CHILDREN:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    for proc in CHILDREN:
        try:
            proc.wait(timeout=2)
        except Exception:
            pass


def start_proc(cmd: list[str], env: dict, log_path: Path | None = None) -> subprocess.Popen:
    for bit in cmd:
        if "://" in bit and "127.0.0.1" not in bit and "localhost" not in bit:
            raise SystemExit(f"refusing non-loopback arg {bit}")
        if bit == "--confirm" or bit.startswith("--confirm"):
            raise SystemExit("refusing --confirm")
    stdout = subprocess.PIPE
    stderr = subprocess.PIPE
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stdout = open(log_path, "w", encoding="utf-8")
        stderr = subprocess.STDOUT
    proc = subprocess.Popen(cmd, env=env, stdout=stdout, stderr=stderr, text=True)
    CHILDREN.append(proc)
    return proc


def await_port(proc: subprocess.Popen) -> int:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line.startswith("PORT "):
        err = ""
        if proc.stderr is not None:
            try:
                err = proc.stderr.read()
            except Exception:
                err = ""
        raise SystemExit(f"mock failed to bind loopback: {line!r} {err[:500]}")
    port = int(line.split()[1])
    if port <= 0 or port > 65535:
        raise SystemExit(f"bad mock port {port}")
    return port


def load_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def engine_cmd(
    port: int,
    report: Path,
    start_ms: int,
    end_ms: int,
    *,
    shots: int,
    spacing: int,
    isin: str,
    core: str,
    conns: int,
    spare: int,
) -> list[str]:
    base = f"http://127.0.0.1:{port}"
    cmd = [
        "taskset",
        "-c",
        core,
        str(BIN),
        "fire",
        "--dry-run",
        "--allow-late",
        "--base-url",
        base,
        "--isin",
        isin,
        "--symbol",
        "LAB",
        "--token-cache",
        str(TOKEN),
        "--orders",
        "8",
        "--reserve-pct",
        "0",
        "--conns",
        str(conns),
        "--spare-conns",
        str(spare),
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
        "0",
        "--spacing-ms",
        str(spacing),
        "--max-shots",
        str(shots),
        "--offset-ms",
        "0",
        "--late-limit-ms",
        "50",
        "--rank-after-ms",
        "0",
        "--burst-start",
        hms(start_ms),
        "--burst-end",
        hms(end_ms),
        "--report",
        str(report),
    ]
    if "--confirm" in cmd or "--dry-run" not in cmd:
        raise SystemExit("fire command is not a dry-run")
    if not base.startswith("http://127.0.0.1:"):
        raise SystemExit(base)
    return cmd


EXPECT = {
    "ok": "ok",
    "11000": "11000",
    "13021": "13021",
    "7002": "7002",
    "429": "http_429",
    "closed": "transport",
}


class Acc:
    def __init__(self, name: str) -> None:
        self.name = name
        self.bursts = 0
        self.waves = 0
        self.rc_bad = 0
        self.hung = 0
        self.crashed = 0
        self.scheduled = 0
        self.sent = 0
        self.missed = 0
        self.received = 0
        self.unmatched_engine = 0
        self.unmatched_mock = 0
        self.late: list[float] = []
        self.space_err: list[float] = []
        self.rt: list[float] = []
        self.confusion: dict[str, dict[str, int]] = {}
        self.correct = 0
        self.compared = 0
        self.stops: dict[str, int] = {}
        self.notes: list[str] = []
        self.elapsed_s = 0.0

    def add_stop(self, reason: str) -> None:
        self.stops[reason] = self.stops.get(reason, 0) + 1

    def add_conf(self, mock_kind: str, engine_class: str) -> None:
        row = self.confusion.setdefault(mock_kind, {})
        row[engine_class] = row.get(engine_class, 0) + 1
        self.compared += 1
        if engine_class == EXPECT.get(mock_kind, mock_kind):
            self.correct += 1


def read_report(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def tail(path: Path, n: int = 25) -> str:
    if not path.is_file():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-n:])


def launch_engines(
    port: int,
    tag: str,
    starts: list[int],
    ends: list[int],
    *,
    shots: int,
    spacing: int,
    conns: int,
    spare: int,
    timeout_s: float,
) -> list[dict]:
    procs = []
    metas = []
    for i, (start, end) in enumerate(zip(starts, ends)):
        isin = "IRO1TEST0001" if len(starts) == 1 else f"IRO1LAB{i+1:04d}"
        # IRO1LAB0001 is 11 chars; regex in the stock mock wants IRO + 5.
        report = OUT / "reports" / f"{tag}-a{i}.json"
        log = OUT / "logs" / f"{tag}-a{i}.log"
        core = str(2 + (i % 6))
        cmd = engine_cmd(
            port,
            report,
            start,
            end,
            shots=shots,
            spacing=spacing,
            isin=isin,
            core=core,
            conns=conns,
            spare=spare,
        )
        proc = start_proc(cmd, safe_env(), log)
        procs.append(proc)
        metas.append({"proc": proc, "report": report, "log": log, "isin": isin, "i": i, "start": start})
    deadline = time.time() + timeout_s
    rows = []
    for meta in metas:
        proc = meta["proc"]
        left = deadline - time.time()
        hung = False
        if left <= 0:
            proc.kill()
            hung = True
        else:
            try:
                proc.wait(timeout=left)
            except subprocess.TimeoutExpired:
                proc.kill()
                hung = True
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        rc = proc.returncode
        rows.append(
            {
                "i": meta["i"],
                "isin": meta["isin"],
                "report_path": str(meta["report"]),
                "log_path": str(meta["log"]),
                "rc": rc,
                "hung": hung,
                "crashed": rc is not None and rc < 0,
                "report": read_report(meta["report"]),
                "start": meta["start"],
            }
        )
    return rows


def absorb(acc: Acc, rows: list[dict], mock_rows: list[dict], spacing: int, fresh_mock: bool) -> None:
    orders = [r for r in mock_rows if r.get("ev") == "order_in"]
    by_isin: dict[str, list[dict]] = {}
    for ev in orders:
        by_isin.setdefault(str(ev.get("symbolIsin") or ""), []).append(ev)
    for key in by_isin:
        by_isin[key].sort(key=lambda ev: ev.get("t_eval_ms") or 0)
    used = {key: 0 for key in by_isin}
    for row in rows:
        acc.bursts += 1
        if row["hung"]:
            acc.hung += 1
            if len(acc.notes) < 8:
                acc.notes.append(f"HUNG {row['log_path']}\n{tail(Path(row['log_path']))}")
        if row["crashed"]:
            acc.crashed += 1
        if row["rc"] not in (0, None) and not row["hung"]:
            acc.rc_bad += 1
            if len(acc.notes) < 8:
                acc.notes.append(f"rc={row['rc']} {row['log_path']}\n{tail(Path(row['log_path']))}")
        report = row["report"] or {}
        acc.add_stop(str(report.get("stop_reason") or ("no-report" if not report else "none")))
        shots = report.get("shots") or []
        sent_shots = []
        for shot in shots:
            acc.scheduled += 1
            klass = str(shot.get("class") or "")
            if klass == "missed" or shot.get("sent_ms") is None:
                acc.missed += 1
                continue
            acc.sent += 1
            sent = shot.get("sent_ms")
            sched = shot.get("scheduled_ms")
            resp = shot.get("response_ms")
            if shot.get("late_us") is not None:
                acc.late.append(float(shot["late_us"]) / 1000.0)
            elif isinstance(sent, (int, float)) and isinstance(sched, (int, float)):
                acc.late.append(float(sent) - float(sched))
            if isinstance(sent, (int, float)) and isinstance(resp, (int, float)):
                acc.rt.append(float(resp) - float(sent))
            sent_shots.append(shot)
        sent_shots.sort(key=lambda s: s.get("index") or 0)
        for prev, nxt in zip(sent_shots, sent_shots[1:]):
            if nxt.get("index") == (prev.get("index") or 0) + 1:
                acc.space_err.append(float(nxt["sent_ms"]) - float(prev["sent_ms"]) - spacing)
        isin = row["isin"]
        evs = by_isin.get(isin) or by_isin.get("") or []
        # When one mock is reused, only the events after this burst's start count.
        if not fresh_mock:
            begin = row["start"] - 500
            evs = [ev for ev in evs if (ev.get("t_eval_ms") or 0) >= begin]
        cursor = 0
        for shot in sent_shots:
            if cursor >= len(evs):
                acc.unmatched_engine += 1
                continue
            ev = evs[cursor]
            cursor += 1
            acc.received += 1
            acc.add_conf(str(ev.get("kind") or "?"), str(shot.get("class") or "?"))
        if cursor < len(evs):
            acc.unmatched_mock += len(evs) - cursor
            acc.received += len(evs) - cursor


def run_stock(
    acc: Acc,
    *,
    repeats: int,
    mode: str,
    extra: dict | None,
    shots: int,
    spacing: int,
    accounts: int,
    stagger: int,
    conns: int,
    spare: int,
    timeout_s: float,
    restart_each: bool,
    cycle_rotate: bool,
    lead_ms: int = 1500,
) -> None:
    kinds = ["11000", "ok", "7002", "429", "13021"]
    mock_proc = None
    mock_log = None
    port = None
    t0 = time.time()
    try:
        for n in range(repeats):
            if restart_each or mock_proc is None or mock_proc.poll() is not None:
                if mock_proc is not None and mock_proc.poll() is None:
                    mock_proc.kill()
                    mock_proc.wait(timeout=3)
                mock_log = OUT / "mock" / f"{acc.name}-{n}.jsonl"
                env_extra = {"MOCK_MODE": mode, "MOCK_LOG": str(mock_log), "MOCK_ECHO": "1"}
                if extra:
                    env_extra.update(extra)
                if cycle_rotate:
                    i = n % len(kinds)
                    env_extra["MOCK_MODE"] = "cycle"
                    env_extra["MOCK_CYCLE"] = ",".join(kinds[i:] + kinds[:i])
                mock_proc = start_proc(
                    ["nice", "-n", "19", "taskset", "-c", "0", "python3", str(STOCK)],
                    safe_env(env_extra),
                )
                port = await_port(mock_proc)
            assert port is not None and mock_log is not None
            before = mock_log.stat().st_size if mock_log.is_file() else 0
            now = time.time_ns() // 1_000_000
            start0 = now + lead_ms
            starts = [start0 + i * stagger for i in range(accounts)]
            ends = [s + spacing * (shots - 1) + 120 for s in starts]
            rows = launch_engines(
                port,
                f"{acc.name}-{n}",
                starts,
                ends,
                shots=shots,
                spacing=spacing,
                conns=conns,
                spare=spare,
                timeout_s=timeout_s,
            )
            # Only lines appended during this wave.
            text = mock_log.read_text(encoding="utf-8") if mock_log.is_file() else ""
            chunk = text[before:] if not restart_each else text
            events = [json.loads(line) for line in chunk.splitlines() if line.strip()]
            absorb(acc, rows, events, spacing, fresh_mock=True)
            acc.waves += 1
            if n == 0 and acc.received == 0 and acc.scheduled > 0:
                sample = tail(Path(rows[0]["log_path"])) if rows else ""
                raise SystemExit(
                    f"{acc.name}: first wave delivered no orders to the mock.\n{sample}"
                )
            if (n + 1) % 10 == 0:
                print(f"  {acc.name} {n+1}/{repeats}", flush=True)
    finally:
        if mock_proc is not None and mock_proc.poll() is None:
            mock_proc.kill()
            try:
                mock_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        acc.elapsed_s += time.time() - t0


def run_queue(acc: Acc, *, mode: str, waves: int, accounts: int, timeout_s: float) -> list[dict]:
    """queue or die. Returns per-wave tool rows for mode=queue."""
    tool_rows: list[dict] = []
    spacing = 340
    shots = 4
    stagger = 20
    t0 = time.time()
    for n in range(waves):
        mock_log = OUT / "mock" / f"{acc.name}-{n}.jsonl"
        now = time.time_ns() // 1_000_000
        start0 = now + 1600
        # Account 0 shot index 1 lands 515 ms before the gate.
        gate = start0 + spacing + 515
        env_extra = {
            "MOCK_MODE": mode,
            "MOCK_LOG": str(mock_log),
            "MOCK_GATE_MS": str(gate),
            "MOCK_W_FAR": "150",
            "MOCK_W_GATE": "800",
            "MOCK_FAR_AT": "-900",
            "MOCK_REPLY_LAG_MS": "9",
            "MOCK_JITTER_MS": "19",
            "MOCK_ACCEPT_REL": "0",
            "MOCK_SEED": str(1000 + n),
        }
        proc = start_proc(
            ["nice", "-n", "19", "taskset", "-c", "0", "python3", str(QUEUE)],
            safe_env(env_extra),
        )
        try:
            port = await_port(proc)
            starts = [start0 + i * stagger for i in range(accounts)]
            ends = [s + spacing * (shots - 1) + 200 for s in starts]
            rows = launch_engines(
                port,
                f"{acc.name}-{n}",
                starts,
                ends,
                shots=shots,
                spacing=spacing,
                conns=4,
                spare=2,
                timeout_s=timeout_s,
            )
            events = load_jsonl(mock_log)
            absorb(acc, rows, events, spacing, fresh_mock=True)
            acc.waves += 1
            if mode == "queue":
                tool_rows.append({"gate_ms": gate, "events": events, "rows": rows, "tag": f"{acc.name}-{n}"})
            if n == 0 and mode == "queue" and acc.received == 0:
                sample = tail(Path(rows[0]["log_path"])) if rows else ""
                raise SystemExit(f"queue mock received nothing\n{sample}")
            if (n + 1) % 10 == 0:
                print(f"  {acc.name} {n+1}/{waves}", flush=True)
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    acc.elapsed_s += time.time() - t0
    return tool_rows


def parse_cdt_ms(text: str) -> int | None:
    if not isinstance(text, str) or "T" not in text:
        return None
    try:
        sign = "+" if "+" in text[11:] else "-"
        main, tz = text.rsplit(sign, 1)
        hours, mins = tz.split(":")
        off = (1 if sign == "+" else -1) * (int(hours) * 60 + int(mins))
        date, frac = main.split(".")
        ms = int((frac + "000")[:3])
        dt = datetime.strptime(date, "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone(timedelta(minutes=off))
        )
        return int(dt.timestamp() * 1000) + ms
    except (ValueError, IndexError):
        return None


def w_config(sent: float, cfg: dict) -> float:
    return float(cfg["w_far"]) + float(cfg["k"]) * (sent - float(cfg["far_at"]))


def shot_dicts(wave: dict) -> list[dict]:
    gate = int(wave["gate_ms"])
    out = []
    for row in wave["rows"]:
        report = row["report"] or {}
        for shot in report.get("shots") or []:
            sent = shot.get("sent_ms")
            resp = shot.get("response_ms")
            if sent is None or resp is None:
                continue
            klass = shot.get("class")
            if klass not in ("11000", "ok"):
                continue
            sent_gate = float(sent) - gate
            rt = float(resp) - float(sent)
            item = {
                "sent_gate_ms": sent_gate,
                "rt_ms": rt,
                "class": klass,
                "account": row["isin"],
                "shot": shot.get("index"),
                "create_gate_ms": None,
            }
            stamp = parse_cdt_ms(shot.get("oms_create_datetime") or "")
            if stamp is not None:
                item["create_gate_ms"] = float(stamp) - gate
            if klass == "ok":
                item["wait_ms"] = rt - 9.0
            out.append(item)
    return out


def tool_on_mock(waves: list[dict]) -> dict:
    sys.path.insert(0, str(TOOL_DIR))
    import denoise
    import estimator
    import gate_edge

    w_err: list[float] = []
    s_err: list[float] = []
    g_err: list[float] = []
    k_err: list[float] = []
    d_err: list[float] = []
    where: dict[str, int] = {}
    skipped = 0
    stamped = 0
    shots_n = 0
    missing_stamp = 0
    true_s = None
    k_true = None
    for wave in waves:
        cfg = next((ev for ev in wave["events"] if ev.get("ev") == "config"), None)
        if not cfg:
            skipped += 1
            continue
        true_s = float(cfg["true_s_star"])
        k_true = float(cfg["k"])
        shots = shot_dicts(wave)
        shots_n += len(shots)
        for shot in shots:
            if shot["create_gate_ms"] is None:
                missing_stamp += 1
            else:
                stamped += 1
        rejects = [s for s in shots if s["class"] == "11000"]
        try:
            wait, send = estimator.wave_level(rejects)
            w_err.append(wait - w_config(send, cfg))
        except ValueError:
            skipped += 1
            wait = send = None
        pairs = [
            (s["sent_gate_ms"], s["create_gate_ms"])
            for s in shots
            if s["create_gate_ms"] is not None
        ]
        k_hat = estimator.doppler_k(pairs) if pairs else 0.0
        k_err.append(k_hat - k_true)
        if wait is not None and send is not None:
            s_hat = estimator.solve_release(wait, send, k_hat, T=float(cfg.get("accept_rel") or 0.0))
            s_err.append(s_hat - true_s)
        # Denoise center on the latest near-simultaneous reject cluster (gap 40 ms).
        pts = sorted((s["sent_gate_ms"], s["rt_ms"] - 9.0) for s in rejects)
        clusters: list[list[tuple[float, float]]] = []
        for pt in pts:
            if not clusters or pt[0] - clusters[-1][-1][0] > denoise.NEAR_GAP_MS:
                clusters.append([pt])
            else:
                clusters[-1].append(pt)
        usable = [c for c in clusters if len(c) >= 2]
        if usable:
            cluster = usable[-1]
            est = denoise.wave_estimate(cluster)
            center_true = statistics.median(w_config(s, cfg) for s, _ in cluster)
            d_err.append(est.center - center_true)
        edge = gate_edge.gate_on_send_axis(shots)
        wh = edge.get("where") or "none"
        where[wh] = where.get(wh, 0) + 1
        if edge.get("crossing_send") is not None and true_s is not None:
            g_err.append(float(edge["crossing_send"]) - true_s)
    def pack(xs: list[float]) -> dict:
        return {
            "n": len(xs),
            "signed_p50": pct(xs, 50),
            "abs_p50": pct([abs(x) for x in xs], 50),
            "abs_p90": pct([abs(x) for x in xs], 90),
            "abs_max": max((abs(x) for x in xs), default=None),
        }
    return {
        "waves": len(waves),
        "shots": shots_n,
        "stamped": stamped,
        "missing_stamp": missing_stamp,
        "skipped_wave_level": skipped,
        "true_s_star": true_s,
        "k_true": k_true,
        "W": pack(w_err),
        "s_star": pack(s_err),
        "gate": pack(g_err),
        "k": pack(k_err),
        "denoise": pack(d_err),
        "gate_where": where,
    }


def timing_cells(acc: Acc) -> str:
    return (
        f"{acc.bursts} bursts / {acc.waves} waves | "
        f"sched {acc.scheduled} sent {acc.sent} mock {acc.received} missed {acc.missed} | "
        f"late p50/p99/max {fmt(pct(acc.late, 50))}/{fmt(pct(acc.late, 99))}/{fmt(max(acc.late) if acc.late else None)} | "
        f"space p50/p99/max {fmt(pct(acc.space_err, 50))}/{fmt(pct(acc.space_err, 99))}/{fmt(max(acc.space_err, key=abs) if acc.space_err else None)} | "
        f"rt p50 {fmt(pct(acc.rt, 50))} | "
        f"class {acc.correct}/{acc.compared} | "
        f"hung {acc.hung} crash {acc.crashed} rc≠0 {acc.rc_bad} | "
        f"{acc.elapsed_s:.1f}s"
    )


def confusion_md(acc: Acc) -> str:
    kinds = sorted(acc.confusion)
    classes = sorted({c for row in acc.confusion.values() for c in row})
    if not kinds:
        return "_no matched shots_\n"
    head = "| mock \\ engine | " + " | ".join(classes) + " |\n"
    sep = "|---|" + "|".join("---" for _ in classes) + "|\n"
    body = ""
    for kind in kinds:
        body += "| " + kind + " | " + " | ".join(str(acc.confusion[kind].get(c, 0)) for c in classes) + " |\n"
    return head + sep + body


def write_report(accs: list[Acc], tool: dict, started: float, commands: list[str]) -> None:
    bursts = sum(a.bursts for a in accs)
    hung = sum(a.hung for a in accs)
    crashed = sum(a.crashed for a in accs)
    lines = []
    lines.append("# Mock OMS end-to-end regression")
    lines.append("")
    lines.append(f"Runtime wall clock for the engine runs: {time.time() - started:.1f}s.")
    lines.append(f"Engine invocations (bursts): {bursts}. Hung: {hung}. Crashed (signal): {crashed}.")
    lines.append("")
    lines.append("## Commands")
    lines.append("")
    for cmd in commands:
        lines.append(f"- `{cmd}`")
    lines.append("")
    lines.append("Fire argv is `fire --dry-run` against `http://127.0.0.1:<port>` only.")
    lines.append(f"Binary: `{BIN}`.")
    lines.append(f"Stock mock (unmodified, subprocess): `{STOCK}`.")
    lines.append(f"Queue mock: `{QUEUE}`.")
    lines.append("")
    lines.append("## Table 2 — engine on mock")
    lines.append("")
    lines.append("| scenario | bursts | sched | sent | mock rx | missed | late p50 | late p99 | late max | space err p50 | space err p99 | space |Δ| max | rt p50 | class ok | hung | rc≠0 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for acc in accs:
        lines.append(
            "| {name} | {b} | {sch} | {sent} | {rx} | {miss} | {l50} | {l99} | {lmax} | {s50} | {s99} | {smax} | {rt} | {ok} | {hung} | {rc} |".format(
                name=acc.name,
                b=acc.bursts,
                sch=acc.scheduled,
                sent=acc.sent,
                rx=acc.received,
                miss=acc.missed,
                l50=fmt(pct(acc.late, 50), 3),
                l99=fmt(pct(acc.late, 99), 3),
                lmax=fmt(max(acc.late) if acc.late else None, 3),
                s50=fmt(pct(acc.space_err, 50)),
                s99=fmt(pct(acc.space_err, 99)),
                smax=fmt(max(acc.space_err, key=abs) if acc.space_err else None),
                rt=fmt(pct(acc.rt, 50)),
                ok=f"{acc.correct}/{acc.compared}",
                hung=acc.hung,
                rc=acc.rc_bad + acc.crashed,
            )
        )
    lines.append("")
    lines.append("Lateness is the report's `late_us` converted to milliseconds (scheduler wake versus the shot deadline). Spacing error is `(sent[i+1]-sent[i]) - spacing` for consecutive indices that both went out. Class ok counts a match against the mock's logged kind (`429` matches engine `http_429`, `closed` matches `transport`).")
    lines.append("")
    lines.append("### Stop reasons")
    lines.append("")
    for acc in accs:
        bits = ", ".join(f"{k}={v}" for k, v in sorted(acc.stops.items()))
        lines.append(f"- **{acc.name}**: {bits or '—'}")
    lines.append("")
    lines.append("### Confusion (matched shots)")
    lines.append("")
    for acc in accs:
        lines.append(f"#### {acc.name}")
        lines.append("")
        lines.append(confusion_md(acc))
        if acc.unmatched_engine or acc.unmatched_mock:
            lines.append(
                f"Unmatched engine shots {acc.unmatched_engine}, unmatched mock orders {acc.unmatched_mock}."
            )
            lines.append("")
    lines.append("## Table 3 — tool versus queue-mock ground truth")
    lines.append("")
    lines.append(
        "Ground truth: W(s) = 150 + k·(s − (−900)) with W(0) = 800, so k = 650/900. "
        "Jitter is gaussian σ=19 ms. Reply lag is 9 ms and is not part of the stamp. "
        f"True s* (send whose configured stamp hits the gate) = {fmt(tool.get('true_s_star'), 3)} ms. "
        "solve_release uses T=0, the mock accept line. wave_level runs on class-11000 shots. "
        "k comes from estimator.doppler_k on (sent_gate_ms, create_gate_ms). "
        "Denoise center is wave_estimate on the latest reject cluster with a 40 ms gap. "
        "gate_edge is gate_on_send_axis on that wave's 11000 and ok shots."
    )
    lines.append("")
    lines.append("| metric | n | signed p50 (ms) | abs p50 | abs p90 | abs max |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for label, key in (
        ("W_hat − W(s_wave)", "W"),
        ("s*_hat − s*_true", "s_star"),
        ("denoise center − median W", "denoise"),
        ("gate crossing − s*_true", "gate"),
        ("k_hat − k_true", "k"),
    ):
        block = tool.get(key) or {}
        lines.append(
            "| {label} | {n} | {p50} | {a50} | {a90} | {mx} |".format(
                label=label,
                n=block.get("n", 0),
                p50=fmt(block.get("signed_p50"), 3),
                a50=fmt(block.get("abs_p50"), 3),
                a90=fmt(block.get("abs_p90"), 3),
                mx=fmt(block.get("abs_max"), 3),
            )
        )
    lines.append("")
    lines.append(
        f"Queue shots fed to the tool: {tool.get('shots')}. "
        f"Engine stamps present: {tool.get('stamped')}. Missing createDateTime: {tool.get('missing_stamp')}. "
        f"wave_level skips: {tool.get('skipped_wave_level')}. "
        f"gate_edge where: {tool.get('gate_where')}."
    )
    lines.append("")
    lines.append("## Anomalies")
    lines.append("")
    any_note = False
    for acc in accs:
        for note in acc.notes:
            any_note = True
            lines.append(f"### {acc.name}")
            lines.append("")
            lines.append("```")
            lines.append(note[:2000])
            lines.append("```")
            lines.append("")
    if not any_note:
        lines.append("No hung burst, crash, or nonzero engine exit was recorded.")
        lines.append("")
    lines.append("## Paths")
    lines.append("")
    lines.append(f"- `{QUEUE}`")
    lines.append(f"- `{ROOT / 'tools/oms-radar/mock/run_experiments.py'}`")
    lines.append(f"- `{REPORT_MD}`")
    lines.append(f"- `{OUT}/` (binary, reports, mock logs)")
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (OUT / "summary.json").write_text(
        json.dumps(
            {
                "bursts": bursts,
                "elapsed_s": time.time() - started,
                "scenarios": [
                    {
                        "name": a.name,
                        "bursts": a.bursts,
                        "waves": a.waves,
                        "scheduled": a.scheduled,
                        "sent": a.sent,
                        "received": a.received,
                        "missed": a.missed,
                        "hung": a.hung,
                        "crashed": a.crashed,
                        "rc_bad": a.rc_bad,
                        "correct": a.correct,
                        "compared": a.compared,
                        "late_p50": pct(a.late, 50),
                        "late_p99": pct(a.late, 99),
                        "late_max": max(a.late) if a.late else None,
                        "space_p50": pct(a.space_err, 50),
                        "space_p99": pct(a.space_err, 99),
                        "space_max_abs": max(a.space_err, key=abs) if a.space_err else None,
                        "rt_p50": pct(a.rt, 50),
                        "stops": a.stops,
                        "confusion": a.confusion,
                        "notes": a.notes,
                        "elapsed_s": a.elapsed_s,
                    }
                    for a in accs
                ],
                "tool": tool,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def main() -> None:
    if not BIN.is_file():
        raise SystemExit(f"missing binary {BIN} (build it under CARGO_TARGET_DIR first)")
    smoke = "--smoke" in sys.argv
    OUT.joinpath("reports").mkdir(parents=True, exist_ok=True)
    OUT.joinpath("logs").mkdir(parents=True, exist_ok=True)
    OUT.joinpath("mock").mkdir(parents=True, exist_ok=True)
    OUT.joinpath("home").mkdir(parents=True, exist_ok=True)
    started = time.time()
    print(f"BIN {BIN}", flush=True)
    accs: list[Acc] = []

    fast = Acc("fast")
    accs.append(fast)
    print("scenario fast", flush=True)
    run_stock(
        fast,
        repeats=1 if smoke else FAST_N,
        mode="fast",
        extra=None,
        shots=4,
        spacing=340,
        accounts=1,
        stagger=0,
        conns=2,
        spare=0,
        timeout_s=20,
        restart_each=False,
        cycle_rotate=False,
    )
    print(timing_cells(fast), flush=True)
    if smoke:
        print("smoke ok", flush=True)
        return

    split = Acc("split")
    accs.append(split)
    print("scenario split", flush=True)
    run_stock(split, repeats=SPLIT_N, mode="split", extra=None, shots=4, spacing=340, accounts=1, stagger=0, conns=2, spare=0, timeout_s=20, restart_each=False, cycle_rotate=False)

    slow = Acc("slowread")
    accs.append(slow)
    print("scenario slowread", flush=True)
    run_stock(slow, repeats=SLOW_N, mode="slowread", extra=None, shots=4, spacing=340, accounts=1, stagger=0, conns=3, spare=2, timeout_s=40, restart_each=False, cycle_rotate=False)

    cycle = Acc("cycle")
    accs.append(cycle)
    print("scenario cycle", flush=True)
    run_stock(cycle, repeats=CYCLE_N, mode="cycle", extra=None, shots=4, spacing=340, accounts=1, stagger=0, conns=2, spare=0, timeout_s=20, restart_each=True, cycle_rotate=True)

    interval = Acc("interval_200")
    accs.append(interval)
    print("scenario interval_200", flush=True)
    run_stock(interval, repeats=INTERVAL_N, mode="fast", extra={"MOCK_INTERVAL_MS": "300"}, shots=4, spacing=200, accounts=1, stagger=0, conns=2, spare=0, timeout_s=20, restart_each=False, cycle_rotate=False)

    gate_mid = Acc("gate_mid")
    accs.append(gate_mid)
    print("scenario gate_mid", flush=True)
    run_stock(
        gate_mid,
        repeats=GATE_MID_N,
        mode="fast",
        extra={"MOCK_ACCEPT_AFTER_MS": "500", "MOCK_BEFORE": "11000"},
        shots=4,
        spacing=340,
        accounts=1,
        stagger=0,
        conns=2,
        spare=0,
        timeout_s=20,
        restart_each=True,
        cycle_rotate=False,
    )

    gate_never = Acc("gate_never")
    accs.append(gate_never)
    print("scenario gate_never", flush=True)
    run_stock(
        gate_never,
        repeats=GATE_NEVER_N,
        mode="fast",
        extra={"MOCK_ACCEPT_AFTER_MS": "600000", "MOCK_BEFORE": "11000"},
        shots=4,
        spacing=340,
        accounts=1,
        stagger=0,
        conns=2,
        spare=0,
        timeout_s=20,
        restart_each=False,
        cycle_rotate=False,
    )

    multi = Acc("multi_fast")
    accs.append(multi)
    print("scenario multi_fast", flush=True)
    run_stock(multi, repeats=MULTI_WAVES, mode="fast", extra=None, shots=4, spacing=340, accounts=6, stagger=40, conns=2, spare=0, timeout_s=25, restart_each=False, cycle_rotate=False)

    cross = Acc("interval_cross")
    accs.append(cross)
    print("scenario interval_cross", flush=True)
    run_stock(
        cross,
        repeats=CROSS_WAVES,
        mode="fast",
        extra={"MOCK_INTERVAL_MS": "300"},
        shots=4,
        spacing=340,
        accounts=2,
        stagger=40,
        conns=2,
        spare=0,
        timeout_s=25,
        restart_each=True,
        cycle_rotate=False,
    )

    die = Acc("conn_die")
    accs.append(die)
    print("scenario conn_die", flush=True)
    die_rows = run_queue(die, mode="die", waves=DIE_N, accounts=1, timeout_s=20)
    del die_rows

    queue = Acc("queue")
    accs.append(queue)
    print("scenario queue", flush=True)
    waves = run_queue(queue, mode="queue", waves=QUEUE_WAVES, accounts=6, timeout_s=25)
    print("tool-on-mock", flush=True)
    tool = tool_on_mock(waves)
    commands = [
        "CARGO_TARGET_DIR=/tmp/oms-radar-mock/target nice -n 19 taskset -c 0,1 cargo test --offline -- --test-threads=2 --skip login_page_has_antiforgery_when_network_available --skip https_handshake_when_network_available --skip logs_and_reports_are_writable_and_disk_has_a_gigabyte",
        "CARGO_TARGET_DIR=/tmp/oms-radar-mock/target nice -n 19 taskset -c 0,1 cargo build --offline --release",
        "taskset -c 0,1 python3 tools/oms-radar/mock/run_experiments.py",
    ]
    write_report(accs, tool, started, commands)
    print(f"wrote {REPORT_MD}", flush=True)
    print(f"bursts {sum(a.bursts for a in accs)} elapsed {time.time() - started:.1f}s", flush=True)


if __name__ == "__main__":
    try:
        main()
    finally:
        kill_all()
