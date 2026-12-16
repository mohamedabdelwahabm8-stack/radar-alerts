"""The 5% mover alert.

Simple by design: given a batch of snapshots, find the symbols that moved at
least N% from the previous close with at least N dollars of turnover, and turn
each one into a single line of text. No chart, no targets.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


@dataclass
class Mover:
    symbol: str
    pct: float
    price: float
    prev_close: float | None
    dollar_volume: float
    at: datetime
    # where the mark and the previous close came from, so a delayed number is
    # never presented as a live one
    price_src: str = "iex"
    delayed: bool = False
    delay_minutes: int | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["at"] = self.at.isoformat()
        return d


@dataclass
class VolumeSpike:
    symbol: str
    multiple: float
    price: float
    bar_volume: float
    dollar_volume: float
    at: datetime

    def to_dict(self) -> dict:
        d = asdict(self)
        d["at"] = d["at"].isoformat()
        return d


_FRACTION = re.compile(r"\.(\d{6})\d+")


def parse_ts(value):
    """Tolerant ISO parser: Alpaca sends nanoseconds, fromisoformat stops at six."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = _FRACTION.sub(r".\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _num(value, default=None):
    if value is None or value == "":
        return default
    try:
        return float(str(value).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return default


def parse_snapshot_rows(body) -> list[dict]:
    """Normalise a snapshot response from either provider into flat rows.

    Webull: [{"symbol","price","pre_close","change_ratio","volume","turnover",...}]
            change_ratio arrives as a fraction ("0.0082").
    Alpaca: {"AAPL": {"dailyBar": {...}, "prevDailyBar": {...}, ...}}
    """
    rows: list[dict] = []

    if isinstance(body, dict) and body and all(isinstance(v, dict) for v in body.values()) \
            and "dailyBar" in next(iter(body.values()), {}):
        for symbol, snap in body.items():
            daily = snap.get("dailyBar") or {}
            prev = snap.get("prevDailyBar") or {}
            price = _num(daily.get("c"))
            prev_close = _num(prev.get("c"))
            volume = _num(daily.get("v"), 0.0)
            vw = _num(daily.get("vw")) or price
            trade = snap.get("latestTrade") or {}
            quote = snap.get("latestQuote") or {}
            rows.append(
                {
                    "symbol": str(symbol).upper(),
                    "price": price,
                    "prev_close": prev_close,
                    "change_ratio": None,
                    "volume": volume,
                    "dollar_volume": (volume or 0.0) * (vw or 0.0),
                    "ts": trade.get("t") or daily.get("t"),
                    "last_trade_price": _num(trade.get("p")),
                    "last_trade_ts": trade.get("t"),
                    "bid": _num(quote.get("bp")),
                    "ask": _num(quote.get("ap")),
                }
            )
        return rows

    items = body
    if isinstance(body, dict):
        items = body.get("result") or body.get("data") or body.get("snapshots") or []
    if isinstance(items, dict):
        items = [items]
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or item.get("ticker")
        if not symbol:
            continue
        price = _num(item.get("price")) or _num(item.get("close"))
        prev_close = _num(item.get("pre_close")) or _num(item.get("prev_close")) or _num(item.get("previous_close"))
        volume = _num(item.get("volume"), 0.0) or 0.0
        turnover = _num(item.get("turnover")) or _num(item.get("dollar_volume"))
        rows.append(
            {
                "symbol": str(symbol).upper(),
                "price": price,
                "prev_close": prev_close,
                "change_ratio": _num(item.get("change_ratio")),
                "volume": volume,
                "dollar_volume": turnover if turnover else (price or 0.0) * volume,
                "ts": item.get("last_trade_time"),
            }
        )
    return rows


def pct_change(row: dict) -> float | None:
    price = row.get("price")
    prev = row.get("prev_close")
    if price and prev and prev > 0:
        return (price / prev - 1.0) * 100.0
    ratio = row.get("change_ratio")
    if ratio is not None:
        # Webull sends a fraction (0.0082); tolerate a provider that sends percent.
        return ratio * 100.0 if abs(ratio) <= 2.0 else ratio
    return None


def find_movers(rows: list[dict], cfg: dict, now: datetime | None = None) -> list[Mover]:
    now = now or datetime.now(NY)
    out: list[Mover] = []
    for row in rows:
        symbol = row.get("symbol")
        price = row.get("price")
        if not symbol or not price:
            continue
        pct = pct_change(row)
        if pct is None:
            continue
        if abs(pct) < cfg["move_pct"] - 1e-9:
            continue
        direction = cfg.get("direction", "both")
        if direction == "up" and pct < 0:
            continue
        if direction == "down" and pct > 0:
            continue
        if not (cfg["min_price"] <= price <= cfg["max_price"]):
            continue
        dollar = row.get("dollar_volume") or 0.0
        if dollar < cfg["min_dollar_volume"]:
            continue
        at = now
        parsed = parse_ts(row.get("ts"))
        if parsed is not None:
            # never claim a time in the future, and never hide a delayed feed
            at = parsed if parsed <= now + timedelta(seconds=5) else now
        out.append(
            Mover(
                symbol=symbol,
                pct=round(pct, 2),
                price=price,
                prev_close=row.get("prev_close"),
                dollar_volume=dollar,
                at=at,
                price_src=row.get("price_src") or "iex",
                delayed=bool(row.get("delayed")),
                delay_minutes=row.get("delay_minutes"),
            )
        )
    out.sort(key=lambda m: -abs(m.pct))
    return out


def format_digest(movers: list["Mover"], now: datetime | None = None,
                  cfg: dict | None = None, cap: int | None = None) -> str:
    """Every name above the bar in one message, sent at the start of a block.

    📊 فوق 5% دلوقتي
    🔢 العدد | 41
    ⏰ الوقت | 11:54

    🔹 FFAI | +125.1%
    💰 0.2102$ | 💵 94.55M$
    ...
    ➕ وكمان 16 سهم فوق الحد

    One block per name, strongest first. The tail line appears only when the
    list is longer than the cap, so the count in the header always matches the
    real number of qualifying names.
    """
    cfg = cfg or {}
    if cap is None:
        cap = int(cfg.get("digest_cap", 25))
    ordered = sorted(movers, key=lambda m: -m.pct)
    shown = ordered[:cap] if cap and cap > 0 else ordered
    stamp = now or (ordered[0].at if ordered else None)
    threshold = cfg.get("move_pct", 5)

    lines = [
        f"📊 فوق {threshold:g}% دلوقتي",
        f"🔢 العدد | {len(ordered)}",
        f"⏰ الوقت | {stamp.strftime('%H:%M') if stamp else '--:--'}",
    ]
    delays = [m.delay_minutes for m in shown if m.delayed and m.delay_minutes]
    if delays:
        # the tape behind these numbers is behind: say so instead of implying live
        lines.append(f"⏱ البيانات | مجمعة متأخرة ~{max(delays)} دقيقة")
    if shown:
        lines.append("")
        for i, mover in enumerate(shown):
            if i:
                lines.append("")
            lines.append(f"🔹 {mover.symbol} | +{mover.pct:.1f}%")
            row = f"💰 {fmt_price(mover.price)}"
            if cfg.get("show_liquidity", True) and mover.dollar_volume:
                row += f" | 💵 {fmt_money(mover.dollar_volume)}"
            lines.append(row)
        hidden = len(ordered) - len(shown)
        if hidden > 0:
            lines.append("")
            lines.append(f"➕ وكمان {hidden} سهم فوق الحد")
    return "\n".join(lines)


def fmt_price(price: float) -> str:
    return f"{price:.4f}$" if price < 1 else f"{price:.2f}$"


def fmt_money(value: float) -> str:
    if value >= 1e9:
        return f"{value / 1e9:.2f}B$"
    if value >= 1e6:
        return f"{value / 1e6:.2f}M$"
    if value >= 1e3:
        return f"{value / 1e3:.0f}K$"
    return f"{value:.0f}$"


def fmt_vol(value: float) -> str:
    """Share counts the way the reference cards show them: 150.1K, 411K, 1.2M."""
    if value >= 1e9:
        return f"{value / 1e9:.1f}B".replace(".0B", "B")
    if value >= 1e6:
        return f"{value / 1e6:.1f}M".replace(".0M", "M")
    if value >= 1e3:
        return f"{value / 1e3:.1f}K".replace(".0K", "K")
    return f"{value:.0f}"


@dataclass
class Pop:
    """A quick jump off the rolling low, on a volume burst."""

    symbol: str
    price: float
    ref: float
    pct: float          # how far above the reference the price is
    multiple: float     # volume multiple of the last closed 5-minute bar
    dollar_volume: float
    at: datetime

    def to_dict(self) -> dict:
        return {
            "kind": "pop",
            "symbol": self.symbol,
            "price": self.price,
            "ref": self.ref,
            "pct": round(self.pct, 2),
            "multiple": self.multiple,
            "dollar_volume": self.dollar_volume,
            "at": self.at.isoformat(),
        }


def find_pops(bars_map: dict[str, list[dict]], prices: dict[str, float | None],
              state: dict, cfg: dict, now: datetime | None = None,
              volume_by: dict[str, float] | None = None) -> list[Pop]:
    """Names that just popped off their rolling low on volume.

    The day-percentage rule answers "how far is it up today"; this one answers
    "did it just jump", which is what a name that went quiet and then moved
    looks like. Both can fire for the same name.

    Reference price: the lowest low of the last pop_window_minutes of 5-minute
    bars, or the price of the last pop we alerted, whichever is higher. A price
    that falls below its reference moves the reference down to the recent low,
    so a pop after a fade is measured from the new base rather than from a stale
    high. The volume condition is the existing spike test (last closed bar at
    least N times the 20-bar average), passed in as volume_by.
    """
    now = now or datetime.now(NY)
    window = int(cfg.get("pop_window_minutes", 30))
    need = max(2, window // 5)
    threshold = float(cfg.get("pop_pct", 5.0))
    volume_by = volume_by or {}
    pops = state.setdefault("pop", {})
    out: list[Pop] = []
    for symbol, bars in bars_map.items():
        price = prices.get(symbol)
        if not price or not bars:
            continue
        window_bars = bars[-need:]
        if len(window_bars) < 2:
            continue
        low = min(float(b["l"]) for b in window_bars)
        if low <= 0:
            continue
        stored = pops.get(symbol) or {}
        ref = float(stored.get("ref") or low)
        if price < ref:
            ref = min(low, price)
            pops[symbol] = {"ref": ref, "ts": now.isoformat()}
        gain = (price / ref - 1.0) * 100.0
        if gain < threshold - 1e-9:  # float noise must not eat an exact 5% jump
            continue
        multiple = volume_by.get(symbol)
        if multiple is None:
            continue  # no volume burst behind it: not the move he is after
        out.append(Pop(symbol=symbol, price=price, ref=ref, pct=gain,
                       multiple=float(multiple), dollar_volume=0.0, at=now))
    out.sort(key=lambda p: -p.pct)
    return out


def format_alert(mover: Mover | None = None, spike: VolumeSpike | None = None,
                 minute_volume: float | None = None, pct: float | None = None,
                 liquidity: float | None = None, cfg: dict | None = None,
                 level: float | None = None,
                 followup: int | None = None,
                 pop: Pop | None = None) -> str:
    """Stacked message in the shape he asked for, one field per line.

    🚀 شراء
    🔹 الرمز | AUID
    🔹 الحالة | حركة 5%
    🟢 الاتجاه | صعود
    💰 السعر الحالي | 0.5941$ (+49.0%)
    📊 حجم 1 دقيقة | 150.1K
    💵 السيولة | 268.00M$
    ⏰ الوقت | 11:45:00

    minute_volume is the volume of the last completed 1-minute bar. The line is
    left out when we could not read it, rather than printing something else in
    its place.
    """
    if mover is None and spike is None:
        raise ValueError("nothing to format")
    cfg = cfg or {}
    symbol = mover.symbol if mover else spike.symbol
    at = mover.at if mover else spike.at
    price = mover.price if mover else spike.price
    if pct is None and mover is not None:
        pct = mover.pct

    lines = []
    if followup:
        # a continuation of a move we already flagged, not a fresh crossing
        lines.append("🚀 استمرار | 🔊 فوليوم" if spike is not None else "🚀 استمرار")
    elif mover is not None and spike is not None:
        lines.append("🚀 شراء | 🔊 فوليوم")
    elif mover is not None:
        lines.append("🚀 شراء")
    else:
        lines.append("🔊 فوليوم")

    lines.append(f"🔹 الرمز | {symbol}")
    threshold = level if level is not None else cfg.get("move_pct", 5)
    if mover is not None and spike is not None:
        lines.append(f"🔹 الحالة | حركة {threshold:g}% + فوليوم {spike.multiple:.1f}x")
    elif mover is not None:
        lines.append(f"🔹 الحالة | حركة {threshold:g}%")
    else:
        lines.append(f"🔹 الحالة | فوليوم {spike.multiple:.1f}x")

    if pop is not None:
        # the same event seen twice: one message carrying both facts, instead of
        # a jump card and a volume card landing in the chat at the same second
        lines.append(f"⚡ قفزة | {pop.pct:.1f}% من {fmt_price(pop.ref)}")

    if pct is None:
        lines.append("🟢 الاتجاه | —")
    else:
        lines.append(f"🟢 الاتجاه | {'صعود' if pct >= 0 else 'هبوط'}")

    price_line = f"💰 السعر الحالي | {fmt_price(price)}"
    if mover is not None:
        price_line += f" ({mover.pct:+.1f}%)"
    lines.append(price_line)

    if minute_volume is not None:
        lines.append(f"📊 حجم 1 دقيقة | {fmt_vol(minute_volume)}")
    if cfg.get("show_liquidity"):
        # session turnover when we have it; the alert's own dollar figure otherwise
        dollar = liquidity if liquidity is not None else (mover.dollar_volume if mover else spike.dollar_volume)
        lines.append(f"💵 السيولة | {fmt_money(dollar)}")

    if followup:
        lines.append(f"🔂 متابعة رقم {followup}")

    if mover is not None and mover.delayed and mover.delay_minutes:
        lines.append(f"⏱ البيانات | سعر مجمع متأخر ~{mover.delay_minutes} دقيقة")

    lines.append(f"⏰ الوقت | {at.astimezone(NY).strftime('%H:%M:%S')}")
    return "\n".join(lines)


def format_pop_alert(pop: Pop, cfg: dict | None = None,
                     liquidity: float | None = None) -> str:
    """A jump off the low, in the same stacked shape as the other alerts.

    🚀 قفزة
    🔹 الرمز | AUID
    🔹 الحالة | قفزة 5.4% من 1.5800$
    🟢 الاتجاه | صعود
    💰 السعر الحالي | 1.8100$ (+14.6% من القاع)
    📊 فوليوم 5 دقايق | 4.2x
    💵 السيولة | 12.50M$
    ⏰ الوقت | 11:55:00
    """
    cfg = cfg or {}
    lines = [
        "🚀 قفزة",
        f"🔹 الرمز | {pop.symbol}",
        f"🔹 الحالة | قفزة {pop.pct:.1f}% من {fmt_price(pop.ref)}",
        f"🟢 الاتجاه | {'صعود' if pop.pct >= 0 else 'هبوط'}",
        f"💰 السعر الحالي | {fmt_price(pop.price)} (+{pop.pct:.1f}% من القاع)",
        f"📊 فوليوم 5 دقايق | {pop.multiple:.1f}x",
    ]
    if cfg.get("show_liquidity"):
        dollar = liquidity if liquidity is not None else pop.dollar_volume
        lines.append(f"💵 السيولة | {fmt_money(dollar)}")
    lines.append(f"⏰ الوقت | {pop.at.astimezone(NY).strftime('%H:%M:%S')}")
    return "\n".join(lines)


def find_volume_spikes(bars_map: dict[str, list[dict]], cfg: dict, now: datetime | None = None) -> list[VolumeSpike]:
    """Symbols whose last completed 5-minute bar traded >= N x its 20-bar average."""
    from .providers.base import split_sessions

    now = now or datetime.now(NY)
    look = cfg["spike_lookback"]
    out: list[VolumeSpike] = []
    for symbol, bars in bars_map.items():
        if not bars:
            continue
        sessions = split_sessions(bars, now)
        if not sessions:
            continue
        today = sessions[-1]
        if today[-1]["t"].astimezone(NY).date() != now.astimezone(NY).date():
            continue  # only today's tape
        if len(today) < look + 1:
            continue
        last = today[-1]
        max_age = cfg.get("spike_max_bar_age_minutes") or 0
        if max_age and (now - last["t"]).total_seconds() > max_age * 60:
            continue  # a stale bar (lagging feed, or a seeded bar) is not a live spike
        prior = today[-(look + 1):-1]
        avg = sum(b["v"] for b in prior) / len(prior)
        if avg <= 0:
            continue
        multiple = last["v"] / avg
        if multiple < cfg["volume_spike_mult"]:
            continue
        dollar = ((last["h"] + last["l"] + last["c"]) / 3.0) * last["v"]
        if dollar < cfg["min_spike_dollar_volume"]:
            continue
        out.append(
            VolumeSpike(
                symbol=symbol,
                multiple=round(multiple, 2),
                price=last["c"],
                bar_volume=last["v"],
                dollar_volume=dollar,
                at=now,
            )
        )
    out.sort(key=lambda s: -s.multiple)
    return out


# ------------------------------------------------------------------ state ---
def new_state(today: str) -> dict:
    return {"date": today, "alerted": {}}


def _key(kind: str, symbol: str) -> str:
    return f"{kind}:{symbol}"


def should_alert(state: dict, kind: str, symbol: str, value: float, cfg: dict, step_key: str) -> bool:
    """Once per symbol per session per alert type.

    kind is "move" or "vol", so a stock can alert once for a move and once for a
    volume spike. Re-alerts only happen when the value extends by step_key.
    """
    seen = state["alerted"].get(_key(kind, symbol))
    if not seen:
        return True
    step = cfg.get(step_key) or 0
    if step > 0 and abs(value) >= abs(seen.get("value", 0)) + step:
        return True
    return False


def cooldown_gate(seen: dict | None, pct: float, now: datetime, cfg: dict) -> bool:
    """The owner's repeat rule: one alert per symbol per cooldown, and only once
    the move has extended by alert_step_pct past the last one.

    Off unless alert_cooldown_minutes is set, so the 10% ladder stays in charge
    until he turns this on.
    """
    minutes = float(cfg.get("alert_cooldown_minutes") or 0)
    if minutes <= 0 or not seen:
        return True
    step = float(cfg.get("alert_step_pct") or 3.0)
    if pct < float(seen.get("value") or 0) + step - 1e-9:
        return False
    ts = parse_ts(seen.get("ts"))
    if ts is None:
        return True
    return (now - ts).total_seconds() >= minutes * 60 - 1


def duplicate_within(recent: dict | None, sig: str, level, now: datetime,
                     cfg: dict) -> float | None:
    """Minutes since this exact card went out, when that is inside the window.

    One case only: the same symbol, the same card and the same percentage twice
    within a few minutes (WDC, Dec 15: two identical 5% cards six seconds
    apart, the second one priced off the delayed tape). level is whatever the
    card prints, so two cards that read the same are caught even when the rung
    behind them moved. This is not the repeat rule and it never touches the
    30-minute jump window; a different card, or the same card after the window,
    still goes out.
    """
    minutes = float(cfg.get("dedupe_minutes") or 0)
    if minutes <= 0 or not recent or level is None:
        return None
    prev = recent.get(sig) or {}
    if prev.get("level") is None:
        return None
    if str(prev["level"]) != str(level):
        return None
    ts = parse_ts(prev.get("ts"))
    if ts is None:
        return None
    age = (now - ts).total_seconds() / 60.0
    return age if age < minutes else None


def move_step(pct: float | None, cfg: dict) -> float | None:
    """The rung of the ladder a move has reached: the entry threshold below the
    first step, then each 10% step (10, 20, 30, ...). None means below the bar."""
    threshold = cfg.get("move_pct", 5)
    step = cfg.get("followup_step_pct", 10)
    if pct is None or pct < threshold - 1e-9:
        return None
    if pct < step - 1e-9:
        return float(threshold)
    return float(int(pct // step) * step)


def record_alert(state: dict, kind: str, symbol: str, value: float, at: datetime,
                 level: float | None = None, followup: bool = False) -> None:
    """Remember that this name was alerted, and how far up the ladder it is.

    level is the 10% rung the move had reached, so the next follow-up waits for
    the next rung. followups counts continuation messages sent today; it resets
    with the day because the state itself is per-day.
    """
    key = _key(kind, symbol)
    previous = state["alerted"].get(key) or {}
    entry = {"value": value, "ts": at.isoformat()}
    if level is not None:
        entry["level"] = float(level)
    elif "level" in previous:
        entry["level"] = previous["level"]
    entry["followups"] = int(previous.get("followups", 0)) + 1 if followup else 0
    state["alerted"][key] = entry
