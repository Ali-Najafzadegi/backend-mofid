"""Walk-forward tracker for the next morning's entry send.

For each symbol the latent entry ``s*`` is a local level::

    s*_d = s*_{d-1} + drift + noise

The morning's truth is a measurement with variance ``s_star_err**2``.
A symbol's first morning uses the cross-symbol distribution of the filter
states already in hand (one number per symbol), not that morning's shots.

The decision ``center`` may be a quantile of the predictive normal rather
than the mean. Firing early rejects the key and costs the account 340 ms.
Firing late only worsens queue rank. The quantile is chosen for that
asymmetry.

Every forecast is a function of mornings strictly before its date.
``predict`` drops rows with ``date >= target`` before it builds truth or
updates the filter, so deleting or editing those rows does not change the
returned line.

Hyper-parameters are chosen on mornings through 2026-12-13 only, then
frozen. The command ``predict --date 2026-12-14`` loads that file and does
not fit again. It does not read the hold-out truth.

Stdlib only, plus ``truth`` (which imports the existing offline curve).
No sockets, no broker, no credentials.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from datetime import date as Date
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import truth

OUT_DIR = truth.OUT_DIR
PRED_PATH = OUT_DIR / "pred.jsonl"
PARAMS_PATH = OUT_DIR / "tracker_params.json"
REPORT_PATH = OUT_DIR / "TRACKER_REPORT.md"

RANK_PER_MS = 22.0
INSURANCE_MS = 340.0
MISS_CAP = 10000.0
# Theil-Sen slopes over a 150 ms window mix the flat queue with the gate
# step, and one noisy morning can print a slope past the physical 3..6
# band. Cost uses the raw slope clipped into this interval. A non-positive
# slope is replaced by the default so a scatter-dominated window cannot
# turn the cost into a reward.
STEEP_FLOOR = 1.0
STEEP_CAP = 6.0
DEFAULT_STEEP = 2.5
# A later optional knob must cut total cost by this fraction to be kept.
# Innovation scale, day-1 prior scale, and the decision quantile define the
# model and are chosen by minimum cost. Everything else has to earn its way.
MARGIN = 0.08

# Standard normal quantiles used as the predictive shape and as the decision.
_Z = {
    0.10: -1.2815515655446004,
    0.25: -0.6744897501960817,
    0.50: 0.0,
    0.60: 0.2533471031357997,
    0.75: 0.6744897501960817,
    0.85: 1.0364333894937896,
    0.90: 1.2815515655446004,
}

PRED_KEYS = (
    "date",
    "symbol",
    "day_index",
    "center",
    "sigma",
    "quantiles",
    "steepness_pred",
    "basis",
)

DEFAULT_PARAMS = {
    "innov_std": 40.0,
    "drift": 0.0,
    "center_quantile": 0.50,
    "prior_std": 120.0,
    "day2_jump": 0.0,
    "gap_var_scale": False,
    "wait_coef": 0.0,
    "wait_ref": 400.0,
    "rank_coef": 0.0,
    "steep_coef": 0.0,
    "saturday_coef": 0.0,
    "prior_fallback": -300.0,
}

__all__ = (
    "DEFAULT_PARAMS",
    "entry_cost",
    "fit_params",
    "kalman_predict",
    "kalman_update",
    "norm_ppf",
    "predict",
    "walk_forward",
)


def norm_ppf(p: float) -> float:
    """Inverse standard normal cdf for the quantiles this model uses."""
    for key, z in _Z.items():
        if abs(float(p) - key) < 1e-9:
            return z
    raise ValueError(f"unsupported quantile {p}")


def resolve_params(params: Optional[dict]) -> dict:
    out = dict(DEFAULT_PARAMS)
    if params:
        for key, value in params.items():
            if key in DEFAULT_PARAMS:
                out[key] = value
    out["innov_std"] = float(out["innov_std"])
    out["drift"] = float(out["drift"])
    out["center_quantile"] = float(out["center_quantile"])
    out["prior_std"] = float(out["prior_std"])
    out["day2_jump"] = float(out["day2_jump"])
    out["gap_var_scale"] = bool(out["gap_var_scale"])
    out["wait_coef"] = float(out["wait_coef"])
    out["wait_ref"] = float(out["wait_ref"])
    out["rank_coef"] = float(out["rank_coef"])
    out["steep_coef"] = float(out["steep_coef"])
    out["saturday_coef"] = float(out["saturday_coef"])
    out["prior_fallback"] = float(out["prior_fallback"])
    norm_ppf(out["center_quantile"])
    if out["innov_std"] < 0.0 or out["prior_std"] <= 0.0:
        raise ValueError("innovation and prior scales must be non-negative, prior > 0")
    return out


def kalman_predict(mean: float, var: float, drift: float, innov_var: float) -> tuple[float, float]:
    """One local-level step. Variance grows by the innovation, mean by the drift."""
    return float(mean) + float(drift), max(1e-9, float(var) + float(innov_var))


def kalman_update(mean: float, var: float, measurement: float, meas_var: float) -> tuple[float, float]:
    """Gaussian update. ``meas_var`` is the variance of the truth error bar."""
    pred_var = max(1e-9, float(var))
    noise = max(1e-9, float(meas_var))
    gain = pred_var / (pred_var + noise)
    post = float(mean) + gain * (float(measurement) - float(mean))
    return post, (1.0 - gain) * pred_var


def entry_cost(center: float, s_star: float, s_star_err: float, steepness: Optional[float]) -> float:
    """Asymmetric rank cost of deciding ``center`` when the truth is ``s_star``.

    ``e = center - s_star``. Negative means the key would be sent early.
    Early by more than the truth error rejects the key: the account's next
    shot is 340 ms later, and the cost is ``22 * steepness * (340 + e)``,
    capped at 10000. If that retry is still early the cost is the cap.
    Otherwise the cost is ``22 * steepness * max(0, e)`` (late rank, or zero
    when the send is inside the truth error on the early side).
    """
    steep = _cost_steep(steepness)
    err = float(s_star_err)
    if err < 0.0:
        err = 0.0
    error = float(center) - float(s_star)
    if error < -err:
        raw = RANK_PER_MS * steep * (INSURANCE_MS + error)
        if raw <= 0.0:
            return MISS_CAP
        if raw > MISS_CAP:
            return MISS_CAP
        return raw
    return RANK_PER_MS * steep * max(0.0, error)


def _cost_steep(steepness: Optional[float]) -> float:
    if steepness is None:
        return DEFAULT_STEEP
    try:
        value = float(steepness)
    except (TypeError, ValueError):
        return DEFAULT_STEEP
    if not math.isfinite(value) or value <= 0.0:
        return DEFAULT_STEEP
    if value < STEEP_FLOOR:
        return STEEP_FLOOR
    if value > STEEP_CAP:
        return STEEP_CAP
    return value


def _r(value: float, nd: int = 2) -> float:
    return round(float(value), nd)


def _calendar_gap(prev: str, curr: str) -> int:
    return max(1, (Date.fromisoformat(curr) - Date.fromisoformat(prev)).days)


def _is_saturday(iso: str) -> bool:
    return Date.fromisoformat(iso).weekday() == 5


def _positive(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and float(value) > 0.0


def _steepness_pred(earlier: list[dict], symbol: str) -> float:
    own = [float(row["steepness"]) for row in earlier if row.get("symbol") == symbol and _positive(row.get("steepness"))]
    if own:
        return float(statistics.median(own))
    pool = [float(row["steepness"]) for row in earlier if _positive(row.get("steepness"))]
    if pool:
        return float(statistics.median(pool))
    return DEFAULT_STEEP


def _cross_prior(states: dict, params: dict) -> tuple[float, float]:
    """Equal weight per symbol already seen. Variance is at least ``prior_std**2``."""
    means = [float(state["m"]) for state in states.values()]
    if not means:
        sigma = float(params["prior_std"])
        return float(params["prior_fallback"]), sigma * sigma
    center = float(statistics.median(means))
    spread = float(statistics.pstdev(means)) if len(means) >= 2 else 0.0
    sigma = max(float(params["prior_std"]), spread)
    return center, sigma * sigma


def _blank_state(mean: float, var: float, row: dict) -> dict:
    return {
        "m": float(mean),
        "P": max(1e-9, float(var)),
        "last_date": row["date"],
        "last_wait": row.get("median_accept_wait"),
        "last_rank_floor": row.get("rank_floor"),
        "last_steep": row.get("steepness"),
        "day_index": int(row["day_index"]),
    }


def _apply_observation(state: Optional[dict], pred_mean: float, pred_var: float, row: dict) -> dict:
    """Posterior after this morning. An unusable morning keeps the forecast and lets time pass."""
    if row.get("quality") == "unusable" or row.get("s_star") is None or row.get("s_star_err") is None:
        return _blank_state(pred_mean, pred_var, row)
    meas_var = float(row["s_star_err"]) ** 2
    mean, var = kalman_update(pred_mean, pred_var, float(row["s_star"]), meas_var)
    return _blank_state(mean, var, row)


def forecast(states: dict, earlier: list[dict], date: str, symbol: str, day_index: int, params: dict) -> dict:
    """Predict ``date`` from ``earlier`` mornings and the states those mornings produced.

    ``earlier`` must all be strictly before ``date``. The current morning's
    send, stamp, rank, and wait are not arguments.
    """
    params = resolve_params(params)
    for row in earlier:
        if row["date"] >= date:
            raise RuntimeError(f"look-ahead: forecast for {date} saw {row['date']}")
    state = states.get(symbol)
    parts: list[str] = []
    wait_shift = 0.0
    rank_shift = 0.0
    steep_shift = 0.0
    sat_shift = 0.0
    if state is None:
        mean, var = _cross_prior(states, params)
        parts.append("day1_prior")
    else:
        gap = _calendar_gap(state["last_date"], date) if params["gap_var_scale"] else 1
        mean, var = kalman_predict(state["m"], state["P"], params["drift"], params["innov_std"] ** 2 * gap)
        if int(day_index) == 2 and params["day2_jump"] != 0.0:
            mean += params["day2_jump"]
            parts.append("day2_jump")
        else:
            parts.append("local_level")
        if params["wait_coef"] != 0.0 and _finite(state.get("last_wait")):
            wait_shift = params["wait_coef"] * (float(state["last_wait"]) - params["wait_ref"])
            mean += wait_shift
        if params["rank_coef"] != 0.0 and _finite(state.get("last_rank_floor")):
            rank_shift = params["rank_coef"] * (float(state["last_rank_floor"]) / 1000.0)
            mean += rank_shift
        if params["steep_coef"] != 0.0 and _finite(state.get("last_steep")):
            steep_shift = params["steep_coef"] * (float(state["last_steep"]) - DEFAULT_STEEP)
            mean += steep_shift
    if params["saturday_coef"] != 0.0 and _is_saturday(date):
        sat_shift = params["saturday_coef"]
        mean += sat_shift
    if abs(wait_shift) > 1e-12:
        parts.append("wait")
    if abs(rank_shift) > 1e-12:
        parts.append("rank")
    if abs(steep_shift) > 1e-12:
        parts.append("steep")
    if abs(sat_shift) > 1e-12:
        parts.append("sat")
    sigma = math.sqrt(max(var, 1e-9))
    z_center = norm_ppf(params["center_quantile"])
    quantiles = {}
    for prob, name in ((0.10, "q10"), (0.25, "q25"), (0.50, "q50"), (0.75, "q75"), (0.90, "q90")):
        quantiles[name] = _r(mean + norm_ppf(prob) * sigma)
    return {
        "date": date,
        "symbol": symbol,
        "day_index": int(day_index),
        "center": _r(mean + z_center * sigma),
        "sigma": _r(sigma),
        "quantiles": quantiles,
        "steepness_pred": _r(_steepness_pred(earlier, symbol), 3),
        "basis": "+".join(parts),
        "_mean": mean,
        "_var": var,
    }


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _seed_without_forecast(row: dict, params: dict) -> dict:
    """First morning in the whole book: there is no cross-symbol prior yet."""
    if row.get("s_star") is None or row.get("s_star_err") is None:
        return _blank_state(params["prior_fallback"], params["prior_std"] ** 2, row)
    noise = float(row["s_star_err"]) ** 2
    return _blank_state(float(row["s_star"]), noise, row)


def walk_forward(mornings: list[dict], params: Optional[dict] = None) -> list[dict]:
    """Predict each morning from the ones before it, then score it.

    The first morning has no earlier morning, so it only seeds the filter.
    Returned rows include scoring fields (``cost``, ``error``, ``s_star``)
    for the report. ``public_pred`` strips those before ``pred.jsonl``.
    """
    params = resolve_params(params)
    states: dict = {}
    scored: list[dict] = []
    for index, row in enumerate(mornings):
        earlier = mornings[:index]
        if index == 0:
            states[row["symbol"]] = _seed_without_forecast(row, params)
            continue
        pred = forecast(states, earlier, row["date"], row["symbol"], int(row["day_index"]), params)
        pred["s_star"] = row.get("s_star")
        pred["s_star_err"] = row.get("s_star_err")
        pred["quality"] = row.get("quality")
        pred["truth_steepness"] = row.get("steepness")
        if row.get("quality") != "unusable" and row.get("s_star") is not None and row.get("s_star_err") is not None:
            pred["error"] = _r(float(pred["center"]) - float(row["s_star"]))
            pred["cost"] = entry_cost(pred["center"], float(row["s_star"]), float(row["s_star_err"]), row.get("steepness"))
        else:
            pred["error"] = None
            pred["cost"] = None
        scored.append(pred)
        states[row["symbol"]] = _apply_observation(states.get(row["symbol"]), pred["_mean"], pred["_var"], row)
    return scored


def public_pred(row: dict) -> dict:
    quantiles = row["quantiles"]
    out = {
        "date": row["date"],
        "symbol": row["symbol"],
        "day_index": int(row["day_index"]),
        "center": row["center"],
        "sigma": row["sigma"],
        "quantiles": {name: quantiles[name] for name in ("q10", "q25", "q50", "q75", "q90")},
        "steepness_pred": row["steepness_pred"],
        "basis": row["basis"],
    }
    extra = set(out) - set(PRED_KEYS)
    missing = set(PRED_KEYS) - set(out)
    if extra or missing:
        raise RuntimeError(f"pred keys drifted: extra {extra} missing {missing}")
    return out


def predict(date: str, shots: list[dict], params: Optional[dict] = None, symbol: Optional[str] = None) -> dict:
    """Point forecast for ``date`` using only shots with an earlier date.

    Rows dated ``date`` or later are discarded before truth is built, so the
    output is unchanged if those rows are deleted or altered. When ``symbol``
    is omitted, the symbol is the latest one among the earlier mornings.
    """
    if not isinstance(date, str):
        raise TypeError("date must be YYYY-MM-DD")
    params = resolve_params(params)
    earlier_shots = [
        shot for shot in shots
        if isinstance(shot, dict) and isinstance(shot.get("date"), str) and shot["date"] < date
    ]
    mornings = truth.build_truth(earlier_shots)
    if any(row["date"] >= date for row in mornings):
        raise RuntimeError("truth builder kept a same-day or future morning")
    states: dict = {}
    for index, row in enumerate(mornings):
        if index == 0:
            states[row["symbol"]] = _seed_without_forecast(row, params)
            continue
        pred = forecast(states, mornings[:index], row["date"], row["symbol"], int(row["day_index"]), params)
        states[row["symbol"]] = _apply_observation(states.get(row["symbol"]), pred["_mean"], pred["_var"], row)
    if symbol is None:
        symbol = mornings[-1]["symbol"] if mornings else "UNKNOWN"
    previous = [row for row in mornings if row["symbol"] == symbol]
    day_index = int(previous[-1]["day_index"]) + 1 if previous else 1
    return public_pred(forecast(states, mornings, date, symbol, day_index, params))


def _total_cost(rows: list[dict]) -> float:
    return float(sum(row["cost"] for row in rows if row.get("cost") is not None))


def _baseline_centers(mornings: list[dict]) -> dict[str, dict[tuple[str, str], float]]:
    """Centers for the three reference rules, keyed by (date, symbol).

    Pure persistence has no value on a symbol's first morning. The fallback
    variant uses the cross-morning median there so the all-morning total is
    defined. Fixed ``-300`` and the expanding cross-morning median are
    defined on every morning after the first.
    """
    fixed: dict[tuple[str, str], float] = {}
    cross: dict[tuple[str, str], float] = {}
    persist: dict[tuple[str, str], float] = {}
    persist_fb: dict[tuple[str, str], float] = {}
    history: list[float] = []
    last_by_symbol: dict[str, float] = {}
    for index, row in enumerate(mornings):
        key = (row["date"], row["symbol"])
        if index == 0:
            if row.get("s_star") is not None:
                history.append(float(row["s_star"]))
                last_by_symbol[row["symbol"]] = float(row["s_star"])
            continue
        fixed[key] = -300.0
        if history:
            cross[key] = float(statistics.median(history))
        if row["symbol"] in last_by_symbol:
            persist[key] = last_by_symbol[row["symbol"]]
            persist_fb[key] = last_by_symbol[row["symbol"]]
        elif history:
            persist_fb[key] = float(statistics.median(history))
        if row.get("s_star") is not None:
            history.append(float(row["s_star"]))
            last_by_symbol[row["symbol"]] = float(row["s_star"])
    return {"fixed": fixed, "cross": cross, "persist": persist, "persist_fb": persist_fb}


def _score_center(row: dict, center: float) -> Optional[float]:
    if row.get("quality") == "unusable" or row.get("s_star") is None or row.get("s_star_err") is None:
        return None
    return entry_cost(center, float(row["s_star"]), float(row["s_star_err"]), row.get("steepness"))


def _coverage(rows: list[dict], low: str, high: str) -> Optional[float]:
    usable = [
        row for row in rows
        if row.get("s_star") is not None and row.get("quantiles")
    ]
    if not usable:
        return None
    inside = 0
    for row in usable:
        truth_s = float(row["s_star"])
        if row["quantiles"][low] <= truth_s <= row["quantiles"][high]:
            inside += 1
    return inside / len(usable)


def _clone(params: dict, **changes) -> dict:
    out = dict(params)
    out.update(changes)
    return out


def fit_params(mornings: list[dict]) -> tuple[dict, dict]:
    """Choose a small parameter set by walk-forward cost. Returns params and the search log.

    Innovation, day-1 prior width, and the decision quantile are the model.
    Drift, a day-2 jump, calendar-gap variance, and lagged covariates are
    kept only when they cut total cost by at least 8 percent.
    """
    if any(row["date"] > truth.TRAIN_UNTIL for row in mornings):
        raise RuntimeError("fit saw a morning after the training cutoff")

    def cost_of(candidate: dict) -> float:
        return _total_cost(walk_forward(mornings, candidate))

    base = resolve_params(DEFAULT_PARAMS)
    best_cost = None
    best = base
    grid_notes = []
    for innov in (20.0, 40.0, 80.0, 160.0):
        for prior in (80.0, 120.0, 200.0):
            for quantile in (0.50, 0.60, 0.75, 0.90):
                candidate = _clone(base, innov_std=innov, prior_std=prior, center_quantile=quantile)
                value = cost_of(candidate)
                grid_notes.append({
                    "innov_std": innov,
                    "prior_std": prior,
                    "center_quantile": quantile,
                    "cost": round(value, 1),
                })
                if best_cost is None or value < best_cost - 1e-6 or (
                    abs(value - best_cost) <= 1e-6 and _simpler(candidate, best)
                ):
                    best_cost = value
                    best = candidate

    search = [{"step": "base_grid", "kept": True, "cost": round(best_cost, 1), "params": _public_params(best)}]
    best, best_cost = _maybe_keep(mornings, best, best_cost, "drift", (-10.0, -5.0, 5.0, 10.0), "drift", search)
    best, best_cost = _maybe_keep(mornings, best, best_cost, "day2_jump", (-60.0, -30.0, 30.0, 60.0), "day2_jump", search)
    gap_cost = cost_of(_clone(best, gap_var_scale=True))
    kept_gap = gap_cost < best_cost * (1.0 - MARGIN)
    search.append({
        "step": "gap_var_scale",
        "tried": True,
        "cost": round(gap_cost, 1),
        "base_cost": round(best_cost, 1),
        "kept": kept_gap,
    })
    if kept_gap:
        best = _clone(best, gap_var_scale=True)
        best_cost = gap_cost
    best, best_cost = _maybe_keep(mornings, best, best_cost, "wait_coef", (-0.4, -0.2, 0.2), "wait_coef", search)
    best, best_cost = _maybe_keep(mornings, best, best_cost, "rank_coef", (-30.0, -15.0, 15.0), "rank_coef", search)
    best, best_cost = _maybe_keep(mornings, best, best_cost, "steep_coef", (-20.0, -10.0, 10.0), "steep_coef", search)
    best, best_cost = _maybe_keep(mornings, best, best_cost, "saturday_coef", (-25.0, 25.0), "saturday_coef", search)

    chosen = resolve_params(best)
    log = {
        "margin": MARGIN,
        "base_grid_winner_cost": round(best_cost if search[-1]["step"] == "base_grid" else search[0]["cost"], 1),
        "steps": search,
        "grid_size": len(grid_notes),
        "final_cost": round(cost_of(chosen), 1),
    }
    # The final_cost is recomputed so a kept step cannot drift from the stored params.
    log["base_grid_winner_cost"] = search[0]["cost"]
    return chosen, log


def _simpler(candidate: dict, incumbent: dict) -> bool:
    """Tie break: smaller innovation, then a quantile closer to one half, then a smaller prior."""
    return (
        candidate["innov_std"],
        abs(candidate["center_quantile"] - 0.5),
        candidate["prior_std"],
    ) < (
        incumbent["innov_std"],
        abs(incumbent["center_quantile"] - 0.5),
        incumbent["prior_std"],
    )


def _maybe_keep(mornings, best, best_cost, step, values, field, search):
    best_try = None
    best_try_cost = None
    for value in values:
        candidate = dict(best)
        candidate[field] = value
        cost = _total_cost(walk_forward(mornings, candidate))
        if best_try_cost is None or cost < best_try_cost:
            best_try_cost = cost
            best_try = value
    kept = best_try_cost is not None and best_try_cost < best_cost * (1.0 - MARGIN)
    search.append({
        "step": step,
        "tried": list(values),
        "best_value": best_try,
        "cost": None if best_try_cost is None else round(best_try_cost, 1),
        "base_cost": round(best_cost, 1),
        "kept": kept,
    })
    if kept:
        updated = dict(best)
        updated[field] = best_try
        return updated, best_try_cost
    return best, best_cost


def _public_params(params: dict) -> dict:
    out = {}
    for key in DEFAULT_PARAMS:
        value = params[key]
        if isinstance(value, float):
            out[key] = round(value, 4)
        else:
            out[key] = value
    return out


def _is_reject(center: float, s_star: float, s_star_err: float) -> bool:
    """True when the decision is early by more than the truth error bar."""
    return float(center) - float(s_star) < -float(s_star_err)


def _baseline_total(mornings: list[dict], centers: dict[tuple[str, str], float], day_index_min: int = 1) -> dict:
    costs = []
    rejects = 0
    for row in mornings:
        if int(row["day_index"]) < day_index_min:
            continue
        center = centers.get((row["date"], row["symbol"]))
        if center is None:
            continue
        cost = _score_center(row, center)
        if cost is None or row.get("s_star") is None or row.get("s_star_err") is None:
            continue
        costs.append(cost)
        if _is_reject(center, float(row["s_star"]), float(row["s_star_err"])):
            rejects += 1
    total = float(sum(costs))
    return {
        "n": len(costs),
        "total": round(total, 1),
        "mean": None if not costs else round(total / len(costs), 1),
        "n_reject": rejects,
    }


def _tracker_total(rows: list[dict], day_index_min: int = 1) -> dict:
    costs = []
    rejects = 0
    for row in rows:
        if int(row["day_index"]) < day_index_min or row.get("cost") is None:
            continue
        if row.get("s_star") is None or row.get("s_star_err") is None:
            continue
        costs.append(float(row["cost"]))
        if _is_reject(row["center"], float(row["s_star"]), float(row["s_star_err"])):
            rejects += 1
    total = float(sum(costs))
    return {
        "n": len(costs),
        "total": round(total, 1),
        "mean": None if not costs else round(total / len(costs), 1),
        "n_reject": rejects,
    }


def _fmt(value: object, nd: int = 1) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.{nd}f}"
    return str(value)


def render_report(mornings: list[dict], rows: list[dict], params: dict, search: dict, baselines: dict) -> str:
    cont_tracker = baselines["tracker_continuation"]
    cont_persist = baselines["persistence_continuation"]
    if cont_persist["total"] <= 0:
        verdict = "Pure persistence has no positive cost on continuation mornings, so the comparison is empty."
    else:
        lift = (cont_persist["total"] - cont_tracker["total"]) / cont_persist["total"]
        if lift < 0:
            verdict = (
                f"The tracker does not beat pure persistence on continuation mornings "
                f"({cont_tracker['total']:.0f} vs {cont_persist['total']:.0f})."
            )
        elif lift < 0.05:
            verdict = (
                f"The tracker beats pure persistence on continuation mornings by a thin margin "
                f"({cont_tracker['total']:.0f} vs {cont_persist['total']:.0f}, {100 * lift:.1f} percent). "
                f"With {cont_tracker['n']} mornings that edge can be the hyperparameter search fitting noise."
            )
        else:
            verdict = (
                f"The tracker beats pure persistence on continuation mornings "
                f"({cont_tracker['total']:.0f} vs {cont_persist['total']:.0f}, {100 * lift:.1f} percent lower cost)."
            )

    cov80 = _coverage(rows, "q10", "q90")
    cov50 = _coverage(rows, "q25", "q75")
    lines = [
        "# Entry tracker",
        "",
        "Walk-forward predictions for mornings through 2026-12-13. "
        "Each row uses only earlier mornings. The morning of 2026-12-14 was not loaded and was not used to choose parameters.",
        "",
        verdict,
        "",
        "## Cost",
        "",
        "Reward is the negative of cost. "
        "`e = center - s*`. "
        f"If `e < -s*_err` the key is rejected and cost = min({MISS_CAP:.0f}, 22 * steepness * (340 + e)), "
        "or the cap when the +340 ms retry is still early. "
        "Otherwise cost = 22 * steepness * max(0, e). "
        f"Steepness enters the cost clipped to [{STEEP_FLOOR:.0f}, {STEEP_CAP:.0f}]; "
        f"a missing or non-positive slope uses {DEFAULT_STEEP}. "
        "The truth file stores the unclipped Theil-Sen slope.",
        "",
        "The decision center is a quantile of the predictive normal. "
        "The filter itself updates on the predictive mean (`q50`), not on that decision quantile. "
        "`sigma` is the predictive standard deviation of `s*`.",
        "",
        "## Walk-forward",
        "",
        "| date | symbol | day | truth s* | center ± sigma | error | cost | basis |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        if row.get("s_star") is None:
            truth_text = ""
        else:
            truth_text = f"{_fmt(row['s_star'])} ± {_fmt(row['s_star_err'])}"
        lines.append(
            "| {date} | {symbol} | {day} | {truth} | {center} ± {sigma} | {error} | {cost} | {basis} |".format(
                date=row["date"],
                symbol=row["symbol"],
                day=row["day_index"],
                truth=truth_text,
                center=_fmt(row["center"]),
                sigma=_fmt(row["sigma"]),
                error=_fmt(row.get("error")),
                cost=_fmt(row.get("cost"), 0),
                basis=row["basis"],
            )
        )
    lines.extend([
        "",
        "Error is `center - s*`. Negative means the decision was early. "
        "The earliest morning in the book only seeds that symbol's level and is not scored.",
        "",
        "## Totals",
        "",
        "| rule | mornings | total cost | mean | rejects |",
        "| --- | --- | --- | --- | --- |",
    ])
    for label, block in (
        ("tracker, all scored mornings", baselines["tracker_all"]),
        ("tracker, continuation only (day_index ≥ 2)", baselines["tracker_continuation"]),
        ("fixed −300", baselines["fixed"]),
        ("expanding cross-morning median", baselines["cross"]),
        ("pure persistence (continuation only)", baselines["persistence_continuation"]),
        ("persistence, day 1 falls back to the cross median", baselines["persistence_fallback"]),
    ):
        lines.append(
            f"| {label} | {block['n']} | {block['total']:.0f} | {block['mean']:.0f} | {block['n_reject']} |"
        )
    lines.extend([
        "",
        "A reject is a decision earlier than `s*` by more than `s*_err`: the key would be class 11000. "
        "Late cost is not capped, so a large late number is a rank bill, not a reject.",
        "",
        "## Calibration",
        "",
        f"Share of scored mornings whose truth `s*` falls inside the predictive band: "
        f"q10–q90 = {_fmt(None if cov80 is None else 100 * cov80, 1)} percent "
        f"(a calibrated normal puts 80 percent there), "
        f"q25–q75 = {_fmt(None if cov50 is None else 100 * cov50, 1)} percent "
        f"(a calibrated normal puts 50 percent there). "
        f"Counted mornings: {sum(1 for row in rows if row.get('s_star') is not None)}.",
        "",
        "These bands are around the predictive mean. The decision center is the chosen quantile of the same normal, so it sits off `q50` when that quantile is not one half.",
        "",
        "## What was kept",
        "",
        "```json",
        json.dumps(_public_params(params), indent=2),
        "```",
        "",
        f"The base grid ({search['grid_size']} cells: innovation 20/40/80/160, prior width 80/120/200, quantile 0.50/0.60/0.75/0.90) "
        f"was scored by total walk-forward cost. Winner cost {search['base_grid_winner_cost']}. "
        f"Later knobs were kept only when they cut that cost by at least {100 * search['margin']:.0f} percent.",
        "",
        "| step | best try | its cost | cost without it | kept |",
        "| --- | --- | --- | --- | --- |",
    ])
    for step in search["steps"]:
        if step["step"] == "base_grid":
            lines.append(f"| base grid | see frozen parameters | {step['cost']:.0f} |  | yes |")
            continue
        tried = step.get("best_value", step.get("tried"))
        lines.append(
            f"| {step['step']} | {tried} | {step['cost']:.0f} | {step['base_cost']:.0f} | "
            f"{'yes' if step['kept'] else 'no'} |"
        )
    rejected = [step["step"] for step in search["steps"] if step["step"] != "base_grid" and not step["kept"]]
    kept = [step["step"] for step in search["steps"] if step["step"] != "base_grid" and step["kept"]]
    plain = {
        "drift": "a non-zero drift",
        "day2_jump": "a day-1 to day-2 jump",
        "gap_var_scale": "scaling innovation by the calendar gap",
        "wait_coef": "yesterday's accept wait",
        "rank_coef": "yesterday's rank floor",
        "steep_coef": "yesterday's steepness",
        "saturday_coef": "a Saturday shift",
    }
    rejected_plain = [plain.get(name, name) for name in rejected]
    kept_plain = [plain.get(name, name) for name in kept]
    saturday = next((step for step in search["steps"] if step["step"] == "saturday_coef"), None)
    rank = next((step for step in search["steps"] if step["step"] == "rank_coef"), None)
    extra = []
    if saturday is not None and saturday["kept"]:
        extra.append(
            "The Saturday shift was kept because it cleared the margin. "
            "Four of the five Saturdays in this book are also a symbol's first morning, "
            "so the shift is entangled with the day-1 prior and should be treated as fragile."
        )
        bare = baselines.get("tracker_continuation_no_saturday")
        if bare is not None:
            extra.append(
                f"Continuation cost with the shift removed is {bare['total']:.0f}, "
                f"against pure persistence at {baselines['persistence_continuation']['total']:.0f}."
            )
    if rank is not None and not rank["kept"]:
        extra.append(
            f"Yesterday's rank floor, at its best try {rank['best_value']}, "
            f"reached cost {rank['cost']:.0f} against {rank['base_cost']:.0f} and stayed under the margin."
        )
    lines.extend([
        "",
        (
            "Nothing beyond the base grid cleared the margin."
            if not kept_plain
            else "Kept beyond the base grid: " + ", ".join(kept_plain) + "."
        ),
        (
            "Tried and not kept: " + ", ".join(rejected_plain) + "."
            if rejected_plain
            else "Every optional knob cleared the margin."
        ),
        " ".join(extra),
        "",
        "The same walk-forward path is both the selection set and the reported score. "
        "Persistence, the fixed send, and the expanding median have no fitted parameters, so the comparison with them is the check on the search.",
        "",
        "## Measurement notes",
        "",
        f"A send bracket of at most {truth.TIGHT_WIDTH_MS:.0f} ms is `tight` and `s*` is interpolated inside that bracket. "
        "A wider bracket is `loose`: `s*` is the monotone curve (isotonic stamps, no 30 ms rolling median) solved at the gate, "
        "and `s*_err` is half the bracket width, at least 5 ms. "
        "Wide mornings therefore pull the filter only weakly. "
        "The gate used on a wide morning is the median midpoint of earlier mornings whose reject/accept stamp gap was at most 30 ms "
        f"(80 ms when none exist yet), clipped to that morning's stamp interval.",
        "",
        "Same-morning probes are not in the forecast. The state is the symbol's own earlier entry points, "
        "plus a day-1 prior taken from the other symbols' filter means.",
        "",
    ])
    return "\n".join(lines)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _write_json(path: Path, payload: dict) -> None:
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    _write_text(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _training_mornings() -> list[dict]:
    shots = truth.load_shots(truth.TRAIN_UNTIL)
    mornings = truth.build_truth(shots)
    if any(row["date"] >= truth.HOLDOUT_DATE for row in mornings):
        raise RuntimeError("training truth contains the hold-out date")
    return mornings


def fit_and_write() -> dict:
    mornings = _training_mornings()
    params, search = fit_params(mornings)
    rows = walk_forward(mornings, params)
    if any(row["date"] >= truth.HOLDOUT_DATE for row in rows):
        raise RuntimeError("walk-forward emitted the hold-out date")
    centers = _baseline_centers(mornings)
    baselines = {
        "tracker_all": _tracker_total(rows, 1),
        "tracker_continuation": _tracker_total(rows, 2),
        "fixed": _baseline_total(mornings, centers["fixed"], 1),
        "cross": _baseline_total(mornings, centers["cross"], 1),
        "persistence_continuation": _baseline_total(mornings, centers["persist"], 2),
        "persistence_fallback": _baseline_total(mornings, centers["persist_fb"], 1),
    }
    if float(params["saturday_coef"]) != 0.0:
        bare = dict(params)
        bare["saturday_coef"] = 0.0
        baselines["tracker_continuation_no_saturday"] = _tracker_total(walk_forward(mornings, bare), 2)
    payload = {
        "train_until": truth.TRAIN_UNTIL,
        "holdout_date": truth.HOLDOUT_DATE,
        "holdout_used_in_fit": False,
        "params": _public_params(params),
        "search": search,
        "baselines": baselines,
        "calibration": {
            "q10_q90": _coverage(rows, "q10", "q90"),
            "q25_q75": _coverage(rows, "q25", "q75"),
        },
    }
    _write_json(PARAMS_PATH, payload)
    _write_jsonl(PRED_PATH, [public_pred(row) for row in rows])
    _write_text(REPORT_PATH, render_report(mornings, rows, params, search, baselines))
    return payload


def _load_frozen() -> dict:
    if not PARAMS_PATH.is_file():
        raise RuntimeError(f"missing frozen parameters at {PARAMS_PATH}; run tracker.py fit first")
    payload = json.loads(PARAMS_PATH.read_text(encoding="utf-8"))
    if payload.get("holdout_used_in_fit"):
        raise RuntimeError("frozen file says the hold-out was used in the fit")
    if payload.get("train_until") != truth.TRAIN_UNTIL:
        raise RuntimeError("frozen file was not trained through the agreed cutoff")
    return resolve_params(payload["params"])


def predict_frozen(date: str, symbol: Optional[str] = None) -> dict:
    """Load shots only through 2026-12-13 and apply the frozen parameters. Does not fit."""
    if date > truth.HOLDOUT_DATE:
        raise RuntimeError(f"refusing to predict past the hold-out protocol for {date}")
    params = _load_frozen()
    # The loader itself rejects a window past 2026-12-13. Predicting the
    # hold-out date therefore cannot see that morning's shots.
    shots = truth.load_shots(truth.TRAIN_UNTIL)
    return predict(date, shots, params, symbol)


def _print_prediction(row: dict) -> None:
    q = row["quantiles"]
    print(
        f"{row['date']} symbol={row['symbol']} day_index={row['day_index']} basis={row['basis']} "
        f"center={row['center']} sigma={row['sigma']} "
        f"q10={q['q10']} q25={q['q25']} q50={q['q50']} q75={q['q75']} q90={q['q90']} "
        f"steepness_pred={row['steepness_pred']}"
    )
    print(
        "symbol is the latest morning before this date; "
        "hold-out truth was not loaded and parameters were not changed"
    )


def _note_blind_prediction(row: dict) -> None:
    """Record the frozen forecast in the report. Does not read truth or refit.

    ``pred.jsonl`` stays the walk-forward book (mornings through 2026-12-13)
    so a join on those mornings does not pick up an unscored date.
    """
    if not REPORT_PATH.is_file():
        return
    q = row["quantiles"]
    section = (
        "\n## Blind prediction\n\n"
        f"`{row['date']}` was forecast after the parameters above were frozen. "
        "The symbol is whichever symbol was fired on the latest morning strictly before that date, "
        "because this command does not open that morning's book. "
        "Truth for the date was not loaded, and nothing was refit.\n\n"
        f"- symbol: {row['symbol']}\n"
        f"- day_index: {row['day_index']}\n"
        f"- basis: {row['basis']}\n"
        f"- center: {row['center']}\n"
        f"- sigma: {row['sigma']}\n"
        f"- q10: {q['q10']}\n"
        f"- q25: {q['q25']}\n"
        f"- q50: {q['q50']}\n"
        f"- q75: {q['q75']}\n"
        f"- q90: {q['q90']}\n"
        f"- steepness_pred: {row['steepness_pred']}\n"
    )
    text = REPORT_PATH.read_text(encoding="utf-8")
    marker = "\n## Blind prediction\n"
    if marker in text:
        text = text[: text.index(marker)]
    _write_text(REPORT_PATH, text.rstrip() + "\n" + section)


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-forward entry-point tracker")
    parser.add_argument("cmd", nargs="?", default="fit", choices=("fit", "predict"))
    parser.add_argument("--date", default=None)
    parser.add_argument("--symbol", default=None)
    args = parser.parse_args()
    if args.cmd == "predict":
        if not args.date:
            raise SystemExit("predict requires --date YYYY-MM-DD")
        row = predict_frozen(args.date, args.symbol)
        _print_prediction(row)
        if args.date == truth.HOLDOUT_DATE:
            _note_blind_prediction(row)
        return
    payload = fit_and_write()
    base = payload["baselines"]
    print(
        "fit",
        "tracker", base["tracker_all"]["total"],
        "persist", base["persistence_continuation"]["total"],
        "fixed", base["fixed"]["total"],
        "median", base["cross"]["total"],
    )
    print("wrote", PARAMS_PATH)


if __name__ == "__main__":
    main()
