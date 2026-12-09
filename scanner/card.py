"""Render the signal card: dark 5-minute chart with the buy zone, stop and
target ladder drawn on it, in the style of the reference card.

One function: render_card(signal, bars, path) -> path
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import NullLocator

NY = ZoneInfo("America/New_York")

BG = "#080c12"
PANEL = "#111823"
UP = "#26a69a"
DOWN = "#ef5350"
GOLD = "#f2b632"
BLUE = "#4d9bff"
ZONE = "#1f7a4d"
RED = "#ff4d4f"
TEXT = "#e8eef6"
MUTED = "#8b98a8"
BOX = "#161d29"
EDGE = "#26303f"

plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "figure.facecolor": BG,
        "axes.facecolor": BG,
        "savefig.facecolor": BG,
    }
)


def _price_str(px: float) -> str:
    return f"${px:,.4f}" if px < 1 else f"${px:,.2f}"


def _avoid_overlap(labels: list[tuple[float, str, str, str]], min_gap: float) -> list[tuple[float, str, str, str]]:
    """Nudge right-edge labels apart so none of them collide.

    labels: (y, text, color, weight) sorted by y ascending.
    """
    if not labels:
        return labels
    labels = sorted(labels, key=lambda x: x[0])
    out = [list(labels[0])]
    for y, text, color, weight in labels[1:]:
        prev_y = out[-1][0]
        if y - prev_y < min_gap:
            y = prev_y + min_gap
        out.append([y, text, color, weight])
    return [tuple(x) for x in out]


def render_card(
    signal,
    bars: list[dict],
    out_path: str,
    source_label: str = "Webull",
    visible_bars: int = 52,
    subtitle: str = "5-Minute Setup",
) -> str:
    bars = bars[-visible_bars:]
    n = len(bars)
    if n < 5:
        raise ValueError("not enough bars to draw")

    fig = plt.figure(figsize=(12.8, 8.0), dpi=100)
    ax = fig.add_axes([0.045, 0.225, 0.885, 0.665])
    axv = fig.add_axes([0.045, 0.085, 0.885, 0.105], sharex=ax)

    x = list(range(n))
    right = n + 8.6
    line_end = n + 5.0   # target/stop lines stop where the label gutter starts
    ax.set_xlim(-1.2, right)
    lows = [b["l"] for b in bars]
    highs = [b["h"] for b in bars]
    y_lo = min(min(lows), signal.stop) * 0.994
    y_hi = max(max(highs), signal.targets[-1]) * 1.006
    ax.set_ylim(y_lo, y_hi)

    for spine in ("top", "right", "left", "bottom"):
        ax.spines[spine].set_visible(False)
        axv.spines[spine].set_visible(False)
    ax.yaxis.set_major_locator(NullLocator())
    ax.xaxis.set_major_locator(NullLocator())
    axv.yaxis.set_major_locator(NullLocator())
    axv.xaxis.set_major_locator(NullLocator())
    ax.tick_params(length=0, labelbottom=False, labelleft=False)
    axv.tick_params(length=0, labelbottom=False, labelleft=False)

    # buy zone band
    ax.axhspan(signal.zone_lo, signal.zone_hi, color=ZONE, alpha=0.38, zorder=0, lw=0)
    zone_mid = (signal.zone_lo + signal.zone_hi) / 2.0

    # target ladder
    for tgt in signal.targets:
        ax.hlines(tgt, xmin=-1.2, xmax=line_end, color=GOLD, lw=0.9, alpha=0.75, zorder=1)
    # stop + vwap
    ax.hlines(signal.stop, xmin=-1.2, xmax=line_end, color=RED, lw=1.5, alpha=0.95, zorder=1)
    if signal.vwap:
        ax.hlines(signal.vwap, xmin=-1.2, xmax=line_end, color=BLUE, lw=1.3, alpha=0.95, zorder=1)

    # candles
    for i, b in enumerate(bars):
        color = UP if b["c"] >= b["o"] else DOWN
        ax.vlines(i, b["l"], b["h"], color=color, lw=1.0, zorder=3)
        body_lo = min(b["o"], b["c"])
        height = max(abs(b["c"] - b["o"]), (y_hi - y_lo) * 0.0050)
        ax.add_patch(Rectangle((i - 0.34, body_lo), 0.68, height, color=color, lw=0, zorder=4))

    # right-edge labels, de-collided
    span = y_hi - y_lo
    gap = span * 0.036
    labels = [(tgt, f"T{i}  {_price_str(tgt)}", GOLD, "bold") for i, tgt in enumerate(signal.targets, start=1)]
    if signal.vwap:
        labels.append((signal.vwap, f"VWAP  {_price_str(signal.vwap)}", BLUE, "bold"))
    labels.append((signal.stop, f"STOP  {_price_str(signal.stop)}", RED, "bold"))
    labels.append((bars[-1]["c"], f"{_price_str(bars[-1]['c'])}", MUTED, "normal"))
    for y, text, color, weight in _avoid_overlap(labels, gap):
        ax.text(
            right - 0.25,
            y,
            text,
            color=color,
            fontsize=11.5,
            fontweight=weight,
            va="center",
            ha="right",
            zorder=7,
            bbox=dict(facecolor=BOX, edgecolor=EDGE, linewidth=0.8, pad=2.6, alpha=0.96),
        )

    # buy zone caption
    ax.text(
        -0.6,
        zone_mid,
        f"BUY ZONE  {_price_str(signal.zone_lo)} - {_price_str(signal.zone_hi)}",
        color="white",
        fontsize=14.5,
        fontweight="bold",
        va="center",
        ha="left",
        zorder=8,
    )

    # volume panel
    vmax = max(b["v"] for b in bars) or 1.0
    for i, b in enumerate(bars):
        axv.bar(i, b["v"], width=0.68, color=UP if b["c"] >= b["o"] else DOWN, alpha=0.9, lw=0)
    axv.set_ylim(0, vmax * 1.12)
    axv.axhline(vmax * 1.04, color=EDGE, lw=0.8)

    stamp = signal.bar_time.astimezone(NY).strftime("%Y-%m-%d %H:%M") + " NY"
    fig.text(0.045, 0.935, f"{signal.symbol}  |  {subtitle}", color=TEXT, fontsize=27, fontweight="bold", va="center")
    fig.text(0.93, 0.935, stamp, color=MUTED, fontsize=12, ha="right", va="center")
    fig.text(
        0.045,
        0.032,
        "Green candle = buying pressure  |  Red candle = selling pressure",
        color=MUTED,
        fontsize=11.5,
    )
    fig.text(0.93, 0.032, f"Source: {source_label}", color=MUTED, fontsize=11.5, ha="right")

    fig.savefig(out_path, facecolor=BG)
    plt.close(fig)
    return out_path
