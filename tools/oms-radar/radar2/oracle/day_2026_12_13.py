#!/usr/bin/env python3
"""Send-time oracle for 2026-12-13, symbol ختوسعه.

The reject round trip is the pipeline wait. It is not an accept's
OMS-create-to-HTTP lag. A single ideal send is not identified.

    nice -n 19 taskset -c 0,1 python3 tools/oms-radar/radar2/oracle/day_2026_12_13.py
"""

from __future__ import annotations

import statistics
import sys
from pathlib import Path

REPO = Path("/root/sarkhati-final-chanse")
sys.path.insert(0, str(REPO / "tools" / "mcp-logs"))

import readers  # noqa: E402

SYMBOL = "ختوسعه"
DAY = "2026-12-13"
OUT = REPO / "tools" / "oms-radar" / "out" / "radar2" / "paper" / "oracle" / "2026-12-13.md"
PLUS80 = 80.0
# Tail on a 11000 response only. Never the ~200 ms accept HTTP lag.
C_TAILS = (0.0, 9.0)


def fnum(x, nd=3):
    return f"{x:.{nd}f}"


def broker_clock(gate_ms: float) -> str:
    """Broker time of day for milliseconds after 08:45:00.000."""
    ms_midnight = (8 * 3600 + 45 * 60) * 1000.0 + gate_ms
    if ms_midnight < 0:
        raise ValueError("broker time before midnight")
    # Nearest microsecond. ms_midnight is well above zero.
    us_midnight = int(ms_midnight * 1000.0 + 0.5)
    us = us_midnight % 1_000_000
    secs = us_midnight // 1_000_000
    hour, rem = divmod(secs, 3600)
    minute, second = divmod(rem, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}.{us:06d}"


def send_on_line(s_left, stamp_left, s_right, stamp_right, target):
    """Invert the straight line through the two points. Two points, no residual."""
    span_s = s_right - s_left
    span_t = stamp_right - stamp_left
    if span_s == 0 or span_t == 0:
        raise ValueError("line endpoints are not distinct")
    return s_left + (target - stamp_left) * span_s / span_t


def load():
    shots = readers.shot_params(since=DAY, until=DAY)
    rows = [r for r in shots if r.get("symbol") == SYMBOL]
    if not rows:
        raise SystemExit(f"no shots for {SYMBOL} on {DAY}")
    return shots, rows


def analyze():
    all_shots, rows = load()
    classes = {}
    for r in rows:
        classes[r["class"]] = classes.get(r["class"], 0) + 1

    oks = []
    for r in rows:
        if r["class"] != "ok":
            continue
        if r.get("sent_gate_ms") is None or r.get("create_gate_ms") is None:
            raise SystemExit("accepted shot missing send or stamp")
        if r.get("wait_ms") is None or r.get("rt_ms") is None or r.get("rank") is None:
            raise SystemExit("accepted shot missing wait, rt, or rank")
        if int(r["rank"]) <= 0:
            raise SystemExit("accepted shot has no captured rank")
        send = float(r["sent_gate_ms"])
        wait = float(r["wait_ms"])
        stamp = float(r["create_gate_ms"])
        rt = float(r["rt_ms"])
        oks.append({
            "slot": r["slot"],
            "shot": int(r["shot"]),
            "cls": "ok",
            "send": send,
            "rt": rt,
            "wait": wait,
            "stamp": stamp,
            "response": send + rt,
            "rank": int(r["rank"]),
            "ident_err": stamp - (send + wait),
            "http_lag": rt - wait,
        })

    rejs = []
    for r in rows:
        if r["class"] != "11000" or r.get("shot") != 0:
            continue
        if r.get("sent_gate_ms") is None or r.get("rt_ms") is None:
            raise SystemExit("11000 shot missing send or rt")
        send = float(r["sent_gate_ms"])
        rt = float(r["rt_ms"])
        rejs.append({
            "slot": r["slot"],
            "shot": int(r["shot"]),
            "cls": "11000",
            "send": send,
            "rt": rt,
            "wait": None,
            "stamp": None,
            "response": send + rt,
            "rank": None,
        })
    if not rejs or not oks:
        raise SystemExit("need both 11000 shot-0 rows and accepts")

    # Latest broker-clock response among rejects. That arrival is still a 11000,
    # so the book was still closed then. rt_ms is the pipeline wait (readers.py).
    closed = max(rejs, key=lambda r: (r["response"], r["send"], r["slot"]))
    # Earliest logged accept stamp, with that shot's own send. Not a fitted send.
    first = min(oks, key=lambda r: (r["stamp"], r["send"], r["slot"]))
    by_stamp = sorted(oks, key=lambda r: (r["stamp"], r["send"], r["slot"]))
    second = by_stamp[1]
    best = min(oks, key=lambda r: (r["rank"], r["stamp"], r["send"], r["slot"]))

    gate_lo = closed["response"]
    gate_hi = first["stamp"]
    if not (gate_lo < PLUS80 <= gate_hi):
        raise SystemExit("expected +80 inside the gate bracket")

    # Accepts whose send sits strictly between the last reject and the first stamp.
    between = [
        r for r in oks
        if closed["send"] < r["send"] < first["send"]
    ]
    between.sort(key=lambda r: (r["send"], r["slot"]))
    # Hole with nobody: after the last reject, before the earliest accept send.
    earliest_accept_send = min(oks, key=lambda r: (r["send"], r["slot"]))
    hole_lo = closed["send"]
    hole_hi = earliest_accept_send["send"]

    http_lags = [r["http_lag"] for r in oks]
    ident_max = max(abs(r["ident_err"]) for r in oks)

    lines = []
    for c_tail in C_TAILS:
        stamp_left = closed["response"] - c_tail
        slope = (first["stamp"] - stamp_left) / (first["send"] - closed["send"])
        s80 = send_on_line(closed["send"], stamp_left, first["send"], first["stamp"], PLUS80)
        slo = send_on_line(closed["send"], stamp_left, first["send"], first["stamp"], gate_lo)
        # Where the same line puts the accepts that actually fired inside the span.
        checks = []
        for r in between:
            pred = stamp_left + slope * (r["send"] - closed["send"])
            checks.append({
                "slot": r["slot"],
                "shot": r["shot"],
                "send": r["send"],
                "stamp": r["stamp"],
                "line_stamp": pred,
                "miss": r["stamp"] - pred,
            })
        lines.append({
            "c_tail": c_tail,
            "stamp_left": stamp_left,
            "slope": slope,
            "s80": s80,
            "s_lo": slo,
            "checks": checks,
        })

    # Two-point rank slope on the first two accept stamps. Shown only to refuse it.
    dstamp = second["stamp"] - first["stamp"]
    drank = second["rank"] - first["rank"]
    rank_slope = drank / dstamp
    absurd = first["rank"] + rank_slope * (PLUS80 - first["stamp"])

    return {
        "n_day": len(all_shots),
        "n_symbol": len(rows),
        "classes": classes,
        "oks": sorted(oks, key=lambda r: (r["send"], r["slot"], r["shot"])),
        "rejs": sorted(rejs, key=lambda r: (r["send"], r["slot"])),
        "closed": closed,
        "first": first,
        "second": second,
        "best": best,
        "gate_lo": gate_lo,
        "gate_hi": gate_hi,
        "between": between,
        "hole_lo": hole_lo,
        "hole_hi": hole_hi,
        "earliest_accept_send": earliest_accept_send,
        "http_mean": statistics.mean(http_lags),
        "http_sd": statistics.stdev(http_lags),
        "http_min": min(http_lags),
        "http_max": max(http_lags),
        "ident_max": ident_max,
        "n_ok": len(oks),
        "n_rej": len(rejs),
        "lines": lines,
        "dstamp": dstamp,
        "drank": drank,
        "rank_slope": rank_slope,
        "absurd_rank": absurd,
        "max_response": max(r["response"] for r in rejs),
        "max_rej_send": max(r["send"] for r in rejs),
    }


def render(ctx) -> str:
    closed = ctx["closed"]
    first = ctx["first"]
    second = ctx["second"]
    best = ctx["best"]
    span = first["send"] - closed["send"]
    L = []
    a = L.append

    a(f"# {DAY} {SYMBOL} — the send is not identified")
    a("")
    a("A single send time is not identified. The last shot the book refused and the first stamp the book accepted are {:.3f} ms of send apart, and almost all of that span was never fired. The ideal send is somewhere in between. This morning does not pin it tighter than that.".format(span))
    a("")
    a("## What the shots actually bound")
    a("")
    a(f"On a class 11000, `rt_ms` is the pipeline wait observed at that send (`readers.py`: response_ms − sent_ms). The broker-clock response is `sent_gate_ms + rt_ms`. The latest such response is **{fnum(ctx['gate_lo'])} ms**, slot {closed['slot']} shot {closed['shot']}, send **{fnum(closed['send'])}**, rt **{closed['rt']:.0f}**. That answer was a 11000, so the book was still closed at +{fnum(ctx['gate_lo'])}.")
    a("")
    a(f"The earliest logged accept stamp is **{fnum(ctx['gate_hi'])} ms**, slot {first['slot']} shot {first['shot']}, and that shot's own send is **{fnum(first['send'])}** (rank {first['rank']}). This is the logged send, not a smoothed one.")
    a("")
    a(f"**Gate bracket ({fnum(ctx['gate_lo'])}, {fnum(ctx['gate_hi'])}] ms.** +80 sits {fnum(PLUS80 - ctx['gate_lo'])} ms above the low end and {fnum(ctx['gate_hi'] - PLUS80)} ms below the high end, so +80 is inside, just above the last closed response.")
    a("")
    a(f"Every shot-0 send is at or before {fnum(closed['send'])}. Each of them was rejected, and each response is at or before +{fnum(ctx['gate_lo'])} (the maximum is that same shot). The next stamp we actually logged is +{fnum(ctx['gate_hi'])} from the send at {fnum(first['send'])}.")
    a("")
    a(f"**Send range the data support:** the ideal send is in **({fnum(closed['send'])}, {fnum(first['send'])})**, i.e. after {broker_clock(closed['send'])} and before {broker_clock(first['send'])}. Width {fnum(span)} ms. Anything at or before {fnum(closed['send'])} was refused. Nothing in the log was stamped at +80, so no send in this file is the send that would have landed there.")
    a("")
    if ctx["between"]:
        a("That interval is not bare of every order. These accepts were sent strictly between the last reject and the earliest stamp, and their stamps are far above +80:")
        a("")
        a("| Slot | Shot | Send | Stamp | Rank |")
        a("|---|---:|---:|---:|---:|")
        for r in ctx["between"]:
            a(f"| {r['slot']} | {r['shot']} | {fnum(r['send'])} | {fnum(r['stamp'], 4)} | {r['rank']} |")
        a("")
        a(f"The stretch with nobody in it is ({fnum(ctx['hole_lo'])}, {fnum(ctx['hole_hi'])}), {fnum(ctx['hole_hi'] - ctx['hole_lo'])} ms, from the last reject to the earliest accept send ({ctx['earliest_accept_send']['slot']} shot {ctx['earliest_accept_send']['shot']}, stamp {fnum(ctx['earliest_accept_send']['stamp'])}, rank {ctx['earliest_accept_send']['rank']}). Those orders do not identify a send for stamp +80 either. They were accepted later.")
        a("")
    a("## A straight line, stated as an assumption")
    a("")
    a(f"Left point: the latest 11000, send {fnum(closed['send'])}, stamp = response − c_tail. c_tail is 0 or 9 only. The accept HTTP lag, mean(rt − wait) = {ctx['http_mean']:.1f} ms on the {ctx['n_ok']} accepts, is the time from OMS create until the response. It is not a tail on a reject round trip, and it is not subtracted here.")
    a("")
    a(f"Right point: the first accept, send {fnum(first['send'])}, stamp {fnum(first['stamp'], 4)}.")
    a("")
    a(f"The line between those two points crosses {fnum(span)} ms of send. The slope is whatever connects the two endpoints. It is an assumption, not a measurement: two points determine a line, and the span between them was not sampled finely enough to see the slope. Residual sd is not reported, because a residual on an empty span is not a number we have.")
    a("")
    a("| c_tail | Left stamp | Slope (stamp per ms of send) | Send for stamp +80 | Clock | Send for gate low end +{lo} | Clock |".format(lo=fnum(ctx["gate_lo"])))
    a("|---:|---:|---:|---:|---|---:|---|")
    for line in ctx["lines"]:
        a(
            f"| {line['c_tail']:.0f} | {fnum(line['stamp_left'])} | {line['slope']:.4f} | "
            f"{fnum(line['s80'])} | {broker_clock(line['s80'])} | "
            f"{fnum(line['s_lo'])} | {broker_clock(line['s_lo'])} |"
        )
    a("")
    a(f"Under c_tail = 0 the left stamp is the gate low end itself, so the send the line assigns to +{fnum(ctx['gate_lo'])} is the rejected shot, {fnum(closed['send'])} ({broker_clock(closed['send'])}). That shot was refused. +80 is only {fnum(PLUS80 - ctx['gate_lo'])} ms of stamp later, and the assumed slope is about 1.5, so the line puts +80 a few milliseconds after that same rejected send. Under c_tail = 9 the left stamp is {fnum(ctx['lines'][1]['stamp_left'])}, and both target sends move a few milliseconds later. Neither figure is a measured optimum. Both sit inside the unidentified interval.")
    a("")
    if ctx["lines"][0]["checks"]:
        a("The same c_tail = 0 line, evaluated at the accepts that were actually sent inside the interval, does not pass through their stamps. That is the assumption failing where we do have shots:")
        a("")
        a("| Slot | Shot | Send | Actual stamp | Line stamp | Actual − line |")
        a("|---|---:|---:|---:|---:|---:|")
        for chk in ctx["lines"][0]["checks"]:
            a(
                f"| {chk['slot']} | {chk['shot']} | {fnum(chk['send'])} | {fnum(chk['stamp'], 4)} | "
                f"{fnum(chk['line_stamp'], 3)} | {fnum(chk['miss'], 3)} |"
            )
        a("")
    a("## Rank at +80 was not observed")
    a("")
    a(f"No accept exists before stamp +{fnum(ctx['gate_hi'])}. A shot stamped at +80 was not in this morning's book, so its rank is unknown. It is not estimated below.")
    a("")
    a(f"The first two accepts by stamp are {first['slot']} shot {first['shot']} (stamp {fnum(first['stamp'], 4)}, rank {first['rank']}) and {second['slot']} shot {second['shot']} (stamp {fnum(second['stamp'], 4)}, rank {second['rank']}). They are {fnum(ctx['dstamp'])} ms apart in stamp and {abs(ctx['drank'])} ranks apart. The two-point slope is {ctx['rank_slope']:.0f} ranks per millisecond. Carrying that slope back from stamp {fnum(first['stamp'])} to stamp +80 moves the rank by {ctx['rank_slope'] * (PLUS80 - first['stamp']):.0f} and lands on **{ctx['absurd_rank']:.0f}**. A negative queue place is not a rank. The slope is unusable, and it is not used.")
    a("")
    a(f"Best observed rank: **{best['rank']}**, slot {best['slot']} shot {best['shot']}, send **{fnum(best['send'])}** ({broker_clock(best['send'])}), stamp **{fnum(best['stamp'], 4)}**. That is a measured shot. It is not a claim about where +80 would have queued.")
    a("")
    a("## What was not subtracted")
    a("")
    a(f"On the {ctx['n_ok']} accepts, `create_gate_ms` matches `sent_gate_ms + wait_ms` to {ctx['ident_max']:.3e} ms. `rt_ms − wait_ms` averages {ctx['http_mean']:.3f} ms (sd {ctx['http_sd']:.3f}, min {ctx['http_min']:.3f}, max {ctx['http_max']:.3f}). That average is how long the HTTP response took to come back after the OMS create. Subtracting it from a 11000 round trip invents a stamp before 08:45. The gate low end is the response +{fnum(ctx['gate_lo'])}, not that fiction.")
    a("")
    a("## Shots")
    a("")
    a(f"Day {DAY}: {ctx['n_day']} production shots, all {SYMBOL}. Classes: "
      + ", ".join(f"{name} {count}" for name, count in sorted(ctx["classes"].items()))
      + f". The table is the {ctx['n_rej']} shot-0 rejects and the {ctx['n_ok']} accepts. "
      "Response is `sent_gate_ms + rt_ms` on the broker clock. Stamp is `create_gate_ms` and is logged only on accepts. Wait is logged only on accepts.")
    a("")
    a("| Slot | Shot | Class | Send | rt | Wait | Response | Stamp | Rank |")
    a("|---|---:|---|---:|---:|---:|---:|---:|---:|")
    for r in ctx["rejs"] + ctx["oks"]:
        wait = "" if r["wait"] is None else f"{r['wait']:.4f}"
        stamp = "" if r["stamp"] is None else f"{r['stamp']:.4f}"
        rank = "" if r["rank"] is None else str(r["rank"])
        a(
            f"| {r['slot']} | {r['shot']} | {r['cls']} | {r['send']:.3f} | {r['rt']:.0f} | "
            f"{wait} | {r['response']:.4f} | {stamp} | {rank} |"
        )
    a("")
    a("---")
    a("")
    a("Recomputed by `tools/oms-radar/radar2/oracle/day_2026_12_13.py` from `readers.shot_params(since='2026-12-13', until='2026-12-13')`, symbol ختوسعه only. Reject responses use `sent_gate_ms + rt_ms`. c_tail is 0 or 9.")
    a("")
    return "\n".join(L)


def main():
    if broker_clock(0) != "08:45:00.000000":
        raise SystemExit("clock origin is wrong")
    if broker_clock(80) != "08:45:00.080000":
        raise SystemExit("clock +80 is wrong")
    ctx = analyze()
    closed = ctx["closed"]
    first = ctx["first"]
    if abs(ctx["gate_lo"] - 72.904) > 0.001:
        raise SystemExit(f"gate low end {ctx['gate_lo']} is not 72.904")
    if abs(closed["send"] + 572.096) > 0.001 or abs(closed["rt"] - 645) > 0.001:
        raise SystemExit("latest closed response is not send -572.096 rt 645")
    if abs(first["stamp"] - 522.5982) > 0.001 or abs(first["send"] + 271.508) > 0.001:
        raise SystemExit("earliest accept is not stamp 522.598 at send -271.508")
    if ctx["max_rej_send"] != closed["send"]:
        raise SystemExit("latest response is not the latest reject send")
    if ctx["absurd_rank"] >= 0:
        raise SystemExit("expected the two-point rank extrapolation to be negative")
    text = render(ctx)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT}")
    print(f"bracket ({ctx['gate_lo']:.4f}, {ctx['gate_hi']:.4f}] +80 inside {ctx['gate_lo'] < 80 <= ctx['gate_hi']}")
    print(f"send range ({closed['send']:.4f}, {first['send']:.4f}) width {first['send'] - closed['send']:.4f}")
    for line in ctx["lines"]:
        print(
            f"c_tail {line['c_tail']:.0f} left {line['stamp_left']:.4f} "
            f"s80 {line['s80']:.4f} {broker_clock(line['s80'])} "
            f"s_lo {line['s_lo']:.4f} {broker_clock(line['s_lo'])}"
        )
    print(
        f"best rank {ctx['best']['rank']} send {ctx['best']['send']:.4f} "
        f"stamp {ctx['best']['stamp']:.4f} absurd_rank_at_80 {ctx['absurd_rank']:.1f}"
    )


if __name__ == "__main__":
    main()
