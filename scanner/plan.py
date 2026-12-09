"""Plan card for a name that just broke out of a base.

The shape he asked for: a buy zone that is the base it broke out of, floor to
breakout level; a stop inside a 5-8% band under the top of the zone, placed by
the base floor and the name's own volatility; and a fixed 5/10/15/25% target
ladder, because these are penny and small-cap names where a chart level two
dollars away is noise. Real resistance that sits under a rung is named in the
card instead of dropping the rung.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from statistics import mean
from zoneinfo import ZoneInfo

from . import indicators as ind
from .movers import fmt_money, fmt_price, pct_change
from .providers.base import split_sessions

NY = ZoneInfo("America/New_York")
RUNGS = (5.0, 10.0, 15.0, 25.0)


def stop_for(zone_lo: float, zone_hi: float, atr: float, cfg: dict | None = None):
    """Stop under the top of the zone, inside the 5-8% band.

    The distance is placed by the base floor plus half an ATR, so a quiet name
    with a tight base gets the tight end of the band and a jumpy one the wide
    end, but it never leaves the band. Returns (stop, pct, note, atr_pct, base_dist).
    """
    cfg = cfg or {}
    lo_band = float(cfg.get("plan_stop_min_pct", 5.0))
    hi_band = float(cfg.get("plan_stop_max_pct", 8.0))
    atr_pct = atr / zone_hi * 100.0 if zone_hi else 0.0
    base_dist = (zone_hi - zone_lo) / zone_hi * 100.0 if zone_hi else 0.0
    wanted = base_dist + 0.5 * atr_pct
    pct = min(hi_band, max(lo_band, wanted))
    stop = zone_hi * (1.0 - pct / 100.0)
    if wanted < lo_band:
        note = f"الوقف ضيّق على {pct:.1f}% لأن القاعدة ضيقة وATR صغير ({atr_pct:.1f}%)"
    elif wanted > hi_band:
        note = f"الوقف واسع على {pct:.1f}% لأن ATR السهم كبير ({atr_pct:.1f}%)"
    else:
        note = f"الوقف جوّه النطاق ({pct:.1f}%) لأن قاع القاعدة على {base_dist:.1f}% وATR {atr_pct:.1f}%"
    return stop, pct, note, atr_pct, base_dist


@dataclass
class Base:
    lo: float
    hi: float
    bars: int
    bars_since: int
    brk_time: datetime
    brk_volume: float
    base_volume: float

    @property
    def range_pct(self) -> float:
        return (self.hi - self.lo) / self.hi * 100.0 if self.hi else 0.0


@dataclass
class Plan:
    symbol: str
    price: float
    day_pct: float | None
    base: Base
    stop: float
    stop_pct: float
    stop_note: str
    targets: list[tuple[float, float, str]]     # price, pct from zone top, note
    vwap: float | None
    support: float | None
    resistance: float | None
    why: str
    at: datetime
    liquidity: float | None = None
    # the day percentage comes from the consolidated previous close, and the
    # card has to say when the mark behind it is a delayed consolidated print
    delayed: bool = False
    delay_minutes: int | None = None

    @property
    def above_base_pct(self) -> float | None:
        if not self.base.hi:
            return None
        return (self.price / self.base.hi - 1.0) * 100.0

    def to_dict(self) -> dict:
        return {
            "kind": "plan",
            "symbol": self.symbol,
            "price": self.price,
            "zone_lo": self.base.lo,
            "zone_hi": self.base.hi,
            "stop": self.stop,
            "stop_pct": round(self.stop_pct, 2),
            "targets": [{"price": p, "pct": pct, "note": note} for p, pct, note in self.targets],
            "vwap": self.vwap,
            "support": self.support,
            "resistance": self.resistance,
            "at": self.at.isoformat(),
            "day_pct": round(self.day_pct, 2) if self.day_pct is not None else None,
            "delayed": self.delayed,
            "delay_minutes": self.delay_minutes,
        }


def find_base(today: list[dict], max_range_pct: float = 2.0,
              sizes=(6, 5, 4, 3)) -> Base | None:
    """The tightest base broken to the upside most recently today.

    Walks back from the last bar to the newest breakout, then keeps the tightest
    range it can find at that breakout, so the zone is the consolidation the name
    actually left rather than the drift before it.
    """
    for i in range(len(today) - 1, max(len(today) - 26, 0), -1):
        best: Base | None = None
        for bl in sizes:
            j = i - bl
            if j < 0:
                continue
            base = today[j:i]
            hi = max(b["h"] for b in base)
            lo = min(b["l"] for b in base)
            if hi <= 0 or (hi - lo) / hi * 100.0 > max_range_pct:
                continue
            avgv = mean(b["v"] for b in base) or 0.0
            brk = today[i]
            if brk["c"] <= hi:
                continue
            if avgv and brk["v"] < 1.3 * avgv:
                continue
            candidate = Base(lo=lo, hi=hi, bars=bl, bars_since=len(today) - 1 - i,
                             brk_time=brk["t"], brk_volume=brk["v"], base_volume=avgv)
            if best is None or (candidate.range_pct, -candidate.bars) < (best.range_pct, -best.bars):
                best = candidate
        if best is not None:
            return best
    return None


def _swings(bars: list[dict]) -> list[float]:
    out = []
    for k in range(2, len(bars) - 2):
        h = bars[k]["h"]
        if h > bars[k - 1]["h"] and h >= bars[k + 1]["h"]:
            out.append(h)
    return out


def build_plan(symbol: str, today: list[dict], prior_sessions: list[list[dict]],
               price: float, cfg: dict | None = None, now: datetime | None = None,
               liquidity: float | None = None, day_pct: float | None = None,
               delayed: bool = False, delay_minutes: int | None = None) -> Plan | None:
    cfg = cfg or {}
    now = now or datetime.now(NY)
    if len(today) < 6:
        return None
    base = find_base(today)
    if base is None:
        return None
    if price < base.hi or price > base.hi * 1.05:
        return None   # back under the level it broke, or already chased too far past it

    zone_lo, zone_hi = base.lo, base.hi
    atr = ind.atr(today, 14) or 0.0
    atr_pct = atr / zone_hi * 100.0 if zone_hi else 0.0

    stop, stop_pct, stop_note, atr_pct, base_dist = stop_for(zone_lo, zone_hi, atr, cfg)

    # real levels: prior-day high plus 5-minute swing highs of the last sessions
    real: list[float] = []
    if prior_sessions:
        real.append(max(b["h"] for b in prior_sessions[-1]))
    real.extend(_swings([b for s in prior_sessions[-2:] for b in s] + today))
    real = sorted({round(x, 4) for x in real if x > zone_hi})

    targets = []
    for rung in cfg.get("plan_rungs") or list(RUNGS):
        level = zone_hi * (1.0 + rung / 100.0)
        note = ""
        near = [x for x in real if level * 0.985 <= x < level]
        if near:
            note = f"مقاومة على {fmt_price(max(near))} قبلها"
        targets.append((level, rung, note))

    vwap = ind.session_vwap(today)
    support = zone_lo
    if vwap and vwap < zone_lo:
        support = max(vwap, zone_lo)
    above = [x for x in real if x > price]
    resistance = min(above) if above else None

    brk_t = base.brk_time.astimezone(NY).strftime("%H:%M")
    why = (f"قاعدة {base.bars * 5} دقيقة بين {fmt_price(zone_lo)} و{fmt_price(zone_hi)} "
           f"اتكسرت {brk_t} على {base.brk_volume/1000:.1f}K سهم مقابل متوسط "
           f"{base.base_volume/1000:.1f}K")

    return Plan(symbol=symbol, price=price, day_pct=day_pct, base=base, stop=round(stop, 4),
                stop_pct=stop_pct, stop_note=stop_note, targets=targets, vwap=vwap,
                support=support, resistance=resistance, why=why, at=now, liquidity=liquidity,
                delayed=delayed, delay_minutes=delay_minutes)


def plan_from_bars(symbol: str, bars: list[dict], price: float, cfg: dict | None = None,
                   now: datetime | None = None, liquidity: float | None = None,
                   day_pct: float | None = None, delayed: bool = False,
                   delay_minutes: int | None = None) -> Plan | None:
    now = now or datetime.now(NY)
    sessions = split_sessions(bars, now)
    if not sessions:
        return None
    return build_plan(symbol, sessions[-1], sessions[:-1], price, cfg, now, liquidity,
                      day_pct=day_pct, delayed=delayed, delay_minutes=delay_minutes)


def format_plan(plan: Plan, cfg: dict | None = None) -> str:
    cfg = cfg or {}
    p = plan
    lines = [
        f"🧭 خطة {p.symbol}",
        f"🔹 الرمز | {p.symbol}",
        f"🔹 الحالة | كسر قاعدة {p.base.bars * 5} دقيقة",
        "🟢 الاتجاه | صعود",
    ]
    # the day percentage is not optional: he publishes it. It is measured from
    # the consolidated previous close, never from an IEX-only one.
    if p.day_pct is not None:
        lines.append(f"💰 السعر الحالي | {fmt_price(p.price)} ({p.day_pct:+.1f}% اليوم)")
    else:
        lines.append(f"💰 السعر الحالي | {fmt_price(p.price)}")
        lines.append("⚠️ نسبة اليوم | مش متاحة (مفيش إغلاق مجمع للجلسة السابقة)")
    above = p.above_base_pct
    if above is not None:
        lines.append(f"📊 فوق القاعدة | {above:+.1f}%")
    if p.delayed and p.delay_minutes:
        lines.append(f"⏱ البيانات | سعر مجمع متأخر ~{p.delay_minutes} دقيقة")
    lines.append(f"🟦 منطقة الشراء | {fmt_price(p.base.lo)} - {fmt_price(p.base.hi)}")
    lines.append(f"🛑 الوقف | {fmt_price(p.stop)} (خسارة {p.stop_pct:.1f}% من أعلى المنطقة)")
    for i, (level, rung, note) in enumerate(p.targets, start=1):
        tail = f" | {note}" if note else ""
        lines.append(f"🎯 هدف {i} | {fmt_price(level)} (+{rung:.0f}% من المنطقة){tail}")
    # staged exit, computed from this card's own numbers
    if p.targets:
        t1 = p.targets[0][0]
        t2 = p.targets[1][0] if len(p.targets) > 1 else None
        if t2 is not None:
            lines.append(f"📤 الخروج | ثلث عند {fmt_price(t1)}، ثلث عند {fmt_price(t2)}، والباقي بيلاحق الوقف")
        else:
            lines.append(f"📤 الخروج | ثلث عند {fmt_price(t1)}، والباقي بيلاحق الوقف")
        lines.append(
            f"🛑 إدارة الوقف | بعد أول هدف انقل الوقف لأعلى المنطقة ({fmt_price(p.base.hi)})، "
            f"واخرج لو شمعة 5 دقايق قفلت تحت الوقف"
        )
    if p.vwap:
        lines.append(f"📈 VWAP | {fmt_price(p.vwap)}")
    if p.support:
        lines.append(f"🟢 دعم قريب | {fmt_price(p.support)}")
    lines.append(f"🔴 مقاومة قريبة | {fmt_price(p.resistance) if p.resistance else 'مفيش مقاومة قريبة'}")
    lines.append(f"⚖️ {p.stop_note}")
    lines.append(f"📝 ليه المنطقة هنا | {p.why}")
    lines.append(f"⏰ الوقت | {p.at.astimezone(NY).strftime('%H:%M')}")
    return "\n".join(lines)
