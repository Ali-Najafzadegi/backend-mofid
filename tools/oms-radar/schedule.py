"""Key-first scout / key / insurance layout. Does not touch fire-plan.conf.

Seventeen accounts (A1..A17). Times are broker-clock milliseconds relative
to 08:45:00.000. The KEY is placed first, on a symmetric ladder around
``target_release``:

    key_i = target_release - bias_early_ms + offset_i

``offset_i`` is evenly spaced over ``[-spread_ms, +spread_ms]`` (default
half-width 60 ms, so 17 accounts step by 7.5 ms). A positive
``bias_early_ms`` shifts the whole ladder earlier.

Scouts are derived backwards from the key, ``scout = key - spacing * m``,
with ``m`` in {1, 2}:

* m=2 early scout: shot 1 is the scout, shot 2 is a second probe at
  ``key - spacing``, shot 3 is the key.
* m=1 near scout: shot 1 is the scout, shot 2 is the key.

Accounts alternate between those depths. ``m2_fraction`` (default 0.5) is
the share on m=2, rounded half up, so 17 accounts at 0.5 yield 9 early and
8 near and the row order is m=2, m=1, m=2, ...

Insurance is ``key + spacing``. A further shot at ``key + 2*spacing`` is
sent only when it still falls inside the 1120 ms window that starts at the
account's first shot. Anything outside that window is kept on the row and
marked not sent. Consecutive sent shots are one ``spacing`` apart (default
340 ms), which satisfies the 300 ms same-account rule. At most four shots
are sent (0 / 340 / 680 / 1020).

Multi-target mode takes ``(target_release, weight)`` groups and splits the
accounts by weight (largest remainder; equal fractional parts go to the
earlier group). Each group has its own ladder. A single target is the
default.

Local clock = broker clock minus ``offset_ms``. This module does not
measure the broker clock and does not write anywhere except
``tools/oms-radar/out/``.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Optional, Sequence

RULE_MS = 300.0
GATE_TOD_MS = 8 * 3_600_000 + 45 * 60_000
BURST_SHOTS = 4
WINDOW_MS = 1120.0
DEFAULT_SPACING = 340.0
DEFAULT_SPREAD = 60.0
DEFAULT_M2_FRACTION = 0.5

MODULE_DIR = Path(__file__).resolve().parent
OUT_DIR = MODULE_DIR / "out"
PREVIEW_PATH = OUT_DIR / "schedule_preview.txt"

__all__ = ("make_schedule", "render_schedule", "write_preview")


def _ladder_offsets(n: int, spread_ms: float) -> list[float]:
    """n offsets evenly spaced over [-spread, +spread]. One account sits at 0."""
    if n <= 0:
        return []
    if n == 1 or spread_ms == 0:
        return [0.0] * max(n, 0)
    last = n - 1
    return [(-spread_ms + (2.0 * spread_ms) * i / last) for i in range(n)]


def _count_m2(n: int, fraction: float) -> int:
    """How many accounts use the early scout (m=2).

    Half-up rounding makes ``0.5 * 17`` equal 9, which alternates from A1.
    A fraction strictly between 0 and 1 keeps both depths when n >= 2.
    """
    if fraction <= 0.0:
        return 0
    if fraction >= 1.0:
        return n
    n_m2 = int(math.floor(n * fraction + 0.5))
    if n >= 2:
        n_m2 = min(max(n_m2, 1), n - 1)
    return min(max(n_m2, 0), n)


def _assign_depths(n: int, m2_fraction: float) -> list[int]:
    """Spread m=2 across the accounts. Default 0.5 alternates 2,1,2,1,..."""
    n_m2 = _count_m2(n, m2_fraction)
    if n_m2 <= 0:
        return [1] * n
    if n_m2 >= n:
        return [2] * n
    depths: list[int] = []
    err = -n // 2
    for _ in range(n):
        err += n_m2
        if err >= 0:
            depths.append(2)
            err -= n
        else:
            depths.append(1)
    return depths


def _allocate_counts(n: int, weights: Sequence[float]) -> list[int]:
    """Largest-remainder split. Counts are non-negative and sum to n.

    Equal fractional parts give the extra account to the earlier group.
    """
    if n < 1:
        raise ValueError("n_accounts must be >= 1")
    if not weights:
        raise ValueError("targets must not be empty")
    if any(w < 0 for w in weights):
        raise ValueError("weights must be >= 0")
    total = float(sum(weights))
    if total <= 0:
        raise ValueError("weights must sum to a positive number")
    raw = [n * float(w) / total for w in weights]
    floors = [int(math.floor(x)) for x in raw]
    leftover = n - sum(floors)
    order = sorted(range(len(weights)), key=lambda i: (-(raw[i] - floors[i]), i))
    counts = floors[:]
    for i in range(leftover):
        counts[order[i]] += 1
    return counts


def _normalize_groups(targets: Sequence) -> list[tuple[float, float]]:
    if isinstance(targets, (str, bytes)):
        raise ValueError("targets must be a list of (target_release, weight) pairs")
    groups: list[tuple[float, float]] = []
    for item in targets:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            raise ValueError("each target must be a (target_release, weight) pair")
        if len(item) < 2:
            raise ValueError("each target must be a (target_release, weight) pair")
        weight = float(item[1])
        if weight < 0:
            raise ValueError("weights must be >= 0")
        groups.append((float(item[0]), weight))
    if not groups:
        raise ValueError("targets must not be empty")
    if sum(weight for _, weight in groups) <= 0:
        raise ValueError("weights must sum to a positive number")
    return groups


def _place_key(center: float, offset: float, spread_ms: float) -> float:
    """Round to 0.001 ms, but never leave [center-spread, center+spread]."""
    lo = center - spread_ms
    hi = center + spread_ms
    snapped = round(center + offset, 3)
    if lo - 1e-9 <= snapped <= hi + 1e-9:
        return snapped
    exact = center + offset
    if exact < lo:
        return lo
    if exact > hi:
        return hi
    return exact


def _build_shots(key: float, m: int, spacing: float) -> list[dict]:
    """Scout, optional probe, key, insurance, and the further insurance shot."""
    scout = round(key - m * spacing, 3)
    specs: list[tuple[str, float]] = [("scout", scout)]
    if m == 2:
        specs.append(("probe", round(key - spacing, 3)))
    specs.append(("key", round(key, 3)))
    specs.append(("ins", round(key + spacing, 3)))
    specs.append(("ins2", round(key + 2.0 * spacing, 3)))
    shots: list[dict] = []
    for role, ms in specs:
        delta = ms - scout
        sent = -1e-6 <= delta <= WINDOW_MS + 1e-6
        shots.append({"role": role, "ms": ms, "sent": sent})
    key_shot = next(shot for shot in shots if shot["role"] == "key")
    if not key_shot["sent"]:
        raise ValueError(
            f"key is {key_shot['ms'] - scout:.1f} ms after the scout, "
            f"outside the {WINDOW_MS:.0f} ms window"
        )
    sent_ms = [shot["ms"] for shot in shots if shot["sent"]]
    for left, right in zip(sent_ms, sent_ms[1:]):
        if right - left < RULE_MS - 1e-6:
            raise ValueError("300 ms rule violated")
    if len(sent_ms) > BURST_SHOTS:
        raise ValueError(f"more than {BURST_SHOTS} shots in the window")
    return shots


def _shot(shots: list[dict], role: str) -> dict:
    return next(shot for shot in shots if shot["role"] == role)


def _build_row(
    account_no: int,
    *,
    target: float,
    weight: float,
    cohort: int,
    offset: float,
    m: int,
    spread_ms: float,
    bias_early_ms: float,
    spacing: float,
    min_interval: float,
    m2_fraction: float,
) -> dict:
    center = float(target) - float(bias_early_ms)
    key = _place_key(center, offset, spread_ms)
    shots = _build_shots(key, m, spacing)
    scout = _shot(shots, "scout")
    key_shot = _shot(shots, "key")
    ins = _shot(shots, "ins")
    ins2 = _shot(shots, "ins2")
    probe = next((shot for shot in shots if shot["role"] == "probe"), None)
    return {
        "account": f"A{account_no}",
        "group": "early" if m == 2 else "near",
        "m": m,
        "scout_ms": scout["ms"],
        "probe_ms": None if probe is None else probe["ms"],
        "probe_sent": False if probe is None else probe["sent"],
        "key_ms": key_shot["ms"],
        "ins_ms": ins["ms"],
        "ins_sent": ins["sent"],
        "ins2_ms": ins2["ms"],
        "ins2_sent": ins2["sent"],
        "key_idx": m,
        "miss_ms": round(key_shot["ms"] - float(target), 3),
        "ins_in_window": ins["sent"],
        "target_release": float(target),
        "weight": float(weight),
        "cohort": cohort,
        "spacing": float(spacing),
        "min_interval": float(min_interval),
        "spread_ms": float(spread_ms),
        "bias_early_ms": float(bias_early_ms),
        "m2_fraction": float(m2_fraction),
        "shots": shots,
    }


def make_schedule(
    n_accounts: int = 17,
    target_release: float = -545.0,
    spacing: float = DEFAULT_SPACING,
    min_interval: float = 320.0,
    spread_ms: float = DEFAULT_SPREAD,
    bias_early_ms: float = 0.0,
    m2_fraction: float = DEFAULT_M2_FRACTION,
    targets: Optional[Sequence] = None,
) -> list[dict]:
    """One row per account. Keys first, then scouts and insurance.

    ``targets``, when given, is a list of ``(target_release, weight)``
    groups and replaces the single ``target_release``. Positional
    arguments stay compatible with the previous signature.
    """
    if n_accounts < 1:
        raise ValueError("n_accounts must be >= 1")
    if spacing < RULE_MS or min_interval < RULE_MS:
        raise ValueError("300 ms rule: spacing and min_interval must be at least 300 ms")
    if spacing + 1e-9 < min_interval:
        raise ValueError("spacing must be at least min_interval")
    if spread_ms < 0:
        raise ValueError("spread_ms must be >= 0")
    if not 0.0 <= m2_fraction <= 1.0:
        raise ValueError("m2_fraction must be between 0 and 1")
    spacing = round(float(spacing), 3)
    if targets is None:
        groups = [(float(target_release), 1.0)]
    else:
        groups = _normalize_groups(targets)
    counts = _allocate_counts(n_accounts, [weight for _, weight in groups])
    rows: list[dict] = []
    account_no = 1
    for cohort, ((target, weight), count) in enumerate(zip(groups, counts)):
        if count <= 0:
            continue
        offsets = _ladder_offsets(count, float(spread_ms))
        depths = _assign_depths(count, m2_fraction)
        for offset, m in zip(offsets, depths):
            rows.append(
                _build_row(
                    account_no,
                    target=target,
                    weight=weight,
                    cohort=cohort,
                    offset=offset,
                    m=m,
                    spread_ms=float(spread_ms),
                    bias_early_ms=float(bias_early_ms),
                    spacing=spacing,
                    min_interval=float(min_interval),
                    m2_fraction=float(m2_fraction),
                )
            )
            account_no += 1
    return rows


def _tod(ms_from_midnight: float) -> str:
    ticks = int(round(ms_from_midnight))
    if ticks < 0:
        raise ValueError("time of day went before midnight")
    whole, milli = divmod(ticks, 1000)
    hour, rem = divmod(whole, 3600)
    minute, second = divmod(rem, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}.{milli:03d}"


def _broker_tod(broker_ms: float) -> str:
    return _tod(GATE_TOD_MS + broker_ms)


def _local_tod(broker_ms: float, offset_ms: float) -> str:
    return _tod(GATE_TOD_MS + broker_ms - offset_ms)


def _fmt_header_num(value: float) -> str:
    rounded = round(float(value), 3)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    text = f"{rounded:.3f}".rstrip("0").rstrip(".")
    return text


def _ms_cell(value: Optional[float], width: int) -> str:
    if value is None:
        return f"{'-':>{width}}"
    return f"{value:{width}.1f}"


def _yn(flag: bool) -> str:
    return "Y" if flag else "N"


def _render_block(rows: list[dict], offset_ms: float) -> str:
    target = rows[0]["target_release"]
    lines = [
        (
            f"# target_release={_fmt_header_num(target)}  "
            f"weight={_fmt_header_num(rows[0]['weight'])}  "
            f"spacing={_fmt_header_num(rows[0]['spacing'])}  "
            f"min_interval={_fmt_header_num(rows[0]['min_interval'])}  "
            f"spread_ms={_fmt_header_num(rows[0]['spread_ms'])}  "
            f"bias_early_ms={_fmt_header_num(rows[0]['bias_early_ms'])}  "
            f"m2_fraction={rows[0]['m2_fraction']:.2f}  "
            f"offset_ms={offset_ms:.1f}  n={len(rows)}"
        ),
        "# local = broker - offset. Gate is 08:45:00.000. Candidate only; not fire-plan.conf.",
        "# KEY ladder is centered on the target. Scout = key - spacing*m (m=2 early, m=1 near).",
        "# Insurance = key+spacing. ins2 = key+2*spacing is sent only inside the 1120 ms window.",
        "# 300 ms rule: every sent gap is >= 300. i1/i2 mark whether that insurance shot is sent.",
        (
            f"{'acct':<4} {'group':<5} {'m':>1} "
            f"{'scout_ms':>9} {'probe_ms':>9} {'key_ms':>8} {'ins_ms':>8} {'i1':>2} "
            f"{'ins2_ms':>8} {'i2':>2} {'k#':>2} {'miss':>7} "
            f"{'scout_broker':>12} {'scout_local':>12} "
            f"{'key_broker':>12} {'key_local':>12} "
            f"{'ins_broker':>12} {'ins_local':>12}"
        ),
    ]
    for row in rows:
        lines.append(
            f"{row['account']:<4} {row['group']:<5} {row['m']:1d} "
            f"{_ms_cell(row['scout_ms'], 9)} {_ms_cell(row['probe_ms'], 9)} "
            f"{_ms_cell(row['key_ms'], 8)} {_ms_cell(row['ins_ms'], 8)} {_yn(row['ins_sent']):>2} "
            f"{_ms_cell(row['ins2_ms'], 8)} {_yn(row['ins2_sent']):>2} "
            f"{row['key_idx']:2d} {row['miss_ms']:7.1f} "
            f"{_broker_tod(row['scout_ms']):>12} {_local_tod(row['scout_ms'], offset_ms):>12} "
            f"{_broker_tod(row['key_ms']):>12} {_local_tod(row['key_ms'], offset_ms):>12} "
            f"{_broker_tod(row['ins_ms']):>12} {_local_tod(row['ins_ms'], offset_ms):>12}"
        )
    return "\n".join(lines)


def render_schedule(rows: list[dict], offset_ms: float = 0.0) -> str:
    """One block per target group. Empty input returns an empty string."""
    if not rows:
        return ""
    cohorts: list[int] = []
    for row in rows:
        cohort = int(row.get("cohort", 0))
        if cohort not in cohorts:
            cohorts.append(cohort)
    blocks = [
        _render_block([row for row in rows if int(row.get("cohort", 0)) == cohort], offset_ms)
        for cohort in cohorts
    ]
    return "\n\n".join(blocks)


def _preview_text(
    *,
    targets: Optional[Sequence[float]],
    groups: Optional[Sequence],
    offset_ms: float,
    n_accounts: int,
    spacing: float,
    min_interval: float,
    spread_ms: float,
    bias_early_ms: float,
    m2_fraction: float,
) -> str:
    lines = [
        "OMS-radar candidate schedule",
        "This file is a preview. It is not fire-plan.conf and it is not loaded by the engine.",
        "No live broker clock was measured. offset_ms below is the caller's assumption.",
        "Keys are placed first on a symmetric ladder around each target (half-width spread_ms).",
        "Scout = key - spacing*m, m in {1, 2}. Default half the accounts (half-up) use m=2.",
        "m=2: early scout, probe at key-spacing, key is shot 3. m=1: near scout, key is shot 2.",
        "Insurance is key+spacing. key+2*spacing is sent only inside the 1120 ms window.",
        "Sent gaps are >= 300 ms. Candidate only; not fire-plan.conf.",
        "",
    ]
    if groups is not None:
        described = ", ".join(
            f"{_fmt_header_num(float(item[0]))} w={_fmt_header_num(float(item[1]))}"
            for item in groups
        )
        lines.append(f"## multi-target groups ({described})")
        rows = make_schedule(
            n_accounts=n_accounts,
            spacing=spacing,
            min_interval=min_interval,
            spread_ms=spread_ms,
            bias_early_ms=bias_early_ms,
            m2_fraction=m2_fraction,
            targets=groups,
        )
        lines.append(render_schedule(rows, offset_ms=offset_ms))
        lines.append("")
    elif targets is not None:
        for target in targets:
            lines.append(f"## single target_release={_fmt_header_num(float(target))}")
            rows = make_schedule(
                n_accounts=n_accounts,
                target_release=float(target),
                spacing=spacing,
                min_interval=min_interval,
                spread_ms=spread_ms,
                bias_early_ms=bias_early_ms,
                m2_fraction=m2_fraction,
            )
            lines.append(render_schedule(rows, offset_ms=offset_ms))
            lines.append("")
    else:
        lines.append("## single target_release=-545")
        rows = make_schedule(
            n_accounts=n_accounts,
            target_release=-545.0,
            spacing=spacing,
            min_interval=min_interval,
            spread_ms=spread_ms,
            bias_early_ms=bias_early_ms,
            m2_fraction=m2_fraction,
        )
        lines.append(render_schedule(rows, offset_ms=offset_ms))
        lines.append("")
        default_groups = ((-280.0, 1.0), (-420.0, 1.0), (-545.0, 1.0))
        described = ", ".join(
            f"{_fmt_header_num(target)} w={_fmt_header_num(weight)}"
            for target, weight in default_groups
        )
        lines.append(f"## multi-target groups ({described})")
        rows = make_schedule(
            n_accounts=n_accounts,
            spacing=spacing,
            min_interval=min_interval,
            spread_ms=spread_ms,
            bias_early_ms=bias_early_ms,
            m2_fraction=m2_fraction,
            targets=default_groups,
        )
        lines.append(render_schedule(rows, offset_ms=offset_ms))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _checked_out_path(path: Path) -> Path:
    """Absolute path of a file inside tools/oms-radar/out, or ValueError.

    The check is on the resolved path, so ``..`` and symlinks cannot escape.
    Nothing is created here.
    """
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    resolved = candidate.resolve()
    out = OUT_DIR.resolve()
    if resolved == out or out not in resolved.parents:
        raise ValueError(f"refusing to write outside tools/oms-radar/out: {path}")
    if resolved.is_dir():
        raise ValueError(f"refusing to write a directory: {path}")
    return resolved


def write_preview(
    path: Path = PREVIEW_PATH,
    targets: Optional[tuple[float, ...]] = None,
    offset_ms: float = 0.0,
    groups: Optional[Sequence] = None,
    n_accounts: int = 17,
    spacing: float = DEFAULT_SPACING,
    min_interval: float = 320.0,
    spread_ms: float = DEFAULT_SPREAD,
    bias_early_ms: float = 0.0,
    m2_fraction: float = DEFAULT_M2_FRACTION,
) -> str:
    """Write a candidate preview under tools/oms-radar/out and return the text.

    The default file holds the single target -545 and the equal-weight
    groups -280 / -420 / -545. ``targets`` still means one single-target
    block per number. ``groups`` is a list of ``(target_release, weight)``.
    Raises ValueError if ``path`` resolves outside tools/oms-radar/out.
    """
    if targets is not None and groups is not None:
        raise ValueError("pass targets or groups, not both")
    destination = _checked_out_path(Path(path))
    text = _preview_text(
        targets=targets,
        groups=groups,
        offset_ms=offset_ms,
        n_accounts=n_accounts,
        spacing=spacing,
        min_interval=min_interval,
        spread_ms=spread_ms,
        bias_early_ms=bias_early_ms,
        m2_fraction=m2_fraction,
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding="utf-8")
    return text


def _self_test() -> None:
    text = write_preview()
    rows = make_schedule(target_release=-545.0)
    close = [row for row in rows if abs(row["key_ms"] - (-545.0)) <= 60.0 + 1e-9]
    assert len(rows) == 17
    assert len(close) >= 15, len(close)
    assert {row["m"] for row in rows} == {1, 2}
    for row in rows:
        sent = [shot["ms"] for shot in row["shots"] if shot["sent"]]
        assert sent[0] == row["scout_ms"]
        for left, right in zip(sent, sent[1:]):
            assert right - left >= RULE_MS - 1e-6
            assert right - sent[0] <= WINDOW_MS + 1e-6
    grouped = make_schedule(targets=[(-280.0, 1.0), (-420.0, 1.0), (-545.0, 1.0)])
    assert len(grouped) == 17
    print(text, end="")
    print(
        f"check n=17 within60={len(close)} "
        f"key_span={rows[0]['key_ms']:.1f}..{rows[-1]['key_ms']:.1f}"
    )


if __name__ == "__main__":
    _self_test()
