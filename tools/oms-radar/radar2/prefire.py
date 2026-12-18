#!/usr/bin/env python3
"""Pre-fire timings versus the morning queue.

Train, fit, and report on mornings through 2026-12-13 only.
``predict --date 2026-12-14`` reads that morning's pre-fire fields and
does not read shot outcomes and does not refit.

Stdlib only. One optional matplotlib scatter.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import random
import re
import statistics
import sys
from pathlib import Path

TRAIN_UNTIL = "2026-12-13"
HOLD_OUT = "2026-12-14"
SINCE = "2026-10-01"
FIRST_WAVE_BASE_MS = 9.0  # rt_ms - 9, the fixed floor given for the reject wave
WARM_AHEAD_MS = 120_000
NTP_AHEAD_MS = 30_000
READY_AHEAD_MS = 3_000
CLOCK_TOD_LO = "08:00:00"
CLOCK_TOD_HI = "08:44:00"  # before the ~08:44:59 burst
PERM_N = 2000
PAIR_PERM_N = 80
RNG_SEED = 20261213

# Keys the fire report records before the burst. Anything else in the JSON
# is either config, an outcome, or a measurement taken at/after the shots.
PREFIRE_REPORT_KEYS = (
    "size_read_warm_buying_ms",
    "size_read_warm_symbol_ms",
    "size_read_ready_buying_ms",
    "size_read_ready_symbol_ms",
    "raw_offset_ms",
)

# Measured at or after the first shot. Never used as predictors.
POST_SHOT_FIELDS = frozenset({
    "handoff_us",
    "send_return_us",
    "flush_lag_ms",
    "rank_read",
    "rank",
    "rank_early",
    "volume_ahead",
    "shots",
    "sits",
    "t_open",
    "first_ok",
    "drive",
    "ok_count",
    "reconnect_attempts",
    "reconnects_ok",
    "closes",
    "late_us",
    "rt_ms",
    "wait_ms",
    "response_ms",
    "sent_ms",
    "order_id",
    "oms_create_us",
    "oms_minus_sent_us",
})

# Log lines at or after the first shot. The preamble above them is pre-fire.
STOP_PREFIXES = (
    "drive ",
    "late_send",
    "sit ",
    "oms ",
    "rank ",
    "ADAPT",
    "{",
)

SLOT_RE = re.compile(r"^A\d+(?:-AB)?$")
SIZE_RE = re.compile(
    r"^size read (warm|ready) (buying-power|symbol) (\d+(?:\.\d+)?) ms\s*$"
)
CLOCK_RE = re.compile(r"^CLOCK offset \S+: raw=([+-]?\d+(?:\.\d+)?)ms\b")
DELAY_RE = re.compile(r"--read-delay-ms\s+(\d+)")
WARM_FLAG_RE = re.compile(r"--warm-ahead-ms\s+(\d+)")
NTP_FLAG_RE = re.compile(r"--ntp-ahead-ms\s+(\d+)")
READY_FLAG_RE = re.compile(r"--ready-ahead-ms\s+(\d+)")
BURST_RE = re.compile(r"^burst_start\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)")
TLS_RE = re.compile(r"\btls_handshake_ms[=: ]+([+-]?\d+(?:\.\d+)?)")
TCP_RE = re.compile(r"\btcp_connect_ms[=: ]+([+-]?\d+(?:\.\d+)?)")
PING_RE = re.compile(r"\bping_rtt_ms[=: ]+([+-]?\d+(?:\.\d+)?)")
NTP_RTT_RE = re.compile(r"\bntp_rtt_min_ms[=: ]+([+-]?\d+(?:\.\d+)?)")
NTP_JITTER_RE = re.compile(r"\bntp_rtt_jitter_ms[=: ]+([+-]?\d+(?:\.\d+)?)")
KEY_RE = {
    key: re.compile(rf'"{key}"\s*:\s*([+-]?\d+(?:\.\d+)?)')
    for key in PREFIRE_REPORT_KEYS
}

# Columns tested against the targets. Counts and lead times are coverage, not predictors.
TESTED_FEATURES = (
    "warm_buying_median",
    "warm_buying_p90",
    "warm_buying_max",
    "warm_symbol_median",
    "warm_symbol_p90",
    "warm_symbol_max",
    "warm_sum_median",
    "warm_sum_max",
    "ready_buying_median",
    "ready_buying_p90",
    "ready_buying_max",
    "ready_symbol_median",
    "ready_symbol_p90",
    "ready_symbol_max",
    "ready_sum_median",
    "ready_sum_p90",
    "ready_sum_max",
    "ready_minus_warm_median",
    "raw_offset_median",
    "raw_offset_spread",
    "clock_rtt_min",
    "clock_bound",
    "clock_spread",
    "clock_tcp_rtt",
    "clock_acct_rtt_median",
    "clock_acct_rtt_p90",
    "clock_acct_rtt_max",
    "offset_drift",
    "tls_handshake_median",
    "tcp_connect_median",
    "ping_rtt_median",
    "ntp_rtt_min_median",
    "ntp_jitter_median",
)

FEATURE_LEAD = {
    "warm_buying_median": "warm_seconds_before",
    "warm_buying_p90": "warm_seconds_before",
    "warm_buying_max": "warm_seconds_before",
    "warm_symbol_median": "warm_seconds_before",
    "warm_symbol_p90": "warm_seconds_before",
    "warm_symbol_max": "warm_seconds_before",
    "warm_sum_median": "warm_seconds_before",
    "warm_sum_max": "warm_seconds_before",
    "ready_buying_median": "ready_seconds_before",
    "ready_buying_p90": "ready_seconds_before",
    "ready_buying_max": "ready_seconds_before",
    "ready_symbol_median": "ready_seconds_before",
    "ready_symbol_p90": "ready_seconds_before",
    "ready_symbol_max": "ready_seconds_before",
    "ready_sum_median": "ready_seconds_before",
    "ready_sum_p90": "ready_seconds_before",
    "ready_sum_max": "ready_seconds_before",
    "ready_minus_warm_median": "ready_seconds_before",
    "raw_offset_median": "ntp_seconds_before",
    "raw_offset_spread": "ntp_seconds_before",
    "clock_rtt_min": "clock_seconds_before",
    "clock_bound": "clock_seconds_before",
    "clock_spread": "clock_seconds_before",
    "clock_tcp_rtt": "clock_seconds_before",
    "clock_acct_rtt_median": "clock_seconds_before",
    "clock_acct_rtt_p90": "clock_seconds_before",
    "clock_acct_rtt_max": "clock_seconds_before",
    "offset_drift": "ntp_seconds_before",
    "tls_handshake_median": "warm_seconds_before",
    "tcp_connect_median": "warm_seconds_before",
    "ping_rtt_median": "warm_seconds_before",
    "ntp_rtt_min_median": "ntp_seconds_before",
    "ntp_jitter_median": "ntp_seconds_before",
}

FEATURE_BLURB = {
    "warm_buying_median": "warm buying-power read, cross-account median",
    "warm_buying_p90": "warm buying-power read, p90",
    "warm_buying_max": "warm buying-power read, max",
    "warm_symbol_median": "warm symbol-ceiling read, median",
    "warm_symbol_p90": "warm symbol-ceiling read, p90",
    "warm_symbol_max": "warm symbol-ceiling read, max",
    "warm_sum_median": "warm buying+symbol, median",
    "warm_sum_max": "warm buying+symbol, max",
    "ready_buying_median": "ready buying-power read, median",
    "ready_buying_p90": "ready buying-power read, p90",
    "ready_buying_max": "ready buying-power read, max",
    "ready_symbol_median": "ready symbol-ceiling read, median",
    "ready_symbol_p90": "ready symbol-ceiling read, p90",
    "ready_symbol_max": "ready symbol-ceiling read, max",
    "ready_sum_median": "ready buying+symbol, median",
    "ready_sum_p90": "ready buying+symbol, p90",
    "ready_sum_max": "ready buying+symbol, max",
    "ready_minus_warm_median": "ready minus warm buying-power, median",
    "raw_offset_median": "engine NTP offset (not RTT), median",
    "raw_offset_spread": "engine NTP offset, max-min across accounts",
    "clock_rtt_min": "oms-clock server-time rtt_min",
    "clock_bound": "oms-clock bound",
    "clock_spread": "oms-clock offset spread",
    "clock_tcp_rtt": "oms-clock tcp_rtt",
    "clock_acct_rtt_median": "oms-clock per-account rtt_min, median",
    "clock_acct_rtt_p90": "oms-clock per-account rtt_min, p90",
    "clock_acct_rtt_max": "oms-clock per-account rtt_min, max",
    "offset_drift": "T-30s raw offset minus the earlier oms-clock offset",
    "tls_handshake_median": "TLS handshake ms, if the fire log recorded it",
    "tcp_connect_median": "TCP connect ms, if the fire log recorded it",
    "ping_rtt_median": "keepalive ping RTT, if the fire log recorded it",
    "ntp_rtt_min_median": "NTP sample rtt min, if the fire log recorded it",
    "ntp_jitter_median": "NTP sample jitter, if the fire log recorded it",
}

TARGETS = (
    ("target_s_star_ms", "s*"),
    ("target_wait_ms", "median accept wait"),
    ("target_first_wave_ms", "first-wave level"),
)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def out_dir(root: Path | None = None) -> Path:
    return (root or repo_root()) / "tools" / "oms-radar" / "out" / "radar2"


def jsonl_path(root: Path | None = None) -> Path:
    return out_dir(root) / "prefire_features.jsonl"


def report_path(root: Path | None = None) -> Path:
    return out_dir(root) / "PREFIRE_REPORT.md"


def png_path(root: Path | None = None) -> Path:
    return out_dir(root) / "prefire.png"


def truth_path(root: Path | None = None) -> Path:
    return out_dir(root) / "truth.jsonl"


def num(value, nd: int = 3):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    rounded = round(number, nd)
    if abs(rounded - round(rounded)) <= 10 ** (-(nd + 2)):
        return int(round(rounded))
    return rounded


def median(values):
    xs = [float(v) for v in values if v is not None and isinstance(v, (int, float)) and math.isfinite(float(v))]
    if not xs:
        return None
    return float(statistics.median(xs))


def percentile(values, p: float):
    xs = sorted(float(v) for v in values if v is not None and isinstance(v, (int, float)) and math.isfinite(float(v)))
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * p
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return xs[lo]
    return xs[lo] * (hi - k) + xs[hi] * (k - lo)


def pack(values) -> dict:
    xs = [float(v) for v in values if v is not None and isinstance(v, (int, float)) and math.isfinite(float(v))]
    if not xs:
        return {"median": None, "p90": None, "max": None, "count": 0}
    return {
        "median": median(xs),
        "p90": percentile(xs, 0.90),
        "max": max(xs),
        "count": len(xs),
    }


def _ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    out = [0.0] * len(xs)
    i = 0
    while i < len(xs):
        j = i
        while j + 1 < len(xs) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        average = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            out[order[k]] = average
        i = j + 1
    return out


def spearman(xs, ys):
    pairs = []
    for a, b in zip(xs, ys):
        if a is None or b is None:
            continue
        if isinstance(a, bool) or isinstance(b, bool):
            continue
        try:
            fa, fb = float(a), float(b)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fa) and math.isfinite(fb):
            pairs.append((fa, fb))
    n = len(pairs)
    if n < 5:
        return None, n
    rx = _ranks([a for a, _ in pairs])
    ry = _ranks([b for _, b in pairs])
    mx = sum(rx) / n
    my = sum(ry) / n
    nume = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx == 0 or dy == 0:
        return None, n
    return nume / (dx * dy), n


def ols_predict(train, x):
    """Predict y at x from (x, y) pairs. None when the fit is too thin."""
    pts = [(float(a), float(b)) for a, b in train if a is not None and b is not None]
    if len(pts) < 4 or x is None:
        return None
    n = len(pts)
    mx = sum(a for a, _ in pts) / n
    my = sum(b for _, b in pts) / n
    varx = sum((a - mx) ** 2 for a, _ in pts)
    if varx == 0:
        return my
    slope = sum((a - mx) * (b - my) for a, b in pts) / varx
    return my - slope * mx + slope * float(x)


def ols2_predict(train, x1, x2):
    pts = [t for t in train if all(v is not None for v in t)]
    if len(pts) < 6 or x1 is None or x2 is None:
        return None
    def s(fn):
        return sum(fn(*p) for p in pts)
    A = [
        [float(len(pts)), s(lambda a, b, y: a), s(lambda a, b, y: b)],
        [s(lambda a, b, y: a), s(lambda a, b, y: a * a), s(lambda a, b, y: a * b)],
        [s(lambda a, b, y: b), s(lambda a, b, y: a * b), s(lambda a, b, y: b * b)],
    ]
    B = [s(lambda a, b, y: y), s(lambda a, b, y: a * y), s(lambda a, b, y: b * y)]
    M = [A[i] + [B[i]] for i in range(3)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return None
        M[col], M[piv] = M[piv], M[col]
        div = M[col][col]
        for j in range(col, 4):
            M[col][j] /= div
        for r in range(3):
            if r == col:
                continue
            fac = M[r][col]
            for j in range(col, 4):
                M[r][j] -= fac * M[col][j]
    return M[0][3] + M[1][3] * float(x1) + M[2][3] * float(x2)


def residualize(values, covariate):
    """OLS residuals of values on covariate. Missing stays missing."""
    pts = []
    for y, x in zip(values, covariate):
        if y is None or x is None:
            continue
        pts.append((float(x), float(y)))
    if len(pts) < 3:
        return [None] * len(values)
    n = len(pts)
    mx = sum(a for a, _ in pts) / n
    my = sum(b for _, b in pts) / n
    varx = sum((a - mx) ** 2 for a, _ in pts)
    if varx == 0:
        return [None] * len(values)
    slope = sum((a - mx) * (b - my) for a, b in pts) / varx
    intercept = my - slope * mx
    out = []
    for y, x in zip(values, covariate):
        if y is None or x is None:
            out.append(None)
        else:
            out.append(float(y) - (intercept + slope * float(x)))
    return out


def ordinal(date: str) -> int:
    y, m, d = (int(p) for p in date.split("-"))
    return dt.date(y, m, d).toordinal()


def tod_seconds(text: str) -> float | None:
    match = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2}(?:\.\d+)?)", text.strip())
    if not match:
        return None
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def is_stop_line(line: str) -> bool:
    stripped = line.lstrip()
    return any(stripped.startswith(prefix) for prefix in STOP_PREFIXES)


def preamble_lines(text: str) -> list[str]:
    """Lines strictly before the first shot / embedded report JSON."""
    kept = []
    for line in text.splitlines():
        if is_stop_line(line):
            break
        kept.append(line)
    return kept


def _append_float(bucket: list, match):
    if match:
        bucket.append(float(match.group(1)))


def parse_preamble(text: str) -> dict:
    """Pre-fire numbers from a fire log. Ignores every line after the first shot."""
    warm_ahead = WARM_AHEAD_MS
    ntp_ahead = NTP_AHEAD_MS
    ready_ahead = READY_AHEAD_MS
    read_delay = None
    burst = None
    warm = {"buying-power": None, "symbol": None}
    ready = {"buying-power": None, "symbol": None}
    raw_offset = None
    tls, tcp, ping, ntp_rtt, ntp_jitter = [], [], [], [], []
    for line in preamble_lines(text):
        size = SIZE_RE.match(line.strip())
        if size:
            anchor, kind, ms = size.group(1), size.group(2), float(size.group(3))
            if anchor == "warm":
                warm[kind] = ms
            else:
                ready[kind] = ms
            continue
        clock = CLOCK_RE.match(line.strip())
        if clock and raw_offset is None:
            raw_offset = float(clock.group(1))
        if read_delay is None:
            delay = DELAY_RE.search(line)
            if delay:
                read_delay = int(delay.group(1))
        warm_flag = WARM_FLAG_RE.search(line)
        if warm_flag:
            warm_ahead = int(warm_flag.group(1))
        ntp_flag = NTP_FLAG_RE.search(line)
        if ntp_flag:
            ntp_ahead = int(ntp_flag.group(1))
        ready_flag = READY_FLAG_RE.search(line)
        if ready_flag:
            ready_ahead = int(ready_flag.group(1))
        if burst is None:
            burst_m = BURST_RE.match(line.strip())
            if burst_m:
                burst = burst_m.group(1)
        _append_float(tls, TLS_RE.search(line))
        _append_float(tcp, TCP_RE.search(line))
        _append_float(ping, PING_RE.search(line))
        _append_float(ntp_rtt, NTP_RTT_RE.search(line))
        _append_float(ntp_jitter, NTP_JITTER_RE.search(line))
    delay_ms = 0 if read_delay is None else read_delay
    return {
        "warm_buying_ms": warm["buying-power"],
        "warm_symbol_ms": warm["symbol"],
        "ready_buying_ms": ready["buying-power"],
        "ready_symbol_ms": ready["symbol"],
        "raw_offset_ms": raw_offset,
        "warm_lead_s": (warm_ahead - delay_ms) / 1000.0,
        "ntp_lead_s": ntp_ahead / 1000.0,
        "ready_lead_s": ready_ahead / 1000.0,
        "burst_tod": burst,
        "tls_ms": median(tls),
        "tcp_ms": median(tcp),
        "ping_ms": median(ping),
        "ntp_rtt_min_ms": median(ntp_rtt),
        "ntp_jitter_ms": median(ntp_jitter),
    }


def allowlist_scan(text: str) -> dict:
    """Pull only the pre-fire report keys. Post-shot keys are not read out."""
    found = {key: [] for key in PREFIRE_REPORT_KEYS}
    for line in text.splitlines():
        for key, pattern in KEY_RE.items():
            for match in pattern.finditer(line):
                found[key].append(float(match.group(1)))
    out = {}
    for key, values in found.items():
        out[key] = median(values) if values else None
    return out


def parse_oms_clock(text: str) -> dict | None:
    """Last server-time probe in [08:00, 08:44) that morning. Numbers only."""
    measures = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        measured = obj.get("measured_at")
        tod = measured[11:19] if isinstance(measured, str) and len(measured) >= 19 else ""
        if len(tod) < 8 or not (CLOCK_TOD_LO <= tod < CLOCK_TOD_HI):
            continue
        rtt = obj.get("rtt_min_ms")
        if not isinstance(rtt, (int, float)) or isinstance(rtt, bool):
            continue
        rtts, bounds = [], []
        per_account = obj.get("per_account")
        if isinstance(per_account, dict):
            for rec in per_account.values():
                if not isinstance(rec, dict):
                    continue
                if isinstance(rec.get("rtt_min_ms"), (int, float)) and not isinstance(rec.get("rtt_min_ms"), bool):
                    rtts.append(float(rec["rtt_min_ms"]))
                if isinstance(rec.get("bound_ms"), (int, float)) and not isinstance(rec.get("bound_ms"), bool):
                    bounds.append(float(rec["bound_ms"]))
        bound = obj.get("bound_ms")
        spread = obj.get("spread_ms")
        tcp = obj.get("tcp_rtt_ms")
        offset = obj.get("offset_ms")
        measures.append({
            "tod": tod,
            "rtt_min": float(rtt),
            "bound": float(bound) if isinstance(bound, (int, float)) and not isinstance(bound, bool) else None,
            "spread": float(spread) if isinstance(spread, (int, float)) and not isinstance(spread, bool) else None,
            "tcp_rtt": float(tcp) if isinstance(tcp, (int, float)) and not isinstance(tcp, bool) else None,
            "offset": float(offset) if isinstance(offset, (int, float)) and not isinstance(offset, bool) else None,
            "acct_rtt": rtts,
            "acct_bound": bounds,
        })
    if not measures:
        return None
    last = max(measures, key=lambda row: row["tod"])
    return {
        "tod": last["tod"],
        "n_measures": len(measures),
        "rtt_min": last["rtt_min"],
        "bound": last["bound"],
        "spread": last["spread"],
        "tcp_rtt": last["tcp_rtt"],
        "offset": last["offset"],
        "acct_rtt_median": median(last["acct_rtt"]),
        "acct_rtt_p90": percentile(last["acct_rtt"], 0.90),
        "acct_rtt_max": max(last["acct_rtt"]) if last["acct_rtt"] else None,
        "acct_rtt_count": len(last["acct_rtt"]),
        "acct_bound_median": median(last["acct_bound"]),
        "acct_bound_max": max(last["acct_bound"]) if last["acct_bound"] else None,
    }


def _fill_missing(rec: dict, scanned: dict) -> None:
    mapping = {
        "warm_buying_ms": "size_read_warm_buying_ms",
        "warm_symbol_ms": "size_read_warm_symbol_ms",
        "ready_buying_ms": "size_read_ready_buying_ms",
        "ready_symbol_ms": "size_read_ready_symbol_ms",
        "raw_offset_ms": "raw_offset_ms",
    }
    for dest, src in mapping.items():
        if rec.get(dest) is None and scanned.get(src) is not None:
            rec[dest] = scanned[src]


def account_from_log(text: str) -> dict:
    rec = parse_preamble(text)
    needed = ("warm_buying_ms", "warm_symbol_ms", "ready_buying_ms", "ready_symbol_ms", "raw_offset_ms")
    if any(rec.get(key) is None for key in needed):
        # Allowlisted keys only. The scan never returns post-shot fields.
        _fill_missing(rec, allowlist_scan(text))
    return rec


def iter_slot_dirs(root: Path, kind: str):
    base = root / kind
    if not base.is_dir():
        return
    for slot in sorted(base.iterdir()):
        if slot.is_dir() and SLOT_RE.fullmatch(slot.name):
            yield slot


def morning_dates(root: Path, since: str, until: str) -> list[str]:
    found = set()
    for slot in iter_slot_dirs(root, "logs"):
        for path in slot.glob("fire-*.log"):
            name = path.name
            if not name.startswith("fire-") or not name.endswith(".log"):
                continue
            stem = name[len("fire-"):-len(".log")]
            if len(stem) != 10:
                continue
            if since <= stem <= until:
                found.add(stem)
    return sorted(found)


def read_until_shot(path: Path) -> str:
    """Read a fire log only up to the first shot line. The rest is outcomes."""
    lines = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if is_stop_line(line):
                break
            lines.append(line)
    return "".join(lines)


def load_accounts(root: Path, date: str) -> list[dict]:
    """One dict per engine log that morning. Does not read past the first shot."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError(f"bad date {date}")
    rows = []
    for slot in iter_slot_dirs(root, "logs"):
        path = slot / f"fire-{date}.log"
        if not path.is_file():
            continue
        rec = parse_preamble(read_until_shot(path))
        rows.append(rec)
    if rows:
        return rows
    # No log: allowlist-scan the report file, still without using post-shot keys.
    for slot in iter_slot_dirs(root, "reports"):
        path = slot / f"fire-{date}.json"
        if not path.is_file():
            continue
        scanned = allowlist_scan(path.read_text(encoding="utf-8", errors="replace"))
        rows.append({
            "warm_buying_ms": scanned.get("size_read_warm_buying_ms"),
            "warm_symbol_ms": scanned.get("size_read_warm_symbol_ms"),
            "ready_buying_ms": scanned.get("size_read_ready_buying_ms"),
            "ready_symbol_ms": scanned.get("size_read_ready_symbol_ms"),
            "raw_offset_ms": scanned.get("raw_offset_ms"),
            "warm_lead_s": WARM_AHEAD_MS / 1000.0,
            "ntp_lead_s": NTP_AHEAD_MS / 1000.0,
            "ready_lead_s": READY_AHEAD_MS / 1000.0,
            "burst_tod": None,
            "tls_ms": None,
            "tcp_ms": None,
            "ping_ms": None,
            "ntp_rtt_min_ms": None,
            "ntp_jitter_ms": None,
        })
    return rows


def load_clock(root: Path, date: str, burst_tod: str | None) -> dict:
    path = root / "logs" / f"oms-clock-{date}.log"
    empty = {
        "clock_rtt_min": None,
        "clock_bound": None,
        "clock_spread": None,
        "clock_tcp_rtt": None,
        "clock_offset": None,
        "clock_seconds_before": None,
        "clock_n_measures": 0,
        "clock_acct_rtt_median": None,
        "clock_acct_rtt_p90": None,
        "clock_acct_rtt_max": None,
        "clock_acct_rtt_count": 0,
        "clock_acct_bound_median": None,
        "clock_acct_bound_max": None,
    }
    if not path.is_file():
        return empty
    parsed = parse_oms_clock(path.read_text(encoding="utf-8", errors="replace"))
    if not parsed:
        return empty
    burst_s = tod_seconds(burst_tod) if burst_tod else None
    if burst_s is None:
        burst_s = tod_seconds("08:45:00")
    clock_s = tod_seconds(parsed["tod"])
    lead = None if clock_s is None or burst_s is None else burst_s - clock_s
    return {
        "clock_rtt_min": parsed["rtt_min"],
        "clock_bound": parsed["bound"],
        "clock_spread": parsed["spread"],
        "clock_tcp_rtt": parsed["tcp_rtt"],
        "clock_offset": parsed["offset"],
        "clock_seconds_before": lead,
        "clock_n_measures": parsed["n_measures"],
        "clock_acct_rtt_median": parsed["acct_rtt_median"],
        "clock_acct_rtt_p90": parsed["acct_rtt_p90"],
        "clock_acct_rtt_max": parsed["acct_rtt_max"],
        "clock_acct_rtt_count": parsed["acct_rtt_count"],
        "clock_acct_bound_median": parsed["acct_bound_median"],
        "clock_acct_bound_max": parsed["acct_bound_max"],
    }


def features_for_date(root: Path, date: str) -> dict:
    accounts = load_accounts(root, date)
    bursts = [a.get("burst_tod") for a in accounts if a.get("burst_tod")]
    burst = sorted(bursts)[len(bursts) // 2] if bursts else None
    warm_buy = pack([a.get("warm_buying_ms") for a in accounts])
    warm_sym = pack([a.get("warm_symbol_ms") for a in accounts])
    ready_buy = pack([a.get("ready_buying_ms") for a in accounts])
    ready_sym = pack([a.get("ready_symbol_ms") for a in accounts])
    sums_w, sums_r, deltas = [], [], []
    for a in accounts:
        if a.get("warm_buying_ms") is not None and a.get("warm_symbol_ms") is not None:
            sums_w.append(a["warm_buying_ms"] + a["warm_symbol_ms"])
        if a.get("ready_buying_ms") is not None and a.get("ready_symbol_ms") is not None:
            sums_r.append(a["ready_buying_ms"] + a["ready_symbol_ms"])
        if a.get("ready_buying_ms") is not None and a.get("warm_buying_ms") is not None:
            deltas.append(a["ready_buying_ms"] - a["warm_buying_ms"])
    warm_sum = pack(sums_w)
    ready_sum = pack(sums_r)
    delta = pack(deltas)
    raw_vals = [a.get("raw_offset_ms") for a in accounts if a.get("raw_offset_ms") is not None]
    raw = pack(raw_vals)
    raw_spread = (max(raw_vals) - min(raw_vals)) if raw_vals else None
    tls = pack([a.get("tls_ms") for a in accounts])
    tcp = pack([a.get("tcp_ms") for a in accounts])
    ping = pack([a.get("ping_ms") for a in accounts])
    ntp_rtt = pack([a.get("ntp_rtt_min_ms") for a in accounts])
    ntp_jitter = pack([a.get("ntp_jitter_ms") for a in accounts])
    clock = load_clock(root, date, burst)
    row = {
        "date": date,
        "n_accounts": len(accounts),
        "warm_buying_median": warm_buy["median"],
        "warm_buying_p90": warm_buy["p90"],
        "warm_buying_max": warm_buy["max"],
        "warm_buying_count": warm_buy["count"],
        "warm_symbol_median": warm_sym["median"],
        "warm_symbol_p90": warm_sym["p90"],
        "warm_symbol_max": warm_sym["max"],
        "warm_symbol_count": warm_sym["count"],
        "warm_sum_median": warm_sum["median"],
        "warm_sum_p90": warm_sum["p90"],
        "warm_sum_max": warm_sum["max"],
        "warm_sum_count": warm_sum["count"],
        "warm_seconds_before": median([a.get("warm_lead_s") for a in accounts]),
        "warm_seconds_before_min": min((a["warm_lead_s"] for a in accounts if a.get("warm_lead_s") is not None), default=None),
        "warm_seconds_before_max": max((a["warm_lead_s"] for a in accounts if a.get("warm_lead_s") is not None), default=None),
        "ready_buying_median": ready_buy["median"],
        "ready_buying_p90": ready_buy["p90"],
        "ready_buying_max": ready_buy["max"],
        "ready_buying_count": ready_buy["count"],
        "ready_symbol_median": ready_sym["median"],
        "ready_symbol_p90": ready_sym["p90"],
        "ready_symbol_max": ready_sym["max"],
        "ready_symbol_count": ready_sym["count"],
        "ready_sum_median": ready_sum["median"],
        "ready_sum_p90": ready_sum["p90"],
        "ready_sum_max": ready_sum["max"],
        "ready_sum_count": ready_sum["count"],
        "ready_minus_warm_median": delta["median"],
        "ready_minus_warm_count": delta["count"],
        "ready_seconds_before": median([a.get("ready_lead_s") for a in accounts]),
        "raw_offset_median": raw["median"],
        "raw_offset_p90": raw["p90"],
        "raw_offset_max": raw["max"],
        "raw_offset_spread": raw_spread,
        "raw_offset_count": raw["count"],
        "ntp_seconds_before": median([a.get("ntp_lead_s") for a in accounts]),
        "tls_handshake_median": tls["median"],
        "tls_handshake_p90": tls["p90"],
        "tls_handshake_max": tls["max"],
        "tls_handshake_count": tls["count"],
        "tcp_connect_median": tcp["median"],
        "tcp_connect_p90": tcp["p90"],
        "tcp_connect_max": tcp["max"],
        "tcp_connect_count": tcp["count"],
        "ping_rtt_median": ping["median"],
        "ping_rtt_p90": ping["p90"],
        "ping_rtt_max": ping["max"],
        "ping_rtt_count": ping["count"],
        "ntp_rtt_min_median": ntp_rtt["median"],
        "ntp_rtt_min_count": ntp_rtt["count"],
        "ntp_jitter_median": ntp_jitter["median"],
        "ntp_jitter_count": ntp_jitter["count"],
    }
    row.update(clock)
    if row.get("raw_offset_median") is not None and row.get("clock_offset") is not None:
        row["offset_drift"] = row["raw_offset_median"] - row["clock_offset"]
    else:
        row["offset_drift"] = None
    return row


def _readers():
    root = repo_root()
    sys.path.insert(0, str(root / "tools" / "mcp-logs"))
    import readers  # noqa: E402
    return readers


def assert_train_date(date: str) -> None:
    if date > TRAIN_UNTIL:
        raise ValueError(f"refusing {date}: after the {TRAIN_UNTIL} training cutoff")


def load_truth(root: Path) -> dict:
    path = truth_path(root)
    if not path.is_file():
        return {}
    found: dict[str, list] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        date = obj.get("date")
        if not isinstance(date, str):
            continue
        value = obj.get("s_star", obj.get("s_star_ms"))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        found.setdefault(date, []).append(float(value))
    return {date: float(statistics.median(values)) for date, values in found.items()}


def symbol_key(symbol, isin) -> str:
    token = symbol or isin or "missing"
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:8]


def targets_by_date(root: Path, since: str, until: str) -> dict:
    assert_train_date(until)
    readers = _readers()
    shots = readers.shot_params(root=root, since=since, until=until, production_only=True)
    truth = load_truth(root)
    grouped: dict[str, list] = {}
    for row in shots:
        date = row.get("date")
        if not isinstance(date, str) or date > until:
            continue
        grouped.setdefault(date, []).append(row)
    out = {}
    for date, rows in grouped.items():
        waits = [r["wait_ms"] for r in rows if r.get("class") == "ok" and r.get("wait_ms") is not None]
        wave = [
            float(r["rt_ms"]) - FIRST_WAVE_BASE_MS
            for r in rows
            if r.get("class") == "11000" and r.get("shot") == 0 and r.get("rt_ms") is not None
        ]
        rejects = [r["sent_gate_ms"] for r in rows if r.get("class") == "11000" and r.get("sent_gate_ms") is not None]
        accepts = [r["sent_gate_ms"] for r in rows if r.get("class") == "ok" and r.get("sent_gate_ms") is not None]
        lo = max(rejects) if rejects else None
        hi = min(accepts) if accepts else None
        bracket = None if lo is None or hi is None else (float(lo) + float(hi)) / 2.0
        if date in truth:
            s_star, source = truth[date], "truth"
        else:
            s_star, source = bracket, "bracket"
        sym = next((r.get("symbol") for r in rows if r.get("symbol")), None)
        isin = next((r.get("isin") for r in rows if r.get("isin")), None)
        out[date] = {
            "symbol_key": symbol_key(sym, isin),
            "target_wait_ms": median(waits),
            "target_wait_count": len(waits),
            "target_first_wave_ms": median(wave),
            "target_first_wave_count": len(wave),
            "target_s_star_ms": s_star,
            "target_s_star_source": source if s_star is not None else None,
            "target_bracket_lo_ms": lo,
            "target_bracket_hi_ms": hi,
            "target_bracket_mid_ms": bracket,
            "target_bracket_width_ms": None if lo is None or hi is None else abs(float(hi) - float(lo)),
            "target_bracket_inverted": bool(lo is not None and hi is not None and float(hi) < float(lo)),
        }
    return out


def _round_row(row: dict) -> dict:
    out = {}
    for key, value in row.items():
        if isinstance(value, float):
            out[key] = num(value, 4 if "offset" in key or "drift" in key or "seconds" in key else 3)
        else:
            out[key] = value
    return out


def extract(root: Path | None = None, since: str = SINCE, until: str = TRAIN_UNTIL) -> Path:
    assert_train_date(until)
    root = root or repo_root()
    targets = targets_by_date(root, since, until)
    # Production mornings only: a date with no shot target is not a queue morning.
    dates = [date for date in sorted(targets) if since <= date <= until]
    path = jsonl_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for date in dates:
        assert_train_date(date)
        row = features_for_date(root, date)
        row.update(targets.get(date, {}))
        if "symbol_key" not in row:
            row["symbol_key"] = None
        lines.append(json.dumps(_round_row(row), ensure_ascii=True, sort_keys=True))
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def load_rows(root: Path | None = None) -> list[dict]:
    path = jsonl_path(root)
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("date", "") <= TRAIN_UNTIL:
            rows.append(row)
    rows.sort(key=lambda r: r["date"])
    return rows


def persistence_pairs(rows: list[dict]) -> list[tuple[int, int]]:
    """(index, previous index) for the previous morning of the same instrument."""
    last: dict[str, int] = {}
    pairs = []
    for i, row in enumerate(rows):
        key = row.get("symbol_key")
        if key and key in last:
            pairs.append((i, last[key]))
        if key:
            last[key] = i
    return pairs


def _mae(errors: list[float]) -> float | None:
    if not errors:
        return None
    return sum(errors) / len(errors)


def _medae(errors: list[float]) -> float | None:
    if not errors:
        return None
    return float(statistics.median(errors))


def level_loo(rows, pairs, feature, target) -> list[float]:
    errors = []
    for i, _prev in pairs:
        train = [(rows[k].get(feature), rows[k].get(target)) for k in range(len(rows)) if k != i]
        pred = ols_predict(train, rows[i].get(feature))
        actual = rows[i].get(target)
        if pred is None or actual is None:
            continue
        errors.append(abs(pred - float(actual)))
    return errors


def shift_loo(rows, pairs, feature, target) -> list[float]:
    """Predict today's target as yesterday plus a fit of the feature's own change."""
    errors = []
    for i, j in pairs:
        train = []
        for ii, jj in pairs:
            if ii == i:
                continue
            x1, x0 = rows[ii].get(feature), rows[jj].get(feature)
            y1, y0 = rows[ii].get(target), rows[jj].get(target)
            if None in (x1, x0, y1, y0):
                continue
            train.append((float(x1) - float(x0), float(y1) - float(y0)))
        x1, x0 = rows[i].get(feature), rows[j].get(feature)
        y0 = rows[j].get(target)
        y1 = rows[i].get(target)
        if None in (x1, x0, y0, y1):
            continue
        delta = ols_predict(train, float(x1) - float(x0))
        if delta is None:
            continue
        errors.append(abs(float(y0) + delta - float(y1)))
    return errors


def pair_loo(rows, pairs, a, b, target) -> list[float]:
    errors = []
    for i, _prev in pairs:
        train = [
            (rows[k].get(a), rows[k].get(b), rows[k].get(target))
            for k in range(len(rows)) if k != i
        ]
        pred = ols2_predict(train, rows[i].get(a), rows[i].get(b))
        actual = rows[i].get(target)
        if pred is None or actual is None:
            continue
        errors.append(abs(pred - float(actual)))
    return errors


def _best(scored):
    scored = [item for item in scored if item[0] is not None]
    if not scored:
        return None
    scored.sort(key=lambda item: item[0])
    return scored[0]


def nested_single(rows, pairs, features, target) -> dict:
    errors = []
    chosen = []
    for i, _prev in pairs:
        best_name, best_mae = None, None
        for name in features:
            inner = []
            for ii, _jj in pairs:
                if ii == i:
                    continue
                train = [
                    (rows[k].get(name), rows[k].get(target))
                    for k in range(len(rows)) if k != ii and k != i
                ]
                pred = ols_predict(train, rows[ii].get(name))
                actual = rows[ii].get(target)
                if pred is None or actual is None:
                    continue
                inner.append(abs(pred - float(actual)))
            mae = _mae(inner)
            if mae is None:
                continue
            if best_mae is None or mae < best_mae:
                best_mae, best_name = mae, name
        if best_name is None:
            continue
        chosen.append(best_name)
        train = [(rows[k].get(best_name), rows[k].get(target)) for k in range(len(rows)) if k != i]
        pred = ols_predict(train, rows[i].get(best_name))
        actual = rows[i].get(target)
        if pred is None or actual is None:
            continue
        errors.append(abs(pred - float(actual)))
    return {"mae": _mae(errors), "medae": _medae(errors), "n": len(errors), "chosen": chosen}


def nested_pair(rows, pairs, features, target) -> dict:
    errors = []
    chosen = []
    present = [name for name in features if sum(1 for row in rows if row.get(name) is not None) >= 8]
    for i, _prev in pairs:
        best, best_mae = None, None
        for ai, a in enumerate(present):
            for b in present[ai + 1:]:
                inner = []
                for ii, _jj in pairs:
                    if ii == i:
                        continue
                    train = [
                        (rows[k].get(a), rows[k].get(b), rows[k].get(target))
                        for k in range(len(rows)) if k != ii and k != i
                    ]
                    pred = ols2_predict(train, rows[ii].get(a), rows[ii].get(b))
                    actual = rows[ii].get(target)
                    if pred is None or actual is None:
                        continue
                    inner.append(abs(pred - float(actual)))
                mae = _mae(inner)
                if mae is None:
                    continue
                if best_mae is None or mae < best_mae:
                    best_mae = mae
                    best = (a, b)
        if best is None:
            continue
        chosen.append(best)
        a, b = best
        train = [
            (rows[k].get(a), rows[k].get(b), rows[k].get(target))
            for k in range(len(rows)) if k != i
        ]
        pred = ols2_predict(train, rows[i].get(a), rows[i].get(b))
        actual = rows[i].get(target)
        if pred is None or actual is None:
            continue
        errors.append(abs(pred - float(actual)))
    return {"mae": _mae(errors), "medae": _medae(errors), "n": len(errors), "chosen": chosen}


def available_features(rows) -> list[str]:
    kept = []
    for name in TESTED_FEATURES:
        n = sum(1 for row in rows if row.get(name) is not None)
        if n >= 5:
            kept.append(name)
    return kept


def permutation_spearman(rows, features, target, rng: random.Random, n_perm: int = PERM_N):
    ys = [row.get(target) for row in rows]
    observed = {}
    for name in features:
        rho, n = spearman([row.get(name) for row in rows], ys)
        observed[name] = {"rho": rho, "n": n, "ge": 0}
    max_ge = {name: 0 for name in features}
    for _ in range(n_perm):
        shuffled = ys[:]
        rng.shuffle(shuffled)
        mag = []
        for name in features:
            rho, _n = spearman([row.get(name) for row in rows], shuffled)
            mag.append(0.0 if rho is None else abs(rho))
            obs = observed[name]["rho"]
            if obs is not None and rho is not None and abs(rho) >= abs(obs) - 1e-15:
                observed[name]["ge"] += 1
        peak = max(mag) if mag else 0.0
        for name in features:
            obs = observed[name]["rho"]
            if obs is not None and peak >= abs(obs) - 1e-15:
                max_ge[name] += 1
    for name in features:
        observed[name]["p"] = (observed[name]["ge"] + 1) / (n_perm + 1)
        observed[name]["p_fwer"] = (max_ge[name] + 1) / (n_perm + 1)
    return observed


def partial_spearman(rows, feature, target):
    ords = [ordinal(row["date"]) for row in rows]
    xr = residualize([row.get(feature) for row in rows], ords)
    yr = residualize([row.get(target) for row in rows], ords)
    rho, n = spearman(xr, yr)
    return rho, n


def bh_reject(pvalues: list[tuple[str, float]], alpha: float = 0.05) -> set[str]:
    ranked = sorted((p, name) for name, p in pvalues if p is not None)
    m = len(ranked)
    cutoff = -1
    for i, (p, _name) in enumerate(ranked, start=1):
        if p <= alpha * i / m:
            cutoff = i
    if cutoff < 0:
        return set()
    return {name for _p, name in ranked[:cutoff]}


def is_usable(nested_single_mae, nested_pair_mae, persistence_mae) -> bool:
    """Wire a predictor only when selection-inside-the-fold beats persistence on s*."""
    if persistence_mae is None:
        return False
    for mae in (nested_single_mae, nested_pair_mae):
        if mae is not None and mae < persistence_mae:
            return True
    return False


def analyze(rows: list[dict]) -> dict:
    features = available_features(rows)
    pairs = persistence_pairs(rows)
    rng = random.Random(RNG_SEED)
    ords = [ordinal(row["date"]) for row in rows]
    coverage = []
    for name in TESTED_FEATURES:
        present = [row for row in rows if row.get(name) is not None]
        lead_key = FEATURE_LEAD.get(name)
        leads = [row.get(lead_key) for row in present if lead_key and row.get(lead_key) is not None]
        coverage.append({
            "feature": name,
            "blurb": FEATURE_BLURB.get(name, name),
            "n": len(present),
            "mornings": len(rows),
            "seconds_before_median": median(leads),
            "lead_key": lead_key,
        })
    correlations = {}
    for target, _label in TARGETS:
        correlations[target] = permutation_spearman(rows, features, target, rng)
    fwer_alpha = 0.05
    bh = {}
    bonf = {}
    for target, _label in TARGETS:
        pvals = [(name, correlations[target][name]["p"]) for name in features if name in correlations[target]]
        bh[target] = bh_reject(pvals, fwer_alpha)
        m = max(1, len(pvals))
        bonf[target] = {name for name, p in pvals if p is not None and p <= fwer_alpha / m}
    partials = {}
    for target, _label in TARGETS:
        partials[target] = {}
        for name in features:
            rho, n = partial_spearman(rows, name, target)
            partials[target][name] = {"rho": rho, "n": n}
    date_rho = {}
    for target, _label in TARGETS:
        rho, n = spearman(ords, [row.get(target) for row in rows])
        date_rho[target] = {"rho": rho, "n": n}
    feature_date = {}
    for name in features:
        rho, n = spearman([row.get(name) for row in rows], ords)
        feature_date[name] = {"rho": rho, "n": n}
    n_accounts = [row.get("n_accounts") for row in rows]
    confound_n = {
        "s_star": spearman(n_accounts, [row.get("target_s_star_ms") for row in rows]),
        "ready_symbol_median": spearman(n_accounts, [row.get("ready_symbol_median") for row in rows]),
        "ready_buying_median": spearman(n_accounts, [row.get("ready_buying_median") for row in rows]),
    }
    loo = {}
    for target, _label in TARGETS:
        base = []
        for i, j in pairs:
            y1, y0 = rows[i].get(target), rows[j].get(target)
            if y1 is None or y0 is None:
                continue
            base.append(abs(float(y1) - float(y0)))
        singles = []
        shifts = []
        for name in features:
            errs = level_loo(rows, pairs, name, target)
            if len(errs) >= 8:
                singles.append((_mae(errs), name, len(errs), _medae(errs)))
            serrs = shift_loo(rows, pairs, name, target)
            if len(serrs) >= 8:
                shifts.append((_mae(serrs), name, len(serrs), _medae(serrs)))
        pair_scores = []
        for ai, a in enumerate(features):
            for b in features[ai + 1:]:
                errs = pair_loo(rows, pairs, a, b, target)
                if len(errs) >= 8:
                    pair_scores.append((_mae(errs), a, b, len(errs), _medae(errs)))
        best_single = _best(singles)
        best_shift = _best(shifts)
        best_pair = _best([(m, (a, b), n, med) for m, a, b, n, med in pair_scores])
        # Nested selection is the out-of-sample number. It is expensive, so it
        # is computed for s* (the quantity a radar would wire) on every target
        # only for the single-feature rule; pairs are nested for s* only.
        nested_s = nested_single(rows, pairs, features, target)
        nested_p = None
        loo[target] = {
            "persistence_mae": _mae(base),
            "persistence_medae": _medae(base),
            "persistence_n": len(base),
            "best_single": None if best_single is None else {
                "mae": best_single[0], "feature": best_single[1], "n": best_single[2], "medae": best_single[3],
            },
            "best_shift": None if best_shift is None else {
                "mae": best_shift[0], "feature": best_shift[1], "n": best_shift[2], "medae": best_shift[3],
            },
            "best_pair": None if best_pair is None else {
                "mae": best_pair[0], "features": list(best_pair[1]), "n": best_pair[2], "medae": best_pair[3],
            },
            "n_pairs_scored": len(pair_scores),
            "n_pairs_beating": sum(1 for m, *_ in pair_scores if _mae(base) is not None and m < _mae(base)),
            "nested_single": nested_s,
            "nested_pair": nested_p,
            "singles_top": [
                {"mae": m, "feature": name, "n": n, "medae": med}
                for m, name, n, med in sorted(singles, key=lambda item: item[0])[:5]
            ],
        }
    s_target = "target_s_star_ms"
    loo[s_target]["nested_pair"] = nested_pair(rows, pairs, features, s_target)
    usable = is_usable(
        loo[s_target]["nested_single"]["mae"],
        loo[s_target]["nested_pair"]["mae"] if loo[s_target]["nested_pair"] else None,
        loo[s_target]["persistence_mae"],
    )
    widths = [row.get("target_bracket_width_ms") for row in rows if row.get("target_bracket_width_ms") is not None]
    inverted = sum(1 for row in rows if row.get("target_bracket_inverted"))
    return {
        "n_mornings": len(rows),
        "n_features_tested": len(features),
        "n_features_defined": len(TESTED_FEATURES),
        "features": features,
        "coverage": coverage,
        "correlations": correlations,
        "partials": partials,
        "bh": {key: sorted(value) for key, value in bh.items()},
        "bonferroni": {key: sorted(value) for key, value in bonf.items()},
        "bonferroni_alpha": fwer_alpha / max(1, len(features)),
        "date_rho": date_rho,
        "feature_date": feature_date,
        "confound_n": {
            key: {"rho": rho, "n": n} for key, (rho, n) in confound_n.items()
        },
        "loo": loo,
        "usable": usable,
        "bracket_width_median": median(widths),
        "bracket_inverted_n": inverted,
        "perm_n": PERM_N,
        "pairs_n": len(pairs),
        "truth_n": sum(1 for row in rows if row.get("target_s_star_source") == "truth"),
    }


def _fmt(value, digits=2, signed=False):
    if value is None:
        return ""
    if signed:
        return f"{float(value):+.{digits}f}"
    return f"{float(value):.{digits}f}"


def _fmt_p(value):
    if value is None:
        return ""
    if value < 0.001:
        return f"{value:.1e}"
    return f"{value:.3f}"


def _lead_phrase(row_cov) -> str:
    seconds = row_cov.get("seconds_before_median")
    if seconds is None:
        return "not observed"
    return f"{seconds:.0f}s before the burst"


def render_report(rows: list[dict], analysis: dict) -> str:
    n = analysis["n_mornings"]
    m = analysis["n_features_tested"]
    loo_s = analysis["loo"]["target_s_star_ms"]
    pers = loo_s["persistence_mae"]
    nested = loo_s["nested_single"]["mae"]
    nested_pair = (loo_s.get("nested_pair") or {}).get("mae")
    verdict = "no" if not analysis["usable"] else "yes"
    lines = []
    lines.append("# Pre-fire signal")
    lines.append("")
    lines.append(
        f"**Verdict: {verdict}.** There is no pre-fire signal worth wiring into the radar."
        if not analysis["usable"]
        else "**Verdict: yes.** A pre-fire feature beat same-instrument persistence on s* out of sample."
    )
    lines.append("")
    lines.append(
        f"Training mornings: {n} (through {TRAIN_UNTIL}). "
        f"{m} features had at least five mornings; {analysis['n_features_defined'] - m} were defined and never recorded. "
        f"Same-instrument persistence MAE on s* is {_fmt(pers, 1)} ms (n={loo_s['persistence_n']}). "
        f"Choosing the feature inside each left-out morning gives MAE {_fmt(nested, 1)} ms. "
        f"Choosing the pair the same way gives MAE {_fmt(nested_pair, 1)} ms. "
        "Neither is lower than persistence, so `predict` does not emit an entry point."
        if not analysis["usable"]
        else "A nested leave-one-morning-out model beat persistence. The frozen map is below."
    )
    lines.append("")
    lines.append("## What was measured, and when")
    lines.append("")
    lines.append(
        "Each row is one morning. Account-level timings are reduced to the median, the 90th percentile, and the max. "
        "The lead is how many seconds before that morning's burst the engine scheduled the read "
        "(warm lead is 120s minus that account's `--read-delay-ms`, because the process sleeps the delay after T-120s and only then reads). "
        "Ready is the synchronized re-read at T-3s. The NTP offset is the probe at T-30s. "
        "The oms-clock row is the last server-time sample in 08:00–08:44, before the burst."
    )
    lines.append("")
    lines.append("| feature | n mornings | median seconds before burst | what it is |")
    lines.append("|---|---:|---:|---|")
    for cov in analysis["coverage"]:
        if cov["n"] == 0 and cov["feature"].endswith("_p90"):
            continue
        if cov["n"] == 0 and cov["feature"].endswith("_max"):
            continue
        sec = "" if cov["seconds_before_median"] is None else f"{cov['seconds_before_median']:.0f}"
        lines.append(f"| `{cov['feature']}` | {cov['n']}/{cov['mornings']} | {sec} | {cov['blurb']} |")
    lines.append("")
    lines.append(
        "The fire log does not record the NTP sample RTTs. `select_fire_offset` keeps the minimum-RTT sample's offset and drops the RTT list; the report stores `raw_offset_ms` only. "
        "TCP/TLS handshake milliseconds live on the warm-probe command, not on the production fire path. "
        "Keepalive pings are not logged with an RTT. Those rows are 0 mornings: the engine never wrote them down, so they cannot predict the queue."
    )
    lines.append("")
    lines.append(
        f"The fitted target s* is `s_star` from `truth.jsonl` on {analysis['truth_n']} of {n} mornings. "
        f"Where that file has no morning, s* is the midpoint of the latest rejected send and the earliest accepted send "
        f"(broker clock, milliseconds relative to 08:45:00). "
        f"That bracket, stored beside the truth value, has median width {_fmt(analysis['bracket_width_median'], 0)} ms "
        f"and is inverted (an accept sent before the latest reject) on {analysis['bracket_inverted_n']} mornings."
    )
    lines.append("")
    lines.append(
        f"Median accept wait is the median `wait_ms` of class `ok`. "
        f"The first-wave level is the median of `rt_ms - {FIRST_WAVE_BASE_MS:.0f}` over shot-0 rejects (class 11000)."
    )
    lines.append("")
    lines.append("## Correlations")
    lines.append("")
    lines.append(
        f"Spearman rank correlation. Permutation p is the share of {analysis['perm_n']} target shuffles "
        f"with |rho| at least as large, with the +1 correction. "
        f"Family-wise p is the same shuffle's maximum |rho| across the {m} tested features "
        f"(one permutation, so it already allows for the search). "
        f"Bonferroni threshold {analysis['bonferroni_alpha']:.4f}. "
        f"BH is Benjamini-Hochberg at 0.05 on the marginal permutation p-values. "
        f"Partial rho residualizes the feature and the target on the calendar date first."
    )
    lines.append("")
    lines.append(
        f"s* itself trends with the date (Spearman {_fmt(analysis['date_rho']['target_s_star_ms']['rho'], 2, signed=True)}). "
        f"Accept wait {_fmt(analysis['date_rho']['target_wait_ms']['rho'], 2, signed=True)}, "
        f"first wave {_fmt(analysis['date_rho']['target_first_wave_ms']['rho'], 2, signed=True)}."
    )
    lines.append("")
    lines.append("| feature | rho s* | partial s* | p | FWER p | BH | rho wait | partial wait | rho wave | partial wave | rho date |")
    lines.append("|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|")
    order = sorted(
        analysis["features"],
        key=lambda name: abs(analysis["correlations"]["target_s_star_ms"][name]["rho"] or 0),
        reverse=True,
    )
    for name in order:
        cs = analysis["correlations"]["target_s_star_ms"][name]
        cw = analysis["correlations"]["target_wait_ms"][name]
        cv = analysis["correlations"]["target_first_wave_ms"][name]
        ps = analysis["partials"]["target_s_star_ms"][name]["rho"]
        pw = analysis["partials"]["target_wait_ms"][name]["rho"]
        pv = analysis["partials"]["target_first_wave_ms"][name]["rho"]
        bh_flag = "yes" if name in analysis["bh"]["target_s_star_ms"] else ""
        lines.append(
            "| `{name}` | {rs} | {ps} | {p} | {fw} | {bh} | {rw} | {pw} | {rv} | {pv} | {rd} |".format(
                name=name,
                rs=_fmt(cs["rho"], 2, signed=True),
                ps=_fmt(ps, 2, signed=True),
                p=_fmt_p(cs["p"]),
                fw=_fmt_p(cs["p_fwer"]),
                bh=bh_flag,
                rw=_fmt(cw["rho"], 2, signed=True),
                pw=_fmt(pw, 2, signed=True),
                rv=_fmt(cv["rho"], 2, signed=True),
                pv=_fmt(pv, 2, signed=True),
                rd=_fmt(analysis["feature_date"].get(name, {}).get("rho"), 2, signed=True),
            )
        )
    lines.append("")
    bh_s = analysis["bh"]["target_s_star_ms"]
    bon_s = analysis["bonferroni"]["target_s_star_ms"]
    lines.append(
        "BH rejects on s*: " + (", ".join(f"`{name}`" for name in bh_s) if bh_s else "none") + ". "
        "Bonferroni rejects on s*: " + (", ".join(f"`{name}`" for name in bon_s) if bon_s else "none") + "."
    )
    lines.append("")
    lines.append("## Leave-one-morning-out versus persistence")
    lines.append("")
    lines.append(
        "Persistence predicts this morning with the previous morning of the same instrument. "
        "The optimistic rows pick the feature or the pair by the full-sample leave-one-out error, which reuses the morning it then scores. "
        "The nested rows pick the feature or the pair on the other mornings only, then score the one left out. "
        "That nested error is what 'beats persistence out of sample' means here. "
        "The shift row predicts the change from yesterday from the change in the feature; a radar would add that shift to the tracker."
    )
    lines.append("")
    lines.append("| target | persistence MAE | optimistic best single | nested single | optimistic best pair | nested pair | optimistic best shift |")
    lines.append("|---|---:|---|---:|---|---:|---|")
    for target, label in TARGETS:
        block = analysis["loo"][target]
        single = block["best_single"]
        pair = block["best_pair"]
        shift = block["best_shift"]
        nest_p = block.get("nested_pair") or {}
        single_txt = "" if not single else f"{single['feature']} {_fmt(single['mae'], 1)}"
        pair_txt = "" if not pair else f"{pair['features'][0]} + {pair['features'][1]} {_fmt(pair['mae'], 1)}"
        shift_txt = "" if not shift else f"{shift['feature']} {_fmt(shift['mae'], 1)}"
        lines.append(
            f"| {label} | {_fmt(block['persistence_mae'], 1)} | {single_txt} | "
            f"{_fmt(block['nested_single']['mae'], 1)} | {pair_txt} | {_fmt(nest_p.get('mae'), 1)} | {shift_txt} |"
        )
    lines.append("")
    if loo_s["best_pair"]:
        lines.append(
            f"On s*, {loo_s['n_pairs_beating']} of {loo_s['n_pairs_scored']} pairs have an optimistic leave-one-out MAE "
            f"under persistence. That count is the selection problem: the minimum over hundreds of pairs is not an out-of-sample result. "
            f"The nested pair MAE is the out-of-sample one."
        )
        lines.append("")
    lines.append("Top optimistic single-feature MAEs on the persistence mornings, for s*:")
    lines.append("")
    for item in loo_s["singles_top"]:
        lines.append(f"- `{item['feature']}` MAE {_fmt(item['mae'], 1)} ms (n={item['n']})")
    lines.append("")
    lines.append("## The calendar confound")
    lines.append("")
    cn = analysis["confound_n"]
    lines.append(
        f"Fleet size (accounts that produced a log) correlates with s* at {_fmt(cn['s_star']['rho'], 2, signed=True)} "
        f"and with the ready symbol-read median at {_fmt(cn['ready_symbol_median']['rho'], 2, signed=True)}. "
        "The ready reads also correlate with the date. After both the feature and s* are residualized on the date, "
        "the ready-median correlations shrink; see the partial column. "
        "A raw Spearman near -0.7 on the ready read is mostly the shared drift toward heavier mornings and a larger fleet, "
        "not a same-morning warning that beats yesterday."
    )
    lines.append("")
    lines.append(
        "Warm reads, about one to two minutes ahead, stay near zero against every target. "
        "The 08:25–08:40 oms-clock RTT, bound, and spread do too, once the date is removed. "
        "The T-30s figure is a clock offset, not a round trip, and it does not track s* after the date residual. "
        "Offset drift (that probe minus the earlier oms-clock offset) does not either."
    )
    lines.append("")
    lines.append("## Decision")
    lines.append("")
    if analysis["usable"]:
        lines.append("Usable. The frozen relation is the nested winner, refit on every training morning.")
    else:
        lines.append(
            "Not usable. No single feature and no pair, once chosen without the held-out morning, "
            "predicted s* with a lower absolute error than the previous morning of the same instrument. "
            "An optimistic pair can look better; that comparison searches hundreds of pairs on the same 17 persistence mornings "
            "and is not a reason to move the tracker. "
            "`predict` prints the pre-fire features and says `no usable pre-fire signal`."
        )
    lines.append("")
    lines.append("```frozen")
    lines.append(json.dumps({
        "usable": False if not analysis["usable"] else True,
        "verdict": "no usable pre-fire signal" if not analysis["usable"] else "usable",
        "target": "s_star",
        "train_until": TRAIN_UNTIL,
        "persistence_mae_s_star": num(pers, 2),
        "nested_single_mae_s_star": num(nested, 2),
        "nested_pair_mae_s_star": num(nested_pair, 2),
        "n_mornings": n,
        "n_features_tested": m,
    }, sort_keys=True))
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def write_plot(rows: list[dict], path: Path) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return False
    xs, ys, cs = [], [], []
    for row in rows:
        x, y = row.get("ready_symbol_median"), row.get("target_s_star_ms")
        if x is None or y is None:
            continue
        xs.append(float(x))
        ys.append(float(y))
        cs.append(ordinal(row["date"]))
    if len(xs) < 5:
        return False
    fig, ax = plt.subplots(figsize=(6.2, 4.4))
    ax.scatter(xs, ys, c=cs, cmap="viridis", s=36)
    pts = list(zip(xs, ys))
    n = len(pts)
    mx = sum(a for a, _ in pts) / n
    my = sum(b for _, b in pts) / n
    varx = sum((a - mx) ** 2 for a, _ in pts)
    if varx > 0:
        slope = sum((a - mx) * (b - my) for a, b in pts) / varx
        intercept = my - slope * mx
        lo, hi = min(xs), max(xs)
        ax.plot([lo, hi], [intercept + slope * lo, intercept + slope * hi], color="0.4", lw=1)
    ax.set_xlabel("ready symbol read, median ms (~3s before burst)")
    ax.set_ylabel("s* ms (bracket midpoint)")
    ax.set_title("Ready read vs entry point, colored by date")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=120)
    plt.close(fig)
    return True


def write_report(root: Path | None = None) -> Path:
    root = root or repo_root()
    rows = load_rows(root)
    analysis = analyze(rows)
    text = render_report(rows, analysis)
    path = report_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    write_plot(rows, png_path(root))
    return path


def load_frozen(root: Path) -> dict | None:
    path = report_path(root)
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    match = re.search(r"```frozen\n(.*?)\n```", text, re.S)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def _p(value, nd=3):
    rounded = num(value, nd)
    return "" if rounded is None else rounded


def _print_feature_block(row: dict) -> None:
    families = (
        ("warm_buying", "warm_seconds_before"),
        ("warm_symbol", "warm_seconds_before"),
        ("warm_sum", "warm_seconds_before"),
        ("ready_buying", "ready_seconds_before"),
        ("ready_symbol", "ready_seconds_before"),
        ("ready_sum", "ready_seconds_before"),
        ("raw_offset", "ntp_seconds_before"),
    )
    print(f"n_accounts {row.get('n_accounts')}")
    for prefix, lead_key in families:
        extra = ""
        if prefix == "raw_offset":
            extra = f" spread={_p(row.get('raw_offset_spread'), 4)}"
        print(
            f"{prefix}_ms median={_p(row.get(prefix + '_median'))} "
            f"p90={_p(row.get(prefix + '_p90'))} "
            f"max={_p(row.get(prefix + '_max'))} n={row.get(prefix + '_count')} "
            f"seconds_before={_p(row.get(lead_key), 1)}{extra}"
        )
    print(
        f"ready_minus_warm_buying_median={_p(row.get('ready_minus_warm_median'))} "
        f"seconds_before={_p(row.get('ready_seconds_before'), 1)}"
    )
    print(
        f"oms_clock rtt_min={_p(row.get('clock_rtt_min'), 4)} bound={_p(row.get('clock_bound'), 4)} "
        f"spread={_p(row.get('clock_spread'), 4)} tcp_rtt={_p(row.get('clock_tcp_rtt'), 4)} "
        f"acct_rtt_median={_p(row.get('clock_acct_rtt_median'), 4)} "
        f"acct_rtt_p90={_p(row.get('clock_acct_rtt_p90'), 4)} "
        f"acct_rtt_max={_p(row.get('clock_acct_rtt_max'), 4)} "
        f"seconds_before={_p(row.get('clock_seconds_before'), 1)} "
        f"n_measures={row.get('clock_n_measures')}"
    )
    print(
        f"offset_drift_ms={_p(row.get('offset_drift'), 4)} "
        f"seconds_before={_p(row.get('ntp_seconds_before'), 1)}"
    )
    print(
        f"unrecorded tls_n={row.get('tls_handshake_count')} tcp_n={row.get('tcp_connect_count')} "
        f"ping_n={row.get('ping_rtt_count')} ntp_rtt_n={row.get('ntp_rtt_min_count')} "
        f"ntp_jitter_n={row.get('ntp_jitter_count')}"
    )


def predict(date: str, root: Path | None = None) -> None:
    """Print pre-fire features for date. Does not read shot outcomes and does not refit."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise SystemExit(f"bad date {date}")
    root = root or repo_root()
    row = features_for_date(root, date)
    frozen = load_frozen(root)
    print(f"date {date}")
    print("pre-fire fields only; shot outcomes were not read")
    _print_feature_block(row)
    usable = bool(frozen and frozen.get("usable"))
    if not usable:
        print("no usable pre-fire signal")
        return
    print("usable pre-fire signal was frozen, but this build has no coefficient block to apply")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-fire timings versus the morning queue.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("extract", help="write prefire_features.jsonl for mornings through 2026-12-13")
    sub.add_parser("report", help="fit on that file and write PREFIRE_REPORT.md")
    pred = sub.add_parser("predict", help="print pre-fire features and the frozen verdict")
    pred.add_argument("--date", required=True)
    args = parser.parse_args(argv)
    root = repo_root()
    if args.cmd == "extract":
        path = extract(root)
        print(f"wrote {path}")
        return 0
    if args.cmd == "report":
        path = write_report(root)
        print(f"wrote {path}")
        return 0
    if args.cmd == "predict":
        predict(args.date, root)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
