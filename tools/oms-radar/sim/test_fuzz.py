"""Property and fuzz checks for the five OMS-radar modules.

Does not modify those modules. schedule.py is imported last.
freeze() is not called: it writes tools/oms-radar/out/anchor_frozen.json.
write_preview is called only with a path under tools/oms-radar/out/sim/.
load_anchor is never pointed at the live clock file.

    nice -n 19 taskset -c 0,1 python3 -B tools/oms-radar/sim/test_fuzz.py
"""

from __future__ import annotations

import json
import math
import random
import sys
import traceback
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parent
ROOT = SIM_DIR.parent
sys.path.insert(0, str(ROOT))

import clock_anchor
import denoise
import estimator
import gate_edge

SEED = 20261214
OUT = ROOT / "out" / "sim"
FINDINGS: list[dict] = []
SEEN: set[tuple] = set()
EXPECTED = 0
CASES = 0


def case() -> None:
    global CASES
    CASES += 1


def expected() -> None:
    global EXPECTED
    EXPECTED += 1


def record(function: str, kind: str, detail: str, repro: str) -> None:
    key = (function, kind, detail[:180])
    if key in SEEN:
        return
    SEEN.add(key)
    if len(FINDINGS) >= 40:
        return
    FINDINGS.append(
        {
            "function": function,
            "kind": kind,
            "detail": detail[:500],
            "input": repro[:400],
        }
    )


def crash(function: str, repro: str, exc: BaseException) -> None:
    tb = traceback.format_exc().strip().splitlines()
    line = tb[-1] if tb else type(exc).__name__
    record(function, "crash", line, repro)


def finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fuzz_estimator(rng: random.Random) -> None:
    # Known identities from the module contract.
    release = estimator.solve_release(35, 205, 0.5, T=80)
    got = release + estimator.predict_W(release, 35, 205, 0.5)
    case()
    if abs(got - 80.0) > 1e-6:
        record("estimator.solve_release", "property", f"identity off by {got - 80}", "solve_release(35, 205, 0.5, T=80)")
    case()
    if estimator.fit_k([]) != 0.27:
        record("estimator.fit_k", "property", f"empty default {estimator.fit_k([])}", "fit_k([])")
    case()
    if estimator.doppler_k([]) != 0.0:
        record("estimator.doppler_k", "property", "empty did not return 0", "doppler_k([])")

    slopes = [0.0, 0.15, 0.27, 0.5, 1.0, 2.0, -1.0, 3.0, 10.0, -10.0]
    for slope in slopes:
        case()
        got_k = estimator.fit_k([slope])
        if not finite(got_k) or got_k < 0.15 - 1e-12 or got_k > 2.0 + 1e-12:
            record("estimator.fit_k", "property", f"clip failed -> {got_k}", f"fit_k([{slope}])")
    for _ in range(400):
        raw = [rng.uniform(-5, 8) for _ in range(rng.randint(0, 6))]
        case()
        got_k = estimator.fit_k(raw, default=rng.choice([0.27, 0.4, 0.01, 3.0]))
        if not finite(got_k) or got_k < 0.15 - 1e-12 or got_k > 2.0 + 1e-12:
            record("estimator.fit_k", "property", f"clip failed -> {got_k}", f"fit_k({raw})")

    finite_pairs = [
        [],
        [(0.0, 0.0)],
        [(0.0, 0.0), (10.0, 10.0)],
        [(0.0, 0.0), (40.0, 200.0)],
        [(0.0, 0.0), (100.0, 127.0)],
        [(300.0, 450.0), (0.0, 0.0), (100.0, 110.0)],
        [(0.0, 0.0), (0.0, 5.0)],
        [(5.0, 1.0), (5.0, 1.0), (80.0, -20.0)],
    ]
    for pairs in finite_pairs:
        case()
        got_k = estimator.doppler_k(pairs)
        if not finite(got_k) or got_k < -1e-12 or got_k > 2.0 + 1e-12:
            record("estimator.doppler_k", "property", f"clip failed -> {got_k}", repr(pairs))
    for _ in range(300):
        n = rng.randint(0, 8)
        pairs = [(rng.uniform(-2000, 2000), rng.uniform(-500, 2500)) for _ in range(n)]
        # duplicates
        if n:
            pairs.append(pairs[0])
        case()
        got_k = estimator.doppler_k(pairs)
        if not finite(got_k) or got_k < -1e-12 or got_k > 2.0 + 1e-12:
            record("estimator.doppler_k", "property", f"clip failed -> {got_k}", repr(pairs)[:240])

    # Non-finite doppler / fit. A NaN result is a clip-range miss.
    for label, value in (("nan", float("nan")), ("inf", float("inf")), ("-inf", float("-inf"))):
        case()
        try:
            got_k = estimator.doppler_k([(0.0, 0.0), (100.0, value)])
        except Exception as exc:
            crash("estimator.doppler_k", f"stamp {label}", exc)
        else:
            if not finite(got_k) or got_k < -1e-12 or got_k > 2.0 + 1e-12:
                record("estimator.doppler_k", "property", f"{label} -> {got_k}", f"doppler_k([(0, 0), (100, {label})])")
        case()
        try:
            got_k = estimator.fit_k([value])
        except Exception as exc:
            crash("estimator.fit_k", f"fit_k([{label}])", exc)
        else:
            if not finite(got_k) or got_k < 0.15 - 1e-12 or got_k > 2.0 + 1e-12:
                record("estimator.fit_k", "property", f"{label} -> {got_k}", f"fit_k([{label}])")

    # solve_release identity on a finite grid, including extreme but finite k.
    grid = []
    for W in (-50.0, 0.0, 35.0, 150.0, 800.0, 5000.0):
        for s_wave in (-2000.0, -300.0, 0.0, 250.0):
            for k in (-0.5, 0.0, 0.15, 0.27, 0.95, 2.0, 10.0, 1e6):
                for T in (60.0, 80.0, 100.0):
                    grid.append((W, s_wave, k, T))
    for W, s_wave, k, T in grid:
        case()
        if k == -1.0:
            continue
        try:
            send = estimator.solve_release(W, s_wave, k, T=T)
            pred = estimator.predict_W(send, W, s_wave, k)
        except Exception as exc:
            crash("estimator.solve_release", f"W={W} s={s_wave} k={k} T={T}", exc)
            continue
        if not (finite(send) and finite(pred)) or abs(send + pred - T) > 1e-6:
            record(
                "estimator.solve_release",
                "property",
                f"s + predict_W(s) = {send + pred if finite(send) and finite(pred) else 'non-finite'} != {T}",
                f"solve_release({W}, {s_wave}, {k}, T={T})",
            )
    case()
    try:
        estimator.solve_release(10, 0, -1.0)
    except ValueError:
        expected()
    except Exception as exc:
        crash("estimator.solve_release", "k=-1", exc)
    else:
        record("estimator.solve_release", "property", "k=-1 did not raise", "solve_release(10, 0, -1)")

    # release_decision window, finite inputs, max_pull >= 0.
    plans = [-800.0, -595.0, -296.0, -119.0, 0.0, 50.0]
    for _ in range(1500):
        plan = rng.choice(plans) + rng.uniform(-5, 5)
        point = plan + rng.uniform(-400, 200)
        cap = plan + rng.uniform(-400, 80)
        wait = rng.choice([0.0, 149.9, 150.0, 200.0, 1000.0, -20.0])
        pull = rng.choice([0.0, 40.0, 80.0, 120.0])
        trigger = rng.choice([0.0, 150.0, 500.0])
        case()
        try:
            send, reason = estimator.release_decision(plan, point, cap, wait, max_pull=pull, lb_trigger=trigger)
        except Exception as exc:
            crash(
                "estimator.release_decision",
                f"plan={plan:.3f} pt={point:.3f} cap={cap:.3f} W={wait} pull={pull}",
                exc,
            )
            continue
        if reason not in ("hold_plan", "pull", "pull_capped"):
            record("estimator.release_decision", "property", f"reason {reason}", f"plan={plan}")
        if not finite(send) or send > plan + 1e-6 or send < plan - pull - 1e-6:
            record(
                "estimator.release_decision",
                "property",
                f"send {send} outside [{plan - pull}, {plan}] reason={reason}",
                f"release_decision({plan}, {point}, {cap}, {wait}, max_pull={pull}, lb_trigger={trigger})",
            )
    # Hand cases: NaN / inf / negative pull.
    nasty = [
        (float("nan"), -10.0, -20.0, 200.0, 80.0),
        (-100.0, float("nan"), -120.0, 200.0, 80.0),
        (-100.0, -150.0, float("nan"), 200.0, 80.0),
        (-100.0, -150.0, -120.0, float("nan"), 80.0),
        (-100.0, -150.0, -120.0, 200.0, float("nan")),
        (-100.0, float("inf"), -120.0, 200.0, 80.0),
        (-100.0, -1e308, -1e308, 200.0, 80.0),
        (0.0, -10.0, -5.0, 200.0, -10.0),
    ]
    for plan, point, cap, wait, pull in nasty:
        case()
        try:
            send, reason = estimator.release_decision(plan, point, cap, wait, max_pull=pull)
        except Exception as exc:
            crash("estimator.release_decision", f"plan={plan} pt={point} cap={cap} W={wait} pull={pull}", exc)
            continue
        if pull >= 0 and finite(plan) and (not finite(send) or send > plan + 1e-6 or send < plan - max(pull, 0) - 1e-6):
            record(
                "estimator.release_decision",
                "property",
                f"send {send} outside window reason={reason}",
                f"release_decision({plan}, {point}, {cap}, {wait}, max_pull={pull})",
            )

    # wave_level shapes.
    empties = [
        [],
        [{}],
        [{"sent_gate_ms": 0}],
        [{"rt_ms": 10}],
        [{"sent_gate_ms": None, "rt_ms": 10}, {"sent_gate_ms": 1, "rt_ms": None}],
        [{"sent_gate_ms": 0, "rt_ms": 10}, {"sent_gate_ms": 200, "rt_ms": 10}],
    ]
    for shots in empties:
        case()
        try:
            estimator.wave_level(shots)
        except ValueError:
            expected()
        except Exception as exc:
            crash("estimator.wave_level", repr(shots)[:200], exc)
        else:
            record("estimator.wave_level", "property", "sparse input did not raise", repr(shots)[:200])
    good = [
        {"sent_gate_ms": 10, "rt_ms": 29},
        {"sent_gate_ms": 0, "rt_ms": 19},
        {"sent_gate_ms": 220, "rt_ms": 109},
        {"sent_gate_ms": 230, "rt_ms": 129},
        {"sent_gate_ms": 500, "rt_ms": 400},
    ]
    case()
    try:
        wait, send = estimator.wave_level(good)
    except Exception as exc:
        crash("estimator.wave_level", "cluster example", exc)
    else:
        if abs(wait - 110.0) > 1e-6 or abs(send - 225.0) > 1e-6:
            record("estimator.wave_level", "property", f"got {(wait, send)}", "latest cluster median")
    # Duplicates, unsorted, negative rt, zero rt, huge, nan.
    weird = [
        [{"sent_gate_ms": 5, "rt_ms": 20}, {"sent_gate_ms": 5, "rt_ms": 40}],
        [{"sent_gate_ms": 50, "rt_ms": 10}, {"sent_gate_ms": -10, "rt_ms": 30}, {"sent_gate_ms": 40, "rt_ms": 15}],
        [{"sent_gate_ms": 0, "rt_ms": -5}, {"sent_gate_ms": 10, "rt_ms": 0}],
        [{"sent_gate_ms": 0, "rt_ms": 1e308}, {"sent_gate_ms": 10, "rt_ms": 1e308}],
        [{"sent_gate_ms": 0, "rt_ms": float("nan")}, {"sent_gate_ms": 10, "rt_ms": 20}],
        [{"sent_gate_ms": float("inf"), "rt_ms": 20}, {"sent_gate_ms": 10, "rt_ms": 30}],
        [{"sent_gate_ms": 0, "rt_ms": 20, "class": "11000"}, {"nope": 1}, {"sent_gate_ms": 12, "rt_ms": 40}],
    ]
    for shots in weird:
        case()
        try:
            estimator.wave_level(shots)
        except ValueError:
            expected()
        except Exception as exc:
            crash("estimator.wave_level", repr(shots)[:240], exc)

    case()
    try:
        estimator.silence_bound(-500, -100, 0.25, T=80, lag=9)
    except Exception as exc:
        crash("estimator.silence_bound", "nominal", exc)
    case()
    try:
        estimator.silence_bound(-500, -100, -1)
    except ValueError:
        expected()
    except Exception as exc:
        crash("estimator.silence_bound", "k=-1", exc)
    else:
        record("estimator.silence_bound", "property", "k=-1 did not raise", "silence_bound(-500, -100, -1)")
    for k in (0.15, 0.27, 0.95, 10.0, float("nan"), float("inf")):
        case()
        try:
            estimator.silence_bound(0.0, 100.0, k)
        except ValueError:
            expected()
        except Exception as exc:
            crash("estimator.silence_bound", f"k={k}", exc)


def fuzz_denoise(rng: random.Random) -> None:
    prev = None
    for n in range(1, 65):
        case()
        se = denoise.averaging_se(n)
        if se < denoise.FLOOR_MS - 1e-9:
            record("denoise.averaging_se", "property", f"se({n})={se} below floor", f"averaging_se({n})")
        if prev is not None and se > prev + 1e-9:
            record("denoise.averaging_se", "property", f"se increased {prev} -> {se} at n={n}", f"averaging_se({n})")
        prev = se
    case()
    if abs(denoise.averaging_se(1) - denoise.SCATTER_MS) > 1e-12:
        record("denoise.averaging_se", "property", "se(1) is not the scatter", "averaging_se(1)")
    case()
    try:
        denoise.averaging_se(0)
    except ValueError:
        expected()
    except Exception as exc:
        crash("denoise.averaging_se", "n=0", exc)
    case()
    try:
        denoise.averaging_se(-3)
    except ValueError:
        expected()
    except Exception as exc:
        crash("denoise.averaging_se", "n=-3", exc)

    # Random samples: reported se stays at or above the floor.
    for n in (1, 2, 3, 8, 17):
        for _ in range(40):
            samples = [(rng.uniform(-800, 200), rng.gauss(200, 19)) for _ in range(n)]
            case()
            try:
                est = denoise.wave_estimate(samples)
            except Exception as exc:
                crash("denoise.wave_estimate", f"n={n}", exc)
                continue
            if not finite(est.se) or est.se < denoise.FLOOR_MS - 1e-6:
                record("denoise.wave_estimate", "property", f"se {est.se} below floor", f"n={n}")
    case()
    try:
        denoise.wave_estimate([])
    except ValueError:
        expected()
    except Exception as exc:
        crash("denoise.wave_estimate", "empty", exc)
    for samples in (
        [(0.0, float("nan"))],
        [(float("inf"), 10.0), (1.0, 12.0)],
        [(0.0, 10.0), (0.0, 10.0)],
        [(5.0, -3.0)],
        [(0.0, 1e308), (1.0, -1e308)],
    ):
        case()
        try:
            est = denoise.wave_estimate(samples)
        except Exception as exc:
            crash("denoise.wave_estimate", repr(samples)[:200], exc)
        else:
            if est.n > 1 and (not finite(est.se) or est.se < denoise.FLOOR_MS - 1e-6):
                record("denoise.wave_estimate", "property", f"se {est.se}", repr(samples)[:200])

    # Updated slopes stay inside [-1, 3] when the prior already does.
    for _ in range(80):
        n = rng.randint(2, 12)
        stream = sorted((rng.uniform(-1500, 200), rng.gauss(300, 40)) for _ in range(n))
        # inject a tiny gap and a huge innovation
        stream.append((stream[-1][0] + rng.uniform(0.0, 0.01), stream[-1][1] + rng.uniform(-500, 500)))
        k0 = rng.uniform(-1.0, 3.0)
        case()
        try:
            track = denoise.alpha_beta(stream, k0=k0)
        except Exception as exc:
            crash("denoise.alpha_beta", f"k0={k0}", exc)
            continue
        for _send, _level, slope in track[1:]:
            if not finite(slope) or slope < denoise.WPRIME_CLIP[0] - 1e-9 or slope > denoise.WPRIME_CLIP[1] + 1e-9:
                record(
                    "denoise.alpha_beta",
                    "property",
                    f"updated slope {slope} outside {denoise.WPRIME_CLIP}",
                    f"k0={k0} n={len(stream)}",
                )
                break
    case()
    try:
        denoise.alpha_beta([], k0=10.0)
    except Exception as exc:
        crash("denoise.alpha_beta", "empty k0=10", exc)
    case()
    try:
        denoise.alpha_beta([(0.0, float("nan")), (50.0, 10.0)], k0=0.27)
    except Exception as exc:
        crash("denoise.alpha_beta", "nan measurement", exc)

    rows = [
        {},
        {"class": "11000"},
        {"class": "11000", "sent_gate_ms": 0, "rt_ms": 0},
        {"class": "11000", "sent_gate_ms": 0, "rt_ms": -5},
        {"class": 11000, "sent_gate_ms": 0, "rt_ms": 20},
        {"class": "11000", "sent_gate_ms": float("nan"), "rt_ms": 20, "date": "d"},
        {"class": "ok", "sent_gate_ms": 0, "rt_ms": 20, "date": "d"},
    ]
    # A valid wave plus unsorted duplicates.
    for i, send in enumerate((10, 10, -30, 400, -20)):
        rows.append(
            {
                "class": "11000",
                "sent_gate_ms": send,
                "rt_ms": 30 + i,
                "date": "sim",
                "shot": i + 1,
            }
        )
    case()
    try:
        denoise.reject_waves(rows)
    except Exception as exc:
        crash("denoise.reject_waves", "mixed rows", exc)
    case()
    try:
        denoise.reject_waves([])
    except Exception as exc:
        crash("denoise.reject_waves", "empty", exc)


def fuzz_gate(rng: random.Random) -> None:
    hands = [
        [],
        [{"sent_gate_ms": 0, "class": "11000", "rt_ms": 20}],
        [
            {"sent_gate_ms": 0, "class": "11000", "rt_ms": 20},
            {"sent_gate_ms": 0, "class": "11000", "rt_ms": 22},
            {"sent_gate_ms": 30, "class": "ok", "wait_ms": 40},
            {"sent_gate_ms": 35, "class": "ok", "wait_ms": 10},
        ],
        [
            {"sent_gate_ms": -10, "class": "ok", "wait_ms": 5},
            {"sent_gate_ms": 50, "class": "11000", "rt_ms": 15},
        ],
        [{"sent_gate_ms": None, "class": "11000", "rt_ms": 10}, {"class": "ok"}],
        [{"sent_gate_ms": float("nan"), "class": "11000", "rt_ms": 10}, {"sent_gate_ms": 1, "class": "ok", "wait_ms": 1}],
        [{"sent_gate_ms": 1e9, "class": "11000", "rt_ms": 10}, {"sent_gate_ms": 0, "class": "ok", "wait_ms": 1}],
        [{"sent_gate_ms": 0, "class": "11000", "rt_ms": -1}, {"sent_gate_ms": 10, "class": "ok", "wait_ms": 3}],
        [{"sent_gate_ms": 5, "class": "11000", "rt_ms": 0}, {"sent_gate_ms": 5, "class": "ok", "wait_ms": 3}],
    ]
    for rows in hands:
        case()
        try:
            edge = gate_edge.gate_on_send_axis(rows, n_boot=20, seed=1)
        except Exception as exc:
            crash("gate_edge.gate_on_send_axis", repr(rows)[:220], exc)
            continue
        if not isinstance(edge, dict) or "crossing_send" not in edge or "sigma" not in edge:
            record("gate_edge.gate_on_send_axis", "property", f"missing keys {sorted(edge) if isinstance(edge, dict) else type(edge)}", repr(rows)[:180])
    for _ in range(60):
        rows = []
        for _k in range(rng.randint(0, 24)):
            kind = rng.choice(["11000", "ok", "13021", None])
            row = {"sent_gate_ms": rng.choice([None, rng.uniform(-2000, 2000), float("nan"), 1e6])}
            if kind is not None:
                row["class"] = kind
            if rng.random() < 0.8:
                row["rt_ms"] = rng.choice([rng.uniform(-5, 400), 0, -1, 5000])
            if rng.random() < 0.5:
                row["wait_ms"] = rng.uniform(-20, 800)
            rows.append(row)
        case()
        try:
            gate_edge.gate_on_send_axis(rows, n_boot=15, seed=2)
        except Exception as exc:
            crash("gate_edge.gate_on_send_axis", "random rows", exc)
    # A few default-bootstrap calls.
    mixed = []
    for send in (-40, -20, -10, 0, 10, 25, 40):
        mixed.append({"sent_gate_ms": send, "class": "11000", "rt_ms": 30})
        mixed.append({"sent_gate_ms": send + 15, "class": "ok", "wait_ms": 12})
    for n_boot in (300,):
        case()
        try:
            gate_edge.gate_on_send_axis(mixed, n_boot=n_boot, seed=11)
        except Exception as exc:
            crash("gate_edge.gate_on_send_axis", f"n_boot={n_boot}", exc)

    step_cases = [
        [],
        [(0.0, 0)],
        [(0.0, 0), (1.0, 0)],
        [(0.0, 1), (1.0, 1)],
        [(0.0, 0), (0.0, 1), (5.0, 1)],
        [(-10.0, 0), (-10.0, 0), (4.0, 1), (4.0, 1)],
        [(5.0, 1), (1.0, 0), (3.0, 0), (8.0, 1)],
        [(0.0, 0), (0.0, 1)],
    ]
    for pts in step_cases:
        case()
        try:
            gate_edge.step_location(pts)
        except Exception as exc:
            crash("gate_edge.step_location", repr(pts)[:200], exc)
    # NaN send: equality never holds, so the scan does not advance. Time-box it.
    import signal

    def _alarm(_signum, _frame):
        raise TimeoutError("step_location did not return")

    signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, 0.3)
    case()
    try:
        gate_edge.step_location([(float("nan"), 0), (1.0, 1)])
    except TimeoutError:
        record(
            "gate_edge.step_location",
            "crash",
            "did not return within 0.3s on a NaN send (scan does not advance)",
            "step_location([(nan, 0), (1.0, 1)])",
        )
    except Exception as exc:
        crash("gate_edge.step_location", "nan send", exc)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)


def fuzz_clock() -> None:
    # Do not call freeze() and do not call load_anchor() with the default path.
    OUT.mkdir(parents=True, exist_ok=True)
    good = OUT / "fuzz_anchor_good.json"
    good.write_text(
        json.dumps(
            {
                "offset_ms": 1.25,
                "bound_ms": 2.0,
                "rtt_min_ms": 4.5,
                "measured_at": "2020-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    case()
    try:
        anchor = clock_anchor.load_anchor(good)
    except Exception as exc:
        crash("clock_anchor.load_anchor", "synthetic good", exc)
    else:
        if anchor.get("offset_ms") != 1.25 or anchor.get("fresh") is not False:
            record("clock_anchor.load_anchor", "property", f"unexpected {anchor}", "stale synthetic anchor")
    fresh_path = OUT / "fuzz_anchor_fresh.json"
    from datetime import datetime, timezone

    fresh_path.write_text(
        json.dumps(
            {
                "offset_ms": -2.5,
                "bound_ms": 3.5,
                "rtt_min_ms": 8,
                "measured_at": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    case()
    try:
        anchor = clock_anchor.load_anchor(fresh_path)
    except Exception as exc:
        crash("clock_anchor.load_anchor", "fresh synthetic", exc)
    else:
        if anchor.get("fresh") is not True or abs(anchor.get("offset_ms", 99) + 2.5) > 1e-9:
            record("clock_anchor.load_anchor", "property", f"fresh parse { {k: anchor.get(k) for k in ('fresh', 'offset_ms', 'bound_ms')} }", "fresh synthetic")

    bad_payloads = [
        {},
        {"offset_ms": True, "bound_ms": 1, "rtt_min_ms": 1, "measured_at": "2020-01-01T00:00:00+00:00"},
        {"offset_ms": 1, "bound_ms": 1, "rtt_min_ms": 1},
        {"offset_ms": "x", "bound_ms": 1, "rtt_min_ms": 1, "measured_at": "2020-01-01T00:00:00+00:00"},
        {"offset_ms": float("nan"), "bound_ms": 1, "rtt_min_ms": 1, "measured_at": "2020-01-01T00:00:00+00:00"},
    ]
    for i, payload in enumerate(bad_payloads):
        path = OUT / f"fuzz_anchor_bad_{i}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        case()
        try:
            clock_anchor.load_anchor(path)
        except ValueError:
            expected()
        except Exception as exc:
            crash("clock_anchor.load_anchor", json.dumps(payload)[:180], exc)
        else:
            record("clock_anchor.load_anchor", "property", "bad payload returned", json.dumps(payload)[:180])
    broken = OUT / "fuzz_anchor_broken.json"
    broken.write_text("{not json", encoding="utf-8")
    case()
    try:
        clock_anchor.load_anchor(broken)
    except json.JSONDecodeError:
        expected()
    except Exception as exc:
        crash("clock_anchor.load_anchor", "broken json", exc)

    # Limit is BOUND_FRESH_MAX_MS (4.0 on this tree): at the limit passes, just above fails.
    limit = clock_anchor.BOUND_FRESH_MAX_MS
    checks = [
        ({"fresh": True, "bound_ms": limit}, True),
        ({"fresh": True, "bound_ms": limit + 0.001}, False),
        ({"fresh": False, "bound_ms": 9.0}, None),
        ({}, None),
    ]
    for anchor, want in checks:
        case()
        try:
            got = clock_anchor.fresh_bound_ok(anchor)
        except Exception as exc:
            crash("clock_anchor.fresh_bound_ok", repr(anchor), exc)
        else:
            if got is not want:
                record("clock_anchor.fresh_bound_ok", "property", f"got {got} want {want}", repr(anchor))
    case()
    try:
        sample = clock_anchor.gate_on_local_clock(6.356, 80.0)
    except Exception as exc:
        crash("clock_anchor.gate_on_local_clock", "6.356, 80", exc)
    else:
        if abs(sample["local_ms"] - (80.0 - 6.356)) > 1e-9:
            record("clock_anchor.gate_on_local_clock", "property", f"local {sample}", "gate_on_local_clock(6.356, 80)")
    for offset, tee in ((0.0, 80.0), (-3.5, 60.0), (10.0, 100.0), (1e6, 80.0), (float("nan"), 80.0)):
        case()
        try:
            sample = clock_anchor.gate_on_local_clock(offset, tee)
        except Exception as exc:
            crash("clock_anchor.gate_on_local_clock", f"offset={offset} T={tee}", exc)
            continue
        if finite(offset) and finite(tee) and abs(sample["local_ms"] - (tee - offset)) > 1e-6:
            record(
                "clock_anchor.gate_on_local_clock",
                "property",
                f"local {sample['local_ms']} != {tee - offset}",
                f"gate_on_local_clock({offset}, {tee})",
            )


def _sent_gap_fault(rows) -> str:
    """Empty string when every sent pair is at least 300 ms apart."""
    for row in rows:
        shots = row.get("shots") or []
        sent = [shot["ms"] for shot in shots if shot.get("sent")]
        if not sent and "scout_ms" in row and "key_ms" in row:
            sent = [row["scout_ms"], row["key_ms"]]
            if row.get("ins_sent", True):
                sent.append(row["ins_ms"])
        for left, right in zip(sent, sent[1:]):
            if not (isinstance(left, (int, float)) and isinstance(right, (int, float))):
                return f"non-numeric gap on {row.get('account')}"
            if not (math.isfinite(left) and math.isfinite(right) and right - left >= 300.0 - 1e-6):
                return f"gap {right - left} on {row.get('account')}"
    return ""


def fuzz_schedule(rng: random.Random) -> None:
    """Imported last so a concurrent rewrite of schedule.py is the file under test."""
    import importlib

    try:
        import schedule
        importlib.reload(schedule)
    except Exception as exc:
        crash("schedule (import)", "import schedule", exc)
        return

    case()
    try:
        empty = schedule.render_schedule([])
    except Exception as exc:
        crash("schedule.render_schedule", "empty", exc)
    else:
        if empty != "":
            record("schedule.render_schedule", "property", f"empty returned {empty!r}", "render_schedule([])")

    valid = 0
    for _ in range(250):
        n = rng.randint(1, 34)
        spacing = rng.uniform(300.0, 900.0)
        min_interval = rng.uniform(300.0, spacing)
        target = rng.uniform(-2500.0, 400.0)
        case()
        try:
            rows = schedule.make_schedule(n, target, spacing, min_interval)
        except ValueError:
            expected()
            continue
        except Exception as exc:
            crash(
                "schedule.make_schedule",
                f"n={n} target={target:.3f} spacing={spacing:.3f} min_interval={min_interval:.3f}",
                exc,
            )
            continue
        valid += 1
        fault = _sent_gap_fault(rows)
        if fault:
            record(
                "schedule.make_schedule",
                "property",
                fault,
                f"n={n} target={target:.3f} spacing={spacing:.3f} min_interval={min_interval:.3f}",
            )
        case()
        try:
            schedule.render_schedule(rows, offset_ms=rng.uniform(-20, 20))
        except Exception as exc:
            crash("schedule.render_schedule", f"n={n} offset small", exc)

    for spacing, min_interval in ((299.0, 320.0), (340.0, 299.0), (100.0, 100.0)):
        case()
        try:
            schedule.make_schedule(17, -545.0, spacing, min_interval)
        except ValueError:
            expected()
        except Exception as exc:
            crash("schedule.make_schedule", f"spacing={spacing} min_interval={min_interval}", exc)
        else:
            record(
                "schedule.make_schedule",
                "property",
                "spacing below 300 did not raise",
                f"make_schedule(17, -545, {spacing}, {min_interval})",
            )
    case()
    try:
        schedule.make_schedule(0)
    except ValueError:
        expected()
    except Exception as exc:
        crash("schedule.make_schedule", "n=0", exc)

    for target in (float("nan"), float("inf"), float("-inf"), 1e6, -5000.0):
        case()
        try:
            rows = schedule.make_schedule(4, target, 340.0, 320.0)
        except Exception as exc:
            crash("schedule.make_schedule", f"target={target}", exc)
            continue
        fault = _sent_gap_fault(rows)
        if fault:
            record(
                "schedule.make_schedule",
                "property",
                f"{fault} under target {target}",
                f"make_schedule(4, {target}, 340, 320)",
            )

    case()
    try:
        rows = schedule.make_schedule()
    except Exception as exc:
        crash("schedule.make_schedule", "defaults", exc)
        rows = []
    if rows:
        fault = _sent_gap_fault(rows)
        if fault:
            record("schedule.make_schedule", "property", fault, "make_schedule()")
        case()
        try:
            schedule.render_schedule(rows, offset_ms=1e9)
        except ValueError:
            record(
                "schedule.render_schedule",
                "crash",
                "ValueError: time of day went before midnight",
                "render_schedule(make_schedule(), offset_ms=1e9)",
            )
        except Exception as exc:
            crash("schedule.render_schedule", "offset_ms=1e9", exc)
        case()
        try:
            schedule.render_schedule([{"account": "A1"}])
        except Exception as exc:
            crash("schedule.render_schedule", "missing keys", exc)

    case()
    try:
        grouped = schedule.make_schedule(targets=[(-280.0, 1.0), (-420.0, 1.0), (-545.0, 1.0)])
    except Exception as exc:
        crash("schedule.make_schedule", "three equal-weight targets", exc)
    else:
        fault = _sent_gap_fault(grouped)
        if fault:
            record("schedule.make_schedule", "property", fault, "targets light/medium/heavy")
        case()
        try:
            schedule.render_schedule(grouped, offset_ms=1.5)
        except Exception as exc:
            crash("schedule.render_schedule", "grouped offset 1.5", exc)

    preview = OUT / "fuzz_schedule_preview.txt"
    if not str(preview).startswith(str(OUT)):
        raise RuntimeError("refusing to write schedule preview outside out/sim")
    case()
    try:
        schedule.write_preview(path=preview, targets=(-545.0, -280.0), offset_ms=0.0)
    except Exception as exc:
        crash("schedule.write_preview", "targets -545,-280 path under out/sim", exc)
    case()
    try:
        schedule.write_preview(path=preview, targets=(), offset_ms=0.0)
    except Exception as exc:
        crash("schedule.write_preview", "empty targets", exc)


def main() -> int:
    rng = random.Random(SEED)
    fuzz_estimator(rng)
    fuzz_denoise(rng)
    fuzz_gate(rng)
    fuzz_clock()
    # schedule.py last, reloaded from disk at call time.
    fuzz_schedule(rng)
    OUT.mkdir(parents=True, exist_ok=True)
    payload = {
        "seed": SEED,
        "n_cases": CASES,
        "expected_rejects": EXPECTED,
        "n_findings": len(FINDINGS),
        "findings": FINDINGS,
        "note": (
            "freeze() was not called because it writes tools/oms-radar/out/anchor_frozen.json, "
            "outside out/sim. load_anchor was only pointed at synthetic files under out/sim. "
            "write_preview was only pointed at out/sim/fuzz_schedule_preview.txt."
        ),
    }
    (OUT / "fuzz.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"cases={CASES} expected_rejects={EXPECTED} findings={len(FINDINGS)}")
    for finding in FINDINGS:
        print(f"- {finding['function']} [{finding['kind']}] {finding['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
