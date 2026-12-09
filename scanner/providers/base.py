"""Provider contract.

Every data source returns bars as dicts: {"t": tz-aware datetime, "o","h","l","c","v"}
and splits them into sessions (one list per US trading day, RTH only, completed
bars only). That is the only shape the strategy and the card know about, so
swapping Webull for Alpaca or a fixture file changes nothing downstream.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


class ProviderError(RuntimeError):
    pass


def normalize_bars(raw: list[dict]) -> list[dict]:
    out = []
    for b in raw:
        try:
            out.append(
                {
                    "t": b["t"],
                    "o": float(b["o"]),
                    "h": float(b["h"]),
                    "l": float(b["l"]),
                    "c": float(b["c"]),
                    "v": float(b["v"]),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda x: x["t"])
    return out


def split_sessions(bars: list[dict], now: datetime | None = None, bar_minutes: int = 5) -> list[list[dict]]:
    """Group bars by NY calendar day and keep RTH, completed bars only."""
    now = now or datetime.now(NY)
    now = now.astimezone(NY)
    by_day: dict = {}
    for b in bars:
        local = b["t"].astimezone(NY)
        if not (local.hour * 60 + local.minute) >= 9 * 60 + 30:
            continue
        if local.hour * 60 + local.minute >= 16 * 60:
            continue
        if local + timedelta(minutes=bar_minutes) > now:  # forming bar, not closed yet
            continue
        by_day.setdefault(local.date(), []).append(b)
    return [by_day[d] for d in sorted(by_day)]
