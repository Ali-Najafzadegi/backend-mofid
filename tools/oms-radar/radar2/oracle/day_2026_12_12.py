#!/usr/bin/env python3
"""Gate and send window for ختوسعه on 2026-12-12.

Recomputed from that morning's shots. Standard library. No network.

On a 11000, rt_ms is the pipeline wait and the broker-clock response is
sent_gate_ms + rt_ms. The accept-side mean of (rt_ms - wait_ms) is the lag
from OMS create to the HTTP response. It is not subtracted from a reject.

    PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 \\
        python3 tools/oms-radar/radar2/oracle/day_2026_12_12.py
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[4]
sys.path.insert(0, str(REPO / "tools" / "mcp-logs"))

import readers  # noqa: E402

OUT = REPO / "tools" / "oms-radar" / "out" / "radar2" / "paper" / "oracle" / "2026-12-12.md"
DAY = "2026-12-12"
SYMBOL = "ختوسعه"
OWNER_STAMP_MS = 80.0
# Tail subtracted from a reject response. Never the accept HTTP lag.
C_TAILS = (0.0, 9.0)

_KEEP = (
    "sent_gate_ms",
    "sent_tod",
    "rt_ms",
    "wait_ms",
    "create_gate_ms",
    "rank",
    "class",
    "slot",
    "shot",
    "late_us",
)


def broker_clock(gate_ms: float) -> str:
    """Broker clock of a millisecond offset from 08:45:00.000."""
    us = (8 * 3600 + 45 * 60) * 1_000_000 + int(round(float(gate_ms) * 1000.0))
    if us < 0:
        raise ValueError(f"clock before midnight: {gate_ms}")
    hour, rem = divmod(us, 3600 * 1_000_000)
    minute, rem = divmod(rem, 60 * 1_000_000)
    second, micro = divmod(rem, 1_000_000)
    return f"{hour:02d}:{minute:02d}:{second:02d}.{micro:06d}"


def fms(value: float, nd: int = 3) -> str:
    return f"{value:.{nd}f}"


def frank(value: float) -> str:
    if abs(value - round(value)) < 5e-4:
        return str(int(round(value)))
    return f"{value:.1f}"


def slot_key(slot: str) -> tuple:
    text = slot or ""
    if text.startswith("A") and text[1:].isdigit():
        return (0, int(text[1:]))
    return (1, text)


def _num(row: dict, key: str) -> float:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{row.get('slot')} shot {row.get('shot')} missing {key}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(key)
    return number


def load_rows() -> list[dict]:
    shots = readers.shot_params(since=DAY, until=DAY)
    rows = []
    for raw in shots:
        if raw.get("symbol") != SYMBOL:
            continue
        rows.append({key: raw.get(key) for key in _KEEP})
    if not rows:
        raise SystemExit(f"no shots for {SYMBOL} on {DAY}")
    return rows


def ols(xs: list[float], ys: list[float]) -> dict:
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
    b = sxy / sxx
    a = my - b * mx
    resid = [y - (a + b * x) for x, y in zip(xs, ys)]
    ss = sum(e * e for e in resid)
    dof = n - 2
    return {
        "a": a,
        "b": b,
        "n": n,
        "dof": dof,
        "sd": math.sqrt(ss / dof),
        "r2": 1.0 - ss / syy if syy > 0.0 else 1.0,
        "max_abs": max(abs(e) for e in resid),
    }


def constant_fit(values: list[float]) -> dict:
    n = len(values)
    c = sum(values) / n
    resid = [v - c for v in values]
    ss = sum(e * e for e in resid)
    ordered = sorted(values)
    mid = n // 2
    median = ordered[mid] if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
    return {
        "c": c,
        "n": n,
        "dof": n - 1,
        "sd": math.sqrt(ss / (n - 1)),
        "max_abs": max(abs(e) for e in resid),
        "min": ordered[0],
        "max": ordered[-1],
        "median": median,
    }


def line_send(send_l: float, stamp_l: float, send_r: float, stamp_r: float, target: float) -> float:
    """Invert the straight line through the two points. Residual is zero (n=2)."""
    span_s = send_r - send_l
    span_t = stamp_r - stamp_l
    if span_s <= 0.0 or span_t <= 0.0:
        raise SystemExit("boundary line is not increasing")
    return send_l + (target - stamp_l) * span_s / span_t


def prepare(rows: list[dict]) -> dict:
    ok_rows = [r for r in rows if r["class"] == "ok"]
    rej_rows = [r for r in rows if r["class"] == "11000"]
    post_rows = [r for r in rows if r["class"] == "post-sit"]
    other = [r["class"] for r in rows if r["class"] not in ("ok", "11000", "post-sit")]
    if other:
        raise SystemExit(f"unexpected class {other}")

    points = []
    id_err = []
    c_http = []
    for row in ok_rows:
        send = _num(row, "sent_gate_ms")
        rt = _num(row, "rt_ms")
        wait = _num(row, "wait_ms")
        create = _num(row, "create_gate_ms")
        rank = _num(row, "rank")
        if rank <= 0:
            raise SystemExit(f"ok shot with non-positive rank {row['slot']}")
        id_err.append(create - (send + wait))
        c_http.append(rt - wait)
        points.append(
            {
                "slot": row["slot"],
                "shot": int(row["shot"]),
                "class": "ok",
                "send": send,
                "sent_tod": row.get("sent_tod"),
                "rt": rt,
                "wait": wait,
                "response": send + rt,
                "stamp": create,
                "stamp_how": "create",
                "rank": rank,
            }
        )
    for row in rej_rows:
        send = _num(row, "sent_gate_ms")
        rt = _num(row, "rt_ms")
        response = send + rt
        points.append(
            {
                "slot": row["slot"],
                "shot": int(row["shot"]),
                "class": "11000",
                "send": send,
                "sent_tod": row.get("sent_tod"),
                "rt": rt,
                "wait": None,
                "response": response,
                "stamp": response,
                "stamp_how": "response",
                "rank": None,
            }
        )
    points.sort(key=lambda p: (p["send"], slot_key(p["slot"]), p["shot"]))
    return {
        "rows": rows,
        "post": post_rows,
        "points": points,
        "ident_max": max(abs(e) for e in id_err),
        "ident_n": len(id_err),
        "c_http": constant_fit(c_http),
    }


def analyze(prep: dict) -> dict:
    points = prep["points"]
    rej = [p for p in points if p["class"] == "11000"]
    acc = [p for p in points if p["class"] == "ok"]
    if not rej or not acc:
        raise SystemExit("need both rejects and accepts")

    # Broker response on a 11000. No tail subtracted.
    lo_point = max(rej, key=lambda p: (p["response"], p["send"]))
    hi_point = min(acc, key=lambda p: (p["stamp"], p["send"]))
    lo = lo_point["response"]
    hi = hi_point["stamp"]
    if not (lo < OWNER_STAMP_MS <= hi):
        raise SystemExit(f"+80 is not inside ({lo}, {hi}]")
    # The latest response must be the right edge of the rejected sends.
    if any(p["send"] > lo_point["send"] + 1e-9 for p in rej):
        raise SystemExit("a later reject send exists; the gap is not the one between these two shots")
    if any(p["send"] < hi_point["send"] - 1e-9 for p in acc):
        raise SystemExit("an earlier accept send exists")
    between = [
        p for p in points if lo_point["send"] + 1e-9 < p["send"] < hi_point["send"] - 1e-9
    ]
    if between:
        raise SystemExit("a shot sits inside the send gap")
    if any(p["response"] > lo + 1e-9 for p in rej):
        raise SystemExit("a reject response is later than the bracket low end")

    gap_send = hi_point["send"] - lo_point["send"]
    aims = []
    for c_tail in C_TAILS:
        if c_tail not in (0.0, 9.0):
            raise SystemExit("c_tail must be 0 or 9")
        stamp_l = lo - c_tail
        slope = (hi - stamp_l) / gap_send
        for name, target in (("gate low end", lo), ("+80.0", OWNER_STAMP_MS)):
            send = line_send(lo_point["send"], stamp_l, hi_point["send"], hi, target)
            if not (lo_point["send"] - 1e-6 <= send <= hi_point["send"] + 1e-6):
                raise SystemExit(f"{name} at c_tail {c_tail} fell outside the gap")
            aims.append(
                {
                    "c_tail": c_tail,
                    "name": name,
                    "target": target,
                    "stamp_l": stamp_l,
                    "slope": slope,
                    "send": send,
                    "clock": broker_clock(send),
                    "inside_open_gap": lo_point["send"] < send < hi_point["send"],
                }
            )

    by_stamp = sorted(acc, key=lambda p: (p["stamp"], p["send"]))
    first, second = by_stamp[0], by_stamp[1]
    local_slope = (second["rank"] - first["rank"]) / (second["stamp"] - first["stamp"])
    local_at_80 = first["rank"] + local_slope * (OWNER_STAMP_MS - first["stamp"])
    if local_at_80 >= 1.0:
        raise SystemExit("local rank slope did not go negative at +80; check the accepts")
    rank_fit = ols([p["stamp"] for p in by_stamp], [p["rank"] for p in by_stamp])
    best = min(acc, key=lambda p: (p["rank"], p["stamp"], p["send"]))
    if best is not hi_point and abs(best["stamp"] - hi) > 1e-9:
        # The best observed rank need not be the earliest stamp. Record whichever it is.
        pass
    return {
        "lo_point": lo_point,
        "hi_point": hi_point,
        "lo": lo,
        "hi": hi,
        "margin_80": OWNER_STAMP_MS - lo,
        "gap_send": gap_send,
        "aims": aims,
        "by_stamp": by_stamp,
        "first": first,
        "second": second,
        "local_slope": local_slope,
        "local_at_80": local_at_80,
        "rank_fit": rank_fit,
        "best": best,
        "stamp_min": by_stamp[0]["stamp"],
        "stamp_max": by_stamp[-1]["stamp"],
        "n_rej": len(rej),
        "n_acc": len(acc),
    }


def _cell(value, nd: int = 3) -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        return value
    return f"{value:.{nd}f}"


def _md(headers: list[str], rows: list[list[str]]) -> str:
    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join("---" for _ in headers) + " |"
    body = ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join([head, sep, *body])


def render(prep: dict, ctx: dict) -> str:
    lo_p = ctx["lo_point"]
    hi_p = ctx["hi_point"]
    best = ctx["best"]
    c_http = prep["c_http"]
    rank_fit = ctx["rank_fit"]
    lines: list[str] = []
    add = lines.append

    add(f"# {DAY} {SYMBOL}")
    add("")
    add("## Answer")
    add("")
    add(
        f"The book was still closed at the latest 11000 response, **+{fms(ctx['lo'])} ms** "
        f"(slot {lo_p['slot']} shot {lo_p['shot']}, send {fms(lo_p['send'])}, rt {fms(lo_p['rt'], 0)}). "
        f"The earliest logged accept is stamp **+{fms(ctx['hi'])}** at send **{fms(hi_p['send'])}** "
        f"(slot {hi_p['slot']} shot {hi_p['shot']}, rank {frank(hi_p['rank'])})."
    )
    add("")
    add(
        f"**Gate bracket ({fms(ctx['lo'])}, {fms(ctx['hi'])}].** "
        f"+80.0 is {fms(ctx['margin_80'])} ms above the low end, so it is just inside. "
        f"The open gap between those two sends is **{fms(ctx['gap_send'])} ms** "
        f"({fms(lo_p['send'])} to {fms(hi_p['send'])}). Nobody fired there, so a single send time "
        f"inside the gap is only weakly identified."
    )
    add("")
    add(
        f"**Range the shots support.** Every observed send at or before {fms(lo_p['send'])} "
        f"was a 11000, and its broker response (`sent + rt`) was +{fms(ctx['lo'])} or earlier. "
        f"The next observed accept is send {fms(hi_p['send'])}, stamp +{fms(ctx['hi'])}. "
        f"The ideal send is somewhere in **({fms(lo_p['send'])}, {fms(hi_p['send'])})**."
    )
    add("")
    add(
        "The numbers below are a straight line between that last reject and the first accept. "
        f"That is an assumption: the segment crosses the empty {fms(ctx['gap_send'])} ms. "
        "Left stamp = response − c_tail, with c_tail in {0, 9} only. "
        f"The accept HTTP lag c = {fms(c_http['c'])} ms is not used on a reject."
    )
    add("")
    add(
        _md(
            ["c_tail", "aim", "target stamp", "left stamp", "send ms", "broker clock", "in the open gap"],
            [
                [
                    fms(a["c_tail"], 0),
                    a["name"],
                    fms(a["target"]),
                    fms(a["stamp_l"]),
                    fms(a["send"]),
                    a["clock"],
                    "yes" if a["inside_open_gap"] else "on the rejected send",
                ]
                for a in ctx["aims"]
            ],
        )
    )
    add("")
    add(
        f"**The rank at those sends is unknown.** No accept was stamped before +{fms(ctx['stamp_min'])}. "
        f"The first two accepts are at +{fms(ctx['first']['stamp'])} (rank {frank(ctx['first']['rank'])}) and "
        f"+{fms(ctx['second']['stamp'])} (rank {frank(ctx['second']['rank'])}), "
        f"{fms(ctx['first']['stamp'] - OWNER_STAMP_MS)} ms and "
        f"{fms(ctx['second']['stamp'] - OWNER_STAMP_MS)} ms after +80. "
        f"The slope through those two, pushed back to +80, is {frank(ctx['local_at_80'])}. "
        f"A negative number is not a queue place. "
        f"Best observed rank: **{frank(best['rank'])}** at send {fms(best['send'])} "
        f"(broker {broker_clock(best['send'])}), stamp {fms(best['stamp'])}, "
        f"slot {best['slot']} shot {best['shot']}."
    )
    add("")
    add("## 1. What was subtracted")
    add("")
    add(
        f"On the {c_http['n']} accepts, `c = rt_ms − wait_ms` averages **{fms(c_http['c'])} ms** "
        f"(residual sd {fms(c_http['sd'])} ms, dof {c_http['dof']}, "
        f"median {fms(c_http['median'])}, range {fms(c_http['min'])} to {fms(c_http['max'])}, "
        f"max |residual| {fms(c_http['max_abs'])} ms). "
        f"`create_gate_ms − (sent_gate_ms + wait_ms)` on those shots has max absolute error "
        f"{prep['ident_max']:.3e} ms (n={prep['ident_n']}). "
        "This c is the lag from OMS create until the HTTP response. "
        "It is not a tail on a 11000 round trip, and it is not subtracted below."
    )
    add("")
    add(
        f"On class 11000, `rt_ms` is the pipeline wait and the broker-clock response is "
        f"`sent_gate_ms + rt_ms`. n={ctx['n_rej']}. "
        f"The latest response is +{fms(ctx['lo'])} ms. The book was still closed then. "
        f"The earliest create stamp is +{fms(ctx['hi'])} ms (n={ctx['n_acc']} accepts). "
        f"The gate is the open-closed bracket ({fms(ctx['lo'])}, {fms(ctx['hi'])}]."
    )
    add("")
    add("## 2. The line across the empty gap")
    add("")
    add(
        f"Left point: send {fms(lo_p['send'])}, stamp = {fms(ctx['lo'])} − c_tail. "
        f"Right point: send {fms(hi_p['send'])}, stamp {fms(ctx['hi'])} (the logged create). "
        f"Send span {fms(ctx['gap_send'])} ms, with no shot in ({fms(lo_p['send'])}, {fms(hi_p['send'])}). "
        "Two points determine the line, so the residual is 0. "
        "The slope is an assumption about the gap, not a residual from shots inside it."
    )
    add("")
    add("`s(T) = send_left + (T − stamp_left) * (send_right − send_left) / (stamp_right − stamp_left)`.")
    add("")
    for c_tail in C_TAILS:
        rows = [a for a in ctx["aims"] if a["c_tail"] == c_tail]
        slope = rows[0]["slope"]
        stamp_l = rows[0]["stamp_l"]
        add(
            f"c_tail = {fms(c_tail, 0)}: left stamp {fms(stamp_l)}, "
            f"slope {slope:.6f} ms of stamp per ms of send."
        )
        add("")
    add(
        f"c_tail = 0 puts the gate low end on the rejected send {fms(lo_p['send'])} "
        f"({broker_clock(lo_p['send'])}). The book was still closed at that response, "
        f"so the low-end send is not a fill. c_tail = 9 moves the same closed instant "
        f"a few milliseconds into the gap. +80 is {fms(ctx['margin_80'])} ms later than the low end, "
        f"so both +80 sends sit near the left edge of the {fms(ctx['gap_send'])} ms hole. "
        f"The shots themselves only place the ideal send in ({fms(lo_p['send'])}, {fms(hi_p['send'])})."
    )
    add("")
    add("## 3. Rank")
    add("")
    add(
        f"Observed accepts span stamps [{fms(ctx['stamp_min'])}, {fms(ctx['stamp_max'])}]. "
        f"On that window, rank = {rank_fit['a']:.6f} + {rank_fit['b']:.6f} * create "
        f"(n={rank_fit['n']}, residual sd {rank_fit['sd']:.3f}, dof {rank_fit['dof']}, "
        f"max |residual| {rank_fit['max_abs']:.3f}, R²={rank_fit['r2']:.3f}). "
        f"That line is not evaluated below +{fms(ctx['stamp_min'])}."
    )
    add("")
    add(
        f"First accept: slot {ctx['first']['slot']} shot {ctx['first']['shot']}, "
        f"send {fms(ctx['first']['send'])}, stamp {fms(ctx['first']['stamp'])}, "
        f"rank {frank(ctx['first']['rank'])}. "
        f"Second: slot {ctx['second']['slot']} shot {ctx['second']['shot']}, "
        f"send {fms(ctx['second']['send'])}, stamp {fms(ctx['second']['stamp'])}, "
        f"rank {frank(ctx['second']['rank'])}. "
        f"Local slope {ctx['local_slope']:.6f} ranks per ms of stamp. "
        f"Extended to stamp +80 it gives {ctx['local_at_80']:.1f}. "
        "That is not a queue place, and it is not a reported rank."
    )
    add("")
    add(
        f"No accept exists before stamp +{fms(ctx['stamp_min'])}, so the rank of a shot stamped at +80 "
        f"was not observed. The best observed rank is {frank(best['rank'])} at send {fms(best['send'])}, "
        f"stamp {fms(best['stamp'])}."
    )
    add("")
    add("## Shots")
    add("")
    add(
        f"All {len(prep['rows'])} production shots on {DAY} are {SYMBOL}. "
        f"The bracket uses the {ctx['n_rej']} class-11000 shots and the {ctx['n_acc']} accepts. "
        "`sent_tod` is local Tehran. `send ms` is broker milliseconds from 08:45:00.000. "
        "On a 11000, `response` and `stamp` are both `sent + rt` (no tail subtracted). "
        "On an accept, `stamp` is `create_gate_ms` and `response` is `sent + rt`, which is later than the create by the HTTP lag. "
        "Sorted by send."
    )
    add("")
    shot_rows = []
    for point in prep["points"]:
        shot_rows.append(
            [
                point["slot"],
                str(point["shot"]),
                point["class"],
                fms(point["send"]),
                point["sent_tod"] or "—",
                fms(point["rt"], 0),
                _cell(point["wait"]),
                fms(point["response"]),
                fms(point["stamp"]),
                point["stamp_how"],
                frank(point["rank"]) if point["rank"] is not None else "—",
            ]
        )
    add(
        _md(
            ["slot", "shot", "class", "send ms", "sent_tod", "rt", "wait", "response", "stamp", "stamp is", "rank"],
            shot_rows,
        )
    )
    add("")
    add(
        f"Excluded from the bracket, n={len(prep['post'])}: class `post-sit`. "
        "No create stamp, and not a 11000, so no response used as a closed-book bound."
    )
    add("")
    post_rows = []
    posts = sorted(prep["post"], key=lambda r: (_num(r, "sent_gate_ms"), slot_key(r.get("slot") or "")))
    for row in posts:
        send = _num(row, "sent_gate_ms")
        rt = _num(row, "rt_ms")
        post_rows.append(
            [
                row["slot"],
                str(row["shot"]),
                fms(send),
                row.get("sent_tod") or "—",
                fms(rt, 0),
                fms(send + rt),
            ]
        )
    add(_md(["slot", "shot", "send ms", "sent_tod", "rt", "response"], post_rows))
    add("")
    add(
        "Recompute: `PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 "
        "python3 tools/oms-radar/radar2/oracle/day_2026_12_12.py`."
    )
    add("")
    return "\n".join(lines)


def main() -> None:
    if broker_clock(0.0) != "08:45:00.000000":
        raise SystemExit("clock origin")
    if broker_clock(-296.668) != "08:44:59.703332":
        raise SystemExit("clock sample")
    prep = prepare(load_rows())
    # Guard: the accept HTTP lag must never be one of the reject tails.
    if any(abs(prep["c_http"]["c"] - c_tail) < 1.0 for c_tail in C_TAILS):
        raise SystemExit("c_tail collided with the accept HTTP lag")
    if prep["c_http"]["c"] < 100.0:
        raise SystemExit("accept HTTP lag looks like a tail; refusing to continue")
    ctx = analyze(prep)
    text = render(prep, ctx)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT}")
    print(f"bracket=({ctx['lo']:.4f}, {ctx['hi']:.4f}] margin80={ctx['margin_80']:.4f} gap={ctx['gap_send']:.4f}")
    print(f"c_http={prep['c_http']['c']:.4f} sd={prep['c_http']['sd']:.4f} (not used on rejects)")
    for aim in ctx["aims"]:
        print(
            f"c_tail={aim['c_tail']:.0f} {aim['name']}: send={aim['send']:.4f} "
            f"clock={aim['clock']} left={aim['stamp_l']:.4f}"
        )
    print(
        f"local rank at +80 (discarded)={ctx['local_at_80']:.1f} "
        f"best={ctx['best']['rank']} send={ctx['best']['send']:.4f}"
    )


if __name__ == "__main__":
    main()
