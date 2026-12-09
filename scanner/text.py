"""Signal message text.

Same skeleton as the reference card caption, so what lands in his chat looks
like what he already reads: grade, buy zone, stop with its activation rule,
the target ladder with percentages, then the tape metrics.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
RULE = "━━━━━━━━━━━━━━"


def _px(value: float) -> str:
    return f"{value:.4f}$" if value < 1 else f"{value:.2f}$"


def build_caption(signal, source_label: str = "Webull OpenAPI", feed_note: str | None = None) -> str:
    stamp = signal.bar_time.astimezone(NY).strftime("%H:%M")
    lines = [
        f"🚀 توصية دخول | تصنيف {signal.grade}",
        RULE,
        f"📌 السهم: {signal.symbol}",
        f"⚡️ نوع الفرصة: {signal.setup_label}",
        f"🟢 منطقة شراء (التذبذب داخلها شراء): {_px(signal.zone_lo)} - {_px(signal.zone_hi)}",
        f"🛑 وقف الخسارة: {_px(signal.stop)} (-{signal.risk_pct:.2f}%)",
        "⏱️ تفعيل الوقف: بإغلاق شمعة 5 دقائق مكتملة أسفل المستوى",
        RULE,
    ]
    for i, (tgt, pct) in enumerate(zip(signal.targets, signal.target_pcts), start=1):
        lines.append(f"🎯 الهدف {i}: {_px(tgt)} (+{pct:.2f}%)")
    lines.append(RULE)
    rvol = f"{signal.rvol:.2f}x" if signal.rvol else "—"
    lines.append(f"🔥 RVOL: {rvol} | فوليوم 5د: {signal.vol_ratio:.2f}x")
    lines.append(f"📊 سرعة الحجم: {signal.vol_speed:,.0f} سهم/دقيقة")
    lines.append(f"💰 سرعة السيولة: {signal.liq_speed:,.0f}$/دقيقة")
    vwap = f"{signal.vwap:.4f}$" if signal.vwap and signal.vwap < 1 else (
        f"{signal.vwap:.2f}$" if signal.vwap else "—"
    )
    lines.append(f"📈 VWAP: {vwap} | عائد/مخاطرة: {signal.rr:.2f}")
    lines.append("🔒 مع كل هدف ارفع وقفك لتأمين الربح.")
    note = f" ({feed_note})" if feed_note else ""
    lines.append(f"🔴 المصدر: {source_label}{note}")
    lines.append(f"⏰ {stamp} NY")
    return "\n".join(lines)


def build_update(symbol: str, event: str, price: float, signal=None) -> str:
    """Short follow-up when an open signal hits a target or the stop."""
    if event == "stop":
        return f"🛑 {symbol}: إغلاق شمعة تحت الوقف عند {_px(price)} — الخروج."
    return f"✅ {symbol}: الهدف {event} اتحقق عند {_px(price)}. ارفع الوقف."
