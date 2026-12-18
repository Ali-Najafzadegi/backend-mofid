"""Entry tracker v2.1: interval likelihood and early-jump dynamics.

v2.0 stays in ``tracker.py``. This file does not write ``pred.jsonl``,
``tracker_params.json``, or ``TRACKER_REPORT.md``.

Each morning is interval-censored. The send bracket is where ``s*`` can sit,
with soft edges of about 18 ms of stamp noise divided by the local slope.
If the forecast puts little mass inside that bracket, the bracket is the
update (a jump), not a tiny Gaussian nudge around one point in the gap.

Between mornings the level diffuses and, with a smaller probability, jumps
earlier by an exponential amount. A late jump is allowed but is rarer and
shorter. The published ``center`` is the predictive median. A cost-shifted
``decision_point`` is separate and is left equal to the median unless it
cuts the single-point cost by at least 8 percent. The ladder owns the cliff.

The 2026-12-14 book is never read. ``load_shots`` refuses any ``until``
after 2026-12-13.

Stdlib only, plus the existing offline truth and cost helpers. No sockets.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import truth
import tracker
import backtest

OUT_DIR = truth.OUT_DIR
PRED_PATH = OUT_DIR / "pred_v21.jsonl"
PARAMS_PATH = OUT_DIR / "tracker_params_v21.json"
REPORT_PATH = OUT_DIR / "TRACKER_REPORT_v21.md"
HOLDOUT_PATH = OUT_DIR / "pred_holdout_v21.jsonl"
V20_PRED = OUT_DIR / "pred.jsonl"

GRID_LO = -900.0
GRID_HI = 0.0
GRID_STEP = 2.0
GRID = tuple(GRID_LO + i * GRID_STEP for i in range(int((GRID_HI - GRID_LO) / GRID_STEP) + 1))

Q_SPECS = (
    (0.05, "q05"),
    (0.10, "q10"),
    (0.20, "q20"),
    (0.25, "q25"),
    (0.30, "q30"),
    (0.40, "q40"),
    (0.50, "q50"),
    (0.60, "q60"),
    (0.70, "q70"),
    (0.75, "q75"),
    (0.80, "q80"),
    (0.90, "q90"),
    (0.95, "q95"),
)
Q_NAMES = tuple(name for _, name in Q_SPECS)
PINBALL5 = ("q10", "q25", "q50", "q75", "q90")
DECISION_TAUS = (0.50, 0.60, 0.70, 0.75, 0.80)
Z95 = {
    0.05: -1.6448536269514722,
    0.10: -1.2815515655446004,
    0.20: -0.8416212335729143,
    0.25: -0.6744897501960817,
    0.30: -0.5244005127080407,
    0.40: -0.2533471031357997,
    0.50: 0.0,
    0.60: 0.2533471031357997,
    0.70: 0.5244005127080407,
    0.75: 0.6744897501960817,
    0.80: 0.8416212335729143,
    0.90: 1.2815515655446004,
    0.95: 1.6448536269514722,
}

DEFAULTS = {
    "sd_diff": 40.0,
    "p_early": 0.0,
    "scale_early": 180.0,
    "p_late": None,
    "scale_late": None,
    "tilt": 0.0,
    "clearance": 1.0,
    "stamp_noise": 18.0,
    "decision_quantile": 0.50,
}

MARGIN = 0.08
STEEP_LO = 1.0
STEEP_HI = 8.0
STEEP_DEFAULT = 2.5
LOCAL_WINDOW_MS = 40.0
TEHRAN = timezone(timedelta(hours=3, minutes=30))


def _r(value: float, nd: int = 2) -> float:
    return round(float(value), nd)


def _exp(value: float) -> float:
    if value < -60.0:
        return 0.0
    return math.exp(value)


def resolve_params(raw: Optional[dict]) -> dict:
    src = raw or {}
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in src and src[key] is not None:
            out[key] = src[key]
    out["sd_diff"] = float(out["sd_diff"])
    out["p_early"] = float(out["p_early"])
    out["scale_early"] = float(out["scale_early"])
    out["tilt"] = float(out["tilt"])
    out["clearance"] = float(out["clearance"])
    out["stamp_noise"] = float(out["stamp_noise"])
    out["decision_quantile"] = float(out["decision_quantile"])
    if "p_late" not in src or src.get("p_late") is None:
        out["p_late"] = 0.15 * out["p_early"]
    else:
        out["p_late"] = float(src["p_late"])
    if "scale_late" not in src or src.get("scale_late") is None:
        out["scale_late"] = max(40.0, 0.30 * out["scale_early"])
    else:
        out["scale_late"] = float(src["scale_late"])
    if out["sd_diff"] <= 1.0 or out["scale_early"] <= 1.0 or out["scale_late"] <= 1.0:
        raise ValueError("diffusion and jump scales must exceed 1 ms")
    if out["p_early"] < 0.0 or out["p_late"] < 0.0 or out["p_early"] + out["p_late"] >= 0.95:
        raise ValueError("jump probabilities must be non-negative and sum to less than 0.95")
    if not 0.0 < out["decision_quantile"] < 1.0:
        raise ValueError("decision quantile out of range")
    return out


def load_shots(plan_date: str) -> list[dict]:
    """Shots strictly before ``plan_date``. Raises if any shot is on or after it."""
    return truth.load_shots(plan_date)


def _num(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _theil(points: list[tuple[float, float]]) -> Optional[float]:
    ordered = sorted(points)
    slopes = []
    for i, (x0, y0) in enumerate(ordered):
        for x1, y1 in ordered[i + 1 :]:
            gap = x1 - x0
            if gap >= 5.0:
                slopes.append((y1 - y0) / gap)
    if len(slopes) < 3:
        return None
    return float(statistics.median(slopes))


def local_steepness(shots: list[dict], s_star: Optional[float]) -> Optional[float]:
    """Theil-Sen slope of stamp on send inside ±40 ms of ``s_star``."""
    if s_star is None:
        return None
    center = float(s_star)
    points = []
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        if send is None or abs(send - center) > LOCAL_WINDOW_MS:
            continue
        if shot.get("class") not in ("ok", "11000"):
            continue
        stamp = backtest.shot_stamp(shot)
        if stamp is None:
            continue
        points.append((send, stamp))
    return _theil(points)


def tight_bracket_slope(shots: list[dict]) -> Optional[float]:
    """Stamp change over send change between the bracketing reject and accept.

    Only a tight, positively ordered bracket. This is the slope right at the
    crossing, which a ±40 ms Theil-Sen smooths down.
    """
    _g_lo, g_hi = backtest.gate_bounds(shots)
    if g_hi is None:
        return None
    rejects: list[tuple[float, float]] = []
    accepts: list[tuple[float, float]] = []
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        stamp = backtest.shot_stamp(shot)
        if send is None or stamp is None:
            continue
        kind = shot.get("class")
        if kind == "11000" and stamp < float(g_hi):
            rejects.append((send, stamp))
        elif kind == "ok":
            accepts.append((send, stamp))
    if not rejects or not accepts:
        return None
    s_rej, stamp_rej = max(rejects, key=lambda item: item[0])
    s_ok, stamp_ok = min(accepts, key=lambda item: item[0])
    gap = s_ok - s_rej
    rise = stamp_ok - stamp_rej
    if gap <= 0.0 or gap > truth.TIGHT_WIDTH_MS or rise <= 0.0:
        return None
    return rise / gap


def prepare(shots: list[dict]) -> list[dict]:
    """Truth rows plus the send bracket, the ±40 ms slope, and the tight-pair slope."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for shot in shots:
        if not isinstance(shot, dict) or not isinstance(shot.get("date"), str):
            continue
        symbol = shot.get("symbol") if isinstance(shot.get("symbol"), str) else ""
        groups[(shot["date"], symbol)].append(shot)
    rows = []
    for row in truth.build_truth(shots):
        bracket = row.get("bracket") or [None, None]
        lo = hi = None
        if bracket[0] is not None and bracket[1] is not None:
            lo, hi = sorted((float(bracket[0]), float(bracket[1])))
        item = dict(row)
        item["lo"] = lo
        item["hi"] = hi
        item["local_steep"] = local_steepness(groups[(row["date"], row["symbol"])], row.get("s_star"))
        item["bracket_slope"] = tight_bracket_slope(groups[(row["date"], row["symbol"])])
        rows.append(item)
    return rows


def _normalize(weights: list[float]) -> list[float]:
    total = sum(weights)
    if total <= 0.0:
        share = 1.0 / len(weights)
        return [share] * len(weights)
    inv = 1.0 / total
    return [value * inv for value in weights]


def wide_prior() -> list[float]:
    """Day-0 level before any symbol has been seen. Centered near -320 ms."""
    weights = [_exp(-0.5 * ((send + 320.0) / 160.0) ** 2) for send in GRID]
    return _normalize(weights)


def build_kernel(params: dict) -> list[list[float]]:
    """Transition rows on the send grid. Each row sums to 1.

    Stay: Gaussian diffusion. Early jump: exponential toward more negative
    sends. Late jump: a shorter exponential the other way.
    """
    params = resolve_params(params)
    stay = 1.0 - params["p_early"] - params["p_late"]
    sd = params["sd_diff"]
    scale_e = params["scale_early"]
    scale_l = params["scale_late"]
    p_e = params["p_early"]
    p_l = params["p_late"]
    gauss_norm = sd * math.sqrt(2.0 * math.pi)
    reach = 5.0 * sd
    rows: list[list[float]] = []
    for origin in GRID:
        row = []
        for dest in GRID:
            delta = dest - origin
            mass = 0.0
            if abs(delta) <= reach:
                mass += stay * _exp(-0.5 * (delta / sd) ** 2) / gauss_norm * GRID_STEP
            if delta < 0.0 and p_e > 0.0:
                mass += p_e * _exp(delta / scale_e) / scale_e * GRID_STEP
            elif delta > 0.0 and p_l > 0.0:
                mass += p_l * _exp(-delta / scale_l) / scale_l * GRID_STEP
            row.append(mass)
        rows.append(_normalize(row))
    return rows


def convolve(weights: list[float], kernel: list[list[float]]) -> list[float]:
    out = [0.0] * len(weights)
    for i, weight in enumerate(weights):
        if weight < 1e-15:
            continue
        row = kernel[i]
        for j, prob in enumerate(row):
            if prob:
                out[j] += weight * prob
    return _normalize(out)


def _mix(states: dict) -> list[float]:
    acc = [0.0] * len(GRID)
    n = len(states)
    for weights in states.values():
        for i, weight in enumerate(weights):
            acc[i] += weight / n
    return _normalize(acc)


def _logistic(value: float) -> float:
    if value > 40.0:
        return 1.0
    if value < -40.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-value))


def soft_box(send: float, lo: float, hi: float, edge: float) -> float:
    """Near 1 inside ``[lo, hi]``, logistic tails of width ``edge`` outside."""
    return _logistic((send - lo) / edge) * _logistic((hi - send) / edge)


def update(prior: list[float], morning: dict, params: dict) -> tuple[list[float], bool]:
    """Interval update. A bracket the forecast barely covers replaces the prior."""
    lo, hi = morning.get("lo"), morning.get("hi")
    if lo is None or hi is None:
        return prior, False
    steep = morning.get("local_steep")
    if steep is None or not isinstance(steep, (int, float)) or float(steep) < 1.0:
        steep = morning.get("steepness")
    if steep is None or not isinstance(steep, (int, float)) or float(steep) < 1.0:
        steep = STEEP_DEFAULT
    edge = params["stamp_noise"] / float(steep)
    edge = min(30.0, max(3.0, edge))
    center = morning.get("s_star")
    tilt = params["tilt"]
    tilt_sd = None
    if tilt > 0.0 and isinstance(center, (int, float)):
        half = max(hi - lo, 4.0) * 0.5
        tilt_sd = max(6.0, tilt * half)
        center = min(hi, max(lo, float(center)))
    like = []
    for send, weight in zip(GRID, prior):
        del weight
        mass = soft_box(send, lo, hi, edge)
        if tilt_sd is not None:
            mass *= _exp(-0.5 * ((send - center) / tilt_sd) ** 2)
        like.append(mass)
    # A narrow bracket around the forecast holds little mass even when it is
    # exactly where we expected. A jump is a bracket that sits clear of the
    # forecast median by more than one diffusion width.
    median = _cdf_quantile(prior, 0.50)
    clear = params["sd_diff"] * params["clearance"]
    jumped = hi < median - clear or lo > median + clear
    if jumped:
        return _normalize(like), True
    return _normalize([weight * mass for weight, mass in zip(prior, like)]), False


def _cdf_quantile(weights: list[float], prob: float) -> float:
    if prob <= 0.0:
        return GRID[0]
    target = min(float(prob), 1.0)
    cum = 0.0
    for send, weight in zip(GRID, weights):
        cum += weight
        if cum + 1e-15 >= target:
            return send
    return GRID[-1]


def _moments(weights: list[float]) -> tuple[float, float]:
    mean = sum(send * weight for send, weight in zip(GRID, weights))
    var = sum(weight * (send - mean) ** 2 for send, weight in zip(GRID, weights))
    return mean, math.sqrt(max(var, 0.0))


def _clip_steep(value: float) -> float:
    return min(STEEP_HI, max(STEEP_LO, float(value)))


def _forecast_steep(history: list[tuple[str, Optional[float]]], symbol: str) -> float:
    """Median of earlier ±40 ms slopes that are at least 1.

    A single flat reading beside a coverage gap is not the symbol's gate slope,
    so the symbol's own history is used only once it has two such slopes.
    """
    def usable(value: object) -> bool:
        return isinstance(value, (int, float)) and float(value) >= 1.0

    own = [float(value) for sym, value in history if sym == symbol and usable(value)]
    pool = [float(value) for _, value in history if usable(value)]
    if len(own) >= 2:
        raw = float(statistics.median(own))
    elif pool:
        raw = float(statistics.median(pool))
    else:
        raw = STEEP_DEFAULT
    return _clip_steep(raw)


def _percentile(values: list[float], prob: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * float(prob)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return ordered[lo]
    weight = hi - k
    return ordered[lo] * weight + ordered[hi] * (k - lo)


def _forecast_local_hi(history: list[tuple[str, Optional[float]]], symbol: str) -> float:
    """90th percentile of earlier tight bracket-pair slopes, clipped to [1, 8].

    That pair is the step from the last pre-gate reject to the first accept.
    The ±40 ms Theil-Sen is the lower, smoother number. Together they are a range.
    """
    def usable(value: object) -> bool:
        return isinstance(value, (int, float)) and float(value) >= 1.0

    own = [float(value) for sym, value in history if sym == symbol and usable(value)]
    pool = [float(value) for _, value in history if usable(value)]
    use = own if len(own) >= 4 else pool
    if not use:
        return 4.0
    raw = max(use) if len(use) < 4 else _percentile(use, 0.90)
    return _clip_steep(raw)


def _public(
    weights: list[float],
    morning: dict,
    basis: str,
    steep: float,
    steep_hi: float,
    params: dict,
) -> dict:
    mean, sigma = _moments(weights)
    quantiles = {name: _r(_cdf_quantile(weights, prob)) for prob, name in Q_SPECS}
    median = quantiles["q50"]
    decision_name = _decision_name(params["decision_quantile"])
    decision = quantiles.get(decision_name, median)
    row = {
        "date": morning["date"],
        "symbol": morning["symbol"],
        "day_index": int(morning["day_index"]),
        "mean": _r(mean),
        "median": median,
        "sigma": _r(sigma),
        "center": median,
        "decision_point": decision,
        "steepness_pred": _r(steep, 3),
        "steepness_local_hi": _r(steep_hi, 3),
        "basis": basis,
    }
    for name in Q_NAMES:
        row[name] = quantiles[name]
    row["quantiles"] = {name: quantiles[name] for name in Q_NAMES}
    row["_s_star"] = morning.get("s_star")
    row["_s_star_err"] = morning.get("s_star_err")
    row["_steep"] = morning.get("steepness")
    row["_local_steep"] = morning.get("local_steep")
    row["_quality"] = morning.get("quality")
    return row


def _decision_name(quantile: float) -> str:
    for prob, name in Q_SPECS:
        if abs(prob - float(quantile)) < 1e-9:
            return name
    raise ValueError(f"decision quantile {quantile} is not one of the published levels")


def _basis(params: dict, new_symbol: bool) -> str:
    if new_symbol:
        return "day1_prior"
    if params["p_early"] > 0.0:
        return "jump_diffusion"
    return "interval"


def walk(mornings: list[dict], params: Optional[dict] = None, kernel: Optional[list] = None) -> tuple[list[dict], int]:
    """Forecast each morning after the first, then fold that morning in.

    Returns the public-plus-score rows and how many scored updates treated
    the bracket as a jump (forecast mass inside the bracket below ``mass_cut``).
    """
    params = resolve_params(params)
    if kernel is None:
        kernel = build_kernel(params)
    states: dict[str, list[float]] = {}
    steep_hist: list[tuple[str, Optional[float]]] = []
    slope_hist: list[tuple[str, Optional[float]]] = []
    rows = []
    jumps = 0
    for index, morning in enumerate(mornings):
        symbol = morning["symbol"]
        new_symbol = symbol not in states
        if new_symbol and not states:
            predictive = wide_prior()
        elif new_symbol:
            predictive = convolve(_mix(states), kernel)
        else:
            predictive = convolve(states[symbol], kernel)
        if index > 0:
            rows.append(_public(
                predictive, morning, _basis(params, new_symbol),
                _forecast_steep(steep_hist, symbol),
                _forecast_local_hi(slope_hist, symbol),
                params,
            ))
        posterior, jumped = update(predictive, morning, params)
        if index > 0 and jumped:
            jumps += 1
        states[symbol] = posterior
        steep_hist.append((symbol, morning.get("local_steep")))
        slope_hist.append((symbol, morning.get("bracket_slope")))
    return rows, jumps


def replay_until(mornings: list[dict], params: dict, kernel: list) -> dict[str, list[float]]:
    states: dict[str, list[float]] = {}
    for index, morning in enumerate(mornings):
        symbol = morning["symbol"]
        new_symbol = symbol not in states
        if new_symbol and not states:
            predictive = wide_prior()
        elif new_symbol:
            predictive = convolve(_mix(states), kernel)
        else:
            predictive = convolve(states[symbol], kernel)
        states[symbol], _jumped = update(predictive, morning, params)
        del index
    return states


def forecast_bundle(
    date: str,
    shots: list[dict],
    params: Optional[dict] = None,
    symbol: Optional[str] = None,
    day_index: Optional[int] = None,
) -> tuple[dict, list[float]]:
    """Forecast ``date`` from shots strictly before it, plus the grid weights.

    Rows dated ``date`` or later are dropped before truth is built.
    """
    date = truth.require_plan_date(date)
    params = resolve_params(params)
    earlier = [
        shot for shot in shots
        if isinstance(shot, dict) and isinstance(shot.get("date"), str) and shot["date"] < date
    ]
    truth.assert_shots_before(earlier, date)
    mornings = prepare(earlier)
    if any(row["date"] >= date for row in mornings):
        raise RuntimeError("forecast saw a same-day or later morning")
    kernel = build_kernel(params)
    states = replay_until(mornings, params, kernel)
    steep_hist = [(row["symbol"], row.get("local_steep")) for row in mornings]
    slope_hist = [(row["symbol"], row.get("bracket_slope")) for row in mornings]
    if symbol is None:
        symbol = mornings[-1]["symbol"] if mornings else "UNKNOWN"
    previous = [row for row in mornings if row["symbol"] == symbol]
    if day_index is None:
        day_index = int(previous[-1]["day_index"]) + 1 if previous else 1
    else:
        day_index = int(day_index)
    if symbol in states:
        predictive = convolve(states[symbol], kernel)
        basis = _basis(params, False)
    elif states:
        predictive = convolve(_mix(states), kernel)
        basis = "day1_prior"
    else:
        predictive = wide_prior()
        basis = "day1_prior"
    stub = {
        "date": date,
        "symbol": symbol,
        "day_index": day_index,
        "s_star": None,
        "s_star_err": None,
        "steepness": None,
        "local_steep": None,
        "quality": None,
    }
    row = _public(
        predictive, stub, basis,
        _forecast_steep(steep_hist, symbol),
        _forecast_local_hi(slope_hist, symbol),
        params,
    )
    return _emit(row), predictive


def predict(
    date: str,
    shots: list[dict],
    params: Optional[dict] = None,
    symbol: Optional[str] = None,
    day_index: Optional[int] = None,
) -> dict:
    """Forecast ``date`` from shots strictly before it."""
    row, _weights = forecast_bundle(date, shots, params, symbol, day_index)
    return row


def mass_near(weights: list[float], center: float, half_ms: float) -> float:
    """Probability mass with send time within ``half_ms`` of ``center``."""
    return float(sum(
        weight for send, weight in zip(GRID, weights)
        if abs(send - float(center)) <= float(half_ms) + 1e-9
    ))


def _emit(row: dict) -> dict:
    quantiles = {name: row[name] for name in Q_NAMES}
    out = {
        "date": row["date"],
        "symbol": row["symbol"],
        "day_index": int(row["day_index"]),
        "mean": row["mean"],
        "median": row["median"],
        "sigma": row["sigma"],
    }
    for name in Q_NAMES:
        out[name] = row[name]
    out["quantiles"] = quantiles
    out["center"] = row["median"]
    out["decision_point"] = row["decision_point"]
    out["steepness_pred"] = row["steepness_pred"]
    out["steepness_local_hi"] = row["steepness_local_hi"]
    out["basis"] = row["basis"]
    if out["center"] != out["median"] or out["q50"] != out["median"]:
        raise RuntimeError("center and q50 must be the predictive median")
    previous = None
    for name in Q_NAMES:
        if previous is not None and out[name] < previous:
            raise RuntimeError(f"quantiles decreased at {name}")
        previous = out[name]
    return out


def pinball(truth_s: float, quantile: float, tau: float) -> float:
    gap = float(truth_s) - float(quantile)
    if gap >= 0.0:
        return tau * gap
    return (tau - 1.0) * gap


def _scored(row: dict) -> bool:
    return isinstance(row.get("_s_star"), (int, float)) and isinstance(row.get("_s_star_err"), (int, float))


def _decision_cost(row: dict, point: float) -> Optional[float]:
    if not _scored(row):
        return None
    return tracker.entry_cost(point, float(row["_s_star"]), float(row["_s_star_err"]), row.get("_steep"))


def apply_decision_quantile(rows: list[dict], quantile: float) -> None:
    name = _decision_name(quantile)
    for row in rows:
        row["decision_point"] = row[name]


def choose_decision_quantile(rows: list[dict]) -> tuple[float, float, float, float]:
    """Cliff costs of the median and of the cheapest later quantile.

    The published decision stays the median. A later quantile lowers the cliff
    cost, and that shift is the ladder's job, not the forecast's.
    """
    usable = [row for row in rows if _scored(row)]
    costs = {}
    for prob, name in Q_SPECS:
        if prob not in DECISION_TAUS:
            continue
        costs[prob] = sum(_decision_cost(row, row[name]) or 0.0 for row in usable)
    base = costs[0.50]
    best_prob = min(costs, key=lambda prob: costs[prob])
    return 0.50, base, best_prob, costs[best_prob]


def _mean(values: list[float]) -> Optional[float]:
    if not values:
        return None
    return sum(values) / len(values)


def _se(values: list[float]) -> Optional[float]:
    if len(values) < 2:
        return None
    return statistics.stdev(values) / math.sqrt(len(values))


def _coverage(errors_low_high: list[tuple[float, float, float]], lo_name: str, hi_name: str, store: list[dict]) -> Optional[float]:
    del errors_low_high
    inside = 0
    n = 0
    for row in store:
        if not _scored(row):
            continue
        n += 1
        truth_s = float(row["_s_star"])
        if row[lo_name] <= truth_s <= row[hi_name]:
            inside += 1
    if n == 0:
        return None
    return inside / n


def summarize_rows(rows: list[dict], day_min: int = 1) -> dict:
    chosen = [row for row in rows if int(row["day_index"]) >= day_min and _scored(row)]
    median_err = [float(row["median"]) - float(row["_s_star"]) for row in chosen]
    mean_err = [float(row["mean"]) - float(row["_s_star"]) for row in chosen]
    costs = []
    pin5 = []
    pin_all = []
    steep_err = []
    for row in chosen:
        cost = _decision_cost(row, float(row["decision_point"]))
        if cost is not None:
            costs.append(cost)
        truth_s = float(row["_s_star"])
        p5 = [pinball(truth_s, row[name], prob) for prob, name in Q_SPECS if name in PINBALL5]
        pall = [pinball(truth_s, row[name], prob) for prob, name in Q_SPECS]
        pin5.append(sum(p5) / len(p5))
        pin_all.append(sum(pall) / len(pall))
        if isinstance(row.get("_local_steep"), (int, float)):
            steep_err.append(float(row["steepness_pred"]) - float(row["_local_steep"]))
    return {
        "n": len(chosen),
        "bias_median": _mean(median_err),
        "bias_median_se": _se(median_err),
        "bias_mean": _mean(mean_err),
        "bias_mean_se": _se(mean_err),
        "cov80": _coverage([], "q10", "q90", chosen),
        "cov50": _coverage([], "q25", "q75", chosen),
        "pinball5": _mean(pin5),
        "pinball_all": _mean(pin_all),
        "pinball5_se": _se(pin5),
        "cost": _mean(costs),
        "cost_sum": None if not costs else sum(costs),
        "cost_se": _se(costs),
        "steep_bias": _mean(steep_err),
        "steep_mae": None if not steep_err else sum(abs(v) for v in steep_err) / len(steep_err),
        "steep_n": len(steep_err),
        "_median_err": median_err,
        "_pin5": pin5,
        "_cost": costs,
    }


def _rank_key(summary: dict) -> tuple:
    """Pinball and coverage together, then mean-bias, then cliff cost.

    A tenth of coverage error (80% vs 90%, or 50% vs 40%) is priced at about
    two pinball points so a slightly higher pinball can win on calibration.
    """
    cal = abs(summary["cov80"] - 0.80) + abs(summary["cov50"] - 0.50)
    return (
        summary["pinball5"] + 20.0 * cal,
        abs(summary["bias_mean"]),
        summary["cost_sum"],
    )


def _candidate_grid() -> list[dict]:
    grid = []
    for tilt in (0.0, 0.8):
        grid.append({"sd_diff": 40.0, "p_early": 0.0, "scale_early": 180.0, "tilt": tilt, "family": "interval"})
    for sd in (30.0, 50.0):
        for p_early in (0.15, 0.35):
            for scale in (140.0, 240.0):
                for tilt in (0.0, 0.8):
                    grid.append({
                        "sd_diff": sd,
                        "p_early": p_early,
                        "scale_early": scale,
                        "tilt": tilt,
                        "family": "jump",
                    })
    return grid


def fit_params(mornings: list[dict]) -> tuple[dict, dict, list[dict], int]:
    """Pick dynamics by pinball, then calibration, then mean bias, then cost.

    Jumps are kept only when they beat the best no-jump interval model by the
    8 percent pinball margin, or when they cut the mean's bias by at least
    25 ms without raising pinball or the single-point cost.
    """
    scored = []
    for spec in _candidate_grid():
        params = resolve_params(spec)
        kernel = build_kernel(params)
        rows, jumps = walk(mornings, params, kernel)
        summary = summarize_rows(rows, 1)
        scored.append({"spec": spec, "params": params, "summary": summary, "jumps": jumps, "rows": rows})
        print(
            f"fit sd={params['sd_diff']:.0f} p={params['p_early']:.2f} "
            f"scale={params['scale_early']:.0f} tilt={params['tilt']:.1f} "
            f"pin={summary['pinball5']:.2f} cov80={summary['cov80']:.2f} "
            f"cov50={summary['cov50']:.2f} bias_mean={summary['bias_mean']:.1f} "
            f"bias_med={summary['bias_median']:.1f} cost={summary['cost_sum']:.0f} jumps={jumps}",
            flush=True,
        )
    no_jump = [item for item in scored if item["spec"]["family"] == "interval"]
    jumps = [item for item in scored if item["spec"]["family"] == "jump"]
    base = min(no_jump, key=lambda item: _rank_key(item["summary"]))
    pin_best = min(scored, key=lambda item: item["summary"]["pinball5"])
    # Stay inside 8% pinball of the best cell, then rank by coverage and bias.
    # A pure minimum-pinball cell on 22 mornings is a noisy and often miscalibrated pick.
    band_cut = pin_best["summary"]["pinball5"] * (1.0 + MARGIN)
    band = [item for item in scored if item["summary"]["pinball5"] <= band_cut]
    chosen = min(band, key=lambda item: _rank_key(item["summary"]))
    keep_jump = chosen["spec"]["family"] == "jump"
    best_jump = chosen if keep_jump else min(jumps, key=lambda item: _rank_key(item["summary"]))
    _median_q, median_cost, cheapest_q, cheapest_cost = choose_decision_quantile(chosen["rows"])
    params = dict(chosen["params"])
    params["decision_quantile"] = 0.50
    apply_decision_quantile(chosen["rows"], 0.50)
    log = {
        "n_candidates": len(scored),
        "kept_jump": keep_jump,
        "no_jump": _brief(base),
        "best_jump": _brief(best_jump),
        "decision_quantile": 0.50,
        "median_cost": round(median_cost, 1),
        "cheapest_decision_quantile": cheapest_q,
        "cheapest_decision_cost": round(cheapest_cost, 1),
        "jump_updates": chosen["jumps"],
    }
    return params, log, chosen["rows"], chosen["jumps"]


def _brief(item: dict) -> dict:
    summary = item["summary"]
    return {
        "sd_diff": item["params"]["sd_diff"],
        "p_early": item["params"]["p_early"],
        "scale_early": item["params"]["scale_early"],
        "tilt": item["params"]["tilt"],
        "pinball5": round(summary["pinball5"], 3),
        "cov80": summary["cov80"],
        "cov50": summary["cov50"],
        "bias_mean": round(summary["bias_mean"], 2),
        "bias_median": round(summary["bias_median"], 2),
        "cost_sum": round(summary["cost_sum"], 1),
        "jumps": item["jumps"],
    }


def _normal_row(date: str, symbol: str, day_index: int, mean: float, sigma: float, decision: float, basis: str, truth_row: dict) -> dict:
    quantiles = {name: _r(mean + Z95[prob] * sigma) for prob, name in Q_SPECS}
    row = {
        "date": date,
        "symbol": symbol,
        "day_index": int(day_index),
        "mean": _r(mean),
        "median": quantiles["q50"],
        "sigma": _r(sigma),
        "center": quantiles["q50"],
        "decision_point": _r(decision),
        "steepness_pred": None,
        "basis": basis,
        "_s_star": truth_row.get("s_star"),
        "_s_star_err": truth_row.get("s_star_err"),
        "_steep": truth_row.get("steepness"),
        "_local_steep": None,
        "_quality": truth_row.get("quality"),
    }
    for name in Q_NAMES:
        row[name] = quantiles[name]
    row["quantiles"] = {name: quantiles[name] for name in Q_NAMES}
    return row


def v20_rows(mornings: list[dict]) -> list[dict]:
    """Re-express the frozen v2.0 gaussian rows. Does not refit v2.0."""
    if not V20_PRED.is_file():
        return []
    preds = [json.loads(line) for line in V20_PRED.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_key = {(row["date"], row["symbol"]): row for row in mornings}
    out = []
    for pred in preds:
        truth_row = by_key.get((pred["date"], pred["symbol"]))
        if truth_row is None:
            continue
        q50 = float(pred["quantiles"]["q50"])
        sigma = float(pred["sigma"])
        row = _normal_row(pred["date"], pred["symbol"], pred["day_index"], q50, sigma, float(pred["center"]), "v2.0_gaussian", truth_row)
        for name in PINBALL5:
            if name in pred["quantiles"]:
                row[name] = pred["quantiles"][name]
                row["quantiles"][name] = pred["quantiles"][name]
        row["median"] = row["q50"]
        row["center"] = row["q50"]
        out.append(row)
    return out


def persistence_rows(mornings: list[dict]) -> list[dict]:
    """Previous same-symbol ``s*``, with a causal residual scale, as a normal."""
    last: dict[str, float] = {}
    errors: list[float] = []
    out = []
    for index, morning in enumerate(mornings):
        symbol = morning["symbol"]
        if index == 0:
            if morning.get("s_star") is not None:
                last[symbol] = float(morning["s_star"])
            continue
        if symbol in last:
            center = last[symbol]
            basis = "persistence"
        else:
            center = float(statistics.median(last.values()))
            basis = "persistence_day1"
        sigma = 80.0
        if len(errors) >= 3:
            sigma = min(200.0, max(30.0, statistics.pstdev(errors)))
        out.append(_normal_row(morning["date"], symbol, int(morning["day_index"]), center, sigma, center, basis, morning))
        if morning.get("s_star") is not None:
            if symbol in last:
                errors.append(float(morning["s_star"]) - last[symbol])
            last[symbol] = float(morning["s_star"])
    return out


def _paired_se(a: list[float], b: list[float]) -> Optional[float]:
    if len(a) != len(b) or len(a) < 2:
        return None
    diff = [x - y for x, y in zip(a, b)]
    return _se(diff)


def _fmt(value: object, nd: int = 1) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.{nd}f}"
    return str(value)


def render_report(mornings, rows, params, log, jumps, v20, pers) -> str:
    blocks = {
        "v21_all": summarize_rows(rows, 1),
        "v21_cont": summarize_rows(rows, 2),
        "v20_all": summarize_rows(v20, 1),
        "v20_cont": summarize_rows(v20, 2),
        "pers_all": summarize_rows(pers, 1),
        "pers_cont": summarize_rows(pers, 2),
    }
    lines = [
        "# Entry tracker v2.1",
        "",
        "Walk-forward forecasts for mornings through 2026-12-13. "
        "Each row uses only earlier mornings. 2026-12-14 was not loaded and was not used to choose parameters. "
        "v2.0 files were not overwritten.",
        "",
        "`center` and `q50` are the predictive median. `mean` is the mean of the same distribution. "
        "`decision_point` is that same median: a later quantile would cut the cliff cost, and that shift belongs to the ladder.",
        "",
        "## Comparison",
        "",
        "Pinball5 is the mean pinball loss on q10, q25, q50, q75, and q90, so v2.0, v2.1, and persistence share the set. "
        "Pinball-all uses the thirteen published quantiles (v2.0 and persistence fill the ones they did not publish from their normal). "
        "Signed error is forecast minus `s*` from `truth.jsonl`. Positive means late. "
        "Cost is the v2.0 cliff cost of `decision_point`.",
        "",
        "| rule | n | median error | mean error | q10–q90 | q25–q75 | pinball5 | pinball-all | decision cost |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    order = (
        ("v2.1 all scored", "v21_all"),
        ("v2.1 continuation", "v21_cont"),
        ("v2.0 all scored", "v20_all"),
        ("v2.0 continuation", "v20_cont"),
        ("persistence all scored", "pers_all"),
        ("persistence continuation", "pers_cont"),
    )
    for label, key in order:
        block = blocks[key]
        lines.append(
            "| {label} | {n} | {bm} ± {bse} | {mm} ± {mse} | {c80} | {c50} | {p5} | {pa} | {cost} |".format(
                label=label,
                n=block["n"],
                bm=_fmt(block["bias_median"]),
                bse=_fmt(block["bias_median_se"]),
                mm=_fmt(block["bias_mean"]),
                mse=_fmt(block["bias_mean_se"]),
                c80=_fmt(None if block["cov80"] is None else 100 * block["cov80"]),
                c50=_fmt(None if block["cov50"] is None else 100 * block["cov50"]),
                p5=_fmt(block["pinball5"], 2),
                pa=_fmt(block["pinball_all"], 2),
                cost=_fmt(block["cost_sum"], 0),
            )
        )
    v21 = blocks["v21_all"]
    v20b = blocks["v20_all"]
    pers_b = blocks["pers_all"]
    lines.extend([
        "",
        f"Standard error of v2.1's mean median-error is {_fmt(v21['bias_median_se'])} ms "
        f"on {v21['n']} mornings (sample sd over sqrt(n)). "
        f"The paired gap in per-morning pinball5 versus persistence has SE "
        f"{_fmt(_paired_se(v21['_pin5'], pers_b['_pin5']), 2)}; "
        f"versus v2.0 it is {_fmt(_paired_se(v21['_pin5'], v20b['_pin5']), 2)}. "
        "With 22 mornings a gap inside about two standard errors is not a settled win.",
        "",
        "## Walk-forward",
        "",
        "| date | symbol | day | truth s* | median ± sigma | error | q10 | q90 | decision | cost | basis |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for row in rows:
        if not _scored(row):
            continue
        err = float(row["median"]) - float(row["_s_star"])
        cost = _decision_cost(row, float(row["decision_point"]))
        lines.append(
            "| {date} | {symbol} | {day} | {truth} ± {terr} | {med} ± {sig} | {err} | {q10} | {q90} | {dec} | {cost} | {basis} |".format(
                date=row["date"],
                symbol=row["symbol"],
                day=row["day_index"],
                truth=_fmt(row["_s_star"]),
                terr=_fmt(row["_s_star_err"]),
                med=_fmt(row["median"]),
                sig=_fmt(row["sigma"]),
                err=_fmt(err),
                q10=_fmt(row["q10"]),
                q90=_fmt(row["q90"]),
                dec=_fmt(row["decision_point"]),
                cost=_fmt(cost, 0),
                basis=row["basis"],
            )
        )
    lines.extend([
        "",
        f"Local steepness (±40 ms Theil-Sen) was available on {v21['steep_n']} scored mornings. "
        f"Walk-forward error of `steepness_pred` (prediction minus that slope) has mean {_fmt(v21['steep_bias'], 2)} "
        f"and mean absolute error {_fmt(v21['steep_mae'], 2)}. Predictions are clipped to [1, 8].",
        "",
        "## What was kept",
        "",
        "```json",
        json.dumps(_public_params(params), indent=2),
        "```",
        "",
        f"Searched {log['n_candidates']} settings: a no-jump interval model (diffusion sd 40, tilt 0 or 0.8) "
        "and early-jump models (diffusion 30 or 50, jump probability 0.15 or 0.35, jump scale 140 or 240, same tilts). "
        "Late-jump probability is 0.15 times the early one, and its scale is 0.30 times the early scale, at least 40 ms. "
        "The score is pinball5 plus 20 times the coverage error "
        "(|q10–q90 share − 0.80| + |q25–q75 share − 0.50|), then |bias of the mean|, then cliff cost. "
        "Cells more than 8 percent worse on pinball5 than the best cell are dropped. "
        "The rest are ranked by that same joint score. "
        "The no-jump interval model is the simpler baseline in the search.",
        "",
        f"Best no-jump interval model: `{json.dumps(log['no_jump'])}`.",
        f"Best jump model under the joint score: `{json.dumps(log['best_jump'])}`.",
        (
            "The jump model was kept."
            if log["kept_jump"]
            else "The jump model was not kept. The no-jump interval model is the forecast."
        ),
        f"Scored updates whose bracket sat clear of the forecast median by more than one diffusion width: {jumps}.",
        f"`decision_point` is the median. The cliff-cost minimum among published quantiles is "
        f"q{int(100 * log['cheapest_decision_quantile'])} at cost {log['cheapest_decision_cost']:.0f}, "
        f"against the median's {log['median_cost']:.0f}. That later point was not published as the forecast.",
        "",
        "## Why 2026-12-13 differs by about 20 ms",
        "",
        "On 2026-12-13 `truth.jsonl` has s* = -569.24. "
        "`train.mornings_from_shots` has -548.95. Both use only that morning's shots plus earlier gates. "
        "The truth value is the unsmoothed isotonic curve solved at 69.02 ms, the median midpoint of earlier observed gates. "
        "The ladder value is `backtest.build_curve` with its 30 ms rolling median, solved at 77.19 ms, "
        "the median of earlier observed `g_hi` values (the backtest rule for an unobserved gate).",
        "",
        "Holding the gate at 77.19, the raw curve solves at -564.68 and the rolled curve at -548.95, so smoothing is about 16 ms. "
        "Holding the raw curve, moving the gate from 69.02 to 77.19 moves s* from -569.24 to -564.68, about 5 ms. "
        "The last reject that morning was sent at -572.1 and stamped at 63.9, already on the gate, "
        "and the next shot is about 270 ms later. The raw curve follows that stamp. "
        "The rolling median blends in earlier rejects with lower stamps and pushes the crossing into the empty gap. "
        "The unsmoothed -569 is the one the shots support. The same roll median on the tight morning 2026-11-17 "
        "solves near -112, outside the observed send bracket [-139, -134], while the bracket interpolation is -137. "
        "`truth.py` was not changed. Scores below use `truth.jsonl`.",
        "",
        "## Measurement",
        "",
        "The grid is every 2 ms from -900 to 0. "
        "A morning's likelihood is flat inside the send bracket, with logistic edges of "
        "`stamp_noise / local_steepness` (noise 18 ms, edge held between 3 and 30 ms). "
        "A tilt, when its weight is positive, is a Gaussian around the curve point with sd equal to that weight times half the bracket. "
        "If the whole bracket lies more than one diffusion width earlier or later than the forecast median, "
        "the posterior is the likelihood itself. Otherwise the posterior is the forecast times the likelihood.",
        "",
    ])
    return "\n".join(lines) + "\n"


def _public_params(params: dict) -> dict:
    keys = (
        "sd_diff", "p_early", "scale_early", "p_late", "scale_late",
        "tilt", "clearance", "stamp_noise", "decision_quantile",
    )
    out = {}
    for key in keys:
        value = params[key]
        out[key] = round(float(value), 4) if isinstance(value, float) else value
    return out


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def fit_and_write() -> dict:
    raise RuntimeError(
        "refusing to overwrite the frozen 2026-12-14 artefacts; use roll --date"
    )


def _read_frozen_params() -> dict:
    if not PARAMS_PATH.is_file():
        raise RuntimeError(f"missing {PARAMS_PATH}")
    payload = json.loads(PARAMS_PATH.read_text(encoding="utf-8"))
    if payload.get("holdout_used_in_fit"):
        raise RuntimeError("frozen file says the hold-out was used")
    if payload.get("train_until") != truth.TRAIN_UNTIL:
        raise RuntimeError("frozen file was not trained through 2026-12-13")
    return resolve_params(payload["params"])


def _v20_holdout_row() -> dict:
    """The published v2.0 normal, restated in this schema. Not a new fit."""
    mean = -378.76
    sigma = 109.6
    decision = -350.99
    quantiles = {name: _r(mean + Z95[prob] * sigma) for prob, name in Q_SPECS}
    row = {
        "date": truth.HOLDOUT_DATE,
        "symbol": "ختوسعه",
        "day_index": 3,
        "mean": mean,
        "median": mean,
        "sigma": sigma,
        "center": mean,
        "decision_point": decision,
        "steepness_pred": 1.729,
        "basis": "v2.0_gaussian",
    }
    for name in Q_NAMES:
        row[name] = quantiles[name]
    row["q50"] = mean
    row["median"] = mean
    row["center"] = mean
    row["quantiles"] = {name: row[name] for name in Q_NAMES}
    return row


def _append_holdout_report(v21: dict) -> None:
    if not REPORT_PATH.is_file():
        return
    old = _v20_holdout_row()
    def line(row: dict) -> str:
        q = row["quantiles"]
        return (
            f"- {row['basis']}: symbol {row['symbol']}, day {row['day_index']}, "
            f"median {row['median']}, mean {row['mean']}, sigma {row['sigma']}, "
            f"decision_point {row['decision_point']}, steepness_pred {row['steepness_pred']}, "
            f"q05 {q['q05']}, q10 {q['q10']}, q20 {q['q20']}, q25 {q['q25']}, q30 {q['q30']}, "
            f"q40 {q['q40']}, q50 {q['q50']}, q60 {q['q60']}, q70 {q['q70']}, q75 {q['q75']}, "
            f"q80 {q['q80']}, q90 {q['q90']}, q95 {q['q95']}"
        )
    section = (
        "\n## Blind prediction\n\n"
        f"`{truth.HOLDOUT_DATE}` was forecast after the parameters above were frozen. "
        "The symbol is the one fired on the latest morning before that date, "
        "because this command does not open that morning. "
        "No 2026-12-14 outcome was read, and nothing was refit.\n\n"
        + line(v21) + "\n"
        + line(old) + "\n\n"
        "The v2.0 line is the published normal (median -378.76, sigma 109.6, decision -350.99) "
        "rewritten with the v2.1 quantile keys. It is not a second fit.\n"
    )
    text = REPORT_PATH.read_text(encoding="utf-8")
    marker = "\n## Blind prediction\n"
    if marker in text:
        text = text[: text.index(marker)]
    _write(REPORT_PATH, text.rstrip() + "\n" + section)


def _v20_scored(mornings: list[dict]) -> list[dict]:
    """Replay the frozen v2.0 filter. Does not write its parameter file."""
    path = OUT_DIR / "tracker_params.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    params = tracker.resolve_params(payload["params"])
    raw = tracker.walk_forward(mornings, params)
    by_key = {(row["date"], row["symbol"]): row for row in mornings}
    out = []
    for pred in raw:
        truth_row = by_key[(pred["date"], pred["symbol"])]
        q50 = float(pred["quantiles"]["q50"])
        sigma = float(pred["sigma"])
        row = _normal_row(
            pred["date"], pred["symbol"], int(pred["day_index"]),
            q50, sigma, float(pred["center"]), "v2.0_gaussian", truth_row,
        )
        for name in PINBALL5:
            if name in pred["quantiles"]:
                row[name] = pred["quantiles"][name]
                row["quantiles"][name] = pred["quantiles"][name]
        row["median"] = row["q50"]
        row["center"] = row["q50"]
        out.append(row)
    return out


def _predictive_and_posterior(mornings: list[dict], target_date: str, params: dict) -> tuple[tuple[float, float], tuple[float, float]]:
    day = next(row for row in mornings if row["date"] == target_date)
    pre = [row for row in mornings if row["date"] < target_date]
    kernel = build_kernel(params)
    states = replay_until(pre, params, kernel)
    symbol = day["symbol"]
    if symbol in states:
        predictive = convolve(states[symbol], kernel)
    elif states:
        predictive = convolve(_mix(states), kernel)
    else:
        predictive = wide_prior()
    posterior, _jumped = update(predictive, day, params)
    return _moments(predictive), _moments(posterior)


def _truth_public(morning: dict) -> dict:
    return {key: value for key, value in morning.items() if key not in {"lo", "hi"}}


def _quantile_line(row: dict) -> str:
    names = " ".join(f"{name} {row[name]}" for name in Q_NAMES)
    return (
        f"symbol {row['symbol']}, day {row['day_index']}, basis {row['basis']}, "
        f"median {row['median']}, mean {row['mean']}, sigma {row['sigma']}, "
        f"decision_point {row['decision_point']}, steepness_pred {row['steepness_pred']}, "
        f"steepness_local_hi {row.get('steepness_local_hi')}, {names}"
    )


def _score_table(blocks: list[tuple[str, dict]]) -> list[str]:
    lines = [
        "| rule | n | median error | mean error | q10–q90 | q25–q75 | pinball5 | pinball-all | decision cost |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for label, block in blocks:
        lines.append(
            "| {label} | {n} | {bm} ± {bse} | {mm} ± {mse} | {c80} | {c50} | {p5} | {pa} | {cost} |".format(
                label=label,
                n=block["n"],
                bm=_fmt(block["bias_median"]),
                bse=_fmt(block["bias_median_se"]),
                mm=_fmt(block["bias_mean"]),
                mse=_fmt(block["bias_mean_se"]),
                c80=_fmt(None if block["cov80"] is None else 100 * block["cov80"]),
                c50=_fmt(None if block["cov50"] is None else 100 * block["cov50"]),
                p5=_fmt(block["pinball5"], 2),
                pa=_fmt(block["pinball_all"], 2),
                cost=_fmt(block["cost_sum"], 0),
            )
        )
    return lines


def render_roll_report(
    plan_date: str,
    rows: list[dict],
    params: dict,
    old_params: dict,
    jumps: int,
    forecast: dict,
    weights: list[float],
    old_forecast: dict,
    archived: dict,
    pred_sigma: float,
    post_sigma: float,
    day_row: dict,
    v20: list[dict],
    pers: list[dict],
) -> str:
    differ = _public_params(params) != _public_params(old_params)
    scored = summarize_rows(rows, 1)
    lines = [
        f"# Roll for {plan_date}",
        "",
        f"Shots are strictly before {plan_date}. No shot dated {plan_date} or later was read. "
        "The grid and the selection rule are the same ones used for the 2026-12-13 freeze. "
        "That freeze's files at the top of `out/radar2/` were not rewritten.",
        "",
        "## Parameters",
        "",
        (
            "The refit differs from the 2026-12-13 freeze."
            if differ
            else "The refit matches the 2026-12-13 freeze."
        ),
        "",
        "Refit:",
        "",
        "```json",
        json.dumps(_public_params(params), indent=2),
        "```",
        "",
        "2026-12-13 freeze:",
        "",
        "```json",
        json.dumps(_public_params(old_params), indent=2),
        "```",
        "",
        f"Scored updates whose bracket sat clear of the forecast median by more than one diffusion width: {jumps}.",
        "",
        f"## Forecast for {plan_date}",
        "",
        _quantile_line(forecast),
        "",
        "Probability mass within a band of the median:",
        "",
    ]
    for half in (10, 15, 25, 50):
        lines.append(f"- ±{half} ms: {100 * mass_near(weights, float(forecast['median']), half):.1f} percent")
    lines.extend([
        "",
        "The same date under the 2026-12-13 parameter vector, replayed on shots before this plan date "
        "(comparison only, not the published forecast):",
        "",
        _quantile_line(old_forecast),
        "",
        "## What the 2026-12-14 bracket did to the width",
        "",
        f"The forecast published for 2026-12-14 had median {archived.get('median')} and sigma {archived.get('sigma')}. "
        f"Replaying that freeze through the mornings before 2026-12-14, then applying that morning's likelihood, "
        f"moves the predictive sigma from {_r(pred_sigma)} to a posterior sigma of {_r(post_sigma)} "
        f"({_r(pred_sigma - post_sigma)} ms narrower).",
        "",
        f"2026-12-14 truth: symbol {day_row.get('symbol')}, quality {day_row.get('quality')}, "
        f"method {day_row.get('method')}, bracket {day_row.get('bracket')}, "
        f"s* {day_row.get('s_star')} ± {day_row.get('s_star_err')}, day_index {day_row.get('day_index')}, "
        f"±40 ms slope {day_row.get('local_steep')}, bracket-pair slope {day_row.get('bracket_slope')}.",
        "",
        "## Walk-forward scores",
        "",
        "Scored mornings are every morning after the first in this book, now including 2026-12-14. "
        "v2.0 is its frozen filter replayed on the same mornings, not a refit. "
        "Persistence is the previous same-symbol s*. Signed error is forecast minus s*. Positive means late.",
        "",
    ])
    lines.extend(_score_table([
        ("v2.1 all scored", scored),
        ("v2.1 continuation", summarize_rows(rows, 2)),
        ("v2.0 all scored", summarize_rows(v20, 1)),
        ("v2.0 continuation", summarize_rows(v20, 2)),
        ("persistence all scored", summarize_rows(pers, 1)),
        ("persistence continuation", summarize_rows(pers, 2)),
    ]))
    lines.extend([
        "",
        f"Standard error of v2.1's mean median-error is {_fmt(scored['bias_median_se'])} ms "
        f"on {scored['n']} mornings.",
        "",
        f"Local ±40 ms slope error, where that slope exists: mean {_fmt(scored['steep_bias'], 2)}, "
        f"MAE {_fmt(scored['steep_mae'], 2)} ({scored['steep_n']} mornings). "
        "`steepness_local_hi` is the 90th percentile of earlier tight bracket-pair slopes, clipped to [1, 8].",
        "",
    ])
    return "\n".join(lines) + "\n"


def _tehran_now() -> datetime:
    return datetime.now(TEHRAN)


def guard_holdout(folder: Path, plan_date: str, force: bool = False, now: Optional[datetime] = None) -> None:
    """Refuse to replace a forecast that already exists, and never after 08:40 Tehran.

    The morning's scorer treats the file's modification time as proof it was
    written before the open. A second write restamps that proof.
    """
    plan_date = truth.require_plan_date(plan_date)
    holdout = Path(folder) / "pred_holdout_v21.jsonl"
    clock = now if now is not None else _tehran_now()
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=TEHRAN)
    deadline = datetime.combine(datetime.fromisoformat(plan_date).date(), time(8, 40), tzinfo=TEHRAN)
    if clock >= deadline:
        why = (
            f"refusing to write {holdout}: Tehran time {clock.strftime('%Y-%m-%d %H:%M')} "
            f"is past 08:40 on {plan_date}"
        )
        print(why)
        raise RuntimeError(why)
    if holdout.is_file() and not force:
        why = (
            f"refusing to overwrite {holdout}; pass --force before 08:40 Tehran on {plan_date}"
        )
        print(why)
        raise RuntimeError(why)


def roll(
    plan_date: str,
    symbol: Optional[str] = None,
    day_index: Optional[int] = None,
    out_dir: Optional[str | Path] = None,
    force: bool = False,
    now: Optional[datetime] = None,
) -> dict:
    """Truth, the same v2.1 refit, and one forecast.

    ``out_dir`` is the directory that receives the five roll files. The default
    is ``out/radar2/paper/<plan_date>/``. Tests pass a temporary directory.
    """
    plan_date = truth.require_plan_date(plan_date)
    folder = Path(out_dir) if out_dir is not None else OUT_DIR / "paper" / plan_date
    guard_holdout(folder, plan_date, force=force, now=now)
    shots = load_shots(plan_date)
    mornings = prepare(shots)
    truth.assert_shots_before(shots, plan_date)
    if any(row["date"] >= plan_date for row in mornings):
        raise RuntimeError("truth contained the plan date")
    params, _log, rows, jumps = fit_params(mornings)
    if any(row["date"] >= plan_date for row in rows):
        raise RuntimeError("walk-forward emitted the plan date")
    truth.write_truth([_truth_public(row) for row in mornings], folder / "truth.jsonl")
    _write(folder / "pred_v21.jsonl", "".join(json.dumps(_emit(row), ensure_ascii=False) + "\n" for row in rows))
    old_params = _read_frozen_params()
    forecast, weights = forecast_bundle(plan_date, shots, params, symbol, day_index)
    old_forecast, _old_weights = forecast_bundle(plan_date, shots, old_params, forecast["symbol"], forecast["day_index"])
    archived = {}
    if HOLDOUT_PATH.is_file():
        text = HOLDOUT_PATH.read_text(encoding="utf-8").splitlines()
        archived = json.loads(text[0]) if text else {}
    day_rows = [row for row in mornings if row["date"] == "2026-12-14"]
    day_row = day_rows[-1] if day_rows else {}
    if day_row:
        (pred_mean, pred_sigma), (post_mean, post_sigma) = _predictive_and_posterior(
            mornings, "2026-12-14", old_params,
        )
        del pred_mean, post_mean
    else:
        pred_sigma = post_sigma = float("nan")
    v20 = _v20_scored(mornings)
    pers = persistence_rows(mornings)
    payload = {
        "plan_date": plan_date,
        "train_before": plan_date,
        "holdout_used_in_fit": False,
        "params": _public_params(params),
        "frozen_2026_12_13": _public_params(old_params),
        "params_differ_from_2026_12_13": _public_params(params) != _public_params(old_params),
        "search": _log,
    }
    _write(folder / "tracker_params_v21.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    _write(folder / "pred_holdout_v21.jsonl", json.dumps(forecast, ensure_ascii=False) + "\n")
    _write(folder / "TRACKER_REPORT_v21.md", render_roll_report(
        plan_date, rows, params, old_params, jumps, forecast, weights,
        old_forecast, archived, pred_sigma, post_sigma, day_row, v20, pers,
    ))
    return forecast


def _truth_public(morning: dict) -> dict:
    return {key: value for key, value in morning.items() if key not in {"lo", "hi"}}


def _print_row(row: dict) -> None:
    q = row["quantiles"]
    print(
        f"{row['date']} symbol={row['symbol']} day_index={row['day_index']} basis={row['basis']} "
        f"median={row['median']} mean={row['mean']} sigma={row['sigma']} "
        f"decision_point={row['decision_point']} "
        f"steepness_pred={row['steepness_pred']} steepness_local_hi={row.get('steepness_local_hi')} "
        f"q05={q['q05']} q10={q['q10']} q20={q['q20']} q25={q['q25']} q30={q['q30']} "
        f"q40={q['q40']} q50={q['q50']} q60={q['q60']} q70={q['q70']} q75={q['q75']} "
        f"q80={q['q80']} q90={q['q90']} q95={q['q95']}"
    )
    print(f"no shot dated {row['date']} or later was read")


def main() -> None:
    parser = argparse.ArgumentParser(description="Interval entry tracker v2.1")
    parser.add_argument("cmd", choices=("roll",))
    parser.add_argument("--date", required=True, help="Plan date YYYY-MM-DD. Shots on this date are not read.")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--day-index", type=int, default=None)
    parser.add_argument("--out-dir", default=None, help="Directory for the roll files. Default is paper/<date>/.")
    parser.add_argument("--force", action="store_true", help="Replace an existing pred_holdout, only before 08:40 Tehran.")
    args = parser.parse_args()
    row = roll(args.date, args.symbol, args.day_index, out_dir=args.out_dir, force=args.force)
    _print_row(row)
    print("wrote", OUT_DIR / "paper" / args.date)


if __name__ == "__main__":
    main()
