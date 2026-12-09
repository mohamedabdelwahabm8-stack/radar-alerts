"""Build 1-minute and 5-minute bars from polled snapshots.

Free data plans do not serve recent intraday bars: Alpaca's IEX feed answers
historical bar requests with data that is roughly an hour behind. The bot
already polls a snapshot for every symbol in its universe once a minute, and a
snapshot carries the cumulative volume traded so far today. The difference
between two consecutive snapshots is the volume traded in between, so the bars
can be built locally from the poll stream.

State layout (all ISO strings, JSON friendly):

    state["vol"] = {
      "cum":   {symbol: [cumulative_volume, iso_ts]},
      "min":   {symbol: {iso_minute: [volume, open, high, low, close]}},
      "bars5": {symbol: [[iso_start, open, high, low, close, volume], ...]},
      "last1": {symbol: [volume, iso_minute]},
    }

Only completed minutes and completed 5-minute windows are kept, so nothing
downstream has to think about forming bars.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

MIN = timedelta(minutes=1)
BAR = timedelta(minutes=5)
KEEP_BARS = 120  # per symbol, ~ two sessions of 5-minute bars


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc)
    if not value:
        return None
    text = re.sub(r"\.(\d{6})\d+", r".\1", str(value))
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except ValueError:
        return None


def _floor(value: datetime, step: timedelta) -> datetime:
    if step == BAR:
        return value.replace(minute=value.minute - value.minute % 5, second=0, microsecond=0)
    return value.replace(second=0, microsecond=0)


def _num(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None  # reject NaN


def ensure(state: dict) -> dict:
    vol = state.setdefault("vol", {})
    vol.setdefault("cum", {})
    vol.setdefault("min", {})
    vol.setdefault("bars5", {})
    vol.setdefault("last1", {})
    return vol


def observe(state: dict, rows: list[dict], now: datetime) -> None:
    """Fold one poll of snapshot rows into the minute and 5-minute series."""
    vol = ensure(state)
    now = now.astimezone(timezone.utc)
    now_min = _floor(now, MIN)

    for row in rows:
        symbol = row.get("symbol")
        price = _num(row.get("price"))
        cum = _num(row.get("volume"))
        if not symbol or price is None or cum is None:
            continue
        symbol = str(symbol).upper()
        prev = vol["cum"].get(symbol)
        vol["cum"][symbol] = [cum, now_min.isoformat()]
        if not prev:
            continue
        prev_cum, prev_at = _num(prev[0]), _parse(prev[1])
        if prev_cum is None or prev_at is None:
            continue
        delta = cum - prev_cum
        if delta <= 0:  # no trade, or the counter reset on a new session
            continue
        start = _floor(prev_at, MIN)
        span = int((now_min - start) / MIN)
        if span <= 0:
            continue
        span = min(span, 5)  # a long gap is spread over at most 5 minutes
        per = delta / span
        buckets = vol["min"].setdefault(symbol, {})
        for i in range(1, span + 1):
            key = (start + i * MIN).isoformat()
            bucket = buckets.get(key)
            if bucket is None:
                buckets[key] = [per, price, price, price, price]
            else:
                bucket[0] += per
                bucket[2] = max(bucket[2], price)
                bucket[3] = min(bucket[3], price)
                bucket[4] = price

    _compact(vol, now_min)


def _compact(vol: dict, now_min: datetime) -> None:
    """Move finished minutes into their 5-minute window, and close windows."""
    for symbol, buckets in list(vol["min"].items()):
        for key in sorted(buckets):
            minute = _parse(key)
            if minute is None or minute + MIN > now_min:
                continue  # still forming
            window = _floor(minute, BAR)
            bars = vol["bars5"].setdefault(symbol, [])
            target = None
            for bar in bars:
                if _parse(bar[0]) == window:
                    target = bar
                    break
            if target is None:
                bars.append([window.isoformat(), buckets[key][1], buckets[key][2], buckets[key][3], buckets[key][4], buckets[key][0]])
            else:
                target[1] = min(target[1], buckets[key][1])
                target[2] = max(target[2], buckets[key][2])
                target[3] = min(target[3], buckets[key][3])
                target[4] = buckets[key][4]
                target[5] += buckets[key][0]
            vol["last1"][symbol] = [buckets[key][0], key]
            del buckets[key]
        if not buckets:
            vol["min"].pop(symbol, None)
        bars = vol["bars5"].get(symbol)
        if bars:
            bars.sort(key=lambda b: b[0])
            if len(bars) > KEEP_BARS:
                vol["bars5"][symbol] = bars[-KEEP_BARS:]


def seed(state: dict, bars_map: dict[str, list[dict]], now: datetime) -> int:
    """Preload 5-minute bars from the provider once, so the volume rule has a
    baseline at startup. Existing locally built bars are never replaced."""
    vol = ensure(state)
    now = now.astimezone(timezone.utc)
    added = 0
    for symbol, bars in (bars_map or {}).items():
        symbol = str(symbol).upper()
        existing = {b[0] for b in vol["bars5"].get(symbol, [])}
        target = vol["bars5"].setdefault(symbol, [])
        for bar in bars or []:
            start = _parse(bar.get("t"))
            if start is None:
                continue
            start = _floor(start, BAR)
            if start + BAR > now:
                continue  # forming
            key = start.isoformat()
            if key in existing:
                continue
            target.append([key, bar["o"], bar["h"], bar["l"], bar["c"], bar["v"]])
            existing.add(key)
            added += 1
        target.sort(key=lambda b: b[0])
        if len(target) > KEEP_BARS:
            vol["bars5"][symbol] = target[-KEEP_BARS:]
    return added


def bars_map(state: dict, symbols=None) -> dict[str, list[dict]]:
    """Closed 5-minute bars in the shape the strategy expects."""
    vol = state.get("vol") or {}
    stored = vol.get("bars5") or {}
    wanted = [str(s).upper() for s in symbols] if symbols else list(stored)
    out: dict[str, list[dict]] = {}
    for symbol in wanted:
        rows = stored.get(symbol) or []
        if not rows:
            continue
        out[symbol] = [
            {
                "t": _parse(r[0]),
                "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5],
            }
            for r in rows
            if _parse(r[0]) is not None
        ]
    return out


def minute_volume(state: dict, symbol: str) -> float | None:
    vol = state.get("vol") or {}
    entry = (vol.get("last1") or {}).get(str(symbol).upper())
    return _num(entry[0]) if entry else None


def has_bars(state: dict) -> bool:
    return bool((state.get("vol") or {}).get("bars5"))
