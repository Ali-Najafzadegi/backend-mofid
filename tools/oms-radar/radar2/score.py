#!/usr/bin/env python3
"""Morning-after scorer for a paper plan.

One finished morning supplies a send->stamp->rank curve. A plan is a list
of rungs (four send times each). The rung is accepted on the first shot
whose stamp is at or after the gate, and that stamp is turned into a queue
rank. Lower rank is better.

Stamp
    class ok uses create_gate_ms.
    class 11000 uses sent_gate_ms + rt_ms - 9.
    Other classes are not on the curve.

The send->stamp map is piecewise linear through those points, sorted by
send, with slope 1 outside the observed sends (constant wait). The
stamp->rank map pairs sorted accepted stamps with sorted positive ranks,
so the map does not decrease, and extrapolates with the local rank slope
from the earliest accepted stamps that are at least 10 ms apart.

The gate is known only as a bracket: just after the stamp of the latest
rejected key (shot 0), through the earliest accepted stamp. Scores are
reported at the low, middle, and high end. The low end is open
(stamp > low) because that reject stamp was in fact rejected.

The noise band redraws every hypothetical stamp from a Gaussian of
standard deviation 19 ms (seed 19, 200 draws) and reports the 10th and
90th percentile of the mid-gate day-best. The gate stays put; the bracket
is the gate uncertainty.

A plan file whose modification time is not earlier than 08:40 Asia/Tehran
on the session date is marked blind: false. Scoring still runs.
``--assert-blind`` overrides that label and records a note.

No network, no broker, no credentials. Standard library only.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import random
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")

STAMP_LAG_MS = 9.0
SCATTER_MS = 19.0
SHOT_STEP_MS = 340.0
N_SHOTS = 4
NOISE_DRAWS = 200
NOISE_SEED = 19
MISS_RANK = 30000.0
DAY_BEST_TOL = 0.01
MEAN_TOL = 0.03
MIN_SLOPE_SPAN_MS = 10.0
DEFAULT_RANK_PER_MS = 20.0
BLIND_HOUR = 8
BLIND_MINUTE = 40

_HERE = Path(__file__).resolve().parent
_RADAR = _HERE.parent
PAPER_DIR = _RADAR / "out" / "radar2" / "paper"
_SAFE_FIELDS = (
    "date",
    "slot",
    "shot",
    "class",
    "sent_gate_ms",
    "create_gate_ms",
    "rt_ms",
    "rank",
)


def _num(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _round_ms(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 4)


def _round_rank(value: Optional[float]):
    if value is None:
        return None
    number = round(float(value), 2)
    if abs(number - round(number)) <= 1e-9:
        return int(round(number))
    return number


def fmt_ms(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{float(value):.3f}"


def fmt_rank(value: Optional[float]) -> str:
    if value is None:
        return "-"
    number = round(float(value), 2)
    if abs(number - round(number)) <= 1e-9:
        return str(int(round(number)))
    return f"{number:.2f}"


def interp(
    xs: Sequence[float],
    ys: Sequence[float],
    x: float,
    left_slope: float,
    right_slope: float,
) -> float:
    """Piecewise-linear interpolation. Slope is constant outside the knots."""
    if len(xs) != len(ys) or not xs:
        raise ValueError("interp needs at least one knot")
    x = float(x)
    if x <= xs[0]:
        return ys[0] + float(left_slope) * (x - xs[0])
    if x >= xs[-1]:
        return ys[-1] + float(right_slope) * (x - xs[-1])
    i = bisect.bisect_left(xs, x)
    x0, x1 = xs[i - 1], xs[i]
    y0, y1 = ys[i - 1], ys[i]
    span = x1 - x0
    if span <= 1e-12:
        return y0
    return y0 + (y1 - y0) * (x - x0) / span


def local_rank_slope(stamps: Sequence[float], ranks: Sequence[float]) -> float:
    """Rank points per millisecond from the earliest accepted stamps.

    Uses the first pair that spans at least 10 ms and rises. Falls back to
    20, inside the observed 19–22 band, when the morning cannot show a slope.
    """
    if len(stamps) < 2:
        return DEFAULT_RANK_PER_MS
    origin_s, origin_r = float(stamps[0]), float(ranks[0])
    for stamp, rank in zip(stamps[1:], ranks[1:]):
        span = float(stamp) - origin_s
        rise = float(rank) - origin_r
        if span >= MIN_SLOPE_SPAN_MS and rise > 0.0:
            return rise / span
    span = float(stamps[-1]) - origin_s
    rise = float(ranks[-1]) - origin_r
    if span > 1e-9 and rise > 0.0:
        return rise / span
    return DEFAULT_RANK_PER_MS


def _merge_sends(points: Sequence[tuple[float, float]]) -> tuple[list[float], list[float]]:
    ordered = sorted((float(x), float(y)) for x, y in points)
    xs: list[float] = []
    ys: list[float] = []
    counts: list[int] = []
    for send, stamp in ordered:
        if xs and abs(send - xs[-1]) <= 1e-9:
            counts[-1] += 1
            ys[-1] += (stamp - ys[-1]) / counts[-1]
        else:
            xs.append(send)
            ys.append(stamp)
            counts.append(1)
    return xs, ys


def stamp_of(shot: dict) -> Optional[float]:
    """Broker stamp. None when this shot does not carry one."""
    sent = _num(shot.get("sent_gate_ms"))
    create = _num(shot.get("create_gate_ms"))
    rt = _num(shot.get("rt_ms"))
    kind = shot.get("class")
    if kind == "ok" and create is not None:
        return create
    if kind == "11000" and sent is not None and rt is not None:
        return sent + rt - STAMP_LAG_MS
    return None


class Morning:
    """Send->stamp and stamp->rank curves for one session."""

    def __init__(
        self,
        send_xs: Sequence[float],
        send_ys: Sequence[float],
        rank_xs: Sequence[float],
        rank_ys: Sequence[float],
    ):
        if len(send_xs) < 1:
            raise ValueError("morning has no stamped shots")
        if len(rank_xs) < 1:
            raise ValueError("morning has no accepted ranks")
        self.send_xs = list(send_xs)
        self.send_ys = list(send_ys)
        self.rank_xs = list(rank_xs)
        self.rank_ys = list(rank_ys)
        self.rank_slope = local_rank_slope(self.rank_xs, self.rank_ys)

    def stamp(self, send: float) -> float:
        return interp(self.send_xs, self.send_ys, send, 1.0, 1.0)

    def rank(self, stamp: float) -> float:
        return interp(self.rank_xs, self.rank_ys, stamp, self.rank_slope, self.rank_slope)


def build_morning(shots: Iterable[dict]) -> Morning:
    send_points: list[tuple[float, float]] = []
    accepts: list[tuple[float, float]] = []
    for shot in shots:
        send = _num(shot.get("sent_gate_ms"))
        stamp = stamp_of(shot)
        if send is None or stamp is None:
            continue
        if shot.get("class") not in ("ok", "11000"):
            continue
        send_points.append((send, stamp))
        rank = _num(shot.get("rank"))
        if shot.get("class") == "ok" and rank is not None and rank > 0.0:
            accepts.append((stamp, rank))
    if not send_points:
        raise ValueError("morning has no stamped shots")
    if not accepts:
        raise ValueError("morning has no accepted ranks")
    send_xs, send_ys = _merge_sends(send_points)
    rank_xs = sorted(stamp for stamp, _rank in accepts)
    rank_ys = sorted(rank for _stamp, rank in accepts)
    return Morning(send_xs, send_ys, rank_xs, rank_ys)


def _is_key(shot: dict) -> bool:
    return shot.get("shot") == 0 and _num(shot.get("sent_gate_ms")) is not None


def keys_by_slot(shots: Iterable[dict]) -> dict[str, dict]:
    """One shot-0 row per slot. The earliest send wins a duplicate slot."""
    chosen: dict[str, dict] = {}
    for shot in shots:
        if not _is_key(shot):
            continue
        slot = str(shot.get("slot") or "?")
        send = float(shot["sent_gate_ms"])
        prev = chosen.get(slot)
        if prev is None or send < float(prev["sent_gate_ms"]):
            chosen[slot] = shot
    return chosen


def fired_rungs(shots: Iterable[dict]) -> list[list[float]]:
    sends = sorted(float(shot["sent_gate_ms"]) for shot in keys_by_slot(shots).values())
    return [[send + i * SHOT_STEP_MS for i in range(N_SHOTS)] for send in sends]


def real_accounts(shots: Iterable[dict]) -> dict[str, float]:
    """Each slot's best positive rank. Slots with no sit are omitted."""
    best: dict[str, float] = {}
    for shot in shots:
        if shot.get("class") != "ok":
            continue
        rank = _num(shot.get("rank"))
        if rank is None or rank <= 0.0:
            continue
        slot = str(shot.get("slot") or "?")
        if slot not in best or rank < best[slot]:
            best[slot] = rank
    return best


def send_bracket(shots: Iterable[dict]) -> tuple[float, float]:
    """[latest rejected key send, earliest accepted key send]."""
    rejected: list[float] = []
    accepted: list[float] = []
    for shot in keys_by_slot(shots).values():
        send = float(shot["sent_gate_ms"])
        if shot.get("class") == "11000" and stamp_of(shot) is not None:
            rejected.append(send)
        elif shot.get("class") == "ok":
            accepted.append(send)
    if not rejected or not accepted:
        raise ValueError("morning has no rejected-key / accepted-key bracket")
    return max(rejected), min(accepted)


def gate_bracket(shots: Iterable[dict]) -> tuple[float, float]:
    """(stamp of the latest rejected key, earliest accepted stamp).

    The latest rejected key is the shot-0 reject with the greatest send.
    The high end is the smallest accepted create on the morning, any shot.
    """
    reject_stamp: Optional[float] = None
    reject_send: Optional[float] = None
    accept_stamps: list[float] = []
    for shot in shots:
        if shot.get("class") == "ok":
            create = _num(shot.get("create_gate_ms"))
            if create is not None:
                accept_stamps.append(create)
        if shot.get("shot") != 0 or shot.get("class") != "11000":
            continue
        send = _num(shot.get("sent_gate_ms"))
        stamp = stamp_of(shot)
        if send is None or stamp is None:
            continue
        if reject_send is None or send > reject_send:
            reject_send = send
            reject_stamp = stamp
    if reject_stamp is None or not accept_stamps:
        raise ValueError("morning has no gate bracket")
    return float(reject_stamp), min(accept_stamps)


def score_rungs(
    morning: Morning,
    rungs: Sequence[Sequence[float]],
    gate: float,
    closed: bool,
) -> dict:
    """First shot at or after the gate. ``closed`` false means stamp > gate."""
    if not rungs:
        raise ValueError("no rungs to score")
    ranks: list[float] = []
    shots_used: list[Optional[int]] = []
    first = 0
    for rung in rungs:
        chosen: Optional[tuple[int, float]] = None
        for index, send in enumerate(list(rung)[:N_SHOTS]):
            stamp = morning.stamp(float(send))
            landed = stamp >= gate if closed else stamp > gate
            if landed:
                chosen = (index, morning.rank(stamp))
                break
        if chosen is None:
            ranks.append(MISS_RANK)
            shots_used.append(None)
        else:
            ranks.append(chosen[1])
            shots_used.append(chosen[0])
            if chosen[0] == 0:
                first += 1
    return {
        "day_best": min(ranks),
        "mean": statistics.fmean(ranks),
        "first_shot": first,
        "n": len(ranks),
        "shot_index": shots_used,
        "ranks": ranks,
    }


def _pack_variant(result: dict) -> dict:
    return {
        "day_best": _round_rank(result["day_best"]),
        "mean": _round_rank(result["mean"]),
        "first_shot": int(result["first_shot"]),
        "n": int(result["n"]),
    }


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear percentile. ``pct`` is in 0..100. One point returns itself."""
    if not values:
        raise ValueError("percentile of an empty sample")
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (float(pct) / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    weight = pos - lo
    return ordered[lo] * (1.0 - weight) + ordered[hi] * weight


def noise_band(
    morning: Morning,
    rungs: Sequence[Sequence[float]],
    gate: float,
    draws: int = NOISE_DRAWS,
    scatter: float = SCATTER_MS,
    seed: int = NOISE_SEED,
) -> dict:
    """Mid-gate scores with each hypothetical stamp shifted by N(0, scatter)."""
    if draws < 1:
        raise ValueError("draws must be positive")
    rng = random.Random(int(seed))
    rung_list = [list(map(float, rung[:N_SHOTS])) for rung in rungs]
    bests: list[float] = []
    means: list[float] = []
    for _draw in range(int(draws)):
        ranks: list[float] = []
        for rung in rung_list:
            noises = [rng.gauss(0.0, float(scatter)) for _ in rung]
            chosen: Optional[float] = None
            for send, noise in zip(rung, noises):
                stamp = morning.stamp(send) + noise
                if stamp >= gate:
                    chosen = morning.rank(stamp)
                    break
            ranks.append(MISS_RANK if chosen is None else chosen)
        bests.append(min(ranks))
        means.append(statistics.fmean(ranks))
    return {
        "draws": int(draws),
        "scatter_ms": float(scatter),
        "seed": int(seed),
        "day_best_p10": percentile(bests, 10),
        "day_best_p50": percentile(bests, 50),
        "day_best_p90": percentile(bests, 90),
        "mean_p10": percentile(means, 10),
        "mean_p50": percentile(means, 50),
        "mean_p90": percentile(means, 90),
    }


def _pack_noise(band: dict) -> dict:
    packed = {
        "draws": band["draws"],
        "scatter_ms": band["scatter_ms"],
        "seed": band["seed"],
    }
    for key in (
        "day_best_p10",
        "day_best_p50",
        "day_best_p90",
        "mean_p10",
        "mean_p50",
        "mean_p90",
    ):
        packed[key] = _round_rank(band[key])
    return packed


def _describe_rung(morning: Morning, rung: Sequence[float], gate: float) -> dict:
    scored = score_rungs(morning, [rung], gate, closed=True)
    index = scored["shot_index"][0]
    accepted = None if index is None else morning.stamp(float(rung[index]))
    return {
        "key_ms": _round_ms(float(rung[0])),
        "stamp": _round_ms(morning.stamp(float(rung[0]))),
        "accepted_shot": index,
        "accepted_stamp": _round_ms(accepted),
        "rank": _round_rank(scored["day_best"]),
    }


def place_rungs(
    morning: Morning,
    rungs: Sequence[Sequence[float]],
    send_lo: float,
    send_hi: float,
    gate: float,
) -> dict:
    """Nearest plan keys before and after the real send bracket, plus any inside it."""
    left, right = (send_lo, send_hi) if send_lo <= send_hi else (send_hi, send_lo)
    before = [rung for rung in rungs if float(rung[0]) < left]
    after = [rung for rung in rungs if float(rung[0]) > right]
    inside = [rung for rung in rungs if left <= float(rung[0]) <= right]
    nearest_before = max(before, key=lambda rung: float(rung[0])) if before else None
    nearest_after = min(after, key=lambda rung: float(rung[0])) if after else None
    return {
        "nearest_before": None if nearest_before is None else _describe_rung(morning, nearest_before, gate),
        "nearest_after": None if nearest_after is None else _describe_rung(morning, nearest_after, gate),
        "inside": [_describe_rung(morning, rung, gate) for rung in inside],
    }


def score_bundle(
    morning: Morning,
    rungs: Sequence[Sequence[float]],
    gate_lo: float,
    gate_hi: float,
    send_lo: float,
    send_hi: float,
    draws: int = NOISE_DRAWS,
    scatter: float = SCATTER_MS,
    seed: int = NOISE_SEED,
) -> dict:
    mid = 0.5 * (float(gate_lo) + float(gate_hi))
    low = score_rungs(morning, rungs, gate_lo, closed=False)
    middle = score_rungs(morning, rungs, mid, closed=True)
    high = score_rungs(morning, rungs, gate_hi, closed=True)
    band = noise_band(morning, rungs, mid, draws=draws, scatter=scatter, seed=seed)
    placed = place_rungs(morning, rungs, send_lo, send_hi, mid)
    return {
        "low": _pack_variant(low),
        "mid": _pack_variant(middle),
        "high": _pack_variant(high),
        "noise": _pack_noise(band),
        "nearest_before": placed["nearest_before"],
        "nearest_after": placed["nearest_after"],
        "inside": placed["inside"],
    }


def rel_err(model: float, real: float) -> float:
    if real == 0:
        return abs(float(model) - float(real))
    return abs(float(model) - float(real)) / abs(float(real))


def model_matches(model_best: float, model_mean: float, real_best: float, real_mean: float) -> bool:
    """Day-best within 1 percent and mean account rank within 3 percent."""
    return rel_err(model_best, real_best) <= DAY_BEST_TOL and rel_err(model_mean, real_mean) <= MEAN_TOL


def analyze_shots(shots: Sequence[dict]) -> dict:
    """Real outcome, gate, and the model applied to the fired keys."""
    morning = build_morning(shots)
    accounts = real_accounts(shots)
    if not accounts:
        raise ValueError("morning has no account ranks")
    real_best = min(accounts.values())
    real_mean = statistics.fmean(accounts.values())
    send_lo, send_hi = send_bracket(shots)
    gate_lo, gate_hi = gate_bracket(shots)
    rungs = fired_rungs(shots)
    gate_mid = 0.5 * (gate_lo + gate_hi)
    raw_mid = score_rungs(morning, rungs, gate_mid, closed=True)
    bundle = score_bundle(morning, rungs, gate_lo, gate_hi, send_lo, send_hi)
    model_best = float(raw_mid["day_best"])
    model_mean = float(raw_mid["mean"])
    best_err = rel_err(model_best, real_best)
    mean_err = rel_err(model_mean, real_mean)
    ok = best_err <= DAY_BEST_TOL and mean_err <= MEAN_TOL
    return {
        "morning": morning,
        "n_accounts": len(accounts),
        "real_day_best": real_best,
        "real_mean": real_mean,
        "send_lo": send_lo,
        "send_hi": send_hi,
        "gate_lo": gate_lo,
        "gate_hi": gate_hi,
        "gate_mid": 0.5 * (gate_lo + gate_hi),
        "fired": bundle,
        "model_ok": ok,
        "day_best_rel": best_err,
        "mean_rel": mean_err,
        "rank_slope": morning.rank_slope,
        "alarm": None if ok else _alarm_text(best_err, mean_err),
    }


def _alarm_text(best_err: float, mean_err: float) -> str:
    parts: list[str] = []
    if best_err > DAY_BEST_TOL:
        parts.append(f"day-best {100.0 * best_err:.2f}% exceeds 1%")
    if mean_err > MEAN_TOL:
        parts.append(f"mean {100.0 * mean_err:.2f}% exceeds 3%")
    if not parts:
        parts.append("tolerance missed")
    return "MODEL SELF-CHECK FAILED: " + "; ".join(parts) + ". model_ok: false"


def _is_int_token(token: str) -> bool:
    if not token or token[0] == "-":
        return False
    return token.isdigit()


def _is_float_token(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True


def _all_floats(line: str) -> Optional[list[float]]:
    tokens = line.replace(",", " ").split()
    if not tokens:
        return None
    numbers: list[float] = []
    for token in tokens:
        try:
            numbers.append(float(token))
        except ValueError:
            return None
    return numbers


def _structured_rung(line: str) -> Optional[list[float]]:
    parts = line.split(None, 3)
    if len(parts) != 4:
        return None
    if not _is_int_token(parts[0]) or not _is_float_token(parts[2]) or "," not in parts[3]:
        return None
    try:
        sends = [float(piece) for piece in parts[3].split(",") if piece.strip()]
    except ValueError:
        return None
    if not sends:
        return None
    return sends


def parse_plan(text: str) -> list[list[float]]:
    """Rungs as lists of send times.

    Structured files have ``n role key_ms s0,s1,s2,s3`` after ``key: value``
    headers. A bare list of numbers, one per line or comma-separated, is a
    list of keys; the other three shots sit at +340, +680 and +1020.
    """
    rungs: list[list[float]] = []
    bare: list[float] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        structured = _structured_rung(line)
        if structured is not None:
            rungs.append(structured)
            continue
        if ":" in line:
            continue
        numbers = _all_floats(line)
        if numbers is not None:
            bare.extend(numbers)
    if rungs:
        return rungs
    if not bare:
        raise ValueError("plan has no rungs")
    return [[key + i * SHOT_STEP_MS for i in range(N_SHOTS)] for key in bare]


def blind_deadline(date: str) -> datetime:
    year, month, day = (int(part) for part in date.split("-"))
    return datetime(year, month, day, BLIND_HOUR, BLIND_MINUTE, 0, tzinfo=TEHRAN)


def classify_blind(mtime: datetime, date: str, assert_blind: bool) -> tuple[bool, str]:
    """Blind when the file is strictly earlier than 08:40 Asia/Tehran.

    ``assert_blind`` forces the label true and says so in the note. A file
    that is already early does not need the override.
    """
    if mtime.tzinfo is None:
        mtime = mtime.replace(tzinfo=TEHRAN)
    early = mtime < blind_deadline(date)
    if early:
        return True, "plan mtime is earlier than 08:40 Asia/Tehran"
    if assert_blind:
        return True, "operator asserted blind; plan mtime is not earlier than 08:40 Asia/Tehran"
    return False, "plan mtime is not earlier than 08:40 Asia/Tehran"


def blind_status(path: Path, date: str, assert_blind: bool) -> dict:
    mtime = datetime.fromtimestamp(path.stat().st_mtime, TEHRAN)
    blind, note = classify_blind(mtime, date, assert_blind)
    return {
        "blind": blind,
        "blind_note": note,
        "plan_mtime": mtime.isoformat(),
        "blind_deadline": blind_deadline(date).isoformat(),
        "assert_blind": bool(assert_blind),
    }


def sign_test_p(n_win: int, n_loss: int) -> Optional[float]:
    """Two-sided sign test. None until there are at least 5 non-tie days."""
    n = int(n_win) + int(n_loss)
    if n < 5:
        return None
    k = min(int(n_win), int(n_loss))
    ways = 0
    choose = 1
    for i in range(k + 1):
        if i:
            choose = choose * (n - i + 1) // i
        ways += choose
    return min(1.0, (2 * ways) / float(1 << n))


def _outcome(plan_best, real_best: float) -> str:
    if plan_best < real_best:
        return "beat"
    if plan_best > real_best:
        return "loss"
    return "tie"


def merge_rows(old: Sequence[dict], new: Sequence[dict]) -> list[dict]:
    """Last record wins for a (date, plan) pair. First-seen order is kept."""
    order: list[tuple[str, str]] = []
    chosen: dict[tuple[str, str], dict] = {}
    for row in list(old) + list(new):
        key = (str(row["date"]), str(row["plan"]))
        if key not in chosen:
            order.append(key)
        chosen[key] = row
    return [chosen[key] for key in order]


def _blind_word(row: dict) -> str:
    note = str(row.get("blind_note") or "")
    if row.get("assert_blind") or "asserted" in note:
        return "asserted"
    if row.get("blind"):
        return "yes"
    return "no"


def _fmt_cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, str):
        return value.replace("|", "/")
    return fmt_rank(value)


def render_scoreboard(rows: Sequence[dict]) -> str:
    """Markdown table by date, then a tally with a sign test from 5 days."""
    lines = [
        "# Paper scoreboard",
        "",
        "Lower rank is better. The headline is the mid-gate day-best. The gate",
        "bracket runs from just after the last rejected key's stamp to the",
        "earliest accepted stamp. Low is open (`stamp > low`); mid and high use",
        "`stamp >= gate`. Difference is the plan's mid-gate day-best minus the",
        "fired keys' real day-best, so a negative difference would have placed",
        "better. The noise band is the 10th–90th percentile of that day-best",
        "when every hypothetical stamp is shifted by 19 ms Gaussian noise",
        "(seed 19, 200 draws). The tally counts days the plan beat the fired",
        "keys on day-best. Ties are dropped. The two-sided sign-test p-value",
        "appears once a plan has at least 5 non-tie days.",
        "",
    ]
    by_date: dict[str, list[dict]] = {}
    for row in rows:
        by_date.setdefault(str(row["date"]), []).append(row)
    for date in sorted(by_date):
        group = sorted(by_date[date], key=lambda row: str(row.get("label") or row["plan"]))
        head = group[0]
        fired = head.get("fired_model") or {}
        mid = fired.get("mid") or {}
        noise = fired.get("noise") or {}
        lines.append(f"## {date}")
        lines.append("")
        lines.append(
            f"- send bracket: [{fmt_ms((head.get('send_bracket') or [None, None])[0])}, "
            f"{fmt_ms((head.get('send_bracket') or [None, None])[1])}]"
        )
        lines.append(
            f"- gate: low {fmt_ms(head.get('gate_low'))}, "
            f"mid {fmt_ms(head.get('gate_mid'))}, high {fmt_ms(head.get('gate_high'))}"
        )
        lines.append(
            f"- fired real: day-best {fmt_rank(head.get('real_day_best'))}, "
            f"mean {fmt_rank(head.get('real_mean'))} "
            f"({head.get('n_accounts', '?')} accounts)"
        )
        check = head.get("self_check") or {}
        lines.append(
            f"- fired model (mid): day-best {fmt_rank(mid.get('day_best'))}, "
            f"mean {fmt_rank(mid.get('mean'))}, "
            f"first-shot {mid.get('first_shot', '-')}/{mid.get('n', '-')}, "
            f"model_ok {str(bool(head.get('model_ok'))).lower()} "
            f"(day-best {100.0 * float(check.get('day_best_rel') or 0):.2f}%, "
            f"mean {100.0 * float(check.get('mean_rel') or 0):.2f}%)"
        )
        lines.append(
            f"- fired model noise p10–p90: "
            f"{fmt_rank(noise.get('day_best_p10'))}–{fmt_rank(noise.get('day_best_p90'))}"
        )
        lines.append("")
        lines.append(
            "| plan | blind | best low | best mid | best high | mean mid | diff | "
            "noise p10 | noise p90 | first shot | before | after |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for row in group:
            plan = row.get("plan_model") or {}
            plow, pmid, phigh = plan.get("low") or {}, plan.get("mid") or {}, plan.get("high") or {}
            pnoise = plan.get("noise") or {}
            before = (plan.get("nearest_before") or {}).get("key_ms")
            after = (plan.get("nearest_after") or {}).get("key_ms")
            before_txt = "-" if before is None else fmt_ms(before)
            after_txt = "-" if after is None else fmt_ms(after)
            lines.append(
                "| {label} | {blind} | {lo} | {mid} | {hi} | {mean} | {diff} | {nlo} | {nhi} | {first} | {before} | {after} |".format(
                    label=_fmt_cell(str(row.get("label") or Path(str(row["plan"])).stem)),
                    blind=_blind_word(row),
                    lo=_fmt_cell(plow.get("day_best")),
                    mid=_fmt_cell(pmid.get("day_best")),
                    hi=_fmt_cell(phigh.get("day_best")),
                    mean=_fmt_cell(pmid.get("mean")),
                    diff=_fmt_cell(row.get("diff_day_best")),
                    nlo=_fmt_cell(pnoise.get("day_best_p10")),
                    nhi=_fmt_cell(pnoise.get("day_best_p90")),
                    first=f"{pmid.get('first_shot', '-')}/{pmid.get('n', '-')}",
                    before=before_txt,
                    after=after_txt,
                )
            )
        lines.append("")
        for row in group:
            note = str(row.get("blind_note") or "").strip()
            if note:
                lines.append(f"- {row.get('label')}: {note}")
        lines.append("")

    by_label_date: dict[str, dict[str, str]] = {}
    for row in rows:
        label = str(row.get("label") or Path(str(row["plan"])).stem)
        plan_best = (row.get("plan_model") or {}).get("mid", {}).get("day_best")
        real_best = row.get("real_day_best")
        if plan_best is None or real_best is None:
            continue
        by_label_date.setdefault(label, {})[str(row["date"])] = _outcome(plan_best, real_best)

    lines.append("## Tally")
    lines.append("")
    lines.append("| plan | days | beat | tie | loss | sign-test p |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    if not by_label_date:
        lines.append("| - | 0 | 0 | 0 | 0 | — |")
    for label in sorted(by_label_date):
        outcomes = list(by_label_date[label].values())
        beat = outcomes.count("beat")
        tie = outcomes.count("tie")
        loss = outcomes.count("loss")
        p_value = sign_test_p(beat, loss)
        shown = "—" if p_value is None else f"{p_value:.4f}"
        lines.append(f"| {label.replace('|', '/')} | {len(outcomes)} | {beat} | {tie} | {loss} | {shown} |")
    lines.append("")
    return "\n".join(lines)


def read_scoreboard(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def write_scoreboard(paper_dir: Path, new_rows: Sequence[dict]) -> list[dict]:
    paper_dir.mkdir(parents=True, exist_ok=True)
    jsonl = paper_dir / "scoreboard.jsonl"
    merged = merge_rows(read_scoreboard(jsonl), new_rows)
    body = "".join(json.dumps(row, sort_keys=True, ensure_ascii=True) + "\n" for row in merged)
    jsonl.write_text(body, encoding="utf-8")
    (paper_dir / "SCOREBOARD.md").write_text(render_scoreboard(merged), encoding="utf-8")
    return merged


def build_record(
    date: str,
    plan_path: Path,
    label: str,
    status: dict,
    analysis: dict,
    plan_bundle: dict,
) -> dict:
    real_best = _round_rank(analysis["real_day_best"])
    plan_best = plan_bundle["mid"]["day_best"]
    real_mean = _round_rank(analysis["real_mean"])
    plan_mean = plan_bundle["mid"]["mean"]
    return {
        "assert_blind": status["assert_blind"],
        "blind": status["blind"],
        "blind_deadline": status["blind_deadline"],
        "blind_note": status["blind_note"],
        "date": date,
        "diff_day_best": _round_rank(float(plan_best) - float(real_best)),
        "diff_mean": _round_rank(float(plan_mean) - float(real_mean)),
        "fired_model": {
            "high": analysis["fired"]["high"],
            "inside": analysis["fired"]["inside"],
            "low": analysis["fired"]["low"],
            "mid": analysis["fired"]["mid"],
            "nearest_after": analysis["fired"]["nearest_after"],
            "nearest_before": analysis["fired"]["nearest_before"],
            "noise": analysis["fired"]["noise"],
        },
        "gate_high": _round_ms(analysis["gate_hi"]),
        "gate_low": _round_ms(analysis["gate_lo"]),
        "gate_mid": _round_ms(analysis["gate_mid"]),
        "label": label,
        "model_ok": bool(analysis["model_ok"]),
        "n_accounts": analysis["n_accounts"],
        "plan": str(plan_path.resolve()),
        "plan_model": plan_bundle,
        "plan_mtime": status["plan_mtime"],
        "rank_slope": round(float(analysis["rank_slope"]), 4),
        "real_day_best": real_best,
        "real_mean": real_mean,
        "self_check": {
            "day_best_rel": round(float(analysis["day_best_rel"]), 6),
            "day_best_tol": DAY_BEST_TOL,
            "mean_rel": round(float(analysis["mean_rel"]), 6),
            "mean_tol": MEAN_TOL,
        },
        "send_bracket": [_round_ms(analysis["send_lo"]), _round_ms(analysis["send_hi"])],
    }


def _project(row: dict) -> dict:
    return {field: row.get(field) for field in _SAFE_FIELDS}


def load_shots(date: str) -> list[dict]:
    mcp = _RADAR.parent / "mcp-logs"
    if str(mcp) not in sys.path:
        sys.path.insert(0, str(mcp))
    import readers

    rows = readers.shot_params(since=date, until=date)
    return [_project(row) for row in rows]


def _check_date(text: str) -> str:
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise SystemExit(f"bad date: {text}") from exc
    return text


def _warn(message: str) -> None:
    sys.stdout.flush()
    print(f"WARNING: {message}", file=sys.stderr)


def _self_check_text(analysis: dict) -> str:
    return (
        "self-check mid gate: model best {best} ({best_pct:.2f}%)  "
        "model mean {mean} ({mean_pct:.2f}%)  model_ok {ok}".format(
            best=fmt_rank(analysis["fired"]["mid"]["day_best"]),
            best_pct=100.0 * analysis["day_best_rel"],
            mean=fmt_rank(analysis["fired"]["mid"]["mean"]),
            mean_pct=100.0 * analysis["mean_rel"],
            ok=str(analysis["model_ok"]).lower(),
        )
    )


def _print_bracket(analysis: dict) -> None:
    print(
        "send bracket [latest rejected key, earliest accepted key]: "
        f"[{fmt_ms(analysis['send_lo'])}, {fmt_ms(analysis['send_hi'])}]"
    )
    print(
        "gate bracket (last rejected key stamp, earliest accepted stamp]: "
        f"({fmt_ms(analysis['gate_lo'])}, {fmt_ms(analysis['gate_hi'])}]  "
        f"mid {fmt_ms(analysis['gate_mid'])}"
    )
    print(f"rank slope {analysis['rank_slope']:.3f} per ms")


def _print_bundle(name: str, bundle: dict) -> None:
    low, mid, high = bundle["low"], bundle["mid"], bundle["high"]
    noise = bundle["noise"]
    print(
        f"{name}: best low/mid/high {fmt_rank(low['day_best'])}/"
        f"{fmt_rank(mid['day_best'])}/{fmt_rank(high['day_best'])}  "
        f"mean {fmt_rank(low['mean'])}/{fmt_rank(mid['mean'])}/{fmt_rank(high['mean'])}  "
        f"first {low['first_shot']}/{mid['first_shot']}/{high['first_shot']} of {mid['n']}"
    )
    print(
        f"  noise day-best p10/p50/p90 {fmt_rank(noise['day_best_p10'])}/"
        f"{fmt_rank(noise['day_best_p50'])}/{fmt_rank(noise['day_best_p90'])}  "
        f"mean p10/p90 {fmt_rank(noise['mean_p10'])}/{fmt_rank(noise['mean_p90'])}  "
        f"({noise['draws']} draws, {noise['scatter_ms']:.0f} ms, seed {noise['seed']})"
    )
    before = bundle.get("nearest_before")
    after = bundle.get("nearest_after")
    inside = bundle.get("inside") or []

    def _one(tag: str, item: Optional[dict]) -> str:
        if not item:
            return f"{tag} -"
        return (
            f"{tag} key {fmt_ms(item['key_ms'])} stamp {fmt_ms(item['stamp'])} "
            f"accepts on shot {item['accepted_shot']} rank {fmt_rank(item['rank'])}"
        )

    print(f"  {_one('nearest before', before)}")
    print(f"  {_one('nearest after', after)}")
    if inside:
        bits = ", ".join(
            f"{fmt_ms(item['key_ms'])} stamp {fmt_ms(item['stamp'])} "
            f"accepts on shot {item['accepted_shot']} rank {fmt_rank(item['rank'])}"
            for item in inside
        )
        print(f"  inside bracket: {bits}")


def cmd_fired(date: str) -> int:
    shots = load_shots(date)
    keys = keys_by_slot(shots)
    if not keys:
        raise ValueError("no fired keys")
    analysis = analyze_shots(shots)
    print(f"date {date}  keys {len(keys)}")
    print(f"{'slot':<8} {'send_ms':>10} {'class':<10} {'stamp_ms':>10} {'rank':>8}")
    ordered = sorted(keys.values(), key=lambda shot: float(shot["sent_gate_ms"]))
    for shot in ordered:
        rank = _num(shot.get("rank"))
        rank_txt = fmt_rank(rank) if shot.get("class") == "ok" and rank is not None and rank > 0 else "-"
        print(
            f"{str(shot.get('slot') or '?'):<8} "
            f"{fmt_ms(_num(shot.get('sent_gate_ms'))):>10} "
            f"{str(shot.get('class') or '?'):<10} "
            f"{fmt_ms(stamp_of(shot)):>10} "
            f"{rank_txt:>8}"
        )
    print()
    _print_bracket(analysis)
    print(f"real day-best {fmt_rank(analysis['real_day_best'])}")
    print(
        f"real mean account rank {fmt_rank(analysis['real_mean'])}  "
        f"n={analysis['n_accounts']}"
    )
    print(_self_check_text(analysis))
    if analysis.get("alarm"):
        _warn(analysis["alarm"])
    return 0


def _alarm(analysis: dict) -> None:
    if analysis.get("alarm"):
        _warn(analysis["alarm"])


def cmd_score(date: str, plans: Sequence[str], labels: Sequence[str], assert_blind: bool) -> int:
    if len(labels) > len(plans):
        raise SystemExit("more --label values than --plan files")
    paths = [Path(plan).resolve() for plan in plans]
    for path in paths:
        if not path.is_file():
            raise SystemExit(f"plan not found: {path}")
    names: list[str] = []
    for index, path in enumerate(paths):
        if index < len(labels) and labels[index]:
            names.append(labels[index])
        else:
            names.append(path.stem)
    shots = load_shots(date)
    analysis = analyze_shots(shots)
    print(f"date {date}")
    _print_bracket(analysis)
    print(
        f"real day-best {fmt_rank(analysis['real_day_best'])}  "
        f"real mean {fmt_rank(analysis['real_mean'])}  n={analysis['n_accounts']}"
    )
    print(_self_check_text(analysis))
    _alarm(analysis)
    print()
    _print_bundle("fired-model", analysis["fired"])
    records = []
    for path, label in zip(paths, names):
        status = blind_status(path, date, assert_blind)
        if "not earlier" in status["blind_note"]:
            if status["assert_blind"]:
                _warn(f"{path.name}: {status['blind_note']}; labeled blind by --assert-blind")
            else:
                _warn(f"{path.name}: {status['blind_note']}; blind: false")
        rungs = parse_plan(path.read_text(encoding="utf-8"))
        bundle = score_bundle(
            analysis["morning"],
            rungs,
            analysis["gate_lo"],
            analysis["gate_hi"],
            analysis["send_lo"],
            analysis["send_hi"],
        )
        print()
        _print_bundle(label, bundle)
        diff = float(bundle["mid"]["day_best"]) - float(_round_rank(analysis["real_day_best"]))
        print(
            f"  diff mid day-best vs fired real {fmt_rank(diff)}  "
            f"blind {str(status['blind']).lower()}  {status['blind_note']}"
        )
        records.append(build_record(date, path, label, status, analysis, bundle))
    write_scoreboard(PAPER_DIR, records)
    print()
    print(f"wrote {PAPER_DIR / 'scoreboard.jsonl'}")
    print(f"wrote {PAPER_DIR / 'SCOREBOARD.md'}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Score a morning and a paper plan on that morning's curve.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    fired = sub.add_parser("fired", help="Print the fired keys and the real bracket.")
    fired.add_argument("--date", required=True)
    score = sub.add_parser("score", help="Score one or more plan files against the morning.")
    score.add_argument("--date", required=True)
    score.add_argument("--plan", action="append", required=True)
    score.add_argument("--label", action="append", default=[])
    score.add_argument(
        "--assert-blind",
        action="store_true",
        help="Mark the plans blind even when the file mtime is not earlier than 08:40 Asia/Tehran.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    date = _check_date(args.date)
    try:
        if args.cmd == "fired":
            return cmd_fired(date)
        return cmd_score(date, args.plan, args.label or [], bool(args.assert_blind))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
