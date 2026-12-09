"""Indicator maths for 5-minute bars.

A bar is a plain dict:
    {"t": datetime (tz-aware), "o": float, "h": float, "l": float,
     "c": float, "v": float}

Everything here is pure: no I/O, no globals, easy to unit-test.
"""
from __future__ import annotations

from datetime import datetime, time
from statistics import mean
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)


def typical(bar: dict) -> float:
    return (bar["h"] + bar["l"] + bar["c"]) / 3.0


def session_vwap(bars: list[dict]) -> float | None:
    """Cumulative VWAP from the session open using typical price."""
    num = 0.0
    den = 0.0
    for b in bars:
        num += typical(b) * b["v"]
        den += b["v"]
    return num / den if den > 0 else None


def true_range(prev_close: float, bar: dict) -> float:
    return max(bar["h"] - bar["l"], abs(bar["h"] - prev_close), abs(bar["l"] - prev_close))


def atr(bars: list[dict], n: int = 14) -> float | None:
    """Simple mean of the last n true ranges (fast, stable enough for 5m)."""
    if len(bars) < 2:
        return None
    trs = [true_range(bars[i - 1]["c"], bars[i]) for i in range(1, len(bars))]
    trs = trs[-n:]
    return mean(trs) if trs else None


def volume_ratio(bars: list[dict], n: int = 20) -> float | None:
    """Last completed bar volume / mean volume of the n bars before it."""
    if len(bars) < n + 1:
        return None
    base = bars[-(n + 1):-1]
    m = mean(b["v"] for b in base)
    return bars[-1]["v"] / m if m > 0 else None


def volume_speed(bars: list[dict], minutes: int = 5) -> float | None:
    """Shares per minute on the last completed bar."""
    if not bars:
        return None
    return bars[-1]["v"] / minutes


def liquidity_speed(bars: list[dict], minutes: int = 5) -> float | None:
    """Dollar value per minute on the last completed bar."""
    if not bars:
        return None
    return typical(bars[-1]) * bars[-1]["v"] / minutes


def minute_of_session(bar: dict) -> int:
    """Minutes elapsed since the 09:30 ET open (can exceed 390 on bad data)."""
    local = bar["t"].astimezone(NY)
    return (local.hour * 60 + local.minute) - (RTH_OPEN.hour * 60 + RTH_OPEN.minute)


def cum_volume(bars: list[dict]) -> float:
    return sum(b["v"] for b in bars)


def rvol(session_bars: list[dict], baseline_sessions: list[list[dict]]) -> float | None:
    """Relative volume, IEX-consistent.

    Today's cumulative volume up to the last completed bar, divided by the
    average cumulative volume of the prior sessions *at the same point of the
    session*. Comparing IEX volume to an IEX baseline keeps the ratio honest on
    the free data plan (absolute numbers are a fraction of consolidated tape).
    """
    if not session_bars or not baseline_sessions:
        return None
    cutoff = minute_of_session(session_bars[-1])
    today = cum_volume(session_bars)
    if today <= 0:
        return None
    samples = []
    for sess in baseline_sessions:
        if not sess:
            continue
        part = [b for b in sess if minute_of_session(b) <= cutoff]
        if len(part) >= max(6, int(0.4 * len(session_bars))):
            samples.append(cum_volume(part))
    if not samples:
        return None
    base = mean(samples)
    return today / base if base > 0 else None


def day_dollar_volume(bars: list[dict]) -> float:
    return sum(typical(b) * b["v"] for b in bars)


def is_rth(bar: dict) -> bool:
    local = bar["t"].astimezone(NY)
    return RTH_OPEN <= local.time() < RTH_CLOSE
