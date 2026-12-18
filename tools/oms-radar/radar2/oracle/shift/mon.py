#!/usr/bin/env python3
"""OMS wave slope and position for ختوسعه on Monday 2026-12-14.

Saturday 2026-12-12 and Sunday 2026-12-13 are recomputed here with the same
definition. This file does not import sat.py or sun.py and does not read
their markdown.

Class 11000 broker time is sent_gate_ms + rt_ms. Class ok broker time is
create_gate_ms. The accept-side lag (rt − wait) is not subtracted.

    PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 \\
        python3 tools/oms-radar/radar2/oracle/shift/mon.py
"""

from __future__ import annotations

import math
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[5]
sys.path.insert(0, "/root/sarkhati-final-chanse/tools/mcp-logs")

import readers  # noqa: E402

SYMBOL = "ختوسعه"
SATURDAY = "2026-12-12"
SUNDAY = "2026-12-13"
MONDAY = "2026-12-14"
DATES = (SATURDAY, SUNDAY, MONDAY)
PLUS80 = 80.0
TAIL9_MS = 9.0
ACCEPT_WINDOW_MS = 150.0
RANK_MIN_SEP_MS = 20.0
# A send gap wider than this is an unsampled chord. Monday is about 10.5 ms.
ASSUMED_GAP_MS = 15.0

OUT_DIR = REPO / "tools" / "oms-radar" / "out" / "radar2" / "paper" / "oracle" / "shift"
MON_MD = OUT_DIR / "2026-12-14.md"
PAT_MD = OUT_DIR / "pattern.md"
PAT_PNG = OUT_DIR / "pattern.png"

# Ballpark this definition has to recover. Tolerances are milliseconds.
BALLPARK = {
    SATURDAY: {
        "gate_low": (75.332, 0.002),
        "cross80_tail0": (-294.365, 0.002),
    },
    SUNDAY: {
        "gate_low": (72.904, 0.002),
        "cross80_tail0": (-567.353, 0.002),
    },
    MONDAY: {
        "gate_low": (56.946, 0.002),
        "last_reject_send": (-549.054, 0.002),
        "first_ok_send": (-538.508, 0.002),
        "first_ok_stamp": (117.546, 0.002),
        "first_ok_rank": (3128, 0.1),
        "cross80_tail0": (-545.042, 0.002),
        "gap_slope_tail0": (5.75, 0.02),
    },
}

DISP_FIELDS = (
    "gate_low",
    "cross80_tail0",
    "cross80_tail9",
    "first_ok_stamp",
    "gap_slope_tail0",
    "reject_slope",
)


def q_ms(value: float) -> float:
    return float(f"{value:.3f}")


def q_slope(value: float) -> float:
    return float(f"{value:.4f}")


def fmt_ms(value: float) -> str:
    return f"{value:+.3f}"


def fmt_slope(value: float) -> str:
    return f"{value:+.4f}"


def fmt_rt(value: float) -> str:
    if abs(value - round(value)) < 5e-4:
        return str(int(round(value)))
    return f"{value:.3f}"


def ols(xs: list[float], ys: list[float]) -> dict:
    """OLS of y on x, with intercept. Residual sd uses n − 2."""
    n = len(xs)
    if n < 3 or len(ys) != n:
        raise ValueError(f"OLS needs at least 3 aligned points, got {n}")
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx <= 0.0:
        raise ValueError("OLS has no x variation")
    slope = sxy / sxx
    intercept = my - slope * mx
    resid = [y - (intercept + slope * x) for x, y in zip(xs, ys)]
    sse = sum(e * e for e in resid)
    dof = n - 2
    return {
        "slope": slope,
        "intercept": intercept,
        "n": n,
        "dof": dof,
        "residual_sd": math.sqrt(sse / dof),
        "r2": 1.0 - sse / syy if syy > 0.0 else 1.0,
        "x_min": min(xs),
        "x_max": max(xs),
        "y_min": min(ys),
        "y_max": max(ys),
    }


def load_day(date: str) -> list[dict]:
    shots = readers.shot_params(since=date, until=date)
    rows = [r for r in shots if r.get("symbol") == SYMBOL]
    if not rows:
        raise SystemExit(f"no shots for {SYMBOL} on {date}")
    foreign = sorted({r.get("date") for r in rows if r.get("date") != date})
    if foreign:
        raise SystemExit(f"{date} load also returned {foreign}")
    other = sorted({r.get("symbol") for r in rows if r.get("symbol") != SYMBOL})
    if other:
        raise SystemExit(f"{date} load also returned symbols {other}")
    return rows


def analyze(date: str, rows: list[dict]) -> dict:
    rejects = []
    accepts = []
    for row in rows:
        kind = row.get("class")
        if kind == "11000":
            send = float(row["sent_gate_ms"])
            rt = float(row["rt_ms"])
            rejects.append({
                "slot": row.get("slot"),
                "shot": row.get("shot"),
                "send": send,
                "rt": rt,
                "response": send + rt,
            })
        elif kind == "ok":
            send = float(row["sent_gate_ms"])
            stamp = float(row["create_gate_ms"])
            rank = float(row["rank"])
            if not rank.is_integer():
                raise SystemExit(f"{date}: non-integer rank {rank}")
            wait = row.get("wait_ms")
            rt = row.get("rt_ms")
            accepts.append({
                "slot": row.get("slot"),
                "shot": row.get("shot"),
                "send": send,
                "stamp": stamp,
                "rank": int(rank),
                "wait": None if wait is None else float(wait),
                "rt": None if rt is None else float(rt),
            })
    if not rejects or len(accepts) < 2:
        raise SystemExit(f"{date}: need 11000 rows and at least two accepts")

    last_reject = max(rejects, key=lambda r: (r["response"], r["send"], str(r["slot"]), r["shot"]))
    first_ok = min(accepts, key=lambda r: (r["stamp"], r["send"], str(r["slot"]), r["shot"]))
    gate_low = last_reject["response"]
    gap_width = first_ok["send"] - last_reject["send"]
    if gap_width <= 0.0:
        raise SystemExit(f"{date}: first ok send is not after the last reject send")
    if not (gate_low < PLUS80 < first_ok["stamp"]):
        raise SystemExit(f"{date}: +80 is outside ({gate_low}, {first_ok['stamp']})")

    gap_slope_tail0 = (first_ok["stamp"] - gate_low) / gap_width
    left9 = gate_low - TAIL9_MS
    gap_slope_tail9 = (first_ok["stamp"] - left9) / gap_width
    cross80_tail0 = last_reject["send"] + (PLUS80 - gate_low) / gap_slope_tail0
    cross80_tail9 = last_reject["send"] + (PLUS80 - left9) / gap_slope_tail9
    for label, send in (("tail0", cross80_tail0), ("tail9", cross80_tail9)):
        if not (last_reject["send"] < send < first_ok["send"]):
            raise SystemExit(f"{date}: {label} crossing fell outside the send gap")

    inside = []
    for row in rows:
        send = row.get("sent_gate_ms")
        if send is None:
            continue
        send = float(send)
        if last_reject["send"] < send < first_ok["send"]:
            inside.append((row.get("class"), send))

    reject_fit = ols([r["send"] for r in rejects], [r["response"] for r in rejects])
    window_hi = first_ok["send"] + ACCEPT_WINDOW_MS
    near = [r for r in accepts if first_ok["send"] <= r["send"] <= window_hi]
    accept_fit = ols([r["send"] for r in near], [r["stamp"] for r in near])

    by_stamp = sorted(accepts, key=lambda r: (r["stamp"], r["send"], str(r["slot"]), r["shot"]))
    early, nxt = by_stamp[0], by_stamp[1]
    stamp_sep = nxt["stamp"] - early["stamp"]
    if stamp_sep >= RANK_MIN_SEP_MS:
        rank_slope = (nxt["rank"] - early["rank"]) / stamp_sep
        rank_note = "usable"
    else:
        rank_slope = None
        rank_note = "not usable"

    ranked = [r for r in accepts if r["rank"] > 0]
    if not ranked:
        raise SystemExit(f"{date}: no ok rank > 0")
    best = min(ranked, key=lambda r: (r["rank"], r["stamp"], r["send"], str(r["slot"]), r["shot"]))

    http = [r["rt"] - r["wait"] for r in accepts if r["rt"] is not None and r["wait"] is not None]
    ident = [
        abs(r["stamp"] - (r["send"] + r["wait"]))
        for r in accepts
        if r["wait"] is not None
    ]
    assumed = gap_width > ASSUMED_GAP_MS
    counts = Counter(row.get("class") for row in rows)
    return {
        "date": date,
        "n_rows": len(rows),
        "counts": counts,
        "n_11000": len(rejects),
        "n_ok": len(accepts),
        "last_reject": last_reject,
        "first_ok": first_ok,
        "second_ok": nxt,
        "gate_low": gate_low,
        "gap_width": gap_width,
        "n_inside": len(inside),
        "assumed": assumed,
        "gap_status": "ASSUMED" if assumed else "NEARLY MEASURED",
        "left9": left9,
        "gap_slope_tail0": gap_slope_tail0,
        "gap_slope_tail9": gap_slope_tail9,
        "cross80_tail0": cross80_tail0,
        "cross80_tail9": cross80_tail9,
        "margin80": PLUS80 - gate_low,
        "send_offset": cross80_tail0 - last_reject["send"],
        "reject_fit": reject_fit,
        "accept_fit": accept_fit,
        "accept_window_n": len(near),
        "accept_window": (first_ok["send"], window_hi),
        "rank_slope": rank_slope,
        "rank_note": rank_note,
        "rank_sep_ms": stamp_sep,
        "best": best,
        "http_mean": sum(http) / len(http) if http else None,
        "http_n": len(http),
        "ident_max": max(ident) if ident else None,
    }


def shown(day: dict) -> dict:
    """Values at the precision printed in the tables. Displacement uses these."""
    return {
        "gate_low": q_ms(day["gate_low"]),
        "cross80_tail0": q_ms(day["cross80_tail0"]),
        "cross80_tail9": q_ms(day["cross80_tail9"]),
        "first_ok_stamp": q_ms(day["first_ok"]["stamp"]),
        "gap_slope_tail0": q_slope(day["gap_slope_tail0"]),
        "reject_slope": q_slope(day["reject_fit"]["slope"]),
        "last_reject_send": q_ms(day["last_reject"]["send"]),
        "first_ok_send": q_ms(day["first_ok"]["send"]),
        "gap_width": q_ms(day["gap_width"]),
        "margin80": q_ms(day["margin80"]),
        "send_offset": q_ms(day["send_offset"]),
        "gap_slope_tail9": q_slope(day["gap_slope_tail9"]),
        "accept_slope": q_slope(day["accept_fit"]["slope"]),
        "best_rank": day["best"]["rank"],
    }


def check_ballpark(day: dict) -> None:
    expect = BALLPARK[day["date"]]
    got = {
        "gate_low": day["gate_low"],
        "cross80_tail0": day["cross80_tail0"],
        "last_reject_send": day["last_reject"]["send"],
        "first_ok_send": day["first_ok"]["send"],
        "first_ok_stamp": day["first_ok"]["stamp"],
        "first_ok_rank": day["first_ok"]["rank"],
        "gap_slope_tail0": day["gap_slope_tail0"],
    }
    for key, (target, tol) in expect.items():
        if abs(got[key] - target) > tol:
            raise SystemExit(f"{day['date']} {key}: got {got[key]:.6f}, ballpark {target} ± {tol}")


def _span(values: list[float]) -> float:
    return max(values) - min(values)


def displacement(left: dict, right: dict) -> dict[str, float]:
    a = shown(left)
    b = shown(right)
    return {key: b[key] - a[key] for key in DISP_FIELDS}


def _counts_phrase(day: dict) -> str:
    order = ("11000", "ok", "13021", "post-sit")
    parts = []
    seen = set()
    for name in order:
        if name in day["counts"]:
            parts.append(f"{name} {day['counts'][name]}")
            seen.add(name)
    for name in sorted(day["counts"]):
        if name not in seen:
            parts.append(f"{name} {day['counts'][name]}")
    return ", ".join(parts)


def monday_table(day: dict) -> list[str]:
    last = day["last_reject"]
    first = day["first_ok"]
    best = day["best"]
    rej = day["reject_fit"]
    acc = day["accept_fit"]
    view = shown(day)
    if day["rank_slope"] is None:
        rank_value = "not usable"
        rank_note = f"earliest two ok stamps differ by {day['rank_sep_ms']:.3f} ms"
    else:
        rank_value = f"{day['rank_slope']:+.3f} rank/ms"
        rank_note = (
            f"usable; stamps {day['first_ok']['stamp']:.4f} and "
            f"{day['second_ok']['stamp']:.4f} differ by {day['rank_sep_ms']:.3f} ms"
        )
    gap_note = (
        f"{day['gap_status']}; send gap {fmt_ms(view['gap_width'])} ms; "
        f"{day['n_inside']} shots strictly between the two sends"
    )
    rows = [
        ("gate_low", f"{fmt_ms(view['gate_low'])} ms", f"last 11000 response, {last['slot']} shot {last['shot']}"),
        ("last_reject send", f"{fmt_ms(view['last_reject_send'])} ms", f"rt {fmt_rt(last['rt'])} ms; response = send + rt"),
        ("first_ok send", f"{fmt_ms(view['first_ok_send'])} ms", f"{first['slot']} shot {first['shot']}, rank {first['rank']}"),
        ("first_ok stamp", f"{fmt_ms(view['first_ok_stamp'])} ms", "create_gate_ms"),
        ("gap width", f"{fmt_ms(view['gap_width'])} ms", "first_ok send − last_reject send"),
        ("gap_slope_tail0", f"{fmt_slope(view['gap_slope_tail0'])} ms/ms", gap_note),
        (
            "gap_slope_tail9",
            f"{fmt_slope(view['gap_slope_tail9'])} ms/ms",
            f"{day['gap_status']}; left stamp = gate_low − 9 = {fmt_ms(q_ms(day['left9']))} ms",
        ),
        ("cross80_tail0", f"{fmt_ms(view['cross80_tail0'])} ms", "send where the tail-0 line equals +80"),
        ("cross80_tail9", f"{fmt_ms(view['cross80_tail9'])} ms", "send where the tail-9 line equals +80"),
        ("+80 − gate_low", f"{fmt_ms(view['margin80'])} ms", "stamp height of +80 above the last closed response"),
        (
            "reject_slope",
            f"{fmt_slope(view['reject_slope'])} ms/ms",
            f"MEASURED; n={rej['n']}, residual sd {rej['residual_sd']:.3f} ms, R²={rej['r2']:.6f}",
        ),
        (
            "accept_slope",
            f"{fmt_slope(view['accept_slope'])} ms/ms",
            (
                f"n={acc['n']}; ok with first_ok send ≤ send ≤ first_ok send + 150; "
                f"residual sd {acc['residual_sd']:.3f} ms, R²={acc['r2']:.4f}"
            ),
        ),
        ("rank_slope", rank_value, rank_note),
        (
            "best rank > 0",
            str(best["rank"]),
            f"send {fmt_ms(q_ms(best['send']))} ms, stamp {fmt_ms(q_ms(best['stamp']))} ms, {best['slot']} shot {best['shot']}",
        ),
    ]
    lines = ["| quantity | value | note |", "|---|---:|---|"]
    for name, value, note in rows:
        lines.append(f"| {name} | {value} | {note} |")
    return lines


def displacement_table(left: dict, right: dict, left_name: str, right_name: str) -> list[str]:
    a = shown(left)
    b = shown(right)
    delta = displacement(left, right)
    units = {
        "gate_low": "ms",
        "cross80_tail0": "ms",
        "cross80_tail9": "ms",
        "first_ok_stamp": "ms",
        "gap_slope_tail0": "ms/ms",
        "reject_slope": "ms/ms",
    }
    labels = {
        "gate_low": "gate_low",
        "cross80_tail0": "cross80_tail0",
        "cross80_tail9": "cross80_tail9",
        "first_ok_stamp": "first_ok stamp",
        "gap_slope_tail0": "gap_slope_tail0",
        "reject_slope": "reject_slope",
    }
    cell = {
        "gate_low": fmt_ms,
        "cross80_tail0": fmt_ms,
        "cross80_tail9": fmt_ms,
        "first_ok_stamp": fmt_ms,
        "gap_slope_tail0": fmt_slope,
        "reject_slope": fmt_slope,
    }
    lines = [
        f"| quantity | {left_name} | {right_name} | {right_name} − {left_name} |",
        "|---|---:|---:|---:|",
    ]
    for key in DISP_FIELDS:
        show = cell[key]
        unit = units[key]
        lines.append(
            f"| {labels[key]} | {show(a[key])} {unit} | {show(b[key])} {unit} | {show(delta[key])} {unit} |"
        )
    return lines


def render_monday(sat: dict, sun: dict, mon: dict) -> str:
    last = mon["last_reject"]
    first = mon["first_ok"]
    second = mon["second_ok"]
    view = shown(mon)
    sun_mon = displacement(sun, mon)
    rej = mon["reject_fit"]
    acc = mon["accept_fit"]
    rank_at_80 = None
    if mon["rank_slope"] is not None:
        rank_at_80 = first["rank"] + mon["rank_slope"] * (PLUS80 - first["stamp"])
    parts = [
        f"# {MONDAY} {SYMBOL} (Monday, دوشنبه)",
        "",
        (
            f"{mon['n_rows']} shots, {SYMBOL} only: {_counts_phrase(mon)}. "
            "Class 11000 broker time is `sent_gate_ms + rt_ms`. "
            "Class ok broker time is `create_gate_ms`. "
            f"On the {mon['http_n']} accepts, mean rt − wait is {mon['http_mean']:.3f} ms. "
            "That accept-side lag stays on the accepts. "
            f"`create_gate_ms − (sent_gate_ms + wait_ms)` has max absolute error {mon['ident_max']:.3e} ms. "
            "13021 and post-sit are counted above and left out of every line."
        ),
        "",
        (
            f"The Monday send gap is {fmt_ms(view['gap_width'])} ms, under ~15 ms, "
            f"with {mon['n_inside']} shots strictly between the last 11000 and the first ok. "
            "The chord is a short bracket: NEARLY MEASURED. It is still two points, not an OLS. "
            "Saturday and Sunday gaps are wider than ~15 ms, so those chords stay ASSUMED."
        ),
        "",
        "## Monday",
        "",
        *monday_table(mon),
        "",
        "## Gap line",
        "",
        (
            f"tail 0 joins ({last['slot']} shot {last['shot']}, send {last['send']:.4f}, "
            f"stamp {mon['gate_low']:.4f}) to ({first['slot']} shot {first['shot']}, "
            f"send {first['send']:.4f}, stamp {first['stamp']:.4f})."
        ),
        "",
        (
            f"gap_slope_tail0 = ({first['stamp']:.4f} − {mon['gate_low']:.4f}) / "
            f"({first['send']:.4f} − ({last['send']:.4f})) = "
            f"{(first['stamp'] - mon['gate_low']):.4f} / {mon['gap_width']:.4f} = "
            f"{mon['gap_slope_tail0']:.6f}."
        ),
        "",
        (
            f"cross80_tail0 = {last['send']:.4f} + (80 − {mon['gate_low']:.4f}) / "
            f"{mon['gap_slope_tail0']:.6f} = {mon['cross80_tail0']:.4f}, "
            f"which rounds to {fmt_ms(view['cross80_tail0'])} ms. "
            f"That send is {fmt_ms(view['send_offset'])} ms after the last rejected send."
        ),
        "",
        (
            f"tail 9 uses left stamp {mon['left9']:.4f}. "
            f"gap_slope_tail9 = {mon['gap_slope_tail9']:.6f}. "
            f"cross80_tail9 = {mon['cross80_tail9']:.4f}, "
            f"which rounds to {fmt_ms(view['cross80_tail9'])} ms."
        ),
        "",
        "## Measured lines",
        "",
        (
            f"reject_slope is OLS of (sent_gate_ms + rt_ms) on sent_gate_ms for all {rej['n']} class-11000 shots. "
            f"Slope {rej['slope']:.6f}, intercept {rej['intercept']:.4f}, "
            f"residual sd {rej['residual_sd']:.3f} ms (n − 2 = {rej['dof']}), R² = {rej['r2']:.6f}. "
            f"Sends run from {rej['x_min']:.3f} to {rej['x_max']:.3f}."
        ),
        "",
        (
            f"accept_slope is OLS of create_gate_ms on sent_gate_ms for ok shots with send in "
            f"[{acc['x_min']:.3f}, {mon['accept_window'][1]:.3f}], the 150 ms after the first ok send. "
            f"n = {acc['n']}. Slope {acc['slope']:.6f}, residual sd {acc['residual_sd']:.3f} ms, "
            f"R² = {acc['r2']:.4f}."
        ),
        "",
        "## Rank",
        "",
        (
            f"Earliest ok stamp {first['stamp']:.4f} ms, rank {first['rank']}, "
            f"{first['slot']} shot {first['shot']}. "
            f"Next stamp {second['stamp']:.4f} ms, rank {second['rank']}, "
            f"{second['slot']} shot {second['shot']}. "
            f"Separation {mon['rank_sep_ms']:.4f} ms, which clears 20 ms, so rank_slope is usable: "
            f"({second['rank']} − {first['rank']}) / {mon['rank_sep_ms']:.4f} = {mon['rank_slope']:.6f} rank/ms."
        ),
        "",
        (
            f"The same chord at stamp +80 is rank {rank_at_80:.1f}. "
            "Both logged stamps are after +80, so that rank was not observed."
            if rank_at_80 is not None
            else "rank_slope is not usable."
        ),
        "",
        (
            f"Best rank > 0 is {mon['best']['rank']} at send {mon['best']['send']:.4f} ms, "
            f"stamp {mon['best']['stamp']:.4f} ms, {mon['best']['slot']} shot {mon['best']['shot']}."
        ),
        "",
        "## Displacement, Sunday to Monday",
        "",
        "Monday minus Sunday, from the rounded values in the tables. Positive means Monday is later for a time, or steeper for a slope.",
        "",
        *displacement_table(sun, mon, "Sunday", "Monday"),
        "",
        (
            f"The tail-0 crossing moved {fmt_ms(sun_mon['cross80_tail0'])} ms and gate_low moved "
            f"{fmt_ms(sun_mon['gate_low'])} ms. The first ok stamp moved {fmt_ms(sun_mon['first_ok_stamp'])} ms. "
            f"gap_slope_tail0 changed by {fmt_slope(sun_mon['gap_slope_tail0'])}, from Sunday's ASSUMED chord "
            f"across {fmt_ms(shown(sun)['gap_width'])} ms to Monday's NEARLY MEASURED chord across "
            f"{fmt_ms(view['gap_width'])} ms. reject_slope, measured on both days, changed by "
            f"{fmt_slope(sun_mon['reject_slope'])}."
        ),
        "",
        "## Displacement, Saturday to Sunday",
        "",
        "Sunday minus Saturday, same six quantities. Both gap slopes on these two days are ASSUMED.",
        "",
        *displacement_table(sat, sun, "Saturday", "Sunday"),
        "",
        (
            "Recompute: `PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 "
            "python3 tools/oms-radar/radar2/oracle/shift/mon.py`."
        ),
        "",
    ]
    return "\n".join(parts)


def _verdict_rows(sat: dict, sun: dict, mon: dict) -> list[tuple[str, str, str]]:
    s, u, m = shown(sat), shown(sun), shown(mon)
    sun_from_sat = displacement(sat, sun)
    mon_from_sun = displacement(sun, mon)
    return [
        (
            "yesterday's cross80_tail0",
            f"did not follow, miss {abs(sun_from_sat['cross80_tail0']):.3f} ms",
            f"did not follow, miss {abs(mon_from_sun['cross80_tail0']):.3f} ms",
        ),
        (
            "yesterday's gate_low",
            (
                f"did not follow, gate_low {fmt_ms(sun_from_sat['gate_low'])} ms "
                f"while cross80 moved {fmt_ms(sun_from_sat['cross80_tail0'])} ms"
            ),
            (
                f"did not follow, gate_low {fmt_ms(mon_from_sun['gate_low'])} ms "
                f"while cross80 moved {fmt_ms(mon_from_sun['cross80_tail0'])} ms"
            ),
        ),
        (
            "yesterday's gap_slope_tail0",
            (
                f"did not follow, slope {fmt_slope(sun_from_sat['gap_slope_tail0'])} "
                f"while cross80 moved {fmt_ms(sun_from_sat['cross80_tail0'])} ms"
            ),
            (
                f"did not follow, slope {fmt_slope(mon_from_sun['gap_slope_tail0'])} "
                f"while cross80 moved {fmt_ms(mon_from_sun['cross80_tail0'])} ms"
            ),
        ),
        (
            "yesterday's best rank",
            f"did not follow, {s['best_rank']} then {u['best_rank']}",
            f"did not follow, {u['best_rank']} then {m['best_rank']}",
        ),
        (
            "yesterday's first_ok stamp",
            (
                f"did not follow, stamp {fmt_ms(sun_from_sat['first_ok_stamp'])} ms "
                f"while cross80 moved {fmt_ms(sun_from_sat['cross80_tail0'])} ms"
            ),
            (
                f"did not follow, stamp {fmt_ms(mon_from_sun['first_ok_stamp'])} ms "
                f"while cross80 moved {fmt_ms(mon_from_sun['cross80_tail0'])} ms"
            ),
        ),
    ]


def lead_sentences(sat: dict, sun: dict, mon: dict) -> tuple[str, str]:
    views = [shown(d) for d in (sat, sun, mon)]
    offsets = [v["send_offset"] for v in views]
    gates = [v["gate_low"] for v in views]
    rejects = [v["reject_slope"] for v in views]
    sun_from_sat = displacement(sat, sun)
    mon_from_sun = displacement(sun, mon)
    early = shown(sun)["cross80_tail0"] - shown(mon)["last_reject_send"]
    repeats = (
        f"What repeats: cross80_tail0 stays {fmt_ms(min(offsets))} to {fmt_ms(max(offsets))} ms "
        f"of send after the last 11000, and gate_low stays in {fmt_ms(min(gates))} to {fmt_ms(max(gates))} "
        f"(span {fmt_ms(_span(gates))} ms). "
        f"reject_slope runs from {fmt_slope(min(rejects))} to {fmt_slope(max(rejects))}, "
        f"and Sunday's R² is {sun['reject_fit']['r2']:.6f}, so the reject slope does not repeat."
    )
    predict = (
        f"What would have predicted the next cross80: nothing checked here. "
        f"Carrying Saturday's cross80 forward misses Sunday by {abs(sun_from_sat['cross80_tail0']):.3f} ms "
        f"(about 270 ms). "
        f"Carrying Sunday's cross80 forward misses Monday by {abs(mon_from_sun['cross80_tail0']):.3f} ms "
        f"and lands {abs(early):.3f} ms before Monday's last reject. "
        f"Yesterday's gate_low, gap_slope, best rank, and first_ok stamp did not follow on either step."
    )
    return repeats, predict


def render_pattern(sat: dict, sun: dict, mon: dict) -> str:
    days = (sat, sun, mon)
    views = [shown(d) for d in days]
    names = ("Saturday", "Sunday", "Monday")
    repeats, predict = lead_sentences(sat, sun, mon)
    sun_from_sat = displacement(sat, sun)
    headers = ["quantity", "Saturday", "Sunday", "Monday", "range"]
    specs = [
        ("gate_low (ms)", "gate_low", fmt_ms, False),
        ("+80 − gate_low (ms)", "margin80", fmt_ms, False),
        ("cross80_tail0 − last reject send (ms)", "send_offset", fmt_ms, False),
        ("reject_slope (ms/ms)", "reject_slope", fmt_slope, False),
        ("cross80_tail0 (ms)", "cross80_tail0", fmt_ms, False),
        ("cross80_tail9 (ms)", "cross80_tail9", fmt_ms, False),
        ("first_ok stamp (ms)", "first_ok_stamp", fmt_ms, False),
        ("gap width (ms)", "gap_width", fmt_ms, False),
        ("gap_slope_tail0 (ms/ms)", "gap_slope_tail0", fmt_slope, True),
        ("accept_slope (ms/ms)", "accept_slope", fmt_slope, False),
    ]
    table = [
        "| " + " | ".join(headers) + " |",
        "|---|---:|---:|---:|---:|",
    ]
    for label, key, show, with_status in specs:
        cells = []
        raw = []
        for day, view in zip(days, views):
            text = show(view[key])
            if with_status:
                text = f"{text} ({'assumed' if day['assumed'] else 'near measured'})"
            cells.append(text)
            raw.append(view[key])
        table.append(
            f"| {label} | {cells[0]} | {cells[1]} | {cells[2]} | {show(_span(raw))} |"
        )
    table.append(
        f"| best rank | {views[0]['best_rank']} | {views[1]['best_rank']} | {views[2]['best_rank']} |  |"
    )
    verdicts = [
        "| yesterday's quantity | Saturday → Sunday | Sunday → Monday |",
        "|---|---|---|",
    ]
    for name, left, right in _verdict_rows(sat, sun, mon):
        verdicts.append(f"| {name} | {left} | {right} |")

    rank_bits = []
    for day, name in zip(days, names):
        if day["rank_slope"] is None:
            rank_bits.append(f"{name} {day['rank_sep_ms']:.3f} ms, not usable")
        else:
            rank_bits.append(
                f"{name} {day['rank_sep_ms']:.3f} ms, slope {day['rank_slope']:+.3f} rank/ms, usable"
            )
    early = views[1]["cross80_tail0"] - views[2]["last_reject_send"]
    parts = [
        f"# Pattern, {SYMBOL}, 12–14 Dec 2026",
        "",
        "n = 3 mornings. No model was fit across days. Saturday, Sunday, and Monday were recomputed in this script from `readers.shot_params`.",
        "",
        repeats,
        "",
        predict,
        "",
        (
            f"Use next morning the short send offset after the last 11000 "
            f"({fmt_ms(min(v['send_offset'] for v in views))} to {fmt_ms(max(v['send_offset'] for v in views))} ms) "
            f"and a close stamp that has stayed inside {fmt_ms(min(v['gate_low'] for v in views))} to "
            f"{fmt_ms(max(v['gate_low'] for v in views))}. "
            f"Leave yesterday's cross80 send behind: Saturday to Sunday moved it "
            f"{fmt_ms(sun_from_sat['cross80_tail0'])} ms. "
            f"Leave the gap slope behind too: {views[0]['gap_slope_tail0']:+.4f} assumed, "
            f"{views[1]['gap_slope_tail0']:+.4f} assumed, {views[2]['gap_slope_tail0']:+.4f} near measured."
        ),
        "",
        "## Band and jump",
        "",
        "The tight send fact is the offset of cross80_tail0 past the last rejected send. gate_low is the tight stamp, and Monday is its low end. +80 sits 4.668 ms and 7.096 ms of stamp above gate_low on Saturday and Sunday, and 23.054 ms above it on Monday. reject_slope is measured each morning and the three slopes do not share a band. Sunday's reject line is flat.",
        "",
        "What jumps is the absolute crossing, the first ok stamp, the gap width, and the gap slope. accept_slope moves less than the gap slope. Its residual sd is 20.134 ms, 38.245 ms, and 55.921 ms, so that calmer slope is still a wide fit on the accepts after the first ok.",
        "",
        *table,
        "",
        "## Did yesterday predict today's cross80",
        "",
        "Two steps. The verdict on each is followed or did not follow. A carried-forward number predicts today's cross80_tail0 only when today's crossing lands on it.",
        "",
        *verdicts,
        "",
        (
            f"Persistence of cross80 would have missed Sunday by {abs(sun_from_sat['cross80_tail0']):.3f} ms, about 270 ms. "
            f"The same persistence misses Monday by {abs(displacement(sun, mon)['cross80_tail0']):.3f} ms. "
            f"Sunday's cross80_tail0 ({fmt_ms(views[1]['cross80_tail0'])} ms) is {abs(early):.3f} ms before "
            f"Monday's last reject ({fmt_ms(views[2]['last_reject_send'])} ms), on the closed side of Monday's book."
        ),
        "",
        f"rank_slope: {'; '.join(rank_bits)}. It is a two-point chord on accepts that were already stamped, and it is not a next-morning send.",
        "",
        "## Chart",
        "",
        "Figure: `tools/oms-radar/out/radar2/paper/oracle/shift/pattern.png`.",
        "",
        "Panel 1 is cross80_tail0 on Saturday, Sunday, and Monday. Panel 2 is reject_slope (measured), gap_slope_tail0 (Saturday and Sunday marked assumed; Monday near measured), and accept_slope.",
        "",
        (
            "Recompute: `PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 "
            "python3 tools/oms-radar/radar2/oracle/shift/mon.py`."
        ),
        "",
    ]
    return "\n".join(parts)


def plot_pattern(sat: dict, sun: dict, mon: dict) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    days = (sat, sun, mon)
    labels = ["Sat", "Sun", "Mon"]
    x = [0, 1, 2]
    views = [shown(d) for d in days]
    cross = [v["cross80_tail0"] for v in views]
    reject = [v["reject_slope"] for v in views]
    gap = [v["gap_slope_tail0"] for v in views]
    accept = [v["accept_slope"] for v in views]

    plt.rcParams.update({
        "font.size": 12,
        "axes.labelsize": 13,
        "axes.titlesize": 14,
        "xtick.labelsize": 12,
        "ytick.labelsize": 12,
        "legend.fontsize": 11,
        "axes.facecolor": "white",
        "figure.facecolor": "white",
        "savefig.facecolor": "white",
        "axes.edgecolor": "black",
        "text.color": "black",
        "axes.labelcolor": "black",
        "xtick.color": "black",
        "ytick.color": "black",
        "axes.grid": False,
    })

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10.4, 8.6), sharex=True)
    fig.patch.set_facecolor("white")

    c_cross = "#1a365d"
    c_reject = "#922b21"
    c_gap = "#b9770e"
    c_accept = "#1a5276"
    bbox = dict(boxstyle="round,pad=0.18", fc="white", ec="none", alpha=0.92)

    ax1.set_facecolor("white")
    ax1.plot(x, cross, color=c_cross, lw=2.2, marker="o", ms=9, zorder=3)
    ax1.set_title("horizontal shift of the +80 crossing")
    ax1.set_ylabel("cross80_tail0 (ms from 08:45:00)")
    y_pad = 48.0
    ax1.set_ylim(min(cross) - y_pad, max(cross) + y_pad)
    offsets = [(0, 12), (0, -18), (0, 12)]
    for i, (value, (dx, dy)) in enumerate(zip(cross, offsets)):
        ax1.annotate(
            f"{value:+.3f}",
            (x[i], value),
            textcoords="offset points",
            xytext=(dx, dy),
            ha="center",
            va="bottom" if dy > 0 else "top",
            fontsize=11,
            color="black",
            bbox=bbox,
            zorder=4,
        )

    ax2.set_facecolor("white")
    ax2.axhline(0.0, color="#cccccc", lw=0.9, zorder=0)
    ax2.plot(x, reject, color=c_reject, lw=2.2, marker="o", ms=8, label="reject_slope (measured)", zorder=3)
    ax2.plot(x, gap, color=c_gap, lw=2.2, label="gap_slope_tail0 (Sat, Sun assumed)", zorder=2)
    ax2.scatter(
        [0, 1],
        [gap[0], gap[1]],
        s=90,
        facecolors="white",
        edgecolors=c_gap,
        linewidths=2.0,
        marker="s",
        zorder=4,
    )
    ax2.scatter([2], [gap[2]], s=70, color=c_gap, marker="s", zorder=4)
    ax2.plot(x, accept, color=c_accept, lw=2.2, marker="^", ms=8, label="accept_slope", zorder=3)
    ax2.set_title("slope by day")
    ax2.set_ylabel("slope (ms of broker time per ms of send)")
    ax2.set_xlabel("day")
    ax2.set_ylim(-1.15, 7.35)
    ax2.legend(frameon=True, facecolor="white", edgecolor="black", loc="upper left")
    notes = [
        (0, gap[0], "assumed", (0, 11), "center"),
        (1, gap[1], "assumed", (0, -16), "center"),
        (2, gap[2], "near measured", (-8, 12), "right"),
    ]
    for xi, yi, text, (dx, dy), ha in notes:
        ax2.annotate(
            text,
            (xi, yi),
            textcoords="offset points",
            xytext=(dx, dy),
            ha=ha,
            va="bottom" if dy > 0 else "top",
            fontsize=10,
            color=c_gap,
            bbox=bbox,
            zorder=5,
        )

    ax2.set_xticks(x)
    ax2.set_xticklabels(labels)
    ax1.tick_params(labelbottom=False)
    for ax in (ax1, ax2):
        ax.set_xlim(-0.45, 2.45)
        for spine in ax.spines.values():
            spine.set_color("black")

    fig.tight_layout(h_pad=2.2)
    fig.savefig(PAT_PNG, dpi=140, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main() -> None:
    if REPO.name != "sarkhati-final-chanse":
        raise SystemExit(f"unexpected repo root {REPO}")
    days = [analyze(date, load_day(date)) for date in DATES]
    sat, sun, mon = days
    if not (sat["assumed"] and sun["assumed"] and not mon["assumed"]):
        raise SystemExit("gap status disagreed with the ~15 ms rule")
    for day in days:
        check_ballpark(day)
        print(
            day["date"],
            day["gap_status"],
            "gate", f"{day['gate_low']:.4f}",
            "c80", f"{day['cross80_tail0']:.4f}",
            "gap", f"{day['gap_width']:.4f}",
            "s0", f"{day['gap_slope_tail0']:.4f}",
            "rej", f"{day['reject_fit']['slope']:.4f}",
            "n", day["reject_fit"]["n"],
            "r2", f"{day['reject_fit']['r2']:.6f}",
            "acc", f"{day['accept_fit']['slope']:.4f}",
            "an", day["accept_fit"]["n"],
            "off", f"{day['send_offset']:.4f}",
            "rank", day["rank_note"],
            day["rank_slope"],
        )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    plot_pattern(sat, sun, mon)
    MON_MD.write_text(render_monday(sat, sun, mon), encoding="utf-8")
    PAT_MD.write_text(render_pattern(sat, sun, mon), encoding="utf-8")
    repeats, predict = lead_sentences(sat, sun, mon)
    print(repeats)
    print(predict)
    print(f"wrote {MON_MD}")
    print(f"wrote {PAT_MD}")
    print(f"wrote {PAT_PNG}")


if __name__ == "__main__":
    main()
