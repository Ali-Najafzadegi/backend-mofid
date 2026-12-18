"""Monte Carlo stress of STATIC, RADAR, and ORACLE on the synthetic OMS queue.

Run (no network, stdlib only):

    nice -n 19 taskset -c 0,1 python3 -B tools/oms-radar/sim/stress.py

Writes tools/oms-radar/out/sim/stress.json and STRESS_REPORT.md.
Does not import or modify schedule.py. Does not open a socket.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

SIM_DIR = Path(__file__).resolve().parent
ROOT = SIM_DIR.parent
REPO = ROOT.parent.parent
sys.path.insert(0, str(SIM_DIR))
sys.path.insert(0, str(ROOT))

import gate_edge
from oms_sim import (  # noqa: E402
    REGIMES,
    World,
    check_curve,
    fire_records,
    generate_morning,
    make_noise,
    oracle_plan,
    simulate,
)
from policies import PRIORS, Assumptions, get_template, make_decide  # noqa: E402

SEED = 20261214
N_MAIN = 20000
N_SENS = 3000
OUT_DIR = ROOT / "out" / "sim"

PROTECTED = (
    ROOT / "estimator.py",
    ROOT / "denoise.py",
    ROOT / "gate_edge.py",
    ROOT / "schedule.py",
    ROOT / "clock_anchor.py",
    ROOT / "test_estimator.py",
    ROOT / "README.md",
    ROOT / "out" / "schedule_preview.txt",
)


def mix_seed(regime_i: int, i: int, salt: int) -> int:
    return SEED + salt * 1_000_003 + regime_i * 1_000_003_003 + i * 104_729


def percentile(values: list[float], p: float):
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    pos = (len(xs) - 1) * (p / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return xs[lo]
    weight = pos - lo
    return xs[lo] * (1.0 - weight) + xs[hi] * weight


class Bucket:
    def __init__(self) -> None:
        self.n = 0
        self.deltas: list[float] = []
        self.miss = 0
        self.rank_sum = 0.0
        self.rank_n = 0
        self.lost: list[float] = []
        self.miss_oracle_hit = 0
        self.within = [0, 0, 0]
        self.changed = 0
        self.helped = 0
        self.hurt = 0
        self.neutral_change = 0
        self.pull_sum = 0.0
        self.pull_n = 0
        self.reasons: Counter = Counter()
        self.scout_any = 0
        self.scout_first = 0
        self.silent_sum = 0.0
        self.silent_n = 0
        self.vis_sum = 0.0
        self.vis_n = 0
        self.n_13021 = 0
        self.decisions = 0

    def add_result(self, result, oracle_delta) -> None:
        self.n += 1
        self.n_13021 += result.n_13021
        if result.best_delta is None:
            self.miss += 1
            if oracle_delta is not None:
                self.miss_oracle_hit += 1
        else:
            self.deltas.append(result.best_delta)
            self.rank_sum += result.best_rank
            self.rank_n += 1
            if result.best_delta <= 10.0:
                self.within[0] += 1
            if result.best_delta <= 25.0:
                self.within[1] += 1
            if result.best_delta <= 50.0:
                self.within[2] += 1
            if oracle_delta is not None:
                self.lost.append(22.0 * (result.best_delta - oracle_delta))

    def add_radar(self, static_result, radar_result) -> None:
        if radar_result.changed:
            self.changed += 1
            if radar_result.nf_score < static_result.nf_score - 1.0:
                self.helped += 1
            elif radar_result.nf_score > static_result.nf_score + 1.0:
                self.hurt += 1
            else:
                self.neutral_change += 1
            for pull in radar_result.pulls:
                self.pull_sum += pull
                self.pull_n += 1
        self.reasons.update(radar_result.reasons)
        if radar_result.scout_any:
            self.scout_any += 1
        if radar_result.first_scout:
            self.scout_first += 1
        if radar_result.silent_fracs:
            self.silent_sum += sum(radar_result.silent_fracs) / len(radar_result.silent_fracs)
            self.silent_n += 1
        if radar_result.decision_visible:
            self.vis_sum += sum(1.0 if flag else 0.0 for flag in radar_result.decision_visible) / len(
                radar_result.decision_visible
            )
            self.vis_n += 1
        self.decisions += radar_result.n_decisions


def finish(bucket: Bucket) -> dict:
    n = bucket.n or 1
    return {
        "n": bucket.n,
        "n_hit": len(bucket.deltas),
        "p10": percentile(bucket.deltas, 10),
        "p50": percentile(bucket.deltas, 50),
        "p90": percentile(bucket.deltas, 90),
        "within_10": bucket.within[0] / n,
        "within_25": bucket.within[1] / n,
        "within_50": bucket.within[2] / n,
        "all_miss": bucket.miss / n,
        "mean_rank": (bucket.rank_sum / bucket.rank_n) if bucket.rank_n else None,
        "mean_rank_lost": (sum(bucket.lost) / len(bucket.lost)) if bucket.lost else None,
        "p50_rank_lost": percentile(bucket.lost, 50),
        "n_both_hit": len(bucket.lost),
        "frac_miss_oracle_hit": bucket.miss_oracle_hit / n,
        "n_13021": bucket.n_13021,
        "frac_changed": bucket.changed / n,
        "frac_helped": bucket.helped / n,
        "frac_hurt": bucket.hurt / n,
        "frac_change_neutral": bucket.neutral_change / n,
        "mean_pull_ms": (bucket.pull_sum / bucket.pull_n) if bucket.pull_n else 0.0,
        "reasons": dict(bucket.reasons),
        "frac_scout_before_any_decision": bucket.scout_any / n,
        "frac_scout_before_first_decision": bucket.scout_first / n,
        "mean_silent_frac": (bucket.silent_sum / bucket.silent_n) if bucket.silent_n else None,
        "mean_decisions_with_scout": (bucket.vis_sum / bucket.vis_n) if bucket.vis_n else None,
    }


class Audit:
    def __init__(self) -> None:
        self.n = 0
        self.t = 0.0
        self.w300 = 0.0
        self.s_star = 0.0
        self.slope_band = 0.0
        self.slope_end = 0.0
        self.slope_end_max = 0.0
        self.crowd = 0.0
        self.clock_abs = 0.0
        self.knee_err = 0.0

    def add(self, morning) -> None:
        self.n += 1
        self.t += morning.T_open
        self.w300 += morning.W(-300.0)
        self.s_star += morning.s_star
        band = morning.slope(morning.s_star - 150.0)
        end = morning.slope(morning.s_star)
        self.slope_band += band
        self.slope_end += end
        if end > self.slope_end_max:
            self.slope_end_max = end
        self.crowd += morning.crowd_floor
        self.clock_abs += abs(morning.clock_error)
        self.knee_err += abs((morning.s_star - 100.0) - morning.s_knee)

    def finish(self) -> dict:
        n = self.n or 1
        return {
            "n": self.n,
            "mean_T_open": self.t / n,
            "mean_W_at_m300": self.w300 / n,
            "mean_s_star": self.s_star / n,
            "mean_slope_150ms_before_gate": self.slope_band / n,
            "mean_slope_at_s_star": self.slope_end / n,
            "max_slope_at_s_star": self.slope_end_max,
            "mean_crowd": self.crowd / n,
            "mean_abs_clock_ms": self.clock_abs / n,
            "mean_abs_knee_error_ms": self.knee_err / n,
        }


def _add_morning(buckets: dict, static, radar, oracle) -> None:
    buckets["STATIC"].add_result(static, oracle.best_delta)
    buckets["RADAR"].add_result(radar, oracle.best_delta)
    buckets["ORACLE"].add_result(oracle, oracle.best_delta)
    buckets["RADAR"].add_radar(static, radar)


def _pack(buckets: dict, decide, audit: Audit | None) -> dict:
    out = {name: finish(bucket) for name, bucket in buckets.items()}
    if audit is not None:
        out["audit"] = audit.finish()
    out["tool_exceptions"] = decide.n_errors[0]
    out["tool_exception_samples"] = list(decide.errors) + list(decide.outside)
    return out


def run_cell(
    regime: str,
    regime_i: int,
    n: int,
    world: World,
    assumptions: Assumptions,
    collect_audit: bool,
    check_first: bool,
    prefix: int = 0,
) -> dict:
    template = get_template(assumptions.n_scouts)
    decide = make_decide(assumptions)
    buckets = {name: Bucket() for name in ("STATIC", "RADAR", "ORACLE")}
    small = {name: Bucket() for name in ("STATIC", "RADAR", "ORACLE")} if prefix else None
    audit = Audit() if collect_audit else None
    for i in range(n):
        morning_rng = random.Random(mix_seed(regime_i, i, 1))
        morning = generate_morning(morning_rng, regime, world)
        if check_first and i == 0:
            check_curve(morning)
        if audit is not None:
            audit.add(morning)
        noise = make_noise(mix_seed(regime_i, i, 2), world)
        static = simulate(morning, template, noise, decide=None)
        radar = simulate(morning, template, noise, decide=decide, max_pull=assumptions.max_pull)
        oracle = simulate(morning, oracle_plan(morning), noise, decide=None)
        _add_morning(buckets, static, radar, oracle)
        if small is not None and i < prefix:
            _add_morning(small, static, radar, oracle)
    out = _pack(buckets, decide, audit)
    if small is not None:
        out["prefix"] = _pack(small, decide, None)
    return out


def snapshot() -> dict:
    hashes = {}
    for path in PROTECTED:
        if path.exists():
            hashes[str(path.relative_to(REPO))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def fmt(value, digits=1, pct=False):
    if value is None:
        return "—"
    if pct:
        return f"{100.0 * value:.1f}%"
    if digits == 0:
        return f"{value:.0f}"
    return f"{value:.{digits}f}"


def policy_table(metrics: dict) -> str:
    lines = [
        "| policy | p10 | p50 | p90 | ≤10 ms | ≤25 ms | ≤50 ms | all miss | E[rank\\|hit] | E[Δrank vs oracle] | miss while oracle hit |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in ("STATIC", "RADAR", "ORACLE"):
        row = metrics[name]
        lines.append(
            "| {name} | {p10} | {p50} | {p90} | {w10} | {w25} | {w50} | {miss} | {rank} | {lost} | {only} |".format(
                name=name,
                p10=fmt(row["p10"]),
                p50=fmt(row["p50"]),
                p90=fmt(row["p90"]),
                w10=fmt(row["within_10"], pct=True),
                w25=fmt(row["within_25"], pct=True),
                w50=fmt(row["within_50"], pct=True),
                miss=fmt(row["all_miss"], pct=True),
                rank=fmt(row["mean_rank"], 0),
                lost=fmt(row["mean_rank_lost"], 0),
                only=fmt(row["frac_miss_oracle_hit"], pct=True),
            )
        )
    return "\n".join(lines)


def radar_blurb(regime: str, metrics: dict) -> str:
    radar = metrics["RADAR"]
    static = metrics["STATIC"]
    changed = radar["frac_changed"]
    helped = radar["frac_helped"]
    hurt = radar["frac_hurt"]
    neutral = radar["frac_change_neutral"]
    w_delta = radar["within_50"] - static["within_50"]
    if helped > hurt * 1.25 and helped > 0.02 and w_delta > 0.01:
        verdict = "RADAR helps"
    elif hurt > helped * 1.25 and hurt > 0.02 and w_delta < -0.01:
        verdict = "RADAR hurts"
    elif abs(w_delta) <= 0.01 and helped < 0.02 and hurt < 0.02:
        verdict = "RADAR is neutral"
    elif w_delta > 0.01 and helped >= hurt:
        verdict = "RADAR helps"
    elif w_delta < -0.01 and hurt >= helped:
        verdict = "RADAR hurts"
    else:
        verdict = "RADAR is neutral"
    reasons = radar["reasons"]
    reason_txt = ", ".join(f"{key} {value}" for key, value in sorted(reasons.items())) or "none"
    return (
        f"{verdict} on {regime}. It moves at least one key on {fmt(changed, pct=True)} of mornings "
        f"(noise-free day score helped {fmt(helped, pct=True)}, hurt {fmt(hurt, pct=True)}, "
        f"changed but within 1 ms {fmt(neutral, pct=True)}). "
        f"Mean pull when a key moves: {fmt(radar['mean_pull_ms'])} ms earlier. "
        f"Reasons: {reason_txt}. "
        f"A scout answer was visible at the first key decision on {fmt(radar['frac_scout_before_first_decision'], pct=True)} "
        f"of mornings, and at some key decision on {fmt(radar['frac_scout_before_any_decision'], pct=True)}. "
        f"Mean fraction of already-sent scouts still silent at the decision: {fmt(radar['mean_silent_frac'], pct=True)}. "
        f"Realized within-50 ms is {fmt(radar['within_50'], pct=True)} for RADAR versus "
        f"{fmt(static['within_50'], pct=True)} for STATIC and {fmt(metrics['ORACLE']['within_50'], pct=True)} for ORACLE."
    )


def sensitivity_rank(nominal_small: dict, rows: list[dict]) -> str:
    """Which twist drops RADAR's within-50 the most, and whether ORACLE dropped too."""
    scored = []
    for row in rows:
        regime = row["regime"]
        base_r = nominal_small[regime]["RADAR"]["within_50"]
        base_o = nominal_small[regime]["ORACLE"]["within_50"]
        drop_r = base_r - row["RADAR"]["within_50"]
        drop_o = base_o - row["ORACLE"]["within_50"]
        scored.append((drop_r, drop_o, drop_r - drop_o, row["name"], regime))
    # Average drop across regimes for each twist name.
    by_name: dict[str, list] = {}
    for drop_r, drop_o, specific, name, regime in scored:
        by_name.setdefault(name, []).append((drop_r, drop_o, specific))
    ranking = []
    for name, items in by_name.items():
        mean_r = sum(item[0] for item in items) / len(items)
        mean_o = sum(item[1] for item in items) / len(items)
        ranking.append((mean_r, mean_o, mean_r - mean_o, name))
    ranking.sort(reverse=True)
    if not ranking:
        return "No sensitivity rows."
    top_r, top_o, top_spec, top_name = ranking[0]
    lines = [
        "Ranked by the average drop in RADAR's within-50 ms rate versus the nominal first "
        f"{N_SENS} mornings (positive drop = worse). ORACLE's drop is shown beside it so a harder "
        "world is not mistaken for a broken tool. ORACLE knows W and T_open, so a T_open shift "
        "or a wrong k does not move ORACLE; noise and clock error do.",
        "",
        "| twist | RADAR within-50 drop | ORACLE within-50 drop | RADAR drop beyond ORACLE |",
        "| --- | ---: | ---: | ---: |",
    ]
    for mean_r, mean_o, specific, name in ranking:
        lines.append(
            f"| {name} | {fmt(mean_r, pct=True)} | {fmt(mean_o, pct=True)} | {fmt(specific, pct=True)} |"
        )
    lines.append("")
    lines.append(
        f"The first thing that breaks RADAR's hit rate is **{top_name}** "
        f"(average within-50 drop {fmt(top_r, pct=True)}; ORACLE drop {fmt(top_o, pct=True)}; "
        f"RADAR-specific drop {fmt(top_spec, pct=True)})."
    )
    return "\n".join(lines)


def render_report(payload: dict) -> str:
    lines = [
        "# OMS-queue Monte Carlo",
        "",
        f"Seed `{payload['seed']}`. Main sample {payload['n_main']} mornings per regime per policy. "
        f"Sensitivity sample {payload['n_sens']} mornings per cell. Runtime {payload['runtime_s']:.1f} s.",
        "",
        "Commands:",
        "",
        "```",
        *payload["commands"],
        "```",
        "",
        "Hit percentiles are the day's best `stamp - T_open` over accounts that were accepted, "
        "linear-interpolated, misses excluded. The within-window rates and the all-miss rate use every morning "
        "as the denominator. Rank is `crowd_floor + 22 * (stamp - T_open)`. Rank lost versus ORACLE is "
        "`22 * (policy best delta - oracle best delta)` on mornings both accepted. "
        "Help and hurt compare the noise-free landing of the final plan on the same morning (same clock, same W, no eps); "
        "a change helps when that score improves by more than 1 ms.",
        "",
        "STATIC places 8 scout accounts on waves at -1200, -860, -520 and -180 ms, and 9 key accounts "
        "on a light/medium/heavy ladder at the k=0.27, T=80 priors "
        f"({PRIORS['light']:.1f} / {PRIORS['medium']:.1f} / {PRIORS['heavy']:.1f}), staggered ±20 ms, "
        "four shots 340 ms apart. RADAR starts from that same plan and may pull a key at most 80 ms earlier. "
        "ORACLE aims every account a few milliseconds after the true gate.",
        "",
        "## Curve check",
        "",
        "These are the mornings the policies actually saw. Slope 150 ms before the solved gate should sit in "
        "about 0.2..0.95. On heavy and extreme mornings the slope at the gate itself is the steep end of the ramp.",
        "",
        "| regime | mean T_open | mean W(-300) | mean s* | slope at s*-150 | slope at s* | max slope at s* | mean |knee error| |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for regime in REGIMES:
        audit = payload["regimes"][regime]["audit"]
        lines.append(
            "| {regime} | {t} | {w} | {s} | {b} | {e} | {m} | {k} |".format(
                regime=regime,
                t=fmt(audit["mean_T_open"]),
                w=fmt(audit["mean_W_at_m300"], 0),
                s=fmt(audit["mean_s_star"], 0),
                b=fmt(audit["mean_slope_150ms_before_gate"], 2),
                e=fmt(audit["mean_slope_at_s_star"], 2),
                m=fmt(audit["max_slope_at_s_star"], 2),
                k=fmt(audit["mean_abs_knee_error_ms"], 2),
            )
        )
    lines.append("")
    for regime in REGIMES:
        block = payload["regimes"][regime]
        lines.append(f"## {regime}")
        lines.append("")
        lines.append(policy_table(block))
        lines.append("")
        lines.append(radar_blurb(regime, block))
        lines.append("")
        radar = block["RADAR"]
        lines.append(
            f"13021 refuses in this regime: STATIC {block['STATIC']['n_13021']}, "
            f"RADAR {radar['n_13021']}, ORACLE {block['ORACLE']['n_13021']}. "
            f"Tool exceptions during RADAR decisions: {block.get('tool_exceptions', 0)}."
        )
        if block.get("tool_exception_samples"):
            lines.append("")
            lines.append("Exception samples:")
            for sample in block["tool_exception_samples"]:
                lines.append(f"- `{sample}`")
        lines.append("")

    lines.append("## Where RADAR helps, is neutral, or hurts")
    lines.append("")
    for regime in REGIMES:
        lines.append(f"- {radar_blurb(regime, payload['regimes'][regime])}")
    lines.append("")
    lines.append("## Sensitivity")
    lines.append("")
    lines.append(
        "Each cell is one broken assumption and 3,000 mornings. "
        "`k=...` forces that slope instead of doppler/fit_k. "
        "`lag_median_15` keeps the tool subtracting 9 ms while the true reply lag has median 15 ms. "
        "`eps_30` widens stamp scatter from 19 ms to 30 ms. "
        "`T_open_mean_60` and `T_open_mean_100` move the true gate versus the tool's assumed 80. "
        "`clock_pm_10` widens the morning clock error from ±3.5 ms to ±10 ms. "
        "`scouts_2/4/8` changes how many of the 17 accounts are scouts (8 is nominal)."
    )
    lines.append("")
    lines.append(
        "| twist | regime | RADAR ≤50 | STATIC ≤50 | ORACLE ≤50 | RADAR p50 | RADAR ≤50 minus nominal |"
    )
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
    nominal_small = payload["nominal_small"]
    for row in payload["sensitivity"]:
        base = nominal_small[row["regime"]]["RADAR"]["within_50"]
        lines.append(
            "| {name} | {regime} | {r} | {s} | {o} | {p50} | {d} |".format(
                name=row["name"],
                regime=row["regime"],
                r=fmt(row["RADAR"]["within_50"], pct=True),
                s=fmt(row["STATIC"]["within_50"], pct=True),
                o=fmt(row["ORACLE"]["within_50"], pct=True),
                p50=fmt(row["RADAR"]["p50"]),
                d=fmt(row["RADAR"]["within_50"] - base, pct=True),
            )
        )
    lines.append("")
    lines.append(sensitivity_rank(nominal_small, payload["sensitivity"]))
    lines.append("")
    lines.append("## Gate-edge diagnostic")
    lines.append("")
    gate = payload["gate_diagnostic"]
    lines.append(
        f"Called `gate_on_send_axis` on {gate['n']} simulated mornings (bootstrap {gate['n_boot']}). "
        f"Crashes: {gate['crashes']}. "
        f"Mixed waves: {gate['n_mixed']}. Gap cuts: {gate['n_gap']}. "
        f"No edge: {gate['n_none']}. "
        f"Median sigma when known: {fmt(gate['median_sigma'], 2)}."
    )
    lines.append("")
    lines.append("## Fuzz")
    lines.append("")
    fuzz = payload.get("fuzz")
    if not fuzz:
        lines.append("fuzz.json was not present when this report was written.")
    else:
        lines.append(
            f"Cases run: {fuzz.get('n_cases', '?')}. "
            f"Expected validation rejects: {fuzz.get('expected_rejects', '?')}. "
            f"Findings: {fuzz.get('n_findings', '?')}."
        )
        findings = fuzz.get("findings") or []
        if not findings:
            lines.append("")
            lines.append("No crash and no violated property were recorded.")
        else:
            lines.append("")
            for finding in findings:
                lines.append(
                    f"- `{finding.get('function')}` — {finding.get('kind')}: {finding.get('detail')} "
                    f"Input: `{finding.get('input')}`."
                )
    lines.append("")
    lines.append("## Safety")
    lines.append("")
    lines.append(payload["safety"])
    lines.append("")
    changed = payload.get("changed_files") or []
    if changed:
        lines.append("Byte changes observed in protected paths during this process:")
        for name in changed:
            lines.append(f"- `{name}`")
        lines.append("")
        lines.append(
            "This process does not open those paths for writing. A change in `schedule.py` or "
            "`out/schedule_preview.txt` is consistent with the other engineer rewriting the schedule."
        )
    else:
        lines.append(
            "SHA-256 of estimator.py, denoise.py, gate_edge.py, schedule.py, clock_anchor.py, "
            "test_estimator.py, README.md, and out/schedule_preview.txt was unchanged from the start "
            "of this process to the end."
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def _round(value):
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, 6)
    if isinstance(value, dict):
        return {key: _round(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_round(item) for item in value]
    return value


def gate_diagnostic(n_per: int = 8, n_boot: int = 30) -> dict:
    sigmas = []
    crashes = 0
    n_mixed = 0
    n_gap = 0
    n_none = 0
    n = 0
    world = World()
    for regime_i, regime in enumerate(REGIMES):
        template = get_template(8)
        for i in range(n_per):
            morning = generate_morning(random.Random(mix_seed(regime_i, i, 7)), regime, world)
            noise = make_noise(mix_seed(regime_i, i, 8), world)
            records = fire_records(morning, template, noise)
            n += 1
            try:
                edge = gate_edge.gate_on_send_axis(records, n_boot=n_boot, seed=SEED)
            except Exception:
                crashes += 1
                continue
            where = edge.get("where")
            if where == "mixed":
                n_mixed += 1
            elif where == "gap":
                n_gap += 1
            else:
                n_none += 1
            sigma = edge.get("sigma")
            if isinstance(sigma, (int, float)) and math.isfinite(sigma):
                sigmas.append(float(sigma))
    return {
        "n": n,
        "n_boot": n_boot,
        "crashes": crashes,
        "n_mixed": n_mixed,
        "n_gap": n_gap,
        "n_none": n_none,
        "median_sigma": percentile(sigmas, 50),
    }


def sensitivity_specs() -> list[tuple[str, World, Assumptions]]:
    base_w = World()
    base_a = Assumptions()
    specs = [
        ("k=0.15", base_w, Assumptions(k_override=0.15)),
        ("k=0.27", base_w, Assumptions(k_override=0.27)),
        ("k=0.50", base_w, Assumptions(k_override=0.50)),
        ("k=0.95", base_w, Assumptions(k_override=0.95)),
        ("lag_median_15", World(lag_median=15.0), base_a),
        ("eps_30", World(eps_std=30.0), base_a),
        ("T_open_mean_60", World(T_open_mean=60.0), base_a),
        ("T_open_mean_100", World(T_open_mean=100.0), base_a),
        ("clock_pm_10", World(clock_half_width=10.0), base_a),
        ("scouts_2", base_w, Assumptions(n_scouts=2)),
        ("scouts_4", base_w, Assumptions(n_scouts=4)),
        ("scouts_8", base_w, Assumptions(n_scouts=8)),
    ]
    return specs


def _world_tuple(world: World) -> tuple:
    return (
        world.eps_std,
        world.lag_median,
        world.T_open_mean,
        world.T_open_std,
        world.clock_half_width,
    )


def _assum_tuple(assumptions: Assumptions) -> tuple:
    return (
        assumptions.T,
        assumptions.lag,
        assumptions.k_override,
        assumptions.max_pull,
        assumptions.lb_trigger,
        assumptions.n_scouts,
    )


def _job(payload: tuple):
    tag, regime, regime_i, n, world_t, assum_t, audit, check, prefix = payload
    print(f"start {tag}", file=sys.stderr, flush=True)
    cell = run_cell(
        regime,
        regime_i,
        n,
        World(*world_t),
        Assumptions(*assum_t),
        audit,
        check,
        prefix=prefix,
    )
    print(f"done {tag}", file=sys.stderr, flush=True)
    return tag, cell


def load_fuzz() -> dict | None:
    path = OUT_DIR / "fuzz.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--main-n", type=int, default=N_MAIN)
    parser.add_argument("--sens-n", type=int, default=N_SENS)
    args = parser.parse_args(argv)
    if args.smoke:
        return smoke(args.main_n if args.main_n != N_MAIN else 200)

    started = snapshot()
    t0 = time.perf_counter()
    print("main Monte Carlo", file=sys.stderr, flush=True)
    jobs = []
    base_w = _world_tuple(World())
    base_a = _assum_tuple(Assumptions())
    for regime_i, regime in enumerate(REGIMES):
        jobs.append(
            (
                f"main:{regime}",
                regime,
                regime_i,
                args.main_n,
                base_w,
                base_a,
                True,
                True,
                args.sens_n,
            )
        )
    for name, world, assumptions in sensitivity_specs():
        for regime_i, regime in enumerate(REGIMES):
            jobs.append(
                (
                    f"sens:{name}:{regime}",
                    regime,
                    regime_i,
                    args.sens_n,
                    _world_tuple(world),
                    _assum_tuple(assumptions),
                    False,
                    False,
                    0,
                )
            )
    # Two workers: the command is pinned to CPUs 0 and 1.
    results = {}
    with ProcessPoolExecutor(max_workers=2) as pool:
        for tag, cell in pool.map(_job, jobs):
            results[tag] = cell
    regimes = {}
    nominal_small = {}
    for regime in REGIMES:
        cell = results[f"main:{regime}"]
        nominal_small[regime] = cell.pop("prefix")
        regimes[regime] = cell
    sensitivity = []
    for name, _world, _assumptions in sensitivity_specs():
        for regime in REGIMES:
            cell = results[f"sens:{name}:{regime}"]
            sensitivity.append(
                {
                    "name": name,
                    "regime": regime,
                    "STATIC": cell["STATIC"],
                    "RADAR": cell["RADAR"],
                    "ORACLE": cell["ORACLE"],
                    "tool_exceptions": cell["tool_exceptions"],
                }
            )
    print("gate diagnostic", file=sys.stderr, flush=True)
    gate = gate_diagnostic()
    fuzz = load_fuzz()
    runtime = time.perf_counter() - t0
    commands = [
        "nice -n 19 taskset -c 0,1 python3 -B tools/oms-radar/sim/test_fuzz.py",
        "nice -n 19 taskset -c 0,1 python3 -B tools/oms-radar/sim/stress.py",
    ]
    ended = snapshot()
    changed_files = [name for name, digest in ended.items() if started.get(name) != digest]
    safety = (
        "No existing file was modified by this process. Nothing contacted a network host. "
        "No socket was opened. scripts/fire-tmux.sh, scripts/live-fire.sh, scripts/oms-clock.py, "
        "scripts/oms-history.py, scripts/gate-sensor.py, scripts/preflight.sh, scripts/draft-fire/, "
        "and the sarkhati-fire-engine binaries were not run. .env, /root/accts, token caches, and "
        ".mcp_token were not read. The simulator and the stress loop are stdlib Python only."
    )
    payload = {
        "seed": SEED,
        "n_main": args.main_n,
        "n_sens": args.sens_n,
        "runtime_s": runtime,
        "commands": commands,
        "priors": PRIORS,
        "regimes": regimes,
        "nominal_small": nominal_small,
        "sensitivity": sensitivity,
        "gate_diagnostic": gate,
        "fuzz": fuzz,
        "changed_files": changed_files,
        "safety": safety,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "stress.json").write_text(
        json.dumps(_round(payload), indent=2) + "\n",
        encoding="utf-8",
    )
    report = render_report(payload)
    (OUT_DIR / "STRESS_REPORT.md").write_text(report, encoding="utf-8")
    print(f"wrote report in {runtime:.1f}s", file=sys.stderr, flush=True)
    return 0


def smoke(n: int) -> int:
    t0 = time.perf_counter()
    world = World()
    assumptions = Assumptions()
    for regime_i, regime in enumerate(REGIMES):
        cell = run_cell(regime, regime_i, n, world, assumptions, collect_audit=True, check_first=True)
        audit = cell["audit"]
        print(
            f"{regime} T={audit['mean_T_open']:.1f} W300={audit['mean_W_at_m300']:.1f} "
            f"s*={audit['mean_s_star']:.1f} slope_band={audit['mean_slope_150ms_before_gate']:.2f} "
            f"slope_end={audit['mean_slope_at_s_star']:.2f} knee_err={audit['mean_abs_knee_error_ms']:.3f}"
        )
        for name in ("STATIC", "RADAR", "ORACLE"):
            row = cell[name]
            print(
                f"  {name:7} p50={row['p50']} ≤50={row['within_50']:.3f} "
                f"miss={row['all_miss']:.3f} rank={row['mean_rank']} lost={row['mean_rank_lost']} "
                f"13021={row['n_13021']}"
            )
        radar = cell["RADAR"]
        print(
            f"  radar changed={radar['frac_changed']:.3f} help={radar['frac_helped']:.3f} "
            f"hurt={radar['frac_hurt']:.3f} scout_first={radar['frac_scout_before_first_decision']:.3f} "
            f"silent={radar['mean_silent_frac']} reasons={radar['reasons']} "
            f"exc={cell['tool_exceptions']}"
        )
    # Derivative spot-check on 30 extra mornings per regime.
    for regime_i, regime in enumerate(REGIMES):
        for i in range(30):
            morning = generate_morning(random.Random(mix_seed(regime_i, 10_000 + i, 1)), regime, world)
            check_curve(morning)
    print(f"smoke {n} in {time.perf_counter() - t0:.2f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
