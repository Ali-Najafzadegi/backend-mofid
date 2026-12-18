#!/usr/bin/env python3
"""OMS wave slope and position for ختوسعه on Saturday 2026-12-12.

Standard library, plus the local read-only shot reader. No broker, no network,
no secrets, no fire-plan.conf.

Broker event time: class 11000 is sent_gate_ms + rt_ms (the response; the book
was still closed). Class ok is create_gate_ms. Nothing is subtracted from a reject.

    PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 \\
        python3 tools/oms-radar/radar2/oracle/shift/sat.py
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

DAY = "2026-12-12"
SYMBOL = "ختوسعه"
TARGET_MS = 80.0
TAIL_MS = 9.0
ACCEPT_WINDOW_MS = 150.0
RANK_MIN_STAMP_GAP_MS = 20.0
OUT = (
    REPO
    / "tools"
    / "oms-radar"
    / "out"
    / "radar2"
    / "paper"
    / "oracle"
    / "shift"
    / "2026-12-12.md"
)

# Stated ballpark. Used only to flag a recomputation that landed more than 1 ms away.
_BALLPARK = {
    "gate_low": 75.3,
    "last_reject_send": -296.7,
    "first_ok_send": -209.5,
    "first_ok_stamp": 252.0,
    "cross80_tail0": -294.4,
    "unsampled_gap_ms": 87.0,
}


def _num(row: dict, key: str) -> float | None:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _ms(value: float) -> str:
    return f"{value:.4f}"


def _slope(value: float) -> str:
    return f"{value:.6f}"


def _rank(value: float) -> str:
    if abs(value - round(value)) < 5e-4:
        return str(int(round(value)))
    return f"{value:.4f}"


def ols(xs: list[float], ys: list[float]) -> dict:
    """OLS of y on x. Residual sd is sqrt(SSE / (n - 2)) when n >= 3."""
    n = len(xs)
    if n < 2 or len(ys) != n:
        raise ValueError(f"OLS needs at least 2 aligned points, got {n}")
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
    sse = sum(e * e for e in resid)
    dof = n - 2
    sd = math.sqrt(sse / dof) if dof > 0 else None
    if syy > 0.0:
        r2 = 1.0 - sse / syy
    else:
        r2 = 1.0
    return {
        "a": a,
        "b": b,
        "n": n,
        "dof": dof,
        "sd": sd,
        "r2": r2,
        "sse": sse,
        "x_min": min(xs),
        "x_max": max(xs),
        "y_min": min(ys),
        "y_max": max(ys),
    }


def load_rows() -> list[dict]:
    shots = readers.shot_params(since=DAY, until=DAY)
    rows = [r for r in shots if r.get("symbol") == SYMBOL]
    if not rows:
        raise SystemExit(f"no shots for {SYMBOL} on {DAY}")
    return rows


def _require(row: dict, key: str, kind: str) -> float:
    number = _num(row, key)
    if number is None:
        raise SystemExit(f"class {kind} shot missing {key}")
    return number


def analyze(rows: list[dict]) -> dict:
    rejects = []
    oks = []
    for row in rows:
        kind = row.get("class")
        if kind == "11000":
            send = _require(row, "sent_gate_ms", kind)
            rt = _require(row, "rt_ms", kind)
            rejects.append({"send": send, "rt": rt, "response": send + rt})
        elif kind == "ok":
            send = _require(row, "sent_gate_ms", kind)
            stamp = _require(row, "create_gate_ms", kind)
            rank = _require(row, "rank", kind)
            oks.append({"send": send, "stamp": stamp, "rank": rank})

    if not rejects or len(oks) < 2:
        raise SystemExit(f"need rejects and at least two oks, got {len(rejects)} and {len(oks)}")

    # 1. Last closed-book response. Tie-break: later send.
    ordered_rej = sorted(rejects, key=lambda p: (p["response"], p["send"]))
    last = ordered_rej[-1]
    runner = ordered_rej[-2]
    gate_low = last["response"]

    # 2. Earliest ok stamp. Tie-break: earlier send.
    ordered_ok = sorted(oks, key=lambda p: (p["stamp"], p["send"]))
    first = ordered_ok[0]
    second = ordered_ok[1]

    gap = first["send"] - last["send"]
    if gap == 0.0:
        raise SystemExit("first ok send equals last reject send")

    inside = []
    for row in rows:
        send = _num(row, "sent_gate_ms")
        if send is None:
            continue
        if last["send"] < send < first["send"] or first["send"] < send < last["send"]:
            inside.append((row.get("class"), send))

    # 3–4. Lines across the send gap. Left stamp is the response, or response − 9.
    gap_slope_tail0 = (first["stamp"] - gate_low) / gap
    left9 = gate_low - TAIL_MS
    gap_slope_tail9 = (first["stamp"] - left9) / gap

    # 5. Send whose assumed line stamps at +80.
    cross80_tail0 = last["send"] + (TARGET_MS - gate_low) / gap_slope_tail0
    cross80_tail9 = last["send"] + (TARGET_MS - left9) / gap_slope_tail9

    def _stamp(send: float, left_stamp: float, slope: float) -> float:
        return left_stamp + slope * (send - last["send"])

    for label, send, left_stamp, slope in (
        ("tail0", cross80_tail0, gate_low, gap_slope_tail0),
        ("tail9", cross80_tail9, left9, gap_slope_tail9),
    ):
        got = _stamp(send, left_stamp, slope)
        if abs(got - TARGET_MS) > 1e-6:
            raise SystemExit(f"{label} cross80 stamps at {got}, not {TARGET_MS}")
        at_right = _stamp(first["send"], left_stamp, slope)
        if abs(at_right - first["stamp"]) > 1e-6:
            raise SystemExit(f"{label} line misses the first ok stamp ({at_right})")

    # 6. Measured reject line: response versus send, every 11000.
    reject_fit = ols(
        [p["send"] for p in rejects],
        [p["response"] for p in rejects],
    )

    # 7. Measured accept line: stamp versus send, within 150 ms after first ok send.
    early = [
        p
        for p in oks
        if -1e-9 <= (p["send"] - first["send"]) <= ACCEPT_WINDOW_MS + 1e-9
    ]
    early.sort(key=lambda p: (p["send"], p["stamp"]))
    accept_fit = ols(
        [p["send"] for p in early],
        [p["stamp"] for p in early],
    )

    # 8. Rank change per ms of stamp on the two earliest ok stamps.
    stamp_gap = second["stamp"] - first["stamp"]
    rank_usable = stamp_gap + 1e-9 >= RANK_MIN_STAMP_GAP_MS
    rank_slope = None
    if stamp_gap != 0.0:
        rank_slope = (second["rank"] - first["rank"]) / stamp_gap

    # 9. Smallest captured rank.
    captured = [p for p in oks if p["rank"] > 0.0]
    if not captured:
        raise SystemExit("no ok shot with rank > 0")
    best_rank = min(p["rank"] for p in captured)
    best_tied = [p for p in captured if p["rank"] == best_rank]
    best = min(best_tied, key=lambda p: (p["stamp"], p["send"]))

    counts = Counter(row.get("class") for row in rows)
    return {
        "n_rows": len(rows),
        "counts": counts,
        "n_reject": len(rejects),
        "n_ok": len(oks),
        "last": last,
        "runner": runner,
        "gate_low": gate_low,
        "first": first,
        "second": second,
        "gap": gap,
        "inside": inside,
        "left9": left9,
        "gap_slope_tail0": gap_slope_tail0,
        "gap_slope_tail9": gap_slope_tail9,
        "cross80_tail0": cross80_tail0,
        "cross80_tail9": cross80_tail9,
        "reject_fit": reject_fit,
        "early": early,
        "accept_fit": accept_fit,
        "stamp_gap": stamp_gap,
        "rank_usable": rank_usable,
        "rank_slope": rank_slope,
        "best": best,
        "best_tied": best_tied,
    }


def _fit_lines(title: str, fit: dict, y_name: str, thin: bool, preamble: str = "") -> list[str]:
    lines = [f"### {title}", ""]
    if preamble:
        lines.extend([preamble, ""])
    lines.extend(
        [
            f"OLS of {y_name} on sent_gate_ms. Slope {_slope(fit['b'])} ms of stamp per ms of send, "
            f"intercept {_ms(fit['a'])} ms.",
            "",
            f"- n = {fit['n']}",
        ]
    )
    if thin:
        lines.append(
            f"- n = {fit['n']} is below 4. The fit is still the OLS on these {fit['n']} shots."
        )
    if fit["sd"] is None:
        lines.append("- residual sd is undefined (n − 2 = 0). SSE = 0 on two points.")
    else:
        lines.append(
            f"- residual sd = {fit['sd']:.4f} ms, with n − 2 = {fit['dof']} "
            f"(sqrt of SSE / (n − 2); SSE = {fit['sse']:.4f})"
        )
    lines.append(f"- R² = {fit['r2']:.6f}")
    lines.append(
        f"- send range [{_ms(fit['x_min'])}, {_ms(fit['x_max'])}] ms, "
        f"stamp range [{_ms(fit['y_min'])}, {_ms(fit['y_max'])}] ms"
    )
    lines.append("")
    return lines


def _ballpark_deltas(result: dict) -> list[tuple[str, float, float, float]]:
    got = {
        "gate_low": result["gate_low"],
        "last_reject_send": result["last"]["send"],
        "first_ok_send": result["first"]["send"],
        "first_ok_stamp": result["first"]["stamp"],
        "cross80_tail0": result["cross80_tail0"],
        "unsampled_gap_ms": result["gap"],
    }
    out = []
    for key, near in _BALLPARK.items():
        out.append((key, got[key], near, got[key] - near))
    return out


def render(result: dict) -> str:
    first = result["first"]
    second = result["second"]
    last = result["last"]
    best = result["best"]
    gap = result["gap"]
    rank_cell = _slope(result["rank_slope"]) if result["rank_usable"] else "not usable"
    headers = [
        "gate_low",
        "cross80_tail0",
        "cross80_tail9",
        "gap_slope_tail0",
        "gap_slope_tail9",
        "reject_slope",
        "accept_slope",
        "rank_slope",
        "best_send",
        "best_stamp",
        "best_rank",
        "unsampled_gap_ms",
    ]
    values = [
        _ms(result["gate_low"]),
        _ms(result["cross80_tail0"]),
        _ms(result["cross80_tail9"]),
        _slope(result["gap_slope_tail0"]),
        _slope(result["gap_slope_tail9"]),
        _slope(result["reject_fit"]["b"]),
        _slope(result["accept_fit"]["b"]),
        rank_cell,
        _ms(best["send"]),
        _ms(best["stamp"]),
        _rank(best["rank"]),
        _ms(gap),
    ]
    counts = ", ".join(f"{k}={v}" for k, v in sorted(result["counts"].items(), key=lambda kv: str(kv[0])))
    inside_n = len(result["inside"])
    lines = [
        f"# {DAY} {SYMBOL} (Saturday, شنبه)",
        "",
        "Broker-clock milliseconds from 08:45:00.000. "
        "Gap slopes and the reject and accept slopes are milliseconds of stamp per millisecond of send. "
        "rank_slope is ranks per millisecond of stamp.",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        "| " + " | ".join(values) + " |",
        "",
        "## Measured versus assumed",
        "",
        f"`gap_slope_tail0` and `gap_slope_tail9` are assumed. "
        f"Each is the straight line from the last class-11000 response to the first ok stamp, "
        f"and the send gap is {_ms(gap)} ms. "
        f"Shots with sent_gate_ms strictly between those two sends: {inside_n}. "
        f"The segment crosses an unsampled gap, so the slope is an assumption, not a fit. "
        f"`cross80_tail0` and `cross80_tail9` are the sends where those assumed lines stamp at +80.",
        "",
        "`reject_slope` is measured: OLS of (sent_gate_ms + rt_ms) on sent_gate_ms over every class 11000. "
        "`accept_slope` is measured: OLS of create_gate_ms on sent_gate_ms for class ok whose send is "
        f"within {ACCEPT_WINDOW_MS:.0f} ms after the first ok send. "
        "`rank_slope` is measured on the two earliest ok stamps"
        + (
            f" (they differ by {_ms(result['stamp_gap'])} ms, so the ratio is usable)."
            if result["rank_usable"]
            else (
                f". The two stamps are {_ms(first['stamp'])} and {_ms(second['stamp'])}; "
                "the gap is under 20 ms, so rank_slope is not usable."
            )
        ),
        "",
        "## Fit details",
        "",
        f"Rows for {SYMBOL} on {DAY}: {result['n_rows']} ({counts}). "
        f"Class 11000 broker event time is sent_gate_ms + rt_ms. "
        f"Class ok broker event time is create_gate_ms.",
        "",
        "### Endpoints",
        "",
        f"- last_reject: send {_ms(last['send'])} ms, rt {_ms(last['rt'])} ms, "
        f"response gate_low = {_ms(result['gate_low'])} ms. "
        f"Next-greatest 11000 response is {_ms(result['runner']['response'])} ms "
        f"at send {_ms(result['runner']['send'])} ms.",
        f"- first_ok: send {_ms(first['send'])} ms, stamp {_ms(first['stamp'])} ms, "
        f"rank {_rank(first['rank'])}.",
        f"- unsampled gap width = first_ok.send − last_reject.send = {_ms(gap)} ms.",
        "",
        "### Gap lines (assumed)",
        "",
        f"gap_slope_tail0 = (first_ok.stamp − gate_low) / (first_ok.send − last_reject.send) "
        f"= ({_ms(first['stamp'])} − {_ms(result['gate_low'])}) / {_ms(gap)} "
        f"= {_slope(result['gap_slope_tail0'])}.",
        "",
        "This slope crosses an unsampled gap, so it is an assumption, not a fit.",
        "",
        f"gap_slope_tail9 = (first_ok.stamp − (gate_low − 9)) / (first_ok.send − last_reject.send) "
        f"= ({_ms(first['stamp'])} − {_ms(result['left9'])}) / {_ms(gap)} "
        f"= {_slope(result['gap_slope_tail9'])}.",
        "",
        "Same unsampled gap. The left stamp is the last 11000 response minus 9 ms. "
        "This slope is an assumption, not a fit.",
        "",
        f"cross80_tail0 = last_reject.send + (80 − gate_low) / gap_slope_tail0 "
        f"= {_ms(last['send'])} + (80 − {_ms(result['gate_low'])}) / {_slope(result['gap_slope_tail0'])} "
        f"= {_ms(result['cross80_tail0'])}.",
        "",
        f"cross80_tail9 = last_reject.send + (80 − (gate_low − 9)) / gap_slope_tail9 "
        f"= {_ms(last['send'])} + (80 − {_ms(result['left9'])}) / {_slope(result['gap_slope_tail9'])} "
        f"= {_ms(result['cross80_tail9'])}.",
        "",
    ]
    lines.extend(
        _fit_lines(
            "reject_slope (measured)",
            result["reject_fit"],
            "(sent_gate_ms + rt_ms)",
            thin=False,
        )
    )
    accept_title = "accept_slope (measured)"
    window_lo = first["send"]
    window_hi = first["send"] + ACCEPT_WINDOW_MS
    early_bits = ", ".join(
        f"({_ms(p['send'])}, {_ms(p['stamp'])})" for p in result["early"]
    )
    lines.extend(
        _fit_lines(
            accept_title,
            result["accept_fit"],
            "create_gate_ms",
            thin=result["accept_fit"]["n"] < 4,
            preamble=(
                f"Window: first_ok.send ≤ sent_gate_ms ≤ first_ok.send + {ACCEPT_WINDOW_MS:.0f} "
                f"= [{_ms(window_lo)}, {_ms(window_hi)}] ms. "
                f"Points (send, stamp): {early_bits}."
            ),
        )
    )
    lines.append("### rank_slope")
    lines.append("")
    lines.append(
        f"Earliest ok stamp {_ms(first['stamp'])} ms, rank {_rank(first['rank'])}, "
        f"send {_ms(first['send'])} ms. "
        f"Second-earliest ok stamp {_ms(second['stamp'])} ms, rank {_rank(second['rank'])}, "
        f"send {_ms(second['send'])} ms. "
        f"Stamp difference {_ms(result['stamp_gap'])} ms."
    )
    lines.append("")
    if result["rank_usable"]:
        lines.append(
            f"rank_slope = ({_rank(second['rank'])} − {_rank(first['rank'])}) / "
            f"({_ms(second['stamp'])} − {_ms(first['stamp'])}) = {_slope(result['rank_slope'])} "
            f"ranks per ms of stamp. Usable: the stamps differ by at least 20 ms. "
            f"The ratio uses two logged accepts."
        )
    else:
        lines.append(
            f"rank_slope is not usable. The two stamps are {_ms(first['stamp'])} and "
            f"{_ms(second['stamp'])}."
        )
    lines.append("")
    lines.append("### best")
    lines.append("")
    tie = ""
    if len(result["best_tied"]) > 1:
        tie = f" {len(result['best_tied'])} ok shots share this rank; the one below has the earliest stamp."
    lines.append(
        f"Smallest rank > 0 among class ok: rank {_rank(best['rank'])}, "
        f"send {_ms(best['send'])} ms, stamp {_ms(best['stamp'])} ms.{tie}"
    )
    lines.append("")

    far = [item for item in _ballpark_deltas(result) if abs(item[3]) > 1.0]
    if far:
        lines.append("## Ballpark")
        lines.append("")
        lines.append(
            "Recomputed values sit more than 1 ms from the stated ballpark. "
            "The figures above are the shot_params arithmetic in the definitions; "
            "they were not copied from the ballpark."
        )
        lines.append("")
        for key, got, near, delta in far:
            lines.append(
                f"- {key}: recomputed {_ms(got)}, ballpark {near:.1f}, difference {_ms(delta)} ms."
            )
        lines.append("")

    lines.append(
        "Recompute: `PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 "
        "python3 tools/oms-radar/radar2/oracle/shift/sat.py`."
    )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    if not (REPO / "tools" / "mcp-logs" / "readers.py").is_file():
        raise SystemExit(f"repo root not found from {HERE}")
    result = analyze(load_rows())
    text = render(result)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(text)
    print("--- ballpark deltas (ms) ---")
    for key, got, near, delta in _ballpark_deltas(result):
        print(f"{key}: got={got:.4f} near={near:.1f} delta={delta:.4f}")


if __name__ == "__main__":
    main()
