"""Ladder allocator for OMS-radar v2.

Turns a predicted entry send-time (center), its uncertainty (sigma), and the
local stamp steepness into one key send per account, plus that account's
340 ms grid. Pure functions. No files, sockets, or broker calls.

Times are milliseconds on the broker clock relative to 08:45:00.000.
"""

from __future__ import annotations

import random
import statistics
from typing import Optional, Sequence

# Stamp noise, rank, and the account grid. Rank matches backtest.rank_cost:
# 22 per ms after the gate, 10000 when nothing in the grid lands.
NOISE_SD_MS = 19.0
RANK_PER_MS = 22.0
MISS_COST = 10000.0
GAP_MS = 340.0
MIN_INTRA_GAP_MS = 300.0
WINDOW_MS = 1120.0
MAX_SHOTS = 4
MIN_SEP_MS = 1.0
MIN_KEY_GAP_MS = 1.05
NUDGE_MS = 1.05
BRACKET_MS = 15.0

_NORMAL = statistics.NormalDist()


def norm_ppf(prob: float) -> float:
    """Inverse standard-normal cdf. Probabilities are clipped away from 0 and 1."""
    p = min(1.0 - 1e-6, max(1e-6, float(prob)))
    return float(_NORMAL.inv_cdf(p))


def _clip_steep(steepness: float) -> float:
    """Steepness used in the denominator. Non-positive values become 1."""
    steep = float(steepness)
    if steep != steep or steep <= 0.0:  # NaN or non-positive
        return 1.0
    if steep < 0.5:
        return 0.5
    return steep


def _clip_sigma(sigma: float) -> float:
    sig = float(sigma)
    if sig != sig or sig <= 0.0:
        return 1.0
    return sig


def grid_from_key(key: float, n_scouts: int = 0) -> tuple[list[float], int]:
    """Up to four sends, exactly 340 ms apart, inside a 1120 ms window.

    The key sits after ``n_scouts`` earlier probes. Remaining slots are
    insurance shots later than the key. Returns ``(sends, key_index)``.
    """
    scouts = max(0, min(2, int(n_scouts)))
    n_after = MAX_SHOTS - 1 - scouts
    sends = [float(key) - GAP_MS * k for k in range(scouts, 0, -1)]
    key_index = len(sends)
    sends.append(float(key))
    for k in range(1, n_after + 1):
        sends.append(float(key) + GAP_MS * k)
    if len(sends) > MAX_SHOTS:
        raise RuntimeError("grid grew past 4 shots")
    if sends[-1] - sends[0] > WINDOW_MS + 1e-9:
        raise RuntimeError("grid does not fit in the 1120 ms window")
    for left, right in zip(sends, sends[1:]):
        if right - left < MIN_INTRA_GAP_MS - 1e-9:
            raise RuntimeError("within-account gap is under 300 ms")
    return sends, key_index


def _uniform_keys(
    center: float,
    sigma: float,
    steepness: float,
    n_accounts: int,
    params: dict,
) -> tuple[list[float], list[str], float]:
    sigma = _clip_sigma(sigma)
    steep = _clip_steep(steepness)
    step = max(MIN_KEY_GAP_MS, float(params["h"]) * sigma / steep)
    origin = (
        float(center)
        + float(params.get("bias", 0.0)) * sigma
        + float(params.get("aim", 0.0)) * NOISE_SD_MS / steep
    )
    mid = (n_accounts - 1) / 2.0
    keys = [origin + (i - mid) * step for i in range(n_accounts)]
    return keys, ["rung"] * n_accounts, step


def _interp_knots(knots: Sequence[tuple[float, float]], prob: float, sigma: float) -> float:
    """Interpolate a predictive quantile in normal-score space. Tails use ``sigma``."""
    pts = sorted((float(p), float(x)) for p, x in knots)
    zx = [(norm_ppf(p), x) for p, x in pts]
    z = norm_ppf(prob)
    scale = _clip_sigma(sigma)
    if z <= zx[0][0]:
        return zx[0][1] + (z - zx[0][0]) * scale
    if z >= zx[-1][0]:
        return zx[-1][1] + (z - zx[-1][0]) * scale
    for (z0, x0), (z1, x1) in zip(zx, zx[1:]):
        if z0 <= z <= z1:
            if z1 - z0 <= 1e-12:
                return x0
            weight = (z - z0) / (z1 - z0)
            return x0 + weight * (x1 - x0)
    return zx[-1][1]


def tracker_ppf(prob: float, knots: Sequence[tuple[float, float]], sigma: float) -> float:
    """Inverse of a piecewise-linear quantile function. Tails use ``sigma``."""
    pts = sorted((float(p), float(x)) for p, x in knots)
    p = min(0.999, max(0.001, float(prob)))
    scale = _clip_sigma(sigma)
    if p <= pts[0][0]:
        z0 = norm_ppf(pts[0][0])
        mu = pts[0][1] - scale * z0
        return mu + scale * norm_ppf(p)
    if p >= pts[-1][0]:
        z1 = norm_ppf(pts[-1][0])
        mu = pts[-1][1] - scale * z1
        return mu + scale * norm_ppf(p)
    for (p0, x0), (p1, x1) in zip(pts, pts[1:]):
        if p0 <= p <= p1:
            if p1 - p0 <= 1e-12:
                return x0
            weight = (p - p0) / (p1 - p0)
            return x0 + weight * (x1 - x0)
    return pts[-1][1]


def tracker_cdf(send: float, knots: Sequence[tuple[float, float]], sigma: float) -> float:
    """CDF matching ``tracker_ppf`` (linear in probability between knots)."""
    pts = sorted((float(p), float(x)) for p, x in knots)
    x = float(send)
    scale = _clip_sigma(sigma)
    if x <= pts[0][1]:
        mu = pts[0][1] - scale * norm_ppf(pts[0][0])
        return float(statistics.NormalDist(mu, scale).cdf(x))
    if x >= pts[-1][1]:
        mu = pts[-1][1] - scale * norm_ppf(pts[-1][0])
        return float(statistics.NormalDist(mu, scale).cdf(x))
    for (p0, x0), (p1, x1) in zip(pts, pts[1:]):
        if x0 <= x <= x1 or x1 <= x <= x0:
            if abs(x1 - x0) <= 1e-12:
                return p1
            lo_x, hi_x = (x0, x1) if x0 <= x1 else (x1, x0)
            lo_p, hi_p = (p0, p1) if x0 <= x1 else (p1, p0)
            weight = (x - lo_x) / (hi_x - lo_x)
            return lo_p + weight * (hi_p - lo_p)
    return pts[-1][0]


def mixture_ppf(
    prob: float,
    weight: float,
    pers_mu: float,
    pers_sigma: float,
    knots: Sequence[tuple[float, float]],
    tracker_sigma: float,
) -> float:
    """Quantile of ``weight * persistence + (1-weight) * tracker``.

    A weight of 1 is the persistence normal. A weight of 0 is the tracker
    quantile function. In between, the inverse CDF is found by bisection.
    When the two centres are far apart the quantile function is flat in the
    gap, so equal-probability rungs form two clusters.
    """
    w = min(1.0, max(0.0, float(weight)))
    p = min(0.999, max(0.001, float(prob)))
    mu = float(pers_mu)
    sig = _clip_sigma(pers_sigma)
    if w >= 1.0 - 1e-12:
        return mu + sig * norm_ppf(p)
    if w <= 1e-12:
        return tracker_ppf(p, knots, tracker_sigma)
    tsig = _clip_sigma(tracker_sigma)
    xs = [x for _p, x in knots]
    lo = min(mu - 8.0 * sig, min(xs) - 8.0 * tsig)
    hi = max(mu + 8.0 * sig, max(xs) + 8.0 * tsig)
    pers = statistics.NormalDist(mu, sig)
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        cdf = w * pers.cdf(mid) + (1.0 - w) * tracker_cdf(mid, knots, tsig)
        if cdf < p:
            lo = mid
        else:
            hi = mid
    return hi


def mixture_keys(
    n_accounts: int,
    q_lo: float,
    q_hi: float,
    weight: float,
    pers_mu: float,
    pers_sigma: float,
    knots: Sequence[tuple[float, float]],
    tracker_sigma: float,
    shift: float = 0.0,
) -> list[float]:
    """Key sends at mixture quantiles between ``q_lo`` and ``q_hi``."""
    if q_hi <= q_lo:
        q_hi = min(0.999, q_lo + 0.05)
    keys: list[float] = []
    for i in range(n_accounts):
        if n_accounts == 1:
            prob = 0.5 * (q_lo + q_hi)
        else:
            prob = q_lo + (q_hi - q_lo) * (i / (n_accounts - 1))
        keys.append(
            mixture_ppf(prob, weight, pers_mu, pers_sigma, knots, tracker_sigma) + float(shift)
        )
    for i in range(1, len(keys)):
        if keys[i] < keys[i - 1] + MIN_KEY_GAP_MS:
            keys[i] = keys[i - 1] + MIN_KEY_GAP_MS
    return keys


def _quantile_keys(
    center: float,
    sigma: float,
    steepness: float,
    n_accounts: int,
    params: dict,
) -> tuple[list[float], list[str], float]:
    sigma = _clip_sigma(sigma)
    steep = _clip_steep(steepness)
    q_lo = float(params["q_lo"])
    q_hi = float(params["q_hi"])
    if q_hi <= q_lo:
        q_hi = min(0.999, q_lo + 0.05)
    shift = (
        float(params.get("bias", 0.0)) * sigma
        + float(params.get("aim", 0.0)) * NOISE_SD_MS / steep
    )
    knots = params.get("knots")
    keys: list[float] = []
    for i in range(n_accounts):
        if n_accounts == 1:
            prob = 0.5 * (q_lo + q_hi)
        else:
            prob = q_lo + (q_hi - q_lo) * (i / (n_accounts - 1))
        prob = min(0.999, max(0.001, prob))
        if knots:
            base = _interp_knots(knots, prob, sigma)
        else:
            base = float(center) + sigma * norm_ppf(prob)
        keys.append(base + shift)
    for i in range(1, len(keys)):
        if keys[i] < keys[i - 1] + MIN_KEY_GAP_MS:
            keys[i] = keys[i - 1] + MIN_KEY_GAP_MS
    return keys, ["quantile"] * n_accounts, 0.0


def _core_keys(
    center: float,
    sigma: float,
    steepness: float,
    n_accounts: int,
    params: dict,
) -> tuple[list[float], list[str], float]:
    """Dense core around center+bias, later sigma-guards, optional early brackets."""
    sigma = _clip_sigma(sigma)
    steep = _clip_steep(steepness)
    n_early = max(0, min(2, int(params.get("n_early", 0))))
    m = max(1, int(params["m"]))
    if n_early + m >= n_accounts:
        m = max(1, n_accounts - n_early - 1)
    n_guard = n_accounts - n_early - m
    if n_guard < 1:
        m = max(1, m - (1 - n_guard))
        n_guard = n_accounts - n_early - m
    step = max(MIN_KEY_GAP_MS, float(params["h_core"]) * sigma / steep)
    origin = (
        float(center)
        + float(params.get("bias", 0.0)) * sigma
        + float(params.get("aim", 0.0)) * NOISE_SD_MS / steep
    )
    half = (m - 1) / 2.0 * step
    keys: list[float] = []
    roles: list[str] = []
    if n_early:
        near = max(float(params.get("early", 1.0)) * sigma, half + 8.0)
        far = max(float(params.get("early_far", 1.8)) * sigma, near + max(step, 12.0))
        dists = [near] if n_early == 1 else [far, near]
        for dist in dists:
            keys.append(origin - dist)
            roles.append("bracket")
    for i in range(m):
        keys.append(origin + (i - (m - 1) / 2.0) * step)
        roles.append("core")
    g1 = float(params.get("g1", 1.2))
    g2 = max(float(params.get("g2", 2.2)), g1 + 0.25)
    n1 = (n_guard + 1) // 2
    n2 = n_guard - n1
    guard_levels = [g1] * n1 + [g2] * n2
    right = keys[-1]
    for level in guard_levels:
        nominal = max(origin + level * sigma, right + max(step, 2.0))
        keys.append(nominal)
        roles.append("guard")
        right = nominal
    return keys, roles, step


def _enforce_separation(accounts: list[dict], n_scouts: int, passes: int = 64) -> None:
    """Shift a whole account later until every send is at least 1 ms from every other account."""
    for _ in range(passes):
        times: list[tuple[float, int]] = []
        for index, account in enumerate(accounts):
            for send in account["sends"]:
                times.append((float(send), index))
        times.sort()
        clash: Optional[int] = None
        for (left, i_left), (right, i_right) in zip(times, times[1:]):
            if i_left != i_right and right - left < MIN_SEP_MS - 1e-9:
                clash = i_right
                break
        if clash is None:
            return
        accounts[clash]["key"] = float(accounts[clash]["key"]) + NUDGE_MS
        sends, key_index = grid_from_key(accounts[clash]["key"], n_scouts)
        accounts[clash]["sends"] = sends
        accounts[clash]["key_index"] = key_index
    raise RuntimeError("could not separate account send times by 1 ms")


def _package(keys: Sequence[float], roles: Sequence[str], n_scouts: int) -> list[dict]:
    accounts: list[dict] = []
    for key, role in zip(keys, roles):
        sends, key_index = grid_from_key(key, n_scouts)
        accounts.append(
            {
                "role": role,
                "key": float(key),
                "key_index": key_index,
                "sends": sends,
            }
        )
    _enforce_separation(accounts, n_scouts)
    accounts.sort(key=lambda row: (row["key"], row["role"]))
    for index, account in enumerate(accounts):
        account["index"] = index
    return accounts


def grids_from_keys(
    keys: Sequence[float],
    role: str = "fixed",
    n_scouts: int = 0,
) -> list[dict]:
    """Build the 340 ms grid for an explicit list of key send times."""
    return _package([float(k) for k in keys], [role] * len(keys), n_scouts)


def make_ladder(
    center: float,
    sigma: float,
    steepness: float,
    n_accounts: int = 17,
    params: Optional[dict] = None,
) -> list[dict]:
    """Per-account key send and full grid.

    ``params['family']`` is ``uniform``, ``quantile``, or ``core_guards``.
    Step sizes are in units of ``sigma / steepness``. A positive ``bias``
    (in units of sigma) and ``aim`` (in units of the 19 ms stamp noise,
    divided by steepness) move the ladder later: early sends fall off the
    gate and the account's next chance is 340 ms worse.

    Each account dict has ``index``, ``role``, ``key``, ``key_index``, and
    ``sends`` (time order).
    """
    if n_accounts < 1:
        raise ValueError("n_accounts must be positive")
    if params is None:
        params = {
            "family": "core_guards",
            "m": 11,
            "h_core": 0.22,
            "bias": 0.25,
            "aim": 0.4,
            "g1": 1.2,
            "g2": 2.2,
            "n_early": 2,
            "early": 1.0,
            "early_far": 1.8,
            "n_scouts": 0,
        }
    family = params.get("family", "uniform")
    n_scouts = int(params.get("n_scouts", 0))
    if family == "uniform":
        keys, roles, _step = _uniform_keys(center, sigma, steepness, n_accounts, params)
    elif family == "quantile":
        keys, roles, _step = _quantile_keys(center, sigma, steepness, n_accounts, params)
    elif family == "core_guards":
        keys, roles, _step = _core_keys(center, sigma, steepness, n_accounts, params)
    else:
        raise ValueError(f"unknown ladder family {family!r}")
    if len(keys) != n_accounts:
        raise RuntimeError(f"{family} produced {len(keys)} keys, expected {n_accounts}")
    return _package(keys, roles, n_scouts)


def brackets_entry(keys: Sequence[float], s_star: float, tol_ms: float = BRACKET_MS) -> bool:
    """True when some key is at or before ``s_star`` and some at or after, within ``tol_ms``."""
    if not keys:
        return False
    below = max((float(k) for k in keys if float(k) <= float(s_star) + 1e-9), default=None)
    above = min((float(k) for k in keys if float(k) >= float(s_star) - 1e-9), default=None)
    if below is None or above is None:
        return False
    return (above - below) <= float(tol_ms) + 1e-9


def validate_ladder(accounts: Sequence[dict], n_accounts: int = 17) -> list[str]:
    """Constraint problems. An empty list means the ladder is legal."""
    problems: list[str] = []
    if len(accounts) != n_accounts:
        problems.append(f"account count {len(accounts)} != {n_accounts}")
    times: list[float] = []
    for account in accounts:
        sends = [float(s) for s in account["sends"]]
        if not 1 <= len(sends) <= MAX_SHOTS:
            problems.append(f"shot count {len(sends)}")
        if max(sends) - min(sends) > WINDOW_MS + 1e-6:
            problems.append(f"window {max(sends) - min(sends):.2f}")
        for left, right in zip(sends, sends[1:]):
            gap = right - left
            if gap < MIN_INTRA_GAP_MS - 1e-6:
                problems.append(f"gap {gap:.3f}")
            if abs(gap - GAP_MS) > 1e-6:
                problems.append(f"spacing {gap:.3f}")
        key = float(account["key"])
        if not any(abs(key - send) <= 1e-6 for send in sends):
            problems.append("key not on the grid")
        key_index = int(account["key_index"])
        if key_index < 0 or key_index >= len(sends) or abs(sends[key_index] - key) > 1e-6:
            problems.append("key_index mismatch")
        times.extend(sends)
    times.sort()
    for left, right in zip(times, times[1:]):
        if right - left < MIN_SEP_MS - 1e-9:
            problems.append(f"cross-account separation {right - left:.4f}")
    return problems


def width_ms(accounts: Sequence[dict]) -> float:
    keys = [float(a["key"]) for a in accounts]
    return max(keys) - min(keys)


def core_step_ms(accounts: Sequence[dict]) -> Optional[float]:
    keys = sorted(float(a["key"]) for a in accounts if a.get("role") == "core")
    if len(keys) < 2:
        return None
    return (keys[-1] - keys[0]) / (len(keys) - 1)


def rung_step_ms(accounts: Sequence[dict]) -> Optional[float]:
    keys = sorted(float(a["key"]) for a in accounts)
    if len(keys) < 2:
        return None
    gaps = [b - a for a, b in zip(keys, keys[1:])]
    return float(statistics.median(gaps))


def simulate(
    stamp_means: Sequence[Sequence[float]],
    key_indexes: Sequence[int],
    t_gate: float,
    noises: Sequence[Sequence[Sequence[float]]],
    rank_per_ms: float = RANK_PER_MS,
    miss_cost: float = MISS_COST,
) -> tuple[float, float, float]:
    """Monte Carlo rank cost.

    ``stamp_means[account][shot]`` is the curve's stamp. ``noises`` is
    ``[draw][account][shot]`` added to that stamp. Shots are in send order.
    The first stamp at or after ``t_gate`` sets the cost at ``rank_per_ms``
    per millisecond. If none land, the cost is ``miss_cost``.

    A key is rejected when the accepting shot is strictly after the key
    (or nothing accepts). Returns ``(mean day-best, mean account cost,
    probability every key is rejected)``.
    """
    n_draws = len(noises)
    if n_draws == 0:
        raise ValueError("no draws")
    gate = float(t_gate)
    sum_best = 0.0
    sum_mean = 0.0
    wipes = 0
    n_accounts = len(stamp_means)
    for draw in noises:
        costs: list[float] = []
        all_rejected = True
        for index in range(n_accounts):
            means = stamp_means[index]
            eps = draw[index]
            key_index = key_indexes[index]
            cost = float(miss_cost)
            key_rejected = True
            for shot, mu in enumerate(means):
                stamp = float(mu) + float(eps[shot])
                if stamp >= gate:
                    cost = rank_per_ms * (stamp - gate)
                    if shot <= key_index:
                        key_rejected = False
                    break
            if not key_rejected:
                all_rejected = False
            costs.append(cost)
        sum_best += min(costs)
        sum_mean += sum(costs) / len(costs)
        if all_rejected:
            wipes += 1
    scale = float(n_draws)
    return sum_best / scale, sum_mean / scale, wipes / scale


MISS_RANK = 20000.0


def make_worlds(
    seed: int,
    n_draws: int,
    n_accounts: int,
    knots: Sequence[tuple[float, float]],
    sigma: float,
    steep_lo: float,
    steep_hi: float,
    floor_mean: float,
    floor_sd: float,
    slope_lo: float,
    slope_hi: float,
    noise_sd: float = NOISE_SD_MS,
) -> dict:
    """One Monte Carlo world per draw, shared by every key list.

    ``s*`` is a draw from the forecast quantile function. Steepness is uniform
    on ``[steep_lo, steep_hi]``. Floor is normal. Rank-per-ms is uniform on
    the recent band. Stamp noise is independent per shot.
    """
    if n_draws < 1:
        raise ValueError("n_draws must be positive")
    if steep_hi < steep_lo:
        steep_lo, steep_hi = steep_hi, steep_lo
    if slope_hi < slope_lo:
        slope_lo, slope_hi = slope_hi, slope_lo
    rng = random.Random(int(seed))
    s_star: list[float] = []
    steep: list[float] = []
    floor: list[float] = []
    slope: list[float] = []
    noise: list[list[list[float]]] = []
    scale = _clip_sigma(sigma)
    for _ in range(n_draws):
        prob = min(0.999, max(0.001, rng.random()))
        s_star.append(tracker_ppf(prob, knots, scale))
        steep.append(steep_lo + rng.random() * (steep_hi - steep_lo))
        floor.append(rng.gauss(float(floor_mean), max(float(floor_sd), 1.0)))
        slope.append(slope_lo + rng.random() * (slope_hi - slope_lo))
        noise.append(
            [[rng.gauss(0.0, noise_sd) for _shot in range(4)] for _account in range(n_accounts)]
        )
    return {
        "s_star": s_star,
        "steep": steep,
        "floor": floor,
        "slope": slope,
        "noise": noise,
        "n_draws": n_draws,
        "n_accounts": n_accounts,
        "seed": int(seed),
    }


def score_keys(
    keys: Sequence[float],
    worlds: dict,
    record: float = 3128.0,
    tight: float = 2600.0,
    near_ms: float = 15.0,
    s_override: Optional[float] = None,
) -> dict:
    """Score one key list on a shared world.

    Stamp excess over the gate is ``steepness * (send - s*) + noise``. A
    negative excess is a reject and the account's next chance is the next
    shot, 340 ms later. Rank is ``floor + slope * excess`` once a shot lands.
    A total miss is not a record.
    """
    sends = [float(key) for key in keys]
    n_keys = len(sends)
    n_draws = int(worlds["n_draws"])
    if n_keys > int(worlds["n_accounts"]):
        raise ValueError("more keys than the world was drawn for")
    s_list = worlds["s_star"]
    steep_list = worlds["steep"]
    floor_list = worlds["floor"]
    slope_list = worlds["slope"]
    noise = worlds["noise"]
    day_bests: list[float] = []
    sum_best = 0.0
    sum_account = 0.0
    sum_near = 0.0
    record_hits = 0
    tight_hits = 0
    first_wipes = 0
    indicators: list[int] = []
    for draw in range(n_draws):
        s_star = float(s_override) if s_override is not None else float(s_list[draw])
        steepness = float(steep_list[draw])
        rank_floor = float(floor_list[draw])
        rank_slope = float(slope_list[draw])
        draw_noise = noise[draw]
        best = MISS_RANK
        account_sum = 0.0
        near = 0
        all_first_rejected = True
        for index in range(n_keys):
            eps = draw_noise[index]
            landed = False
            base = sends[index]
            for shot in range(4):
                send = base + GAP_MS * shot
                excess = steepness * (send - s_star) + float(eps[shot])
                if excess >= 0.0:
                    rank = rank_floor + rank_slope * excess
                    if shot == 0:
                        all_first_rejected = False
                    if s_star <= send <= s_star + near_ms:
                        near += 1
                    if rank < best:
                        best = rank
                    account_sum += rank
                    landed = True
                    break
            if not landed:
                account_sum += MISS_RANK
        day_bests.append(best)
        sum_best += best
        sum_account += account_sum / n_keys
        sum_near += near
        hit = 1 if best < record else 0
        indicators.append(hit)
        record_hits += hit
        if best < tight:
            tight_hits += 1
        if all_first_rejected:
            first_wipes += 1
    scale = float(n_draws)
    ordered = sorted(day_bests)
    def _pct(q: float) -> float:
        pos = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
        return ordered[pos]
    p_record = record_hits / scale
    return {
        "n_draws": n_draws,
        "mean_day_best": sum_best / scale,
        "median_day_best": ordered[n_draws // 2],
        "p10_day_best": _pct(0.10),
        "p90_day_best": _pct(0.90),
        "mean_account": sum_account / scale,
        "p_first_wipe": first_wipes / scale,
        "p_record": p_record,
        "p_tight": tight_hits / scale,
        "mean_near": sum_near / scale,
        "record_indicators": indicators,
        "day_bests": day_bests,
    }
