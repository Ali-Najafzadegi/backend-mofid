#!/usr/bin/env python3
"""2026-12-13 Khotoseh morning as points, then lines.

Two panels. Class 11000 is drawn at the broker response
sent_gate_ms + rt_ms. The accept HTTP lag is not removed.

    nice -n 19 taskset -c 0,1 python3 tools/oms-radar/radar2/oracle/plots/day_2026_12_13.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import MultipleLocator

REPO = Path("/root/sarkhati-final-chanse")
sys.path.insert(0, str(REPO / "tools" / "mcp-logs"))

import readers  # noqa: E402

SYMBOL = "ختوسعه"
DAY = "2026-12-13"
PLUS80 = 80.0
TAIL9 = 9.0

PLOT_DIR = REPO / "tools" / "oms-radar" / "radar2" / "oracle" / "plots"
OUT_DIR = REPO / "tools" / "oms-radar" / "out" / "radar2" / "paper" / "oracle" / "plots"
PNG = OUT_DIR / "day_2026_12_13.png"
MD = OUT_DIR / "day_2026_12_13.md"

C_11000 = "#c0392b"
C_OK = "#1f6aa5"
C_LINE = "#4a4a4a"
C_T0 = "#e07b00"
C_T9 = "#6c3483"
C_BEST = "#b7950b"


def ms(x: float) -> str:
    return f"{x:+.3f}"


def load():
    shots = readers.shot_params(since=DAY, until=DAY)
    rows = [r for r in shots if r.get("symbol") == SYMBOL]
    if not rows:
        raise SystemExit(f"no shots for {DAY}")
    kept = []
    dropped: dict[str, int] = {}
    for r in rows:
        cls = r.get("class")
        if cls not in ("11000", "ok"):
            name = str(cls)
            dropped[name] = dropped.get(name, 0) + 1
            continue
        if cls == "11000":
            if r.get("sent_gate_ms") is None or r.get("rt_ms") is None:
                raise SystemExit("11000 shot missing send or round trip")
            send = float(r["sent_gate_ms"])
            rt = float(r["rt_ms"])
            # Response on the broker clock. Round trip is left intact.
            kept.append({
                "cls": "11000",
                "send": send,
                "y": send + rt,
                "stamp": None,
                "rank": None,
            })
            continue
        if r.get("sent_gate_ms") is None or r.get("create_gate_ms") is None or r.get("rank") is None:
            raise SystemExit("ok shot missing send, stamp, or rank")
        send = float(r["sent_gate_ms"])
        stamp = float(r["create_gate_ms"])
        rank = int(r["rank"])
        if rank <= 0:
            raise SystemExit("ok shot missing rank")
        kept.append({
            "cls": "ok",
            "send": send,
            "y": stamp,
            "stamp": stamp,
            "rank": rank,
        })
    if not kept:
        raise SystemExit("no 11000 or ok shots")
    sends = sorted(p["send"] for p in kept)
    for a, b in zip(sends, sends[1:]):
        if a == b:
            raise SystemExit("two kept shots share a send time")
    return kept, dropped, len(rows)


def implied_send(x0: float, y0: float, x1: float, y1: float, target: float) -> float:
    return x0 + (target - y0) * (x1 - x0) / (y1 - y0)


def story_of(kept, dropped, n_all):
    rejs = [p for p in kept if p["cls"] == "11000"]
    oks = [p for p in kept if p["cls"] == "ok"]
    if not rejs or not oks:
        raise SystemExit("need both 11000 and ok shots")
    last = max(rejs, key=lambda p: (p["send"], p["y"]))
    first = min(oks, key=lambda p: (p["stamp"], p["send"]))
    best = min(oks, key=lambda p: (p["rank"], p["stamp"], p["send"]))
    by_send = sorted(kept, key=lambda p: p["send"])
    by_stamp = sorted(oks, key=lambda p: (p["stamp"], p["send"]))
    nxt = min((p for p in kept if p["send"] > last["send"]), key=lambda p: p["send"])
    response = last["y"]
    y9 = response - TAIL9
    s0 = implied_send(last["send"], response, first["send"], first["stamp"], PLUS80)
    s9 = implied_send(last["send"], y9, first["send"], first["stamp"], PLUS80)
    if f"{s0:.3f}" != "-567.353" or f"{s9:.3f}" != "-561.548":
        raise SystemExit(f"implied sends {s0:.6f} {s9:.6f}")
    if ms(last["send"]) != "-572.096" or ms(response) != "+72.904":
        raise SystemExit("last 11000 is not the expected shot")
    if ms(first["send"]) != "-271.508" or ms(first["stamp"]) != "+522.598":
        raise SystemExit("first ok is not the expected shot")
    if best["rank"] != 11836 or ms(best["send"]) != "-268.437" or ms(best["stamp"]) != "+525.992":
        raise SystemExit("best rank is not the expected shot")
    if min(p["stamp"] for p in oks) <= PLUS80:
        raise SystemExit("an accept is at or before +80")
    second = by_stamp[1]
    span = first["send"] - last["send"]
    slope0 = (first["stamp"] - response) / span
    slope9 = (first["stamp"] - y9) / span
    return {
        "kept": kept,
        "rejs": rejs,
        "oks": oks,
        "by_send": by_send,
        "by_stamp": by_stamp,
        "last": last,
        "first": first,
        "best": best,
        "nxt": nxt,
        "response": response,
        "y9": y9,
        "s0": s0,
        "s9": s9,
        "span": span,
        "hole": nxt["send"] - last["send"],
        "slope0": slope0,
        "slope9": slope9,
        "dt": second["stamp"] - first["stamp"],
        "drank": second["rank"] - first["rank"],
        "dropped": dropped,
        "n_all": n_all,
        "n_11000": len(rejs),
        "n_ok": len(oks),
    }


def style_axes(ax):
    ax.set_facecolor("white")
    ax.grid(True, color="#e6e6e6", lw=0.8, zorder=0)
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_color("#222222")
        spine.set_linewidth(1.0)
    ax.tick_params(labelsize=13, colors="#222222", width=1.0, length=5)


def draw_gap(ax, s, lw):
    last = s["last"]
    first = s["first"]
    ax.plot(
        [last["send"], first["send"]],
        [s["response"], first["stamp"]],
        color=C_T0,
        lw=lw,
        ls=(0, (7, 3)),
        solid_capstyle="butt",
        zorder=3,
    )
    ax.plot(
        [last["send"], first["send"]],
        [s["y9"], first["stamp"]],
        color=C_T9,
        lw=lw,
        ls=(0, (1.6, 2.2)),
        solid_capstyle="butt",
        zorder=3,
    )


def draw(s) -> plt.Figure:
    plt.rcParams.update({
        "font.size": 13,
        "axes.titlesize": 15,
        "axes.labelsize": 14,
        "xtick.labelsize": 13,
        "ytick.labelsize": 13,
        "legend.fontsize": 13,
        "figure.titlesize": 18,
        "axes.unicode_minus": False,
        "figure.facecolor": "white",
        "savefig.facecolor": "white",
        "text.color": "black",
        "axes.labelcolor": "black",
        "xtick.color": "black",
        "ytick.color": "black",
    })

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14.4, 12.6))
    fig.patch.set_facecolor("white")
    fig.suptitle("2026-12-13 Khotoseh day 2", fontsize=18, y=0.975)

    rejs = s["rejs"]
    oks = s["oks"]
    by_send = s["by_send"]
    last = s["last"]
    first = s["first"]
    best = s["best"]

    # Panel 1. Points, then one line in send order, then the gap lines.
    ax1.axhline(PLUS80, color="#111111", lw=1.25, zorder=1)
    ax1.plot(
        [p["send"] for p in by_send],
        [p["y"] for p in by_send],
        color=C_LINE,
        lw=1.15,
        solid_capstyle="butt",
        zorder=2,
    )
    draw_gap(ax1, s, lw=2.35)
    ax1.scatter(
        [p["send"] for p in rejs],
        [p["y"] for p in rejs],
        s=42,
        c=C_11000,
        zorder=4,
        linewidths=0,
    )
    ax1.scatter(
        [p["send"] for p in oks],
        [p["y"] for p in oks],
        s=42,
        c=C_OK,
        zorder=4,
        linewidths=0,
    )
    ax1.scatter(
        [last["send"]],
        [last["y"]],
        s=210,
        facecolors=C_11000,
        edgecolors="black",
        linewidths=1.3,
        zorder=5,
    )
    ax1.scatter(
        [first["send"]],
        [first["y"]],
        s=210,
        facecolors=C_OK,
        edgecolors="black",
        linewidths=1.3,
        zorder=5,
    )
    for x, color in ((s["s0"], C_T0), (s["s9"], C_T9)):
        ax1.plot(
            [x],
            [PLUS80],
            marker="|",
            markersize=34,
            markeredgewidth=2.6,
            color=color,
            linestyle="None",
            zorder=6,
        )

    ax1.annotate(
        f"tail 0  {ms(s['s0'])}\ntail 9  {ms(s['s9'])}",
        xy=((s["s0"] + s["s9"]) / 2.0, PLUS80),
        xytext=(-360, 20),
        fontsize=13,
        ha="center",
        va="top",
        arrowprops={"arrowstyle": "->", "color": "#222222", "lw": 1.0},
        bbox={"boxstyle": "round,pad=0.3", "fc": "white", "ec": "#666666"},
        zorder=6,
    )
    ax1.text(
        -490,
        560,
        "empty ~300 ms\ndashed lines cross it",
        fontsize=15,
        ha="center",
        va="center",
        color="#222222",
        zorder=6,
    )
    ax1.annotate(
        "first ok",
        xy=(first["send"], first["stamp"]),
        xytext=(-180, 360),
        fontsize=13,
        ha="center",
        va="top",
        arrowprops={"arrowstyle": "->", "color": "#222222", "lw": 1.0},
        bbox={"boxstyle": "round,pad=0.25", "fc": "white", "ec": "#666666"},
        zorder=6,
    )
    ax1.text(
        430,
        100,
        "OMS 08:45:00.080",
        fontsize=13,
        ha="right",
        va="bottom",
        color="#111111",
        zorder=6,
    )

    ax1.set_xlim(-680, 480)
    ax1.set_ylim(-140, 1650)
    ax1.set_xlabel("Send time (ms after 08:45:00)")
    ax1.set_ylabel("Broker time (ms after 08:45:00)")
    ax1.set_title("Send versus response (11000) or create stamp (ok)")
    style_axes(ax1)

    handles = [
        Line2D([0], [0], marker="o", color="none", markerfacecolor=C_11000, markeredgecolor=C_11000, markersize=8, label="11000 response"),
        Line2D([0], [0], marker="o", color="none", markerfacecolor=C_OK, markeredgecolor=C_OK, markersize=8, label="ok stamp"),
        Line2D([0], [0], color=C_LINE, lw=1.4, label="shots in send order"),
        Line2D([0], [0], color=C_T0, lw=2.3, ls=(0, (7, 3)), label="gap, tail 0"),
        Line2D([0], [0], color=C_T9, lw=2.3, ls=(0, (1.6, 2.2)), label="gap, tail 9"),
        Line2D([0], [0], color="#111111", lw=1.25, label="OMS 08:45:00.080"),
    ]
    ax1.legend(
        handles=handles,
        loc="center right",
        frameon=True,
        fancybox=False,
        edgecolor="#444444",
        framealpha=1,
        borderpad=0.6,
        handlelength=2.8,
    )

    # Tight zoom: the two +80 ticks sit a few ms after the last 11000.
    axins = ax1.inset_axes([0.04, 0.58, 0.42, 0.38], zorder=8)
    axins.set_facecolor("white")
    axins.axhline(PLUS80, color="#111111", lw=1.2, zorder=1)
    draw_gap(axins, s, lw=2.1)
    axins.axvline(s["s0"], color=C_T0, lw=1.6, zorder=2)
    axins.axvline(s["s9"], color=C_T9, lw=1.6, zorder=2)
    axins.scatter(
        [last["send"]],
        [last["y"]],
        s=170,
        facecolors=C_11000,
        edgecolors="black",
        linewidths=1.2,
        zorder=5,
    )
    axins.plot(
        [last["send"]],
        [s["y9"]],
        marker="v",
        color=C_T9,
        markersize=9,
        linestyle="None",
        zorder=5,
    )
    axins.set_xlim(-581, -547)
    axins.set_ylim(56, 108)
    axins.set_xticks([])
    axins.set_yticks([PLUS80])
    axins.set_yticklabels(["+80"], fontsize=13)
    axins.tick_params(labelsize=13, colors="#222222", width=0.9, length=4)
    axins.text(
        -580.6,
        s["response"],
        "last 11000",
        fontsize=13,
        ha="left",
        va="center",
        color="#222222",
        zorder=6,
        clip_on=True,
    )
    axins.text(
        -580.6,
        s["y9"],
        "response - 9",
        fontsize=13,
        ha="left",
        va="center",
        color=C_T9,
        zorder=6,
        clip_on=True,
    )
    box = {"boxstyle": "round,pad=0.15", "fc": "white", "ec": "none"}
    axins.text(
        s["s0"],
        104,
        f"tail 0\n{ms(s['s0'])}",
        fontsize=13,
        ha="center",
        va="top",
        color=C_T0,
        bbox=box,
        zorder=6,
        clip_on=True,
    )
    axins.text(
        s["s9"],
        104,
        f"tail 9\n{ms(s['s9'])}",
        fontsize=13,
        ha="center",
        va="top",
        color=C_T9,
        bbox=box,
        zorder=6,
        clip_on=True,
    )
    axins.set_title("vertical ticks where the lines cross +80", fontsize=13, pad=4)
    for spine in axins.spines.values():
        spine.set_color("#222222")
        spine.set_linewidth(1.0)

    # Panel 2. Ok shots only. Line stops at the observed stamps.
    by_stamp = s["by_stamp"]
    ax2.plot(
        [p["stamp"] for p in by_stamp],
        [p["rank"] for p in by_stamp],
        color=C_OK,
        lw=1.45,
        zorder=2,
    )
    ax2.scatter(
        [p["stamp"] for p in by_stamp],
        [p["rank"] for p in by_stamp],
        s=46,
        c=C_OK,
        zorder=3,
        linewidths=0,
    )
    ax2.scatter(
        [best["stamp"]],
        [best["rank"]],
        s=280,
        marker="*",
        facecolors=C_BEST,
        edgecolors="black",
        linewidths=0.7,
        zorder=5,
    )
    ax2.annotate(
        f"best rank {best['rank']}\nsend {ms(best['send'])}\nstamp {ms(best['stamp'])}",
        xy=(best["stamp"], best["rank"]),
        xytext=(760, 9000),
        fontsize=13,
        ha="left",
        va="center",
        arrowprops={"arrowstyle": "->", "color": "#222222", "lw": 1.0},
        bbox={"boxstyle": "round,pad=0.3", "fc": "white", "ec": "#444444"},
        zorder=6,
    )
    ax2.text(
        0.97,
        0.05,
        "no accept before stamp +523,\nrank at +80 was not observed",
        transform=ax2.transAxes,
        ha="right",
        va="bottom",
        fontsize=13,
        bbox={"boxstyle": "round,pad=0.35", "fc": "white", "ec": "#333333"},
        zorder=6,
    )
    ax2.set_xlim(500, 1520)
    ax2.set_ylim(6500, 35500)
    ax2.yaxis.set_major_locator(MultipleLocator(5000))
    ax2.set_xlabel("Create stamp (ms after 08:45:00)")
    ax2.set_ylabel("Rank")
    ax2.set_title("Accepted shots only, line in stamp order")
    style_axes(ax2)
    ax2.legend(
        handles=[
            Line2D([0], [0], color=C_OK, marker="o", lw=1.45, markersize=7, label="ok shots in stamp order"),
            Line2D([0], [0], marker="*", color="none", markerfacecolor=C_BEST, markeredgecolor="black", markersize=14, label=f"best rank {best['rank']}"),
        ],
        loc="upper left",
        frameon=True,
        fancybox=False,
        edgecolor="#444444",
        framealpha=1,
        borderpad=0.55,
    )

    fig.subplots_adjust(left=0.08, right=0.975, top=0.92, bottom=0.06, hspace=0.30)
    return fig


def dropped_phrase(dropped: dict[str, int]) -> str:
    parts = [f"{dropped[name]} {name}" for name in sorted(dropped)]
    return ", ".join(parts)


def write_md(s) -> None:
    d = dropped_phrase(s["dropped"])
    text = f"""# 2026-12-13 Khotoseh day 2

Figure: `tools/oms-radar/out/radar2/paper/oracle/plots/day_2026_12_13.png`

Morning shots for Khotoseh ({SYMBOL}) on {DAY}, from `readers.shot_params(since='{DAY}', until='{DAY}')`. The chart keeps class 11000 and class ok ({s['n_11000']} and {s['n_ok']} shots). Dropped: {d}. {s['n_all']} shots were read. Order ids and account labels are omitted.

## Panel 1

X is send time (`sent_gate_ms`). Y is the broker response `sent_gate_ms + rt_ms` for class 11000, and the create stamp `create_gate_ms` for class ok. The reject round trip is drawn whole. Nothing is subtracted from it.

The gray line joins every kept shot in order of send time. It is the path through the shots that were fired. After the last 11000 (send {ms(s['last']['send'])}, response {ms(s['response'])}) the next fired shot is at send {ms(s['nxt']['send'])}, stamp {ms(s['nxt']['y'])}.

The two dashed lines are a separate straight connection, from that last 11000 to the first ok (send {ms(s['first']['send'])}, stamp {ms(s['first']['stamp'])}). Tail 0 starts at the response {ms(s['response'])}. Tail 9 starts at the response minus 9 ms, {ms(s['y9'])}. Both end on the first ok stamp. The send span between those endpoints is {s['span']:.3f} ms. Slope is {s['slope0']:.4f} (tail 0) and {s['slope9']:.4f} (tail 9) milliseconds of broker time per millisecond of send. The larger markers are those two shots.

The horizontal line is OMS 08:45:00.080 (Y = +80). Each dashed line crosses it at a send that was not fired. Vertical ticks mark those sends: {ms(s['s0'])} (tail 0) and {ms(s['s9'])} (tail 9). The inset enlarges the crossing. The open stretch from the last 11000 to the next fired shot is {s['hole']:.3f} ms, and the dashed lines keep going across the rest of the {s['span']:.3f} ms to the first stamp.

## Panel 2

X is the create stamp, Y is rank, ok shots only. Points, then one line through them in stamp order. The line starts at the first observed stamp {ms(s['first']['stamp'])} and ends at the last observed stamp. It is not drawn back to +80.

The first two accepts are {s['dt']:.3f} ms apart and {s['drank']} ranks apart. That pair does not supply a rank, and no rank line is run backward from it. The best observed rank is {s['best']['rank']}, send {ms(s['best']['send'])}, stamp {ms(s['best']['stamp'])}, marked on the panel. The note on the panel reads: no accept before stamp +523, rank at +80 was not observed.

---

Drawn by `tools/oms-radar/radar2/oracle/plots/day_2026_12_13.py`.
"""
    MD.write_text(text, encoding="utf-8")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    kept, dropped, n_all = load()
    s = story_of(kept, dropped, n_all)
    fig = draw(s)
    fig.savefig(PNG, dpi=150, facecolor="white")
    plt.close(fig)
    write_md(s)
    print(f"wrote {PNG}")
    print(f"wrote {MD}")


if __name__ == "__main__":
    main()
