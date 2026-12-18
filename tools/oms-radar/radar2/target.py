"""Whether every account can rank under 600, and the send ladder that gets closest.

Standard library only. Reads shot logs and, when the marker is present, the
hold-out forecast. Writes the two paper files for 2026-12-15. Does not touch
the broker, the engine, or any other source file.

Times are milliseconds on the broker clock relative to 08:45:00.000.
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
import sys
from pathlib import Path
from typing import Optional, Sequence

STAMP_LAG_MS = 9.0
TIGHT_GAP_MS = 30.0
TRUST_LATENESS_MS = 60.0
NOISE_SD_MS = 19.0
STEEP_LO = 2.0
STEEP_HI = 6.6
SHOT_GAP_MS = 340.0
N_SHOTS = 4
N_ACCOUNTS = 18
RANK_TARGET = 600.0
OTHER_RANKS = (1000.0, 2000.0, 3128.0)
OWNER_GATE_MS = 80.0
BANDS = ((80.0, 90.0), (80.0, 105.0), (80.0, 130.0))
MIN_GAP_FALLBACK_MS = 6.0
N_DRAWS = 20000
SEED = 20261215
MISS_RANK = 100000.0
SHOTS_UNTIL = "2026-12-14"
PROD_DATE = "2026-12-14"
PLAN_DATE = "2026-12-15"
FALLBACK_MEDIAN = -550.0
FALLBACK_SIGMA = 75.0

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
_PAPER = _HERE.parent / "out" / "radar2" / "paper" / PLAN_DATE
_NORMAL = statistics.NormalDist()


def _f(value: object) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number == number and math.isfinite(number):
            return number
    return None


def reject_stamp(sent_gate_ms: float, rt_ms: float) -> float:
    """Estimated broker stamp of a class-11000 shot. The create time is not logged."""
    return float(sent_gate_ms) + float(rt_ms) - STAMP_LAG_MS


def shot_stamp(shot: dict) -> Optional[float]:
    """Accepted create time, or the reject estimate. None for every other class."""
    kind = shot.get("class")
    if kind == "ok":
        return _f(shot.get("create_gate_ms"))
    if kind == "11000":
        sent = _f(shot.get("sent_gate_ms"))
        rt = _f(shot.get("rt_ms"))
        if sent is None or rt is None:
            return None
        return reject_stamp(sent, rt)
    return None


def gate_bracket(shots: Sequence[dict]) -> dict:
    """Stamp bracket of one morning.

    ``g_hi`` is the earliest accepted create time: the book was open by then.
    ``g_lo`` is the latest class-11000 estimate that is still strictly before
    ``g_hi``. A reject estimate after the first accept is a bad clock, not a
    later gate; it is reported as ``raw_latest_reject`` and is not ``g_lo``.
    """
    accepts: list[float] = []
    rejects: list[float] = []
    for shot in shots:
        kind = shot.get("class")
        if kind == "ok":
            create = _f(shot.get("create_gate_ms"))
            if create is not None:
                accepts.append(create)
        elif kind == "11000":
            sent = _f(shot.get("sent_gate_ms"))
            rt = _f(shot.get("rt_ms"))
            if sent is not None and rt is not None:
                rejects.append(reject_stamp(sent, rt))
    g_hi = min(accepts) if accepts else None
    raw = max(rejects) if rejects else None
    earlier = [stamp for stamp in rejects if g_hi is not None and stamp < g_hi]
    g_lo = max(earlier) if earlier else None
    gap = None if g_lo is None or g_hi is None else g_hi - g_lo
    return {
        "g_lo": g_lo,
        "g_hi": g_hi,
        "gap": gap,
        "raw_latest_reject": raw,
        "n_accept": len(accepts),
        "n_reject": len(rejects),
        "earliest_accept": g_hi,
    }


def fit_floor_slope(points: Sequence[tuple[float, float]], gate: float) -> Optional[dict]:
    """OLS of ``rank = floor + slope * (stamp - gate)``.

    ``points`` are ``(stamp, rank)``. Returns None when fewer than two points
    have no stamp spread. Residual sd uses the n-2 denominator (0 when n is 2).
    """
    if len(points) < 2:
        return None
    xs = [float(stamp) - float(gate) for stamp, _rank in points]
    ys = [float(rank) for _stamp, rank in points]
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx <= 0.0:
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    slope = sxy / sxx
    floor = mean_y - slope * mean_x
    ss = sum((y - (floor + slope * x)) ** 2 for x, y in zip(xs, ys))
    resid_sd = math.sqrt(ss / (n - 2)) if n > 2 else 0.0
    return {"floor": floor, "slope": slope, "n": n, "resid_sd": resid_sd}


def land_account(
    key: float,
    s_star: float,
    steep: float,
    gate: float,
    floor: float,
    slope: float,
    eps: Sequence[float],
) -> dict:
    """First shot whose stamp is at or after the gate.

    Shot k is sent at ``key + 340k``. Stamp = gate + steep*(send - s*) + noise.
    A negative offset is a reject (class 11000); the account's next chance is
    the next shot. Rank = floor + slope * offset, and only the accepted shot
    gets one.
    """
    key_rejected = False
    for k in range(N_SHOTS):
        off = steep * (key + SHOT_GAP_MS * k - s_star) + float(eps[k])
        if k == 0 and off < 0.0:
            key_rejected = True
        if off >= 0.0:
            return {
                "shot": k,
                "off": off,
                "stamp": gate + off,
                "rank": floor + slope * off,
                "key_rejected": key_rejected,
            }
    return {"shot": None, "off": None, "stamp": None, "rank": None, "key_rejected": True}


def _pct(values: Sequence[float], p: float) -> Optional[float]:
    if not values:
        return None
    ys = sorted(float(v) for v in values)
    if len(ys) == 1:
        return ys[0]
    pos = min(1.0, max(0.0, p)) * (len(ys) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ys) - 1)
    weight = pos - lo
    return ys[lo] * (1.0 - weight) + ys[hi] * weight


def _sd(values: Sequence[float]) -> Optional[float]:
    if len(values) < 2:
        return 0.0 if values else None
    return float(statistics.pstdev(values))


def quantile_ppf(prob: float, knots: Sequence[tuple[float, float]], sigma: float) -> float:
    """Piecewise-linear quantile function. Tails are normal with the given sigma."""
    pts = sorted((float(p), float(x)) for p, x in knots)
    p = min(1.0 - 1e-6, max(1e-6, float(prob)))
    scale = float(sigma) if sigma and sigma > 0 else 1.0
    if p <= pts[0][0]:
        return pts[0][1] + scale * (_NORMAL.inv_cdf(p) - _NORMAL.inv_cdf(pts[0][0]))
    if p >= pts[-1][0]:
        return pts[-1][1] + scale * (_NORMAL.inv_cdf(p) - _NORMAL.inv_cdf(pts[-1][0]))
    for (p0, x0), (p1, x1) in zip(pts, pts[1:]):
        if p0 <= p <= p1:
            if p1 <= p0:
                return x0
            weight = (p - p0) / (p1 - p0)
            return x0 + weight * (x1 - x0)
    return pts[-1][1]


def load_shots(since: str = "2026-11-11", until: str = SHOTS_UNTIL) -> list[dict]:
    """Production shots. Dates after 2026-12-14 are refused; none exist."""
    if str(until) > SHOTS_UNTIL:
        raise ValueError(f"refuse until after {SHOTS_UNTIL}")
    sys.path.insert(0, str(_REPO / "tools" / "mcp-logs"))
    import readers

    return readers.shot_params(root=_REPO, since=since, until=until)


def _group_shots(shots: Sequence[dict]) -> dict[tuple[str, str], list[dict]]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for shot in shots:
        date = shot.get("date")
        symbol = shot.get("symbol")
        if not date or not symbol:
            continue
        groups.setdefault((str(date), str(symbol)), []).append(shot)
    return groups


def _rank_points(shots: Sequence[dict]) -> list[tuple[float, float]]:
    points = []
    for shot in shots:
        if shot.get("class") != "ok" or not shot.get("rank_captured"):
            continue
        stamp = _f(shot.get("create_gate_ms"))
        rank = _f(shot.get("rank"))
        if stamp is None or rank is None or rank <= 0.0:
            continue
        points.append((stamp, rank))
    return points


def _account_bests(shots: Sequence[dict]) -> dict[str, float]:
    best: dict[str, float] = {}
    for shot in shots:
        if shot.get("class") != "ok" or not shot.get("rank_captured"):
            continue
        rank = _f(shot.get("rank"))
        slot = shot.get("slot")
        if rank is None or rank <= 0.0 or not slot:
            continue
        prev = best.get(slot)
        if prev is None or rank < prev:
            best[slot] = rank
    return best


def _first_accept_stamp(shots: Sequence[dict]) -> dict[str, float]:
    first: dict[str, float] = {}
    for shot in shots:
        if shot.get("class") != "ok":
            continue
        stamp = _f(shot.get("create_gate_ms"))
        slot = shot.get("slot")
        if stamp is None or not slot:
            continue
        prev = first.get(slot)
        if prev is None or stamp < prev:
            first[slot] = stamp
    return first


def _point_gate(bracket: dict, pooled: float) -> Optional[float]:
    g_lo = bracket["g_lo"]
    g_hi = bracket["g_hi"]
    gap = bracket["gap"]
    if g_lo is not None and g_hi is not None and gap is not None and 0.0 < gap <= TIGHT_GAP_MS:
        return 0.5 * (g_lo + g_hi)
    if g_lo is not None and g_hi is not None:
        return min(max(pooled, g_lo), g_hi)
    if g_hi is not None:
        return min(pooled, g_hi)
    return pooled


def analyze(shots: Sequence[dict]) -> dict:
    """History for questions A–C and F. One record per morning."""
    groups = _group_shots(shots)
    # First pass: brackets, so the pooled gate is known before the rank fit.
    raw = []
    seen: dict[str, int] = {}
    for key in sorted(groups):
        rows = groups[key]
        seen[key[1]] = seen.get(key[1], 0) + 1
        bracket = gate_bracket(rows)
        raw.append({"key": key, "day_index": seen[key[1]], "shots": rows, "bracket": bracket})
    tight_mids = []
    tight_rows = []
    for row in raw:
        gap = row["bracket"]["gap"]
        if gap is not None and 0.0 < gap <= TIGHT_GAP_MS:
            mid = 0.5 * (row["bracket"]["g_lo"] + row["bracket"]["g_hi"])
            row["tight"] = True
            row["mid"] = mid
            tight_mids.append(mid)
            tight_rows.append(row)
        else:
            row["tight"] = False
            row["mid"] = None
    pooled = float(statistics.median(tight_mids)) if tight_mids else OWNER_GATE_MS

    mornings = []
    for row in raw:
        bracket = row["bracket"]
        gate = _point_gate(bracket, pooled)
        points = _rank_points(row["shots"])
        fit = fit_floor_slope(points, gate) if gate is not None else None
        best = min(points, key=lambda item: (item[1], item[0])) if points else None
        frontier = None
        best_dt = None
        floor22 = None
        if best is not None and gate is not None and fit is not None:
            best_dt = best[0] - gate
            frontier = best[1] - fit["slope"] * max(0.0, best_dt)
        if best is not None and bracket["g_lo"] is not None and bracket["g_hi"] is not None:
            mid = 0.5 * (bracket["g_lo"] + bracket["g_hi"])
            floor22 = best[1] - 22.0 * max(0.0, best[0] - mid)
        bests = _account_bests(row["shots"])
        first = _first_accept_stamp(row["shots"])
        slots = {shot.get("slot") for shot in row["shots"] if shot.get("slot")}
        def _n_below(limit: float) -> int:
            return sum(1 for rank in bests.values() if rank < limit)
        def _n_within(width: float) -> int:
            if gate is None:
                return 0
            return sum(1 for stamp in first.values() if gate <= stamp <= gate + width)
        trusted = bool(
            fit is not None
            and fit["slope"] > 0.0
            and fit["n"] >= 4
            and best is not None
            and best_dt is not None
            and 0.0 <= best_dt <= TRUST_LATENESS_MS
        )
        mornings.append({
            "date": row["key"][0],
            "symbol": row["key"][1],
            "day_index": row["day_index"],
            "n_shots": len(row["shots"]),
            "n_accounts": len(slots),
            "n_accept_stamp": bracket["n_accept"],
            "n_reject": bracket["n_reject"],
            "g_lo": bracket["g_lo"],
            "g_hi": bracket["g_hi"],
            "gap": bracket["gap"],
            "raw_latest_reject": bracket["raw_latest_reject"],
            "tight": row["tight"],
            "gate": gate,
            "fit_n": None if fit is None else fit["n"],
            "slope": None if fit is None else fit["slope"],
            "resid_sd": None if fit is None else fit["resid_sd"],
            "floor_line": None if fit is None else fit["floor"],
            "floor_frontier": frontier,
            "floor22_mid": floor22,
            "best_rank": None if best is None else best[1],
            "best_stamp": None if best is None else best[0],
            "best_dt": best_dt,
            "trusted": trusted,
            "n600": _n_below(600),
            "n1000": _n_below(1000),
            "n2000": _n_below(2000),
            "n3128": _n_below(3128),
            "n_ranked": len(bests),
            "day_best": min(bests.values()) if bests else None,
            "w10": _n_within(10),
            "w25": _n_within(25),
            "w50": _n_within(50),
            "w100": _n_within(100),
            "n_first": len(first),
        })

    earliest = None
    for shot in shots:
        if shot.get("class") != "ok":
            continue
        stamp = _f(shot.get("create_gate_ms"))
        if stamp is None:
            continue
        rec = (stamp, str(shot.get("date")), str(shot.get("symbol")), str(shot.get("slot")), shot.get("shot"))
        if earliest is None or stamp < earliest[0]:
            earliest = rec

    contain_80 = 0
    for row in tight_rows:
        if row["bracket"]["g_lo"] <= OWNER_GATE_MS <= row["bracket"]["g_hi"]:
            contain_80 += 1

    packing = _packing(groups)
    slopes = [m["slope"] for m in mornings if m["slope"] is not None and m["slope"] > 0.0 and (m["fit_n"] or 0) >= 8]
    trusted = [m for m in mornings if m["trusted"]]
    deltas = _trusted_deltas(trusted)
    return {
        "mornings": mornings,
        "tight_mids": tight_mids,
        "pooled_gate": pooled,
        "tight_n": len(tight_mids),
        "tight_sd": _sd(tight_mids),
        "tight_min": min(tight_mids) if tight_mids else None,
        "tight_max": max(tight_mids) if tight_mids else None,
        "tight_q10": _pct(tight_mids, 0.10),
        "tight_q90": _pct(tight_mids, 0.90),
        "n_tight_contain_80": contain_80,
        "earliest_accept": None if earliest is None else {
            "stamp": earliest[0], "date": earliest[1], "symbol": earliest[2],
            "slot": earliest[3], "shot": earliest[4],
        },
        "packing": packing,
        "positive_slopes": slopes,
        "slope_median": None if not slopes else float(statistics.median(slopes)),
        "slope_q10": _pct(slopes, 0.10),
        "slope_q90": _pct(slopes, 0.90),
        "slope_sd": _sd(slopes),
        "deltas": deltas,
        "min_gap_ms": packing["min_gap_ms"],
        "min_gap_fallback": packing["fallback"],
    }


def _trusted_deltas(trusted: Sequence[dict]) -> list[float]:
    by_symbol: dict[str, list[dict]] = {}
    for row in trusted:
        by_symbol.setdefault(row["symbol"], []).append(row)
    deltas = []
    for rows in by_symbol.values():
        rows = sorted(rows, key=lambda item: item["day_index"])
        for left, right in zip(rows, rows[1:]):
            if right["day_index"] != left["day_index"] + 1:
                continue
            if left["floor_frontier"] is None or right["floor_frontier"] is None:
                continue
            a = max(0.0, left["floor_frontier"])
            b = max(0.0, right["floor_frontier"])
            deltas.append(b - a)
    return deltas


def _packing(groups: dict[tuple[str, str], list[dict]]) -> dict:
    """Key-to-key gaps, late_us, transport classes, and stamp order."""
    per_morning = []
    shot0_pairs = []
    accept_pairs = []
    key_rows = []
    class_counts: dict[str, int] = {}
    for key in sorted(groups):
        rows = groups[key]
        for shot in rows:
            class_counts[str(shot.get("class"))] = class_counts.get(str(shot.get("class")), 0) + 1
        by_slot: dict[str, dict] = {}
        for shot in rows:
            if shot.get("shot") != 0:
                continue
            sent = _f(shot.get("sent_gate_ms"))
            slot = shot.get("slot")
            if sent is None or not slot:
                continue
            prev = by_slot.get(slot)
            if prev is None or sent < _f(prev.get("sent_gate_ms")):
                by_slot[slot] = shot
        keys = sorted(by_slot.values(), key=lambda shot: float(shot["sent_gate_ms"]))
        sends = [float(shot["sent_gate_ms"]) for shot in keys]
        gaps = [sends[i + 1] - sends[i] for i in range(len(sends) - 1)]
        per_morning.append({
            "date": key[0],
            "symbol": key[1],
            "n_keys": len(keys),
            "min_gap": min(gaps) if gaps else None,
            "median_gap": float(statistics.median(gaps)) if gaps else None,
        })
        for i, shot in enumerate(keys):
            neighbors = []
            if i:
                neighbors.append(sends[i] - sends[i - 1])
            if i + 1 < len(sends):
                neighbors.append(sends[i + 1] - sends[i])
            key_rows.append((min(neighbors) if neighbors else None, shot))
        for i in range(len(keys) - 1):
            gap = sends[i + 1] - sends[i]
            shot0_pairs.append((gap, keys[i], keys[i + 1], key))
        accepts = []
        for shot in rows:
            if shot.get("class") != "ok":
                continue
            sent = _f(shot.get("sent_gate_ms"))
            stamp = _f(shot.get("create_gate_ms"))
            if sent is None or stamp is None or not shot.get("slot"):
                continue
            accepts.append(shot)
        accepts.sort(key=lambda shot: float(shot["sent_gate_ms"]))
        for i in range(len(accepts) - 1):
            left, right = accepts[i], accepts[i + 1]
            if left.get("slot") == right.get("slot"):
                continue
            gap = float(right["sent_gate_ms"]) - float(left["sent_gate_ms"])
            delta = float(right["create_gate_ms"]) - float(left["create_gate_ms"])
            accept_pairs.append((gap, delta))

    bins = ((0.0, 1.0), (1.0, 3.0), (3.0, 6.0), (6.0, 10.0), (10.0, 20.0), (20.0, 40.0), (40.0, 1e9))
    accept_bins = []
    for lo, hi in bins:
        deltas = [delta for gap, delta in accept_pairs if lo <= gap < hi]
        inv = sum(1 for delta in deltas if delta < 0.0)
        accept_bins.append({
            "lo": lo,
            "hi": hi,
            "n": len(deltas),
            "inv_rate": (inv / len(deltas)) if deltas else None,
            "median_delta": float(statistics.median(deltas)) if deltas else None,
        })

    def _late(shot: dict) -> Optional[float]:
        return _f(shot.get("late_us"))

    error_classes = {"http_429", "unknown", "missed", "13021"}
    late_bins = []
    for lo, hi in bins:
        rows = [shot for gap, shot in key_rows if gap is not None and lo <= gap < hi]
        lates = [v for v in (_late(shot) for shot in rows) if v is not None]
        classes: dict[str, int] = {}
        for shot in rows:
            classes[str(shot.get("class"))] = classes.get(str(shot.get("class")), 0) + 1
        n_err = sum(1 for shot in rows if shot.get("class") in error_classes)
        n_429 = sum(1 for shot in rows if shot.get("class") == "http_429")
        late_bins.append({
            "lo": lo,
            "hi": hi,
            "n_keys": len(rows),
            "n_late": len(lates),
            "late_median": float(statistics.median(lates)) if lates else None,
            "late_p90": _pct(lates, 0.90),
            "n_late_gt_1000": sum(1 for v in lates if v > 1000.0),
            "n_err": n_err,
            "n_429": n_429,
            "classes": classes,
        })

    same_n = 0
    same_inv = 0
    same_429 = 0
    same_lates = []
    for gap, left, right, _key in shot0_pairs:
        if math.floor(float(left["sent_gate_ms"])) != math.floor(float(right["sent_gate_ms"])):
            continue
        same_n += 1
        sa, sb = shot_stamp(left), shot_stamp(right)
        if sa is not None and sb is not None and sb < sa:
            same_inv += 1
        for shot in (left, right):
            if shot.get("class") == "http_429":
                same_429 += 1
            late = _late(shot)
            if late is not None:
                same_lates.append(late)

    min_gap = None
    min_where = None
    for row in per_morning:
        if row["min_gap"] is None:
            continue
        if min_gap is None or row["min_gap"] < min_gap:
            min_gap = row["min_gap"]
            min_where = (row["date"], row["symbol"])

    # Order, not transport, is what fails below 6 ms: median stamp delta of
    # accepted neighbours crosses +10 ms in the first well-sampled bin at 6 ms.
    chosen = None
    for band in accept_bins:
        if band["n"] >= 25 and band["median_delta"] is not None and band["median_delta"] >= 10.0:
            chosen = band["lo"]
            break
    fallback = chosen is None
    if fallback:
        chosen = MIN_GAP_FALLBACK_MS
    # Never pack tighter than the fallback the owner named when the measured
    # bin edge is finer than 1 ms; sub-ms gaps do not order stamps.
    if chosen < 1.0:
        chosen = MIN_GAP_FALLBACK_MS
        fallback = True

    return {
        "per_morning": per_morning,
        "accept_bins": accept_bins,
        "late_bins": late_bins,
        "class_counts": class_counts,
        "n_pairs_shot0": len(shot0_pairs),
        "n_accept_pairs": len(accept_pairs),
        "same_ms_pairs": same_n,
        "same_ms_inv": same_inv,
        "same_ms_429": same_429,
        "same_ms_late_median": float(statistics.median(same_lates)) if same_lates else None,
        "min_observed_gap": min_gap,
        "min_observed_where": min_where,
        "min_gap_ms": float(chosen),
        "fallback": fallback,
        "n_http_429": class_counts.get("http_429", 0),
    }


def production_keys(shots: Sequence[dict], symbol: str, date: str = PROD_DATE) -> list[tuple[str, float]]:
    """Shot 0 send time of each slot on the production morning. Sorted by send."""
    by_slot: dict[str, float] = {}
    for shot in shots:
        if str(shot.get("date")) != date or str(shot.get("symbol")) != symbol:
            continue
        if shot.get("shot") != 0:
            continue
        sent = _f(shot.get("sent_gate_ms"))
        slot = shot.get("slot")
        if sent is None or not slot:
            continue
        prev = by_slot.get(str(slot))
        if prev is None or sent < prev:
            by_slot[str(slot)] = sent
    return sorted(by_slot.items(), key=lambda item: item[1])


def anchor_morning(analysis: dict, symbol: str) -> Optional[dict]:
    rows = [m for m in analysis["mornings"] if m["symbol"] == symbol and m["trusted"]]
    if not rows:
        return None
    return max(rows, key=lambda m: (m["day_index"], m["date"]))


def load_forecast(plan_date: str) -> dict:
    """Hold-out s* distribution once TRACKER_DONE exists. Otherwise the labelled fallback."""
    marker = _PAPER / "TRACKER_DONE"
    path = _PAPER / "pred_holdout_v21.jsonl"
    fallback = {
        "source": "FALLBACK",
        "label": "FALLBACK s* median -550, sigma 75 (TRACKER_DONE missing or no row for this date)",
        "date": plan_date,
        "symbol": "ختوسعه",
        "day_index": 4,
        "median": FALLBACK_MEDIAN,
        "sigma": FALLBACK_SIGMA,
        "knots": None,
        "steepness_pred": None,
        "steepness_local_hi": None,
    }
    if not marker.is_file() or not path.is_file():
        return fallback
    chosen = None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        import json
        row = json.loads(line)
        if str(row.get("date")) == plan_date:
            chosen = row
    if not chosen:
        return fallback
    order = (0.05, 0.10, 0.20, 0.25, 0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.80, 0.90, 0.95)
    names = ("q05", "q10", "q20", "q25", "q30", "q40", "q50", "q60", "q70", "q75", "q80", "q90", "q95")
    quantiles = chosen.get("quantiles") if isinstance(chosen.get("quantiles"), dict) else chosen
    knots = []
    for prob, name in zip(order, names):
        value = _f(quantiles.get(name) if isinstance(quantiles, dict) else None)
        if value is None:
            value = _f(chosen.get(name))
        if value is not None:
            knots.append((prob, value))
    median = _f(chosen.get("median"))
    sigma = _f(chosen.get("sigma"))
    if median is None or sigma is None or len(knots) < 3:
        return fallback
    return {
        "source": "pred_holdout_v21",
        "label": "pred_holdout_v21.jsonl after TRACKER_DONE",
        "date": plan_date,
        "symbol": str(chosen.get("symbol") or "ختوسعه"),
        "day_index": chosen.get("day_index"),
        "median": median,
        "sigma": sigma,
        "knots": knots,
        "steepness_pred": _f(chosen.get("steepness_pred")),
        "steepness_local_hi": _f(chosen.get("steepness_local_hi")),
    }


def make_draws(
    n: int,
    seed: int,
    *,
    median: float,
    sigma: float,
    knots: Optional[Sequence[tuple[float, float]]],
    gates: Sequence[float],
    slopes: Sequence[float],
    deltas: Sequence[float],
    best_rank: float,
    best_stamp: float,
    n_accounts: int = N_ACCOUNTS,
) -> dict:
    """One Monte Carlo stream. Every plan reuses these arrays (common random numbers)."""
    if n < 1:
        raise ValueError("n draws must be positive")
    if not gates:
        raise ValueError("gate sample is empty")
    if not slopes:
        raise ValueError("slope sample is empty")
    rng = random.Random(seed)
    gate_list = [float(g) for g in gates]
    slope_list = [float(s) for s in slopes if float(s) > 0.0]
    if not slope_list:
        raise ValueError("no positive slope")
    delta_list = [float(d) for d in deltas]
    s_star = [0.0] * n
    steep = [0.0] * n
    gate = [0.0] * n
    slope = [0.0] * n
    floor = [0.0] * n
    eps = [0.0] * (n * n_accounts * N_SHOTS)
    cursor = 0
    for d in range(n):
        u = rng.random()
        if knots:
            s_star[d] = quantile_ppf(u, knots, sigma)
        else:
            s_star[d] = median + sigma * _NORMAL.inv_cdf(min(1.0 - 1e-6, max(1e-6, u)))
        steep[d] = rng.uniform(STEEP_LO, STEEP_HI)
        gate[d] = gate_list[rng.randrange(len(gate_list))]
        slope[d] = slope_list[rng.randrange(len(slope_list))]
        delta = delta_list[rng.randrange(len(delta_list))] if delta_list else 0.0
        late = best_stamp - gate[d]
        if late < 0.0:
            late = 0.0
        level = best_rank - slope[d] * late + delta
        floor[d] = level if level > 0.0 else 0.0
        for _j in range(n_accounts * N_SHOTS):
            eps[cursor] = rng.gauss(0.0, NOISE_SD_MS)
            cursor += 1
    return {
        "n": n,
        "n_accounts": n_accounts,
        "s": s_star,
        "steep": steep,
        "gate": gate,
        "slope": slope,
        "floor": floor,
        "eps": eps,
        "seed": seed,
    }


def score_both(keys: Sequence[float], draws: dict, draw_step: int = 1, keys_only: bool = False) -> tuple[dict, dict]:
    """Metrics under the draw's floor and under floor = 0, on the same noise.

    Acceptance does not depend on the floor. Rank thresholds do.
    ``keys_only`` ignores the +340 insurance shots. Those shots cannot land in
    the rank or +80 windows at the sampled steepness; the search uses that
    shortcut, and the reported numbers do not.
    """
    s = draws["s"]
    steep = draws["steep"]
    gate = draws["gate"]
    slope = draws["slope"]
    floor = draws["floor"]
    eps = draws["eps"]
    n = draws["n"]
    width = draws["n_accounts"]
    n_acc = len(keys)
    if n_acc > width:
        raise ValueError("more keys than the draw was built for")
    step = max(1, int(draw_step))
    sum_n = [0, 0, 0, 0]
    sum_n0 = [0, 0, 0, 0]
    n_all = [0, 0]
    n_any = [0, 0, 0, 0]
    n_any0 = [0, 0, 0, 0]
    sum_best = [0.0, 0.0]
    sum_pen = [0.0, 0.0]
    n_hit = 0
    n_all_rej = 0
    sum_band = [0, 0, 0]
    used = 0
    key_tuple = [float(k) for k in keys]
    for d in range(0, n, step):
        used += 1
        sd = s[d]
        kd = steep[d]
        gd = gate[d]
        bd = slope[d]
        fd = floor[d]
        limits = []
        limits0 = []
        for threshold in (RANK_TARGET, *OTHER_RANKS):
            limits.append((threshold - fd) / bd if fd < threshold and bd > 0.0 else -1.0)
            limits0.append(threshold / bd if bd > 0.0 else -1.0)
        counts = [0, 0, 0, 0]
        counts0 = [0, 0, 0, 0]
        best = [None, None]
        n_rej = 0
        bands = [0, 0, 0]
        base0 = d * width * N_SHOTS
        for i in range(n_acc):
            key = key_tuple[i]
            base = base0 + i * N_SHOTS
            off0 = kd * (key - sd) + eps[base]
            if off0 < 0.0:
                n_rej += 1
            accepted = None
            if off0 >= 0.0:
                accepted = off0
            elif not keys_only:
                send = key
                for k in range(1, N_SHOTS):
                    send += SHOT_GAP_MS
                    off = kd * (send - sd) + eps[base + k]
                    if off >= 0.0:
                        accepted = off
                        break
            if accepted is None:
                continue
            rank_r = fd + bd * accepted
            rank_z = bd * accepted
            if best[0] is None or rank_r < best[0]:
                best[0] = rank_r
            if best[1] is None or rank_z < best[1]:
                best[1] = rank_z
            for t in range(4):
                if accepted < limits[t]:
                    counts[t] += 1
                if accepted < limits0[t]:
                    counts0[t] += 1
            stamp = gd + accepted
            if BANDS[0][0] <= stamp <= BANDS[0][1]:
                bands[0] += 1
            if BANDS[1][0] <= stamp <= BANDS[1][1]:
                bands[1] += 1
            if BANDS[2][0] <= stamp <= BANDS[2][1]:
                bands[2] += 1
        for t in range(4):
            sum_n[t] += counts[t]
            sum_n0[t] += counts0[t]
        if counts[0] == n_acc:
            n_all[0] += 1
        if counts0[0] == n_acc:
            n_all[1] += 1
        for t in range(4):
            if counts[t] > 0:
                n_any[t] += 1
            if counts0[t] > 0:
                n_any0[t] += 1
        if best[0] is None:
            sum_pen[0] += MISS_RANK
            sum_pen[1] += MISS_RANK
        else:
            n_hit += 1
            sum_best[0] += best[0]
            sum_best[1] += best[1]
            sum_pen[0] += best[0]
            sum_pen[1] += best[1]
        if n_rej == n_acc:
            n_all_rej += 1
        sum_band[0] += bands[0]
        sum_band[1] += bands[1]
        sum_band[2] += bands[2]
    inv = 1.0 / used

    def _pack(which: int, sums, anys, all600) -> dict:
        return {
            "n_used": used,
            "n_accounts": n_acc,
            "e_n_600": sums[0] * inv,
            "p_all_600": all600 * inv,
            "p_any_600": anys[0] * inv,
            "p_any_1000": anys[1] * inv,
            "p_any_2000": anys[2] * inv,
            "p_any_3128": anys[3] * inv,
            "e_best_hit": (sum_best[which] / n_hit) if n_hit else None,
            "p_hit": n_hit * inv,
            "p_none": 1.0 - n_hit * inv,
            "e_best_pen": sum_pen[which] * inv,
            "p_all_keys_rej": n_all_rej * inv,
            "e_80_90": sum_band[0] * inv,
            "e_80_105": sum_band[1] * inv,
            "e_80_130": sum_band[2] * inv,
        }

    return _pack(0, sum_n, n_any, n_all[0]), _pack(1, sum_n0, n_any0, n_all[1])


def _lex_rank(metrics: dict, kind: str) -> tuple:
    """Bigger is better. ``kind`` is ii, iii, or iv."""
    if kind == "ii":
        return (metrics["e_n_600"], -metrics["e_best_pen"], metrics["p_any_600"])
    if kind == "iii":
        return (metrics["p_any_600"], metrics["e_n_600"], -metrics["e_best_pen"])
    return (metrics["e_80_105"], -metrics["e_best_pen"], -metrics["p_all_keys_rej"])


def iter_ladders(median: float, sigma: float, min_gap: float, n_accounts: int = N_ACCOUNTS) -> list[tuple[float, list[float]]]:
    """Constant-gap ladders covering a few sigma around the forecast median."""
    gap0 = float(min_gap)
    gaps = [gap0, gap0 + 4.0, gap0 + 10.0, gap0 + 18.0, gap0 + 30.0]
    s_lo = median - 3.0 * max(sigma, 20.0)
    s_hi = median + 3.0 * max(sigma, 20.0)
    found = []
    for gap in gaps:
        span = (n_accounts - 1) * gap
        step = 6.0
        start = s_lo
        last = s_hi - span
        if last < start:
            start = median - 0.5 * span
            last = start
        while start <= last + 1e-9:
            keys = [start + i * gap for i in range(n_accounts)]
            found.append((gap, keys))
            start += step
    centre = median - 0.5 * (n_accounts - 1) * gap0
    found.append((gap0, [centre + i * gap0 for i in range(n_accounts)]))
    return found


def _objective_rank(name: str, metrics: dict) -> tuple:
    """Bigger is better. Counts are bucketed so a 0.001 Monte Carlo wobble cannot beat day-best."""
    e_n = round(metrics["e_n_600"], 2)
    p_any = round(metrics["p_any_600"], 3)
    p_all = round(metrics["p_all_600"], 3)
    if name == "iv" and metrics["p_all_keys_rej"] > 0.03 + 1e-12:
        return (-1.0, -metrics["p_all_keys_rej"], round(metrics["e_80_105"], 2))
    if name == "iv":
        return (round(metrics["e_80_105"], 2), -metrics["e_best_pen"], -metrics["p_all_keys_rej"])
    if name.startswith("ii"):
        return (p_all, e_n, -metrics["e_best_pen"])
    return (p_any, e_n, -metrics["e_best_pen"])


def search_ladders(draws: dict, min_gap: float, median: float, sigma: float) -> dict:
    """Coarse key-only search, a short refine, then a full 4-shot rescore of the finalists.

    Reported metrics always come from the full 4-shot rule on every draw.
    """
    names = ("ii_real", "iii_real", "ii_zero", "iii_zero", "iv")
    candidates = iter_ladders(median, sigma, min_gap, draws["n_accounts"])
    print(f"coarse ladders {len(candidates)}", flush=True)
    top: dict[str, list] = {name: [] for name in names}
    keep = 8
    for gap, keys in candidates:
        real, zero = score_both(keys, draws, draw_step=4, keys_only=True)
        packs = {"ii_real": real, "iii_real": real, "ii_zero": zero, "iii_zero": zero, "iv": real}
        for name, metrics in packs.items():
            rank = _objective_rank(name, metrics)
            bag = top[name]
            bag.append((rank, gap, list(keys)))
            bag.sort(key=lambda item: item[0], reverse=True)
            del bag[keep:]
    trials: dict[tuple, list[float]] = {}
    for bag in top.values():
        for _rank, gap, keys in bag:
            for shift in (-6.0, -3.0, 0.0, 3.0, 6.0):
                start = keys[0] + shift
                signature = (round(gap, 3), round(start, 3))
                if signature not in trials:
                    trials[signature] = [start + i * gap for i in range(len(keys))]
    print(f"refine ladders {len(trials)}", flush=True)
    refined = []
    for (gap, _start), keys in trials.items():
        real, zero = score_both(keys, draws, draw_step=1, keys_only=True)
        refined.append((gap, keys, real, zero))
    shortlist: dict[tuple, list[float]] = {}
    for name in names:
        ranked = []
        for gap, keys, real, zero in refined:
            metrics = zero if name.endswith("zero") else real
            ranked.append((_objective_rank(name, metrics), gap, keys))
        ranked.sort(key=lambda item: item[0], reverse=True)
        for _rank, gap, keys in ranked[:5]:
            shortlist[(round(gap, 3), round(keys[0], 3))] = (gap, keys)
    print(f"full rescore {len(shortlist)}", flush=True)
    full = []
    for gap, keys in shortlist.values():
        real, zero = score_both(keys, draws, draw_step=1, keys_only=False)
        full.append((gap, keys, real, zero))
    chosen = {}
    for name in names:
        ranked = []
        for gap, keys, real, zero in full:
            metrics = zero if name.endswith("zero") else real
            ranked.append((_objective_rank(name, metrics), gap, keys, real, zero))
        ranked.sort(key=lambda item: item[0], reverse=True)
        _rank, gap, keys, real, zero = ranked[0]
        chosen[name] = {
            "gap": gap,
            "keys": keys,
            "real": real,
            "zero": zero,
            "constraint_ok": real["p_all_keys_rej"] <= 0.03 + 1e-12,
        }
    return {"n_candidates": len(candidates), "plans": chosen}


def best_one_account_prob(window: float, noise: float = NOISE_SD_MS) -> float:
    """Max P(0 <= Normal(mean, noise) < window) over the aim point. 0 if the window is empty."""
    if window <= 0.0 or noise <= 0.0:
        return 0.0
    best = 0.0
    steps = 120
    for i in range(steps + 1):
        mean = -noise + (window + 2.0 * noise) * i / steps
        prob = _NORMAL.cdf((window - mean) / noise) - _NORMAL.cdf((0.0 - mean) / noise)
        if prob > best:
            best = prob
    return best


def _fmt(value: Optional[float], nd: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:.{nd}f}"


def _fmt_p(value: Optional[float]) -> str:
    if value is None:
        return "—"
    if value == 0.0:
        return "0"
    if value < 0.0001:
        return f"{value:.2e}"
    return f"{value:.4f}"


def _morning_lines(analysis: dict) -> list[str]:
    lines = []
    lines.append("Gate bracket: g_lo = latest 11000 stamp still before the first accept, g_hi = earliest accept.")
    lines.append("Tight = ordered stamp gap of at most 30 ms. Other mornings use the pooled tight-morning median, clamped into the bracket.")
    lines.append("")
    lines.append("| date | symbol | day | accounts | n_11000 | g_lo | g_hi | gap | tight | gate |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|---:|")
    for m in analysis["mornings"]:
        lines.append(
            f"| {m['date']} | {m['symbol']} | {m['day_index']} | {m['n_accounts']} | {m['n_reject']} | "
            f"{_fmt(m['g_lo'], 2)} | {_fmt(m['g_hi'], 2)} | {_fmt(m['gap'], 2)} | "
            f"{'yes' if m['tight'] else 'no'} | {_fmt(m['gate'], 2)} |"
        )
    lines.append("")
    lines.append("Rank fit is OLS on accepted shots with a captured rank > 0: rank = floor_line + slope * (stamp - gate).")
    lines.append("resid_sd is the residual standard deviation. floor_front extrapolates the best order back to the gate with that slope.")
    lines.append("floor22 is best_rank - 22 * lateness at the bracket midpoint (the fixed-slope check; blank when the bracket is missing).")
    lines.append("trusted = slope > 0, at least 4 ranked accepts, and the best order is within 60 ms of the gate.")
    lines.append("")
    lines.append("| date | symbol | day | n | slope | resid_sd | floor_line | floor_front | floor22 | best | dt | trust |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for m in analysis["mornings"]:
        lines.append(
            f"| {m['date']} | {m['symbol']} | {m['day_index']} | {_fmt(m['fit_n'], 0)} | {_fmt(m['slope'], 2)} | "
            f"{_fmt(m['resid_sd'], 0)} | {_fmt(m['floor_line'], 0)} | {_fmt(m['floor_frontier'], 0)} | "
            f"{_fmt(m['floor22_mid'], 0)} | {_fmt(m['best_rank'], 0)} | {_fmt(m['best_dt'], 1)} | "
            f"{'yes' if m['trusted'] else 'no'} |"
        )
    lines.append("")
    lines.append("Account counts use each slot's best captured rank. Stamp counts use each slot's earliest accepted stamp, measured from that morning's gate point.")
    lines.append("")
    lines.append("| date | symbol | day | n | <600 | <1000 | <2000 | <3128 | day-best | +10ms | +25ms | +50ms | +100ms |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for m in analysis["mornings"]:
        lines.append(
            f"| {m['date']} | {m['symbol']} | {m['day_index']} | {m['n_accounts']} | {m['n600']} | {m['n1000']} | "
            f"{m['n2000']} | {m['n3128']} | {_fmt(m['day_best'], 0)} | {m['w10']} | {m['w25']} | {m['w50']} | {m['w100']} |"
        )
    return lines


def _gate_paragraph(analysis: dict) -> list[str]:
    mids = analysis["tight_mids"]
    early = analysis["earliest_accept"]
    lines = [
        f"Tight mornings: n={analysis['tight_n']}. Midpoints median {_fmt(analysis['pooled_gate'], 2)} ms, "
        f"mean {_fmt(sum(mids) / len(mids) if mids else None, 2)}, sd {_fmt(analysis['tight_sd'], 2)}, "
        f"min {_fmt(analysis['tight_min'], 2)}, max {_fmt(analysis['tight_max'], 2)}, "
        f"10–90% {_fmt(analysis['tight_q10'], 2)} to {_fmt(analysis['tight_q90'], 2)}.",
        "The intersection of the tight brackets is empty (a morning opened by 65 ms and a morning whose first accept is past 100 ms). "
        "The gate is not one fixed instant. The central mass of midpoints sits roughly 63–79 ms.",
        f"08:45:00.080 is inside {analysis['n_tight_contain_80']} of {analysis['tight_n']} tight brackets "
        f"and {_fmt((OWNER_GATE_MS - analysis['pooled_gate']) if analysis['pooled_gate'] is not None else None, 1)} ms "
        "after the median. It sits at the top of the 10–90% band of midpoints, not in the middle.",
    ]
    tight = [m for m in analysis["mornings"] if m["tight"] and m["gap"] is not None]
    if tight:
        narrow = min(tight, key=lambda m: m["gap"])
        lines.append(
            f"Narrowest tight bracket: {narrow['date']} {narrow['symbol']} "
            f"[{_fmt(narrow['g_lo'], 2)}, {_fmt(narrow['g_hi'], 2)}], width {_fmt(narrow['gap'], 2)} ms. "
            f"+80 is {'inside' if narrow['g_lo'] <= OWNER_GATE_MS <= narrow['g_hi'] else 'outside'} that bracket. "
            "+80 is a late-side assumption, not the gate."
        )
    if early:
        lines.append(
            f"Earliest accepted stamp ever logged: {_fmt(early['stamp'], 2)} ms on {early['date']} "
            f"{early['symbol']} slot {early['slot']} shot {early['shot']} (n={sum(m['n_accept_stamp'] for m in analysis['mornings'])} accepted stamps)."
        )
    return lines


def _floor_forecast_text(analysis: dict, symbol: str, draws: Optional[dict]) -> list[str]:
    lines = []
    lines.append("Frontier floors on trusted mornings (best accept within 60 ms of the gate), by day index:")
    by_day: dict[int, list] = {}
    for m in analysis["mornings"]:
        if not m["trusted"]:
            continue
        by_day.setdefault(m["day_index"], []).append(m)
    for day in sorted(by_day):
        bits = [
            f"{m['symbol']} {max(0.0, m['floor_frontier']):.0f} (slope {m['slope']:.1f}, best {m['best_rank']:.0f}, n={m['fit_n']})"
            for m in by_day[day]
        ]
        lines.append(f"- day {day} (n={len(by_day[day])}): " + "; ".join(bits))
    lines.append(
        "The floor does not fall in a smooth way with listing age. From day 2 on, a trusted morning is usually "
        "0–500, and the two day-4 readings (مایکت, آب) are 0. Those names were already near 0 on day 3. "
        f"{symbol} day 3 is not: its frontier is still about two thousand. Trusted overnight moves "
        f"(n={len(analysis['deltas'])}) are {', '.join(str(round(d)) for d in sorted(analysis['deltas'])) or 'none'}."
    )
    slopes = analysis["positive_slopes"]
    lines.append(
        f"Slope pool: n={len(slopes)} mornings with a positive OLS slope and at least 8 ranked accepts. "
        f"Median {_fmt(analysis['slope_median'], 2)}, sd {_fmt(analysis['slope_sd'], 2)}, "
        f"10–90% {_fmt(analysis['slope_q10'], 2)} to {_fmt(analysis['slope_q90'], 2)}."
    )
    if draws is not None:
        floors = draws["floor"]
        lines.append(
            f"Predictive floor for {symbol} day 4, from yesterday's best order, a historical slope, a tight-morning gate, "
            f"and an observed overnight move (n={len(floors)} draws): median {_fmt(_pct(floors, 0.50), 0)}, "
            f"10–90% {_fmt(_pct(floors, 0.10), 0)} to {_fmt(_pct(floors, 0.90), 0)}, "
            f"sd {_fmt(_sd(floors), 0)}, P(floor < 600) = {_fmt_p(sum(1 for v in floors if v < 600.0) / len(floors))}."
        )
        lines.append(
            "That 10–90% range is measurement uncertainty plus the small observed overnight moves. "
            "It does not include a regime change in which this book thins to the empty day-4 books of the other names. "
            "That case is the separate floor = 0 column."
        )
    return lines


def _packing_lines(analysis: dict) -> list[str]:
    packing = analysis["packing"]
    lines = [
        f"http_429 count in the whole history: {packing['n_http_429']} (class counts {packing['class_counts']}).",
        f"Smallest key gap observed: {_fmt(packing['min_observed_gap'], 3)} ms on "
        f"{packing['min_observed_where'][0]} {packing['min_observed_where'][1]} "
        f"(n={packing['n_pairs_shot0']} neighbouring key pairs).",
        "Same millisecond means math.floor of the two send times is equal (the same 1 ms bucket).",
        f"Same-millisecond key pairs: n={packing['same_ms_pairs']}, stamp inversions {packing['same_ms_inv']}, "
        f"http_429 {packing['same_ms_429']}, late_us median {_fmt(packing['same_ms_late_median'], 1)}.",
        "",
        "Accepted shots of different accounts, consecutive in send time. Inversion = later send, earlier stamp.",
        "",
        "| gap ms | n | inv rate | median stamp delta |",
        "|---|---:|---:|---:|",
    ]
    for band in packing["accept_bins"]:
        hi = "inf" if band["hi"] > 1e8 else _fmt(band["hi"], 0)
        lines.append(
            f"| [{_fmt(band['lo'], 0)}, {hi}) | {band['n']} | {_fmt(band['inv_rate'], 2)} | {_fmt(band['median_delta'], 1)} |"
        )
    lines.append("")
    lines.append("Shot-0 keys by gap to the nearest other key. late_us is microseconds. err = unknown + missed + 13021 + http_429.")
    lines.append("")
    lines.append("| gap ms | n keys | late median | late p90 | late>1000us | n err | n 429 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for band in packing["late_bins"]:
        hi = "inf" if band["hi"] > 1e8 else _fmt(band["hi"], 0)
        lines.append(
            f"| [{_fmt(band['lo'], 0)}, {hi}) | {band['n_keys']} | {_fmt(band['late_median'], 1)} | "
            f"{_fmt(band['late_p90'], 0)} | {band['n_late_gt_1000']} | {band['n_err']} | {band['n_429']} |"
        )
    lines.append("")
    if packing["fallback"]:
        why = (
            "no accepted-neighbour bin with n≥25 has a median stamp delta of at least 10 ms, "
            "so the ladders use the 6 ms fallback"
        )
    else:
        why = (
            f"first accepted-neighbour bin with n≥25 and median stamp delta ≥ 10 ms starts at "
            f"{packing['min_gap_ms']:.0f} ms. Closer bins have a median stamp delta of about 0–3 ms "
            f"(inversion near one half), so a tighter rung does not buy a later stamp. "
            f"late_us median stays about 1 µs in every bin and http_429 is 0, so this is a stamp-order limit, not a transport limit"
        )
    lines.append(
        f"Minimum key gap used in the new ladders: {_fmt(packing['min_gap_ms'], 1)} ms ({why})."
    )
    lines.append("")
    lines.append("| date | symbol | n keys | min gap | median gap |")
    lines.append("|---|---|---:|---:|---:|")
    for row in packing["per_morning"]:
        lines.append(
            f"| {row['date']} | {row['symbol']} | {row['n_keys']} | {_fmt(row['min_gap'], 2)} | {_fmt(row['median_gap'], 2)} |"
        )
    return lines


def _metric_row(name: str, how: str, gap: Optional[float], keys: Optional[Sequence[float]], metrics: dict) -> str:
    first = None if not keys else keys[0]
    last = None if not keys else keys[-1]
    return (
        f"| {name} | {how} | {_fmt(first, 1)} | {_fmt(last, 1)} | {_fmt(gap, 1)} | "
        f"{_fmt_p(metrics['p_all_600'])} | {_fmt(metrics['e_n_600'], 3)} | {_fmt_p(metrics['p_any_600'])} | "
        f"{_fmt_p(metrics['p_any_1000'])} | {_fmt_p(metrics['p_any_2000'])} | {_fmt_p(metrics['p_any_3128'])} | "
        f"{_fmt(metrics['e_best_hit'], 0)} | {_fmt_p(metrics['p_none'])} | {_fmt_p(metrics['p_all_keys_rej'])} | "
        f"{_fmt(metrics['e_80_90'], 3)} | {_fmt(metrics['e_80_105'], 3)} | {_fmt(metrics['e_80_130'], 3)} |"
    )


def _table_header() -> list[str]:
    return [
        "| plan | chosen by | first | last | gap | P(all<600) | E[n<600] | P(any<600) | P(any<1000) | P(any<2000) | P(any<3128) | E[day-best|hit] | P(none) | P(all keys rej) | E[n 80–90] | E[n 80–105] | E[n 80–130] |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]


def _requirements(anchor: dict, analysis: dict, forecast: dict, min_gap: float) -> list[str]:
    slope = anchor["slope"] if anchor and anchor.get("slope") else analysis["slope_median"] or 21.0
    lines = []
    lines.append(
        f"Plug-in slope {slope:.2f} rank/ms (the anchor morning's own OLS slope). "
        f"Forecast s* sigma {_fmt(forecast['sigma'], 2)} ms. Stamp noise sd {NOISE_SD_MS:.0f} ms. "
        f"Steepness sampled from {STEEP_LO:.1f} to {STEEP_HI:.1f}. Minimum key gap {min_gap:.1f} ms."
    )
    frontier = None if anchor is None else anchor.get("floor_frontier")
    if frontier is not None and frontier >= RANK_TARGET:
        lines.append(
            f"At the anchor morning the frontier floor is {frontier:.0f}, which is already above 600. "
            f"The stamp window (600 - floor) / slope is empty. No aim point, no s* precision, and no send spacing "
            f"puts an account under 600 while the floor stays there."
        )
    for label, floor in (("anchor frontier", max(0.0, frontier or 0.0)), ("floor 0", 0.0)):
        if slope <= 0:
            continue
        window = (RANK_TARGET - floor) / slope
        lines.append(f"Window if {label} and this slope: L = {_fmt(window, 2)} ms of stamp.")
        if window <= 0:
            continue
        for steep in (STEEP_LO, 4.0, STEEP_HI):
            send_w = window / steep
            geometric = 1 + int(send_w // min_gap) if send_w > 0 else 0
            usable = window - NOISE_SD_MS
            send_u = usable / steep if usable > 0 else 0.0
            n_noise = 1 + int(send_u // min_gap) if send_u > 0 else 0
            lines.append(
                f"- steep {steep:.1f}: send window {_fmt(send_w, 2)} ms, so at most {geometric} keys at {min_gap:.0f} ms "
                f"if noise is ignored; after reserving {NOISE_SD_MS:.0f} ms of stamp noise, {n_noise}."
            )
        p_perfect = best_one_account_prob(window, NOISE_SD_MS)
        # sigma of s* that lets one centred account reach P(hit) ≈ 0.5, noise included in the sd.
        # 2*Phi(L / (2 sd)) - 1 = 0.5 => L / (2 sd) = 0.6745 => sd = L / 1.349
        need_sd = window / (2.0 * _NORMAL.inv_cdf(0.75))
        # sd^2 = (steep * sigma_s)^2 + noise^2
        lines.append(
            f"With s* known exactly, the best aim still only has P(one account in the window) = {_fmt_p(p_perfect)} "
            f"because the stamp noise is {NOISE_SD_MS:.0f} ms and the window is {_fmt(window, 1)} ms."
        )
        for steep in (STEEP_LO, 4.0, STEEP_HI):
            inside = need_sd ** 2 - NOISE_SD_MS ** 2
            if inside <= 0:
                lines.append(
                    f"- steep {steep:.1f}: even sigma_s = 0 cannot give one account a 50% hit chance "
                    f"(noise alone is too wide for this window)."
                )
            else:
                need_sigma = math.sqrt(inside) / steep
                lines.append(
                    f"- steep {steep:.1f}: s* sigma would need to be about {_fmt(need_sigma, 2)} ms "
                    f"for one account to have a 50% chance. The forecast sigma is {_fmt(forecast['sigma'], 1)} ms "
                    f"({forecast['sigma'] / need_sigma:.0f}× wider)."
                )
        span = (N_ACCOUNTS - 1) * min_gap
        lines.append(
            f"All {N_ACCOUNTS} accounts at {min_gap:.0f} ms spacing span {span:.0f} ms of send time. "
            f"At steepness {STEEP_LO:.0f} that is {STEEP_LO * span:.0f} ms of stamp, "
            f"{STEEP_LO * span / window:.0f}× the rank window. "
            f"Floor would have to be {RANK_TARGET - slope * STEEP_LO * span:.0f} or lower, which is below zero. "
            "No forecast precision fixes that."
        )
    return lines


def render_report_full(analysis: dict, forecast: dict, draws: dict, result: dict, prod_keys: list, symbol: str) -> str:
    """Full markdown report. ``result`` holds scored plans."""
    real_floor_p = sum(1 for value in draws["floor"] if value < RANK_TARGET) / len(draws["floor"])
    rec_name = result["recommend"]
    rec = result["plans"][rec_name]
    zero_ii = result["plans"]["ii_zero"]["zero"]
    lines = [
        f"Every account under 600 is not reachable on {PLAN_DATE}. "
        f"P(all {N_ACCOUNTS} ranks < 600) = {_fmt_p(rec['real']['p_all_600'])} "
        f"on {draws['n']} draws; P(floor < 600) = {_fmt_p(real_floor_p)}.",
        f"Realistic best case: expected day-best {_fmt(rec['real']['e_best_hit'], 0)} "
        f"(yesterday's best was 3128), expected accounts under 600 = {_fmt(rec['real']['e_n_600'], 3)}. "
        f"If the book were empty (floor = 0), the count-maximising ladder still only reaches "
        f"E[n < 600] = {_fmt(zero_ii['e_n_600'], 3)} and P(all {N_ACCOUNTS}) = {_fmt_p(zero_ii['p_all_600'])}.",
        f"Gate median {_fmt(analysis['pooled_gate'], 2)} ms (n={analysis['tight_n']} tight mornings, "
        f"sd {_fmt(analysis['tight_sd'], 1)}), not +80. "
        f"Floor forecast median {_fmt(_pct(draws['floor'], 0.50), 0)} "
        f"(10–90% {_fmt(_pct(draws['floor'], 0.10), 0)}–{_fmt(_pct(draws['floor'], 0.90), 0)}). "
        f"Slope median {_fmt(analysis['slope_median'], 1)} "
        f"(10–90% {_fmt(analysis['slope_q10'], 1)}–{_fmt(analysis['slope_q90'], 1)}, n={len(analysis['positive_slopes'])}).",
        "",
        f"Forecast: {forecast['label']}. Symbol {symbol}, day index {forecast.get('day_index')}. "
        f"s* median {_fmt(forecast['median'], 2)}, sigma {_fmt(forecast['sigma'], 2)}.",
    ]
    if forecast.get("knots"):
        pretty = []
        labels = ("q05", "q10", "q20", "q25", "q30", "q40", "q50", "q60", "q70", "q75", "q80", "q90", "q95")
        for (prob, value), label in zip(forecast["knots"], labels):
            pretty.append(f"{label}={value:.1f}")
        lines.append("Quantiles: " + ", ".join(pretty) + ".")
    lines.append(
        f"Monte Carlo: steepness uniform on [{STEEP_LO:.1f}, {STEEP_HI:.1f}] "
        f"(file steepness_pred={_fmt(forecast.get('steepness_pred'), 3)}, "
        f"steepness_local_hi={_fmt(forecast.get('steepness_local_hi'), 3)}), "
        f"stamp noise sd {NOISE_SD_MS:.0f} ms, seed {SEED}, draws {draws['n']}, "
        f"common random numbers across plans. New-ladder minimum gap {_fmt(analysis['min_gap_ms'], 1)} ms. "
        "View only: nobody fires this without the owner's decision."
    )
    lines.append("")
    lines.append("## A. Where the gate is")
    lines.append("")
    lines.extend(_gate_paragraph(analysis))
    lines.append("")
    hist = _morning_lines(analysis)
    # gate table is the first table inside _morning_lines; print all three by sections.
    lines.extend(hist)
    lines.append("")
    lines.append("## B. Rank versus stamp, and the day-4 forecast")
    lines.append("")
    lines.extend(_floor_forecast_text(analysis, symbol, draws))
    anchor = anchor_morning(analysis, symbol)
    if anchor is not None:
        lines.append(
            f"Anchor morning {anchor['date']} {anchor['symbol']} day {anchor['day_index']}: "
            f"best rank {_fmt(anchor['best_rank'], 0)} at stamp {_fmt(anchor['best_stamp'], 2)}, "
            f"gate point {_fmt(anchor['gate'], 2)}, dt {_fmt(anchor['best_dt'], 1)}, "
            f"OLS slope {_fmt(anchor['slope'], 2)} (n={anchor['fit_n']}, resid sd {_fmt(anchor['resid_sd'], 0)}), "
            f"frontier floor {_fmt(anchor['floor_frontier'], 0)}, "
            f"fixed-22 midpoint floor {_fmt(anchor['floor22_mid'], 0)}. "
            f"Bracket [{_fmt(anchor['g_lo'], 2)}, {_fmt(anchor['g_hi'], 2)}]."
        )
        if anchor["g_lo"] is not None and anchor["best_stamp"] is not None and anchor["slope"]:
            late_max = anchor["best_stamp"] - anchor["g_lo"]
            optimistic = anchor["best_rank"] - anchor["slope"] * max(0.0, late_max)
            lines.append(
                f"Even at the optimistic end of that bracket (gate = g_lo, maximum lateness {late_max:.1f} ms) "
                f"the frontier at this slope is {optimistic:.0f}. "
                f"At the pessimistic end (gate = first accept) it is the best rank itself, {anchor['best_rank']:.0f}. "
                "Both ends are above 600 at the fitted slope."
            )
    lines.append("")
    lines.append("## C. How close any morning came")
    lines.append("")
    ranked = sorted(analysis["mornings"], key=lambda m: (m["n600"], m["n1000"], -(m["day_best"] or 1e18)), reverse=True)
    lines.append("Mornings with the most accounts under 600. None put every account there.")
    lines.append("")
    lines.append("| date | symbol | day | n | <600 | day-best | frontier | w25 | trusted |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|")
    for m in ranked[:8]:
        front = None if m["floor_frontier"] is None else max(0.0, m["floor_frontier"])
        lines.append(
            f"| {m['date']} | {m['symbol']} | {m['day_index']} | {m['n_accounts']} | {m['n600']} | "
            f"{_fmt(m['day_best'], 0)} | {_fmt(front, 0)} | {m['w25']} | {'yes' if m['trusted'] else 'no'} |"
        )
    lines.append("")
    tops = [m for m in ranked if m["n600"] >= 2][:3]
    top_txt = ", ".join(
        f"{m['date']} {m['symbol']} {m['n600']}/{m['n_accounts']}" for m in tops
    )
    lines.append(
        "The mornings that got several accounts under 600 had a frontier floor near 0 and a handful of stamps "
        f"inside 25 ms of the gate ({top_txt}). "
        "A low floor was necessary. Good timing on a thick book did not do it: ختوسعه's three days have zero accounts under 600, "
        "and the best rank on the closest of them is 3128."
    )
    lines.append("")
    lines.append("## D. Feasibility for 2026-12-15")
    lines.append("")
    lines.append(
        f"P(floor < 600) = {_fmt_p(real_floor_p)} (n={draws['n']}). "
        "When the floor is at least 600 the rank window is empty, so those draws contribute 0 accounts under 600 no matter the send time."
    )
    lines.append(
        "Plan (i) is shot 0 of each account on 2026-12-14, then +340/+680/+1020. "
        "Plan (ii) maximises E[accounts < 600], breaking ties by the lowest penalised expected day-best. "
        "Plan (iii) maximises P(at least one < 600), then E[n < 600]. "
        "Plan (iv) maximises E[accounts whose accepted stamp is in [+80, +105]], among ladders with P(every key rejected) ≤ 3%. "
        "Under the real floor, E[n < 600] is under 0.01 for every ladder (Monte Carlo noise, not a separation), "
        "so (ii) and (iii) are decided by expected day-best. "
        "Under floor = 0 the count is not flat, so (ii) and (iii) are re-chosen. (i) and (iv) are the same ladders in both blocks."
    )
    lines.append("")
    lines.append(
        f"Search grid: {result['n_candidates']} ladders, coarse score on every 4th draw, "
        f"winners refined at 3 ms on all {draws['n']} draws."
    )
    prod_best = result["prod"]["real"]["e_best_hit"]
    rec_best = result["plans"][result["recommend"]]["real"]["e_best_hit"]
    lines.append(
        f"Yesterday's keys model an expected day-best of {_fmt(prod_best, 0)}, "
        f"against {_fmt(rec_best, 0)} for the recommended ladder, and their minimum gap is "
        f"{_fmt(_prod_gap(prod_keys), 2)} ms. Accepted neighbours below 10 ms do not keep stamp order "
        "(median delta about 1–3 ms)."
    )
    lines.append("")
    lines.append("### Real floor")
    lines.append("")
    lines.extend(_table_header())
    lines.append(_metric_row("i production", "2026-12-14 shot 0", _prod_gap(prod_keys), [k for _s, k in prod_keys], result["prod"]["real"]))
    for name, label, how in (
        ("ii_real", "ii", "max E[n<600], then min day-best"),
        ("iii_real", "iii", "max P(any<600), then E[n]"),
        ("iv", "iv", "max E[n in 80–105], P(all keys rej)≤3%"),
    ):
        plan = result["plans"][name]
        lines.append(_metric_row(label, how, plan["gap"], plan["keys"], plan["real"]))
    lines.append("")
    lines.append("### Floor = 0")
    lines.append("")
    lines.extend(_table_header())
    lines.append(_metric_row("i production", "2026-12-14 shot 0", _prod_gap(prod_keys), [k for _s, k in prod_keys], result["prod"]["zero"]))
    for name, label, how in (
        ("ii_zero", "ii", "max E[n<600] at floor 0"),
        ("iii_zero", "iii", "max P(any<600) at floor 0"),
        ("iv", "iv", "same ladder as above"),
    ):
        plan = result["plans"][name]
        lines.append(_metric_row(label, how, plan["gap"], plan["keys"], plan["zero"]))
    lines.append("")
    lines.append(f"Recommended plan: **{result['recommend_label']}**. {result['reason']}")
    lines.append("")
    lines.append("Recommended keys (ms):")
    lines.append("")
    for index, key in enumerate(result["plans"][rec_name]["keys"], start=1):
        grid = ",".join(f"{key + SHOT_GAP_MS * k:.3f}" for k in range(N_SHOTS))
        lines.append(f"- {index}: {key:.3f} ({grid})")
    lines.append("")
    lines.append("## E. What 'all accounts under 600' would require")
    lines.append("")
    lines.extend(_requirements(anchor, analysis, forecast, analysis["min_gap_ms"]))
    lines.append("")
    lines.append("## F. Packing limit")
    lines.append("")
    lines.extend(_packing_lines(analysis))
    lines.append("")
    lines.append("## What is uncertain")
    lines.append("")
    lines.append(
        "The rank cloud around the line has a residual sd of roughly 700–2300, and two accepts a few milliseconds apart "
        "can differ by hundreds or thousands of rank points. The Monte Carlo uses the owner's linear model with no extra rank noise, "
        "so the probabilities of landing under a threshold are optimistic."
    )
    lines.append(
        "Yesterday's ختوسعه bracket is 70 ms wide, so the frontier floor moves by about slope × 70 ≈ 1100–1500 ranks from one end "
        "to the other. The predictive 10–90% mixes that uncertainty with independent historical slopes and gates; "
        "a real morning has one slope and one gate."
    )
    lines.append(
        "No trusted morning has ever dropped a ~2000 floor to under 600 overnight. The floor = 0 column is that unobserved case, not a probability."
    )
    lines.append(
        f"s* moves 75–110 ms from morning to morning and the forecast sigma is {_fmt(forecast['sigma'], 1)} ms. "
        "Nothing before the first shot pins it. Steepness is drawn from 2 to 6.6 because that is the local range given for the open, "
        "not because a single number was identified for tomorrow."
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def _prod_gap(prod_keys: list[tuple[str, float]]) -> Optional[float]:
    if len(prod_keys) < 2:
        return None
    gaps = [prod_keys[i + 1][1] - prod_keys[i][1] for i in range(len(prod_keys) - 1)]
    return min(gaps)


def render_plan(plan: dict, forecast: dict, analysis: dict, reason: str, label: str) -> str:
    lines = [
        "view_only: true",
        f"plan: {label}",
        f"reason: {reason}",
        f"date: {PLAN_DATE}",
        f"symbol: {forecast['symbol']}",
        f"forecast: {forecast['source']}",
        f"s_star_median: {forecast['median']:.4f}",
        f"s_star_sigma: {forecast['sigma']:.4f}",
        f"gate_median_ms: {analysis['pooled_gate']:.4f}",
        f"min_key_gap_ms: {plan['gap']:.4f}",
        f"shot_gap_ms: {SHOT_GAP_MS:.1f}",
        f"n_accounts: {len(plan['keys'])}",
        f"seed: {SEED}",
        f"draws: {N_DRAWS}",
        f"steepness: uniform {STEEP_LO} {STEEP_HI}",
        f"stamp_sd_ms: {NOISE_SD_MS}",
        "slot role key_ms grid_ms",
    ]
    for index, key in enumerate(plan["keys"], start=1):
        grid = ",".join(f"{key + SHOT_GAP_MS * k:.3f}" for k in range(N_SHOTS))
        lines.append(f"{index} rung {key:.3f} {grid}")
    lines.append("Times are milliseconds on the broker clock relative to 08:45:00.000. Slots are ladder rungs, not brokerage accounts.")
    return "\n".join(lines) + "\n"


def _recommend(plans: dict) -> tuple[str, str, str]:
    """Pick ii, iii, or iv on the real floor. Return (key, label, reason)."""
    order = (("ii_real", "ii"), ("iii_real", "iii"), ("iv", "iv"))

    def rank(plan: dict) -> tuple:
        metrics = plan["real"]
        # Counts below 0.01 are the same ladder for this decision; day-best then decides.
        return (round(metrics["p_all_600"], 3), round(metrics["e_n_600"], 2), -metrics["e_best_pen"])

    chosen_key, label = "ii_real", "ii"
    chosen = plans["ii_real"]
    for key, name in order:
        if rank(plans[key]) > rank(chosen):
            chosen_key, label, chosen = key, name, plans[key]
    m = chosen["real"]
    iv = plans["iv"]["real"]
    if m["e_n_600"] < 0.01 and m["p_all_600"] < 0.001:
        reason = (
            f"plan {label}. P(all {N_ACCOUNTS} < 600) = 0 and E[accounts < 600] is under 0.01 "
            "for every ladder, because the floor forecast stays above 600 except a thin tail. "
            f"{label} has the lowest expected day-best among the legal ladders "
            f"({m['e_best_hit']:.0f} when someone is accepted) and P(every key rejected)="
            f"{m['p_all_keys_rej']:.4f}. "
            f"Plan iv, the +80 stamp ladder, has expected day-best {iv['e_best_hit']:.0f} "
            f"and P(every key rejected)={iv['p_all_keys_rej']:.4f}."
        )
    else:
        reason = (
            f"plan {label}. It leads on P(all < 600)={m['p_all_600']:.4f} and E[n < 600]={m['e_n_600']:.3f}."
        )
    return chosen_key, label, reason


def run_history(shots: Optional[Sequence[dict]] = None) -> dict:
    if shots is None:
        shots = load_shots()
    return analyze(shots)


def run_feasibility(plan_date: str, shots: Optional[Sequence[dict]] = None, draws_n: int = N_DRAWS) -> dict:
    if plan_date > PLAN_DATE:
        raise ValueError(f"refuse plan date after {PLAN_DATE}")
    if shots is None:
        shots = load_shots()
    analysis = analyze(shots)
    forecast = load_forecast(plan_date)
    symbol = forecast["symbol"]
    anchor = anchor_morning(analysis, symbol)
    if anchor is None or anchor["best_rank"] is None or not analysis["positive_slopes"] or not analysis["tight_mids"]:
        raise RuntimeError("history is missing a trusted anchor, a slope, or a tight gate")
    draws = make_draws(
        draws_n,
        SEED,
        median=forecast["median"],
        sigma=forecast["sigma"],
        knots=forecast["knots"],
        gates=analysis["tight_mids"],
        slopes=analysis["positive_slopes"],
        deltas=analysis["deltas"],
        best_rank=anchor["best_rank"],
        best_stamp=anchor["best_stamp"],
        n_accounts=N_ACCOUNTS,
    )
    prod = production_keys(shots, symbol, PROD_DATE)
    if len(prod) != N_ACCOUNTS:
        raise RuntimeError(f"production morning has {len(prod)} keys, expected {N_ACCOUNTS}")
    print(f"searching ladders over {draws_n} draws", flush=True)
    found = search_ladders(draws, analysis["min_gap_ms"], forecast["median"], forecast["sigma"])
    prod_real, prod_zero = score_both([send for _slot, send in prod], draws, draw_step=1)
    # Final scores of the chosen ladders are already on the full draw (refine pass).
    rec_key, rec_label, reason = _recommend(found["plans"])
    result = {
        "n_candidates": found["n_candidates"],
        "plans": found["plans"],
        "prod": {"real": prod_real, "zero": prod_zero, "keys": prod},
        "recommend": rec_key,
        "recommend_label": rec_label,
        "reason": reason,
    }
    _PAPER.mkdir(parents=True, exist_ok=True)
    report = render_report_full(analysis, forecast, draws, result, prod, symbol)
    plan_text = render_plan(found["plans"][rec_key], forecast, analysis, reason, rec_label)
    (_PAPER / "TARGET_600.md").write_text(report, encoding="utf-8")
    (_PAPER / "plan_target600_2026-12-15.txt").write_text(plan_text, encoding="utf-8")
    return {"analysis": analysis, "forecast": forecast, "draws": draws, "result": result}


def _print_history(analysis: dict) -> None:
    text = []
    text.append("A. Gate")
    text.extend(_gate_paragraph(analysis))
    text.append("")
    text.extend(_morning_lines(analysis))
    text.append("")
    text.append("B. Floor and slope")
    text.extend(_floor_forecast_text(analysis, "ختوسعه", None))
    text.append("")
    text.append("F. Packing")
    text.extend(_packing_lines(analysis))
    print("\n".join(text))


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Rank-600 target measurement")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("history")
    feas = sub.add_parser("feasibility")
    feas.add_argument("--date", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "history":
        _print_history(run_history())
        return
    if args.date > PLAN_DATE:
        raise SystemExit(f"refuse date after {PLAN_DATE}")
    out = run_feasibility(args.date)
    rec = out["result"]
    print(rec["reason"])
    print(f"wrote {_PAPER / 'TARGET_600.md'}")
    print(f"wrote {_PAPER / 'plan_target600_2026-12-15.txt'}")


if __name__ == "__main__":
    main()
