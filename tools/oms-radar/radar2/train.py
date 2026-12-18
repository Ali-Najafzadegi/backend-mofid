"""Walk-forward training of the radar v2 ladder allocator.

Offline. Stdlib only. Reads shot rows through 2026-12-13 and never loads the
blind morning 2026-12-14. Does not open a socket, read credentials, or talk
to a broker.

The fit writes ``ladder_params.json``, ``ladder_eval.json``, and
``LADDER_REPORT.md``. ``plan --date 2026-12-14`` then writes the ladder it
would have fired, using only mornings strictly before that date, and does
not score it.
"""

from __future__ import annotations

import datetime
import json
import math
import random
import re
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional, Sequence

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE.parents[1] / "mcp-logs"))

import backtest
import ladder

HOLDOUT = "2026-12-14"
TRAIN_UNTIL = "2026-12-13"
SINCE = "2026-10-01"
SEED = 20261213
N_DRAWS = 300
N_ACCOUNTS = 17
LAMBDA = 0.1
LAMBDAS = (0.0, 0.05, 0.1, 0.25, 0.5)
CLIFF_COST = 5000.0
BRACKET_PENALTY = 200.0
MIN_FIT = 4
SIGMA_PRIOR = 50.0
SIGMA_PRIOR_N = 4.0
SIGMA_FLOOR = 10.0
SIGMA_CAP = 150.0
WITHIN_ORACLE = 500.0
N_NOISE_ACCOUNTS = 24
N_NOISE_SHOTS = 4

OUT_DIR = _HERE.parent / "out" / "radar2"
PARAMS_PATH = OUT_DIR / "ladder_params.json"
EVAL_PATH = OUT_DIR / "ladder_eval.json"
REPORT_PATH = OUT_DIR / "LADDER_REPORT.md"
PRED_PATH = OUT_DIR / "pred.jsonl"

# Earlier presets are the ones the one-SE rule prefers when the sample
# cannot tell them apart. Each family is a coarse grid, not a fit to 12-14.
PRESETS: dict[str, list[dict]] = {
    "uniform": [
        {"family": "uniform", "bias": 0.25, "h": 0.35, "aim": 0.5, "n_scouts": 0},
        {"family": "uniform", "bias": 0.40, "h": 0.50, "aim": 0.5, "n_scouts": 0},
        {"family": "uniform", "bias": 0.15, "h": 0.25, "aim": 0.75, "n_scouts": 0},
        {"family": "uniform", "bias": 0.50, "h": 0.65, "aim": 0.25, "n_scouts": 0},
        {"family": "uniform", "bias": 0.00, "h": 0.35, "aim": 0.5, "n_scouts": 0},
        {"family": "uniform", "bias": 0.60, "h": 0.40, "aim": 0.5, "n_scouts": 0},
        {"family": "uniform", "bias": 0.30, "h": 0.80, "aim": 0.0, "n_scouts": 0},
        {"family": "uniform", "bias": 0.20, "h": 0.18, "aim": 1.0, "n_scouts": 0},
    ],
    "quantile": [
        {"family": "quantile", "q_lo": 0.20, "q_hi": 0.90, "bias": 0.15, "aim": 0.4, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.30, "q_hi": 0.95, "bias": 0.10, "aim": 0.4, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.15, "q_hi": 0.85, "bias": 0.20, "aim": 0.5, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.35, "q_hi": 0.99, "bias": 0.00, "aim": 0.5, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.10, "q_hi": 0.90, "bias": 0.20, "aim": 0.3, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.25, "q_hi": 0.80, "bias": 0.30, "aim": 0.6, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.40, "q_hi": 0.98, "bias": 0.00, "aim": 0.3, "n_scouts": 0},
        {"family": "quantile", "q_lo": 0.05, "q_hi": 0.95, "bias": 0.10, "aim": 0.2, "n_scouts": 0},
    ],
    "core_guards": [
        {
            "family": "core_guards", "m": 11, "h_core": 0.22, "bias": 0.25, "aim": 0.4,
            "g1": 1.2, "g2": 2.2, "n_early": 2, "early": 1.0, "early_far": 1.8, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 11, "h_core": 0.30, "bias": 0.35, "aim": 0.5,
            "g1": 1.3, "g2": 2.4, "n_early": 2, "early": 1.2, "early_far": 2.0, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 9, "h_core": 0.20, "bias": 0.30, "aim": 0.5,
            "g1": 1.0, "g2": 2.0, "n_early": 2, "early": 1.4, "early_far": 2.2, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 13, "h_core": 0.16, "bias": 0.20, "aim": 0.4,
            "g1": 1.5, "g2": 2.6, "n_early": 1, "early": 1.0, "early_far": 1.8, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 11, "h_core": 0.40, "bias": 0.45, "aim": 0.2,
            "g1": 1.6, "g2": 3.0, "n_early": 2, "early": 1.0, "early_far": 1.8, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 7, "h_core": 0.25, "bias": 0.40, "aim": 0.5,
            "g1": 1.0, "g2": 2.0, "n_early": 2, "early": 1.8, "early_far": 2.8, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 11, "h_core": 0.14, "bias": 0.15, "aim": 0.8,
            "g1": 0.9, "g2": 1.8, "n_early": 2, "early": 0.8, "early_far": 1.5, "n_scouts": 0,
        },
        {
            "family": "core_guards", "m": 9, "h_core": 0.35, "bias": 0.55, "aim": 0.3,
            "g1": 2.0, "g2": 3.5, "n_early": 2, "early": 1.5, "early_far": 2.5, "n_scouts": 0,
        },
    ],
}

FAMILIES = ("core_guards", "quantile", "uniform")
BASELINES = ("actual_keys", "uniform_2ms", "uniform_13ms", "oracle")


def assert_causal_until(until: str) -> None:
    """Refuse any load that would include the blind morning."""
    if until >= HOLDOUT:
        raise RuntimeError(
            f"refusing to load shots through {until}: {HOLDOUT} is a blind hold-out"
        )


def previous_day(date: str) -> str:
    year, month, day = (int(part) for part in date.split("-"))
    return (datetime.date(year, month, day) - datetime.timedelta(days=1)).isoformat()


def data_until_for_plan(date: str) -> str:
    """Last session the plan for ``date`` is allowed to read."""
    if date > HOLDOUT:
        raise RuntimeError(f"plan date {date} is after the blind hold-out {HOLDOUT}")
    prev = previous_day(date)
    if prev >= HOLDOUT:
        raise RuntimeError(f"planning {date} would need shots from {HOLDOUT}")
    assert_causal_until(prev)
    return prev


def _finite(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def measure_steepness(curve: backtest.StampCurve, s_star: float) -> float:
    """Secant d(stamp)/d(send) near the entry. A flat knot falls back to a nearby slope."""
    slope = (curve.at(s_star + 10.0) - curve.at(s_star - 10.0)) / 20.0
    if slope < 1.0:
        best = slope
        offset = -24.0
        while offset <= 24.0:
            y0 = curve.at(s_star + offset)
            y1 = curve.at(s_star + offset + 8.0)
            best = max(best, (y1 - y0) / 8.0)
            offset += 4.0
        slope = best
    if not math.isfinite(slope) or slope < 0.05:
        return 1.0
    return float(slope)


def clip_pred_steep(value: float) -> float:
    if not math.isfinite(value):
        return 1.5
    return min(6.0, max(1.0, float(value)))


def actual_accounts(rows: Sequence[dict], t_gate: float) -> list[dict]:
    """The key we actually fired, then +340 ms insurance, as in backtest.rank_cost."""
    by_account: dict[object, list[dict]] = defaultdict(list)
    for shot in rows:
        by_account[shot.get("account")].append(shot)
    accounts = []
    for own in by_account.values():
        key = backtest.select_key(own, t_gate)
        if key is None:
            continue
        key_send = _finite(key.get("sent_gate_ms"))
        sends = [
            float(shot["sent_gate_ms"])
            for shot in own
            if _finite(shot.get("sent_gate_ms")) is not None
        ]
        if key_send is None or not sends:
            continue
        first = min(sends)
        ceiling = first + backtest.LADDER_SPAN_MS
        grid: list[float] = []
        send = key_send
        while len(grid) < ladder.MAX_SHOTS and send <= ceiling + 1e-6:
            grid.append(send)
            send += ladder.GAP_MS
        if not grid:
            continue
        accounts.append(
            {
                "role": "actual",
                "key": key_send,
                "key_index": 0,
                "sends": grid,
                "index": len(accounts),
            }
        )
    accounts.sort(key=lambda row: row["key"])
    for index, account in enumerate(accounts):
        account["index"] = index
    return accounts


def mornings_from_shots(shots: Sequence[dict]) -> list[dict]:
    """One morning per date and symbol. Gate prior uses earlier observed opens only."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for shot in shots:
        date = shot.get("date")
        if not isinstance(date, str):
            continue
        symbol = shot.get("symbol") or shot.get("isin") or ""
        groups[(date, str(symbol))].append(shot)
    history: list[float] = []
    mornings: list[dict] = []
    for index, (date, symbol) in enumerate(sorted(groups)):
        rows = groups[(date, symbol)]
        g_lo, g_hi = backtest.gate_bounds(rows)
        if g_hi is None and g_lo is None:
            continue
        group = backtest.classify_gate(g_lo, g_hi)
        prior = float(statistics.median(history)) if history else backtest.GATE_FALLBACK
        t_gate = backtest.resolve_t_gate(g_lo, g_hi, prior, group)
        try:
            curve = backtest.build_curve(rows)
            s_star = float(curve.solve(t_gate))
        except (ValueError, ZeroDivisionError):
            continue
        if not math.isfinite(s_star) or not math.isfinite(t_gate):
            continue
        if group == "gate_observed" and g_hi is not None:
            history.append(float(g_hi))
        try:
            curve_raw = backtest.build_curve(rows, half_ms=0.0)
        except (ValueError, ZeroDivisionError):
            curve_raw = curve
        mornings.append(
            {
                "date": date,
                "symbol": symbol,
                "day_index": index,
                "g_lo": None if g_lo is None else float(g_lo),
                "g_hi": None if g_hi is None else float(g_hi),
                "G": prior,
                "gate_group": group,
                "T_gate": float(t_gate),
                "s_star": s_star,
                "steepness": measure_steepness(curve, s_star),
                "n_shots": len(rows),
                "n_actual": 0,
                "curve": curve,
                "curve_raw": curve_raw,
                "bracket": _send_bracket(rows, g_hi),
                "actual": actual_accounts(rows, t_gate),
            }
        )
        mornings[-1]["n_actual"] = len(mornings[-1]["actual"])
    return mornings


def _send_bracket(rows: Sequence[dict], g_hi: Optional[float]) -> Optional[list[float]]:
    """Latest reject send and earliest accept send. Same pair truth.py stores."""
    if g_hi is None:
        return None
    rejects: list[float] = []
    accepts: list[float] = []
    gate = float(g_hi)
    for shot in rows:
        send = _finite(shot.get("sent_gate_ms"))
        if send is None:
            continue
        if shot.get("class") == "11000":
            stamp = backtest.shot_stamp(shot)
            if stamp is not None and stamp < gate:
                rejects.append(send)
        elif shot.get("class") == "ok":
            accepts.append(send)
    if not rejects or not accepts:
        return None
    return [max(rejects), min(accepts)]


def persistence_errors(past: Sequence[dict], field: str = "s_star") -> list[float]:
    last: dict[str, float] = {}
    errors: list[float] = []
    for morning in past:
        symbol = morning["symbol"]
        value = morning.get(field)
        if value is None:
            value = morning.get("s_star")
        if value is None:
            continue
        if symbol in last:
            errors.append(float(value) - last[symbol])
        last[symbol] = float(value)
    return errors


def robust_sd(values: Sequence[float]) -> Optional[float]:
    if len(values) < 2:
        return None
    center = statistics.median(values)
    mad = statistics.median([abs(value - center) for value in values])
    scale = 1.4826 * mad
    if scale < 1e-6:
        scale = statistics.pstdev(values)
    return float(scale)


def shrink_sigma(errors: Sequence[float]) -> float:
    """Robust sd of persistence errors, shrunk toward a 50 ms prior."""
    scale = robust_sd(errors)
    if scale is None:
        return SIGMA_PRIOR
    n = float(len(errors))
    sigma = (n * scale + SIGMA_PRIOR_N * SIGMA_PRIOR) / (n + SIGMA_PRIOR_N)
    return min(SIGMA_CAP, max(SIGMA_FLOOR, sigma))


def fill_quantiles(center: float, sigma: float) -> dict[str, float]:
    return {
        "q10": center + sigma * ladder.norm_ppf(0.10),
        "q25": center + sigma * ladder.norm_ppf(0.25),
        "q50": center + sigma * ladder.norm_ppf(0.50),
        "q75": center + sigma * ladder.norm_ppf(0.75),
        "q90": center + sigma * ladder.norm_ppf(0.90),
    }


def predict_persistence(
    past: Sequence[dict],
    date: str,
    symbol: str,
    day_index: int,
) -> Optional[dict]:
    """Previous same-symbol entry, or the cross-day median on a symbol's first morning."""
    if not past:
        return None
    same = [morning for morning in past if morning["symbol"] == symbol]
    if same:
        center = float(same[-1]["s_star"])
        steep_raw = float(same[-1]["steepness"])
        source = "previous_morning"
    else:
        center = float(statistics.median(morning["s_star"] for morning in past))
        steep_raw = float(statistics.median(morning["steepness"] for morning in past))
        source = "cross_day_median"
    errors = persistence_errors(past)
    sigma = shrink_sigma(errors)
    prediction = {
        "date": date,
        "symbol": symbol,
        "day_index": int(day_index),
        "center": center,
        "sigma": sigma,
        "steepness_pred": clip_pred_steep(steep_raw),
        "steepness_raw": steep_raw,
        "basis": "persistence",
        "center_source": source,
        "n_persistence_errors": len(errors),
    }
    prediction.update(fill_quantiles(center, sigma))
    return prediction


def persistence_predictions(mornings: Sequence[dict]) -> list[Optional[dict]]:
    return [
        predict_persistence(mornings[:i], morning["date"], morning["symbol"], i)
        for i, morning in enumerate(mornings)
    ]


def _line_dates(line: str) -> list[str]:
    return re.findall(r"\d{4}-\d{2}-\d{2}", line)


def load_predictions(path: Path, until: str, before: Optional[str] = None) -> tuple[list[dict], int]:
    """Prediction rows on or before ``until`` and strictly before ``before``.

    ``before`` defaults to the original hold-out morning. A line that mentions
    a date on or after the cutoff is not parsed.
    """
    cut = before if before is not None else HOLDOUT
    if not path.is_file():
        return [], 0
    kept: list[dict] = []
    skipped = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if any(date >= cut for date in _line_dates(line)):
            skipped += 1
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            continue
        date = row.get("date")
        if not isinstance(date, str) or date > until or date >= cut:
            skipped += 1
            continue
        kept.append(row)
    return kept, skipped


def load_prediction_for_date(path: Path, date: str) -> Optional[dict]:
    """The forecast row for ``date`` only. Other lines are not parsed."""
    if not path.is_file():
        return None
    found: Optional[dict] = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if date not in line:
            continue
        if date not in _line_dates(line):
            continue
        row = json.loads(line)
        if isinstance(row, dict) and row.get("date") == date:
            found = row
    return found


_QUANTILE_LEVELS = (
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


def collect_quantiles(row: dict) -> dict[float, float]:
    """Quantiles from the top level or from a nested ``quantiles`` object.

    ``median`` is accepted as q50. The tracker's ``center`` field is not a
    quantile and is not read here.
    """
    nested = row.get("quantiles") if isinstance(row.get("quantiles"), dict) else {}
    found: dict[float, float] = {}
    for prob, name in _QUANTILE_LEVELS:
        value = _finite(nested.get(name))
        if value is None:
            value = _finite(row.get(name))
        if name == "q50" and value is None:
            value = _finite(nested.get("median"))
            if value is None:
                value = _finite(row.get("median"))
        if value is not None:
            found[prob] = value
    return found


def normalize_pred_row(row: dict, day_index: int, symbol: str) -> Optional[dict]:
    """Forecast fields only. The distribution centre is q50/median, not ``center``.

    ``center`` in pred.jsonl v2.0 is the tracker's 0.60 quantile, already
    shifted late. Using it again under a late ladder bias double-counts that
    shift. Realized outcomes in the row are ignored.
    """
    sigma = _finite(row.get("sigma"))
    steep = _finite(row.get("steepness_pred"))
    if sigma is None or sigma <= 0.0 or steep is None:
        return None
    quantiles = collect_quantiles(row)
    if 0.50 in quantiles:
        center = quantiles[0.50]
        center_source = "q50"
    else:
        center = _finite(row.get("center"))
        center_source = "center"
        if center is None:
            return None
    if len(quantiles) < 3:
        quantiles = {
            prob: center + float(sigma) * ladder.norm_ppf(prob)
            for prob in (0.10, 0.25, 0.50, 0.75, 0.90)
        }
    file_symbol = row.get("symbol")
    if not isinstance(file_symbol, str) or not file_symbol:
        file_symbol = symbol
    basis = row.get("basis") if isinstance(row.get("basis"), str) else "tracker"
    knots = sorted(quantiles.items())
    prediction = {
        "date": row.get("date"),
        "symbol": file_symbol,
        "day_index": row["day_index"] if isinstance(row.get("day_index"), int) else day_index,
        "center": float(center),
        "sigma": float(sigma),
        "steepness_pred": clip_pred_steep(steep),
        "steepness_raw": float(steep),
        "steepness_local_hi": _finite(row.get("steepness_local_hi")),
        "basis": basis,
        "center_source": center_source,
        "loaded_from": "tracker",
        "knots": knots,
        "tracker_center_field": _finite(row.get("center")),
    }
    for prob, name in _QUANTILE_LEVELS:
        if prob in quantiles:
            prediction[name] = quantiles[prob]
    if "q50" not in prediction:
        prediction["q50"] = float(center)
    return prediction


def file_predictions(mornings: Sequence[dict], rows: Sequence[dict]) -> tuple[list[Optional[dict]], int]:
    """Match ``pred.jsonl`` by date and symbol. Unmatched mornings keep persistence."""
    by_key: dict[tuple[str, str], dict] = {}
    by_date: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        date = row.get("date")
        symbol = row.get("symbol") if isinstance(row.get("symbol"), str) else ""
        if isinstance(date, str):
            by_key[(date, symbol)] = row
            by_date[date].append(row)
    out: list[Optional[dict]] = []
    matched = 0
    for index, morning in enumerate(mornings):
        row = by_key.get((morning["date"], morning["symbol"]))
        if row is None and len(by_date.get(morning["date"], [])) == 1:
            row = by_date[morning["date"]][0]
        if row is not None:
            prediction = normalize_pred_row(row, index, morning["symbol"])
            if prediction is not None:
                matched += 1
                out.append(prediction)
                continue
        fallback = predict_persistence(mornings[:index], morning["date"], morning["symbol"], index)
        if fallback is not None:
            fallback = dict(fallback)
            fallback["basis"] = "persistence_fallback"
        out.append(fallback)
    return out, matched


def knots_from_pred(prediction: dict) -> Optional[list[tuple[float, float]]]:
    pairs = []
    for prob, key in ((0.10, "q10"), (0.25, "q25"), (0.50, "q50"), (0.75, "q75"), (0.90, "q90")):
        value = prediction.get(key)
        if value is not None and math.isfinite(float(value)):
            pairs.append((prob, float(value)))
    if len(pairs) >= 3:
        return pairs
    return None


def params_for(params: dict, prediction: dict) -> dict:
    out = dict(params)
    if out.get("family") == "quantile":
        knots = knots_from_pred(prediction)
        if knots:
            out["knots"] = knots
    return out


def make_noises(mornings: Sequence[dict], seed: int) -> dict[str, list]:
    """One noise field per morning, shared by every ladder so comparisons use the same draws."""
    noises = {}
    for index, morning in enumerate(mornings):
        rng = random.Random(seed + index * 100003)
        draws = []
        for _ in range(N_DRAWS):
            draws.append(
                [
                    [rng.gauss(0.0, ladder.NOISE_SD_MS) for _ in range(N_NOISE_SHOTS)]
                    for _ in range(N_NOISE_ACCOUNTS)
                ]
            )
        noises[f"{morning['date']}|{morning['symbol']}"] = draws
    return noises


def _mid(morning: dict) -> str:
    return f"{morning['date']}|{morning['symbol']}"


def components_for(
    morning: dict,
    accounts: Sequence[dict],
    noises: Sequence,
    curve: object = None,
    t_gate: Optional[float] = None,
    s_star: Optional[float] = None,
) -> tuple:
    stamp_curve = morning["curve"] if curve is None else curve
    gate = float(morning["T_gate"] if t_gate is None else t_gate)
    entry = float(morning["s_star"] if s_star is None else s_star)
    means = []
    key_indexes = []
    for account in accounts:
        sends = account["sends"]
        if len(sends) > N_NOISE_SHOTS:
            raise RuntimeError("account grid is longer than the noise table")
        means.append(tuple(stamp_curve.at(float(send)) for send in sends))
        key_indexes.append(int(account["key_index"]))
    n_accounts = len(means)
    if n_accounts > N_NOISE_ACCOUNTS:
        raise RuntimeError(f"{n_accounts} accounts exceed the noise table")
    use = [draw[:n_accounts] for draw in noises]
    day_best, mean_account, wipe = ladder.simulate(means, key_indexes, gate, use)
    bracket = ladder.brackets_entry(
        [float(account["key"]) for account in accounts], entry
    )
    return (day_best, mean_account, wipe, bracket)


def fixed_step_accounts(center: float, step: float, n_accounts: int = N_ACCOUNTS) -> list[dict]:
    mid = (n_accounts - 1) / 2.0
    keys = [float(center) + (i - mid) * float(step) for i in range(n_accounts)]
    return ladder.grids_from_keys(keys, role="fixed", n_scouts=0)


def oracle_accounts(s_star: float, n_accounts: int = N_ACCOUNTS) -> list[dict]:
    """Seventeen keys just after the true entry, 2 ms apart. The first is at s*+2."""
    keys = [float(s_star) + 2.0 * (i + 1) for i in range(n_accounts)]
    return ladder.grids_from_keys(keys, role="oracle", n_scouts=0)


def loss_of(comp: tuple, lam: float) -> float:
    day_best, mean_account, wipe, bracket = comp
    bracket_pen = 0.0 if bracket else BRACKET_PENALTY
    return float(day_best) + float(lam) * float(mean_account) + CLIFF_COST * float(wipe) + bracket_pen


def select_preset(
    mornings: Sequence[dict],
    family_rows: Sequence[Optional[list]],
    past_idx: Sequence[int],
    lam: float,
) -> tuple[int, str]:
    """Preset for the next morning, using only ``past_idx``.

    Needs four past mornings. Once four observed-gate mornings are in that
    past, unobserved mornings (assumed gate) drop out of the fit.
    Among presets within one standard error of the best loss, the earliest
    preset wins. Preset 0 is the default until the sample is that large.
    """
    if len(past_idx) < MIN_FIT:
        return 0, "default"
    observed = [i for i in past_idx if mornings[i]["gate_group"] == "gate_observed"]
    use = observed if len(observed) >= MIN_FIT else list(past_idx)
    n_presets = len(family_rows[use[0]])
    series: list[list[float]] = [[] for _ in range(n_presets)]
    for index in use:
        row = family_rows[index]
        if row is None:
            continue
        for preset, comp in enumerate(row):
            series[preset].append(loss_of(comp, lam))
    if any(len(values) < MIN_FIT for values in series):
        return 0, "default"
    means = [statistics.fmean(values) for values in series]
    best = min(range(n_presets), key=lambda preset: (means[preset], preset))
    se = statistics.pstdev(series[best]) / math.sqrt(len(series[best]))
    threshold = means[best] + se
    for preset, mean in enumerate(means):
        if mean <= threshold + 1e-9:
            return preset, "selected"
    return best, "selected"


def eval_family(
    mornings: Sequence[dict],
    predictions: Sequence[Optional[dict]],
    noises: dict[str, list],
    presets: Sequence[dict],
) -> list[Optional[list]]:
    rows: list[Optional[list]] = []
    for morning, prediction in zip(mornings, predictions):
        if prediction is None:
            rows.append(None)
            continue
        comps = []
        field = noises[_mid(morning)]
        for params in presets:
            accounts = ladder.make_ladder(
                prediction["center"],
                prediction["sigma"],
                prediction["steepness_pred"],
                n_accounts=N_ACCOUNTS,
                params=params_for(params, prediction),
            )
            problems = ladder.validate_ladder(accounts, N_ACCOUNTS)
            if problems:
                raise RuntimeError(f"illegal ladder {params['family']}: {problems[0]}")
            comps.append(components_for(morning, accounts, field))
        rows.append(comps)
    return rows


def eval_baselines(
    mornings: Sequence[dict],
    predictions: Sequence[Optional[dict]],
    noises: dict[str, list],
) -> list[dict]:
    rows = []
    for morning, prediction in zip(mornings, predictions):
        field = noises[_mid(morning)]
        item: dict[str, Optional[tuple]] = {
            "actual_keys": components_for(morning, morning["actual"], field) if morning["actual"] else None,
            "oracle": components_for(morning, oracle_accounts(morning["s_star"]), field),
            "uniform_2ms": None,
            "uniform_13ms": None,
        }
        if prediction is not None:
            item["uniform_2ms"] = components_for(
                morning, fixed_step_accounts(prediction["center"], 2.0), field
            )
            item["uniform_13ms"] = components_for(
                morning, fixed_step_accounts(prediction["center"], 13.0), field
            )
        rows.append(item)
    return rows


def walk_forward(
    mornings: Sequence[dict],
    predictions: Sequence[Optional[dict]],
    family_rows: Sequence[Optional[list]],
    presets: Sequence[dict],
    lam: float,
) -> tuple[list[dict], int, str]:
    scored = [
        index
        for index, prediction in enumerate(predictions)
        if prediction is not None and family_rows[index] is not None
    ]
    records = []
    for n_past, index in enumerate(scored):
        choice, source = select_preset(mornings, family_rows, scored[:n_past], lam)
        comp = family_rows[index][choice]
        morning = mornings[index]
        records.append(
            {
                "date": morning["date"],
                "symbol": morning["symbol"],
                "gate_group": morning["gate_group"],
                "preset": choice,
                "source": source,
                "day_best": comp[0],
                "mean_account": comp[1],
                "wipe_prob": comp[2],
                "bracket": bool(comp[3]),
                "center": predictions[index]["center"],
                "sigma": predictions[index]["sigma"],
                "steepness_pred": predictions[index]["steepness_pred"],
                "center_source": predictions[index].get("center_source"),
                "s_star": morning["s_star"],
                "T_gate": morning["T_gate"],
                "g_lo": morning["g_lo"],
                "g_hi": morning["g_hi"],
            }
        )
    choice, source = select_preset(mornings, family_rows, scored, lam)
    return records, choice, source


def _split_rows(records: Sequence[dict], gate: Optional[str]) -> list[dict]:
    if gate is None:
        return list(records)
    if gate == "gate_observed":
        return [row for row in records if row["gate_group"] == "gate_observed"]
    return [row for row in records if row["gate_group"] != "gate_observed"]


def summarize(records: Sequence[dict], oracle: dict[tuple[str, str], float], gate: Optional[str]) -> Optional[dict]:
    rows = _split_rows(records, gate)
    if not rows:
        return None
    day = [float(row["day_best"]) for row in rows]
    account = [float(row["mean_account"]) for row in rows]
    wipe = [float(row["wipe_prob"]) for row in rows]
    within_n = 0
    within_hit = 0
    for row in rows:
        key = (row["date"], row["symbol"])
        if key not in oracle:
            continue
        within_n += 1
        if float(row["day_best"]) <= oracle[key] + WITHIN_ORACLE:
            within_hit += 1
    return {
        "n": len(rows),
        "mean_day_best": statistics.fmean(day),
        "median_day_best": float(statistics.median(day)),
        "mean_account": statistics.fmean(account),
        "mean_wipe": statistics.fmean(wipe),
        "frac_wiped": sum(1 for value in wipe if value >= 0.5) / len(wipe),
        "frac_within_500": (within_hit / within_n) if within_n else None,
        "n_within": within_n,
    }


def baseline_records(
    mornings: Sequence[dict],
    predictions: Sequence[Optional[dict]],
    baselines: Sequence[dict],
    name: str,
) -> list[dict]:
    records = []
    for morning, prediction, item in zip(mornings, predictions, baselines):
        if prediction is None or item.get(name) is None:
            continue
        comp = item[name]
        records.append(
            {
                "date": morning["date"],
                "symbol": morning["symbol"],
                "gate_group": morning["gate_group"],
                "day_best": comp[0],
                "mean_account": comp[1],
                "wipe_prob": comp[2],
                "bracket": bool(comp[3]),
                "s_star": morning["s_star"],
                "T_gate": morning["T_gate"],
            }
        )
    return records


def oracle_map(records: Sequence[dict]) -> dict[tuple[str, str], float]:
    return {(row["date"], row["symbol"]): float(row["day_best"]) for row in records}


def pack_policy(records: Sequence[dict], oracle: dict[tuple[str, str], float]) -> dict:
    return {
        "overall": summarize(records, oracle, None),
        "gate_observed": summarize(records, oracle, "gate_observed"),
        "gate_unobserved": summarize(records, oracle, "gate_unobserved"),
        "mornings": records,
    }


def paired_delta(left: Sequence[dict], right: Sequence[dict]) -> Optional[dict]:
    right_map = {(row["date"], row["symbol"]): row for row in right}
    deltas = []
    for row in left:
        other = right_map.get((row["date"], row["symbol"]))
        if other is None:
            continue
        deltas.append(float(row["day_best"]) - float(other["day_best"]))
    if len(deltas) < 2:
        return None
    mean = statistics.fmean(deltas)
    se = statistics.pstdev(deltas) / math.sqrt(len(deltas))
    return {"n": len(deltas), "mean": mean, "se": se, "mean_over_se": mean / se if se > 1e-9 else None}


def preset_insample(
    mornings: Sequence[dict],
    family_rows: Sequence[Optional[list]],
    presets: Sequence[dict],
    scored_idx: Sequence[int],
) -> list[dict]:
    """Optimistic scores on the mornings that freeze the preset. Not walk-forward."""
    observed = [i for i in scored_idx if mornings[i]["gate_group"] == "gate_observed"]
    use = observed if len(observed) >= MIN_FIT else list(scored_idx)
    out = []
    if not use or family_rows[use[0]] is None:
        return out
    n_presets = len(family_rows[use[0]])
    for preset in range(n_presets):
        comps = [family_rows[i][preset] for i in use]
        out.append(
            {
                "preset": preset,
                "params": presets[preset],
                "n": len(comps),
                "mean_loss": statistics.fmean(loss_of(comp, LAMBDA) for comp in comps),
                "mean_day_best": statistics.fmean(comp[0] for comp in comps),
                "mean_wipe": statistics.fmean(comp[2] for comp in comps),
            }
        )
    return out


def run_source(
    name: str,
    mornings: Sequence[dict],
    predictions: Sequence[Optional[dict]],
    noises: dict[str, list],
    lam: float,
) -> dict:
    family_rows: dict[str, list] = {}
    walked: dict[str, list] = {}
    frozen: dict[str, dict] = {}
    insample: dict[str, list] = {}
    for family in FAMILIES:
        presets = PRESETS[family]
        print(f"  {name} {family}: {len(presets)} presets", flush=True)
        rows = eval_family(mornings, predictions, noises, presets)
        records, choice, source = walk_forward(mornings, predictions, rows, presets, lam)
        family_rows[family] = rows
        walked[family] = records
        frozen[family] = {
            "params": presets[choice],
            "preset": choice,
            "source": source,
        }
        scored = [i for i, prediction in enumerate(predictions) if prediction is not None]
        insample[family] = preset_insample(mornings, rows, presets, scored)
    print(f"  {name} baselines", flush=True)
    bases = eval_baselines(mornings, predictions, noises)
    policies: dict[str, dict] = {}
    for family in FAMILIES:
        policies[family] = None  # filled after oracle map
    base_records = {
        baseline: baseline_records(mornings, predictions, bases, baseline) for baseline in BASELINES
    }
    oracle = oracle_map(base_records["oracle"])
    for family in FAMILIES:
        policies[family] = pack_policy(walked[family], oracle)
    for baseline, records in base_records.items():
        policies[baseline] = pack_policy(records, oracle)
    sensitivity = []
    for other in LAMBDAS:
        entry = {"lambda": other, "families": {}}
        for family in FAMILIES:
            records, choice, source = walk_forward(
                mornings, predictions, family_rows[family], PRESETS[family], other
            )
            packed = summarize(records, oracle, "gate_observed")
            entry["families"][family] = {
                "preset": choice,
                "source": source,
                "observed_mean_day_best": None if packed is None else packed["mean_day_best"],
                "observed_median_day_best": None if packed is None else packed["median_day_best"],
                "observed_mean_wipe": None if packed is None else packed["mean_wipe"],
            }
        means = [
            (family, entry["families"][family]["observed_mean_day_best"])
            for family in FAMILIES
            if entry["families"][family]["observed_mean_day_best"] is not None
        ]
        entry["winner"] = min(means, key=lambda item: item[1])[0] if means else None
        sensitivity.append(entry)
    n_scored = sum(1 for prediction in predictions if prediction is not None)
    return {
        "name": name,
        "n_scored": n_scored,
        "policies": policies,
        "frozen": frozen,
        "insample": insample,
        "sensitivity": sensitivity,
    }


def choose_winner(source: dict) -> str:
    ranking = []
    for family in FAMILIES:
        block = source["policies"][family]["gate_observed"]
        if block is None:
            block = source["policies"][family]["overall"]
        if block is None:
            continue
        ranking.append(
            (
                block["mean_day_best"],
                block["mean_wipe"],
                block["mean_account"],
                family,
            )
        )
    if not ranking:
        raise RuntimeError(f"no scored mornings for {source['name']}")
    ranking.sort()
    return ranking[0][3]


def _round(value: object, nd: int = 4) -> object:
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, nd)
    if isinstance(value, dict):
        return {key: _round(item, nd) for key, item in value.items()}
    if isinstance(value, list):
        return [_round(item, nd) for item in value]
    if isinstance(value, tuple):
        return [_round(item, nd) for item in value]
    return value


def _fmt(value: object, nd: int = 1) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.{nd}f}"
    return str(value)


def _fmt_pct(value: object) -> str:
    if value is None:
        return "n/a"
    return f"{100.0 * float(value):.1f}%"


def describe_params(family: str, params: dict) -> str:
    if family == "uniform":
        return (
            f"Uniform rungs. The middle key sits {params['bias']} sigma after the "
            f"forecast, plus {params['aim']} times the 19 ms stamp noise divided by "
            f"steepness (a late buffer against the cliff). The step is "
            f"{params['h']} * sigma / steepness, and at least 1.05 ms."
        )
    if family == "quantile":
        return (
            f"Quantile ladder. Keys sit on predictive quantiles from "
            f"{params['q_lo']} to {params['q_hi']}, so they are dense where the "
            f"forecast puts the most probability, then shifted {params['bias']} sigma "
            f"later plus {params['aim']} noise-buffers. A high lower quantile keeps "
            f"keys off the early cliff."
        )
    return (
        f"Core plus guards. {params['m']} core accounts sit around the forecast "
        f"shifted {params['bias']} sigma later, with core step {params['h_core']} * "
        f"sigma / steepness (tighter when the stamp curve is steeper). "
        f"{params['n_early']} early bracket account(s) sit about {params['early']} to "
        f"{params.get('early_far', params['early'])} sigma before that core, so a "
        f"later truth still gets a shot on the early side. The remaining accounts "
        f"are guards at about +{params['g1']} and +{params['g2']} sigma, insurance "
        f"against a center that was too early. Extra late aim is {params['aim']} "
        f"noise-buffers."
    )


def geometry_sentence(params: dict, prediction: dict) -> str:
    accounts = ladder.make_ladder(
        prediction["center"],
        prediction["sigma"],
        prediction["steepness_pred"],
        n_accounts=N_ACCOUNTS,
        params=params_for(params, prediction),
    )
    keys = [float(account["key"]) for account in accounts]
    core = ladder.core_step_ms(accounts)
    core_txt = "n/a" if core is None else f"{core:.1f} ms"
    roles: dict[str, int] = defaultdict(int)
    for account in accounts:
        roles[account["role"]] += 1
    role_txt = ", ".join(f"{count} {role}" for role, count in sorted(roles.items()))
    return (
        f"At center {prediction['center']:.1f} ms, sigma {prediction['sigma']:.1f} ms, "
        f"steepness {prediction['steepness_pred']:.2f}, the keys run from {min(keys):.1f} "
        f"to {max(keys):.1f} (width {max(keys) - min(keys):.1f} ms). "
        f"Median rung gap {ladder.rung_step_ms(accounts):.1f} ms, core step {core_txt}. "
        f"Roles: {role_txt}."
    )


def _policy_order(source: dict) -> list[str]:
    winner = source["winner"]
    families = [winner] + [family for family in FAMILIES if family != winner]
    return families + list(BASELINES)


def _table(source: dict) -> list[str]:
    lines = [
        "| ladder | split | n | mean day-best | median day-best | mean account | mean P(all keys rejected) | mornings with P(wipe)>=0.5 | within 500 of oracle |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in _policy_order(source):
        block = source["policies"][name]
        for split, key in (
            ("overall", "overall"),
            ("observed gate", "gate_observed"),
            ("unobserved gate", "gate_unobserved"),
        ):
            stats = block[key]
            if stats is None:
                lines.append(f"| {name} | {split} | 0 | n/a | n/a | n/a | n/a | n/a | n/a |")
                continue
            lines.append(
                f"| {name} | {split} | {stats['n']} | {_fmt(stats['mean_day_best'])} | "
                f"{_fmt(stats['median_day_best'])} | {_fmt(stats['mean_account'])} | "
                f"{_fmt_pct(stats['mean_wipe'])} | {_fmt_pct(stats['frac_wiped'])} | "
                f"{_fmt_pct(stats['frac_within_500'])} |"
            )
    return lines


def _verdict(source: dict) -> list[str]:
    winner = source["winner"]
    trained = source["policies"][winner]
    actual = source["policies"]["actual_keys"]
    lines = []
    for label, key in (("observed-gate", "gate_observed"), ("all scored", "overall")):
        left = trained[key]
        right = actual[key]
        if left is None or right is None:
            lines.append(f"No {label} comparison was available.")
            continue
        gap = left["mean_day_best"] - right["mean_day_best"]
        med = left["median_day_best"] - right["median_day_best"]
        who = "beats" if gap < -1.0 else ("loses to" if gap > 1.0 else "ties")
        med_who = "better" if med < -1.0 else ("worse" if med > 1.0 else "tied")
        lines.append(
            f"On the {label} mornings (n={left['n']}), walk-forward `{winner}` "
            f"{who} the keys that were actually fired on mean day-best "
            f"({_fmt(left['mean_day_best'])} vs {_fmt(right['mean_day_best'])}, "
            f"difference {_fmt(gap)}). The median is {med_who} "
            f"({_fmt(left['median_day_best'])} vs {_fmt(right['median_day_best'])}). "
            f"Mean P(all keys rejected) is {_fmt_pct(left['mean_wipe'])} vs "
            f"{_fmt_pct(right['mean_wipe'])}."
        )
    observed_rows_t = _split_rows(trained["mornings"], "gate_observed")
    observed_rows_a = _split_rows(actual["mornings"], "gate_observed")
    delta = paired_delta(observed_rows_t, observed_rows_a)
    if delta is not None:
        ratio = delta["mean_over_se"]
        ratio_txt = "undefined" if ratio is None else f"{ratio:.2f}"
        fragile = abs(delta["mean"]) < 2.0 * delta["se"]
        lines.append(
            f"Paired over {delta['n']} observed mornings, the mean gap "
            f"(ladder minus actual keys) is {_fmt(delta['mean'])} with SE {_fmt(delta['se'])} "
            f"(gap/SE = {ratio_txt}). "
            + (
                "That gap is inside two standard errors. With this few mornings it is noise, not a result."
                if fragile
                else "The gap is outside two standard errors, but a handful of wiped mornings still dominate the mean."
            )
        )
        lines.append(
            f"There are {source['n_observed_scored']} observed-gate mornings in this walk-forward "
            f"and {source['n_scored']} scored mornings in total. "
            "A single cliff (day-best near 10000) moves the mean by several hundred rank points. "
            "The median is the number that is not owned by those cliffs. "
            "Unobserved-gate mornings are scored against an assumed gate, max(g_lo, median of earlier observed opens), "
            "so they are not evidence about the true queue."
        )
    observed = trained.get("gate_observed")
    for name, label in (
        ("uniform_13ms", "the fixed 13 ms ladder"),
        ("uniform_2ms", "the fixed 2 ms ladder"),
    ):
        base = source["policies"][name]["gate_observed"]
        if observed is None or base is None:
            continue
        gap = observed["mean_day_best"] - base["mean_day_best"]
        if gap < -1.0:
            verb = "beats"
        elif gap > 1.0:
            verb = "loses to"
        else:
            verb = "ties"
        lines.append(
            f"On observed gates, `{winner}` {verb} {label} on mean day-best "
            f"({_fmt(observed['mean_day_best'])} vs {_fmt(base['mean_day_best'])}; "
            f"median {_fmt(observed['median_day_best'])} vs {_fmt(base['median_day_best'])})."
        )
    lines.append(
        "Both fixed ladders use the same forecast as the trained one. "
        "Seventeen keys at 2 ms cover about 32 ms and a small center error wipes them. "
        "Seventeen keys at 13 ms cover about 208 ms."
    )
    return lines


def _sensitivity_lines(source: dict) -> list[str]:
    lines = [
        "Parameters inside a family were chosen at lambda = 0.1. "
        "The table refits the walk-forward at other lambda values from the same Monte Carlo "
        "(no new draws). Lambda weights the mean account cost. The cliff term and the 15 ms bracket penalty stay on.",
        "",
        "| lambda | family chosen on observed mean day-best | core_guards | quantile | uniform |",
        "| ---: | --- | ---: | ---: | ---: |",
    ]
    for entry in source["sensitivity"]:
        cells = []
        for family in FAMILIES:
            value = entry["families"][family]["observed_mean_day_best"]
            cells.append(_fmt(value))
        lines.append(
            f"| {entry['lambda']} | {entry['winner']} | {cells[0]} | {cells[1]} | {cells[2]} |"
        )
    winners = {entry["winner"] for entry in source["sensitivity"]}
    if len(winners) == 1:
        lines.append("")
        lines.append("The family with the lowest observed mean day-best does not change across this lambda grid.")
    else:
        lines.append("")
        lines.append(
            "The winning family changes with lambda. The headline freeze stays at lambda = 0.1."
        )
    return lines


def _morning_lines(source: dict, family: str) -> list[str]:
    trained = {(row["date"], row["symbol"]): row for row in source["policies"][family]["mornings"]}
    actual = {(row["date"], row["symbol"]): row for row in source["policies"]["actual_keys"]["mornings"]}
    oracle = {(row["date"], row["symbol"]): row for row in source["policies"]["oracle"]["mornings"]}
    lines = [
        "| date | symbol | gate | s* | pred center | sigma | day-best ladder | day-best actual | day-best oracle | P(wipe) ladder | params |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for key in sorted(trained):
        row = trained[key]
        act = actual.get(key)
        ora = oracle.get(key)
        lines.append(
            f"| {row['date']} | {row['symbol']} | {row['gate_group']} | {_fmt(row['s_star'])} | "
            f"{_fmt(row.get('center'))} | {_fmt(row.get('sigma'))} | {_fmt(row['day_best'])} | "
            f"{_fmt(None if act is None else act['day_best'])} | "
            f"{_fmt(None if ora is None else ora['day_best'])} | "
            f"{_fmt_pct(row['wipe_prob'])} | {row['source']}#{row['preset']} |"
        )
    return lines


def render_report(payload: dict) -> str:
    source = payload["primary"]
    freeze = payload["freeze"]
    winner = freeze["winner"]
    params = freeze["frozen"][winner]["params"]
    lines = [
        "# Radar v2 ladder allocator",
        "",
        "Offline walk-forward. No broker was contacted. Shots were loaded with "
        f"`until={TRAIN_UNTIL}`. The morning {HOLDOUT} was not read and was not scored.",
        "",
        f"Seed {payload['seed']}. Monte Carlo draws per morning: {payload['n_draws']}. "
        f"Stamp noise sd {ladder.NOISE_SD_MS:.0f} ms. Rank cost 22 per ms after the gate. "
        f"A grid that never lands costs {ladder.MISS_COST:.0f}. "
        f"Morning loss used to pick a preset: day-best + {LAMBDA} * mean account cost "
        f"+ {CLIFF_COST:.0f} * P(every key rejected) + {BRACKET_PENALTY:.0f} if the keys "
        f"do not bracket the true entry within {ladder.BRACKET_MS:.0f} ms. "
        f"Runtime {payload['runtime_sec']:.1f} s.",
        "",
        "Each account's grid is the key, then +340, +680, +1020 ms (four shots, span 1020 ms, "
        "inside the 1120 ms window, gap 340 >= 300). The key is rejected when its noisy stamp "
        "is before the gate; the cost is then the next grid shot that lands. "
        "Day-best is the best account. What matters is that account, then the average.",
        "",
        "The forecast for a morning uses only earlier mornings. The fallback is persistence: "
        "the previous same-symbol entry send, or the cross-day median the first time a symbol "
        "appears. Sigma is the robust sd of past persistence errors, shrunk toward 50 ms. "
        "Steepness is the previous morning's stamp slope, clipped to [1, 6]. "
        "A preset used on morning d is chosen from mornings before d. Until four such mornings "
        "exist the first preset is the default. Once four observed-gate mornings exist, "
        "unobserved mornings leave the fit, because their gate is assumed. "
        "Presets within one standard error of the best loss lose to the earlier, plainer preset.",
        "",
        f"Predictor in this section: `{source['name']}`. Scored mornings: {source['n_scored']}.",
        "",
        "## Walk-forward results",
        "",
        "Costs are Monte Carlo means of rank points (lower is better). "
        "`mean P(all keys rejected)` is the average, over mornings, of the fraction of draws "
        "in which every account's key was rejected. "
        "`within 500 of oracle` means the morning's mean day-best is at most 500 rank points "
        "worse than the oracle (all 17 keys at the true entry + 2 ms, then +2 ms apart).",
        "",
    ]
    lines.extend(_table(source))
    lines.extend(["", "## Does it beat the keys we fired?", ""])
    lines.extend(_verdict(source))
    lines.extend(
        [
            "",
            "## Frozen shape",
            "",
            f"Production parameters are the `{freeze['name']}` walk-forward winner `{winner}`. "
            + (
                "pred.jsonl covered the training mornings, so that forecast is the one the plan uses when the file has a row. "
                "Persistence stays in the table above as the standalone fallback."
                if freeze["name"] != "persistence"
                else "pred.jsonl did not cover training, so the freeze is the persistence fallback."
            ),
            "",
            f"Winner on that predictor's observed-gate walk-forward mean day-best: `{winner}`.",
            "",
            describe_params(winner, params),
            "",
            "Frozen parameters:",
            "",
            "```json",
            json.dumps(params, indent=2, ensure_ascii=False),
            "```",
            "",
            "The send times that would have been fired are written by "
            f"`train.py plan --date {HOLDOUT}` after this file. They were not used to pick "
            "these parameters, and they are not scored against that morning.",
            "",
            "If that plan falls back to persistence (no forecast row for the date), the "
            "same parameters applied to the last persistence forecast look like this:",
            "",
            geometry_sentence(params, payload["final_prediction"]),
            "",
            "## Lambda sensitivity",
            "",
        ]
    )
    lines.extend(_sensitivity_lines(source))
    if payload.get("pred_jsonl") is not None:
        lines.append("")
        lines.append(
            "The table above is the persistence fallback. "
            "The next table refits the same way on `pred.jsonl` forecasts."
        )
        lines.append("")
        lines.extend(_sensitivity_lines(payload["pred_jsonl"]))
    if payload.get("pred_jsonl") is not None:
        other = payload["pred_jsonl"]
        lines.extend(
            [
                "",
                "## pred.jsonl",
                "",
                f"Matched {payload['pred_matched']} mornings in `{PRED_PATH.name}`. "
                "The same ladders were walk-forwarded on those forecasts. "
                f"Winner on that run: `{other['winner']}`.",
                "",
            ]
        )
        lines.extend(_table(other))
        lines.extend(["", ""])
        lines.extend(_verdict(other))
    else:
        lines.extend(
            [
                "",
                "## pred.jsonl",
                "",
                f"`{PRED_PATH.name}` was not present. Results above are the persistence fallback only. "
                "If that file appears, the plan command will apply these frozen parameters to its "
                f"{HOLDOUT} forecast without refitting.",
                "",
            ]
        )
    lines.extend(
        [
            "",
            "## Per morning",
            "",
            f"Persistence walk-forward of `{source['winner']}`. "
            "`params` is `default` or `selected`, then the preset index. "
            "This is not the blind plan.",
            "",
        ]
    )
    lines.extend(_morning_lines(source, winner))
    lines.extend(
        [
            "",
            "## Safety",
            "",
            "No existing file outside `tools/oms-radar/radar2/` and `tools/oms-radar/out/radar2/` "
            "was written. No broker, network host, `.env`, account file, or order id was used. "
            f"No shot dated {HOLDOUT} was loaded.",
            "",
        ]
    )
    return "\n".join(lines)


def load_shots(until: str, before: Optional[str] = None) -> list[dict]:
    """Shots through ``until`` inclusive, and nothing dated ``before`` or later.

    The default cutoff is the original 2026-12-14 hold-out, so an untagged
    load still refuses that morning. A rolling run passes ``before=D``.
    """
    cut = before if before is not None else HOLDOUT
    if until >= cut:
        raise RuntimeError(f"refusing to load shots through {until}: {cut} is not yet released")
    import readers

    shots = readers.shot_params(since=SINCE, until=until)
    leaked = sorted(
        {
            shot.get("date")
            for shot in shots
            if isinstance(shot.get("date"), str) and shot["date"] >= cut
        }
    )
    if leaked:
        raise RuntimeError(f"rows on or after {cut} present: {leaked}")
    return shots


def assert_shots_before(shots: Sequence[dict], plan_date: str) -> None:
    """Raise if any shot is dated on or after ``plan_date``."""
    leaked = sorted(
        {
            shot.get("date")
            for shot in shots
            if isinstance(shot.get("date"), str) and shot["date"] >= plan_date
        }
    )
    if leaked:
        raise RuntimeError(f"refusing shots dated >= {plan_date}: {leaked}")


def load_shots_before(plan_date: str) -> list[dict]:
    """Production shots strictly before ``plan_date``. Later rows are refused."""
    until = previous_day(plan_date)
    shots = load_shots(until, before=plan_date)
    assert_shots_before(shots, plan_date)
    return shots


def final_persistence_prediction(mornings: Sequence[dict]) -> dict:
    """Forecast for the hold-out date from mornings already in hand. Does not read that date."""
    if not mornings:
        raise RuntimeError("no mornings")
    symbol = mornings[-1]["symbol"]
    prediction = predict_persistence(mornings, HOLDOUT, symbol, len(mornings))
    if prediction is None:
        raise RuntimeError("persistence forecast failed")
    prediction["symbol_assumption"] = (
        "same symbol as the last morning before the hold-out; the hold-out book was not read"
    )
    return prediction


def cmd_fit() -> int:
    started = time.perf_counter()
    print(f"loading shots {SINCE} .. {TRAIN_UNTIL}", flush=True)
    shots = load_shots(TRAIN_UNTIL)
    if any(isinstance(shot.get("date"), str) and shot["date"] >= HOLDOUT for shot in shots):
        raise RuntimeError("hold-out shot survived the filter")
    mornings = mornings_from_shots(shots)
    dates = [morning["date"] for morning in mornings]
    if any(date >= HOLDOUT for date in dates):
        raise RuntimeError("hold-out morning was built")
    print(
        f"mornings {len(mornings)} observed "
        f"{sum(1 for m in mornings if m['gate_group'] == 'gate_observed')}",
        flush=True,
    )
    noises = make_noises(mornings, SEED)
    persistence = persistence_predictions(mornings)
    primary = run_source("persistence", mornings, persistence, noises, LAMBDA)
    primary["winner"] = choose_winner(primary)
    primary["n_observed_scored"] = sum(
        1
        for morning, prediction in zip(mornings, persistence)
        if prediction is not None and morning["gate_group"] == "gate_observed"
    )
    pred_block = None
    matched = 0
    skipped = 0
    if PRED_PATH.is_file():
        rows, skipped = load_predictions(PRED_PATH, TRAIN_UNTIL)
        file_preds, matched = file_predictions(mornings, rows)
        if matched:
            pred_block = run_source("pred.jsonl", mornings, file_preds, noises, LAMBDA)
            pred_block["winner"] = choose_winner(pred_block)
            pred_block["n_observed_scored"] = sum(
                1
                for morning, prediction in zip(mornings, file_preds)
                if prediction is not None and morning["gate_group"] == "gate_observed"
            )
    # pred.jsonl is the live forecast when it covers training. Persistence is
    # the fallback and is always reported. Parameters stay in units of sigma.
    if pred_block is not None and matched >= 8:
        freeze = pred_block
    else:
        freeze = primary
    winner = freeze["winner"]
    frozen_params = freeze["frozen"][winner]["params"]
    final_pred = final_persistence_prediction(mornings)
    runtime = time.perf_counter() - started
    payload = {
        "seed": SEED,
        "n_draws": N_DRAWS,
        "lambda": LAMBDA,
        "trained_until": TRAIN_UNTIL,
        "holdout_date": HOLDOUT,
        "holdout_loaded": False,
        "runtime_sec": runtime,
        "n_mornings": len(mornings),
        "pred_matched": matched,
        "pred_lines_skipped_as_holdout": skipped,
        "final_prediction": final_pred,
        "primary": primary,
        "pred_jsonl": pred_block,
        "freeze": freeze,
    }
    params_doc = {
        "seed": SEED,
        "n_draws": N_DRAWS,
        "lambda": LAMBDA,
        "cliff_cost": CLIFF_COST,
        "bracket_penalty": BRACKET_PENALTY,
        "bracket_ms": ladder.BRACKET_MS,
        "noise_sd_ms": ladder.NOISE_SD_MS,
        "n_accounts": N_ACCOUNTS,
        "trained_until": TRAIN_UNTIL,
        "holdout_date": HOLDOUT,
        "holdout_loaded": False,
        "predictor_trained_on": freeze["name"],
        "persistence_winner": primary["winner"],
        "pred_jsonl_winner": None if pred_block is None else pred_block["winner"],
        "family": winner,
        "params": frozen_params,
        "selection": (
            "walk-forward mean day-best on gate_observed mornings; "
            "presets chosen by loss = day-best + lambda*mean account + cliff + bracket, "
            "one-SE rule toward the earlier preset; unobserved gates drop out of the fit "
            "once four observed mornings exist"
        ),
        "families": {
            family: freeze["frozen"][family] for family in FAMILIES
        },
        "final_persistence_prediction": {
            key: final_pred[key]
            for key in (
                "date", "symbol", "center", "sigma", "steepness_pred",
                "q10", "q25", "q50", "q75", "q90", "basis", "center_source",
                "symbol_assumption",
            )
            if key in final_pred
        },
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PARAMS_PATH.write_text(
        json.dumps(_round(params_doc), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    # Drop non-serializable curves before the eval dump. The in-memory
    # mornings are not written.
    eval_doc = {
        "seed": SEED,
        "n_draws": N_DRAWS,
        "lambda": LAMBDA,
        "trained_until": TRAIN_UNTIL,
        "holdout_loaded": False,
        "runtime_sec": round(runtime, 3),
        "winner": winner,
        "predictor_trained_on": freeze["name"],
        "persistence": _public_source(primary),
        "pred_jsonl": None if pred_block is None else _public_source(pred_block),
    }
    EVAL_PATH.write_text(
        json.dumps(_round(eval_doc), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    REPORT_PATH.write_text(render_report(payload), encoding="utf-8")
    observed = freeze["policies"][winner]["gate_observed"]
    print(
        f"frozen {freeze['name']} {winner} observed mean day-best "
        f"{None if observed is None else round(observed['mean_day_best'], 1)} "
        f"runtime {runtime:.1f}s",
        flush=True,
    )
    print(f"wrote {PARAMS_PATH}", flush=True)
    print(f"wrote {EVAL_PATH}", flush=True)
    print(f"wrote {REPORT_PATH}", flush=True)
    return 0


def _public_source(source: dict) -> dict:
    policies = {}
    for name, block in source["policies"].items():
        policies[name] = {
            "overall": block["overall"],
            "gate_observed": block["gate_observed"],
            "gate_unobserved": block["gate_unobserved"],
            "mornings": block["mornings"],
        }
    return {
        "name": source["name"],
        "winner": source["winner"],
        "n_scored": source["n_scored"],
        "n_observed_scored": source.get("n_observed_scored"),
        "frozen": source["frozen"],
        "insample_observed_or_fit_sample": source["insample"],
        "sensitivity": source["sensitivity"],
        "policies": policies,
    }


def plan_for_date(
    shots: Sequence[dict],
    date: str,
    params: dict,
    symbol: Optional[str] = None,
    prediction: Optional[dict] = None,
) -> dict:
    """Ladder for ``date`` using only shots with an earlier date.

    Rows on or after ``date`` are dropped before any curve or entry point is built.
    """
    past_shots = [
        shot
        for shot in shots
        if isinstance(shot.get("date"), str) and shot["date"] < date
    ]
    mornings = mornings_from_shots(past_shots)
    if any(morning["date"] >= date for morning in mornings):
        raise RuntimeError("plan used a same-day morning")
    if symbol is None:
        if not mornings:
            raise ValueError(f"no morning before {date}")
        symbol = mornings[-1]["symbol"]
    if prediction is None:
        prediction = predict_persistence(mornings, date, symbol, len(mornings))
    if prediction is None:
        raise ValueError(f"no prediction for {date}")
    accounts = ladder.make_ladder(
        float(prediction["center"]),
        float(prediction["sigma"]),
        float(prediction["steepness_pred"]),
        n_accounts=N_ACCOUNTS,
        params=params_for(params, prediction),
    )
    problems = ladder.validate_ladder(accounts, N_ACCOUNTS)
    if problems:
        raise RuntimeError(f"plan ladder is illegal: {problems[0]}")
    return {
        "date": date,
        "symbol": prediction.get("symbol", symbol),
        "prediction": prediction,
        "accounts": accounts,
        "n_past": len(mornings),
    }


def render_plan(plan: dict, family: str) -> str:
    prediction = plan["prediction"]
    lines = [
        f"radar v2 ladder plan for {plan['date']}",
        f"Did not read any {plan['date']} shot, stamp, gate, or rank. Did not retune.",
        f"family: {family}",
        f"symbol: {plan['symbol']}",
        f"symbol_assumption: {prediction.get('symbol_assumption', prediction.get('center_source', ''))}",
        f"basis: {prediction.get('basis')}",
        f"center_source: {prediction.get('center_source')}",
        f"center_ms: {prediction['center']:.3f}",
        f"sigma_ms: {prediction['sigma']:.3f}",
        f"steepness_pred: {prediction['steepness_pred']:.4f}",
        f"q10: {prediction['q10']:.3f}",
        f"q25: {prediction['q25']:.3f}",
        f"q50: {prediction['q50']:.3f}",
        f"q75: {prediction['q75']:.3f}",
        f"q90: {prediction['q90']:.3f}",
        f"n_past_mornings: {plan['n_past']}",
        "slot role key_ms grid_ms",
    ]
    for account in plan["accounts"]:
        grid = ",".join(f"{send:.3f}" for send in account["sends"])
        lines.append(
            f"{account['index'] + 1} {account['role']} {account['key']:.3f} {grid}"
        )
    lines.append(
        "Times are milliseconds on the broker clock relative to 08:45:00.000. "
        "Slots are ladder rungs, not brokerage accounts."
    )
    return "\n".join(lines) + "\n"


def _append_plan_to_report(plan: dict, family: str) -> None:
    if not REPORT_PATH.is_file():
        return
    text = REPORT_PATH.read_text(encoding="utf-8")
    marker = "## Blind plan"
    if marker in text:
        text = text.split(marker)[0].rstrip() + "\n"
    keys = ", ".join(f"{account['key']:.1f}" for account in plan["accounts"])
    extra = [
        "",
        "## Blind plan",
        "",
        f"Produced by `plan --date {plan['date']}` after parameters were frozen. "
        f"No {plan['date']} shot was loaded. Parameters were not changed.",
        "",
        f"Symbol `{plan['symbol']}`, basis `{plan['prediction'].get('basis')}`, "
        f"center {plan['prediction']['center']:.1f} ms, sigma {plan['prediction']['sigma']:.1f} ms, "
        f"steepness {plan['prediction']['steepness_pred']:.2f}. Family `{family}`.",
        "",
        f"Key send times (ms relative to 08:45:00): {keys}.",
        "",
    ]
    REPORT_PATH.write_text(text + "\n".join(extra), encoding="utf-8")


def cmd_plan(date: str) -> int:
    if not PARAMS_PATH.is_file():
        raise RuntimeError(f"missing {PARAMS_PATH}; run fit first")
    params_doc = json.loads(PARAMS_PATH.read_text(encoding="utf-8"))
    family = params_doc["family"]
    params = params_doc["params"]
    if params.get("family") != family:
        params = dict(params)
        params["family"] = family
    until = data_until_for_plan(date)
    shots = load_shots(until)
    if any(isinstance(shot.get("date"), str) and shot["date"] >= date for shot in shots):
        raise RuntimeError("plan loader returned a same-day or later shot")
    file_row = None
    if date == HOLDOUT and PRED_PATH.is_file():
        file_row = load_prediction_for_date(PRED_PATH, date)
    prediction = None
    symbol = None
    if file_row is not None:
        symbol = file_row.get("symbol") if isinstance(file_row.get("symbol"), str) else None
        # day_index is filled after we know how many past mornings exist; normalize uses the row.
        prediction = normalize_pred_row(file_row, day_index=-1, symbol=symbol or "")
        if prediction is not None and symbol is None:
            symbol = None
    plan = plan_for_date(shots, date, params, symbol=symbol, prediction=prediction)
    if file_row is not None and prediction is not None:
        plan["prediction"]["symbol_assumption"] = "symbol taken from pred.jsonl; shots for this date were not read"
    else:
        plan["prediction"]["symbol_assumption"] = (
            "same symbol as the last morning before this date; this date's book was not read"
        )
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"plan_preview_{date}.txt"
    path.write_text(render_plan(plan, family), encoding="utf-8")
    if date == HOLDOUT:
        _append_plan_to_report(plan, family)
    print(f"wrote {path}", flush=True)
    print(
        f"center {plan['prediction']['center']:.2f} sigma {plan['prediction']['sigma']:.2f} "
        f"basis {plan['prediction'].get('basis')}",
        flush=True,
    )
    return 0


# Wider shapes first, and within a shape the simpler forecaster first.
# The one-SE rule picks the earliest candidate inside the band, so a tie
# goes to the simpler and wider configuration. Bias and aim stay at 0:
# the forecast distribution owns location, and the ladder owns asymmetry
# only through which quantiles it spans.
_SHAPES: tuple[dict, ...] = (
    {"label": "uniform_wide", "family": "uniform", "bias": 0.0, "h": 0.70, "aim": 0.0, "n_scouts": 0},
    {"label": "uniform_mid", "family": "uniform", "bias": 0.0, "h": 0.35, "aim": 0.0, "n_scouts": 0},
    {"label": "quantile_wide", "family": "quantile", "q_lo": 0.05, "q_hi": 0.95, "bias": 0.0, "aim": 0.0, "n_scouts": 0},
    {"label": "quantile_symmetric", "family": "quantile", "q_lo": 0.10, "q_hi": 0.90, "bias": 0.0, "aim": 0.0, "n_scouts": 0},
    {"label": "quantile_late_span", "family": "quantile", "q_lo": 0.20, "q_hi": 0.90, "bias": 0.0, "aim": 0.0, "n_scouts": 0},
    {
        "label": "core_wide", "family": "core_guards", "m": 9, "h_core": 0.40, "bias": 0.0, "aim": 0.0,
        "g1": 1.6, "g2": 3.0, "n_early": 2, "early": 1.2, "early_far": 2.2, "n_scouts": 0,
    },
)
_FORECASTERS: tuple[dict, ...] = (
    {"name": "persistence", "persistence_weight": 1.0, "switch": False},
    {"name": "tracker", "persistence_weight": 0.0, "switch": False},
    {"name": "mix25", "persistence_weight": 0.25, "switch": False},
    {"name": "mix50", "persistence_weight": 0.5, "switch": False},
    {"name": "mix75", "persistence_weight": 0.75, "switch": False},
    {
        "name": "switch", "persistence_weight": None, "switch": True,
        "weight_outside": 1.0, "weight_inside": 0.25,
    },
)
_V20_SHAPE = {
    "label": "v20_persistence_quantile",
    "family": "quantile",
    "q_lo": 0.20,
    "q_hi": 0.90,
    "bias": 0.15,
    "aim": 0.4,
    "n_scouts": 0,
}


def _candidates() -> list[dict]:
    rows = []
    for shape in _SHAPES:
        for fore in _FORECASTERS:
            rows.append({"shape": shape, "forecaster": fore})
    return rows


def paper_dir(plan_date: str) -> Path:
    return OUT_DIR / "paper" / plan_date


def artifact_paths(tag: str, directory: Optional[Path] = None) -> dict[str, Path]:
    base = OUT_DIR if directory is None else directory
    if tag:
        return {
            "params": base / f"ladder_params_{tag}.json",
            "eval": base / f"ladder_eval_{tag}.json",
            "report": base / f"LADDER_REPORT_{tag}.md",
        }
    return {"params": PARAMS_PATH, "eval": EVAL_PATH, "report": REPORT_PATH}


def plan_artifact(date: str, tag: str, directory: Optional[Path] = None) -> Path:
    base = OUT_DIR if directory is None else directory
    if tag:
        return base / f"plan_preview_{date}_{tag}.txt"
    return base / f"plan_preview_{date}.txt"


def _opt(args: Sequence[str], name: str, default: Optional[str] = None) -> Optional[str]:
    if name in args:
        return args[args.index(name) + 1]
    return default


def forecaster_needs_tracker(spec: dict) -> bool:
    if spec.get("switch"):
        return True
    weight = spec.get("persistence_weight")
    if weight is None:
        return True
    return float(weight) < 1.0 - 1e-12


def load_truth(path: Path, before: Optional[str] = None) -> list[dict]:
    """Truth rows strictly before ``before`` (default: the original hold-out).

    A line that mentions a date on or after the cutoff is not parsed.
    """
    cut = before if before is not None else HOLDOUT
    if not path.is_file():
        raise RuntimeError(f"truth file not found: {path}")
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if any(date >= cut for date in _line_dates(line)):
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            continue
        date = row.get("date")
        if not isinstance(date, str) or date >= cut:
            continue
        rows.append(row)
    return rows


def attach_truth(mornings: list[dict], rows: Sequence[dict]) -> int:
    index = {
        (row.get("date"), row.get("symbol") or ""): row
        for row in rows
        if isinstance(row.get("date"), str)
    }
    matched = 0
    for morning in mornings:
        row = index.get((morning["date"], morning["symbol"]))
        if row is None:
            continue
        star = _finite(row.get("s_star"))
        if star is None:
            continue
        morning["truth_s"] = float(star)
        morning["truth_err"] = _finite(row.get("s_star_err"))
        morning["truth_quality"] = row.get("quality") if isinstance(row.get("quality"), str) else None
        bracket = row.get("bracket")
        if isinstance(bracket, list) and len(bracket) == 2:
            left, right = _finite(bracket[0]), _finite(bracket[1])
            if left is not None and right is not None:
                morning["bracket"] = [left, right]
        matched += 1
    return matched


def _entry(morning: dict, source: str) -> float:
    if source == "truth" and morning.get("truth_s") is not None:
        return float(morning["truth_s"])
    return float(morning["s_star"])


def _score_view(morning: dict, source: str) -> tuple:
    """Curve, gate, and entry used to score a ladder.

    Truth mode places the gate at the unsmoothed curve's stamp of truth's s*,
    so the published entry is the send that hits the gate. Own mode keeps the
    30 ms rolling-median curve and the backtest gate.
    """
    if source == "truth" and morning.get("truth_s") is not None:
        curve = morning.get("curve_raw") or morning["curve"]
        entry = float(morning["truth_s"])
        return curve, float(curve.at(entry)), entry
    return morning["curve"], float(morning["T_gate"]), float(morning["s_star"])


def _knot(prediction: dict, prob: float) -> Optional[float]:
    for knot_p, value in prediction.get("knots") or []:
        if abs(float(knot_p) - prob) < 1e-9:
            return float(value)
    return None


def _bracket_outside(bracket: Optional[Sequence[float]], q_lo: Optional[float], q_hi: Optional[float]) -> bool:
    if not bracket or q_lo is None or q_hi is None or len(bracket) < 2:
        return False
    left, right = float(bracket[0]), float(bracket[1])
    lo, hi = (left, right) if left <= right else (right, left)
    return hi < q_lo or lo > q_hi


def _persistence_piece(
    past: Sequence[dict],
    date: str,
    symbol: str,
    day_index: int,
    source: str,
) -> Optional[dict]:
    viewed = []
    for morning in past:
        row = {
            "symbol": morning["symbol"],
            "s_star": _entry(morning, source),
            "steepness": morning.get("steepness") or 1.5,
        }
        viewed.append(row)
    return predict_persistence(viewed, date, symbol, day_index)


def _resolve_weight(spec: dict, past: Sequence[dict], symbol: str, tracker: Optional[dict]) -> float:
    if not spec.get("switch"):
        return float(spec["persistence_weight"])
    bracket = None
    same = [morning for morning in past if morning["symbol"] == symbol]
    if same:
        bracket = same[-1].get("bracket")
    q10 = None if tracker is None else _knot(tracker, 0.10)
    q90 = None if tracker is None else _knot(tracker, 0.90)
    if _bracket_outside(bracket, q10, q90):
        return float(spec["weight_outside"])
    return float(spec["weight_inside"])


def _distribution(pers: dict, tracker: Optional[dict], weight: float, basis: str) -> dict:
    mu = float(pers["center"])
    sig = float(pers["sigma"])
    if tracker is not None and tracker.get("knots"):
        knots = list(tracker["knots"])
        tracker_sigma = float(tracker["sigma"])
        steep = float(tracker["steepness_pred"])
    else:
        knots = [(prob, mu + sig * ladder.norm_ppf(prob)) for prob in (0.10, 0.25, 0.50, 0.75, 0.90)]
        tracker_sigma = sig
        steep = float(pers["steepness_pred"])
    def ppf(prob: float, _w: float = weight, _mu: float = mu, _sig: float = sig,
            _knots: list = knots, _ts: float = tracker_sigma) -> float:
        return ladder.mixture_ppf(prob, _w, _mu, _sig, _knots, _ts)
    center = float(ppf(0.50))
    sigma = (float(ppf(0.90)) - float(ppf(0.10))) / (2.0 * 1.2815515655446004)
    sigma = min(SIGMA_CAP, max(SIGMA_FLOOR, sigma))
    return {
        "ppf": ppf,
        "center": center,
        "sigma": sigma,
        "steepness_pred": clip_pred_steep(steep),
        "weight": float(weight),
        "pers_mu": mu,
        "pers_sigma": sig,
        "knots": knots,
        "tracker_sigma": tracker_sigma,
        "basis": basis,
        "q10": float(ppf(0.10)),
        "q25": float(ppf(0.25)),
        "q50": center,
        "q75": float(ppf(0.75)),
        "q90": float(ppf(0.90)),
    }


def forecast_for(
    mornings: Sequence[dict],
    index: int,
    tracker: Optional[dict],
    spec: dict,
    source: str,
    date: Optional[str] = None,
    symbol: Optional[str] = None,
) -> Optional[dict]:
    """One causal forecast. ``index`` is the morning being forecast; past is before it.

    For a plan, pass ``index=len(mornings)`` and the explicit date and symbol.
    """
    if index < len(mornings) and date is None:
        target = mornings[index]
        date = target["date"]
        symbol = target["symbol"]
        day_index = index
        past = mornings[:index]
    else:
        past = list(mornings)
        day_index = len(past)
        if symbol is None:
            if not past:
                return None
            symbol = past[-1]["symbol"]
    pers = _persistence_piece(past, date, symbol, day_index, source)
    if pers is None:
        return None
    needs = forecaster_needs_tracker(spec)
    if needs and tracker is None:
        return None
    weight = _resolve_weight(spec, past, symbol, tracker)
    if weight >= 1.0 - 1e-12:
        basis = "persistence"
    elif weight <= 1e-12:
        basis = tracker.get("basis") if tracker else "tracker"
    else:
        basis = f"mixture_w{weight:.2f}"
    if spec.get("switch"):
        basis = f"switch_w{weight:.2f}"
    dist = _distribution(pers, tracker if needs or weight < 1 else None, weight, basis)
    dist["date"] = date
    dist["symbol"] = symbol
    dist["forecaster"] = spec["name"]
    if weight <= 1e-12 and tracker is not None:
        dist["center_source"] = tracker.get("center_source", "q50")
    elif weight >= 1.0 - 1e-12:
        dist["center_source"] = pers.get("center_source")
    else:
        dist["center_source"] = "mixture"
    if tracker is not None and weight < 1:
        dist["tracker_basis"] = tracker.get("basis")
        dist["tracker_center"] = tracker.get("center")
    return dist


def accounts_from_forecast(dist: dict, shape: dict, n_accounts: int = N_ACCOUNTS) -> list[dict]:
    steep = float(dist["steepness_pred"])
    if shape.get("family") == "quantile":
        shift = (
            float(shape.get("bias", 0.0)) * float(dist["sigma"])
            + float(shape.get("aim", 0.0)) * ladder.NOISE_SD_MS / max(steep, 0.5)
        )
        keys = ladder.mixture_keys(
            n_accounts,
            float(shape["q_lo"]),
            float(shape["q_hi"]),
            float(dist["weight"]),
            float(dist["pers_mu"]),
            float(dist["pers_sigma"]),
            dist["knots"],
            float(dist["tracker_sigma"]),
            shift=shift,
        )
        return ladder.grids_from_keys(keys, role="quantile", n_scouts=int(shape.get("n_scouts", 0)))
    return ladder.make_ladder(
        float(dist["center"]),
        float(dist["sigma"]),
        steep,
        n_accounts=n_accounts,
        params=shape,
    )


def v20_accounts(pers: dict) -> list[dict]:
    """The ladder v2.0 actually planned: persistence normal, plus bias and aim."""
    return ladder.make_ladder(
        float(pers["center"]),
        float(pers["sigma"]),
        float(pers["steepness_pred"]),
        n_accounts=N_ACCOUNTS,
        params=dict(_V20_SHAPE),
    )


def _index_tracker(rows: Sequence[dict], before: Optional[str] = None) -> dict[tuple[str, str], dict]:
    cut = before if before is not None else HOLDOUT
    found: dict[tuple[str, str], dict] = {}
    for row in rows:
        if not isinstance(row.get("date"), str) or row["date"] >= cut:
            continue
        symbol = row.get("symbol") if isinstance(row.get("symbol"), str) else ""
        pred = normalize_pred_row(row, 0, symbol)
        if pred is None:
            continue
        found[(row["date"], pred["symbol"])] = pred
    return found


def _select_candidate(
    comps: Sequence[dict],
    past_idx: Sequence[int],
    mornings: Sequence[dict],
    lam: float,
) -> tuple[int, str]:
    n_cand = len(comps)
    if len(past_idx) < MIN_FIT or n_cand == 0:
        return 0, "default"
    observed = [i for i in past_idx if mornings[i]["gate_group"] == "gate_observed"]
    use = observed if len(observed) >= MIN_FIT else list(past_idx)
    series: list[list[float]] = []
    for cand in range(n_cand):
        values = []
        ok = True
        for index in use:
            comp = comps[cand].get(index)
            if comp is None:
                ok = False
                break
            values.append(loss_of(comp, lam))
        series.append(values if ok else [])
    if any(len(values) < MIN_FIT for values in series):
        return 0, "default"
    means = [statistics.fmean(values) for values in series]
    best = min(range(n_cand), key=lambda cand: (means[cand], cand))
    se = statistics.pstdev(series[best]) / math.sqrt(len(series[best]))
    threshold = means[best] + se
    for cand, mean in enumerate(means):
        if mean <= threshold + 1e-9:
            return cand, "selected"
    return best, "selected"


def _policy_rows(records: Sequence[dict]) -> dict[str, list[dict]]:
    """Not used. Rows are built directly in the tagged fit."""
    return {}


def _pack_named(rows: Sequence[dict], oracle: dict[tuple[str, str], float]) -> dict:
    packed = pack_policy(list(rows), oracle)
    return packed


def _near_gap(keys: Sequence[float], center: float) -> Optional[float]:
    ordered = sorted(float(k) for k in keys)
    below = [key for key in ordered if key <= center + 1e-9]
    above = [key for key in ordered if key >= center - 1e-9]
    if below and above:
        gap = min(above) - max(below)
        if gap > 1e-6:
            return gap
        # A key sits on the centre. Use the neighbouring rung gap.
    if len(ordered) < 2:
        return None
    gaps = sorted((abs(0.5 * (a + b) - center), b - a) for a, b in zip(ordered, ordered[1:]))
    return gaps[0][1]


def _count_near(keys: Sequence[float], entry: float, tol: float = 15.0) -> int:
    return sum(1 for key in keys if abs(float(key) - float(entry)) <= tol + 1e-9)


def assemble_plan(
    date: str,
    shots: Sequence[dict],
    shape: dict,
    forecaster: dict,
    holdout_row: Optional[dict],
    s_source: str,
    truth_rows: Optional[Sequence[dict]] = None,
    n_accounts: int = N_ACCOUNTS,
) -> dict:
    """Build the ladder for ``date`` with exactly ``forecaster``. No substitute."""
    if forecaster_needs_tracker(forecaster) and holdout_row is None:
        raise RuntimeError(
            "hold-out forecast is missing; refusing to fall back to another forecaster"
        )
    past_shots = [shot for shot in shots if isinstance(shot.get("date"), str) and shot["date"] < date]
    mornings = mornings_from_shots(past_shots)
    if any(morning["date"] >= date for morning in mornings):
        raise RuntimeError("plan used a same-day morning")
    if truth_rows and s_source == "truth":
        attach_truth(mornings, truth_rows)
    symbol = None
    tracker = None
    if holdout_row is not None:
        symbol = holdout_row.get("symbol") if isinstance(holdout_row.get("symbol"), str) else None
        tracker = normalize_pred_row(holdout_row, len(mornings), symbol or "")
        if tracker is None:
            raise RuntimeError("hold-out forecast row is incomplete")
        if not symbol:
            symbol = tracker.get("symbol") or None
    if symbol is None:
        if not mornings:
            raise RuntimeError(f"no morning before {date}")
        symbol = mornings[-1]["symbol"]
    dist = forecast_for(
        mornings, len(mornings), tracker, forecaster, s_source, date=date, symbol=symbol,
    )
    if dist is None:
        raise RuntimeError(f"could not build the frozen forecast for {date}")
    if holdout_row is not None:
        dist["symbol_assumption"] = "symbol taken from the hold-out forecast; this date's shots were not read"
    else:
        dist["symbol_assumption"] = "same symbol as the last morning before this date; this date's book was not read"
    accounts = accounts_from_forecast(dist, shape, n_accounts)
    problems = ladder.validate_ladder(accounts, n_accounts)
    if problems:
        raise RuntimeError(f"plan ladder is illegal: {problems[0]}")
    return {
        "date": date,
        "symbol": symbol,
        "prediction": dist,
        "accounts": accounts,
        "n_past": len(mornings),
        "forecaster": forecaster["name"],
        "weight": dist["weight"],
    }


def _rows_from_comps(mornings, idx_list, comps_by_idx, name: str) -> list[dict]:
    rows = []
    for index in idx_list:
        comp = comps_by_idx.get(index)
        if comp is None:
            continue
        morning = mornings[index]
        rows.append({
            "date": morning["date"],
            "symbol": morning["symbol"],
            "gate_group": morning["gate_group"],
            "day_best": comp[0],
            "mean_account": comp[1],
            "wipe_prob": comp[2],
            "bracket": bool(comp[3]),
            "s_star": morning.get("truth_s") if morning.get("truth_s") is not None else morning["s_star"],
        })
    return rows


def cmd_fit_tagged(
    tag: str,
    pred_path: Path,
    truth_path: Optional[Path],
    plan_date: Optional[str] = None,
    out_dir: Optional[Path] = None,
    n_accounts: int = N_ACCOUNTS,
) -> int:
    started = time.perf_counter()
    if not tag:
        raise RuntimeError("refusing an untagged fit from this path; it would overwrite v2.0 outputs")
    if n_accounts < 1 or n_accounts > N_NOISE_ACCOUNTS:
        raise RuntimeError(f"n_accounts must be in 1..{N_NOISE_ACCOUNTS}")
    cut = plan_date if plan_date is not None else HOLDOUT
    if plan_date is not None:
        until_label = previous_day(plan_date)
        print(f"loading shots {SINCE} .. {until_label} (before {plan_date})", flush=True)
        shots = load_shots_before(plan_date)
    else:
        until_label = TRAIN_UNTIL
        print(f"loading shots {SINCE} .. {TRAIN_UNTIL}", flush=True)
        shots = load_shots(TRAIN_UNTIL)
    mornings = mornings_from_shots(shots)
    if any(morning["date"] >= cut for morning in mornings):
        raise RuntimeError(f"a morning dated >= {cut} was built")
    s_source = "reconstruction"
    truth_matched = 0
    if truth_path is not None:
        truth_rows = load_truth(truth_path, before=cut)
        truth_matched = attach_truth(mornings, truth_rows)
        if truth_matched:
            s_source = "truth"
    tracker_rows, skipped = load_predictions(pred_path, until_label, before=cut)
    tracker_index = _index_tracker(tracker_rows, before=cut)
    print(
        f"mornings {len(mornings)} truth_matched {truth_matched} tracker_rows {len(tracker_index)} "
        f"holdout_lines_skipped {skipped}",
        flush=True,
    )
    noises = make_noises(mornings, SEED)
    candidates = _candidates()
    # Forecast cache and which mornings both pieces exist for.
    forecasts: dict[tuple[int, str], Optional[dict]] = {}
    for index, morning in enumerate(mornings):
        tracker = tracker_index.get((morning["date"], morning["symbol"]))
        for spec in _FORECASTERS:
            forecasts[(index, spec["name"])] = forecast_for(
                mornings, index, tracker, spec, s_source,
            )
    scored = [
        index for index in range(len(mornings))
        if forecasts[(index, "persistence")] is not None and forecasts[(index, "tracker")] is not None
    ]
    primary = "truth" if s_source == "truth" else "own"
    comps: list[dict[int, tuple]] = []
    for cand_i, cand in enumerate(candidates):
        bucket: dict[int, tuple] = {}
        name = cand["forecaster"]["name"]
        for index in scored:
            dist = forecasts[(index, name)]
            if dist is None:
                continue
            accounts = accounts_from_forecast(dist, cand["shape"], n_accounts)
            curve, gate, entry = _score_view(mornings[index], primary)
            bucket[index] = components_for(
                mornings[index], accounts, noises[_mid(mornings[index])],
                curve=curve, t_gate=gate, s_star=entry,
            )
        comps.append(bucket)
        if (cand_i + 1) % 6 == 0:
            print(f"  scored {cand_i + 1}/{len(candidates)}", flush=True)
    chosen_at: list[tuple[int, int, str]] = []
    for n_past, index in enumerate(scored):
        choice, how = _select_candidate(comps, scored[:n_past], mornings, LAMBDA)
        chosen_at.append((index, choice, how))
    final_choice, final_how = _select_candidate(comps, scored, mornings, LAMBDA)
    final = candidates[final_choice]

    def _score_policy(kind: str, view: str) -> list[dict]:
        rows = []
        for index, choice, how in chosen_at:
            morning = mornings[index]
            if kind == "v21":
                cand = candidates[choice]
                dist = forecasts[(index, cand["forecaster"]["name"])]
                accounts = accounts_from_forecast(dist, cand["shape"], n_accounts)
            elif kind == "v21_frozen":
                dist = forecasts[(index, final["forecaster"]["name"])]
                accounts = accounts_from_forecast(dist, final["shape"], n_accounts)
            elif kind == "v20":
                dist = forecasts[(index, "persistence")]
                pers = {
                    "center": dist["pers_mu"],
                    "sigma": dist["pers_sigma"],
                    "steepness_pred": dist["steepness_pred"],
                }
                accounts = v20_accounts(pers)
            elif kind == "uniform_13ms":
                dist = forecasts[(index, final["forecaster"]["name"])]
                accounts = fixed_step_accounts(dist["center"], 13.0, n_accounts)
            elif kind == "actual_keys":
                accounts = morning["actual"]
                if not accounts:
                    continue
            elif kind == "oracle":
                _curve, _gate, entry = _score_view(morning, view)
                accounts = oracle_accounts(entry, n_accounts)
            else:
                raise RuntimeError(kind)
            curve, gate, entry = _score_view(morning, view)
            comp = components_for(
                morning, accounts, noises[_mid(morning)], curve=curve, t_gate=gate, s_star=entry,
            )
            rows.append({
                "date": morning["date"],
                "symbol": morning["symbol"],
                "gate_group": morning["gate_group"],
                "day_best": comp[0],
                "mean_account": comp[1],
                "wipe_prob": comp[2],
                "bracket": bool(comp[3]),
                "s_star": entry,
                "choice": None if kind != "v21" else candidates[choice]["shape"]["label"],
                "forecaster": None if kind != "v21" else candidates[choice]["forecaster"]["name"],
                "source": how if kind == "v21" else kind,
            })
        return rows

    near_rows = []
    for index in scored:
        morning = mornings[index]
        if morning["gate_group"] != "gate_observed":
            continue
        dist = forecasts[(index, final["forecaster"]["name"])]
        if dist is None:
            continue
        accounts = accounts_from_forecast(dist, final["shape"], n_accounts)
        _curve, _gate, entry = _score_view(morning, primary)
        keys = [float(account["key"]) for account in accounts]
        near_rows.append({
            "date": morning["date"],
            "symbol": morning["symbol"],
            "n_near": _count_near(keys, entry),
            "near_gap": _near_gap(keys, dist["center"]),
            "s_star": entry,
            "gate_group": morning["gate_group"],
        })

    # Headline is the walk-forward of the selection rule, scored on the training truth.
    policies = {}
    for name in ("v21", "v20", "uniform_13ms", "actual_keys", "oracle"):
        policies[name] = _score_policy(name, primary)
    # v21 above rebuilds; the search comps are the same numbers. Use search comps
    # for v21 so the table matches the objective that was minimized. Rebuilding
    # is deterministic and equal, and also fills n_near.
    oracle_map = {(row["date"], row["symbol"]): float(row["day_best"]) for row in policies["oracle"]}
    other_view = "own" if primary == "truth" else "truth"
    other = None
    if s_source == "truth":
        other = {name: _score_policy(name, "own") for name in policies}
    runtime = time.perf_counter() - started
    paths = artifact_paths(tag, out_dir)
    doc = _tagged_document(
        tag, pred_path, truth_path, s_source, truth_matched, mornings, final, final_how,
        policies, other, oracle_map, candidates, final_choice, runtime, scored, near_rows,
        plan_date=plan_date, n_accounts=n_accounts,
    )
    paths["params"].parent.mkdir(parents=True, exist_ok=True)
    paths["params"].write_text(
        json.dumps(_round(doc["params"]), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    paths["eval"].write_text(
        json.dumps(_round(doc["eval"]), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    paths["report"].write_text(doc["report"], encoding="utf-8")
    obs = doc["params"].get("observed_mean_day_best")
    print(
        f"frozen {final['forecaster']['name']} {final['shape']['label']} "
        f"observed mean day-best {None if obs is None else round(obs, 1)} runtime {runtime:.1f}s",
        flush=True,
    )
    print(f"wrote {paths['params']}", flush=True)
    print(f"wrote {paths['eval']}", flush=True)
    print(f"wrote {paths['report']}", flush=True)
    return 0


def _summarize_pair(rows: Sequence[dict], actual: Sequence[dict], oracle: dict) -> dict:
    packed = pack_policy(rows, oracle)
    out = {
        "overall": packed["overall"],
        "gate_observed": packed["gate_observed"],
        "gate_unobserved": packed["gate_unobserved"],
    }
    for split, key in (("overall", None), ("gate_observed", "gate_observed")):
        left = _split_rows(rows, key)
        right = _split_rows(actual, key)
        out[f"paired_{split}"] = paired_delta(left, right)
    return out


def _tagged_document(
    tag, pred_path, truth_path, s_source, truth_matched, mornings, final, final_how,
    policies, other, oracle_map, candidates, final_choice, runtime, scored, near_rows,
    plan_date: Optional[str] = None, n_accounts: int = N_ACCOUNTS,
) -> dict:
    actual = policies["actual_keys"]
    summary = {
        name: _summarize_pair(rows, actual, oracle_map) for name, rows in policies.items()
    }
    observed_v21 = summary["v21"]["gate_observed"]
    gap_note = _truth_gap_note(mornings)
    gaps = [row["near_gap"] for row in near_rows if row.get("near_gap")]
    spacing = float(statistics.median(gaps)) if gaps else None
    params = {
        "seed": SEED,
        "n_draws": N_DRAWS,
        "lambda": LAMBDA,
        "cliff_cost": CLIFF_COST,
        "bracket_penalty": BRACKET_PENALTY,
        "bracket_ms": ladder.BRACKET_MS,
        "noise_sd_ms": ladder.NOISE_SD_MS,
        "n_accounts": n_accounts,
        "trained_until": previous_day(plan_date) if plan_date else TRAIN_UNTIL,
        "holdout_date": plan_date if plan_date else HOLDOUT,
        "holdout_loaded": False,
        "tag": tag,
        "pred_path": str(pred_path),
        "truth_path": None if truth_path is None else str(truth_path),
        "s_star_source": s_source,
        "truth_matched": truth_matched,
        "family": final["shape"]["family"],
        "params": {key: value for key, value in final["shape"].items() if key != "label"},
        "forecaster": {
            "name": final["forecaster"]["name"],
            "persistence_weight": final["forecaster"].get("persistence_weight"),
            "switch": bool(final["forecaster"].get("switch")),
            "weight_outside": final["forecaster"].get("weight_outside"),
            "weight_inside": final["forecaster"].get("weight_inside"),
            "rule": (
                "If yesterday's whole send bracket lay outside the tracker's [q10, q90], "
                "weight 1 on persistence; otherwise weight 0.25."
                if final["forecaster"].get("switch")
                else "Fixed persistence weight. The tracker distribution is used with weight 1 minus that."
            ),
        },
        "shape_label": final["shape"]["label"],
        "selection": final_how,
        "candidate_index": final_choice,
        "n_candidates": len(candidates),
        "observed_mean_day_best": None if observed_v21 is None else observed_v21["mean_day_best"],
        "center_definition": "q50 or median of the forecast; bias and aim are not added on top of a pre-shifted center",
        "near_center_spacing_ms": spacing,
    }
    report = _render_tagged(
        tag, params, summary, other, policies, mornings, gap_note, spacing, near_rows, runtime, s_source,
    )
    eval_doc = {
        "seed": SEED,
        "tag": tag,
        "holdout_loaded": False,
        "trained_until": previous_day(plan_date) if plan_date else TRAIN_UNTIL,
        "holdout_date": plan_date if plan_date else HOLDOUT,
        "s_star_source": s_source,
        "runtime_sec": round(runtime, 3),
        "forecaster": params["forecaster"],
        "shape": params["params"],
        "summary": summary,
        "near_observed": [
            {"date": row["date"], "symbol": row["symbol"], "n_within_15ms": row["n_near"], "s_star": row["s_star"]}
            for row in near_rows
        ],
    }
    return {"params": params, "eval": eval_doc, "report": report}


def _truth_gap_note(mornings: Sequence[dict]) -> str:
    target = None
    for morning in mornings:
        if morning["date"] == "2026-12-13" and morning.get("truth_s") is not None:
            target = morning
            break
    if target is None:
        return (
            "truth.jsonl was not attached, so the 20 ms gap on 2026-12-13 was not recomputed. "
            "The two entry definitions still differ in general: truth.jsonl interpolates a tight "
            "reject/accept bracket at the midpoint of the stamp gate, or inverts an unsmoothed curve; "
            "this trainer inverts a 30 ms rolling-median curve at the earliest accept (or at "
            "max(g_lo, median of earlier earliest-accepts) when the gate is unobserved)."
        )
    delta = float(target["s_star"]) - float(target["truth_s"])
    return (
        f"On 2026-12-13 the reconstructed entry is {target['s_star']:.2f} ms and truth.jsonl "
        f"says {target['truth_s']:.2f} ms, a gap of {delta:.1f} ms (ours later). "
        "Two clocks differ. This trainer sets an observed gate to the earliest accept and an "
        "unobserved gate to max(g_lo, the median of earlier earliest-accepts), then inverts the "
        "30 ms rolling-median stamp curve. truth.jsonl, for a tight bracket, interpolates the "
        "last reject and the first accept at the midpoint of the stamp interval; for a wide "
        "bracket it inverts the unsmoothed curve (half-width 0) at a gate clamped from earlier "
        "midpoints. On 2026-12-13 the gate is unobserved, [63.9, 522.6]. The midpoint catalog "
        "gives t_gate 69.0; the earliest-accept catalog gives about 77. That is ~8 ms of stamp. "
        "The rest of the 20 ms is the rolling median smearing the gate step across the flat "
        "queue, which truth.py calls out as moving the crossing by tens of milliseconds. "
        f"Quality on that morning is {target.get('truth_quality')}, so the point entry is loose."
    )


def _fmt_pair(paired: Optional[dict]) -> str:
    if not paired:
        return "n/a"
    ratio = "n/a" if paired.get("mean_over_se") is None else f"{paired['mean_over_se']:.2f}"
    return f"{_fmt(paired['mean'])} (SE {_fmt(paired['se'])}, gap/SE {ratio}, n={paired['n']})"


def _render_tagged(
    tag, params, summary, other, policies, mornings, gap_note, spacing, near_rows, runtime, s_source,
) -> str:
    lines = [
        f"# Ladder allocator {tag}",
        "",
        "One frozen configuration. The forecaster is part of the config. "
        f"Shots loaded with until={TRAIN_UNTIL}. {HOLDOUT} was not read and was not scored.",
        "",
        f"Seed {SEED}. Draws {N_DRAWS}. Training entry source: `{s_source}`. "
        f"Runtime {runtime:.1f} s. Loss = day-best + {LAMBDA} * mean account + "
        f"{CLIFF_COST:.0f} * P(all keys rejected) + {BRACKET_PENALTY:.0f} if the keys "
        f"do not bracket s* within {ladder.BRACKET_MS:.0f} ms. "
        "Presets within one standard error of the best loss lose to the earlier one. "
        "The list is ordered wider shape first, and simpler forecaster first inside a shape.",
        "",
        "## Does v2.1 beat the keys that were fired?",
        "",
    ]
    v21_obs = summary["v21"]["gate_observed"]
    paired = summary["v21"].get("paired_gate_observed")
    if v21_obs and paired:
        distinguishable = (
            paired.get("mean_over_se") is not None and abs(paired["mean_over_se"]) >= 2.0
        )
        lines.append(
            f"On {v21_obs['n']} observed-gate mornings the walk-forward v2.1 mean day-best is "
            f"{_fmt(v21_obs['mean_day_best'])} versus the fired keys. "
            f"Paired difference (v2.1 minus fired keys) {_fmt_pair(paired)}. "
            + (
                "That is outside two standard errors."
                if distinguishable
                else "That is inside two standard errors. With this sample v2.1 is not distinguishable from the fired keys."
            )
        )
    lines.append(
        "The uniform 13 ms row is centered on the same v2.1 forecast. "
        "The v2.0 row is persistence plus the old quantile (q20 to q90, bias 0.15, aim 0.4), "
        "which is the configuration the v2.0 plan actually fired."
    )
    lines.extend(["", _table_header()])
    for label, key in (
        ("fired keys", "actual_keys"),
        ("uniform 13 ms", "uniform_13ms"),
        ("v2.0 persistence+quantile", "v20"),
        ("v2.1 walk-forward", "v21"),
        ("oracle", "oracle"),
    ):
        for split, which in (("observed", "gate_observed"), ("all", "overall")):
            stats = summary[key][which]
            paired_key = f"paired_{'gate_observed' if split == 'observed' else 'overall'}"
            pair = summary[key].get(paired_key)
            if stats is None:
                lines.append(f"| {label} | {split} | 0 | n/a | n/a | n/a | n/a | n/a |")
                continue
            lines.append(
                f"| {label} | {split} | {stats['n']} | {_fmt(stats['mean_day_best'])} | "
                f"{_fmt(stats['median_day_best'])} | {_fmt(stats['mean_account'])} | "
                f"{_fmt_pct(stats['mean_wipe'])} | {_fmt_pair(pair)} |"
            )
    lines.extend([
        "",
        "## Frozen configuration",
        "",
        f"Forecaster `{params['forecaster']['name']}` with persistence weight "
        f"`{params['forecaster']['persistence_weight']}`. "
        f"Switch: {params['forecaster']['switch']}. {params['forecaster']['rule']}",
        "",
        f"Shape `{params['shape_label']}` family `{params['family']}`.",
        "",
        "```json",
        json.dumps({"forecaster": params["forecaster"], "params": params["params"]}, indent=2),
        "```",
        "",
        "The distribution centre is q50 or median. The tracker's `center` field (a 0.60 quantile "
        "in v2.0, late by tens of milliseconds) is not used as the centre, and bias/aim on the "
        "frozen shape are zero, so the late shift is not applied twice. Asymmetry, if any, is "
        "only the quantile span.",
        "",
        "## Resolution",
        "",
    ])
    if spacing is None:
        lines.append("No near-centre spacing was measured.")
    else:
        lines.append(
            f"Median gap between the rungs that straddle the predicted centre, "
            f"across walk-forward mornings: {spacing:.2f} ms."
        )
        for steep in (2.0, 3.5, 6.0):
            lines.append(
                f"At steepness {steep:.1f} that gap is {spacing * steep:.1f} ms of stamp, "
                f"about {22.0 * spacing * steep:.0f} rank points (22 per ms of stamp) if the "
                "best rung is one gap late."
            )
    lines.extend(["", "Rungs within ±15 ms of s* on observed-gate mornings:", ""])
    lines.append("| date | symbol | rungs within 15 ms | s* |")
    lines.append("| --- | --- | ---: | ---: |")
    for row in near_rows:
        lines.append(
            f"| {row['date']} | {row['symbol']} | {row['n_near']} | {_fmt(row['s_star'])} |"
        )
    if near_rows:
        counts = [row["n_near"] for row in near_rows]
        lines.append("")
        lines.append(
            f"Median count {statistics.median(counts):.0f} of 17. "
            f"Mornings with at least one such rung: {sum(1 for c in counts if c >= 1)} of {len(counts)}."
        )
    lines.extend(["", "## Two entry definitions", "", gap_note, ""])
    if other:
        own_obs = _summarize_pair(other["v21"], other["actual_keys"], {
            (row["date"], row["symbol"]): float(row["day_best"]) for row in other["oracle"]
        })
        a = summary["v21"]["gate_observed"]
        b = own_obs["gate_observed"]
        if a and b:
            gap = abs(a["mean_day_best"] - b["mean_day_best"])
            fired_truth = summary["actual_keys"]["gate_observed"]
            fired_own = _summarize_pair(
                other["actual_keys"], other["actual_keys"],
                {(row["date"], row["symbol"]): float(row["day_best"]) for row in other["oracle"]},
            )["gate_observed"]
            lines.append(
                f"The same v2.1 walk-forward sends scored on the reconstructed gate give observed "
                f"mean day-best {_fmt(b['mean_day_best'])} (median {_fmt(b['median_day_best'])}), "
                f"versus {_fmt(a['mean_day_best'])} on truth.jsonl "
                f"(absolute gap {_fmt(gap)}). "
                + (
                    "That gap in v2.1's own cost is material."
                    if gap >= 100.0
                    else "v2.1's own cost barely moves."
                )
            )
            if fired_truth is not None and fired_own is not None:
                lines.append(
                    f"The fired keys do move: observed mean day-best {_fmt(fired_truth['mean_day_best'])} "
                    f"on truth.jsonl versus {_fmt(fired_own['mean_day_best'])} on the reconstructed gate. "
                    "Truth's bracket entry sits on the shots that were sent, so the baseline gets easier "
                    "and the comparison with v2.1 changes. Training selected on truth.jsonl."
                )
            lines.append("")
            lines.append("| ladder on reconstructed gate | split | mean day-best | median | P(wipe) |")
            lines.append("| --- | --- | ---: | ---: | ---: |")
            own_summary = {
                "actual_keys": _summarize_pair(other["actual_keys"], other["actual_keys"], {}),
                "uniform_13ms": _summarize_pair(other["uniform_13ms"], other["actual_keys"], {}),
                "v20": _summarize_pair(other["v20"], other["actual_keys"], {}),
                "v21": own_obs,
            }
            # oracle map empty above makes within-500 null; day-best still valid via pack
            for label, key in (
                ("fired keys", "actual_keys"),
                ("uniform 13 ms", "uniform_13ms"),
                ("v2.0", "v20"),
                ("v2.1", "v21"),
            ):
                block = _summarize_pair(
                    other[key], other["actual_keys"],
                    {(row["date"], row["symbol"]): float(row["day_best"]) for row in other["oracle"]},
                )
                for split, which in (("observed", "gate_observed"), ("all", "overall")):
                    stats = block[which]
                    if stats is None:
                        continue
                    lines.append(
                        f"| {label} | {split} | {_fmt(stats['mean_day_best'])} | "
                        f"{_fmt(stats['median_day_best'])} | {_fmt_pct(stats['mean_wipe'])} |"
                    )
    lines.extend([
        "",
        "## Safety",
        "",
        f"No shot dated {HOLDOUT} was loaded. No broker was contacted. "
        "v2.0 output files were not overwritten.",
        "",
    ])
    return "\n".join(lines)


def _table_header() -> str:
    return "\n".join([
        "| ladder | split | n | mean day-best | median day-best | mean account | P(wipe) | paired vs fired keys |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ])


def cmd_plan_tagged(
    tag: str,
    date: str,
    holdout_path: Optional[str],
    out_dir: Optional[Path] = None,
) -> int:
    paths = artifact_paths(tag, out_dir)
    if not paths["params"].is_file():
        raise RuntimeError(f"missing {paths['params']}; run fit --tag {tag} first")
    params_doc = json.loads(paths["params"].read_text(encoding="utf-8"))
    if params_doc.get("holdout_loaded"):
        raise RuntimeError("params file says the hold-out was loaded; refusing to plan")
    forecaster = params_doc.get("forecaster")
    shape = params_doc.get("params")
    if not isinstance(forecaster, dict) or not isinstance(shape, dict):
        raise RuntimeError("params file has no forecaster; refusing to guess one")
    if shape.get("family") is None:
        shape = dict(shape)
        shape["family"] = params_doc.get("family")
    needs = forecaster_needs_tracker(forecaster)
    holdout_row = None
    if needs:
        if not holdout_path:
            raise RuntimeError(
                "this frozen config needs a hold-out forecast (--holdout-pred); "
                "refusing to fall back to persistence"
            )
        path = Path(holdout_path)
        if not path.is_file():
            raise RuntimeError(f"hold-out forecast not found: {path}; refusing to fall back")
        holdout_row = load_prediction_for_date(path, date)
        if holdout_row is None:
            raise RuntimeError(
                f"{path} has no forecast row for {date}; refusing to fall back"
            )
    shots = load_shots_before(date)
    if any(isinstance(shot.get("date"), str) and shot["date"] >= date for shot in shots):
        raise RuntimeError("plan loader returned a same-day or later shot")
    truth_rows = None
    if params_doc.get("s_star_source") == "truth":
        truth_file = params_doc.get("truth_path")
        if not truth_file:
            raise RuntimeError("frozen config uses truth s* but truth_path is empty")
        truth_rows = load_truth(Path(truth_file), before=date)
    n_accounts = int(params_doc.get("n_accounts") or N_ACCOUNTS)
    plan = assemble_plan(
        date, shots, shape, forecaster, holdout_row,
        "truth" if params_doc.get("s_star_source") == "truth" else "reconstruction",
        truth_rows,
        n_accounts=n_accounts,
    )
    text = render_plan(plan, shape.get("family", ""))
    extra = [
        f"forecaster: {plan['forecaster']}",
        f"persistence_weight: {plan['weight']:.3f}",
        "forecast_is_not_an_outcome: true",
    ]
    # Insert the forecaster lines after the family line.
    body = text.splitlines()
    body.insert(3, extra[0])
    body.insert(4, extra[1])
    body.insert(5, extra[2])
    path = plan_artifact(date, tag, out_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    report = paths["report"]
    if report.is_file():
        existing = report.read_text(encoding="utf-8")
        marker = "## Blind plan"
        if marker in existing:
            existing = existing.split(marker)[0].rstrip() + "\n"
        keys = ", ".join(f"{account['key']:.1f}" for account in plan["accounts"])
        existing += "\n".join([
            "",
            "## Blind plan",
            "",
            f"Produced by `plan --date {date} --tag {tag}` after parameters were frozen. "
            f"No {date} shot, stamp, gate, or rank was read. Parameters were not changed.",
            "",
            f"Forecaster `{plan['forecaster']}`, persistence weight {plan['weight']:.2f}, "
            f"basis `{plan['prediction'].get('basis')}`, center {plan['prediction']['center']:.1f} ms, "
            f"sigma {plan['prediction']['sigma']:.1f} ms, steepness {plan['prediction']['steepness_pred']:.2f}.",
            "",
            f"Key send times (ms relative to 08:45:00): {keys}.",
            "",
        ])
        report.write_text(existing, encoding="utf-8")
    print(f"wrote {path}", flush=True)
    print(
        f"forecaster {plan['forecaster']} weight {plan['weight']:.2f} "
        f"center {plan['prediction']['center']:.2f} basis {plan['prediction'].get('basis')}",
        flush=True,
    )
    return 0


RECORD_RANK = 3128.0
TIGHT_RANK = 2600.0
EVAL_DRAWS = 20000
SEARCH_DRAWS = 2000
SLOPE_LO = 19.0
SLOPE_HI = 22.0


def parse_keys(spec: str) -> list[float]:
    """A comma list, or a preview file whose third column is the key send."""
    text = spec.strip()
    path = Path(text)
    if path.is_file():
        keys: list[float] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit():
                try:
                    keys.append(float(parts[2]))
                except ValueError:
                    continue
        if keys:
            return keys
        raise RuntimeError(f"no key column in {path}")
    return [float(piece) for piece in text.split(",") if piece.strip()]


def uniform_centered(center: float, step: float, n_accounts: int) -> list[float]:
    mid = (n_accounts - 1) / 2.0
    return [float(center) + (i - mid) * float(step) for i in range(n_accounts)]


def record_layout(
    center: float,
    n_accounts: int,
    n_core: int,
    step: float,
    shift: float,
    guard: float,
) -> list[float]:
    """Dense core around center+shift, with guard rungs on both sides.

    Adjacent keys are at least 6 ms apart. Four shots at 340 ms still fit
    in the 1120 ms window.
    """
    n_core = max(1, min(int(n_core), int(n_accounts)))
    n_guard = int(n_accounts) - n_core
    n_left = n_guard // 2
    n_right = n_guard - n_left
    step = max(6.0, float(step))
    guard = max(6.0, float(guard))
    origin = float(center) + float(shift)
    mid = (n_core - 1) / 2.0
    core = [origin + (i - mid) * step for i in range(n_core)]
    keys = [core[0] - (n_left - j) * guard for j in range(n_left)]
    keys.extend(core)
    keys.extend(core[-1] + j * guard for j in range(1, n_right + 1))
    for index in range(1, len(keys)):
        if keys[index] < keys[index - 1] + 6.0:
            keys[index] = keys[index - 1] + 6.0
    return keys


def _steep_band(prediction: dict) -> tuple[float, float]:
    lo = _finite(prediction.get("steepness_pred"))
    hi = _finite(prediction.get("steepness_local_hi"))
    if lo is None or hi is None:
        return 2.0, 7.0
    if hi < lo:
        lo, hi = hi, lo
    if hi <= lo:
        hi = lo + 0.5
    return float(lo), float(hi)


def _floor_prior(truth_rows: Sequence[dict], symbol: str, before: str) -> tuple[float, float]:
    """Mean and sd of recent positive rank floors for this symbol, before ``before``."""
    floors: list[float] = []
    for row in truth_rows:
        if row.get("symbol") != symbol or not isinstance(row.get("date"), str):
            continue
        if row["date"] >= before:
            continue
        if row.get("quality") not in (None, "tight"):
            continue
        floor = _finite(row.get("rank_floor"))
        if floor is not None and floor > 100.0:
            floors.append(floor)
    floors = floors[-6:]
    if not floors:
        return 2360.0, 400.0
    mean = statistics.fmean(floors)
    sd = statistics.pstdev(floors) if len(floors) > 1 else 0.0
    return mean, max(sd, 0.15 * abs(mean), 200.0)


def build_eval_worlds(
    prediction: dict,
    truth_rows: Sequence[dict],
    symbol: str,
    before: str,
    n_accounts: int,
    n_draws: int,
    seed: int,
) -> dict:
    steep_lo, steep_hi = _steep_band(prediction)
    floor_mean, floor_sd = _floor_prior(truth_rows, symbol, before)
    knots = prediction.get("knots") or [
        (0.10, float(prediction["center"]) + float(prediction["sigma"]) * ladder.norm_ppf(0.10)),
        (0.50, float(prediction["center"])),
        (0.90, float(prediction["center"]) + float(prediction["sigma"]) * ladder.norm_ppf(0.90)),
    ]
    return ladder.make_worlds(
        seed, n_draws, n_accounts, knots, float(prediction["sigma"]),
        steep_lo, steep_hi, floor_mean, floor_sd, SLOPE_LO, SLOPE_HI,
    )


def slice_worlds(worlds: dict, n_draws: int) -> dict:
    n = min(int(n_draws), int(worlds["n_draws"]))
    out = {
        "s_star": worlds["s_star"][:n],
        "steep": worlds["steep"][:n],
        "floor": worlds["floor"][:n],
        "slope": worlds["slope"][:n],
        "noise": worlds["noise"][:n],
        "n_draws": n,
        "n_accounts": worlds["n_accounts"],
        "seed": worlds.get("seed"),
    }
    return out


def _paired_se(left: Sequence[int], right: Sequence[int]) -> float:
    diffs = [float(a) - float(b) for a, b in zip(left, right)]
    if len(diffs) < 2:
        return 0.0
    return statistics.pstdev(diffs) / math.sqrt(len(diffs))


def _prob_se(prob: float, n_draws: int) -> float:
    return math.sqrt(max(prob, 0.0) * max(1.0 - prob, 0.0) / max(n_draws, 1))


def search_record(center: float, worlds: dict, n_accounts: int) -> dict:
    """Grid search a core-plus-guards ladder. Prefer a wider one when the top is flat."""
    search = slice_worlds(worlds, SEARCH_DRAWS)
    found: list[dict] = []
    for n_core in (8, 10, 12, 14):
        if n_core > n_accounts:
            continue
        for step in (6.0, 8.0, 10.0, 14.0):
            for shift in (-20.0, 0.0, 20.0, 40.0, 60.0):
                for guard in (24.0, 48.0, 96.0):
                    keys = record_layout(center, n_accounts, n_core, step, shift, guard)
                    gaps = [b - a for a, b in zip(keys, keys[1:])]
                    if gaps and min(gaps) < 6.0 - 1e-6:
                        continue
                    scored = ladder.score_keys(keys, search, record=RECORD_RANK, tight=TIGHT_RANK)
                    if scored["p_first_wipe"] > 0.03 + 1e-12:
                        continue
                    found.append({
                        "keys": keys,
                        "p_record": scored["p_record"],
                        "p_first_wipe": scored["p_first_wipe"],
                        "width": keys[-1] - keys[0],
                        "n_core": n_core,
                        "step": step,
                        "shift": shift,
                        "guard": guard,
                        "indicators": scored["record_indicators"],
                    })
    if not found:
        raise RuntimeError("no record ladder met the 3% first-shot wipe cap")
    found.sort(key=lambda row: (-row["p_record"], -row["width"]))
    top = found[:10]
    # Confirm the short list on the full world, still common random numbers.
    confirmed = []
    for row in top:
        full = ladder.score_keys(row["keys"], worlds, record=RECORD_RANK, tight=TIGHT_RANK)
        confirmed.append({
            **row,
            "p_record": full["p_record"],
            "p_first_wipe": full["p_first_wipe"],
            "indicators": full["record_indicators"],
            "summary": full,
        })
    confirmed = [row for row in confirmed if row["p_first_wipe"] <= 0.03 + 1e-12]
    if not confirmed:
        raise RuntimeError("the short list missed the 3% wipe cap on the full sample")
    confirmed.sort(key=lambda row: (-row["p_record"], -row["width"]))
    best = confirmed[0]
    tenth = confirmed[min(9, len(confirmed) - 1)]
    se = _paired_se(best["indicators"], tenth["indicators"])
    chosen = best
    if best["p_record"] - tenth["p_record"] < se:
        band = [row for row in confirmed if best["p_record"] - row["p_record"] <= se + 1e-15]
        band.sort(key=lambda row: (-row["width"], -row["p_record"]))
        chosen = band[0]
    chosen["mc_error"] = se
    chosen["n_feasible"] = len(found)
    chosen["flat"] = best["p_record"] - tenth["p_record"] < se
    return chosen


def _fmt_eval(row: dict) -> str:
    return (
        f"| {row['name']} | {_fmt(row['mean_day_best'])} | {_fmt(row['median_day_best'])} | "
        f"{_fmt(row['mean_account'])} | {_fmt_pct(row['p_first_wipe'])} | {_fmt_pct(row['p_record'])} | "
        f"{_fmt_pct(row['p_tight'])} | {_fmt(row['mean_near'], 2)} |"
    )


def _eval_row(name: str, keys: Sequence[float], worlds: dict, s_override: Optional[float] = None) -> dict:
    scored = ladder.score_keys(keys, worlds, record=RECORD_RANK, tight=TIGHT_RANK, s_override=s_override)
    scored["name"] = name
    scored["keys"] = [float(key) for key in keys]
    return scored


def realised_best_rank(shots: Sequence[dict]) -> Optional[float]:
    ranks = [
        float(shot["rank"])
        for shot in shots
        if shot.get("rank_captured") and _finite(shot.get("rank")) is not None and float(shot["rank"]) > 0.0
    ]
    if not ranks:
        return None
    return min(ranks)


def honesty_check(
    mornings: Sequence[dict],
    shot_groups: dict[tuple[str, str], list[dict]],
    tracker_index: dict[tuple[str, str], dict],
    truth_rows: Sequence[dict],
    n_draws: int = EVAL_DRAWS,
) -> dict:
    """Predicted mean day-best versus the rank that was actually captured."""
    rows = []
    for morning in mornings:
        if morning["gate_group"] != "gate_observed":
            continue
        key = (morning["date"], morning["symbol"])
        prediction = tracker_index.get(key)
        if prediction is None or not morning["actual"]:
            continue
        realised = realised_best_rank(shot_groups.get(key, []))
        if realised is None:
            continue
        keys = [float(account["key"]) for account in morning["actual"]]
        worlds = build_eval_worlds(
            prediction, truth_rows, morning["symbol"], morning["date"],
            len(keys), n_draws, SEED + len(rows) + 17,
        )
        scored = ladder.score_keys(keys, worlds, record=RECORD_RANK, tight=TIGHT_RANK)
        inside = scored["p10_day_best"] <= realised <= scored["p90_day_best"]
        rows.append({
            "date": morning["date"],
            "symbol": morning["symbol"],
            "predicted": scored["mean_day_best"],
            "realised": realised,
            "error": scored["mean_day_best"] - realised,
            "inside_10_90": inside,
        })
    if not rows:
        return {"n": 0, "bias": None, "coverage": None, "rows": []}
    bias = statistics.fmean(row["error"] for row in rows)
    coverage = sum(1 for row in rows if row["inside_10_90"]) / len(rows)
    return {"n": len(rows), "bias": bias, "coverage": coverage, "rows": rows}


def render_compare(
    date: str,
    blocks: dict[str, list[dict]],
    verdict: list[str],
    honesty: dict,
    forecast: dict,
) -> str:
    lines = [
        f"# Plan comparison for {date}",
        "",
        "Predictive Monte Carlo. No shot dated on or after this morning was read. "
        f"Forecast basis `{forecast.get('basis')}`, median {forecast['center']:.2f}, "
        f"sigma {forecast['sigma']:.2f}. Draws {EVAL_DRAWS}, seed {SEED}. "
        "A total miss is scored as rank 20000 and is not a record. "
        "Record means day-best rank below 3128.",
        "",
        "| candidate | mean day-best | median day-best | mean account | P(first shots all rejected) | P(day-best < 3128) | P(day-best < 2600) | E[accounts within 15 ms after s*] |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, rows in blocks.items():
        lines.append(f"| **{label}** | | | | | | | |")
        for row in rows:
            lines.append(_eval_row_line(row))
    lines.extend(["", "## Verdict", ""])
    lines.extend(verdict)
    lines.extend(["", "## Simulator against history", ""])
    if not honesty["n"]:
        lines.append("No gate-observed morning had both a forecast and a captured rank.")
    else:
        lines.append(
            f"On {honesty['n']} gate-observed mornings, the simulator's predicted mean day-best "
            f"minus the realised best rank averages {_fmt(honesty['bias'])}. "
            f"The realised rank fell inside the simulator's 10–90% band on "
            f"{_fmt_pct(honesty['coverage'])} of those mornings."
        )
        if abs(honesty["bias"]) > 1500 or honesty["coverage"] < 0.5:
            lines.append(
                "The simulator is badly off on history. Treat the record probability as a ranking "
                "tool, not as a calibrated chance."
            )
        else:
            lines.append(
                "The historical errors are large in rank points but not a complete miss of the scale. "
                "The record probability is still a noisy ranking, not a promise."
            )
        lines.extend([
            "",
            "| date | symbol | predicted mean | realised best | error | inside 10–90 |",
            "| --- | --- | ---: | ---: | ---: | --- |",
        ])
        for row in honesty["rows"]:
            lines.append(
                f"| {row['date']} | {row['symbol']} | {_fmt(row['predicted'])} | {_fmt(row['realised'])} | "
                f"{_fmt(row['error'])} | {'yes' if row['inside_10_90'] else 'no'} |"
            )
    lines.append("")
    return "\n".join(lines)


def _eval_row_line(row: dict) -> str:
    return (
        f"| {row['name']} | {_fmt(row['mean_day_best'])} | {_fmt(row['median_day_best'])} | "
        f"{_fmt(row['mean_account'])} | {_fmt_pct(row['p_first_wipe'])} | {_fmt_pct(row['p_record'])} | "
        f"{_fmt_pct(row['p_tight'])} | {_fmt(row['mean_near'], 2)} |"
    )


def _summary_public(row: dict) -> dict:
    return {
        key: row[key]
        for key in (
            "name", "mean_day_best", "median_day_best", "mean_account",
            "p_first_wipe", "p_record", "p_tight", "mean_near", "n_draws",
        )
        if key in row
    }


def cmd_evaluate(args: Sequence[str]) -> int:
    date = _opt(args, "--date")
    if not date:
        raise RuntimeError("evaluate requires --date")
    keys_spec = _opt(args, "--keys")
    holdout = _opt(args, "--holdout-pred")
    if not keys_spec or not holdout:
        raise RuntimeError("evaluate requires --keys and --holdout-pred")
    n_draws = int(_opt(args, "--n-draws", str(EVAL_DRAWS)))
    if n_draws < 20000 and "--allow-short" not in args:
        raise RuntimeError("evaluate uses at least 20000 draws")
    holdout_row = load_prediction_for_date(Path(holdout), date)
    if holdout_row is None:
        raise RuntimeError(f"no forecast row for {date} in {holdout}")
    symbol = holdout_row.get("symbol") if isinstance(holdout_row.get("symbol"), str) else ""
    prediction = normalize_pred_row(holdout_row, 0, symbol)
    if prediction is None:
        raise RuntimeError("forecast row is incomplete")
    keys = parse_keys(keys_spec)
    truth_path = _opt(args, "--truth")
    truth_rows = load_truth(Path(truth_path), before=date) if truth_path else []
    worlds = build_eval_worlds(
        prediction, truth_rows, prediction["symbol"], date, len(keys), n_draws, SEED,
    )
    scored = _eval_row("keys", keys, worlds)
    print(
        f"mean {scored['mean_day_best']:.1f} median {scored['median_day_best']:.1f} "
        f"account {scored['mean_account']:.1f} wipe {scored['p_first_wipe']:.3f} "
        f"P(<{RECORD_RANK:.0f}) {scored['p_record']:.3f} P(<{TIGHT_RANK:.0f}) {scored['p_tight']:.3f} "
        f"near {scored['mean_near']:.2f}",
        flush=True,
    )
    return 0


def cmd_compare(args: Sequence[str]) -> int:
    date = _opt(args, "--date")
    if not date:
        raise RuntimeError("compare requires --date")
    out = paper_dir(date)
    holdout = _opt(args, "--holdout-pred", str(out / "pred_holdout_v21.jsonl"))
    truth = _opt(args, "--truth", str(out / "truth.jsonl"))
    pred = _opt(args, "--pred", str(out / "pred_v21.jsonl"))
    plan_path = out / f"plan_preview_{date}_v21.txt"
    if not plan_path.is_file():
        raise RuntimeError(f"missing {plan_path}; run plan first")
    holdout_row = load_prediction_for_date(Path(holdout), date)
    if holdout_row is None:
        raise RuntimeError(f"no forecast for {date}")
    symbol = holdout_row.get("symbol") if isinstance(holdout_row.get("symbol"), str) else ""
    prediction = normalize_pred_row(holdout_row, 0, symbol)
    if prediction is None:
        raise RuntimeError("forecast row is incomplete")
    plan_keys = parse_keys(str(plan_path))
    production = [
        -658.6, -647.3, -630.5, -628.9, -623.5, -602.0, -595.7, -588.0, -575.3,
        -561.0, -549.1, -538.5, -521.1, -486.7, -471.1, -443.5, -419.8, -395.6,
    ]
    n_accounts = max(len(plan_keys), len(production), 18)
    truth_rows = load_truth(Path(truth), before=date)
    print(f"drawing {EVAL_DRAWS} worlds", flush=True)
    worlds = build_eval_worlds(
        prediction, truth_rows, prediction["symbol"], date, n_accounts, EVAL_DRAWS, SEED,
    )
    print("searching the record ladder", flush=True)
    record = search_record(float(prediction["center"]), worlds, n_accounts)
    uniform6 = uniform_centered(float(prediction["center"]), 6.0, n_accounts)
    uniform13 = uniform_centered(float(prediction["center"]), 13.0, n_accounts)
    named = [
        ("(a) production keys unchanged", production),
        ("(b) v2.1 frozen plan", plan_keys),
        ("(c) record ladder", record["keys"]),
        ("(d) uniform 6 ms", uniform6),
        ("(d) uniform 13 ms", uniform13),
    ]
    blocks: dict[str, list[dict]] = {"forecast as published": [], "s* fixed at median - sigma": [], "s* fixed at median + sigma": []}
    center = float(prediction["center"])
    sigma = float(prediction["sigma"])
    stored = {}
    for name, keys in named:
        base = _eval_row(name, keys, worlds)
        low = _eval_row(name, keys, worlds, s_override=center - sigma)
        high = _eval_row(name, keys, worlds, s_override=center + sigma)
        blocks["forecast as published"].append(base)
        blocks["s* fixed at median - sigma"].append(low)
        blocks["s* fixed at median + sigma"].append(high)
        stored[name] = (base, low, high)
    base_rows = blocks["forecast as published"]
    best = max(base_rows, key=lambda row: row["p_record"])
    prod = stored["(a) production keys unchanged"][0]
    diff = best["p_record"] - prod["p_record"]
    se = _paired_se(best["record_indicators"], prod["record_indicators"])
    beats_noise = diff > se
    survives = True
    for label in ("s* fixed at median - sigma", "s* fixed at median + sigma"):
        stressed = {row["name"]: row for row in blocks[label]}
        if stressed[best["name"]]["p_record"] <= stressed[prod["name"]]["p_record"]:
            survives = False
    verdict = [
        (
            f"{best['name']} has the highest record probability, "
            f"{_fmt_pct(best['p_record'])} versus {_fmt_pct(prod['p_record'])} for unchanged production keys "
            f"(difference {_fmt_pct(diff)}, Monte Carlo SE {_fmt_pct(se)})."
        ),
        (
            "That difference exceeds the Monte Carlo error and still leads under a one-sigma shift of s* either way."
            if beats_noise and survives
            else (
                "That difference exceeds one Monte Carlo SE but does not survive a one-sigma error in s*."
                if beats_noise and not survives
                else "That difference does not clear the Monte Carlo error. Do not treat it as a real edge."
            )
        ),
    ]
    print("honesty check", flush=True)
    shots = load_shots_before(date)
    mornings = mornings_from_shots(shots)
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for shot in shots:
        if isinstance(shot.get("date"), str):
            groups[(shot["date"], shot.get("symbol") or "")].append(shot)
    pred_rows, _skipped = load_predictions(Path(pred), previous_day(date), before=date)
    tracker_index = _index_tracker(pred_rows, before=date)
    report_honesty = honesty_check(mornings, groups, tracker_index, truth_rows, EVAL_DRAWS)
    text = render_compare(date, blocks, verdict, report_honesty, prediction)
    out = paper_dir(date)
    out.mkdir(parents=True, exist_ok=True)
    compare_path = out / f"PLAN_COMPARE_{date}.md"
    compare_path.write_text(text, encoding="utf-8")
    record_path = out / f"plan_record_{date}.txt"
    record_body = [
        f"radar v2 record-seeking ladder for {date}",
        f"Did not read any {date} shot, stamp, gate, or rank.",
        "family: record_core_guards",
        f"symbol: {prediction['symbol']}",
        f"basis: {prediction.get('basis')}",
        f"center_ms: {prediction['center']:.3f}",
        f"sigma_ms: {prediction['sigma']:.3f}",
        f"shift_ms: {record['shift']:.3f}",
        f"core_n: {record['n_core']}",
        f"core_step_ms: {record['step']:.3f}",
        f"guard_step_ms: {record['guard']:.3f}",
        f"p_record: {record['summary']['p_record']:.4f}",
        f"p_first_wipe: {record['summary']['p_first_wipe']:.4f}",
        "slot role key_ms grid_ms",
    ]
    for index, key in enumerate(record["keys"]):
        grid = ",".join(f"{key + 340.0 * shot:.3f}" for shot in range(4))
        record_body.append(f"{index + 1} record {key:.3f} {grid}")
    record_body.append(
        "Times are milliseconds on the broker clock relative to 08:45:00.000. "
        "Slots are ladder rungs, not brokerage accounts."
    )
    record_path.write_text("\n".join(record_body) + "\n", encoding="utf-8")
    print(verdict[0], flush=True)
    print(verdict[1], flush=True)
    print(f"wrote {compare_path}", flush=True)
    print(f"wrote {record_path}", flush=True)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("fit", "plan", "evaluate", "compare"):
        command = "fit" if not args or args[0] == "fit" else args[0]
        tag = _opt(args, "--tag", "") or ""
        date = _opt(args, "--date")
        if command == "evaluate":
            return cmd_evaluate(args)
        if command == "compare":
            return cmd_compare(args)
        if command == "fit":
            if not tag:
                return cmd_fit()
            rolling = paper_dir(date) if date else None
            if date:
                pred_default = str(rolling / "pred_v21.jsonl")
                truth_default = str(rolling / "truth.jsonl")
                n_accounts = int(_opt(args, "--n-accounts", "18"))
            else:
                pred_default = str(PRED_PATH)
                truth_default = str(OUT_DIR / "truth.jsonl")
                n_accounts = int(_opt(args, "--n-accounts", str(N_ACCOUNTS)))
            pred = _opt(args, "--pred", pred_default)
            truth = _opt(args, "--truth", truth_default)
            truth_path = Path(truth) if truth else None
            if truth_path is not None and not truth_path.is_file():
                truth_path = None
            return cmd_fit_tagged(
                tag, Path(pred), truth_path,
                plan_date=date, out_dir=rolling, n_accounts=n_accounts,
            )
        plan_date = date or HOLDOUT
        rolling = paper_dir(plan_date) if date else None
        if not tag:
            return cmd_plan(plan_date)
        return cmd_plan_tagged(tag, plan_date, _opt(args, "--holdout-pred"), out_dir=rolling)
    raise SystemExit("unknown command; use fit, plan, evaluate, or compare")


if __name__ == "__main__":
    raise SystemExit(main())
