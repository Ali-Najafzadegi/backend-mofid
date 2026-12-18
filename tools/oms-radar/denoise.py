"""Reject-wave noise filter for OMS-radar.

Offline. No sockets, no broker, no plan files. ``W = rt_ms - 9`` on a
class-11000 probe: round-trip minus the 9 ms stamp lag.

Cross-account scatter on one near-simultaneous wave is about 19 ms
(robust). Averaging N probes on that wave shrinks the uncertainty of the
*center* like 1/sqrt(N), but only down to a common-mode floor of about
9 ms (shared clock / partition). The single fired order is still one draw
from the 19 ms scatter; knowing the center more tightly does not tighten
that one order.

``shot_params`` has no partition id. A wave here is a near-simultaneous
send cluster: after sorting by send, a gap above 40 ms starts a new cluster.
On these mornings that cluster is one shot index.
"""

from __future__ import annotations

import math
import random
import statistics
from typing import Iterable, NamedTuple, Sequence

# Population figures from the reject waves (robust scale, milliseconds).
SCATTER_MS = 19.0
FLOOR_MS = 9.0
NEAR_GAP_MS = 40.0
# Benedict-Bordner pair: beta = alpha^2 / (2 - alpha).
ALPHA = 0.30
BETA = ALPHA * ALPHA / (2.0 - ALPHA)
WPRIME_CLIP = (-1.0, 3.0)

__all__ = (
    "SCATTER_MS",
    "FLOOR_MS",
    "wave_estimate",
    "averaging_se",
    "alpha_beta",
    "reject_waves",
)


class WaveEstimate(NamedTuple):
    center: float
    se: float
    n: int
    robust_sigma: float


def averaging_se(n: int, scatter: float = SCATTER_MS, floor: float = FLOOR_MS) -> float:
    """Standard error of a wave center from N probes.

    ``se(1) = scatter`` (the fired order keeps this). For N > 1 the
    idiosyncratic variance averages as 1/N and the common-mode floor stays:

        se(N) = sqrt(floor^2 + max(scatter^2 - floor^2, 0) / N)
    """
    n = int(n)
    if n < 1:
        raise ValueError("n must be >= 1")
    if n == 1:
        return float(scatter)
    var_idio = max(float(scatter) ** 2 - float(floor) ** 2, 0.0)
    return math.sqrt(float(floor) ** 2 + var_idio / n)


def _robust_sigma(values: Sequence[float]) -> float:
    center = statistics.median(values)
    mad = statistics.median(abs(v - center) for v in values)
    return 1.4826 * mad


def wave_estimate(samples: Iterable[tuple[float, float]]) -> WaveEstimate:
    """Robust center of one near-simultaneous wave.

    ``samples`` is several ``(send_ms, W_ms)`` from probes that left together
    (one partition, one moment). The center is the median of ``W``. The
    standard error uses that sample's robust sigma (1.4826 * MAD) inside
    ``averaging_se``. One probe returns the 19 ms population scatter: there
    is nothing to average, and the fired order keeps it.
    """
    ws = [float(w) for _, w in samples]
    n = len(ws)
    if n == 0:
        raise ValueError("wave_estimate: empty sample")
    if not all(math.isfinite(w) and abs(w) < 1e9 for w in ws):
        raise ValueError("wave_estimate: W must be finite and below 1e9 ms")
    center = float(statistics.median(ws))
    if n == 1:
        return WaveEstimate(center, averaging_se(1), 1, SCATTER_MS)
    robust = _robust_sigma(ws)
    return WaveEstimate(center, averaging_se(n, scatter=robust), n, robust)


def alpha_beta(
    stream: Iterable[tuple[float, float]],
    k0: float = 0.27,
) -> list[tuple[float, float, float]]:
    """Track state ``(W, W')`` along a returning probe stream.

    Constant-gain alpha-beta (Kalman-lite). ``k0`` is the prior slope
    W' in milliseconds of wait per millisecond of send. Predict
    ``W <- W + W' * dt``, then

        W  <- W  + alpha * innov
        W' <- W' + (beta / dt) * innov

    with alpha=0.30 and beta=alpha^2/(2-alpha). The stream is sorted by
    send. A zero gap updates the level only. W' is clipped to [-1, 3]
    so a few-millisecond pair cannot invent a slope out of the 19 ms noise.

    Returns ``(send, W, W')`` after each update. The last row is the state
    carried into the next release.
    """
    pts = sorted((float(s), float(w)) for s, w in stream)
    if not pts:
        return []
    send, level = pts[0]
    slope = float(k0)
    track = [(send, level, slope)]
    for nxt, measured in pts[1:]:
        dt = nxt - send
        if dt > 1e-6:
            level = level + slope * dt
            innov = measured - level
            level = level + ALPHA * innov
            slope = slope + (BETA / dt) * innov
            slope = min(WPRIME_CLIP[1], max(WPRIME_CLIP[0], slope))
        else:
            level = level + ALPHA * (measured - level)
        send = nxt
        track.append((send, level, slope))
    return track


def reject_waves(
    rows: Iterable[dict],
    gap_ms: float = NEAR_GAP_MS,
) -> list[dict]:
    """Cluster class-11000 rows into near-simultaneous ``(send, W)`` waves."""
    by_day: dict[str, list[tuple[float, float, int]]] = {}
    for row in rows:
        if row.get("class") != "11000":
            continue
        sent = row.get("sent_gate_ms")
        rt = row.get("rt_ms")
        if sent is None or rt is None:
            continue
        rt_f = float(rt)
        sent_f = float(sent)
        if not (0.0 < rt_f < 3000.0) or not (-8000.0 < sent_f < 2500.0):
            continue
        by_day.setdefault(str(row.get("date")), []).append(
            (sent_f, rt_f - 9.0, int(row.get("shot") or 0))
        )
    waves = []
    for date, pts in sorted(by_day.items()):
        pts.sort()
        clusters: list[list[tuple[float, float, int]]] = [[pts[0]]]
        for pt in pts[1:]:
            if pt[0] - clusters[-1][-1][0] > gap_ms:
                clusters.append([pt])
            else:
                clusters[-1].append(pt)
        for cluster in clusters:
            samples = [(s, w) for s, w, _ in cluster]
            est = wave_estimate(samples)
            waves.append({
                "date": date,
                "shot": cluster[0][2],
                "n": est.n,
                "center": est.center,
                "se": est.se,
                "robust_sigma": est.robust_sigma,
                "span": cluster[-1][0] - cluster[0][0],
                "samples": samples,
            })
    return waves


def _empirical_se(samples: Sequence[tuple[float, float]], n_sub: int, trials: int, rng: random.Random) -> float:
    """Std of the median of ``n_sub`` draws (with replacement) around the full median."""
    ws = [w for _, w in samples]
    full = statistics.median(ws)
    n = len(ws)
    estimates = [
        statistics.median(ws[rng.randrange(n)] for _ in range(n_sub))
        for _ in range(trials)
    ]
    if len(estimates) < 2:
        return 0.0
    return statistics.pstdev(estimate - full for estimate in estimates)


def _self_test() -> None:
    import sys

    sys.path.insert(0, "/root/sarkhati-final-chanse/tools/mcp-logs")
    import readers

    rows = readers.shot_params(since="2026-11-11", until="2026-12-14")
    for row in rows:
        row.pop("order_id", None)
    focus = [r for r in rows if r.get("date") in ("2026-12-01", "2026-12-02")]
    waves = [w for w in reject_waves(focus) if w["n"] >= 3]
    print("reject waves 2026-12-01 and 2026-12-02 (W = rt_ms - 9)")
    print(f"{'date':<12} {'shot':>4} {'n':>4} {'center':>8} {'se':>8} {'rsigma':>8} {'span':>8}")
    for wave in waves:
        print(
            f"{wave['date']:<12} {wave['shot']:4d} {wave['n']:4d} "
            f"{wave['center']:8.1f} {wave['se']:8.2f} {wave['robust_sigma']:8.2f} {wave['span']:8.1f}"
        )
    print()
    print("1/sqrt(N) model: se = sqrt(9^2 + (19^2 - 9^2) / N);  N=1 keeps 19 ms")
    print(f"{'N':>4} {'model_se':>10}")
    for n in (1, 2, 4, 8, 16, 32):
        print(f"{n:4d} {averaging_se(n):10.2f}")
    rng = random.Random(11)
    big = [w for w in waves if w["n"] >= 16]
    print()
    print("empirical SE of the median, with replacement, inside each n>=16 wave")
    print(f"{'date':<12} {'N':>4} {'emp_se':>8} {'model_19':>8}")
    for wave in big:
        for n in (1, 2, 4, 8, 16):
            emp = _empirical_se(wave["samples"], n, 400, rng)
            print(f"{wave['date']:<12} {n:4d} {emp:8.2f} {averaging_se(n):8.2f}")
    print()
    print(
        f"single fired order keeps {SCATTER_MS:.0f} ms; "
        f"the center's SE floors near {FLOOR_MS:.0f} ms"
    )
    for day in ("2026-12-01", "2026-12-02"):
        stream = []
        for wave in waves:
            if wave["date"] == day:
                stream.extend(wave["samples"])
        track = alpha_beta(stream, k0=0.27)
        if not track:
            continue
        send, level, slope = track[-1]
        print(
            f"alpha-beta {day} k0=0.27 alpha={ALPHA:.2f} beta={BETA:.4f} "
            f"n={len(track)} final_send={send:.1f} W={level:.1f} W'={slope:.3f}"
        )


if __name__ == "__main__":
    _self_test()
