#!/usr/bin/env python3
"""Send-time oracle for 2026-12-14, symbol ختوسعه.

The gate is the latest class-11000 response on the broker clock through the
earliest logged accept stamp. The accept-side delay rt - wait is not the
reject tail. Standard library. Deterministic.

Run: nice -n 19 taskset -c 0,1 python3 tools/oms-radar/radar2/oracle/day_2026_12_14.py
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "tools" / "mcp-logs"))

import readers  # noqa: E402

DAY = "2026-12-14"
SYMBOL = "ختوسعه"
OUT = (
    ROOT
    / "tools"
    / "oms-radar"
    / "out"
    / "radar2"
    / "paper"
    / "oracle"
    / "2026-12-14.md"
)
OPEN_MS = (8 * 3600 + 45 * 60) * 1_000_000  # 08:45:00.000000 in µs
C_TAILS = (0.0, 9.0)


def broker_clock(send_ms: float) -> str:
    """Broker clock for a millisecond offset from 08:45:00.000."""
    us = send_ms * 1000.0
    if us >= 0.0:
        us_i = int(math.floor(us + 0.5))
    else:
        us_i = -int(math.floor(-us + 0.5))
    total = OPEN_MS + us_i
    if total < 0:
        raise RuntimeError(f"send {send_ms} is before midnight")
    sec, rem = divmod(total, 1_000_000)
    hour, sec = divmod(sec, 3600)
    minute, sec = divmod(sec, 60)
    return f"{hour:02d}:{minute:02d}:{sec:02d}.{rem:06d}"


def load() -> list[dict]:
    shots = readers.shot_params(since=DAY, until=DAY)
    rows = [r for r in shots if r.get("symbol") == SYMBOL]
    if not rows:
        raise RuntimeError(f"no shots for {SYMBOL} on {DAY}")
    if any(r.get("date") != DAY for r in rows):
        raise RuntimeError("shot date filter leaked")
    return rows


def connect(send_l: float, stamp_l: float, send_r: float, stamp_r: float) -> dict:
    """Straight line stamp(send) through the two gap endpoints."""
    ds = send_r - send_l
    if ds <= 0:
        raise RuntimeError("gap sends are not ordered")
    beta = (stamp_r - stamp_l) / ds  # d(stamp)/d(send)
    # stamp = (stamp_l - beta * send_l) + beta * send
    # W = stamp - send = (stamp_l - beta * send_l) + (beta - 1) * send
    intercept = stamp_l - beta * send_l
    return {
        "beta": beta,
        "stamp_intercept": intercept,
        "w_intercept": intercept,  # W intercept equals stamp intercept; W slope is beta - 1
        "w_slope": beta - 1.0,
        "send_lo": send_l,
        "send_hi": send_r,
        "stamp_lo": stamp_l,
        "stamp_hi": stamp_r,
    }


def stamp_of(fit: dict, send: float) -> float:
    return fit["stamp_intercept"] + fit["beta"] * send


def send_of(fit: dict, stamp: float) -> float:
    return (stamp - fit["stamp_intercept"]) / fit["beta"]


def build(rows: list[dict]) -> dict:
    oks = [r for r in rows if r["class"] == "ok"]
    rejs = [r for r in rows if r["class"] == "11000"]
    if not oks or not rejs:
        raise RuntimeError("missing accepts or 11000s")
    if any(r["shot"] != 0 for r in rejs):
        raise RuntimeError("expected every 11000 to be shot 0")
    if any(r.get("create_gate_ms") is None or r.get("wait_ms") is None for r in oks):
        raise RuntimeError("an accepted shot is missing its stamp")
    if any(r.get("rank") is None for r in oks):
        raise RuntimeError("an accepted shot is missing rank")

    ident = [abs(r["create_gate_ms"] - (r["sent_gate_ms"] + r["wait_ms"])) for r in oks]
    max_abs_ident = max(ident)

    # Accept-side delay: response after OMS create. Not the reject tail.
    cs = [float(r["rt_ms"]) - float(r["wait_ms"]) for r in oks]
    c_accept = sum(cs) / len(cs)
    c_sse = sum((x - c_accept) ** 2 for x in cs)
    c_sd = math.sqrt(c_sse / (len(cs) - 1))

    for r in rejs:
        r["response_gate_ms"] = float(r["sent_gate_ms"]) + float(r["rt_ms"])
    last_rej = max(rejs, key=lambda r: (r["response_gate_ms"], r["sent_gate_ms"], r["slot"]))
    first_ok = min(oks, key=lambda r: (r["create_gate_ms"], r["sent_gate_ms"], r["slot"]))
    by_stamp = sorted(oks, key=lambda r: (r["create_gate_ms"], r["sent_gate_ms"], r["slot"]))
    second_ok = by_stamp[1]

    gate_lo = float(last_rej["response_gate_ms"])  # book still closed here
    gate_hi = float(first_ok["create_gate_ms"])
    if not (gate_lo < 80.0 <= gate_hi):
        raise RuntimeError(f"+80 not inside ({gate_lo}, {gate_hi}]")
    gate_mid = 0.5 * (gate_lo + gate_hi)

    send_l = float(last_rej["sent_gate_ms"])
    send_r = float(first_ok["sent_gate_ms"])
    stamp_r = gate_hi
    rank_r = float(first_ok["rank"])
    send_mid = 0.5 * (send_l + send_r)

    # Rank chord on the first two accepts only.
    s1 = float(first_ok["create_gate_ms"])
    r1 = float(first_ok["rank"])
    s2 = float(second_ok["create_gate_ms"])
    r2 = float(second_ok["rank"])
    b_rank = (r2 - r1) / (s2 - s1)

    def rank_at(stamp: float) -> float:
        return r1 + b_rank * (stamp - s1)

    # Stamp that would make this chord equal 600. Outside the bracket.
    stamp_at_600 = s1 + (600.0 - r1) / b_rank

    scenarios = []
    for c_tail in C_TAILS:
        stamp_l = gate_lo - c_tail
        fit = connect(send_l, stamp_l, send_r, stamp_r)
        if not (4.0 < fit["beta"] < 10.0):
            raise RuntimeError(f"stamp slope {fit['beta']} is not near 6")
        targets = [
            ("gate, just after response", gate_lo),
            ("+80", 80.0),
            ("bracket midpoint", gate_mid),
        ]
        solved = []
        for name, stamp in targets:
            if stamp < stamp_l - 1e-9 or stamp > stamp_r + 1e-9:
                raise RuntimeError(f"{name} stamp {stamp} is off the {c_tail} segment")
            send = send_of(fit, stamp)
            solved.append(
                {
                    "name": name,
                    "stamp": stamp,
                    "send": send,
                    "clock": broker_clock(send),
                    "rank": rank_at(stamp),
                    "flag": "EXTRAPOLATION",
                }
            )
        scenarios.append(
            {
                "c_tail": c_tail,
                "stamp_l": stamp_l,
                "fit": fit,
                "solved": solved,
                "stamp_at_send_mid": stamp_of(fit, send_mid),
            }
        )

    best = min(oks, key=lambda r: (r["rank"], r["create_gate_ms"], r["sent_gate_ms"]))
    if best is not first_ok:
        raise RuntimeError("best rank is not the earliest accept")

    points = []
    for r in rejs:
        points.append(
            {
                "slot": r["slot"],
                "shot": r["shot"],
                "cls": r["class"],
                "send": float(r["sent_gate_ms"]),
                "rt": float(r["rt_ms"]),
                "wait": None,
                "stamp": None,
                "rank": None,
                "stamp_corr": float(r["response_gate_ms"]),
            }
        )
    for r in oks:
        points.append(
            {
                "slot": r["slot"],
                "shot": r["shot"],
                "cls": r["class"],
                "send": float(r["sent_gate_ms"]),
                "rt": float(r["rt_ms"]),
                "wait": float(r["wait_ms"]),
                "stamp": float(r["create_gate_ms"]),
                "rank": float(r["rank"]),
                "stamp_corr": float(r["create_gate_ms"]),
            }
        )
    points.sort(key=lambda p: (p["send"], p["slot"], p["shot"]))

    other = {}
    for r in rows:
        if r["class"] in ("ok", "11000"):
            continue
        other.setdefault(r["class"], []).append(r)

    return {
        "n_rows": len(rows),
        "n_ok": len(oks),
        "n_rej": len(rejs),
        "other": other,
        "max_abs_ident": max_abs_ident,
        "c_accept": c_accept,
        "c_sd": c_sd,
        "c_n": len(cs),
        "c_min": min(cs),
        "c_max": max(cs),
        "gate_lo": gate_lo,
        "gate_hi": gate_hi,
        "gate_mid": gate_mid,
        "last_rej": last_rej,
        "first_ok": first_ok,
        "second_ok": second_ok,
        "send_l": send_l,
        "send_r": send_r,
        "send_mid": send_mid,
        "b_rank": b_rank,
        "rank_at": rank_at,
        "stamp_at_600": stamp_at_600,
        "scenarios": scenarios,
        "best": best,
        "points": points,
        "rej_points": [p for p in points if p["cls"] == "11000"],
        "ok_points": [p for p in points if p["cls"] == "ok"],
        "earliest_stamp": s1,
        "rank_chord": (s1, r1, s2, r2),
    }


def render(ctx: dict) -> str:
    lo = ctx["gate_lo"]
    hi = ctx["gate_hi"]
    mid = ctx["gate_mid"]
    b = ctx["b_rank"]
    s1, r1, s2, r2 = ctx["rank_chord"]
    first = ctx["first_ok"]
    second = ctx["second_ok"]
    last = ctx["last_rej"]
    lines: list[str] = []
    a = lines.append

    a(f"# {DAY} {SYMBOL} — send time for the best queue rank")
    a("")
    a(
        "Recomputed from this morning's shots. "
        "The gate is the latest class-11000 response on the broker clock "
        "through the earliest logged accept stamp. "
        "The mean of rt − wait on accepts is not used."
    )
    a("")
    a("## Answer")
    a("")
    a(
        f"**Gate bracket ({lo:.4f}, {hi:.4f}] ms.** "
        f"The book was still closed at the last 11000 response, "
        f"{last['slot']} shot {last['shot']}: "
        f"send {ctx['send_l']:.4f} + rt {float(last['rt_ms']):.0f} = **{lo:.4f}**. "
        f"The earliest accept stamp is logged at **{hi:.4f}** and does not depend on a tail. "
        f"**+80 is inside the bracket.** "
        f"Midpoint of the bracket: **{mid:.4f}** ms."
    )
    a("")
    a(
        "The last reject has no logged OMS stamp. "
        "Its stamp is bounded by response − c_tail with c_tail in {0, 9} only. "
        "0 means the stamp is the response. 9 is the historical guess. "
        f"The right end of the line is fixed: {first['slot']} shot {first['shot']}, "
        f"send {ctx['send_r']:.4f}, stamp {hi:.4f}, rank {float(first['rank']):.0f}. "
        "A straight line between those sends is inverted below. "
        "The stamp slope is near 6, not 26."
    )
    a("")
    for sc in ctx["scenarios"]:
        fit = sc["fit"]
        a(
            f"**c_tail = {sc['c_tail']:.0f}.** "
            f"Left stamp = {lo:.4f} − {sc['c_tail']:.0f} = {sc['stamp_l']:.4f}. "
            f"stamp(send) = {sc['stamp_l']:.4f} + {fit['beta']:.6f} × (send − ({ctx['send_l']:.4f})), "
            f"so d(stamp)/d(send) = {fit['beta']:.6f}. "
            f"W(send) = stamp − send = {fit['w_intercept']:.6f} + {fit['w_slope']:.6f} × send. "
            f"n = 2, residual 0. Valid only for send in [{ctx['send_l']:.4f}, {ctx['send_r']:.4f}]."
        )
        a("")
        a(
            f"rank(send) = {r1:.0f} + {b:.6f} × (send + W(send) − {s1:.4f}), "
            f"W(send) = {fit['w_intercept']:.6f} + {fit['w_slope']:.6f} × send, "
            f"c_tail = {sc['c_tail']:.0f}, send ∈ [{ctx['send_l']:.4f}, {ctx['send_r']:.4f}]."
        )
        a("")

    a("| c_tail | target | stamp (ms) | send (ms) | broker clock | implied rank | |")
    a("|---:|---|---:|---:|---|---:|---|")
    for sc in ctx["scenarios"]:
        for row in sc["solved"]:
            a(
                f"| {sc['c_tail']:.0f} | {row['name']} | {row['stamp']:.4f} | {row['send']:.4f} | "
                f"{row['clock']} | {row['rank']:.1f} | {row['flag']} |"
            )
    a("")
    a(
        f"The midpoint of the two sends is **{ctx['send_mid']:.4f}** ms "
        f"({broker_clock(ctx['send_mid'])}). "
        "On a straight line that send stamps at the midpoint of the two endpoint stamps:"
    )
    a("")
    for sc in ctx["scenarios"]:
        a(
            f"- c_tail = {sc['c_tail']:.0f}: stamp **{sc['stamp_at_send_mid']:.4f}** "
            f"(endpoint stamps {sc['stamp_l']:.4f} and {hi:.4f})."
        )
    a("")
    a(
        f"Rank uses only the first two accepts, not the other 23. "
        f"{first['slot']} stamp {s1:.4f} rank {r1:.0f}; "
        f"{second['slot']} stamp {s2:.4f} rank {r2:.0f}. "
        f"Slope ({r2:.0f} − {r1:.0f}) / ({s2:.4f} − {s1:.4f}) = **{b:.6f} rank per ms**. "
        f"n = 2, residual 0. "
        f"rank(stamp) = {r1:.0f} + {b:.6f} × (stamp − {s1:.4f}). "
        f"At +80 the implied rank is **{ctx['rank_at'](80.0):.1f}**. "
        f"At the gate, stamp just after {lo:.4f}, the implied rank is **{ctx['rank_at'](lo):.1f}**. "
        f"At the bracket midpoint {mid:.4f} it is **{ctx['rank_at'](mid):.1f}**. "
        "Every one of those stamps is before the earliest real accept, so every one is an **EXTRAPOLATION**."
    )
    a("")
    a(
        f"No accept was stamped before {ctx['earliest_stamp']:.4f}, "
        f"so a rank under 600 is not observed. "
        f"This extrapolation does not produce one either: "
        f"the chord would reach rank 600 only at stamp {ctx['stamp_at_600']:.4f}, "
        f"which is outside the gate bracket and is not a result used here. "
        f"The implied ranks above are all above 1900."
    )
    a("")
    best = ctx["best"]
    a(
        f"**What we fired.** Best rank **{float(best['rank']):.0f}**, "
        f"slot {best['slot']} shot {best['shot']}, "
        f"send **{float(best['sent_gate_ms']):.4f}** ms "
        f"({broker_clock(float(best['sent_gate_ms']))}), "
        f"stamp **{float(best['create_gate_ms']):.4f}**. "
        "Positive miss means that shot was later than the target."
    )
    a("")
    a("| c_tail | versus | target stamp | target send | miss send (ms) | miss stamp (ms) |")
    a("|---:|---|---:|---:|---:|---:|")
    best_send = float(best["sent_gate_ms"])
    best_stamp = float(best["create_gate_ms"])
    for sc in ctx["scenarios"]:
        for row in sc["solved"]:
            if row["name"] == "bracket midpoint":
                continue
            a(
                f"| {sc['c_tail']:.0f} | {row['name']} | {row['stamp']:.4f} | {row['send']:.4f} | "
                f"{best_send - row['send']:.4f} | {best_stamp - row['stamp']:.4f} |"
            )
    a("")
    a(
        "Least sure about c_tail. Nothing in the 11000 rows measures a 0 ms tail against a 9 ms tail; "
        "both are bounds, and they move the +80 send by under 1 ms and the gate send by about 1.4 ms. "
        "The rank slope is two points. It is an extrapolation before any logged accept, "
        "and it is not a claim that a rank under 600 was available."
    )
    a("")
    a("## 1. What is not the reject tail")
    a("")
    a(
        f"On the {ctx['c_n']} accepts, create_gate_ms = sent_gate_ms + wait_ms "
        f"with max absolute error {ctx['max_abs_ident']:.3e} ms. "
        f"rt_ms − wait_ms has mean {ctx['c_accept']:.4f} ms, "
        f"residual sd {ctx['c_sd']:.4f} ms, range {ctx['c_min']:.4f} to {ctx['c_max']:.4f}. "
        "That number is the delay from the OMS create time until the HTTP response. "
        "It is not the tail that turns a 11000 round trip into an OMS stamp. "
        f"Subtracting it from {last['slot']}'s round trip would put the stamp at "
        f"{lo - ctx['c_accept']:.4f} ms, before 08:45, which contradicts the response at {lo:.4f}. "
        f"The first accept's own rt − wait is "
        f"{float(first['rt_ms']) - float(first['wait_ms']):.4f} ms. "
        "That is again response-after-create on an accept, and it is not used as the reject tail."
    )
    a("")
    a(
        "On a 11000, rt_ms is the observed pipeline wait. "
        "The low end of the gate is the latest 11000 response on the broker clock, "
        "sent_gate_ms + rt_ms. No further subtraction."
    )
    a("")
    a("## 2. The gate")
    a("")
    a("| edge | what | ms |")
    a("|---|---|---:|")
    a(f"| low, still closed | {last['slot']} shot 0 response = send + rt | {lo:.4f} |")
    a(f"| high, open by here | {first['slot']} shot 0 logged create_gate_ms | {hi:.4f} |")
    a(f"| midpoint | ({lo:.4f} + {hi:.4f}) / 2 | {mid:.4f} |")
    a("")
    a(
        f"Bracket **({lo:.4f}, {hi:.4f}]**. "
        f"+80 is inside. Width {hi - lo:.4f} ms. "
        "The high end is a logged stamp."
    )
    a("")
    a("## 3. The gap line")
    a("")
    a(
        f"Left send {ctx['send_l']:.4f} ({last['slot']} shot 0). "
        f"Right send {ctx['send_r']:.4f} ({first['slot']} shot 0). "
        f"Send gap {ctx['send_r'] - ctx['send_l']:.4f} ms. "
        "The line is only valid on that gap."
    )
    a("")
    a("| c_tail | left stamp | d(stamp)/d(send) | W slope | send at 56.946+ | send at +80 | send at midpoint | stamp at send −543.781 |")
    a("|---:|---:|---:|---:|---:|---:|---:|---:|")
    for sc in ctx["scenarios"]:
        fit = sc["fit"]
        by_name = {row["name"]: row for row in sc["solved"]}
        a(
            f"| {sc['c_tail']:.0f} | {sc['stamp_l']:.4f} | {fit['beta']:.6f} | {fit['w_slope']:.6f} | "
            f"{by_name['gate, just after response']['send']:.4f} | "
            f"{by_name['+80']['send']:.4f} | "
            f"{by_name['bracket midpoint']['send']:.4f} | "
            f"{sc['stamp_at_send_mid']:.4f} |"
        )
    a("")
    a(
        f"Under c_tail = 0 the left stamp equals the response {lo:.4f}, "
        f"so the send for a stamp just after {lo:.4f} is the last reject's own send, "
        f"{ctx['send_l']:.4f}, and the open side is the next instant on the line. "
        f"Under c_tail = 9 the left stamp is {lo - 9:.4f}, "
        f"so stamp {lo:.4f} sits inside the segment and the gate send is later than {ctx['send_l']:.4f}."
    )
    a("")
    a(
        f"Under c_tail = 0 the bracket midpoint and the stamp at the send midpoint are the same number, "
        f"{mid:.4f}, because the left stamp is the low end of the bracket. "
        f"Under c_tail = 9 the send midpoint {ctx['send_mid']:.4f} stamps at "
        f"{ctx['scenarios'][1]['stamp_at_send_mid']:.4f}, "
        f"which is not the bracket midpoint {mid:.4f}."
    )
    a("")
    a("## 4. Rank")
    a("")
    a(
        f"The 25-point line is not used. It does not pass through the best accept. "
        f"The chord of the first two accepts is the slope that is extrapolated."
    )
    a("")
    a("| slot | shot | stamp | rank |")
    a("|---|---:|---:|---:|")
    a(f"| {first['slot']} | {first['shot']} | {s1:.4f} | {r1:.0f} |")
    a(f"| {second['slot']} | {second['shot']} | {s2:.4f} | {r2:.0f} |")
    a("")
    a(
        f"Slope {b:.6f} rank/ms. "
        f"Implied rank at +80: {ctx['rank_at'](80.0):.1f}, EXTRAPOLATION. "
        f"Implied rank at the gate (stamp {lo:.4f}): {ctx['rank_at'](lo):.1f}, EXTRAPOLATION. "
        f"Implied rank at the bracket midpoint {mid:.4f}: {ctx['rank_at'](mid):.1f}, EXTRAPOLATION. "
        f"No logged accept sits before {s1:.4f}. "
        f"A rank under 600 is not observed, and this chord does not produce one inside the bracket."
    )
    a("")
    a("## 5. Formula")
    a("")
    for sc in ctx["scenarios"]:
        fit = sc["fit"]
        a(
            f"c_tail = {sc['c_tail']:.0f}: "
            f"rank(send) = {r1:.0f} + {b:.6f} × (send + {fit['w_intercept']:.6f} + {fit['w_slope']:.6f} × send − {s1:.4f}), "
            f"send ∈ [{ctx['send_l']:.4f}, {ctx['send_r']:.4f}]."
        )
        a("")
    a(
        "Same rank chord in both lines. Only W changes with c_tail. "
        "Do not use either line outside that 10.5 ms gap."
    )
    a("")
    a("## Shots")
    a("")
    a(
        f"{ctx['n_rows']} shots. "
        f"Used for the gate: {ctx['n_rej']} class 11000 and the earliest of {ctx['n_ok']} class ok. "
        "The rank chord uses the first two accepts. "
        "Not given a corrected stamp: "
        + ", ".join(
            f"{cls} n={len(group)}"
            for cls, group in sorted(ctx["other"].items())
        )
        + ". They have no logged OMS create time, and a 11000 response is the only reject time used."
    )
    a("")
    a(
        "`stamp` is the logged create_gate_ms. "
        "`stamp_corr` is that logged stamp on an accept, and sent_gate_ms + rt_ms on a 11000 "
        "(the broker response; c_tail = 0). "
        "The c_tail = 9 bound on a 11000 is stamp_corr − 9. It is not a logged field."
    )
    a("")
    a("### Class 11000")
    a("")
    a("| slot | shot | send | rt | wait | stamp | rank | stamp_corr |")
    a("|---|---:|---:|---:|---:|---:|---:|---:|")
    for p in ctx["rej_points"]:
        a(
            f"| {p['slot']} | {p['shot']} | {p['send']:.4f} | {p['rt']:.0f} | — | — | — | "
            f"{p['stamp_corr']:.4f} |"
        )
    a("")
    a("### Class ok")
    a("")
    a("| slot | shot | send | rt | wait | stamp | rank | stamp_corr |")
    a("|---|---:|---:|---:|---:|---:|---:|---:|")
    for p in ctx["ok_points"]:
        a(
            f"| {p['slot']} | {p['shot']} | {p['send']:.4f} | {p['rt']:.0f} | {p['wait']:.4f} | "
            f"{p['stamp']:.4f} | {p['rank']:.0f} | {p['stamp_corr']:.4f} |"
        )
    a("")
    return "\n".join(lines) + "\n"


def main() -> None:
    ctx = build(load())
    if ctx["max_abs_ident"] > 1e-9:
        raise RuntimeError("identity failed")
    text = render(ctx)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT}")
    print(
        f"gate=({ctx['gate_lo']:.4f}, {ctx['gate_hi']:.4f}] mid={ctx['gate_mid']:.4f} "
        f"80_inside=True"
    )
    print(
        f"rank slope={ctx['b_rank']:.6f} "
        f"rank80={ctx['rank_at'](80.0):.2f} rank_gate={ctx['rank_at'](ctx['gate_lo']):.2f} "
        f"stamp_at_600={ctx['stamp_at_600']:.4f}"
    )
    best_send = float(ctx["best"]["sent_gate_ms"])
    best_stamp = float(ctx["best"]["create_gate_ms"])
    for sc in ctx["scenarios"]:
        fit = sc["fit"]
        print(
            f"c_tail={sc['c_tail']:.0f} beta={fit['beta']:.6f} "
            f"left_stamp={sc['stamp_l']:.4f} stamp_at_send_mid={sc['stamp_at_send_mid']:.4f}"
        )
        for row in sc["solved"]:
            print(
                f"  {row['name']}: send={row['send']:.4f} {row['clock']} "
                f"stamp={row['stamp']:.4f} rank={row['rank']:.1f} "
                f"miss_send={best_send - row['send']:.4f} miss_stamp={best_stamp - row['stamp']:.4f}"
            )


if __name__ == "__main__":
    main()
