"""Offline send-time estimator for OMS-radar.

Pure functions. No files, sockets, or broker clocks. Times are milliseconds
on the broker clock relative to 08:45:00 (negative means before the gate).
``k`` is dimensionless: extra milliseconds of wait per millisecond of send.

A wave is a cluster of reject sends. Consecutive sends (after sorting by
``sent_gate_ms``) split when the gap is greater than 180 ms.
"""

from __future__ import annotations

import math
import statistics
from typing import Iterable, Sequence

WAVE_GAP_MS = 180.0
DOPPLER_MIN_DSEND_MS = 40.0
STAMP_LAG_MS = 9.0

__all__ = (
    "wave_level",
    "predict_W",
    "solve_release",
    "silence_bound",
    "doppler_k",
    "fit_k",
    "release_decision",
)


def _median(values: Sequence[float]) -> float:
    if not values:
        raise ValueError("median of an empty sample")
    return float(statistics.median(values))


def wave_level(shots: Iterable[dict]) -> tuple[float, float]:
    """Return ``(W, s_wave)`` for the latest reject wave with at least two sends.

    ``W`` is the median of ``rt_ms - 9``. ``s_wave`` is the median
    ``sent_gate_ms``. Shots are sorted by send time. A gap greater than
    180 ms starts a new cluster. A trailing cluster of one shot is skipped
    in favour of the previous cluster that has two or more.
    """
    points: list[tuple[float, float]] = []
    for shot in shots:
        sent = shot.get("sent_gate_ms")
        rt = shot.get("rt_ms")
        if sent is None or rt is None:
            continue
        points.append((float(sent), float(rt)))
    points.sort(key=lambda item: item[0])
    if not points:
        raise ValueError("wave_level: no shots with sent_gate_ms and rt_ms")

    clusters: list[list[tuple[float, float]]] = [[points[0]]]
    for sent, rt in points[1:]:
        if sent - clusters[-1][-1][0] > WAVE_GAP_MS:
            clusters.append([(sent, rt)])
        else:
            clusters[-1].append((sent, rt))

    usable = [cluster for cluster in clusters if len(cluster) >= 2]
    if not usable:
        raise ValueError("wave_level: no cluster with at least two shots")
    wave = usable[-1]
    wait = _median([rt - STAMP_LAG_MS for _, rt in wave])
    send = _median([sent for sent, _ in wave])
    return wait, send


def predict_W(s: float, W: float, s_wave: float, k: float) -> float:
    """Wait at send ``s``: ``W + k * (s - s_wave)``."""
    return float(W) + float(k) * (float(s) - float(s_wave))


def solve_release(W: float, s_wave: float, k: float, T: float = 80.0) -> float:
    """Send ``s*`` such that ``s + predict_W(s, ...) = T``.

    ``s* = (T - W + k * s_wave) / (1 + k)``.
    """
    slope = float(k)
    denom = 1.0 + slope
    if denom == 0.0:
        raise ValueError("solve_release: k == -1")
    return (float(T) - float(W) + slope * float(s_wave)) / denom


def silence_bound(
    p: float,
    t_now: float,
    k: float,
    T: float = 80.0,
    lag: float = 9.0,
) -> tuple[float, float]:
    """Lower bound on wait and the matching loose upper bound on ``s*``.

    A probe sent at ``p`` that is still silent at ``t_now`` has waited at
    least ``t_now - p``. ``W_lb = t_now - p - lag``. The release that hits
    ``T`` at that floor, referenced to the probe itself, is

    ``s_cap = p + (T - (t_now - lag)) / (1 + k)``.

    True ``s*`` is at most ``s_cap`` when the wait is at least ``W_lb``.
    """
    probe = float(p)
    now = float(t_now)
    slope = float(k)
    horizon = float(T)
    latency = float(lag)
    denom = 1.0 + slope
    if denom == 0.0:
        raise ValueError("silence_bound: k == -1")
    wait_lb = now - probe - latency
    send_cap = probe + (horizon - (now - latency)) / denom
    return wait_lb, send_cap


def doppler_k(stamp_pairs: Iterable[tuple[float, float]]) -> float:
    """Slope ``k`` from ``(send, stamp)`` points, clipped to ``[0, 2]``.

    Over every pair with ``|Δsend| > 40``, take ``Δstamp / Δsend``.
    ``k = median(those ratios) - 1``. No qualifying pair returns ``0``.
    """
    points = [(float(send), float(stamp)) for send, stamp in stamp_pairs]
    points.sort(key=lambda item: item[0])
    ratios: list[float] = []
    for i, (send_a, stamp_a) in enumerate(points):
        for send_b, stamp_b in points[i + 1 :]:
            dsend = send_b - send_a
            if abs(dsend) > DOPPLER_MIN_DSEND_MS:
                ratios.append((stamp_b - stamp_a) / dsend)
    if not ratios:
        return 0.0
    slope = float(statistics.median(ratios)) - 1.0
    return min(2.0, max(0.0, slope))


def fit_k(history_slopes: Iterable[float], default: float = 0.27) -> float:
    """Median of per-day gap slopes, clipped to ``[0.15, 2]``.

    ``default`` is used when ``history_slopes`` is empty, then clipped
    the same way.
    """
    slopes = [float(slope) for slope in history_slopes]
    raw = float(default) if not slopes else float(statistics.median(slopes))
    return min(2.0, max(0.15, raw))


def release_decision(
    plan_s: float,
    s_pt: float,
    s_cap: float,
    W_lb: float,
    max_pull: float = 80.0,
    lb_trigger: float = 150.0,
) -> tuple[float, str]:
    """Choose a release send. Default is ``plan_s``. Never release later.

    Pull earlier only when ``W_lb >= lb_trigger`` and ``s_cap < plan_s``.
    The aim is ``min(s_pt, s_cap)`` (the point estimate, but not after the
    silence upper bound), then clamped to ``[plan_s - max_pull, plan_s]``.

    Reasons: ``hold_plan``, ``pull``, ``pull_capped``.
    """
    plan = float(plan_s)
    point = float(s_pt)
    cap = float(s_cap)
    wait_lb = float(W_lb)
    pull = float(max_pull)
    trigger = float(lb_trigger)
    if not math.isfinite(plan):
        raise ValueError("release_decision: plan_s must be finite")
    if not math.isfinite(pull) or pull < 0.0:
        pull = 0.0
    # Any non-finite estimate means there is no usable signal: stay on the plan.
    if not (math.isfinite(point) and math.isfinite(cap) and math.isfinite(wait_lb)
            and math.isfinite(trigger)):
        return plan, "hold_plan"
    if wait_lb < trigger or cap >= plan:
        return plan, "hold_plan"
    earliest = plan - pull
    aim = point if point < cap else cap
    if aim < earliest:
        return earliest, "pull_capped"
    return aim, "pull"
