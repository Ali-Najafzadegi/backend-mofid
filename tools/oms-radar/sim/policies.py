"""Three firing policies for the OMS-queue simulator.

STATIC is a fixed 3-group ladder. Priors are the linear release for the
module default k=0.27 and T=80, using the regime's typical wait at send -300:

    s* = (80 - W + 0.27 * -300) / 1.27

    light W=150  -> -118.898
    medium W=375 -> -295.906
    heavy W=755  -> -595.276

RADAR uses the same ladder as its plan, spends the early wave as scouts, and
may pull a key up to 80 ms earlier (never later) from estimator + denoise +
silence_bound + release_decision. Only shots whose answers have already
arrived are visible. ORACLE is built in oms_sim.oracle_plan; it knows W and
T_open and does not know the clock error or the per-order scatter.

Layout slots are A1..A17. They are not brokerage accounts.
"""

from __future__ import annotations

import math
import statistics
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import clock_anchor
import denoise
import estimator

PRIORS = {
    "light": (80.0 - 150.0 + 0.27 * -300.0) / 1.27,
    "medium": (80.0 - 375.0 + 0.27 * -300.0) / 1.27,
    "heavy": (80.0 - 755.0 + 0.27 * -300.0) / 1.27,
}

# Eight early waves, 340 ms apart, each wave inside a 24 ms window so denoise
# treats the accounts as one near-simultaneous cluster (gap rule is 40 ms).
SCOUT_WAVES = (-1200.0, -860.0, -520.0, -180.0)
SPACING = 340.0
N_ACCOUNTS = 17

_TEMPLATES: dict[int, tuple] = {}


class Assumptions:
    """What the radar tool believes. The world may disagree."""

    __slots__ = ("T", "lag", "k_override", "max_pull", "lb_trigger", "n_scouts")

    def __init__(
        self,
        T: float = 80.0,
        lag: float = 9.0,
        k_override: float | None = None,
        max_pull: float = 80.0,
        lb_trigger: float = 150.0,
        n_scouts: int = 8,
    ) -> None:
        self.T = float(T)
        self.lag = float(lag)
        self.k_override = None if k_override is None else float(k_override)
        self.max_pull = float(max_pull)
        self.lb_trigger = float(lb_trigger)
        self.n_scouts = int(n_scouts)


def _linspace(n: int, lo: float, hi: float) -> tuple[float, ...]:
    if n <= 0:
        return ()
    if n == 1:
        return (0.5 * (lo + hi),)
    step = (hi - lo) / (n - 1)
    return tuple(lo + i * step for i in range(n))


def get_template(n_scouts: int = 8) -> tuple[dict, ...]:
    """Scout accounts plus a light/medium/heavy key ladder. Sends are immutable tuples."""
    if n_scouts in _TEMPLATES:
        return _TEMPLATES[n_scouts]
    if n_scouts < 1 or n_scouts > N_ACCOUNTS - 3:
        raise ValueError("n_scouts must leave at least 3 key accounts")
    rows = []
    offsets = _linspace(n_scouts, -12.0, 12.0)
    for i, offset in enumerate(offsets):
        base = tuple(wave + offset for wave in SCOUT_WAVES)
        rows.append(
            {
                "account": f"A{i + 1}",
                "index": i,
                "role": "scout",
                "group": "scout",
                "sends": base,
                "key_idx": 0,
            }
        )
    n_keys = N_ACCOUNTS - n_scouts
    base_n = n_keys // 3
    extra = n_keys % 3
    counts = [base_n + (1 if g < extra else 0) for g in range(3)]
    groups = ("light", "medium", "heavy")
    cursor = n_scouts
    for group, count in zip(groups, counts):
        prior = PRIORS[group]
        stagger = _linspace(count, -20.0, 20.0) if count > 1 else (0.0,)
        for offset in stagger:
            key = prior + offset
            sends = tuple(key + j * SPACING for j in range(4))
            rows.append(
                {
                    "account": f"A{cursor + 1}",
                    "index": cursor,
                    "role": "key",
                    "group": group,
                    "sends": sends,
                    "key_idx": 0,
                }
            )
            cursor += 1
    template = tuple(rows)
    _TEMPLATES[n_scouts] = template
    return template


def _wave_centers(pairs: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """One (send, stamp) median per 40 ms wave, so doppler sees chords rather than scatter."""
    if not pairs:
        return []
    ordered = sorted(pairs)
    clusters = [[ordered[0]]]
    for point in ordered[1:]:
        if point[0] - clusters[-1][-1][0] > 40.0:
            clusters.append([point])
        else:
            clusters[-1].append(point)
    centers = []
    for cluster in clusters:
        centers.append(
            (
                float(statistics.median(point[0] for point in cluster)),
                float(statistics.median(point[1] for point in cluster)),
            )
        )
    return centers


def _latest_cluster(samples: list[tuple[float, float]], gap: float) -> list[tuple[float, float]]:
    clusters = [[samples[0]]]
    for point in samples[1:]:
        if point[0] - clusters[-1][-1][0] > gap:
            clusters.append([point])
        else:
            clusters[-1].append(point)
    usable = [cluster for cluster in clusters if len(cluster) >= 2]
    if usable:
        return usable[-1]
    return clusters[-1]


def make_decide(assumptions: Assumptions | None = None):
    """Return decide(t_now, plan_key, visible, silent_sends) -> (send, reason).

    Returned answers drive the point estimate. A probe that has been sent and
    has not returned drives silence_bound. release_decision applies both and
    is the only place a key is allowed to move.
    """
    if assumptions is None:
        assumptions = Assumptions()
    errors: list[str] = []
    outside: list[str] = []
    n_errors = [0]
    anchor_ok = clock_anchor.fresh_bound_ok({"fresh": True, "bound_ms": 3.5}) is True
    frame = clock_anchor.gate_on_local_clock(0.0, assumptions.T)
    horizon = float(frame["t_open_oms_ms"])
    lag = float(estimator.STAMP_LAG_MS)
    k_override = assumptions.k_override
    max_pull = assumptions.max_pull
    trigger = assumptions.lb_trigger
    prior_k = estimator.fit_k(())

    def decide(t_now: float, plan_key: float, visible: list[dict], silent_sends: list[float]):
        if not anchor_ok:
            return plan_key, "hold_plan"
        try:
            return _release(t_now, plan_key, visible, silent_sends)
        except Exception as exc:  # the library under test raised; do not patch it
            n_errors[0] += 1
            if len(errors) < 6:
                errors.append(f"{type(exc).__name__}: {exc}")
            return plan_key, "hold_plan"

    def _release(t_now, plan_key, visible, silent_sends):
        rejects = []
        for row in visible:
            if row.get("class") != "11000":
                continue
            sent = row.get("sent_gate_ms")
            rt = row.get("rt_ms")
            if sent is None or rt is None:
                continue
            rejects.append(row)
        W = None
        s_wave = None
        k = prior_k
        if rejects:
            samples = sorted(
                (float(row["sent_gate_ms"]), float(row["rt_ms"]) - lag) for row in rejects
            )
            chosen = _latest_cluster(samples, 40.0)
            estimate = denoise.wave_estimate(chosen)
            s_den = float(statistics.median(point[0] for point in chosen))
            W = float(estimate.center)
            s_wave = s_den
            try:
                level_w, level_s = estimator.wave_level(rejects)
            except ValueError:
                level_w, level_s = None, None
            if estimate.n >= 2:
                if level_w is not None and level_s + 1.0 >= s_den:
                    W = float(level_w)
                    s_wave = float(level_s)
            elif level_w is not None:
                W = float(level_w)
                s_wave = float(level_s)
            track = denoise.alpha_beta(samples, k0=prior_k)
            k_ab = track[-1][2] if track else prior_k
            pairs = []
            for row in rejects:
                create = row.get("create_gate_ms")
                if create is None:
                    continue
                pairs.append((float(row["sent_gate_ms"]), float(create)))
            centers = _wave_centers(pairs)
            has_chord = False
            if len(centers) >= 2:
                has_chord = centers[-1][0] - centers[0][0] > estimator.DOPPLER_MIN_DSEND_MS
            if has_chord:
                k_hat = estimator.doppler_k(centers)
                k = estimator.fit_k((k_hat, k_ab))
            else:
                k = estimator.fit_k((k_ab,))
        if k_override is not None:
            k = k_override
        if W is None:
            s_pt = plan_key
        else:
            s_pt = estimator.solve_release(W, s_wave, k, T=horizon)
        if silent_sends:
            probe = min(silent_sends)
            wait_lb, send_cap = estimator.silence_bound(probe, t_now, k, T=horizon, lag=lag)
        elif W is not None:
            # The probe already answered, so the silence alarm is gone.
            # The measured wait is what authorises a pull; the aim is the point estimate.
            wait_lb = W
            send_cap = s_pt
        else:
            return plan_key, "hold_plan"
        send, reason = estimator.release_decision(
            plan_key,
            s_pt,
            send_cap,
            wait_lb,
            max_pull=max_pull,
            lb_trigger=trigger,
        )
        if not math.isfinite(send):
            n_errors[0] += 1
            if len(outside) < 6:
                outside.append(f"non-finite release plan={plan_key} send={send}")
            return plan_key, "hold_plan"
        if send > plan_key + 1e-6 or send < plan_key - max_pull - 1e-6:
            n_errors[0] += 1
            if len(outside) < 6:
                outside.append(f"outside [{plan_key - max_pull}, {plan_key}] -> {send} ({reason})")
            if send > plan_key:
                send = plan_key
            elif send < plan_key - max_pull:
                send = plan_key - max_pull
        return send, reason

    decide.errors = errors
    decide.outside = outside
    decide.n_errors = n_errors
    return decide
