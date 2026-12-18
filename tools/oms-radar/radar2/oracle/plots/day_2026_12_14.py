#!/usr/bin/env python3
"""2026-12-14 Khotoseh morning: points, then lines.

Panel 1 is the full send range. An inset zooms to send [-660, -380] and
broker time [-20, 250], where the 10.5 ms bracket is readable. Panel 2 is
accept stamp versus rank. On class 11000 the broker time is sent_gate_ms +
rt_ms. Nothing, including 215 ms, is subtracted from that round trip.

Run from the repo root:

  PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 \\
    python3 tools/oms-radar/radar2/oracle/plots/day_2026_12_14.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path("/root/sarkhati-final-chanse")
sys.path.insert(0, "/root/sarkhati-final-chanse/tools/mcp-logs")

import readers  # noqa: E402

DAY = "2026-12-14"
SYMBOL = "ختوسعه"
OUT_DIR = ROOT / "tools" / "oms-radar" / "out" / "radar2" / "paper" / "oracle" / "plots"
PNG_PATH = OUT_DIR / "day_2026_12_14.png"
MD_PATH = OUT_DIR / "day_2026_12_14.md"

# OMS 08:45:00.080, milliseconds from 08:45:00.000.
GATE_MS = 80.0
# Historical reject-tail bound drawn as a connector. Not an accept delay.
TAIL9_MS = 9.0

C_REJ = "#c0392b"
C_OK = "#1f4e79"
C_PATH = "#4a4a4a"
C_TAIL0 = "#e67e22"
C_TAIL9 = "#1e8449"
C_BEST = "#6c3483"
C_OMS = "#111111"
C_CHORD = "#d35400"
C_EXTRA = "#6c3483"


def _num(value) -> float:
    if isinstance(value, bool) or value is None:
        raise RuntimeError("missing numeric field")
    return float(value)


def load_rows() -> list[dict]:
    shots = readers.shot_params(since=DAY, until=DAY)
    rows = [r for r in shots if r.get("symbol") == SYMBOL]
    if not rows:
        raise RuntimeError(f"no shots for {SYMBOL} on {DAY}")
    if any(r.get("date") != DAY for r in rows):
        raise RuntimeError("shot date filter leaked")
    return rows


def broker_y(row: dict) -> float | None:
    """Panel-1 Y. Rejects stay send + round trip. Accepts use the logged stamp."""
    kind = str(row.get("class") or "")
    if kind == "11000":
        if row.get("sent_gate_ms") is None or row.get("rt_ms") is None:
            return None
        return _num(row["sent_gate_ms"]) + _num(row["rt_ms"])
    if kind == "ok":
        if row.get("create_gate_ms") is None:
            return None
        return _num(row["create_gate_ms"])
    return None


def build(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for row in rows:
        kind = str(row.get("class") or "")
        counts[kind] = counts.get(kind, 0) + 1

    plotted = []
    for row in rows:
        y = broker_y(row)
        if y is None:
            continue
        if row.get("sent_gate_ms") is None:
            continue
        kind = str(row["class"])
        item = {
            "cls": kind,
            "send": _num(row["sent_gate_ms"]),
            "y": y,
            "rt": _num(row["rt_ms"]) if row.get("rt_ms") is not None else None,
        }
        if kind == "ok":
            if row.get("rank") is None:
                raise RuntimeError("accepted shot is missing rank")
            item["stamp"] = _num(row["create_gate_ms"])
            item["rank"] = _num(row["rank"])
        plotted.append(item)

    by_send = sorted(plotted, key=lambda p: (p["send"], 0 if p["cls"] == "11000" else 1))
    rejects = [p for p in by_send if p["cls"] == "11000"]
    accepts = [p for p in by_send if p["cls"] == "ok"]
    if not rejects or not accepts:
        raise RuntimeError("need both 11000 and ok shots")

    last_rej = max(rejects, key=lambda p: (p["y"], p["send"]))
    by_stamp = sorted(accepts, key=lambda p: (p["stamp"], p["send"]))
    first_ok = by_stamp[0]
    second_ok = by_stamp[1]

    send_l = last_rej["send"]
    y_l = last_rej["y"]
    send_r = first_ok["send"]
    stamp_r = first_ok["stamp"]
    rank_r = first_ok["rank"]
    stamp_2 = second_ok["stamp"]
    rank_2 = second_ok["rank"]
    gap = send_r - send_l
    if gap <= 0:
        raise RuntimeError("bracket sends are not in send order")

    # Tail 0: left stamp is the reject response. Tail 9: response minus 9 ms.
    # Both end on the first logged accept. Neither subtracts the accept delay.
    y_tail9 = y_l - TAIL9_MS
    send_80_tail0 = _send_at(send_l, y_l, send_r, stamp_r, GATE_MS)
    send_80_tail9 = _send_at(send_l, y_tail9, send_r, stamp_r, GATE_MS)

    slope = (rank_2 - rank_r) / (stamp_2 - stamp_r)
    rank_80 = rank_r + slope * (GATE_MS - stamp_r)

    _expect(send_l, -549.054, 0.001, "last 11000 send")
    _expect(y_l, 56.946, 0.001, "last 11000 response")
    _expect(send_r, -538.508, 0.001, "first ok send")
    _expect(stamp_r, 117.5457, 0.001, "first ok stamp")
    _expect(rank_r, 3128, 0.1, "first ok rank")
    _expect(stamp_2, 230.9246, 0.001, "second ok stamp")
    _expect(rank_2, 5252, 0.1, "second ok rank")
    _expect(gap, 10.546, 0.002, "send gap")
    _expect(send_80_tail0, -545.042, 0.002, "tail 0 send at +80")
    _expect(send_80_tail9, -544.197, 0.002, "tail 9 send at +80")
    _expect(slope, 18.733644, 0.002, "rank slope")
    _expect(rank_80, 2424.6, 0.2, "rank at +80")
    if last_rej["y"] != last_rej["send"] + last_rej["rt"]:
        raise RuntimeError("reject broker time is not send + round trip")

    return {
        "n_rows": len(rows),
        "counts": counts,
        "by_send": by_send,
        "by_stamp": by_stamp,
        "send_l": send_l,
        "y_l": y_l,
        "y_tail9": y_tail9,
        "send_r": send_r,
        "stamp_r": stamp_r,
        "rank_r": rank_r,
        "stamp_2": stamp_2,
        "rank_2": rank_2,
        "gap": gap,
        "send_80_tail0": send_80_tail0,
        "send_80_tail9": send_80_tail9,
        "slope": slope,
        "rank_80": rank_80,
    }


def _expect(got: float, want: float, tol: float, label: str) -> None:
    if abs(got - want) > tol:
        raise RuntimeError(f"{label}: got {got} want {want}")


def _send_at(x0: float, y0: float, x1: float, y1: float, y: float) -> float:
    return x0 + (y - y0) / (y1 - y0) * (x1 - x0)


def _style() -> None:
    import matplotlib.pyplot as plt

    plt.rcParams.update(
        {
            "font.size": 13,
            "axes.labelsize": 14,
            "axes.titlesize": 15,
            "xtick.labelsize": 13,
            "ytick.labelsize": 13,
            "legend.fontsize": 13,
            "figure.titlesize": 18,
            "axes.facecolor": "white",
            "figure.facecolor": "white",
            "savefig.facecolor": "white",
            "axes.edgecolor": "black",
            "text.color": "black",
            "axes.labelcolor": "black",
            "xtick.color": "black",
            "ytick.color": "black",
            "axes.grid": False,
        }
    )


def _plot_path(ax, ctx: dict, marker_size: float) -> None:
    xs = [p["send"] for p in ctx["by_send"]]
    ys = [p["y"] for p in ctx["by_send"]]
    ax.plot(xs, ys, color=C_PATH, lw=1.15, zorder=2, solid_capstyle="round")
    for kind, color, label in (
        ("11000", C_REJ, "11000  send + round trip"),
        ("ok", C_OK, "ok  create stamp"),
    ):
        pts = [p for p in ctx["by_send"] if p["cls"] == kind]
        ax.scatter(
            [p["send"] for p in pts],
            [p["y"] for p in pts],
            s=marker_size,
            c=color,
            zorder=4,
            label=label,
            edgecolors="white",
            linewidths=0.6,
        )


def _plot_gate_and_tails(ax, ctx: dict, detailed: bool) -> None:
    ax.axhline(GATE_MS, color=C_OMS, lw=1.25, zorder=1, label="OMS 08:45:00.080")
    ax.plot(
        [ctx["send_l"], ctx["send_r"]],
        [ctx["y_l"], ctx["stamp_r"]],
        color=C_TAIL0,
        lw=2.0,
        ls=(0, (4, 2)),
        zorder=3,
        label="tail 0",
    )
    ax.plot(
        [ctx["send_l"], ctx["send_r"]],
        [ctx["y_tail9"], ctx["stamp_r"]],
        color=C_TAIL9,
        lw=2.0,
        ls=(0, (1.5, 1.6)),
        zorder=3,
        label="tail 9",
    )
    if not detailed:
        return

    # Ticks at the +80 crossings. Tail 0 rises above the gate line and tail 9
    # drops below it, so the 0.85 ms split stays readable. The best send is
    # the first accept, 6.5 ms to the right.
    ax.plot(
        [ctx["send_80_tail0"], ctx["send_80_tail0"]],
        [GATE_MS, GATE_MS + 22],
        color=C_TAIL0,
        lw=1.8,
        zorder=5,
        label=f"+80 tail 0  {ctx['send_80_tail0']:.3f}",
    )
    ax.plot(
        [ctx["send_80_tail9"], ctx["send_80_tail9"]],
        [GATE_MS - 22, GATE_MS],
        color=C_TAIL9,
        lw=1.8,
        zorder=5,
        label=f"+80 tail 9  {ctx['send_80_tail9']:.3f}",
    )
    ax.plot(
        [ctx["send_r"], ctx["send_r"]],
        [GATE_MS, ctx["stamp_r"]],
        color=C_BEST,
        lw=1.6,
        zorder=5,
        label=f"best send  {ctx['send_r']:.3f}",
    )
    ax.scatter(
        [ctx["send_r"]],
        [ctx["stamp_r"]],
        s=78,
        facecolors="none",
        edgecolors=C_BEST,
        linewidths=1.8,
        zorder=6,
    )
    mid = 0.5 * (ctx["send_l"] + ctx["send_r"])
    ax.annotate(
        "",
        xy=(ctx["send_r"], 168),
        xytext=(ctx["send_l"], 168),
        arrowprops={"arrowstyle": "<->", "color": "black", "lw": 1.15},
        zorder=6,
    )
    ax.text(mid, 174, "10.5 ms", ha="center", va="bottom", fontsize=13, zorder=6)
    ax.text(
        -588,
        138,
        f"tail 0   {ctx['send_80_tail0']:.3f}",
        fontsize=13,
        color=C_TAIL0,
        ha="center",
        va="center",
        zorder=6,
    )
    ax.text(
        -600,
        36,
        f"tail 9   {ctx['send_80_tail9']:.3f}",
        fontsize=13,
        color=C_TAIL9,
        ha="center",
        va="center",
        zorder=6,
    )
    ax.annotate(
        f"best send {ctx['send_r']:.3f}",
        xy=(ctx["send_r"], ctx["stamp_r"]),
        xytext=(12, -1),
        textcoords="offset points",
        ha="left",
        va="center",
        fontsize=13,
        color=C_BEST,
        zorder=6,
    )


def _frac_rect(xlim, ylim, box):
    """Data rectangle covered by an axes-fraction box (x, y, w, h)."""
    x0, x1 = xlim
    y0, y1 = ylim
    fx, fy, fw, fh = box
    return (
        x0 + fx * (x1 - x0),
        x0 + (fx + fw) * (x1 - x0),
        y0 + fy * (y1 - y0),
        y0 + (fy + fh) * (y1 - y0),
    )


def _assert_clear(points, lo_x, hi_x, lo_y, hi_y, xkey, ykey, what):
    hit = [
        p
        for p in points
        if lo_x - 15 <= p[xkey] <= hi_x + 15 and lo_y - 30 <= p[ykey] <= hi_y + 30
    ]
    if hit:
        raise RuntimeError(f"{what} would cover a shot at ({hit[0][xkey]:.1f}, {hit[0][ykey]:.1f})")


def _draw_rank(ax, ctx: dict, detailed: bool) -> None:
    stamps = [p["stamp"] for p in ctx["by_stamp"]]
    ranks = [p["rank"] for p in ctx["by_stamp"]]
    ax.plot(stamps, ranks, color=C_OK, lw=1.35, zorder=2)
    ax.scatter(
        stamps,
        ranks,
        s=42 if detailed else 36,
        c=C_OK,
        zorder=4,
        label="ok  stamp order",
        edgecolors="white",
        linewidths=0.6,
    )
    ax.plot(
        [GATE_MS, ctx["stamp_r"], ctx["stamp_2"]],
        [ctx["rank_80"], ctx["rank_r"], ctx["rank_2"]],
        color=C_CHORD,
        lw=1.9,
        ls="--",
        zorder=3,
        label=f"rank chord  {ctx['slope']:.2f} / ms",
    )
    ax.scatter(
        [ctx["stamp_r"]],
        [ctx["rank_r"]],
        s=160 if detailed else 130,
        marker="*",
        c=C_OK,
        edgecolors="black",
        linewidths=0.6,
        zorder=5,
        label="3128 at stamp 117.546",
    )
    ax.scatter(
        [GATE_MS],
        [ctx["rank_80"]],
        s=110 if detailed else 90,
        marker="X",
        c=C_EXTRA,
        zorder=6,
        label="extrapolated, not observed",
    )
    ax.axvline(GATE_MS, color=C_OMS, lw=1.15, zorder=1, label="OMS 08:45:00.080")
    if not detailed:
        return
    ax.annotate(
        "3128",
        xy=(ctx["stamp_r"], ctx["rank_r"]),
        xytext=(0, 11),
        textcoords="offset points",
        ha="center",
        fontsize=13,
        color=C_OK,
        zorder=6,
    )
    ax.annotate(
        "extrapolated, not observed",
        xy=(GATE_MS, ctx["rank_80"]),
        xytext=(150, 1950),
        fontsize=13,
        color=C_EXTRA,
        ha="left",
        va="center",
        arrowprops={"arrowstyle": "-", "color": C_EXTRA, "lw": 0.9},
        zorder=6,
    )
    ax.text(
        155,
        5000,
        f"{ctx['slope']:.2f} rank/ms",
        fontsize=13,
        color=C_CHORD,
        ha="left",
        va="bottom",
        zorder=6,
    )


def draw(ctx: dict) -> None:
    import matplotlib.pyplot as plt

    _style()
    fig, (ax1, ax2) = plt.subplots(
        2,
        1,
        figsize=(15.6, 18.0),
        dpi=140,
        gridspec_kw={"height_ratios": [2.15, 1.0]},
    )
    fig.patch.set_facecolor("white")
    fig.suptitle("2026-12-14 Khotoseh day 3", fontsize=18, y=0.985)

    _plot_path(ax1, ctx, marker_size=32)
    _plot_gate_and_tails(ax1, ctx, detailed=False)
    sends = [p["send"] for p in ctx["by_send"]]
    ys = [p["y"] for p in ctx["by_send"]]
    pad_x = 30.0
    pad_y = 80.0
    ax1.set_xlim(min(sends) - pad_x, max(sends) + pad_x)
    ax1.set_ylim(min(ys) - pad_y, max(ys) + pad_y)
    ax1.set_xlabel("send (ms from 08:45:00.000)")
    ax1.set_ylabel("broker time (ms from 08:45:00.000)")
    ax1.set_title("Send versus broker time, full range")
    ax1.grid(True, color="#e6e6e6", lw=0.7, zorder=0)
    ax1.set_axisbelow(True)
    leg1 = ax1.legend(loc="upper left", frameon=True, framealpha=0.96, edgecolor="#cccccc")
    leg1.set_zorder(7)
    from matplotlib.patches import Rectangle

    zoom_x = (-660.0, -380.0)
    zoom_y = (-20.0, 250.0)
    ax1.add_patch(
        Rectangle(
            (zoom_x[0], zoom_y[0]),
            zoom_x[1] - zoom_x[0],
            zoom_y[1] - zoom_y[0],
            fill=False,
            edgecolor="#222222",
            lw=1.15,
            zorder=5,
        )
    )
    # Lower right is late sends at low broker time. Keep the top under the
    # climb, which is already above y=740 on this side of the axes.
    box1 = (0.50, 0.04, 0.47, 0.32)
    lo_x, hi_x, lo_y, hi_y = _frac_rect(ax1.get_xlim(), ax1.get_ylim(), box1)
    _assert_clear(ctx["by_send"], lo_x, hi_x, lo_y, hi_y, "send", "y", "send zoom")
    axins = ax1.inset_axes(box1)
    axins.set_zorder(6)
    axins.patch.set_facecolor("white")
    _plot_path(axins, ctx, marker_size=52)
    _plot_gate_and_tails(axins, ctx, detailed=True)
    axins.set_xlim(*zoom_x)
    axins.set_ylim(*zoom_y)
    axins.set_xlabel("send (ms)", fontsize=13)
    axins.set_ylabel("broker time (ms)", fontsize=13)
    axins.set_title("Zoom  send [-660, -380],  time [-20, 250]", fontsize=13)
    axins.grid(True, color="#e6e6e6", lw=0.6, zorder=0)
    axins.set_axisbelow(True)
    axins.tick_params(labelsize=13)
    handles, labels = axins.get_legend_handles_labels()
    keep = {"11000  send + round trip", "ok  create stamp", "OMS 08:45:00.080"}
    chosen = [(h, lab) for h, lab in zip(handles, labels) if lab in keep]
    axins.legend(
        [h for h, _lab in chosen],
        [lab for _h, lab in chosen],
        loc="lower right",
        frameon=True,
        framealpha=0.96,
        edgecolor="#cccccc",
        fontsize=13,
    )

    _draw_rank(ax2, ctx, detailed=False)
    stamps = [p["stamp"] for p in ctx["by_stamp"]]
    ranks = [p["rank"] for p in ctx["by_stamp"]]
    ax2.set_xlim(40, max(stamps) + 50)
    ax2.set_ylim(ctx["rank_80"] - 1600, max(ranks) + 900)
    ax2.set_xlabel("stamp (ms from 08:45:00.000)")
    ax2.set_ylabel("rank")
    ax2.set_title("Accept stamp versus rank")
    ax2.grid(True, color="#e6e6e6", lw=0.7, zorder=0)
    ax2.set_axisbelow(True)
    ax2.legend(loc="upper left", frameon=True, framealpha=0.96, edgecolor="#cccccc")
    rank_zoom_x = (40.0, 360.0)
    rank_zoom_y = (1700.0, 6400.0)
    ax2.add_patch(
        Rectangle(
            (rank_zoom_x[0], rank_zoom_y[0]),
            rank_zoom_x[1] - rank_zoom_x[0],
            rank_zoom_y[1] - rank_zoom_y[0],
            fill=False,
            edgecolor="#222222",
            lw=1.15,
            zorder=5,
        )
    )
    # Lower right is late stamps at low rank: the accepts have already climbed.
    box2 = (0.46, 0.10, 0.50, 0.42)
    rlo_x, rhi_x, rlo_y, rhi_y = _frac_rect(ax2.get_xlim(), ax2.get_ylim(), box2)
    _assert_clear(ctx["by_stamp"], rlo_x, rhi_x, rlo_y, rhi_y, "stamp", "rank", "rank zoom")
    axr = ax2.inset_axes(box2)
    axr.set_zorder(6)
    axr.patch.set_facecolor("white")
    _draw_rank(axr, ctx, detailed=True)
    axr.set_xlim(*rank_zoom_x)
    axr.set_ylim(*rank_zoom_y)
    axr.set_xlabel("stamp (ms)", fontsize=13)
    axr.set_ylabel("rank", fontsize=13)
    axr.set_title("Zoom  stamp [40, 360],  rank [1700, 6400]", fontsize=13)
    axr.grid(True, color="#e6e6e6", lw=0.6, zorder=0)
    axr.set_axisbelow(True)
    axr.tick_params(labelsize=13)
    axr.text(
        GATE_MS + 8,
        4500,
        "OMS 08:45:00.080",
        rotation=90,
        va="center",
        ha="left",
        fontsize=13,
        color=C_OMS,
        zorder=6,
    )

    fig.subplots_adjust(left=0.08, right=0.98, top=0.93, bottom=0.055, hspace=0.30)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fig.savefig(PNG_PATH, dpi=140, facecolor="white")
    plt.close(fig)


def write_md(ctx: dict) -> None:
    counts = ctx["counts"]
    other = {k: v for k, v in sorted(counts.items()) if k not in ("11000", "ok")}
    other_txt = ", ".join(f"{k} n={v}" for k, v in other.items()) or "none"
    text = f"""# 2026-12-14 Khotoseh day 3

Figure: `tools/oms-radar/out/radar2/paper/oracle/plots/day_2026_12_14.png`

Panel 1 uses the full send range, so later shots stay at their own sends. The black rectangle is send [-660, -380] and broker time [-20, 250]. The inset in the lower right repeats that window, which is where the 10.5 ms gap is readable.

Panel 2 uses the full stamp range. The black rectangle is stamp [40, 360] and rank [1700, 6400]. The inset in the lower right repeats it, so rank 3128 and the extrapolated point are readable. The dashed chord is not drawn below stamp +80.

Shots drawn: class 11000 n={counts.get("11000", 0)} and class ok n={counts.get("ok", 0)}. Other classes are omitted because the panel-1 Y is defined only for those two ({other_txt}; {ctx["n_rows"]} shots loaded). No order id and no account label is on the chart.

## Panel 1

X is `sent_gate_ms`. Y is `sent_gate_ms + rt_ms` for class 11000 and `create_gate_ms` for class ok. Points are colored by class and joined by one line in send order.

The horizontal line is Y = +80, labeled OMS 08:45:00.080.

The bracketing pair is the last 11000, A7, send {ctx["send_l"]:.4f}, response {ctx["y_l"]:.4f}, and the first ok, A15, send {ctx["send_r"]:.4f}, stamp {ctx["stamp_r"]:.4f}, rank {ctx["rank_r"]:.0f}. The send gap is {ctx["gap"]:.4f} ms. Two dashed connectors cross that gap and meet at the first ok:

- Tail 0 starts at the logged response, left Y = {ctx["y_l"]:.4f}. It lies on the send-order segment between those two points, because a tail of 0 means the stamp is the response.
- Tail 9 starts 9 ms lower, left Y = {ctx["y_tail9"]:.4f}, and ends on the same accept. This 9 ms is only the reject-tail bound.

Vertical ticks mark where those connectors cross +80, and where the best send actually is:

- Tail 0 at +80: send {ctx["send_80_tail0"]:.4f}. The tick rises above the gate line.
- Tail 9 at +80: send {ctx["send_80_tail9"]:.4f}. The tick drops below the gate line. The two sends are {abs(ctx["send_80_tail9"] - ctx["send_80_tail0"]):.4f} ms apart.
- Best send: {ctx["send_r"]:.4f}, the first ok. The tick runs from +80 up to the logged stamp.

Reject broker time is `sent_gate_ms + rt_ms`. 215 ms is not subtracted. Subtracting the accept-side delay from a 11000 round trip is not this picture.

## Panel 2

X is `create_gate_ms`. Y is rank. Class ok only. Points are joined in stamp order. The star at stamp {ctx["stamp_r"]:.4f} is rank {ctx["rank_r"]:.0f}.

The first two accepts are the rank formula on this day: stamp {ctx["stamp_r"]:.4f} rank {ctx["rank_r"]:.0f}, and stamp {ctx["stamp_2"]:.4f} rank {ctx["rank_2"]:.0f}. Slope ({ctx["rank_2"]:.0f} − {ctx["rank_r"]:.0f}) / ({ctx["stamp_2"]:.4f} − {ctx["stamp_r"]:.4f}) = {ctx["slope"]:.6f} rank per ms. The dashed chord is that line, drawn through the two accepts and extended back to stamp +80. It stops there. It is not drawn below the gate.

The X at stamp 80, rank {ctx["rank_80"]:.1f} (about 2425), is marked extrapolated, not observed. No logged accept sits on that point. The zoom draws that label next to the marker. The full-range axes keep the same marker and carry it in the legend.

Redraw: `PYTHONDONTWRITEBYTECODE=1 nice -n 19 taskset -c 0,1 python3 tools/oms-radar/radar2/oracle/plots/day_2026_12_14.py`
"""
    MD_PATH.write_text(text, encoding="utf-8")


def main() -> None:
    ctx = build(load_rows())
    draw(ctx)
    write_md(ctx)


if __name__ == "__main__":
    main()
