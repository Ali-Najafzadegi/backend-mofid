#!/usr/bin/env python3
"""OMS wave slope and position for Sunday 2026-12-13, symbol ختوسعه.

Saturday 2026-12-12 is recomputed with the same definition so the
displacement is Sunday minus Saturday.

Class 11000 broker event time is sent_gate_ms + rt_ms. The accept HTTP
lag is not subtracted. Class ok broker event time is create_gate_ms.

    PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 \
        python3 tools/oms-radar/radar2/oracle/shift/sun.py
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

sys.path.insert(0, "/root/sarkhati-final-chanse/tools/mcp-logs")

import readers  # noqa: E402

SYMBOL = "ختوسعه"
SATURDAY = "2026-12-12"
SUNDAY = "2026-12-13"
PLUS80 = 80.0
TAIL9_MS = 9.0
ACCEPT_WINDOW_MS = 150.0
RANK_MIN_SEP_MS = 20.0
OUT = Path(
    "/root/sarkhati-final-chanse/tools/oms-radar/out/radar2/paper/oracle/shift/2026-12-13.md"
)

# Ballpark the same definition has to recover. Tolerances are milliseconds.
BALLPARK = {
    SATURDAY: {
        "gate_low": (75.332, 0.02),
        "cross80_tail0": (-294.365, 0.02),
        "first_ok_send": (-209.486, 0.02),
        "first_ok_stamp": (252.057, 0.02),
        "gap_width": (87.0, 1.5),
    },
    SUNDAY: {
        "gate_low": (72.904, 0.02),
        "last_reject_send": (-572.096, 0.02),
        "first_ok_send": (-271.508, 0.02),
        "first_ok_stamp": (522.598, 0.02),
        "cross80_tail0": (-567.353, 0.02),
        "gap_width": (301.0, 1.5),
    },
}


def load_day(date: str) -> list[dict]:
    rows = readers.shot_params(since=date, until=date, symbol=SYMBOL)
    if not rows:
        raise SystemExit(f"no shots for {SYMBOL} on {date}")
    foreign = sorted({r.get("date") for r in rows if r.get("date") != date})
    if foreign:
        raise SystemExit(f"{date} load also returned {foreign}")
    other = sorted({r.get("symbol") for r in rows if r.get("symbol") != SYMBOL})
    if other:
        raise SystemExit(f"{date} load also returned symbols {other}")
    return rows


def ols(xs: list[float], ys: list[float]) -> dict:
    """Ordinary least squares of y on x, with intercept. Residual sd uses n-2."""
    n = len(xs)
    if n < 3 or len(ys) != n:
        raise ValueError("OLS needs at least 3 aligned points")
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
    ss = sum(e * e for e in resid)
    dof = n - 2
    return {
        "slope": slope,
        "intercept": intercept,
        "n": n,
        "dof": dof,
        "residual_sd": math.sqrt(ss / dof),
        "r2": 1.0 - ss / syy if syy > 0.0 else 1.0,
    }


def _num(row: dict, key: str) -> float:
    value = row.get(key)
    if value is None:
        raise SystemExit(f"missing {key} on {row.get('date')} {row.get('slot')} shot {row.get('shot')}")
    return float(value)


def _rank(row: dict) -> int:
    value = row.get("rank")
    if value is None:
        raise SystemExit(f"missing rank on {row.get('slot')} shot {row.get('shot')}")
    rank = float(value)
    if not rank.is_integer():
        raise SystemExit(f"non-integer rank {rank}")
    return int(rank)


def analyze(date: str, rows: list[dict]) -> dict:
    rejects = []
    accepts = []
    for row in rows:
        kind = row.get("class")
        if kind == "11000":
            send = _num(row, "sent_gate_ms")
            rt = _num(row, "rt_ms")
            rejects.append({
                "slot": row.get("slot"),
                "shot": row.get("shot"),
                "send": send,
                "rt": rt,
                "response": send + rt,
            })
        elif kind == "ok":
            send = _num(row, "sent_gate_ms")
            stamp = _num(row, "create_gate_ms")
            accepts.append({
                "slot": row.get("slot"),
                "shot": row.get("shot"),
                "send": send,
                "stamp": stamp,
                "rank": _rank(row),
            })
    if not rejects or len(accepts) < 2:
        raise SystemExit(f"{date}: need 11000 rows and at least two accepts")

    # Greatest broker response. Still a 11000, so the book was closed then.
    last_reject = max(rejects, key=lambda r: (r["response"], r["send"], str(r["slot"]), r["shot"]))
    first_ok = min(accepts, key=lambda r: (r["stamp"], r["send"], str(r["slot"]), r["shot"]))
    gate_low = last_reject["response"]
    gap_width = first_ok["send"] - last_reject["send"]
    if gap_width <= 0.0:
        raise SystemExit(f"{date}: first ok send is not after the last reject send")

    gap_slope_tail0 = (first_ok["stamp"] - gate_low) / gap_width
    gap_slope_tail9 = (first_ok["stamp"] - (gate_low - TAIL9_MS)) / gap_width
    cross80_tail0 = last_reject["send"] + (PLUS80 - gate_low) / gap_slope_tail0
    cross80_tail9 = last_reject["send"] + (PLUS80 - (gate_low - TAIL9_MS)) / gap_slope_tail9

    reject_fit = ols(
        [r["send"] for r in rejects],
        [r["response"] for r in rejects],
    )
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

    return {
        "date": date,
        "n_rows": len(rows),
        "n_11000": len(rejects),
        "n_ok": len(accepts),
        "last_reject": last_reject,
        "first_ok": first_ok,
        "gate_low": gate_low,
        "gap_width": gap_width,
        "gap_slope_tail0": gap_slope_tail0,
        "gap_slope_tail9": gap_slope_tail9,
        "cross80_tail0": cross80_tail0,
        "cross80_tail9": cross80_tail9,
        "reject_fit": reject_fit,
        "accept_fit": accept_fit,
        "accept_window_n": len(near),
        "rank_slope": rank_slope,
        "rank_note": rank_note,
        "rank_sep_ms": stamp_sep,
        "rank_pair": (early, nxt),
        "best": best,
    }


def check_ballpark(day: dict) -> None:
    expect = BALLPARK[day["date"]]
    got = {
        "gate_low": day["gate_low"],
        "cross80_tail0": day["cross80_tail0"],
        "first_ok_send": day["first_ok"]["send"],
        "first_ok_stamp": day["first_ok"]["stamp"],
        "gap_width": day["gap_width"],
        "last_reject_send": day["last_reject"]["send"],
    }
    for key, (target, tol) in expect.items():
        if abs(got[key] - target) > tol:
            raise SystemExit(
                f"{day['date']} {key}: got {got[key]:.6f}, ballpark {target} ± {tol}"
            )


def fmt_ms(value: float) -> str:
    return f"{value:+.3f}"


def fmt_slope(value: float) -> str:
    return f"{value:+.4f}"


def q_ms(value: float) -> float:
    return float(f"{value:.3f}")


def q_slope(value: float) -> float:
    return float(f"{value:.4f}")


def sunday_table(day: dict) -> list[str]:
    last = day["last_reject"]
    first = day["first_ok"]
    best = day["best"]
    rej = day["reject_fit"]
    acc = day["accept_fit"]
    if day["rank_slope"] is None:
        rank_value = "not usable"
        rank_note = f"earliest two ok stamps differ by {day['rank_sep_ms']:.3f} ms"
    else:
        rank_value = f"{day['rank_slope']:+.3f} rank/ms"
        rank_note = f"usable; stamp separation {day['rank_sep_ms']:.3f} ms"
    rows = [
        ("gate_low", f"{fmt_ms(day['gate_low'])} ms", f"last 11000 response, {last['slot']} shot {last['shot']}"),
        ("last_reject send", f"{fmt_ms(last['send'])} ms", f"rt {last['rt']:.3f} ms"),
        ("first_ok send", f"{fmt_ms(first['send'])} ms", f"{first['slot']} shot {first['shot']}, rank {first['rank']}"),
        ("first_ok stamp", f"{fmt_ms(first['stamp'])} ms", "create_gate_ms"),
        ("gap width", f"{day['gap_width']:.3f} ms", "first_ok send − last_reject send; the ASSUMED slopes cross this gap"),
        ("gap_slope_tail0", f"{fmt_slope(day['gap_slope_tail0'])} ms/ms", "ASSUMED"),
        ("gap_slope_tail9", f"{fmt_slope(day['gap_slope_tail9'])} ms/ms", "ASSUMED"),
        ("cross80_tail0", f"{fmt_ms(day['cross80_tail0'])} ms", "send where the tail-0 line hits +80"),
        ("cross80_tail9", f"{fmt_ms(day['cross80_tail9'])} ms", "send where the tail-9 line hits +80"),
        (
            "reject_slope",
            f"{fmt_slope(rej['slope'])} ms/ms",
            f"MEASURED; n={rej['n']}, residual sd {rej['residual_sd']:.3f} ms, R²={rej['r2']:.6f}",
        ),
        (
            "accept_slope",
            f"{fmt_slope(acc['slope'])} ms/ms",
            f"MEASURED; n={acc['n']}; ok sends from first_ok send through the next 150 ms",
        ),
        ("rank_slope", rank_value, rank_note),
        (
            "best ok rank",
            str(best["rank"]),
            f"send {fmt_ms(best['send'])} ms, stamp {best['stamp']:+.4f} ms, {best['slot']} shot {best['shot']}",
        ),
    ]
    lines = [
        "| quantity | value | note |",
        "|---|---:|---|",
    ]
    for name, value, note in rows:
        lines.append(f"| {name} | {value} | {note} |")
    return lines


def displacement_table(sat: dict, sun: dict) -> tuple[list[str], dict]:
    """Sunday minus Saturday, from the same displayed rounding."""
    fields = [
        ("gate_low", "ms", False),
        ("cross80_tail0", "ms", False),
        ("cross80_tail9", "ms", False),
        ("first_ok stamp", "ms", False),
        ("first_ok send", "ms", False),
        ("gap_slope_tail0", "ms/ms", True),
        ("reject_slope", "ms/ms", True),
        ("accept_slope", "ms/ms", True),
    ]

    def pick(day: dict, name: str) -> float:
        if name == "first_ok stamp":
            return day["first_ok"]["stamp"]
        if name == "first_ok send":
            return day["first_ok"]["send"]
        if name == "reject_slope":
            return day["reject_fit"]["slope"]
        if name == "accept_slope":
            return day["accept_fit"]["slope"]
        return day[name]

    delta = {}
    lines = [
        "| quantity | Saturday | Sunday | Sunday − Saturday |",
        "|---|---:|---:|---:|",
    ]
    for name, unit, is_slope in fields:
        raw_sat = pick(sat, name)
        raw_sun = pick(sun, name)
        if is_slope:
            left = q_slope(raw_sat)
            right = q_slope(raw_sun)
            shown = q_slope(right - left)
            cell = fmt_slope
        else:
            left = q_ms(raw_sat)
            right = q_ms(raw_sun)
            shown = q_ms(right - left)
            cell = fmt_ms
        delta[name] = shown
        lines.append(
            f"| {name} | {cell(left)} {unit} | {cell(right)} {unit} | {cell(shown)} {unit} |"
        )
    return lines, delta


def big_move(delta: dict) -> str:
    return (
        "The big move is the +80 crossing, "
        f"{delta['cross80_tail0']:+.3f} ms on tail 0 and {delta['cross80_tail9']:+.3f} ms on tail 9, "
        f"while gate_low moved only {delta['gate_low']:+.3f} ms; "
        f"the first ok stamp moved {delta['first_ok stamp']:+.3f} ms and the measured reject slope flattened by {delta['reject_slope']:+.4f}."
    )


def render(sat: dict, sun: dict) -> str:
    disp_lines, delta = displacement_table(sat, sun)
    parts = [
        f"# {SUNDAY} یکشنبه — {SYMBOL}",
        "",
        "Sunday values. Class 11000 event time is `sent_gate_ms + rt_ms`; class ok event time is `create_gate_ms`. The accept HTTP lag is not subtracted.",
        "",
        *sunday_table(sun),
        "",
        "Saturday-to-Sunday displacement, Sunday minus Saturday, same definition on both days. Negative means Sunday is earlier for times, or flatter for slopes.",
        "",
        *disp_lines,
        "",
        big_move(delta),
        "",
    ]
    return "\n".join(parts)


def main() -> None:
    saturday = analyze(SATURDAY, load_day(SATURDAY))
    sunday = analyze(SUNDAY, load_day(SUNDAY))
    for day in (saturday, sunday):
        print(
            day["date"],
            "gate_low", f"{day['gate_low']:.6f}",
            "last_send", f"{day['last_reject']['send']:.6f}",
            "first_send", f"{day['first_ok']['send']:.6f}",
            "first_stamp", f"{day['first_ok']['stamp']:.6f}",
            "gap", f"{day['gap_width']:.6f}",
            "s0", f"{day['gap_slope_tail0']:.6f}",
            "s9", f"{day['gap_slope_tail9']:.6f}",
            "c0", f"{day['cross80_tail0']:.6f}",
            "c9", f"{day['cross80_tail9']:.6f}",
            "rej", f"{day['reject_fit']['slope']:.6f}",
            "n", day["reject_fit"]["n"],
            "sd", f"{day['reject_fit']['residual_sd']:.6f}",
            "r2", f"{day['reject_fit']['r2']:.6f}",
            "acc", f"{day['accept_fit']['slope']:.6f}",
            "an", day["accept_fit"]["n"],
            "rank", day["rank_note"],
            day["rank_slope"],
            "best", day["best"]["rank"],
            f"{day['best']['send']:.6f}",
            f"{day['best']['stamp']:.6f}",
        )
    check_ballpark(saturday)
    check_ballpark(sunday)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(saturday, sunday), encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
