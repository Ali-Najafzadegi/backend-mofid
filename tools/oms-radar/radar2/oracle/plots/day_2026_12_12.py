#!/usr/bin/env python3
"""2026-12-12 Khotoseh morning: send-time wave and accept ranks.

X on panel 1 is sent_gate_ms. Y is the broker time of that shot:
sent_gate_ms + rt_ms for class 11000 (the response; the book was still
closed), create_gate_ms for class ok. Nothing is subtracted from a reject
round trip. The accept HTTP lag is not used.

Panel 2 is create_gate_ms versus rank for class ok. The line stops at the
earliest stamp.

    PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 \\
        python3 tools/oms-radar/radar2/oracle/plots/day_2026_12_12.py
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[5]
sys.path.insert(0, str(REPO / "tools" / "mcp-logs"))

import readers  # noqa: E402

DAY = "2026-12-12"
SYMBOL = "ختوسعه"
OWNER_MS = 80.0
TAIL_MS = 9.0

OUT_DIR = REPO / "tools" / "oms-radar" / "out" / "radar2" / "paper" / "oracle" / "plots"
PNG = OUT_DIR / "day_2026_12_12.png"
MD = OUT_DIR / "day_2026_12_12.md"

C_11000 = "#d55e00"
C_OK = "#0072b2"
C_JOIN = "#222222"
C_TAIL0 = "#cc79a7"
C_TAIL9 = "#009e73"
C_BEST = "#e69f00"


def _num(row: dict, key: str) -> float:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SystemExit(f"missing {key} for class {row.get('class')}")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise SystemExit(f"bad {key}")
    return number


def fmt_ms(value: float) -> str:
    text = f"{value:.3f}"
    if value > 0:
        return "+" + text
    return text


def load_wave() -> list[dict]:
    rows = [
        r
        for r in readers.shot_params(since=DAY, until=DAY)
        if r.get("symbol") == SYMBOL
    ]
    wave = []
    for row in rows:
        kind = str(row.get("class") or "").strip()
        if kind not in ("11000", "ok"):
            continue
        send = _num(row, "sent_gate_ms")
        shot = int(round(_num(row, "shot")))
        if kind == "11000":
            rt = _num(row, "rt_ms")
            wave.append(
                {"class": kind, "send": send, "y": send + rt, "shot": shot, "rank": None}
            )
        else:
            wave.append(
                {
                    "class": kind,
                    "send": send,
                    "y": _num(row, "create_gate_ms"),
                    "shot": shot,
                    "rank": _num(row, "rank"),
                }
            )
    if not wave:
        raise SystemExit("no 11000 or ok shots")
    wave.sort(key=lambda p: (p["send"], p["shot"]))
    return wave


def _send_at(send_l: float, y_l: float, send_r: float, y_r: float, target: float) -> float:
    span_s = send_r - send_l
    span_y = y_r - y_l
    if span_s <= 0.0 or span_y <= 0.0:
        raise SystemExit("gap line is not increasing")
    return send_l + (target - y_l) * span_s / span_y


def boundary(wave: list[dict]) -> dict:
    rej = [p for p in wave if p["class"] == "11000"]
    ok = [p for p in wave if p["class"] == "ok"]
    if not rej or not ok:
        raise SystemExit("need both 11000 and ok")
    last = max(rej, key=lambda p: (p["send"], p["shot"]))
    first = min(ok, key=lambda p: (p["send"], p["shot"]))
    send_l = last["send"]
    send_r = first["send"]
    resp = last["y"]
    stamp = first["y"]
    send80_0 = _send_at(send_l, resp, send_r, stamp, OWNER_MS)
    send80_9 = _send_at(send_l, resp - TAIL_MS, send_r, stamp, OWNER_MS)
    best = min(ok, key=lambda p: (p["rank"], p["y"], p["send"]))
    ranked = sorted(ok, key=lambda p: (p["y"], p["send"], p["shot"]))
    expect = {
        "last send": (send_l, -296.668),
        "last response": (resp, 75.332),
        "first send": (send_r, -209.486),
        "first stamp": (stamp, 252.057),
        "tail 0": (send80_0, -294.365),
        "tail 9": (send80_9, -290.252),
    }
    for name, (got, exp) in expect.items():
        if f"{got:.3f}" != f"{exp:.3f}":
            raise SystemExit(f"{name} is {got:.3f}, expected {exp:.3f}")
    if int(round(first["rank"])) != 7236 or int(round(best["rank"])) != 7236:
        raise SystemExit("best rank is not 7236")
    if abs(best["y"] - stamp) > 5e-4 or abs(ranked[0]["y"] - stamp) > 5e-4:
        raise SystemExit("earliest stamp is not the marked accept")
    return {
        "last": last,
        "first": first,
        "send_l": send_l,
        "send_r": send_r,
        "resp": resp,
        "stamp": stamp,
        "send80_0": send80_0,
        "send80_9": send80_9,
        "best": best,
        "ranked": ranked,
    }


def _segment_color(left: dict, right: dict) -> str:
    if left["class"] == right["class"] == "11000":
        return C_11000
    if left["class"] == right["class"] == "ok":
        return C_OK
    return C_JOIN


# Zoom window around the empty send gap. The inset sits in the empty
# upper-left of panel 1; this rectangle marks the same window on the wave.
ZOOM_XLIM = (-385.0, -150.0)
ZOOM_YLIM = (-70.0, 420.0)
_BOX = {"boxstyle": "round,pad=0.28", "fc": "white", "ec": "#bbbbbb"}


def _gap_lines(ax, ctx: dict) -> None:
    ax.plot(
        [ctx["send_l"], ctx["send_r"]],
        [ctx["resp"], ctx["stamp"]],
        color=C_TAIL0,
        lw=2.15,
        ls=(0, (6, 3.2)),
        zorder=3,
    )
    ax.plot(
        [ctx["send_l"], ctx["send_r"]],
        [ctx["resp"] - TAIL_MS, ctx["stamp"]],
        color=C_TAIL9,
        lw=2.15,
        ls=(0, (1.6, 2.0)),
        zorder=3,
    )
    ax.axhline(OWNER_MS, color="#111111", lw=1.2, zorder=1)


def _big_marks(ax, ctx: dict) -> None:
    for point, color in ((ctx["last"], C_11000), (ctx["first"], C_OK)):
        ax.scatter(
            [point["send"]],
            [point["y"]],
            s=170,
            c=color,
            edgecolors="#111111",
            linewidths=1.2,
            zorder=6,
        )


def _x_ticks(ax, ctx: dict, y0: float, y1: float) -> None:
    """Two vertical ticks on the x axis, at the +80 crossings."""
    for x, color in ((ctx["send80_0"], C_TAIL0), (ctx["send80_9"], C_TAIL9)):
        ax.plot(
            [x, x],
            [y0, y1],
            color=color,
            lw=2.6,
            solid_capstyle="butt",
            clip_on=True,
            zorder=7,
        )


def draw_wave(ax, wave: list[dict], ctx: dict) -> None:
    for left, right in zip(wave, wave[1:]):
        ax.plot(
            [left["send"], right["send"]],
            [left["y"], right["y"]],
            color=_segment_color(left, right),
            lw=1.75,
            zorder=2,
            solid_capstyle="round",
        )
    for kind, color in (("11000", C_11000), ("ok", C_OK)):
        pts = [p for p in wave if p["class"] == kind]
        ax.scatter(
            [p["send"] for p in pts],
            [p["y"] for p in pts],
            s=50,
            c=color,
            edgecolors="white",
            linewidths=0.6,
            zorder=4,
        )
    _gap_lines(ax, ctx)
    _big_marks(ax, ctx)


def _legend(ax) -> None:
    from matplotlib.lines import Line2D

    handles = [
        Line2D(
            [0], [0], color=C_11000, marker="o", markerfacecolor=C_11000,
            markeredgecolor="white", lw=1.8, markersize=8,
            label="11000 response (sent + rt)",
        ),
        Line2D(
            [0], [0], color=C_OK, marker="o", markerfacecolor=C_OK,
            markeredgecolor="white", lw=1.8, markersize=8,
            label="ok create stamp",
        ),
        Line2D([0], [0], color=C_TAIL0, lw=2.1, ls=(0, (6, 3.2)), label="gap line, tail 0"),
        Line2D([0], [0], color=C_TAIL9, lw=2.1, ls=(0, (1.6, 2.0)), label="gap line, tail 9"),
    ]
    ax.legend(
        handles=handles,
        loc="lower right",
        fontsize=13,
        frameon=True,
        facecolor="white",
        edgecolor="#cccccc",
    )


def _zoom_notes(ax, ctx: dict) -> None:
    rank = int(round(ctx["first"]["rank"]))
    ax.annotate(
        f"last reject\nsend {fmt_ms(ctx['send_l'])}\nresponse {fmt_ms(ctx['resp'])}",
        xy=(ctx["send_l"], ctx["resp"]),
        xytext=(-378, 405),
        textcoords="data",
        fontsize=13,
        ha="left",
        va="top",
        color="#111111",
        arrowprops={"arrowstyle": "->", "color": "#333333", "lw": 1.0},
        bbox=_BOX,
        annotation_clip=True,
        zorder=8,
    )
    ax.annotate(
        (
            f"first accept\nsend {fmt_ms(ctx['send_r'])}\n"
            f"stamp {fmt_ms(ctx['stamp'])}\nrank {rank}"
        ),
        xy=(ctx["send_r"], ctx["stamp"]),
        xytext=(-300, 405),
        textcoords="data",
        fontsize=13,
        ha="left",
        va="top",
        color="#111111",
        arrowprops={"arrowstyle": "->", "color": "#333333", "lw": 1.0},
        bbox=_BOX,
        annotation_clip=True,
        zorder=8,
    )
    ax.annotate(
        f"{fmt_ms(ctx['send80_0'])} (tail 0)",
        xy=(ctx["send80_0"], ZOOM_YLIM[0] + 18),
        xytext=(-268, 28),
        textcoords="data",
        fontsize=13,
        ha="left",
        va="center",
        color=C_TAIL0,
        arrowprops={"arrowstyle": "->", "color": C_TAIL0, "lw": 1.0},
        bbox=_BOX,
        annotation_clip=True,
        zorder=8,
    )
    ax.annotate(
        f"{fmt_ms(ctx['send80_9'])} (tail 9)",
        xy=(ctx["send80_9"], ZOOM_YLIM[0] + 18),
        xytext=(-268, -28),
        textcoords="data",
        fontsize=13,
        ha="left",
        va="center",
        color=C_TAIL9,
        arrowprops={"arrowstyle": "->", "color": C_TAIL9, "lw": 1.0},
        bbox=_BOX,
        annotation_clip=True,
        zorder=8,
    )
    ax.text(
        -158,
        OWNER_MS + 6,
        "OMS 08:45:00.080",
        ha="right",
        va="bottom",
        fontsize=13,
        color="#111111",
        zorder=8,
    )


def draw(wave: list[dict], ctx: dict) -> None:
    import matplotlib
    from matplotlib.patches import Rectangle

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update(
        {
            "font.size": 13,
            "axes.titlesize": 15,
            "axes.labelsize": 14,
            "xtick.labelsize": 13,
            "ytick.labelsize": 13,
            "legend.fontsize": 13,
            "figure.titlesize": 18,
            "axes.unicode_minus": False,
            "axes.facecolor": "white",
            "figure.facecolor": "white",
            "savefig.facecolor": "white",
            "axes.edgecolor": "#222222",
            "text.color": "#111111",
            "axes.labelcolor": "#111111",
            "xtick.color": "#111111",
            "ytick.color": "#111111",
            "axes.titlecolor": "#111111",
        }
    )
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(16.6, 15.4))
    fig.suptitle("2026-12-12 Khotoseh day 1", fontsize=18)

    draw_wave(ax1, wave, ctx)
    ax1.set_title("Send-time wave", loc="left", fontsize=15, pad=8)
    ax1.set_xlabel("sent_gate_ms (ms from 08:45:00, negative is earlier)")
    ax1.set_ylabel("broker event time (ms from 08:45:00)")
    ax1.grid(True, color="#e5e5e5", lw=0.8, zorder=0)
    ax1.margins(x=0.03, y=0.06)
    xlim = ax1.get_xlim()
    ylim = ax1.get_ylim()
    _x_ticks(ax1, ctx, ylim[0], ylim[0] + 0.035 * (ylim[1] - ylim[0]))
    ax1.add_patch(
        Rectangle(
            (ZOOM_XLIM[0], ZOOM_YLIM[0]),
            ZOOM_XLIM[1] - ZOOM_XLIM[0],
            ZOOM_YLIM[1] - ZOOM_YLIM[0],
            fill=False,
            edgecolor="#555555",
            lw=1.05,
            zorder=5,
        )
    )
    ax1.set_xlim(xlim)
    ax1.set_ylim(ylim)
    _legend(ax1)
    ax1.text(
        0.985,
        OWNER_MS + 12,
        "OMS 08:45:00.080\n+80 send -294.365 (tail 0)\n+80 send -290.252 (tail 9)",
        transform=ax1.get_yaxis_transform(),
        ha="right",
        va="bottom",
        fontsize=13,
        color="#111111",
        zorder=6,
        bbox={"boxstyle": "round,pad=0.28", "fc": "white", "ec": "#dddddd"},
    )

    # Upper-left of the wave is empty: rejects there have a negative response.
    axins = ax1.inset_axes([0.085, 0.545, 0.355, 0.43])
    axins.set_zorder(8)
    draw_wave(axins, wave, ctx)
    axins.set_xlim(*ZOOM_XLIM)
    axins.set_ylim(*ZOOM_YLIM)
    _x_ticks(axins, ctx, ZOOM_YLIM[0], ZOOM_YLIM[0] + 36)
    axins.set_facecolor("white")
    for spine in axins.spines.values():
        spine.set_color("#222222")
        spine.set_linewidth(1.0)
    axins.set_title("gap, zoomed", loc="left", fontsize=13, pad=4)
    axins.grid(True, color="#ececec", lw=0.7, zorder=0)
    axins.tick_params(labelsize=13)
    _zoom_notes(axins, ctx)

    ranked = ctx["ranked"]
    ax2.plot(
        [p["y"] for p in ranked],
        [p["rank"] for p in ranked],
        color=C_OK,
        lw=1.65,
        zorder=2,
    )
    ax2.scatter(
        [p["y"] for p in ranked],
        [p["rank"] for p in ranked],
        s=56,
        c=C_OK,
        edgecolors="white",
        linewidths=0.6,
        zorder=4,
    )
    best = ctx["best"]
    ax2.scatter(
        [best["y"]],
        [best["rank"]],
        s=190,
        c=C_BEST,
        edgecolors="#111111",
        linewidths=1.25,
        zorder=6,
    )
    ax2.annotate(
        f"rank {int(round(best['rank']))} at stamp {fmt_ms(best['y'])}",
        xy=(best["y"], best["rank"]),
        xytext=(18, -32),
        textcoords="offset points",
        fontsize=13,
        ha="left",
        va="top",
        arrowprops={"arrowstyle": "->", "color": "#222222", "lw": 1.0},
        bbox=_BOX,
        zorder=8,
    )
    ax2.text(
        0.98,
        0.05,
        "no accept before stamp +252, so the rank at +80 was not observed",
        transform=ax2.transAxes,
        ha="right",
        va="bottom",
        fontsize=13,
        bbox=_BOX,
        zorder=7,
    )
    ax2.set_title("Accept rank", loc="left", fontsize=15, pad=8)
    ax2.set_xlabel("create_gate_ms (ms from 08:45:00)")
    ax2.set_ylabel("rank")
    ax2.grid(True, color="#e5e5e5", lw=0.8, zorder=0)
    ax2.ticklabel_format(useOffset=False, style="plain", axis="y")
    stamps = [p["y"] for p in ranked]
    ranks = [p["rank"] for p in ranked]
    span = max(stamps) - min(stamps)
    pad = 0.07 * span
    left = min(stamps) - pad
    if left <= OWNER_MS:
        raise SystemExit("panel 2 axis reached +80")
    ax2.set_xlim(left, max(stamps) + pad)
    y_span = max(ranks) - min(ranks)
    ax2.set_ylim(min(ranks) - 0.18 * y_span, max(ranks) + 0.14 * y_span)

    fig.subplots_adjust(left=0.07, right=0.985, top=0.94, bottom=0.055, hspace=0.28)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fig.savefig(PNG, dpi=150, facecolor="white", bbox_inches="tight", pad_inches=0.35)
    plt.close(fig)


def write_md(ctx: dict) -> None:
    rank = int(round(ctx["first"]["rank"]))
    text = f"""# 2026-12-12 Khotoseh day 1

Times are milliseconds from broker 08:45:00.000. Negative is earlier. Classes other than `11000` and `ok` are omitted.

## Panel 1 — send-time wave

| axis | parameter |
| --- | --- |
| X | `sent_gate_ms` |
| Y, class 11000 | `sent_gate_ms + rt_ms` (response). The book was still closed. No tail is subtracted from the round trip. |
| Y, class ok | `create_gate_ms` (OMS create stamp) |

Every remaining shot is a point. The line joins them in order of `sent_gate_ms`. Color is the class.

The horizontal line is Y = +80 (OMS 08:45:00.080). The dashed lines are the assumed straight gap from the last 11000 (send {fmt_ms(ctx["send_l"])}, response {fmt_ms(ctx["resp"])}) to the first ok (send {fmt_ms(ctx["send_r"])}, stamp {fmt_ms(ctx["stamp"])}, rank {rank}). Tail 0 starts at the response. Tail 9 starts at the response minus 9. Both end on the first ok stamp. Vertical ticks on X are where those lines cross +80: {fmt_ms(ctx["send80_0"])} (tail 0) and {fmt_ms(ctx["send80_9"])} (tail 9).

## Panel 2 — rank

| axis | parameter |
| --- | --- |
| X | `create_gate_ms` |
| Y | `rank` |

Class `ok` with a rank. The line joins those points in order of `create_gate_ms` and starts at the earliest stamp. It is not drawn back to +80. No accept was stamped before +252, so the rank at +80 was not observed. The marked point is rank {rank} at stamp {fmt_ms(ctx["best"]["y"])}.
"""
    MD.write_text(text, encoding="utf-8")


def main() -> None:
    wave = load_wave()
    ctx = boundary(wave)
    draw(wave, ctx)
    write_md(ctx)
    print(PNG)
    print(MD)


if __name__ == "__main__":
    main()
