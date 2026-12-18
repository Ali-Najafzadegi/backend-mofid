"""Ground truth for one morning's entry send.

The entry point ``s*`` is the broker-clock send (milliseconds relative to
08:45:00.000) whose stamp lands on the pre-open gate. A reject's stamp is
``sent_gate_ms + rt_ms - 9``. An accept's stamp is ``create_gate_ms``.

This module describes a finished morning. It is not a predictor. The tracker
in ``tracker.py`` is the only causal piece and may use a morning only after
that morning is over.

``load_shots(plan_date)`` reads shots strictly before that date and raises
if any shot is dated on or after it. The plan date is the morning being
forecast, which has no shots yet.

Stdlib plus the existing read-only ``backtest`` curve and stamp helpers.
No sockets, no broker, no credentials.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections import defaultdict
from datetime import date as Date
from datetime import timedelta
from pathlib import Path
from typing import Iterable, Optional

_RADAR_DIR = Path(__file__).resolve().parents[1]
if str(_RADAR_DIR) not in sys.path:
    sys.path.insert(0, str(_RADAR_DIR))

import backtest

OUT_DIR = _RADAR_DIR / "out" / "radar2"
TRUTH_PATH = OUT_DIR / "truth.jsonl"

TRAIN_UNTIL = "2026-12-13"
HOLDOUT_DATE = "2026-12-14"
SINCE = "2026-10-01"

# Send bracket at most this wide can be called tight. Wider brackets do not
# pin the crossing, so the point estimate comes from the monotone curve and
# the quality flag stays loose (or unusable when the curve cannot be built).
TIGHT_WIDTH_MS = 40.0
# Half a bracket that is thinner than the ~19 ms stamp scatter is still not
# known to 0. The published error is at least this.
MIN_ERR_MS = 5.0
# A reject/accept stamp gap this small is an observed gate (same cut as
# backtest.classify_gate). Wider stamp gaps on a tight send bracket are
# scatter around one crossing. Wider gaps on a wide send bracket are holes
# in coverage: the gate clock is taken from earlier observed mornings.
OBSERVED_GATE_MS = 30.0
SCATTER_GATE_MS = 80.0
GATE_FALLBACK_MS = 80.0
STEEP_WINDOW_MS = 150.0
STEEP_MIN_DSEND_MS = 10.0
STEEP_MIN_PAIRS = 3
RANK_PER_MS = 22.0

__all__ = (
    "HOLDOUT_DATE",
    "MIN_ERR_MS",
    "TIGHT_WIDTH_MS",
    "TRAIN_UNTIL",
    "TRUTH_PATH",
    "assert_shots_before",
    "build_truth",
    "day_before",
    "load_shots",
)


def _num(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _round(value: Optional[float], nd: int = 2):
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    rounded = round(number, nd)
    if abs(rounded - round(rounded)) <= 10 ** (-(nd + 2)):
        return int(round(rounded))
    return rounded


def robust_slope(points: Iterable[tuple[float, float]], min_dsend: float = STEEP_MIN_DSEND_MS) -> Optional[float]:
    """Theil-Sen slope of stamp on send. None when fewer than three pairs span ``min_dsend``."""
    ordered = sorted((float(send), float(stamp)) for send, stamp in points)
    slopes: list[float] = []
    for i, (send_a, stamp_a) in enumerate(ordered):
        for send_b, stamp_b in ordered[i + 1 :]:
            delta = send_b - send_a
            if delta >= min_dsend:
                slopes.append((stamp_b - stamp_a) / delta)
    if len(slopes) < STEEP_MIN_PAIRS:
        return None
    return float(statistics.median(slopes))


def _bracket_star(
    s_rej: float,
    stamp_rej: float,
    s_ok: float,
    stamp_ok: float,
    t_gate: float,
) -> tuple[float, str]:
    """Send where the bracket segment crosses ``t_gate``.

    A positive slope that straddles the gate is interpolated and clamped to
    the segment. An inversion (scatter put an accept before a later reject)
    has no usable slope, so the estimate is the midpoint of the two sends.
    Both are bracket estimates, not the wide-gap curve.
    """
    if s_ok > s_rej and stamp_ok > stamp_rej:
        span = stamp_ok - stamp_rej
        frac = (float(t_gate) - stamp_rej) / span
        if frac < 0.0:
            frac = 0.0
        elif frac > 1.0:
            frac = 1.0
        return s_rej + frac * (s_ok - s_rej), "bracket"
    return 0.5 * (s_rej + s_ok), "bracket"


def _curve_star(shots: list[dict], t_gate: float, lo: float, hi: float) -> Optional[float]:
    """Monotone stamp curve solved at ``t_gate``, clamped to the send bracket.

    ``half_ms=0`` keeps each shot's own stamp. The 30 ms rolling median in
    ``backtest.build_curve`` smears the gate step across the neighbouring
    flat queue and moves the crossing by tens of milliseconds.
    """
    try:
        curve = backtest.build_curve(shots, half_ms=0.0)
    except ValueError:
        return None
    solved = float(curve.solve(float(t_gate)))
    left, right = (lo, hi) if lo <= hi else (hi, lo)
    if solved < left:
        return left
    if solved > right:
        return right
    return solved


def _choose_gate(
    g_lo: Optional[float],
    g_hi: Optional[float],
    width: Optional[float],
    observed_gates: list[float],
) -> tuple[Optional[float], bool]:
    """Point gate for this morning, and whether it is a new observed gate.

    The boolean is true only for a stamp gap of at most 30 ms. Those
    midpoints are the catalog later wide mornings may use. This morning
    never reads a gate that was appended for itself.
    """
    if g_lo is None or g_hi is None:
        prior = float(statistics.median(observed_gates)) if observed_gates else GATE_FALLBACK_MS
        return prior, False
    gap = float(g_hi) - float(g_lo)
    own_midpoint = 0.5 * (float(g_lo) + float(g_hi))
    if gap <= OBSERVED_GATE_MS:
        return own_midpoint, True
    if width is not None and width <= TIGHT_WIDTH_MS and gap <= SCATTER_GATE_MS:
        return own_midpoint, False
    prior = float(statistics.median(observed_gates)) if observed_gates else GATE_FALLBACK_MS
    if prior < float(g_lo):
        prior = float(g_lo)
    elif prior > float(g_hi):
        prior = float(g_hi)
    return prior, False


def _median(values: list[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.median(values))


def extract_morning(
    date: str,
    symbol: str,
    day_index: int,
    shots: list[dict],
    observed_gates: list[float],
) -> dict:
    """One truth row. Appends to ``observed_gates`` when this morning pins the gate."""
    g_lo, g_hi = backtest.gate_bounds(shots)
    stamped: list[tuple[float, float, dict]] = []
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        stamp = backtest.shot_stamp(shot)
        if send is None or stamp is None:
            continue
        if shot.get("class") not in ("ok", "11000"):
            continue
        stamped.append((send, stamp, shot))

    s_rej_pt: Optional[tuple[float, float]] = None
    s_ok_pt: Optional[tuple[float, float]] = None
    if g_hi is not None:
        rejects = [item for item in stamped if item[2].get("class") == "11000" and item[1] < float(g_hi)]
        accepts = [item for item in stamped if item[2].get("class") == "ok"]
        if rejects:
            send, stamp, _shot = max(rejects, key=lambda item: item[0])
            s_rej_pt = (send, stamp)
        if accepts:
            send, stamp, _shot = min(accepts, key=lambda item: item[0])
            s_ok_pt = (send, stamp)

    width: Optional[float] = None
    if s_rej_pt is not None and s_ok_pt is not None:
        width = abs(s_ok_pt[0] - s_rej_pt[0])

    t_gate, catalog_this = _choose_gate(g_lo, g_hi, width, observed_gates)

    s_star: Optional[float] = None
    method: Optional[str] = None
    quality = "unusable"
    if s_rej_pt is not None and s_ok_pt is not None and t_gate is not None and width is not None:
        if width <= TIGHT_WIDTH_MS:
            s_star, method = _bracket_star(s_rej_pt[0], s_rej_pt[1], s_ok_pt[0], s_ok_pt[1], t_gate)
            quality = "tight"
        else:
            s_star = _curve_star(shots, t_gate, s_rej_pt[0], s_ok_pt[0])
            if s_star is None:
                quality = "unusable"
                method = None
            else:
                quality = "loose"
                method = "curve"
    if quality == "tight" and (width is None or width > TIGHT_WIDTH_MS):
        # Defensive: a wide bracket is never labelled tight.
        quality = "loose" if s_star is not None else "unusable"

    err: Optional[float] = None
    if s_star is not None and width is not None:
        err = max(MIN_ERR_MS, width / 2.0)

    if catalog_this and t_gate is not None:
        observed_gates.append(float(t_gate))

    steepness: Optional[float] = None
    if s_star is not None:
        window = [(send, stamp) for send, stamp, _shot in stamped if abs(send - s_star) <= STEEP_WINDOW_MS]
        steepness = robust_slope(window)

    near_waits: list[float] = []
    all_waits: list[float] = []
    for shot in shots:
        if shot.get("class") != "ok":
            continue
        wait = _num(shot.get("wait_ms"))
        send = _num(shot.get("sent_gate_ms"))
        if wait is None:
            continue
        all_waits.append(wait)
        if s_star is not None and send is not None and abs(send - s_star) <= STEEP_WINDOW_MS:
            near_waits.append(wait)
    median_wait = _median(near_waits if near_waits else all_waits)

    best: Optional[tuple[float, float]] = None
    for shot in shots:
        if not shot.get("rank_captured"):
            continue
        rank = _num(shot.get("rank"))
        stamp = backtest.shot_stamp(shot)
        if rank is None or rank <= 0.0 or stamp is None:
            continue
        if best is None or rank < best[0] or (rank == best[0] and stamp < best[1]):
            best = (rank, stamp)
    best_rank: Optional[float] = None
    rank_floor: Optional[float] = None
    if best is not None and t_gate is not None:
        best_rank = best[0]
        lateness = best[1] - float(t_gate)
        if lateness < 0.0:
            lateness = 0.0
        rank_floor = best[0] - RANK_PER_MS * lateness
        if rank_floor < 0.0:
            rank_floor = 0.0

    accounts = {shot.get("account") for shot in shots if shot.get("account") not in (None, "")}

    return {
        "date": date,
        "symbol": symbol,
        "day_index": int(day_index),
        "bracket": [
            None if s_rej_pt is None else _round(s_rej_pt[0]),
            None if s_ok_pt is None else _round(s_ok_pt[0]),
        ],
        "bracket_width": _round(width),
        "s_star": _round(s_star),
        "s_star_err": _round(err),
        "gate": [_round(g_lo), _round(g_hi)],
        "t_gate": _round(t_gate),
        "steepness": _round(steepness, 3),
        "median_accept_wait": _round(median_wait),
        "best_rank": _round(best_rank, 0) if best_rank is not None else None,
        "rank_floor": _round(rank_floor, 1),
        "n_accounts": len(accounts),
        "quality": quality,
        "method": method,
    }


def build_truth(shots: Iterable[dict]) -> list[dict]:
    """One row per (date, symbol), in date order.

    ``day_index`` is 1 on the first morning that symbol appears in ``shots``.
    Gate midpoints used for a wide morning come only from earlier mornings in
    this same list. Dropping a later date does not change earlier rows.
    """
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for shot in shots:
        if not isinstance(shot, dict):
            continue
        date = shot.get("date")
        if not isinstance(date, str) or not date:
            continue
        symbol = shot.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            symbol = ""
        groups[(date, symbol)].append(shot)

    seen: dict[str, int] = defaultdict(int)
    observed: list[float] = []
    rows: list[dict] = []
    for date, symbol in sorted(groups):
        seen[symbol] += 1
        rows.append(extract_morning(date, symbol, seen[symbol], groups[(date, symbol)], observed))
    return rows


def require_plan_date(value: str) -> str:
    """``YYYY-MM-DD``. The morning being forecast; its shots must not be read."""
    if not isinstance(value, str):
        raise ValueError(f"plan date must be YYYY-MM-DD, got {value!r}")
    try:
        Date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"plan date must be YYYY-MM-DD, got {value!r}") from exc
    return value


def day_before(plan_date: str) -> str:
    return (Date.fromisoformat(require_plan_date(plan_date)) - timedelta(days=1)).isoformat()


def assert_shots_before(shots: Iterable[dict], plan_date: str) -> None:
    """Raise if any shot is dated on or after ``plan_date``."""
    plan_date = require_plan_date(plan_date)
    leaked = sorted({
        shot.get("date")
        for shot in shots
        if isinstance(shot, dict) and isinstance(shot.get("date"), str) and shot["date"] >= plan_date
    })
    if leaked:
        raise RuntimeError(f"refusing shots on or after {plan_date}: {leaked[:3]}")


def load_shots(plan_date: str) -> list[dict]:
    """Production shots strictly before ``plan_date``.

    The reader is asked for the previous calendar day, which it treats as an
    inclusive end. Any shot dated ``plan_date`` or later still raises.
    """
    plan_date = require_plan_date(plan_date)
    until = day_before(plan_date)
    root = Path(__file__).resolve().parents[3]
    mcp = root / "tools" / "mcp-logs"
    if str(mcp) not in sys.path:
        sys.path.insert(0, str(mcp))
    import readers

    shots = readers.shot_params(since=SINCE, until=until)
    assert_shots_before(shots, plan_date)
    return shots


def write_truth(rows: list[dict], path: Path = TRUTH_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description="Ground truth for mornings strictly before a plan date")
    parser.add_argument("--date", required=True, help="Plan date YYYY-MM-DD. Shots on this date are not read.")
    args = parser.parse_args()
    shots = load_shots(args.date)
    rows = build_truth(shots)
    path = OUT_DIR / "paper" / args.date / "truth.jsonl"
    write_truth(rows, path)
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        counts[row["quality"]] += 1
    print(
        f"mornings {len(rows)} tight {counts['tight']} loose {counts['loose']} "
        f"unusable {counts['unusable']} wrote {path}"
    )


if __name__ == "__main__":
    main()
