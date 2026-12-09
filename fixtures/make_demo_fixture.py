"""Build the offline demo session used by tests, --replay and the example card.

Shape: a small-cap that popped at the open, faded, built a tight base under the
high, undercut the base floor by a few cents and closed back above it on
expanding volume - the pattern the scanner is looking for.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
BAR = timedelta(minutes=5)


def bar(t, o, h, l, c, v):
    return [t.isoformat(), round(o, 4), round(h, 4), round(l, 4), round(c, 4), int(v)]


def session(date: datetime, seed: int, pop: float = 0.63, base_lo: float = 0.5420, base_hi: float = 0.5560, vol_mult: float = 1.0):
    rnd = random.Random(seed)
    bars = []
    t = date
    price = 0.5200
    for i in range(6):
        target = 0.5200 + (pop - 0.5200) * (i + 1) / 6
        o = price
        c = target * (1 + rnd.uniform(-0.004, 0.004))
        h = max(o, c) * (1 + rnd.uniform(0.002, 0.012))
        l = min(o, c) * (1 - rnd.uniform(0.002, 0.008))
        bars.append(bar(t, o, h, l, c, rnd.randint(380_000, 700_000) * vol_mult))
        price = c
        t += BAR
    for i in range(7):
        target = price - (price - (base_hi + 0.004)) * (i + 1) / 7
        o = price
        c = target * (1 + rnd.uniform(-0.006, 0.002))
        h = max(o, c) * (1 + rnd.uniform(0.001, 0.006))
        l = min(o, c) * (1 - rnd.uniform(0.001, 0.007))
        bars.append(bar(t, o, h, l, c, rnd.randint(180_000, 320_000) * vol_mult))
        price = c
        t += BAR
    for i in range(7):
        o = price
        c = o * (1 + rnd.uniform(-0.008, 0.004))
        c = min(max(c, base_lo + 0.0005), base_hi)
        h = max(o, c) * (1 + rnd.uniform(0.001, 0.005))
        l = min(o, c) * (1 - rnd.uniform(0.001, 0.005))
        l = max(l, base_lo - 0.0015)
        bars.append(bar(t, o, h, l, c, rnd.randint(90_000, 170_000) * vol_mult))
        price = c
        t += BAR
    for i in range(6):
        o = price
        c = min(max(o * (1 + rnd.uniform(-0.004, 0.004)), base_lo), base_hi)
        h = min(max(o, c) * (1 + rnd.uniform(0.001, 0.004)), base_hi)
        l = max(min(o, c) * (1 - rnd.uniform(0.001, 0.004)), base_lo)
        bars.append(bar(t, o, h, l, c, rnd.randint(60_000, 110_000) * vol_mult))
        price = c
        t += BAR
    o = price
    l = base_lo - 0.0035
    c = base_lo + 0.0055
    h = c + 0.0015
    bars.append(bar(t, o, h, l, c, rnd.randint(300_000, 360_000) * vol_mult))
    price = c
    t += BAR
    while t.hour * 60 + t.minute < 16 * 60:
        o = price
        drift = 0.0022 if rnd.random() > 0.42 else -0.0016
        c = o * (1 + drift + rnd.uniform(-0.003, 0.003))
        h = max(o, c) * (1 + rnd.uniform(0.001, 0.006))
        l = min(o, c) * (1 - rnd.uniform(0.001, 0.006))
        bars.append(bar(t, o, h, l, c, rnd.randint(50_000, 220_000) * vol_mult))
        price = c
        t += BAR
    return bars


def build(path: str) -> None:
    days = [datetime(2026, 12, d, 9, 30, tzinfo=NY) for d in (2, 3, 4, 7, 8, 9)]
    sessions = []
    for i, day in enumerate(days):
        last = i == len(days) - 1
        sessions.append(
            {
                "date": day.date().isoformat(),
                "bars": session(day, seed=100 + i, pop=0.63 if last else 0.5600,
                                vol_mult=1.0 if last else 0.45),
            }
        )
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"symbol": "AUID", "sessions": sessions}, fh)
    print("wrote", path, sum(len(s["bars"]) for s in sessions), "bars")


if __name__ == "__main__":
    import sys
    build(sys.argv[1] if len(sys.argv) > 1 else "fixtures/demo_auid.json")
