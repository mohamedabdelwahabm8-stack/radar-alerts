"""The 5-minute setup rules.

Given the bars of the current session plus a few prior sessions for a volume
baseline, decide whether there is a tradeable bounce setup *right now* and
compute every level the card and the message need.

The pattern (the one on the reference card):

  1. an impulse leg up earlier in the session - the stock is in play,
  2. a tight base holding under that impulse high on shrinking volume,
  3. a test of the base floor that closes back above it on expanding volume.

Levels:

  support  = the base floor, or the trigger bar's low if it undercut it
  buy zone = support up to support + 0.6 ATR (entry = the middle of the band)
  stop     = support - 0.5 ATR, never tighter than min_risk_pct of price
  targets  = entry + k x R for k in r_ladder (1R, 1.5R, 2R ... 4R)
  R:R      = (second target - entry) / (entry - stop)

Every rejected candidate returns a reason string so the log can say why
nothing fired, which is what makes the trial reviewable later.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from statistics import mean

from . import indicators as ind

SETUP_LABEL = "انعكاس/ارتداد دعم 5 دقائق"


@dataclass
class Signal:
    symbol: str
    bar_time: datetime
    price: float
    zone_lo: float
    zone_hi: float
    entry: float
    stop: float
    targets: list[float]
    target_pcts: list[float]
    target_r: list[float]
    risk_pct: float
    rr: float
    atr: float
    vwap: float | None
    rvol: float | None
    vol_ratio: float | None
    vol_speed: float
    liq_speed: float
    session_high: float
    session_low: float
    impulse_pct: float
    base_range_pct: float
    grade: str
    setup_label: str = SETUP_LABEL
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["bar_time"] = self.bar_time.isoformat()
        return d


def _round_tick(x: float, price: float) -> float:
    """Sub-dollar names quote in $0.0001, everything else in $0.01."""
    return round(x, 4) if price < 1 else round(x, 2)


def evaluate(symbol: str, session_bars: list[dict], baseline_sessions: list[list[dict]], cfg: dict):
    """Return (signal, "") or (None, reason)."""
    if len(session_bars) < cfg["min_session_bars"]:
        return None, f"bars {len(session_bars)} < {cfg['min_session_bars']}"

    last = session_bars[-1]
    price = last["c"]
    if not (cfg["min_price"] <= price <= cfg["max_price"]):
        return None, "price outside range"

    a = ind.atr(session_bars, cfg["atr_len"])
    if not a or a <= 0:
        return None, "no atr"

    dollar_vol = ind.day_dollar_volume(session_bars) * cfg.get("volume_scale", 1.0)
    if dollar_vol < cfg["min_dollar_volume"]:
        return None, "dollar volume"

    rv = ind.rvol(session_bars, baseline_sessions)
    if rv is not None and rv < cfg["rvol_min"]:
        return None, "rvol"

    vr = ind.volume_ratio(session_bars, cfg["vol_ratio_len"])
    if vr is None:
        return None, "volume ratio"
    if vr < cfg["trigger_vol_ratio"]:
        return None, "trigger volume"

    nb = cfg["base_bars"]
    base = session_bars[-(nb + 1):-1]
    if len(base) < nb:
        return None, "base too short"
    base_hi = max(b["h"] for b in base)
    base_lo = min(b["l"] for b in base)
    base_range = base_hi - base_lo
    if base_range / price * 100.0 > cfg["base_max_pct"]:
        return None, "base too wide"

    prior = session_bars[-(nb + 1) - cfg["vol_ratio_len"]:-(nb + 1)]
    if len(prior) >= 5:
        base_vol = mean(b["v"] for b in base)
        prior_vol = mean(b["v"] for b in prior)
        if prior_vol > 0 and base_vol > cfg["base_vol_max_ratio"] * prior_vol:
            return None, "base volume"

    hi_idx = max(range(len(session_bars)), key=lambda i: session_bars[i]["h"])
    session_high = session_bars[hi_idx]["h"]
    if hi_idx >= len(session_bars) - len(base):
        return None, "no impulse"
    impulse = session_high / base_lo - 1.0
    if impulse < cfg["min_impulse_pct"]:
        return None, "impulse too small"

    support = min(base_lo, last["l"])
    if last["l"] > base_lo + cfg["touch_atr"] * a:
        return None, "level not tested"
    if last["c"] <= support:
        return None, "no reclaim close"
    rng = last["h"] - last["l"]
    if rng <= 0:
        return None, "flat trigger bar"
    close_pos = (last["c"] - last["l"]) / rng
    body = last["c"] - last["o"]
    if close_pos < cfg["min_close_pos"] or body / rng < cfg["min_body_ratio"]:
        return None, "weak reclaim candle"

    # Buy zone spans from the level being defended up to the reclaim close, so
    # the signal is actionable at the current price and still valid on a retest.
    zone_lo = support
    zone_hi = last["c"]
    if zone_hi - zone_lo < max(0.3 * a, price * 0.004):
        zone_hi = zone_lo + max(0.3 * a, price * 0.004)
    if (zone_hi - zone_lo) / price * 100.0 > cfg["max_zone_pct"]:
        return None, "chased too far off the level"
    entry = _round_tick((zone_lo + zone_hi) / 2.0, price)

    stop = min(support - cfg["stop_atr"] * a, entry * (1 - cfg["min_risk_pct"] / 100.0))
    stop = _round_tick(stop, price)
    if stop >= entry:
        return None, "stop above entry"
    risk = entry - stop
    risk_pct = risk / entry * 100.0
    if risk_pct > cfg["max_risk_pct"]:
        return None, "risk too wide"

    targets, target_pcts, target_r = [], [], []
    for k in cfg["r_ladder"]:
        tgt = _round_tick(entry + k * risk, price)
        if targets and tgt <= targets[-1]:
            continue
        targets.append(tgt)
        target_pcts.append(round((tgt - entry) / entry * 100.0, 2))
        target_r.append(k)
    if len(targets) < 3:
        return None, "targets collapsed"
    rr = (targets[1] - entry) / risk

    score = 0
    if rv is not None and rv >= 1.5:
        score += 1
    if vr >= 2.0:
        score += 1
    if rr >= 1.5:
        score += 1
    if base_range / price * 100.0 <= 2.5:
        score += 1
    grade = "A+" if score >= 3 else ("A" if score == 2 else "B")

    vwap = ind.session_vwap(session_bars)
    reasons = [
        f"impulse +{impulse * 100:.1f}% into the base",
        f"base {base_range / price * 100:.2f}% wide over {nb} bars",
        f"reclaim on {vr:.2f}x volume",
        f"rvol {rv:.2f}x" if rv else "rvol n/a",
        f"stop {risk_pct:.2f}% below entry",
    ]

    sig = Signal(
        symbol=symbol,
        bar_time=last["t"],
        price=price,
        zone_lo=_round_tick(zone_lo, price),
        zone_hi=_round_tick(zone_hi, price),
        entry=entry,
        stop=stop,
        targets=targets,
        target_pcts=target_pcts,
        target_r=target_r,
        risk_pct=round(risk_pct, 2),
        rr=round(rr, 2),
        atr=round(a, 4),
        vwap=round(vwap, 4) if vwap else None,
        rvol=round(rv, 2) if rv else None,
        vol_ratio=round(vr, 2),
        vol_speed=round(ind.volume_speed(session_bars) or 0, 0),
        liq_speed=round(ind.liquidity_speed(session_bars) or 0, 0),
        session_high=round(session_high, 4),
        session_low=round(min(b["l"] for b in session_bars), 4),
        impulse_pct=round(impulse * 100, 2),
        base_range_pct=round(base_range / price * 100, 2),
        grade=grade,
        reasons=reasons,
    )
    return sig, ""
