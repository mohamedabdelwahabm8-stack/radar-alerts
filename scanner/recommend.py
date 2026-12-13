"""The recommendation command: "NXL 2.05" or "NXL 2.00 2.05" in, one card out.

A separate path from the alerts on purpose. This module only turns a message
into text; it never decides that anything should be alerted, and it never
touches the watch list.

The arithmetic is decimal, not binary: 2.05 +15% has to print 2.36, and a float
would print 2.35.
"""
from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP

TARGETS = (7, 15, 23, 35)
STOPS = (5, 7)

BAD_FORMAT = (
    "الصيغة: رمز ثم سعر، مثال: NXL 2.05 أو NXL 2.00 2.05\n"
    "لو الرمز مش متداول في السوق الأمريكي أو السعر مش رقم، مش هقدر أحسبه."
)

_SYMBOL = re.compile(r"[A-Z][A-Z0-9.\-]{0,6}")


def _number(token: str) -> Decimal | None:
    raw = token.replace("$", "").replace(",", "").strip()
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except Exception:
        return None
    if value <= 0 or value > Decimal("100000"):
        return None
    return value


def parse_command(text: str) -> tuple[str, Decimal, Decimal] | None:
    """(symbol, low, high) or None when the message is not a command we answer."""
    parts = (text or "").split()
    if parts and parts[0].startswith("/"):
        parts = parts[1:]
    if len(parts) not in (2, 3):
        return None
    symbol = parts[0].upper()
    if not _SYMBOL.fullmatch(symbol):
        return None
    values = [_number(t) for t in parts[1:]]
    if any(v is None for v in values):
        return None
    low, high = min(values), max(values)
    return symbol, low, high


def _fmt(value: Decimal, entry: Decimal) -> str:
    step = Decimal("0.001") if entry < 1 else Decimal("0.01")
    return str(value.quantize(step, rounding=ROUND_HALF_UP))


def format_recommendation(symbol: str, low: Decimal, high: Decimal) -> str:
    """The card. The entry is the worst fill: the top of the range."""
    entry = high
    zone = _fmt(entry, entry) if low == high else "%s – %s" % (_fmt(low, entry), _fmt(entry, entry))
    numbers = "1️⃣ 2️⃣ 3️⃣ 4️⃣".split()
    lines = ["🟢 Buy — %s" % symbol, "", "منطقة الدخول: %s" % zone, "", "الأهداف:"]
    for mark, pct in zip(numbers, TARGETS):
        price = entry * (Decimal(100 + pct) / Decimal(100))
        lines.append("%s +%d%% → %s" % (mark, pct, _fmt(price, entry)))
    stops = [entry * (Decimal(100 - pct) / Decimal(100)) for pct in STOPS]
    lines += [
        "",
        "مستويات الوقف المخططة: -%d%% إلى -%d%% → %s / %s"
        % (STOPS[0], STOPS[1], _fmt(stops[0], entry), _fmt(stops[1], entry)),
        "",
        "الالتزام بالوقف شرط الدخول، والتنفيذ قد يختلف عن السعر المحدد.",
        "للتوضيح فقط، وليست توصية.",
    ]
    return "\n".join(lines)


def handle(text: str, symbol_exists=None) -> str:
    """The reply to send back for one incoming message."""
    parsed = parse_command(text)
    if parsed is None:
        return BAD_FORMAT
    symbol, low, high = parsed
    if symbol_exists is not None and not symbol_exists(symbol):
        return BAD_FORMAT
    return format_recommendation(symbol, low, high)
