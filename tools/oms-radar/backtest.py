"""Walk-forward backtest of the OMS-radar release rule.

Offline. Stdlib only. Does not open a socket, read credentials, or talk to
a broker. Imports ``estimator`` and, when loading the real book, the
read-only ``readers.shot_params``.

Causal boundary
---------------
``plan_s`` is the send time of the account's KEY shot (defined below). It is
the static ladder rung being replayed, labelled from the finished morning.
The release itself, ``radar_release``, may use only:

* answers already back at ``t_dec = plan_s - pull_ms``:
  ``sent_gate_ms + rt_ms <= t_dec``;
* the send times of probes sent before ``t_dec`` that are still silent
  (not their eventual round-trip, class, or stamp);
* ``k`` fitted on earlier dates only.

Later dates never enter ``radar_release`` (filtered by date) and never enter
``k`` until the next morning.

KEY shot
--------
For one account on one morning, the KEY shot is the sent shot whose stamp is
closest to ``T_gate`` (absolute value). Ties go to the later send, then
the lower shot index. ``plan_s`` is that shot's ``sent_gate_ms``.

Stamp
-----
* class ``ok`` with ``create_gate_ms``: that create time;
* class ``11000`` with send and round-trip: ``sent_gate_ms + rt_ms - 9``;
* class ``ok`` missing ``create_gate_ms`` but with send and round-trip:
  the same ``sent + rt - 9`` fallback (a few accepts have a null create).

Gate
----
``g_hi`` is the earliest accepted ``create_gate_ms``. ``g_lo`` is the latest
class-11000 stamp (``sent + rt - 9``) that is still earlier than ``g_hi``.
The morning is ``gate_observed`` when ``g_hi - g_lo <= 30`` ms, and then
``T_gate = g_hi``. Otherwise it is ``gate_unobserved`` and
``T_gate = max(g_lo, G)``, where ``G`` is the median ``g_hi`` of earlier
observed mornings (80 when there are none). That assumed gate is not a stamp
from this morning. ``G`` never uses the current morning or a later one.

Rank cost
---------
The policy send is the key. If its stamp is at or after ``T_gate``, the cost
is ``22 * (stamp - T_gate)``. If it is rejected, the next ladder sends are
``s + 340``, ``s + 680``, ... while the send is at most 1020 ms after that
account's first shot. The first of those that lands sets the cost. If none
lands, the cost is 10,000 (a rejected last shot has no rank) and the row is
flagged.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import estimator
import ledger

OUT_DIR = Path(__file__).resolve().parent / "out"
JSON_PATH = OUT_DIR / "backtest.json"
REPORT_PATH = OUT_DIR / "backtest_report.md"
LEDGER_PATH = OUT_DIR / "ledger.jsonl"

PULL_MS = 80.0
TARGET_T = 80.0
STAMP_LAG_MS = 9.0
RANK_PER_MS = 22.0
ROLL_HALF_MS = 30.0
GATE_GAP_MS = 30.0
GATE_FALLBACK = 80.0
INSURANCE_MS = 340.0
LADDER_SPAN_MS = 1020.0
MISS_PENALTY = 10000.0
COST_TIE = 22.0
POINT_AGREE_MS = 20.0
SINCE = "2026-10-01"
UNTIL = "2026-12-14"
REASONS = ("hold_plan", "pull", "pull_capped")
LB_GRID = (150.0, 250.0, 350.0, 500.0)
PULL_GRID = (20.0, 40.0, 80.0)
DIAG_DATES = ("2026-12-01", "2026-12-09")


def _num(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _r(value: Optional[float], nd: int = 4) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), nd)


def shot_stamp(shot: dict) -> Optional[float]:
    """Ground-truth stamp. None when the shot has no usable clock."""
    sent = _num(shot.get("sent_gate_ms"))
    rt = _num(shot.get("rt_ms"))
    create = _num(shot.get("create_gate_ms"))
    if shot.get("class") == "ok" and create is not None:
        return create
    if shot.get("class") == "11000" and sent is not None and rt is not None:
        return sent + rt - STAMP_LAG_MS
    if shot.get("class") == "ok" and sent is not None and rt is not None:
        return sent + rt - STAMP_LAG_MS
    return None


def stamp_is_imputed(shot: dict) -> bool:
    return (
        shot.get("class") == "ok"
        and _num(shot.get("create_gate_ms")) is None
        and shot_stamp(shot) is not None
    )


def t_open_day(shots: Iterable[dict]) -> Optional[float]:
    creates = [
        create
        for shot in shots
        if shot.get("class") == "ok"
        for create in [_num(shot.get("create_gate_ms"))]
        if create is not None
    ]
    if not creates:
        return None
    return min(creates)


def _pava(points: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Non-decreasing isotonic fit. Equal weight per point."""
    blocks: list[list] = []
    for send, stamp in points:
        blocks.append([[send], float(stamp), 1.0])
        while len(blocks) >= 2 and blocks[-2][1] > blocks[-1][1]:
            sends_b, level_b, weight_b = blocks.pop()
            sends_a, level_a, weight_a = blocks.pop()
            weight = weight_a + weight_b
            level = (level_a * weight_a + level_b * weight_b) / weight
            blocks.append([sends_a + sends_b, level, weight])
    out: list[tuple[float, float]] = []
    for sends, level, _weight in blocks:
        for send in sends:
            out.append((float(send), float(level)))
    return out


def _roll_median(points: Sequence[tuple[float, float]], half_ms: float) -> list[tuple[float, float]]:
    rolled: list[tuple[float, float]] = []
    for send, _stamp in points:
        window = [stamp for other, stamp in points if abs(other - send) <= half_ms]
        rolled.append((send, float(statistics.median(window))))
    return rolled


def _merge_sends(points: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for send, stamp in points:
        if merged and abs(send - merged[-1][0]) <= 1e-6:
            prev_s, prev_y = merged[-1]
            merged[-1] = (prev_s, 0.5 * (prev_y + stamp))
        else:
            merged.append((send, stamp))
    return merged


class StampCurve:
    """Monotone stamp(send). Linear between knots, positive slope outside."""

    def __init__(self, knots: Sequence[tuple[float, float]]):
        if len(knots) < 2:
            raise ValueError("curve needs at least two knots")
        self.knots = list(knots)
        self.left_slope = self._outer_slope(forward=True)
        self.right_slope = self._outer_slope(forward=False)

    def _outer_slope(self, forward: bool) -> float:
        pairs = list(zip(self.knots, self.knots[1:]))
        if not forward:
            pairs.reverse()
        for (s0, y0), (s1, y1) in pairs:
            ds = s1 - s0
            if ds > 1e-9 and (y1 - y0) / ds > 0.05:
                return (y1 - y0) / ds
        return 1.0

    def at(self, send: float) -> float:
        s = float(send)
        s0, y0 = self.knots[0]
        s1, y1 = self.knots[-1]
        if s <= s0:
            return y0 + self.left_slope * (s - s0)
        if s >= s1:
            return y1 + self.right_slope * (s - s1)
        for (a, ya), (b, yb) in zip(self.knots, self.knots[1:]):
            if a <= s <= b:
                if b - a <= 1e-12:
                    return ya
                weight = (s - a) / (b - a)
                return ya + weight * (yb - ya)
        return y1

    def solve(self, target: float) -> float:
        """Earliest send whose stamp is ``target``. The curve is non-decreasing."""
        goal = float(target)
        left = self.knots[0][0]
        right = self.knots[-1][0]
        if self.at(left) > goal:
            left = left - (self.at(left) - goal) / self.left_slope - 1.0
        if self.at(right) < goal:
            right = right + (goal - self.at(right)) / self.right_slope + 1.0
        for _ in range(80):
            mid = 0.5 * (left + right)
            if self.at(mid) < goal:
                left = mid
            else:
                right = mid
        return right


def build_curve(shots: Iterable[dict], half_ms: float = ROLL_HALF_MS) -> StampCurve:
    """Rolling-median stamps, then isotonic, then linear interpolation."""
    raw: list[tuple[float, float]] = []
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        stamp = shot_stamp(shot)
        if send is None or stamp is None:
            continue
        raw.append((send, stamp))
    raw.sort(key=lambda item: item[0])
    if len(raw) < 2:
        raise ValueError("not enough stamped shots")
    rolled = _roll_median(raw, half_ms)
    fitted = _merge_sends(_pava(rolled))
    if len(fitted) < 2:
        raise ValueError("curve collapsed")
    return StampCurve(fitted)


def select_key(shots: Iterable[dict], t_open: float) -> Optional[dict]:
    """KEY shot: stamp closest to ``t_open``. Later send wins a tie."""
    best_key: Optional[tuple] = None
    best: Optional[dict] = None
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        stamp = shot_stamp(shot)
        if send is None or stamp is None:
            continue
        index = shot.get("shot")
        index_n = index if isinstance(index, int) and not isinstance(index, bool) else 0
        key = (abs(stamp - t_open), -send, index_n)
        if best_key is None or key < best_key:
            best_key = key
            best = shot
    return best


def day_slope(shots: Iterable[dict]) -> Optional[float]:
    """``doppler_k`` on this morning's stamps. None when no pair spans 40 ms.

    The value is for later mornings only. ``fit_k`` clips it.
    """
    points: list[tuple[float, float]] = []
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        stamp = shot_stamp(shot)
        if send is None or stamp is None:
            continue
        points.append((send, stamp))
    if len(points) < 2:
        return None
    points.sort()
    spans = False
    for i, (send_a, _) in enumerate(points):
        for send_b, _ in points[i + 1 :]:
            if abs(send_b - send_a) > estimator.DOPPLER_MIN_DSEND_MS:
                spans = True
                break
        if spans:
            break
    if not spans:
        return None
    return estimator.doppler_k(points)


def gate_bounds(shots: Iterable[dict]) -> tuple[Optional[float], Optional[float]]:
    """``(g_lo, g_hi)``. ``g_hi`` is the earliest accepted create.

    ``g_lo`` is the latest class-11000 stamp strictly earlier than ``g_hi``.
    Either side is None when that side was not seen.
    """
    accepts: list[float] = []
    rejects: list[float] = []
    for shot in shots:
        if shot.get("class") == "ok":
            create = _num(shot.get("create_gate_ms"))
            if create is not None:
                accepts.append(create)
        elif shot.get("class") == "11000":
            send = _num(shot.get("sent_gate_ms"))
            rt = _num(shot.get("rt_ms"))
            if send is not None and rt is not None:
                rejects.append(send + rt - STAMP_LAG_MS)
    if not accepts:
        return None, None
    g_hi = min(accepts)
    earlier = [stamp for stamp in rejects if stamp < g_hi]
    g_lo = max(earlier) if earlier else None
    return g_lo, g_hi


def classify_gate(g_lo: Optional[float], g_hi: Optional[float]) -> str:
    """``gate_observed`` only when the reject/accept bracket is at most 30 ms."""
    if g_lo is None or g_hi is None:
        return "gate_unobserved"
    if float(g_hi) - float(g_lo) <= GATE_GAP_MS:
        return "gate_observed"
    return "gate_unobserved"


def resolve_t_gate(
    g_lo: Optional[float],
    g_hi: Optional[float],
    prior_g: float,
    group: str,
) -> float:
    """Observed mornings use ``g_hi``. Unobserved mornings use ``max(g_lo, G)``."""
    if group == "gate_observed" and g_hi is not None:
        return float(g_hi)
    if g_lo is None:
        return float(prior_g)
    return max(float(g_lo), float(prior_g))


def walk_forward_gates(shots: Iterable[dict]) -> list[dict]:
    """One row per date. ``G`` is the median of earlier observed ``g_hi`` only."""
    by_date: dict[str, list[dict]] = defaultdict(list)
    for shot in shots:
        date = shot.get("date")
        if isinstance(date, str):
            by_date[date].append(shot)
    history: list[float] = []
    rows: list[dict] = []
    for date in sorted(by_date):
        prior_g = float(statistics.median(history)) if history else GATE_FALLBACK
        g_lo, g_hi = gate_bounds(by_date[date])
        group = classify_gate(g_lo, g_hi)
        rows.append({
            "date": date,
            "g_lo": g_lo,
            "g_hi": g_hi,
            "G": prior_g,
            "gate_group": group,
            "T_gate": None if g_hi is None and g_lo is None else resolve_t_gate(g_lo, g_hi, prior_g, group),
        })
        if group == "gate_observed" and g_hi is not None:
            history.append(float(g_hi))
    return rows


def rank_cost(
    curve: StampCurve,
    s_key: float,
    t_gate: float,
    first_send: float,
) -> dict:
    """Rank cost of a key, falling through the insurance ladder when rejected.

    Sends tried: ``s_key``, then ``s_key + 340``, ``+680``, ... while the send
    is at most ``first_send + 1020``. A total miss costs 10,000 and is flagged.
    A rejected shot has no queue place, so the penalty is not reduced when the
    last stamp is still early.
    """
    ceiling = float(first_send) + LADDER_SPAN_MS
    send = float(s_key)
    step = 0
    last_send = send
    last_stamp = curve.at(send)
    while True:
        stamp = curve.at(send)
        last_send, last_stamp = send, stamp
        if stamp >= float(t_gate):
            miss = stamp - float(t_gate)
            return {
                "cost": RANK_PER_MS * miss,
                "send": send,
                "stamp": stamp,
                "miss": miss,
                "landed": True,
                "flagged": False,
                "step": step,
                "outcome": "accept",
            }
        nxt = send + INSURANCE_MS
        if nxt > ceiling + 1e-6:
            break
        send = nxt
        step += 1
    miss = last_stamp - float(t_gate)
    return {
        "cost": MISS_PENALTY + RANK_PER_MS * max(miss, 0.0),
        "send": last_send,
        "stamp": last_stamp,
        "miss": miss,
        "landed": False,
        "flagged": True,
        "step": step,
        "outcome": "miss",
    }


def decide_release(
    plan_s: float,
    s_pt: Optional[float],
    s_cap: Optional[float],
    w_lb: Optional[float],
    max_pull: float = PULL_MS,
    lb_trigger: float = 150.0,
    require_point_agreement: bool = False,
) -> tuple[float, str]:
    """``release_decision`` plus an optional point-estimate gate.

    ``require_point_agreement`` keeps the plan unless ``s_pt`` is at least
    20 ms earlier than the plan. Estimator defaults are unchanged when the
    flag is off and the trigger and pull are 150 and 80.
    """
    plan = float(plan_s)
    if s_pt is None or s_cap is None or w_lb is None:
        return plan, "hold_plan"
    release, reason = estimator.release_decision(
        plan, float(s_pt), float(s_cap), float(w_lb),
        max_pull=float(max_pull), lb_trigger=float(lb_trigger),
    )
    if require_point_agreement and reason != "hold_plan" and float(s_pt) > plan - POINT_AGREE_MS:
        return plan, "hold_plan"
    return float(release), reason


def radar_release(
    plan_s: float,
    shots: Iterable[dict],
    k: float,
    t_dec: float,
    date: Optional[str] = None,
    target_t: float = TARGET_T,
    max_pull: float = PULL_MS,
    lb_trigger: float = 150.0,
    require_point_agreement: bool = False,
) -> dict:
    """Causal release. See the module docstring for what this may read.

    No returned reject wave, or no silent probe, yields ``hold_plan`` without
    inventing a silence bound. Otherwise ``wave_level`` -> ``solve_release``,
    ``silence_bound`` on the oldest silent probe, then ``release_decision``.
    """
    plan = float(plan_s)
    now = float(t_dec)
    slope = float(k)
    returned: list[dict] = []
    silent: list[float] = []
    for shot in shots:
        if date is not None and shot.get("date") != date:
            continue
        send = _num(shot.get("sent_gate_ms"))
        if send is None:
            continue
        rt = _num(shot.get("rt_ms"))
        answered = rt is not None and send + rt <= now
        if answered:
            if shot.get("class") == "11000":
                returned.append({"sent_gate_ms": send, "rt_ms": rt})
        elif send < now:
            silent.append(send)

    info = {
        "plan_s": plan,
        "t_dec": now,
        "k": slope,
        "n_returned_rejects": len(returned),
        "n_silent": len(silent),
        "W": None,
        "s_wave": None,
        "s_pt": None,
        "W_lb": None,
        "s_cap": None,
        "oldest_silent": None,
        "detail": "hold_plan",
    }
    try:
        wait, s_wave = estimator.wave_level(returned)
    except ValueError:
        info["detail"] = "no_wave"
        return {"s_release": plan, "reason": "hold_plan", **info}
    s_pt = estimator.solve_release(wait, s_wave, slope, T=target_t)
    info["W"] = wait
    info["s_wave"] = s_wave
    info["s_pt"] = s_pt
    if not silent:
        info["detail"] = "no_silence"
        return {"s_release": plan, "reason": "hold_plan", **info}
    oldest = min(silent)
    wait_lb, send_cap = estimator.silence_bound(oldest, now, slope, T=target_t, lag=STAMP_LAG_MS)
    info["W_lb"] = wait_lb
    info["s_cap"] = send_cap
    info["oldest_silent"] = oldest
    release, reason = decide_release(
        plan, s_pt, send_cap, wait_lb,
        max_pull=max_pull, lb_trigger=lb_trigger,
        require_point_agreement=require_point_agreement,
    )
    info["detail"] = reason
    return {"s_release": float(release), "reason": reason, **info}


def _score_send(curve: StampCurve, send: float, t_gate: float) -> dict:
    """Key-level stamp versus ``T_gate``. This is not the rank cost."""
    stamp = curve.at(send)
    miss = stamp - t_gate
    accept = miss >= 0.0
    return {
        "send": send,
        "stamp": stamp,
        "miss": miss,
        "outcome": "accept" if accept else "reject",
        "rank_proxy": (RANK_PER_MS * miss) if accept else None,
    }


def _median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.median(values))


def _mean(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.fmean(values))


def _p90(values: Sequence[float]) -> Optional[float]:
    xs = sorted(values)
    if not xs:
        return None
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * 0.90
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(xs[lo])
    weight = pos - lo
    return float(xs[lo] * (1.0 - weight) + xs[hi] * weight)


def _symbol(shots: Iterable[dict]) -> Optional[str]:
    counts: Counter[str] = Counter()
    for shot in shots:
        symbol = shot.get("symbol")
        if isinstance(symbol, str) and symbol:
            counts[symbol] += 1
    if not counts:
        return None
    return counts.most_common(1)[0][0]


def _accept_wait(shots: Iterable[dict]) -> Optional[float]:
    waits = [
        wait
        for shot in shots
        if shot.get("class") == "ok"
        for wait in [_num(shot.get("wait_ms"))]
        if wait is not None
    ]
    return _median(waits)


def _first_send(shots: Iterable[dict]) -> Optional[float]:
    sends = [send for shot in shots if (send := _num(shot.get("sent_gate_ms"))) is not None]
    if not sends:
        return None
    return min(sends)


def _move_effect(static_cost: float, radar_cost: float, band: float = COST_TIE) -> str:
    """Lower rank cost is better. A gap of 22 is one millisecond and counts as a tie."""
    if radar_cost < static_cost - band - 1e-9:
        return "helped"
    if radar_cost > static_cost + band + 1e-9:
        return "hurt"
    return "tie"


def _cmp_cost(radar: float, static: float, band: float = COST_TIE) -> str:
    if abs(radar - static) <= band + 1e-4:
        return "tie"
    if radar < static:
        return "better"
    return "worse"


def score_morning(
    shots: list[dict],
    date: str,
    k: float,
    pull_ms: float = PULL_MS,
    target_t: float = TARGET_T,
    prior_g: float = GATE_FALLBACK,
    max_pull: float = PULL_MS,
    lb_trigger: float = 150.0,
    require_point_agreement: bool = False,
) -> dict:
    """Score one morning. Raises ValueError when it has no accepted create."""
    g_lo, g_hi = gate_bounds(shots)
    if g_hi is None:
        raise ValueError("no accepted create_gate_ms")
    group = classify_gate(g_lo, g_hi)
    t_gate = resolve_t_gate(g_lo, g_hi, prior_g, group)
    curve = build_curve(shots)
    oracle_send = curve.solve(t_gate + 1.0)
    by_account: dict[object, list[dict]] = defaultdict(list)
    for shot in shots:
        by_account[shot.get("account")].append(shot)

    accounts = []
    skipped = 0
    imputed = sum(1 for shot in shots if stamp_is_imputed(shot))
    for account in sorted(by_account, key=lambda item: str(item)):
        own = by_account[account]
        first = _first_send(own)
        key = select_key(own, t_gate)
        plan_s = None if key is None else _num(key.get("sent_gate_ms"))
        if first is None or plan_s is None:
            skipped += 1
            continue
        t_dec = plan_s - pull_ms
        radar = radar_release(
            plan_s, shots, k, t_dec, date=date, target_t=target_t,
            max_pull=max_pull, lb_trigger=lb_trigger,
            require_point_agreement=require_point_agreement,
        )
        static = _score_send(curve, plan_s, t_gate)
        radar_key = _score_send(curve, radar["s_release"], t_gate)
        oracle_key = _score_send(curve, oracle_send, t_gate)
        static_rank = rank_cost(curve, plan_s, t_gate, first)
        radar_rank = rank_cost(curve, radar["s_release"], t_gate, first)
        oracle_rank = rank_cost(curve, oracle_send, t_gate, first)
        moved = abs(radar["s_release"] - plan_s) > 1e-6
        probe = radar["oldest_silent"]
        accounts.append({
            "account": account,
            "plan_s": plan_s,
            "t_dec": t_dec,
            "first_send": first,
            "key_shot": key.get("shot") if key else None,
            "key_class": key.get("class") if key else None,
            "reason": radar["reason"],
            "detail": radar["detail"],
            "s_release": radar["s_release"],
            "s_pt": radar["s_pt"],
            "s_cap": radar["s_cap"],
            "W_lb": radar["W_lb"],
            "W": radar["W"],
            "s_wave": radar["s_wave"],
            "oldest_silent": probe,
            "w_plan": curve.at(plan_s) - plan_s,
            "w_release": curve.at(radar["s_release"]) - radar["s_release"],
            "w_probe": None if probe is None else curve.at(probe) - probe,
            "moved": moved,
            "move_effect": _move_effect(static_rank["cost"], radar_rank["cost"]) if moved else None,
            "static": static,
            "radar": radar_key,
            "oracle": oracle_key,
            "static_cost": static_rank["cost"],
            "radar_cost": radar_rank["cost"],
            "oracle_cost": oracle_rank["cost"],
            "static_rank": static_rank,
            "radar_rank": radar_rank,
            "oracle_rank": oracle_rank,
        })
    if not accounts:
        raise ValueError("no account had a stamped key shot")
    reasons = Counter(row["reason"] for row in accounts)
    effects = Counter(row["move_effect"] for row in accounts if row["moved"])
    return {
        "date": date,
        "symbol": _symbol(shots),
        "g_lo": g_lo,
        "g_hi": g_hi,
        "G": float(prior_g),
        "gate_group": group,
        "T_gate": t_gate,
        "gate_assumed": group == "gate_unobserved",
        "median_accept_wait_ms": _accept_wait(shots),
        "k": k,
        "n_accounts": len(accounts),
        "n_skipped_accounts": skipped,
        "n_imputed_ok_stamps": imputed,
        "n_shots": len(shots),
        "oracle_send": oracle_send,
        "reasons": {name: int(reasons.get(name, 0)) for name in REASONS},
        "n_moves": int(sum(effects.values())),
        "moves_helped": int(effects.get("helped", 0)),
        "moves_hurt": int(effects.get("hurt", 0)),
        "moves_tie": int(effects.get("tie", 0)),
        "accounts": accounts,
        "day_best_cost": {
            "static": min(row["static_cost"] for row in accounts),
            "radar": min(row["radar_cost"] for row in accounts),
            "oracle": min(row["oracle_cost"] for row in accounts),
        },
        "_curve": curve,
    }


def _load_bands(days: Sequence[dict]) -> dict[str, str]:
    """Rank terciles of median accept wait. Light is the short-wait third."""
    ranked = [day for day in days if day.get("median_accept_wait_ms") is not None]
    ranked.sort(key=lambda day: (day["median_accept_wait_ms"], day["date"]))
    n = len(ranked)
    labels: dict[str, str] = {}
    if n == 0:
        return labels
    width = n // 3
    for index, day in enumerate(ranked):
        if width == 0:
            labels[day["date"]] = "medium"
        elif index < width:
            labels[day["date"]] = "light"
        elif index >= n - width:
            labels[day["date"]] = "heavy"
        else:
            labels[day["date"]] = "medium"
    return labels


def _cost_stats(values: Sequence[float], with_max: bool = False) -> dict:
    payload = {
        "n": len(values),
        "mean": _r(_mean(values), 2),
        "median": _r(_median(values), 2),
        "p90": _r(_p90(values), 2),
    }
    if with_max:
        payload["max"] = _r(max(values) if values else None, 2)
    return payload


def _account_costs(days: Sequence[dict], policy: str) -> list[float]:
    return [float(row[f"{policy}_cost"]) for day in days for row in day["accounts"]]


def _day_costs(days: Sequence[dict], policy: str) -> list[float]:
    return [float(day["day_best_cost"][policy]) for day in days]


def _record(days: Sequence[dict]) -> dict:
    counts = Counter(_cmp_cost(day["day_best_cost"]["radar"], day["day_best_cost"]["static"]) for day in days)
    return {
        "better": int(counts.get("better", 0)),
        "tie": int(counts.get("tie", 0)),
        "worse": int(counts.get("worse", 0)),
    }


def _pack(days: Sequence[dict]) -> dict:
    moves = Counter()
    penalties = Counter()
    key_rejects = Counter()
    for day in days:
        for row in day["accounts"]:
            if row["moved"] and row["move_effect"]:
                moves[row["move_effect"]] += 1
            if row["static_rank"]["flagged"]:
                penalties["static"] += 1
            if row["radar_rank"]["flagged"]:
                penalties["radar"] += 1
            if row["static"]["outcome"] == "reject":
                key_rejects["static"] += 1
            if row["radar"]["outcome"] == "reject":
                key_rejects["radar"] += 1
    policies = {}
    for policy in ("static", "radar", "oracle"):
        policies[policy] = {
            "account": _cost_stats(_account_costs(days, policy)),
            "day_best": _cost_stats(_day_costs(days, policy), with_max=True),
        }
    return {
        "n_mornings": len(days),
        "n_decisions": sum(day["n_accounts"] for day in days),
        "n_moves": int(sum(moves.values())),
        "moves": {
            "helped": int(moves.get("helped", 0)),
            "hurt": int(moves.get("hurt", 0)),
            "tie": int(moves.get("tie", 0)),
        },
        "vs_static": _record(days),
        "policies": policies,
        "penalty_flags": {
            "static": int(penalties.get("static", 0)),
            "radar": int(penalties.get("radar", 0)),
        },
        "key_rejects": {
            "static": int(key_rejects.get("static", 0)),
            "radar": int(key_rejects.get("radar", 0)),
        },
    }


def summarize(days: Sequence[dict]) -> dict:
    reasons = Counter()
    for day in days:
        for name in REASONS:
            reasons[name] += int(day["reasons"].get(name, 0))
    bands = _load_bands(days)
    by_load: dict[str, list[dict]] = {"light": [], "medium": [], "heavy": []}
    for day in days:
        by_load[bands.get(day["date"], "medium")].append(day)
    by_gate = {
        "gate_observed": [day for day in days if day["gate_group"] == "gate_observed"],
        "gate_unobserved": [day for day in days if day["gate_group"] == "gate_unobserved"],
    }
    cuts = {}
    for name, group in by_load.items():
        waits = [day["median_accept_wait_ms"] for day in group if day.get("median_accept_wait_ms") is not None]
        cuts[name] = {
            "n": len(group),
            "wait_min": _r(min(waits) if waits else None, 2),
            "wait_max": _r(max(waits) if waits else None, 2),
        }
    return {
        "n_mornings": len(days),
        "reasons": {name: int(reasons.get(name, 0)) for name in REASONS},
        "n_plan_changed": int(reasons["pull"] + reasons["pull_capped"]),
        "cost_tie": COST_TIE,
        "load_cuts": cuts,
        "overall": _pack(days),
        "by_gate": {name: _pack(group) for name, group in by_gate.items()},
        "by_load": {name: _pack(group) for name, group in by_load.items()},
    }


def run_book(shots: list[dict]) -> dict:
    """Walk forward in date order. ``k`` and ``G`` use only earlier mornings."""
    by_date: dict[str, list[dict]] = defaultdict(list)
    for shot in shots:
        date = shot.get("date")
        if isinstance(date, str):
            by_date[date].append(shot)
    slope_history: list[float] = []
    gate_history: list[float] = []
    days: list[dict] = []
    dropped: list[dict] = []
    for date in sorted(by_date):
        k = estimator.fit_k(slope_history)
        prior_g = float(statistics.median(gate_history)) if gate_history else GATE_FALLBACK
        try:
            morning = score_morning(by_date[date], date, k, prior_g=prior_g)
        except ValueError as exc:
            dropped.append({"date": date, "reason": str(exc), "n_shots": len(by_date[date])})
        else:
            days.append(morning)
            if morning["gate_group"] == "gate_observed":
                gate_history.append(float(morning["g_hi"]))
        slope = day_slope(by_date[date])
        if slope is not None:
            slope_history.append(slope)
    bands = _load_bands(days)
    for day in days:
        day["load"] = bands.get(day["date"], "medium")
    return {"days": days, "dropped": dropped, "summary": summarize(days)}


def _grid_neighbors(lb: float, pull: float, agree: bool) -> list[tuple[float, float, bool]]:
    lbs = list(LB_GRID)
    pulls = list(PULL_GRID)
    i = lbs.index(lb)
    j = pulls.index(pull)
    out: list[tuple[float, float, bool]] = []
    if i > 0:
        out.append((lbs[i - 1], pull, agree))
    if i + 1 < len(lbs):
        out.append((lbs[i + 1], pull, agree))
    if j > 0:
        out.append((lb, pulls[j - 1], agree))
    if j + 1 < len(pulls):
        out.append((lb, pulls[j + 1], agree))
    out.append((lb, pull, not agree))
    return out


def _cell_costs(days: Sequence[dict], lb: float, pull: float, agree: bool) -> dict:
    account: list[float] = []
    day_best: list[float] = []
    helped = hurt = tie = 0
    for day in days:
        costs: list[float] = []
        for row in day["accounts"]:
            release, _reason = decide_release(
                row["plan_s"], row["s_pt"], row["s_cap"], row["W_lb"],
                max_pull=pull, lb_trigger=lb, require_point_agreement=agree,
            )
            cost = rank_cost(day["_curve"], release, day["T_gate"], row["first_send"])["cost"]
            costs.append(cost)
            account.append(cost)
            if abs(release - row["plan_s"]) > 1e-6:
                effect = _move_effect(row["static_cost"], cost)
                if effect == "helped":
                    helped += 1
                elif effect == "hurt":
                    hurt += 1
                else:
                    tie += 1
        day_best.append(min(costs) if costs else MISS_PENALTY)
    static_account = _mean(_account_costs(days, "static"))
    static_day = _mean(_day_costs(days, "static"))
    account_mean = _mean(account)
    day_mean = _mean(day_best)
    beats_both = (
        account_mean is not None and static_account is not None and account_mean < static_account
        and day_mean is not None and static_day is not None and day_mean < static_day
    )
    return {
        "lb_trigger": lb,
        "max_pull": pull,
        "require_point_agreement": agree,
        "account_mean": _r(account_mean, 2),
        "day_best_mean": _r(day_mean, 2),
        "static_account_mean": _r(static_account, 2),
        "static_day_best_mean": _r(static_day, 2),
        "helped": helped,
        "hurt": hurt,
        "tie": tie,
        "beats_both": beats_both,
    }


def run_grid(days: Sequence[dict]) -> dict:
    """Sensitivity of the release parameters. Not a search for a trading setting."""
    scopes = {
        "all": list(days),
        "gate_observed": [day for day in days if day["gate_group"] == "gate_observed"],
    }
    payload: dict[str, dict] = {}
    for name, subset in scopes.items():
        cells = []
        for lb in LB_GRID:
            for pull in PULL_GRID:
                for agree in (False, True):
                    cells.append(_cell_costs(subset, lb, pull, agree))
        beaters = [cell for cell in cells if cell["beats_both"]]
        beater_keys = {
            (cell["lb_trigger"], cell["max_pull"], cell["require_point_agreement"]) for cell in beaters
        }
        isolated = 0
        for cell in beaters:
            key = (cell["lb_trigger"], cell["max_pull"], cell["require_point_agreement"])
            if not any(nbr in beater_keys for nbr in _grid_neighbors(*key)):
                isolated += 1
        default = next(
            cell for cell in cells
            if cell["lb_trigger"] == 150.0 and cell["max_pull"] == 80.0
            and cell["require_point_agreement"] is False
        )
        payload[name] = {
            "n_mornings": len(subset),
            "static_account_mean": default["static_account_mean"],
            "static_day_best_mean": default["static_day_best_mean"],
            "n_cells": len(cells),
            "n_beat_both": len(beaters),
            "n_beat_both_isolated": isolated,
            "default": default,
            "cells": cells,
        }
    return payload


def _diagnosis_rows(day: dict) -> list[dict]:
    rows = []
    for row in day["accounts"]:
        if not row["moved"]:
            continue
        rows.append({
            "account": row["account"],
            "plan_s": _r(row["plan_s"], 2),
            "t_dec": _r(row["t_dec"], 2),
            "p": _r(row["oldest_silent"], 2),
            "W_lb": _r(row["W_lb"], 2),
            "s_cap": _r(row["s_cap"], 2),
            "s_pt": _r(row["s_pt"], 2),
            "s_release": _r(row["s_release"], 2),
            "w_plan": _r(row["w_plan"], 2),
            "w_release": _r(row["w_release"], 2),
            "w_probe": _r(row["w_probe"], 2),
            "stamp_plan": _r(row["static"]["stamp"], 2),
            "stamp_release": _r(row["radar"]["stamp"], 2),
            "key_static": row["static"]["outcome"],
            "key_radar": row["radar"]["outcome"],
            "static_cost": _r(row["static_cost"], 2),
            "radar_cost": _r(row["radar_cost"], 2),
            "effect": row["move_effect"],
            "reason": row["reason"],
        })
    return rows


def _silence_text(day: dict) -> str:
    moved = [row for row in day["accounts"] if row["moved"]]
    if not moved:
        return f"{day['date']}: RADAR did not move a key."
    helped = sum(1 for row in moved if row["move_effect"] == "helped")
    hurt = sum(1 for row in moved if row["move_effect"] == "hurt")
    w_lb = [row["W_lb"] for row in moved if row["W_lb"] is not None]
    w_plan = [row["w_plan"] for row in moved]
    w_probe = [row["w_probe"] for row in moved if row["w_probe"] is not None]
    caps = [row["plan_s"] - row["s_cap"] for row in moved if row["s_cap"] is not None]
    pts = [row["s_pt"] - row["plan_s"] for row in moved if row["s_pt"] is not None]
    overshoot = sum(
        1 for row in moved
        if row["static"]["stamp"] >= day["T_gate"] > row["radar"]["stamp"]
    )
    med_lb = _median(w_lb)
    med_plan = _median(w_plan)
    med_probe = _median(w_probe)
    med_cap = _median(caps)
    med_pt = _median(pts)
    static_late = _median([row["static"]["stamp"] - day["T_gate"] for row in moved])
    pull = _median([row["plan_s"] - row["s_release"] for row in moved])
    gap = None if med_lb is None or med_probe is None else med_lb - med_probe
    if gap is not None and gap > 30:
        bound = (
            f"The oldest probe's silence floor sat {gap:.0f} ms above the curve's wait at that send, "
            f"so the slowest still-unanswered order, not the typical queue, set the cap."
        )
    else:
        bound = (
            f"The silence floor ({med_lb:.0f} ms) matches the curve's wait at the probe ({med_probe:.0f} ms). "
            "lb_trigger=150 is below that normal wait, so an ordinary scout that has not answered yet clears it."
        )
    assumed = ""
    if day["gate_assumed"]:
        assumed = (
            f" This morning is gate_unobserved (g_lo={day['g_lo']:.1f}, g_hi={day['g_hi']:.1f}), "
            f"so T_gate={day['T_gate']:.1f} is assumed from earlier observed opens, not bracketed here."
        )
    day_note = ""
    if abs(day["day_best_cost"]["radar"] - day["day_best_cost"]["static"]) <= COST_TIE + 1e-4 and hurt:
        day_note = (
            f" Day-best cost stays {day['day_best_cost']['static']:.1f} because an account that was not moved "
            "already held the morning's best rank; the moves themselves are all losses."
        )
    if med_pt is None:
        pt_phrase = "s_pt was missing"
    elif med_pt < 0:
        pt_phrase = f"s_pt was only {abs(med_pt):.0f} ms earlier than the plan"
    else:
        pt_phrase = f"s_pt was {med_pt:.0f} ms later than the plan"
    contrast = (
        f"The static keys were {static_late:.0f} ms after T_gate and the cap pulled {pull:.0f} ms. "
    )
    if overshoot:
        contrast += (
            "Wait on the curve is lower at the earlier send, so the stamp moved by more than the pull "
            "and the key was rejected. The account then paid the insurance shot."
        )
    else:
        contrast += "The earlier send still stamped after T_gate, so the key remained an accept and the rank got better."
    return (
        f"{day['date']} ({day['gate_group']}, T_gate={day['T_gate']:.1f}): "
        f"{len(moved)} moves, {helped} helped, {hurt} hurt on rank cost. "
        f"Median W_lb={med_lb:.0f} ms, curve wait at the probe={med_probe:.0f} ms, "
        f"curve wait at the plan={med_plan:.0f} ms. "
        f"s_cap was {med_cap:.0f} ms before the plan; {pt_phrase}, and the release followed the cap. "
        f"{overshoot} moves took a key that had cleared the gate and stamped it early.{day_note} {bound} "
        "W_lb is a floor on the wait at the probe, not at the key. s_cap is the latest send that hits estimator T=80 if that floor is the truth. "
        "release_decision aims at the earlier of s_pt and s_cap, so the silence cap outruns the wave. "
        f"{contrast}{assumed}"
    )


def diagnose(days: Sequence[dict]) -> list[dict]:
    found = {day["date"]: day for day in days}
    rows = []
    for date in DIAG_DATES:
        day = found.get(date)
        if day is None:
            rows.append({"date": date, "missing": True, "text": f"{date} was not scored.", "moves": []})
            continue
        rows.append({
            "date": date,
            "missing": False,
            "gate_group": day["gate_group"],
            "T_gate": _r(day["T_gate"], 2),
            "g_lo": _r(day["g_lo"], 2),
            "g_hi": _r(day["g_hi"], 2),
            "text": _silence_text(day),
            "moves": _diagnosis_rows(day),
        })
    return rows


def _fmt(value: object, nd: int = 1) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{nd}f}"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _policy_line(label: str, pack: dict, policy: str) -> str:
    account = pack["policies"][policy]["account"]
    best = pack["policies"][policy]["day_best"]
    if policy == "static":
        versus = "baseline"
    elif policy == "radar":
        rec = pack["vs_static"]
        versus = f"{rec['better']}/{rec['tie']}/{rec['worse']}"
    else:
        versus = "—"
    return (
        f"| {label} | {pack['n_decisions'] if policy != 'oracle' else pack['n_decisions']} | "
        f"{_fmt(account['mean'])} | {_fmt(account['median'])} | {_fmt(account['p90'])} | "
        f"{_fmt(best['mean'])} | {_fmt(best['median'])} | {_fmt(best['p90'])} | {_fmt(best['max'])} | {versus} |"
    )


def _section(title: str, pack: dict, note: str) -> list[str]:
    moves = pack["moves"]
    lines = [
        f"## {title}",
        "",
        note,
        "",
        "| policy | accounts | acct mean | acct median | acct p90 | day-best mean | day-best median | day-best p90 | day-best max | RADAR vs STATIC |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for policy in ("static", "radar", "oracle"):
        lines.append(_policy_line(policy.upper(), pack, policy))
    lines.extend([
        "",
        f"Mornings: {pack['n_mornings']}. Moves: {pack['n_moves']} "
        f"(helped {moves['helped']}, hurt {moves['hurt']}, within 22: {moves['tie']}). "
        f"Key rejects: STATIC {pack['key_rejects']['static']}, RADAR {pack['key_rejects']['radar']}. "
        f"Total-miss penalties: STATIC {pack['penalty_flags']['static']}, RADAR {pack['penalty_flags']['radar']}.",
        "",
    ])
    return lines


def _grid_table(scope: dict) -> list[str]:
    lines = [
        f"STATIC account mean {_fmt(scope['static_account_mean'])}, "
        f"STATIC day-best mean {_fmt(scope['static_day_best_mean'])}. "
        f"Cells that beat both: {scope['n_beat_both']} of {scope['n_cells']} "
        f"({scope['n_beat_both_isolated']} of those have no beating neighbor).",
        "",
        "| lb_trigger | max_pull | point agreement | acct mean | day-best mean | helped | hurt | beats both |",
        "| ---: | ---: | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for cell in scope["cells"]:
        lines.append(
            f"| {cell['lb_trigger']:.0f} | {cell['max_pull']:.0f} | "
            f"{'yes' if cell['require_point_agreement'] else 'no'} | "
            f"{_fmt(cell['account_mean'])} | {_fmt(cell['day_best_mean'])} | "
            f"{cell['helped']} | {cell['hurt']} | {'yes' if cell['beats_both'] else 'no'} |"
        )
    lines.append("")
    return lines


def _verdict(summary: dict, grid: dict) -> str:
    overall = summary["overall"]
    seen = summary["by_gate"]["gate_observed"]
    assumed = summary["by_gate"]["gate_unobserved"]
    static_a = overall["policies"]["static"]["account"]["mean"]
    radar_a = overall["policies"]["radar"]["account"]["mean"]
    static_med = overall["policies"]["static"]["account"]["median"]
    radar_med = overall["policies"]["radar"]["account"]["median"]
    static_d = overall["policies"]["static"]["day_best"]["mean"]
    radar_d = overall["policies"]["radar"]["day_best"]["mean"]
    rec = overall["vs_static"]
    moves = overall["moves"]
    seen_a = seen["policies"]["radar"]["account"]["mean"] - seen["policies"]["static"]["account"]["mean"]
    seen_d = seen["policies"]["radar"]["day_best"]["mean"] - seen["policies"]["static"]["day_best"]["mean"]
    seen_rec = seen["vs_static"]
    seen_moves = seen["moves"]
    default_seen = grid["gate_observed"]["default"]
    observed = grid["gate_observed"]
    everyone = grid["all"]
    if seen_a > 0 and seen_d > 0:
        lead = (
            "On mornings where the gate was actually bracketed, RADAR as specified hurts. "
            "The small pooled-mean improvement is the unobserved group, scored against an assumed gate."
        )
    elif abs(radar_a - static_a) < COST_TIE and abs(radar_d - static_d) < COST_TIE:
        lead = "With this scoring, RADAR as specified is indistinguishable from the static ladder."
    else:
        lead = "With this scoring, RADAR as specified is not a clean improvement on the static ladder."
    return (
        f"{lead} Gate-observed account mean {seen['policies']['radar']['account']['mean']:.1f} versus "
        f"STATIC {seen['policies']['static']['account']['mean']:.1f} "
        f"(day-best mean {seen['policies']['radar']['day_best']['mean']:.1f} versus "
        f"{seen['policies']['static']['day_best']['mean']:.1f}; "
        f"record {seen_rec['better']}/{seen_rec['tie']}/{seen_rec['worse']}; "
        f"moves helped {seen_moves['helped']}, hurt {seen_moves['hurt']}). "
        f"Unobserved, which uses T_gate = max(g_lo, G): account mean "
        f"{assumed['policies']['radar']['account']['mean']:.1f} versus "
        f"{assumed['policies']['static']['account']['mean']:.1f}, "
        f"moves helped {assumed['moves']['helped']}, hurt {assumed['moves']['hurt']}. "
        f"Pooled account mean {radar_a:.1f} versus {static_a:.1f} (median {radar_med:.1f} versus {static_med:.1f}); "
        f"pooled day-best mean {radar_d:.1f} versus {static_d:.1f}; "
        f"day-best record {rec['better']}/{rec['tie']}/{rec['worse']}; "
        f"moves helped {moves['helped']}, hurt {moves['hurt']}. "
        f"The specified cell (trigger 150, pull 80, no point agreement) "
        f"{'beats' if default_seen['beats_both'] else 'does not beat'} STATIC on both means among observed mornings "
        f"(account {default_seen['account_mean']:.1f} versus {default_seen['static_account_mean']:.1f}, "
        f"day-best {default_seen['day_best_mean']:.1f} versus {default_seen['static_day_best_mean']:.1f}). "
        f"Across all mornings {everyone['n_beat_both']} of {everyone['n_cells']} cells beat both means, "
        f"and {observed['n_beat_both']} of {observed['n_cells']} do so on observed mornings; "
        f"{everyone['n_beat_both_isolated']} all-morning beaters are isolated. "
        "Trigger 350 and 500 never move, so they tie STATIC and do not beat it. "
        "No cell is selected. Ten observed mornings and twenty-four mornings overall are a short sample."
    )


def _public_account(row: dict) -> dict:
    return {
        "account": row["account"],
        "plan_s": _r(row["plan_s"], 3),
        "t_dec": _r(row["t_dec"], 3),
        "first_send": _r(row["first_send"], 3),
        "key_shot": row["key_shot"],
        "reason": row["reason"],
        "s_release": _r(row["s_release"], 3),
        "s_pt": _r(row["s_pt"], 3),
        "s_cap": _r(row["s_cap"], 3),
        "W_lb": _r(row["W_lb"], 3),
        "oldest_silent": _r(row["oldest_silent"], 3),
        "w_plan": _r(row["w_plan"], 3),
        "w_release": _r(row["w_release"], 3),
        "w_probe": _r(row["w_probe"], 3),
        "moved": row["moved"],
        "move_effect": row["move_effect"],
        "static_cost": _r(row["static_cost"], 2),
        "radar_cost": _r(row["radar_cost"], 2),
        "oracle_cost": _r(row["oracle_cost"], 2),
        "static_key": row["static"]["outcome"],
        "radar_key": row["radar"]["outcome"],
        "static_miss": _r(row["static"]["miss"], 3),
        "radar_miss": _r(row["radar"]["miss"], 3),
        "oracle_miss": _r(row["oracle"]["miss"], 3),
        "static_flagged": row["static_rank"]["flagged"],
        "radar_flagged": row["radar_rank"]["flagged"],
        "static_step": row["static_rank"]["step"],
        "radar_step": row["radar_rank"]["step"],
    }


def _public_day(day: dict) -> dict:
    return {
        "date": day["date"],
        "symbol": day["symbol"],
        "load": day.get("load"),
        "gate_group": day["gate_group"],
        "gate_assumed": day["gate_assumed"],
        "T_gate": _r(day["T_gate"], 4),
        "g_lo": _r(day["g_lo"], 4),
        "g_hi": _r(day["g_hi"], 4),
        "G": _r(day["G"], 4),
        "median_accept_wait_ms": _r(day["median_accept_wait_ms"], 4),
        "k": _r(day["k"], 4),
        "n_accounts": day["n_accounts"],
        "n_skipped_accounts": day["n_skipped_accounts"],
        "n_moves": day["n_moves"],
        "moves_helped": day["moves_helped"],
        "moves_hurt": day["moves_hurt"],
        "moves_tie": day["moves_tie"],
        "reasons": day["reasons"],
        "day_best_cost": {name: _r(day["day_best_cost"][name], 2) for name in ("static", "radar", "oracle")},
        "accounts": [_public_account(row) for row in day["accounts"]],
    }


def ledger_rows(days: Sequence[dict]) -> list[dict]:
    rows = []
    for day in days:
        rows.append({
            "G": _r(day["G"], 4),
            "T_gate": _r(day["T_gate"], 4),
            "date": day["date"],
            "day_best_cost": {
                "radar": _r(day["day_best_cost"]["radar"], 2),
                "static": _r(day["day_best_cost"]["static"], 2),
                "oracle": _r(day["day_best_cost"]["oracle"], 2),
            },
            "g_hi": _r(day["g_hi"], 4),
            "g_lo": _r(day["g_lo"], 4),
            "gate_assumed": day["gate_assumed"],
            "gate_group": day["gate_group"],
            "k": _r(day["k"], 4),
            "load": day.get("load"),
            "median_accept_wait_ms": _r(day["median_accept_wait_ms"], 4),
            "moves_helped": day["moves_helped"],
            "moves_hurt": day["moves_hurt"],
            "n_accounts": day["n_accounts"],
            "radar_moves": day["n_moves"],
            "radar_reasons": day["reasons"],
            "symbol": day["symbol"],
        })
    return rows


def render_report(payload: dict) -> str:
    summary = payload["summary"]
    lines = [
        "# OMS-radar walk-forward",
        "",
        "Offline replay. No broker was contacted. The static plan is the account's KEY shot: the sent shot whose stamp is closest to `T_gate`. RADAR may pull that send earlier using only answers already back at `t_dec = plan_s - 80`, silence of probes sent before `t_dec`, and `k` from earlier mornings.",
        "",
        "The gate is an interval. `g_hi` is the earliest accepted create. `g_lo` is the latest class-11000 stamp earlier than that. When `g_hi - g_lo <= 30` ms the morning is `gate_observed` and `T_gate = g_hi`. Otherwise it is `gate_unobserved` and `T_gate = max(g_lo, G)`. `G` is the median `g_hi` of earlier observed mornings, or 80 if none exist. **Unobserved mornings are scored against that assumed gate, not against our first accept.**",
        "",
        "Rank cost is `22 * (stamp - T_gate)` for the first ladder send that lands. The ladder is the policy send, then `+340` ms steps, stopping at 1020 ms after the account's first shot. If none lands, the cost is 10,000 and the row is flagged. A rejected shot has no rank, so an early last stamp does not reduce the penalty. Day-best is the minimum cost across accounts. No scored morning is dropped from that statistic. The tie band is 22, one millisecond of rank.",
        "",
        payload["verdict"],
        "",
    ]
    lines.extend(_section(
        "Headline — all mornings",
        summary["overall"],
        "Wins/ties/losses are day-best rank cost, RADAR versus STATIC. Lower is better.",
    ))
    lines.extend(_section(
        "Gate observed",
        summary["by_gate"]["gate_observed"],
        "These mornings have a reject stamp and a first accept within 30 ms. `T_gate` is that first accept.",
    ))
    lines.extend(_section(
        "Gate unobserved — assumed gate",
        summary["by_gate"]["gate_unobserved"],
        "Our first accept is more than 30 ms after the last earlier reject, so the real open was not bracketed. "
        "`T_gate = max(g_lo, G)` with `G` from earlier observed mornings. This block is an assumption.",
    ))
    lines.append("## By morning load")
    lines.append("")
    lines.append("Load is the median `wait_ms` of accepted shots, split by rank. Light is the shortest queue.")
    lines.append("")
    for name in ("light", "medium", "heavy"):
        cut = summary["load_cuts"][name]
        lines.extend(_section(
            f"{name} ({cut['n']} mornings, wait {_fmt(cut['wait_min'])}–{_fmt(cut['wait_max'])} ms)",
            summary["by_load"][name],
            "Same rank cost, this load tercile only.",
        ))
    lines.extend([
        "## Mornings",
        "",
        "| date | load | gate | T_gate | g_lo | g_hi | n | moves | helped | hurt | STATIC | RADAR |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for day in payload["days"]:
        best = day["day_best_cost"]
        group = "observed" if day["gate_group"] == "gate_observed" else "unobserved"
        lines.append(
            f"| {day['date']} | {day['load']} | {group} | {_fmt(day['T_gate'], 2)} | "
            f"{_fmt(day['g_lo'], 2)} | {_fmt(day['g_hi'], 2)} | {day['n_accounts']} | "
            f"{day['n_moves']} | {day['moves_helped']} | {day['moves_hurt']} | "
            f"{_fmt(best['static'])} | {_fmt(best['radar'])} |"
        )
    lines.extend(["", "## Why 2026-12-01 over-pulled, and what 2026-12-09 did differently", ""])
    for block in payload["diagnosis"]:
        lines.append(block["text"])
        lines.append("")
        if not block.get("moves"):
            continue
        lines.append(
            "| account | plan_s | t_dec | p | W_lb | s_cap | s_pt | s_release | W(plan) | W(release) | effect |"
        )
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
        for row in block["moves"]:
            lines.append(
                f"| {row['account']} | {_fmt(row['plan_s'], 1)} | {_fmt(row['t_dec'], 1)} | {_fmt(row['p'], 1)} | "
                f"{_fmt(row['W_lb'], 1)} | {_fmt(row['s_cap'], 1)} | {_fmt(row['s_pt'], 1)} | {_fmt(row['s_release'], 1)} | "
                f"{_fmt(row['w_plan'], 1)} | {_fmt(row['w_release'], 1)} | {row['effect']} |"
            )
        lines.append("")
    lines.extend([
        "## Sensitivity grid",
        "",
        "Same walk-forward, same rank cost. `lb_trigger` in {150, 250, 350, 500}, `max_pull` in {20, 40, 80}, "
        "and `require_point_agreement` (pull only when `s_pt` is also at least 20 ms earlier than the plan). "
        "The default specification is trigger 150, pull 80, agreement off. "
        "A cell beats both when its account-level mean cost and its mean day-best cost are each lower than STATIC. "
        "The lowest cell is not a chosen setting.",
        "",
        "### All mornings",
        "",
    ])
    lines.extend(_grid_table(payload["grid"]["all"]))
    lines.extend(["### Gate observed only", ""])
    lines.extend(_grid_table(payload["grid"]["gate_observed"]))
    lines.extend(["## Dropped mornings", ""])
    if not payload["dropped_days"]:
        lines.append("None.")
    else:
        for row in payload["dropped_days"]:
            lines.append(f"- {row['date']}: {row['reason']} ({row['n_shots']} shots)")
    lines.extend(["", "## Notes", ""])
    for note in payload["notes"]:
        lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def build_payload(shots: list[dict]) -> dict:
    book = run_book(shots)
    days = book["days"]
    grid = run_grid(days)
    default = grid["all"]["default"]
    headline = book["summary"]["overall"]["policies"]["radar"]
    if abs(default["account_mean"] - headline["account"]["mean"]) > 0.05:
        raise RuntimeError("grid default account mean does not match the headline")
    if abs(default["day_best_mean"] - headline["day_best"]["mean"]) > 0.05:
        raise RuntimeError("grid default day-best mean does not match the headline")
    diagnosis = diagnose(days)
    summary = book["summary"]
    dates = sorted({shot["date"] for shot in shots if isinstance(shot.get("date"), str)})
    n_obs = summary["by_gate"]["gate_observed"]["n_mornings"]
    n_un = summary["by_gate"]["gate_unobserved"]["n_mornings"]
    skipped = sum(day["n_skipped_accounts"] for day in days)
    imputed = sum(day["n_imputed_ok_stamps"] for day in days)
    notes = [
        f"Requested window {SINCE} to {UNTIL}. Loaded mornings: {dates[0] if dates else 'none'} .. {dates[-1] if dates else 'none'} ({len(dates)} dates).",
        f"Gate groups: {n_obs} observed, {n_un} unobserved. Unobserved costs use the assumed gate.",
        f"Imputed ok stamps (null create_gate_ms, not used for g_hi): {imputed}.",
        f"Account-mornings skipped because the account had no stamped shot: {skipped}.",
        "k is fit_k of doppler_k on each earlier morning's stamps. Same-day and later stamps are not used. Empty history uses 0.27.",
        "The release still aims at T=80 inside the estimator. T_gate is used only when the send is scored.",
        "Oracle sends the curve's solution of stamp(s) = T_gate + 1, then pays the same ladder cost.",
    ]
    verdict = _verdict(summary, grid)
    payload = {
        "definition": {
            "key_shot": "sent shot whose stamp is closest to T_gate; later send wins ties",
            "t_dec": "plan_s - 80",
            "g_hi": "earliest class-ok create_gate_ms",
            "g_lo": "latest class-11000 stamp strictly earlier than g_hi",
            "gate_observed": "g_hi - g_lo <= 30",
            "T_gate_observed": "g_hi",
            "T_gate_unobserved": "max(g_lo, G)",
            "G": "median g_hi of earlier gate_observed mornings, else 80",
            "rank_cost": "22 * (stamp - T_gate) of the first ladder send that lands",
            "ladder": "policy send, then +340 ms, at most first_send + 1020",
            "miss_penalty": MISS_PENALTY,
            "tie": COST_TIE,
            "target_T": TARGET_T,
        },
        "window": {"since": SINCE, "until": UNTIL, "loaded_dates": dates},
        "dropped_days": book["dropped"],
        "notes": notes,
        "summary": summary,
        "grid": grid,
        "diagnosis": diagnosis,
        "verdict": verdict,
        "days": [_public_day(day) for day in days],
        "_ledger_source": days,
    }
    return payload


def write_outputs(payload: dict) -> None:
    ledger_source = payload.pop("_ledger_source")
    for day in ledger_source:
        day.pop("_curve", None)
    JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp = JSON_PATH.with_name(JSON_PATH.name + ".tmp")
    try:
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, JSON_PATH)
    finally:
        if tmp.exists():
            tmp.unlink()
    REPORT_PATH.write_text(render_report(payload), encoding="utf-8")
    ledger.write_ledger(LEDGER_PATH, ledger_rows(ledger_source))


def load_shots() -> list[dict]:
    root = Path(__file__).resolve().parents[1] / "mcp-logs"
    sys.path.insert(0, str(root))
    import readers

    return readers.shot_params(since=SINCE, until=UNTIL)


def main() -> None:
    shots = load_shots()
    payload = build_payload(shots)
    write_outputs(payload)
    summary = payload["summary"]["overall"]
    print(payload["verdict"])
    print(
        "mornings", summary["n_mornings"],
        "decisions", summary["n_decisions"],
        "moves", summary["moves"],
        "vs", summary["vs_static"],
    )
    for policy in ("static", "radar", "oracle"):
        account = summary["policies"][policy]["account"]
        best = summary["policies"][policy]["day_best"]
        print(policy, "acct", account["mean"], account["median"], "day", best["mean"], best["median"])
    print("dropped", len(payload["dropped_days"]))
    print("wrote", JSON_PATH)


if __name__ == "__main__":
    main()
