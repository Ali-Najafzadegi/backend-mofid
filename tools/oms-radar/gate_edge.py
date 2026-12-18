"""Send-axis gate edge for one morning.

Pools class-11000 rejects and class-ok accepts. Sends are clustered into
waves: after sorting, a gap above 40 ms starts a new wave. A wave that
contains both classes is mixed. The crossing is the send that minimises
misclassification (midpoint between the last send on the reject side of the
cut and the next send). Its sigma is a bootstrap standard deviation.

When no wave is mixed, the reject-to-accept cut sits in the inter-wave gap.
The crossing is then the midpoint of that gap and sigma is half the gap:
the edge is only known to lie somewhere between the two waves.

Offline. Does not read credentials or talk to a broker.
"""

from __future__ import annotations

import math
import random
import statistics
from collections import defaultdict
from typing import Iterable, Optional, Sequence

WAVE_GAP_MS = 40.0
N_BOOT = 300

__all__ = ("gate_on_send_axis", "step_location")


def step_location(pts: Sequence[tuple[float, int]]) -> Optional[tuple[float, int]]:
    """Minimum-misclassification cut. ``pts`` are ``(send, accept)`` with accept in {0, 1}.

    Returns ``(crossing_send, misclassifications)`` or None when one class is missing.
    """
    # A NaN send never equals itself, so the equal-send scan below would not advance.
    pts = [(float(s), int(f)) for s, f in pts if math.isfinite(float(s))]
    if len(pts) < 2:
        return None
    ordered = sorted(pts)
    n_acc = sum(flag for _, flag in ordered)
    n_rej = len(ordered) - n_acc
    if n_acc == 0 or n_rej == 0:
        return None
    best: Optional[float] = None
    best_mis = 10 ** 9
    acc_le = 0
    i = 0
    n = len(ordered)
    while i < n:
        j = i
        send_i = ordered[i][0]
        while j < n and ordered[j][0] == send_i:
            acc_le += ordered[j][1]
            j += 1
        rej_le = j - acc_le
        mis = (n_rej - rej_le) + acc_le
        if mis < best_mis:
            best_mis = mis
            if j < n:
                best = 0.5 * (send_i + ordered[j][0])
            else:
                best = send_i
        i = j
    if best is None:
        return None
    return best, best_mis


def _clusters(pts: Sequence[tuple[float, int]], gap_ms: float) -> list[list[tuple[float, int]]]:
    ordered = sorted(pts)
    clusters: list[list[tuple[float, int]]] = [[ordered[0]]]
    for pt in ordered[1:]:
        if pt[0] - clusters[-1][-1][0] > gap_ms:
            clusters.append([pt])
        else:
            clusters[-1].append(pt)
    return clusters


def _bootstrap_sigma(pts: Sequence[tuple[float, int]], n_boot: int, rng: random.Random) -> Optional[float]:
    base = step_location(pts)
    if base is None:
        return None
    draws = []
    n = len(pts)
    for _ in range(n_boot):
        sample = [pts[rng.randrange(n)] for _ in range(n)]
        got = step_location(sample)
        if got is not None:
            draws.append(got[0])
    if len(draws) < 20:
        return None
    return float(statistics.pstdev(draws))


def gate_on_send_axis(
    day_rows: Iterable[dict],
    gap_ms: float = WAVE_GAP_MS,
    n_boot: int = N_BOOT,
    seed: int = 11,
) -> dict:
    """Crossing send where rejects give way to accepts, plus a sigma.

    Returns ``crossing_send``, ``sigma``, and ``where`` (``mixed`` or ``gap``).
    """
    pts: list[tuple[float, int]] = []
    for row in day_rows:
        sent = row.get("sent_gate_ms")
        if sent is None:
            continue
        send = float(sent)
        if not (-8000.0 < send < 2500.0):
            continue
        kind = row.get("class")
        if kind == "11000":
            rt = row.get("rt_ms")
            if rt is None or not (0.0 < float(rt) < 3000.0):
                continue
            pts.append((send, 0))
        elif kind == "ok" and isinstance(row.get("wait_ms"), (int, float)):
            pts.append((send, 1))
    if not pts or not any(flag == 0 for _, flag in pts) or not any(flag == 1 for _, flag in pts):
        return {
            "crossing_send": None,
            "sigma": None,
            "where": None,
            "n_reject": sum(1 for _, flag in pts if flag == 0),
            "n_accept": sum(1 for _, flag in pts if flag == 1),
            "n_mixed": 0,
            "gap_ms": None,
        }
    clusters = _clusters(pts, gap_ms)
    mixed = []
    for cluster in clusters:
        n_rej = sum(1 for _, flag in cluster if flag == 0)
        n_acc = sum(1 for _, flag in cluster if flag == 1)
        if n_rej and n_acc:
            mixed.append(cluster)
    last_rej = max(send for send, flag in pts if flag == 0)
    first_ok = min(send for send, flag in pts if flag == 1)
    gap = first_ok - last_rej
    rng = random.Random(seed)
    if mixed:
        cluster = max(mixed, key=len)
        located = step_location(cluster)
        crossing = None if located is None else located[0]
        sigma = _bootstrap_sigma(cluster, n_boot, rng)
        where = "mixed"
    else:
        crossing = 0.5 * (last_rej + first_ok)
        sigma = abs(gap) / 2.0
        where = "gap"
    return {
        "crossing_send": crossing,
        "sigma": sigma,
        "where": where,
        "n_reject": sum(1 for _, flag in pts if flag == 0),
        "n_accept": sum(1 for _, flag in pts if flag == 1),
        "n_mixed": len(mixed),
        "gap_ms": gap,
        "mix_n": None if not mixed else len(max(mixed, key=len)),
    }


def _median(values: list[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.median(values))


def _self_test() -> None:
    import sys

    sys.path.insert(0, "/root/sarkhati-final-chanse/tools/mcp-logs")
    import readers

    rows = readers.shot_params(since="2026-11-11", until="2026-12-14")
    for row in rows:
        row.pop("order_id", None)
    by_day: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_day[str(row.get("date"))].append(row)
    results = []
    print(f"{'date':<12} {'where':<6} {'cross':>8} {'sigma':>8} {'gap':>8} {'n0':>4} {'n1':>4} {'mix_n':>6}")
    for date in sorted(by_day):
        edge = gate_on_send_axis(by_day[date])
        edge["date"] = date
        results.append(edge)
        cross = edge["crossing_send"]
        sigma = edge["sigma"]
        gap = edge["gap_ms"]
        print(
            f"{date:<12} {str(edge['where']):<6} "
            f"{'' if cross is None else format(cross, '8.1f')} "
            f"{'' if sigma is None else format(sigma, '8.2f')} "
            f"{'' if gap is None else format(gap, '8.1f')} "
            f"{edge['n_reject']:4d} {edge['n_accept']:4d} {edge['n_mixed']:6d}"
        )
    mixed = [r for r in results if r["where"] == "mixed" and r["sigma"] is not None]
    gaps = [r for r in results if r["where"] == "gap"]
    sigmas = [r["sigma"] for r in mixed]
    print()
    print(f"mornings {len(results)}")
    print(f"mixed_waves {len(mixed)}")
    print(f"inter_wave_gap {len(gaps)}")
    print(f"mixed_sigma_median {_median(sigmas)}")
    print(f"mixed_sigma_mean {None if not sigmas else statistics.fmean(sigmas)}")
    half = [abs(r["gap_ms"]) / 2.0 for r in gaps if r["gap_ms"] is not None]
    print(f"gap_half_median {_median(half)}")


if __name__ == "__main__":
    _self_test()
