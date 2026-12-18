"""Two overview charts for Khotoseh, three mornings.

Points below are verified broker-clock milliseconds relative to 08:45:00.000.
Nothing is recomputed from shots, and no other file's formula is used.

Gate brackets are part of that verified record and are not drawn:
  2026-12-12  (75.332, 252.057]
  2026-12-13  (72.904, 522.598]
  2026-12-14  (56.946, 117.546]
"""

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from pathlib import Path

# day, date, +80 send tail 0, +80 send tail 9, best actual send,
# OMS stamp of that shot, rank of that shot.
DAYS = (
    (1, "2026-12-12", -294.365, -290.252, -209.486, 252.057, 7236),
    (2, "2026-12-13", -567.353, -561.548, -268.437, 525.992, 11836),
    (3, "2026-12-14", -545.042, -544.197, -538.508, 117.546, 3128),
)

AIM = "#0072B2"
AIM_EDGE = "#004e7a"
ACT = "#D55E00"
ACT_EDGE = "#8f3e00"

OUT_DIR = (
    Path(__file__).resolve().parents[3]
    / "out"
    / "radar2"
    / "paper"
    / "oracle"
    / "plots"
)

XY_TITLE = (
    "Khotoseh: send that would stamp at 08:45:00.080 "
    "vs the send that got the best rank"
)
XYZ_TITLE = (
    "X: send that would stamp at 08:45:00.080 (tail 0)\n"
    "Y: OMS stamp of the best actual shot\n"
    "Z: rank of that shot"
)

AXIS_NOTES = """\
overview_xy X: day (1, 2, 3). The date sits under each tick: 2026-12-12, 2026-12-13, 2026-12-14.
overview_xy Y: send time in milliseconds before 08:45:00.000. Negative means earlier. The axis is not inverted.
overview_xyz X: send time in milliseconds (tail 0) that would be stamped at 08:45:00.080.
overview_xyz Y: OMS stamp, in milliseconds after 08:45:00.000, of the best shot actually fired.
overview_xyz Z: rank of that best shot.
"""


def _apply_fonts():
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "font.size": 14,
            "axes.titlesize": 16,
            "axes.labelsize": 15,
            "xtick.labelsize": 14,
            "ytick.labelsize": 14,
            "legend.fontsize": 14,
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "savefig.facecolor": "white",
            "text.color": "#1a1a1a",
            "axes.labelcolor": "#1a1a1a",
            "xtick.color": "#1a1a1a",
            "ytick.color": "#1a1a1a",
            "axes.edgecolor": "#222222",
        }
    )


def _save(fig, path):
    fig.savefig(
        path,
        dpi=150,
        bbox_inches="tight",
        facecolor="white",
        pad_inches=0.4,
    )
    plt.close(fig)


def plot_xy(path):
    days = [d[0] for d in DAYS]
    send80_t0 = [d[2] for d in DAYS]
    send80_t9 = [d[3] for d in DAYS]
    actual_send = [d[4] for d in DAYS]
    ranks = [d[6] for d in DAYS]
    whisker_up = [t9 - t0 for t0, t9 in zip(send80_t0, send80_t9)]

    # Tall axes so the 4–6 ms whiskers clear the markers. Day 3's whisker
    # is 0.8 ms and stays shorter than a readable marker, so the lengths
    # are also written under the legend.
    fig, ax = plt.subplots(figsize=(14.2, 13.6), dpi=150)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    ax.errorbar(
        days,
        send80_t0,
        yerr=[[0.0, 0.0, 0.0], whisker_up],
        fmt="o-",
        color=AIM,
        ecolor=AIM,
        elinewidth=2.8,
        capsize=10,
        capthick=2.8,
        markersize=8,
        markerfacecolor=AIM,
        markeredgecolor=AIM_EDGE,
        markeredgewidth=1.3,
        linewidth=2.4,
        label="send that would stamp at +80 (tail 0; whisker to tail 9)",
        zorder=3,
    )
    ax.plot(
        days,
        actual_send,
        linestyle="-",
        marker="s",
        color=ACT,
        markerfacecolor=ACT,
        markeredgecolor=ACT_EDGE,
        markeredgewidth=1.3,
        markersize=8,
        linewidth=2.4,
        label="best actual send",
        zorder=4,
    )

    # Day 3's two sends are a few milliseconds apart, so lift that rank
    # label clear of the stacked markers. Days 1 and 2 have open space above.
    offsets = {1: (8, 8), 2: (8, 8), 3: (10, 14)}
    for day, y, rank in zip(days, actual_send, ranks):
        ax.annotate(
            "rank %d" % rank,
            xy=(day, y),
            xytext=offsets[day],
            textcoords="offset points",
            fontsize=14,
            color=ACT_EDGE,
            ha="left",
            va="bottom",
            zorder=5,
        )

    ax.set_xlim(0.62, 3.38)
    ax.set_ylim(-620, -145)
    ax.set_xticks([1, 2, 3])
    ax.set_xticklabels(
        ["1\n2026-12-12", "2\n2026-12-13", "3\n2026-12-14"]
    )
    ax.set_xlabel("day")
    ax.set_ylabel("send ms before 08:45, negative = earlier")
    ax.set_title(XY_TITLE, fontsize=16, pad=14)
    ax.yaxis.grid(True, linestyle=":", linewidth=0.8, color="#cfcfcf")
    ax.set_axisbelow(True)
    legend = ax.legend(
        loc="upper center",
        bbox_to_anchor=(0.5, -0.16),
        ncol=1,
        frameon=True,
        edgecolor="#b5b5b5",
        fontsize=14,
    )
    legend.get_frame().set_linewidth(0.8)
    legend.get_frame().set_facecolor("white")
    ax.text(
        0.5,
        -0.34,
        "Whisker on each circle: tail 0 up to tail 9 "
        "(day 1 +%.1f ms, day 2 +%.1f ms, day 3 +%.1f ms)."
        % tuple(whisker_up),
        transform=ax.transAxes,
        ha="center",
        va="top",
        fontsize=14,
        color="#1a1a1a",
        clip_on=False,
    )
    _save(fig, path)


def plot_xyz(path):
    send80_t0 = [d[2] for d in DAYS]
    stamps = [d[5] for d in DAYS]
    ranks = [d[6] for d in DAYS]
    names = ["day 1", "day 2", "day 3"]

    fig = plt.figure(figsize=(12.8, 9.4), dpi=150)
    fig.patch.set_facecolor("white")
    ax = fig.add_subplot(111, projection="3d")
    ax.set_facecolor("white")
    ax.set_proj_type("ortho")
    # Pulled-back corner view: day labels sit off the markers and off each other.
    ax.view_init(elev=22, azim=-58)
    ax.dist = 11

    ax.plot(
        send80_t0,
        stamps,
        ranks,
        color=AIM,
        linewidth=2.3,
        zorder=2,
    )
    ax.scatter(
        send80_t0,
        stamps,
        ranks,
        color=AIM,
        s=110,
        depthshade=False,
        edgecolors=AIM_EDGE,
        linewidths=1.2,
        zorder=3,
    )
    # Lift labels off the markers. The corner view keeps the three words apart.
    for x, y, z, name in zip(send80_t0, stamps, ranks, names):
        ax.text(
            x,
            y,
            z + 420,
            "  " + name,
            fontsize=15,
            ha="left",
            va="bottom",
            color="#1a1a1a",
            zorder=5,
        )

    ax.set_xlim(-650, -220)
    ax.set_ylim(20, 660)
    ax.set_zlim(1400, 14200)
    # Few ticks: a 14 pt label on the foreshortened X axis otherwise collides.
    ax.set_xticks([-600, -450, -300])
    ax.set_yticks([100, 300, 500])
    ax.set_zticks([2000, 6000, 10000, 14000])
    ax.set_xlabel("+80 send, tail 0 (ms before 08:45)", fontsize=14, labelpad=38)
    ax.set_ylabel("best-shot OMS stamp (ms)", fontsize=14, labelpad=30)
    ax.set_zlabel("best rank", fontsize=14, labelpad=16)
    ax.set_title(XYZ_TITLE, fontsize=16, pad=16)
    ax.tick_params(axis="x", labelsize=14, pad=4)
    ax.tick_params(axis="y", labelsize=14, pad=4)
    ax.tick_params(axis="z", labelsize=14, pad=4)

    for axis in (ax.xaxis, ax.yaxis, ax.zaxis):
        axis.set_pane_color((1, 1, 1, 1))
        axis.line.set_color("#222222")

    handle = Line2D(
        [0],
        [0],
        color=AIM,
        marker="o",
        markersize=10,
        markerfacecolor=AIM,
        markeredgecolor=AIM_EDGE,
        linewidth=2.3,
        label="three mornings, joined in day order",
    )
    legend = ax.legend(
        handles=[handle],
        loc="upper left",
        frameon=True,
        edgecolor="#b5b5b5",
        fontsize=14,
    )
    legend.get_frame().set_linewidth(0.8)
    legend.get_frame().set_facecolor("white")
    _save(fig, path)


def main():
    _apply_fonts()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    plot_xy(OUT_DIR / "overview_xy.png")
    plot_xyz(OUT_DIR / "overview_xyz.png")
    (OUT_DIR / "overview.md").write_text(AXIS_NOTES)


if __name__ == "__main__":
    main()
