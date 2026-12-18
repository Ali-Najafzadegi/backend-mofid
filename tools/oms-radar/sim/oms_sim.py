"""Synthetic OMS queue. Pure Python, no sockets, no broker.

Times are milliseconds on the OMS clock relative to 08:45:00.000.
A morning draws T_open, a curved FIFO wait W(send), per-order stamp
scatter, a lognormal reply lag, a constant clock error, and a crowd floor.
The simulator accepts a per-account firing plan and returns shot records
only after each answer's arrival time (send + round trip).

stamp = true_send + max(1, W(true_send) + eps)
true_send = client_send + clock_error
rt = queue + lag
An order is accepted when stamp >= T_open (class "ok"); earlier stamps are
class "11000". A second send from the same account inside 300 ms is class
"13021" and does not enter the queue. After an accept is visible the
account sends nothing further.
"""

from __future__ import annotations

import math
import random
from typing import Callable, Iterable, Optional, Sequence

REGIMES = ("light", "medium", "heavy", "extreme-heavy")

# Reply lag is lognormal with the measured p10/p90. The median is
# sqrt(5.4 * 17.4) ≈ 9.69 ms, which is the "~9 ms" the estimator subtracts.
_Z90 = 1.2815515655446004
LAG_MU = 0.5 * math.log(5.4 * 17.4)
LAG_SIGMA = math.log(17.4 / 5.4) / (2.0 * _Z90)

_REGIME_SPEC = {
    "light": {
        "w": ("gauss", 150.0, 20.0, 90.0, 230.0),
        "k_lo": (0.20, 0.40),
        "k_hi": (0.40, 0.75),
        "steep": (0.00, 0.35),
        "crowd": (50.0, 450.0),
    },
    "medium": {
        "w": ("uniform", 300.0, 450.0),
        "k_lo": (0.22, 0.45),
        "k_hi": (0.50, 0.85),
        "steep": (0.40, 1.40),
        "crowd": (250.0, 1100.0),
    },
    "heavy": {
        "w": ("uniform", 650.0, 860.0),
        "k_lo": (0.25, 0.50),
        "k_hi": (0.60, 0.95),
        "steep": (2.00, 3.30),
        "crowd": (500.0, 1700.0),
    },
    "extreme-heavy": {
        "w": ("uniform", 950.0, 1400.0),
        "k_lo": (0.30, 0.55),
        "k_hi": (0.70, 0.95),
        "steep": (2.60, 3.60),
        "crowd": (1600.0, 2300.0),
    },
}


class World:
    """One-factor twists of the measured morning. Defaults are the spec."""

    __slots__ = (
        "eps_std",
        "lag_median",
        "T_open_mean",
        "T_open_std",
        "clock_half_width",
    )

    def __init__(
        self,
        eps_std: float = 19.0,
        lag_median: Optional[float] = None,
        T_open_mean: float = 80.0,
        T_open_std: float = 6.0,
        clock_half_width: float = 3.5,
    ) -> None:
        self.eps_std = float(eps_std)
        self.lag_median = None if lag_median is None else float(lag_median)
        self.T_open_mean = float(T_open_mean)
        self.T_open_std = float(T_open_std)
        self.clock_half_width = float(clock_half_width)


def lag_params(median: Optional[float]) -> tuple[float, float]:
    """(mu, sigma) of log(lag). ``median is None`` keeps the measured p10/p90."""
    if median is None:
        return LAG_MU, LAG_SIGMA
    return math.log(float(median)), LAG_SIGMA


class Morning:
    """One pre-open. W is anchored so W(-300) equals ``W_ref`` (before the 8 ms floor)."""

    __slots__ = (
        "regime",
        "T_open",
        "clock_error",
        "crowd_floor",
        "W_ref",
        "k_lo",
        "k_hi",
        "steep",
        "s_knee",
        "s_far",
        "s_star",
        "_shift",
    )

    def __init__(self) -> None:
        self.regime = ""
        self.T_open = 80.0
        self.clock_error = 0.0
        self.crowd_floor = 0.0
        self.W_ref = 0.0
        self.k_lo = 0.3
        self.k_hi = 0.5
        self.steep = 0.0
        self.s_knee = -400.0
        self.s_far = -1400.0
        self.s_star = -300.0
        self._shift = 0.0

    def prepare(self) -> None:
        self.s_far = self.s_knee - 1000.0
        self._shift = self.W_ref - self._shape(-300.0)

    def _shape(self, s: float) -> float:
        """Integral of the slope with value 0 at the knee.

        The last 100 ms before the gate send steepens, then the slope falls
        back to ``k_hi`` over the next 100 ms. It does not keep accelerating
        after the gate.
        """
        knee = self.s_knee
        if s >= knee:
            k_hi = self.k_hi
            steep = self.steep
            dt = s - knee
            if dt <= 100.0:
                return k_hi * dt + steep * (dt * dt * dt) / 30000.0
            at_gate = k_hi * 100.0 + steep * (100.0 / 3.0)
            v = dt - 100.0
            if v <= 100.0:
                extra = k_hi * v + steep * (v - (v * v) / 100.0 + (v * v * v) / 30000.0)
                return at_gate + extra
            at_tail = at_gate + k_hi * 100.0 + steep * (100.0 / 3.0)
            return at_tail + k_hi * (v - 100.0)
        s_far = self.s_far
        k_lo = self.k_lo
        dk = self.k_hi - k_lo
        if s >= s_far:
            span = knee - s_far
            u = s - s_far
            integral = k_lo * (knee - s) + dk / 3.0e6 * (span * span * span - u * u * u)
            return -integral
        span = knee - s_far
        integral_far = k_lo * span + dk / 3.0e6 * (span * span * span)
        return -integral_far + k_lo * (s - s_far)

    def slope(self, s: float) -> float:
        """dW/ds before the 8 ms floor. Curved on the approach and through the gate ramp."""
        knee = self.s_knee
        if s >= knee:
            u = (s - knee) / 100.0
            if u <= 1.0:
                return self.k_hi + self.steep * u * u
            v = u - 1.0
            if v >= 1.0:
                return self.k_hi
            fade = 1.0 - v
            return self.k_hi + self.steep * fade * fade
        if s <= self.s_far:
            return self.k_lo
        u = (s - self.s_far) / 1000.0
        return self.k_lo + (self.k_hi - self.k_lo) * u * u

    def W(self, s: float) -> float:
        raw = self._shape(s) + self._shift
        if raw > 8.0:
            return raw
        return 8.0


def solve_send(W: Callable[[float], float], target_stamp: float, iters: int = 24) -> float:
    """True send whose noise-free stamp equals ``target_stamp``.

    f(s) = s + W(s) is strictly increasing because dW/ds >= 0.
    Twenty-four bisections on a 12 s bracket leave well under 0.001 ms.
    """
    lo = -8000.0
    hi = 4000.0
    for _ in range(4):
        if lo + W(lo) < target_stamp < hi + W(hi):
            break
        lo -= 4000.0
        hi += 2000.0
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        if mid + W(mid) < target_stamp:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _mix(u: float, bounds: tuple[float, float]) -> float:
    lo, hi = bounds
    return lo + (hi - lo) * u


def generate_morning(rng: random.Random, regime: str, world: World) -> Morning:
    """Draw one morning. The RNG draw count does not depend on the regime or the twist."""
    spec = _REGIME_SPEC[regime]
    z_t = rng.gauss(0.0, 1.0)
    u_clock = rng.random()
    z_w = rng.gauss(0.0, 1.0)
    u_w = rng.random()
    u1 = rng.random()
    u2 = rng.random()
    u3 = rng.random()
    u4 = rng.random()

    morning = Morning()
    morning.regime = regime
    morning.T_open = world.T_open_mean + world.T_open_std * z_t
    morning.clock_error = (u_clock * 2.0 - 1.0) * world.clock_half_width
    kind = spec["w"]
    if kind[0] == "gauss":
        w_ref = kind[1] + kind[2] * z_w
        if w_ref < kind[3]:
            w_ref = kind[3]
        elif w_ref > kind[4]:
            w_ref = kind[4]
    else:
        w_ref = kind[1] + (kind[2] - kind[1]) * u_w
    morning.W_ref = w_ref
    morning.k_lo = _mix(u1, spec["k_lo"])
    morning.k_hi = _mix(u2, spec["k_hi"])
    if morning.k_hi < morning.k_lo:
        morning.k_hi = morning.k_lo
    morning.steep = _mix(u3, spec["steep"])
    morning.crowd_floor = _mix(u4, spec["crowd"])

    k_mid = 0.5 * (morning.k_lo + morning.k_hi)
    s_lin = (morning.T_open - morning.W_ref + k_mid * (-300.0)) / (1.0 + k_mid)
    morning.s_knee = s_lin - 100.0
    morning.prepare()
    # Put the steep ramp in the last 100 ms of send-time before the gate crossing.
    for _ in range(12):
        morning.s_star = solve_send(morning.W, morning.T_open, iters=16)
        err = (morning.s_star - 100.0) - morning.s_knee
        if abs(err) < 0.5:
            break
        morning.s_knee += 0.55 * err
        morning.prepare()
    else:
        morning.s_star = solve_send(morning.W, morning.T_open, iters=16)
    morning.s_star = solve_send(morning.W, morning.T_open, iters=24)
    return morning


def make_noise(
    seed: int,
    world: World,
    n_accounts: int = 17,
    n_shots: int = 4,
) -> dict[tuple[int, int], tuple[float, float]]:
    """Per-(account, shot) (eps, lag). Shared across policies for a paired morning."""
    mu, sigma = lag_params(world.lag_median)
    rng = random.Random(seed)
    table: dict[tuple[int, int], tuple[float, float]] = {}
    for account in range(n_accounts):
        for shot in range(n_shots):
            eps = rng.gauss(0.0, world.eps_std)
            lag = math.exp(mu + sigma * rng.gauss(0.0, 1.0))
            table[(account, shot)] = (eps, lag)
    return table


def oracle_plan(morning: Morning, n_accounts: int = 17) -> list[dict]:
    """Seventeen accounts aimed just after the true gate. Does not know eps or the clock error."""
    rows = []
    for i in range(n_accounts):
        target = morning.T_open + 2.0 + i * 1.0
        client = solve_send(morning.W, target)
        sends = tuple(client + j * 340.0 for j in range(4))
        rows.append(
            {
                "account": f"A{i + 1}",
                "index": i,
                "role": "oracle",
                "group": "oracle",
                "sends": sends,
                "key_idx": 0,
            }
        )
    return rows


def _resolve_one(morning: Morning, account: dict, shot_sends: Sequence[float], noise: dict) -> list[dict]:
    """Fire one account in send-time order. Enforce 300 ms and stop once an accept is visible."""
    indexed = sorted(enumerate(shot_sends), key=lambda item: (item[1], item[0]))
    last: Optional[float] = None
    accept_at: Optional[float] = None
    out: list[dict] = []
    acc_i = account["index"]
    role = account["role"]
    name = account["account"]
    for idx, send in indexed:
        if accept_at is not None and accept_at <= send:
            break
        eps, lag = noise[(acc_i, idx)]
        if last is not None and send - last < 299.999999:
            out.append(
                {
                    "account": name,
                    "account_index": acc_i,
                    "shot": idx + 1,
                    "role": role,
                    "sent_gate_ms": send,
                    "rt_ms": 4.0,
                    "create_gate_ms": None,
                    "class": "13021",
                    "rank": None,
                    "arrival": send + 4.0,
                    "true_stamp": None,
                    "entered_queue": False,
                    "wait_ms": None,
                }
            )
            last = send
            continue
        true_send = send + morning.clock_error
        queue = morning.W(true_send) + eps
        if queue < 1.0:
            queue = 1.0
        stamp = true_send + queue
        rt = queue + lag
        if stamp >= morning.T_open:
            kind = "ok"
            rank = morning.crowd_floor + 22.0 * (stamp - morning.T_open)
        else:
            kind = "11000"
            rank = None
        out.append(
            {
                "account": name,
                "account_index": acc_i,
                "shot": idx + 1,
                "role": role,
                "sent_gate_ms": send,
                "rt_ms": rt,
                "create_gate_ms": stamp - morning.clock_error,
                "class": kind,
                "rank": rank,
                "arrival": send + rt,
                "true_stamp": stamp,
                "entered_queue": True,
                "wait_ms": queue,
            }
        )
        last = send
        if kind == "ok":
            accept_at = send + rt
    return out


def noise_free_score(morning: Morning, send_rows: Iterable[Sequence[float]]) -> float:
    """Lower is better. A reject scores 10000 plus how early it was, so any accept wins."""
    best: Optional[float] = None
    for sends in send_rows:
        last: Optional[float] = None
        for send in sorted(sends):
            if last is not None and send - last < 299.999999:
                continue
            last = send
            true = send + morning.clock_error
            queue = morning.W(true)
            if queue < 1.0:
                queue = 1.0
            stamp = true + queue
            if stamp >= morning.T_open:
                score = stamp - morning.T_open
            else:
                score = 10000.0 + (morning.T_open - stamp)
            if best is None or score < best:
                best = score
    if best is None:
        return 1.0e9
    return best


class Result:
    __slots__ = (
        "best_delta",
        "best_rank",
        "n_ok",
        "n_13021",
        "nf_score",
        "changed",
        "pulls",
        "reasons",
        "first_scout",
        "scout_any",
        "silent_fracs",
        "decision_visible",
        "n_decisions",
    )

    def __init__(self) -> None:
        self.best_delta: Optional[float] = None
        self.best_rank: Optional[float] = None
        self.n_ok = 0
        self.n_13021 = 0
        self.nf_score = 1.0e9
        self.changed = False
        self.pulls: list[float] = []
        self.reasons: list[str] = []
        self.first_scout = False
        self.scout_any = False
        self.silent_fracs: list[float] = []
        self.decision_visible: list[bool] = []
        self.n_decisions = 0


def _summarize(morning: Morning, records: list[dict], nf: float) -> Result:
    result = Result()
    result.nf_score = nf
    ok_accounts = set()
    for rec in records:
        if rec["class"] == "13021":
            result.n_13021 += 1
            continue
        if rec["class"] != "ok":
            continue
        ok_accounts.add(rec["account_index"])
        delta = rec["true_stamp"] - morning.T_open
        if result.best_delta is None or delta < result.best_delta:
            result.best_delta = delta
            result.best_rank = rec["rank"]
    result.n_ok = len(ok_accounts)
    return result


def _clamp_release(send: float, plan: float, max_pull: float) -> float:
    if not math.isfinite(send):
        return plan
    if send > plan:
        return plan
    earliest = plan - max_pull
    if send < earliest:
        return earliest
    return send


def _scout_view(cached: list[list[dict]], t_now: float) -> tuple[int, int, int]:
    n_sent = 0
    n_vis = 0
    n_sil = 0
    for recs in cached:
        for rec in recs:
            send = rec["sent_gate_ms"]
            if send > t_now + 1e-9:
                continue
            n_sent += 1
            if not rec["entered_queue"]:
                continue
            if rec["arrival"] <= t_now + 1e-9:
                n_vis += 1
            else:
                n_sil += 1
    return n_sent, n_vis, n_sil


def simulate(
    morning: Morning,
    accounts: Sequence[dict],
    noise: dict,
    decide: Optional[Callable] = None,
    max_pull: float = 80.0,
) -> Result:
    """Run one plan. ``decide(t_now, plan_key, visible, silent_sends) -> (send, reason)``
    is called only for role=="key" accounts, at the earliest legal pull and once more
    if that release is still in the future. Answers with arrival > t_now are withheld.
    """
    sends = [list(account["sends"]) for account in accounts]
    original = [tuple(row) for row in sends]
    scout_cache: list[list[dict]] = []
    scout_pos: list[int] = []
    for i, account in enumerate(accounts):
        if account["role"] == "scout":
            scout_cache.append(_resolve_one(morning, account, sends[i], noise))
            scout_pos.append(i)

    reasons: list[str] = []
    silent_fracs: list[float] = []
    decision_visible: list[bool] = []
    first_scout = False
    if decide is not None:
        key_ids = [i for i, account in enumerate(accounts) if account["role"] == "key"]
        key_ids.sort(key=lambda i: sends[i][0])
        decided: dict[int, list[dict]] = {}
        first = True
        for i in key_ids:
            plan = original[i][0]

            def market(t_now: float, _decided: dict[int, list[dict]] = decided) -> tuple[list[dict], list[float]]:
                visible: list[dict] = []
                silent: list[float] = []
                bundles = list(scout_cache)
                bundles.extend(_decided.values())
                for recs in bundles:
                    for rec in recs:
                        send = rec["sent_gate_ms"]
                        if send > t_now + 1e-9 or not rec["entered_queue"]:
                            continue
                        if rec["arrival"] <= t_now + 1e-9:
                            visible.append(rec)
                        else:
                            silent.append(send)
                return visible, silent

            # Walk from the earliest legal pull toward the plan. A pull that
            # becomes visible only after silence has aged can still be sent,
            # as long as its release time has not already passed.
            t_now = plan - max_pull
            final = plan
            reason = "hold_plan"
            t_commit = plan
            for _step in range(5):
                visible, silent = market(t_now)
                advised, advised_reason = decide(t_now, plan, visible, silent)
                advised = _clamp_release(advised, plan, max_pull)
                if advised <= t_now + 0.5:
                    final = t_now if advised < t_now else advised
                    reason = advised_reason
                    t_commit = final
                    break
                if advised >= plan - 0.5:
                    if t_now >= plan - 0.5:
                        final = plan
                        reason = advised_reason
                        t_commit = plan
                        break
                    t_now = min(plan, t_now + 40.0)
                    continue
                t_now = advised
            else:
                final = plan
                t_commit = plan
            sends[i][0] = final
            decided[i] = _resolve_one(morning, accounts[i], sends[i], noise)
            n_sent, n_vis, n_sil = _scout_view(scout_cache, t_commit)
            reasons.append(reason)
            decision_visible.append(n_vis > 0)
            if n_sent:
                silent_fracs.append(n_sil / n_sent)
            else:
                silent_fracs.append(0.0)
            if first:
                first_scout = n_vis > 0
                first = False

    records: list[dict] = []
    if decide is None:
        for account, row in zip(accounts, sends):
            records.extend(_resolve_one(morning, account, row, noise))
    else:
        records.extend(rec for bundle in scout_cache for rec in bundle)
        # Key accounts were resolved into ``decided`` after the pull. Re-resolve
        # from the final sends so insurance sees the accept time of the pulled key.
        key_ids = [i for i, account in enumerate(accounts) if account["role"] == "key"]
        for i in key_ids:
            records.extend(_resolve_one(morning, accounts[i], sends[i], noise))

    result = _summarize(morning, records, noise_free_score(morning, sends))
    result.reasons = reasons
    result.silent_fracs = silent_fracs
    result.decision_visible = decision_visible
    result.n_decisions = len(reasons)
    result.first_scout = first_scout
    result.scout_any = any(decision_visible)
    pulls = []
    changed = False
    for before, after in zip(original, sends):
        for old, new in zip(before, after):
            if abs(old - new) > 0.05:
                changed = True
                pulls.append(old - new)
    result.changed = changed
    result.pulls = pulls
    return result


def fire_records(morning: Morning, accounts: Sequence[dict], noise: dict) -> list[dict]:
    """Resolve a fixed plan and return the shot records. No adaptive pull."""
    records: list[dict] = []
    for account in accounts:
        records.extend(_resolve_one(morning, account, list(account["sends"]), noise))
    return records


def check_curve(morning: Morning) -> None:
    """Raise if this morning's wait curve breaks the generator's own identities."""
    w300 = morning.W(-300.0)
    if abs(w300 - morning.W_ref) > 1e-3 and morning.W_ref > 8.0:
        raise AssertionError(f"W(-300)={w300} W_ref={morning.W_ref}")
    stamp = morning.s_star + morning.W(morning.s_star)
    if abs(stamp - morning.T_open) > 1e-2:
        raise AssertionError(f"s* stamp {stamp} != T_open {morning.T_open}")
    prev = None
    s = -2500.0
    while s <= 1500.0:
        value = s + morning.W(s)
        if prev is not None and value < prev - 1e-3:
            raise AssertionError(f"stamp map decreased at {s}: {value} < {prev}")
        prev = value
        s += 5.0
    for s in (
        morning.s_star - 400.0,
        morning.s_star - 150.0,
        -300.0,
        morning.s_star - 30.0,
        morning.s_star,
    ):
        if morning.W(s - 1.0) <= 8.05 or morning.W(s + 1.0) <= 8.05:
            continue
        numeric = morning.W(s + 0.5) - morning.W(s - 0.5)
        if abs(numeric - morning.slope(s)) > 0.05:
            raise AssertionError(
                f"slope mismatch at {s}: numeric {numeric} analytic {morning.slope(s)}"
            )
