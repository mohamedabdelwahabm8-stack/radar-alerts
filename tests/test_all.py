"""Plain-python test suite: python3 tests/test_all.py (no pytest needed)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scanner import card, indicators as ind, market_calendar as cal, movers, recommend, strategy
from scanner.config import load, load_movers
from scanner.movers_runner import Universe, last_closed_bar, run_pass, wide_scan_merge
import scanner.movers_runner as mr
from scanner.providers.base import split_sessions
from scanner.providers.fixture import FixtureProvider
from scanner.providers.webull import parse_bars_payload
from scanner.runner import seconds_to_next_boundary
from scanner.text import build_caption

NY = ZoneInfo("America/New_York")
FIXTURE = os.path.join(ROOT, "fixtures", "demo_auid.json")
CFG = load(None)
checks = 0


def ok(cond, label):
    global checks
    checks += 1
    if not cond:
        raise AssertionError(label)
    print(f"  ok  {label}")


def first_signal(session, baseline, cfg=CFG, symbol="AUID"):
    for i in range(cfg["min_session_bars"], len(session) + 1):
        sig, _ = strategy.evaluate(symbol, session[:i], baseline, cfg)
        if sig:
            return sig, session[:i]
    return None, session


# --------------------------------------------------------------- calendar ---
def test_calendar():
    print("calendar")
    h = cal.holidays(2026)
    for d in [date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
              date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
              date(2026, 11, 26), date(2026, 12, 25)]:
        ok(d in h, f"2026 holiday {d}")
    RTH = [{"name": "regular", "start": "09:30", "end": "16:00"}]
    ok(cal.market_is_open(datetime(2026, 12, 9, 11, 0, tzinfo=NY), RTH), "open mid-session")
    ok(not cal.market_is_open(datetime(2026, 12, 9, 9, 0, tzinfo=NY), RTH), "closed pre-open in the regular-only window")
    ok(not cal.market_is_open(datetime(2026, 12, 12, 11, 0, tzinfo=NY)), "closed Saturday")
    ok(not cal.market_is_open(datetime(2026, 12, 25, 11, 0, tzinfo=NY)), "closed Christmas")
    ok(date(2026, 11, 27) in cal.early_closes(2026), "half day after Thanksgiving")
    ok(cal.next_open(datetime(2026, 12, 12, 12, 0, tzinfo=NY)).date() == date(2026, 12, 14),
       "next open skips the weekend")

    # Christmas Eve 2026 is an early close: 13:00 regular, 13:00-17:00 late,
    # and nothing after that (the fixed 16:00/20:00 clock would keep polling)
    ok(date(2026, 12, 24) in cal.early_closes(2026), "Dec 24 2026 is a half day")
    ok(cal.active_window(datetime(2026, 12, 24, 12, 30, tzinfo=NY)) == "regular",
       "half day: still the regular session before 13:00")
    ok(cal.active_window(datetime(2026, 12, 24, 13, 30, tzinfo=NY)) == "afterhours",
       "half day: the late session starts at 13:00")
    ok(cal.active_window(datetime(2026, 12, 24, 16, 30, tzinfo=NY)) == "afterhours",
       "half day: 16:30 is still the late session, not a closed market")
    ok(cal.active_window(datetime(2026, 12, 24, 17, 30, tzinfo=NY)) is None,
       "half day: closed after 17:00")
    ok(cal.session_bounds(date(2026, 12, 25)) is None, "Christmas Day 2026 has no session")
    ok(cal.active_window(datetime(2026, 12, 25, 11, 0, tzinfo=NY)) is None,
       "Christmas Day: no window at all")
    ok(cal.session_bounds(date(2026, 12, 24))[1].hour == 13, "half day closes at 13:00")
    ok(cal.next_open(datetime(2026, 12, 25, 9, 0, tzinfo=NY)).date() == date(2026, 12, 28),
       "the next session after Christmas is Monday Dec 28")


# ------------------------------------------------------------- indicators ---
def test_indicators():
    print("indicators")
    t0 = datetime(2026, 12, 9, 9, 30, tzinfo=NY)
    bars = [
        {"t": t0, "o": 1.0, "h": 1.10, "l": 0.90, "c": 1.05, "v": 100},
        {"t": t0 + timedelta(minutes=5), "o": 1.05, "h": 1.20, "l": 1.00, "c": 1.15, "v": 300},
        {"t": t0 + timedelta(minutes=10), "o": 1.15, "h": 1.18, "l": 1.10, "c": 1.12, "v": 200},
    ]
    vwap = ind.session_vwap(bars)
    ok(abs(vwap - sum(ind.typical(b) * b["v"] for b in bars) / 600) < 1e-9, "session vwap")
    ok(abs(vwap - (1.016667 * 100 + 1.116667 * 300 + 1.133333 * 200) / 600) < 1e-4,
       "vwap uses typical price")
    ok(ind.atr(bars, 14) > 0, "atr positive")
    ok(abs(ind.volume_speed(bars) - 40) < 1e-9, "volume speed per minute")
    ok(abs(ind.liquidity_speed(bars) - (1.18 + 1.10 + 1.12) / 3 * 200 / 5) < 1e-9,
       "liquidity speed per minute")
    today = [{"t": t0 + timedelta(minutes=5 * i), "o": 1, "h": 1, "l": 1, "c": 1, "v": 100}
             for i in range(12)]
    baseline = [{"t": t0 + timedelta(minutes=5 * i), "o": 1, "h": 1, "l": 1, "c": 1, "v": 50}
                for i in range(12)]
    ok(abs(ind.rvol(today, [baseline, baseline]) - 2.0) < 1e-9, "rvol vs same-time baseline")
    ok(ind.rvol(today, []) is None, "rvol needs a baseline")
    ok(ind.volume_ratio(bars, 2) == 1.0, "volume ratio of the last bar vs the two before")


# --------------------------------------------------------------- sessions ---
def test_sessions():
    print("sessions")
    t0 = datetime(2026, 12, 9, 9, 30, tzinfo=NY)
    bars = [{"t": t0 + timedelta(minutes=5 * i), "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
            for i in range(10)]
    sessions = split_sessions(bars, t0 + timedelta(minutes=27))
    ok(len(sessions) == 1 and len(sessions[0]) == 5, "forming bar dropped")


# --------------------------------------------------------------- strategy ---
def test_strategy():
    print("strategy")
    p = FixtureProvider(FIXTURE)
    session, baseline = p.sessions[-1], p.sessions[:-1][-5:]
    sig, bars = first_signal(session, baseline)
    ok(sig is not None, "fixture produces a signal")
    ok(sig.zone_lo <= sig.price <= sig.zone_hi, "price inside the buy zone")
    ok(sig.stop < sig.zone_lo, "stop below the zone")
    ok(all(a < b for a, b in zip(sig.targets, sig.targets[1:])), "targets ascending")
    ok(len(sig.targets) == len(CFG["r_ladder"]), "target ladder length")
    ok(CFG["min_risk_pct"] - 0.01 <= sig.risk_pct <= CFG["max_risk_pct"], "risk inside bounds")
    ok(abs(sig.rr - 1.5) < 0.01, "reward/risk is the second rung")
    ok(sig.grade in ("A+", "A", "B"), "grade set")
    ok(abs(sig.targets[0] - (sig.entry + (sig.entry - sig.stop))) < 0.002, "T1 is 1R")
    flat, reason = strategy.evaluate("AUID", session[:10], baseline, CFG)
    ok(flat is None and reason, f"early bars rejected ({reason})")
    quiet, reason = strategy.evaluate("AUID", session[:24], baseline, CFG)
    ok(quiet is None and reason, f"quiet bars rejected ({reason})")


# ---------------------------------------------------------- webull parser ---
def test_webull_parse():
    print("webull parser")
    payload = {"result": [{"symbol": "AUID", "result": [
        {"time": "2026-12-09T16:35:00.000+0000", "open": "0.54", "close": "0.5475",
         "high": "0.549", "low": "0.5385", "volume": "345374"}]}]}
    out = parse_bars_payload(payload)
    ok("AUID" in out and len(out["AUID"]) == 1, "nested result parsed")
    bar = out["AUID"][0]
    ok(abs(bar["c"] - 0.5475) < 1e-9 and bar["v"] == 345374, "fields are floats")
    ok(bar["t"].astimezone(NY).hour == 11, "UTC timestamp converted to 11:35 NY")
    alt = parse_bars_payload({"data": [{"symbol": "XYZ", "bars": [
        {"t": 1765291800, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10}]}]})
    ok(alt["XYZ"][0]["c"] == 1.5, "alternate shape + epoch seconds parsed")


# ------------------------------------------------------- text and the card ---
def test_text_and_card():
    print("text + card")
    p = FixtureProvider(FIXTURE)
    sig, bars = first_signal(p.sessions[-1], p.sessions[:-1][-5:])
    caption = build_caption(sig, source_label="Webull OpenAPI")
    for token in ("AUID", "منطقة شراء", "وقف الخسارة", "الهدف 1", "الهدف 7", "RVOL",
                  "المصدر: Webull OpenAPI"):
        ok(token in caption, f"caption contains {token}")
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "card.png")
        card.render_card(sig, bars, path, source_label="Webull OpenAPI")
        ok(os.path.getsize(path) > 20_000, "card rendered")
        from PIL import Image
        with Image.open(path) as img:
            ok(img.size == (1280, 800), "card is 1280x800")


# ----------------------------------------------------------------- timing ---
def test_timing():
    print("timing")
    now = datetime(2026, 12, 9, 10, 2, 30, tzinfo=NY)
    ok(abs(seconds_to_next_boundary(now, 20) - 170) < 1, "waits for the 5-min boundary + delay")
    now2 = datetime(2026, 12, 9, 10, 5, 40, tzinfo=NY)
    ok(abs(seconds_to_next_boundary(now2, 20) - 280) < 1, "next boundary is the following 5 minutes")
    now3 = datetime(2026, 12, 9, 10, 4, 59, tzinfo=NY)
    ok(abs(seconds_to_next_boundary(now3, 20) - 21) < 1, "wakes just after the boundary closes")
    ok(last_closed_bar(datetime(2026, 12, 9, 11, 47, tzinfo=NY)).minute == 45,
       "last closed bar boundary")


# ---------------------------------------------------------------- movers ---
def test_movers_parsing():
    print("movers: parsing and filters")
    cfg = load_movers(None)
    ok(cfg["move_pct"] == 5.0 and cfg["volume_spike_mult"] == 3.0, "defaults: 5% and 3x")
    ok(cfg["direction"] == "up", "default direction is up only")

    rows = movers.parse_snapshot_rows({"result": [
        {"symbol": "AUID", "price": "0.5941", "pre_close": "0.3987",
         "change_ratio": "0.4901", "volume": "675,891,400", "turnover": "268000000"}]})
    ok(len(rows) == 1 and rows[0]["symbol"] == "AUID", "webull snapshot parsed")
    ok(abs(movers.pct_change(rows[0]) - 49.01) < 0.01, "pct from price vs previous close")
    ok(abs(rows[0]["dollar_volume"] - 268_000_000) < 1, "turnover used as dollar volume")

    no_prev = {"symbol": "X", "price": 10.5, "prev_close": None, "change_ratio": 0.05}
    ok(abs(movers.pct_change(no_prev) - 5.0) < 1e-9, "change_ratio fraction becomes percent")

    alp = movers.parse_snapshot_rows({"AAPL": {
        "dailyBar": {"c": 110.0, "v": 1000, "vw": 105.0}, "prevDailyBar": {"c": 100.0}}})
    ok(abs(movers.pct_change(alp[0]) - 10.0) < 1e-9, "alpaca daily bar pct")
    ok(abs(alp[0]["dollar_volume"] - 105_000) < 1e-6, "alpaca dollar volume uses vwap")

    sample = movers.parse_snapshot_rows({"result": [
        {"symbol": "BIG", "price": "10.60", "pre_close": "10.00", "turnover": "5000000"},
        {"symbol": "SMALL", "price": "10.60", "pre_close": "10.00", "turnover": "500000"},
        {"symbol": "FLAT", "price": "10.10", "pre_close": "10.00", "turnover": "5000000"},
        {"symbol": "DOWN", "price": "9.00", "pre_close": "10.00", "turnover": "5000000"},
    ]})
    ok([m.symbol for m in movers.find_movers(sample, dict(cfg, direction="both"))] == ["DOWN", "BIG"],
       "5% + liquidity filters, biggest move first")
    ok([m.symbol for m in movers.find_movers(sample, cfg)] == ["BIG"], "up-only drops the loser")
    ok([m.symbol for m in movers.find_movers(sample, dict(cfg, direction="down"))] == ["DOWN"],
       "direction=down drops winners")


def test_movers_format():
    print("movers: message shape")
    cfg = load_movers(None)
    at = datetime(2026, 12, 9, 11, 45, tzinfo=NY)
    m = movers.Mover("BIG", 6.0, 10.6, 10.0, 5_000_000, at)
    sp = movers.VolumeSpike("BIG", 4.2, 10.6, 400_000, 4_240_000, at)

    ok(movers.fmt_vol(150_100) == "150.1K" and movers.fmt_vol(411_000) == "411K"
       and movers.fmt_vol(1_200_000) == "1.2M", "volume formatting")

    move_lines = movers.format_alert(m, minute_volume=150_100, cfg=cfg).split("\n")
    ok(move_lines == [
        "🚀 شراء",
        "🔹 الرمز | BIG",
        "🔹 الحالة | حركة 5%",
        "🟢 الاتجاه | صعود",
        "💰 السعر الحالي | 10.60$ (+6.0%)",
        "📊 حجم 1 دقيقة | 150.1K",
        "💵 السيولة | 5.00M$",
        "⏰ الوقت | 11:45:00",
    ], f"move alert shape ({move_lines})")

    vol_lines = movers.format_alert(None, sp, minute_volume=411_000, pct=2.0, cfg=cfg).split("\n")
    ok(vol_lines == [
        "🔊 فوليوم",
        "🔹 الرمز | BIG",
        "🔹 الحالة | فوليوم 4.2x",
        "🟢 الاتجاه | صعود",
        "💰 السعر الحالي | 10.60$",
        "📊 حجم 1 دقيقة | 411K",
        "💵 السيولة | 4.24M$",
        "⏰ الوقت | 11:45:00",
    ], f"volume alert shape ({vol_lines})")

    both = movers.format_alert(m, sp, minute_volume=150_100, cfg=cfg).split("\n")
    ok(both[0] == "🚀 شراء | 🔊 فوليوم" and both[2] == "🔹 الحالة | حركة 5% + فوليوم 4.2x",
       "combined message carries both facts")
    ok(sum(1 for l in both if l.startswith("🔹 الرمز")) == 1, "ticker appears once in the combined message")
    ok("💰 السعر الحالي | 10.60$ (+6.0%)" in both and "📊 حجم 1 دقيقة | 150.1K" in both,
       "combined keeps price with % and the 1-minute volume")

    ok(not any("حجم 1 دقيقة" in l for l in movers.format_alert(m, cfg=cfg).split("\n")),
       "no volume line when the 1-minute read failed")
    ok(any("الاتجاه | —" in l for l in movers.format_alert(None, sp, cfg={}).split("\n")),
       "unknown direction is a dash")
    ok(cfg["show_liquidity"] is True, "liquidity line is on by default")
    liq = movers.format_alert(m, minute_volume=1, liquidity=268_000_000, cfg=cfg).split("\n")
    ok(liq[-2] == "💵 السيولة | 268.00M$" and liq[-1].startswith("⏰"), "session turnover, above the time")
    ok(not any("السيولة" in l for l in movers.format_alert(
        m, cfg=dict(cfg, show_liquidity=False)).split("\n")), "liquidity can be switched off")


def test_movers_rules():
    print("movers: volume spike + dedupe")
    cfg = load_movers(None)
    t0 = datetime(2026, 12, 9, 9, 30, tzinfo=NY)

    def mkbar(i, vol, price=1.0):
        return {"t": t0 + timedelta(minutes=5 * i), "o": price, "h": price + 0.01,
                "l": price - 0.01, "c": price, "v": vol}

    quiet = [mkbar(i, 100_000) for i in range(25)]
    spikes = movers.find_volume_spikes({"AUID": quiet + [mkbar(25, 400_000)]}, cfg,
                                       now=t0 + timedelta(minutes=130))
    ok(len(spikes) == 1 and abs(spikes[0].multiple - 4.0) < 1e-9, "4x volume bar flagged")
    ok(movers.find_volume_spikes({"AUID": quiet + [mkbar(25, 290_000)]}, cfg,
                                 now=t0 + timedelta(minutes=130)) == [], "2.9x not flagged")
    ok(movers.find_volume_spikes({"AUID": quiet + [mkbar(25, 400_000, price=0.2)]}, cfg,
                                 now=t0 + timedelta(minutes=130)) == [],
       "tiny dollar volume not flagged")

    state = movers.new_state("2026-12-09")
    ok(movers.should_alert(state, "move", "BIG", 6.0, cfg, "rearm_step_pct"), "first move alert allowed")
    movers.record_alert(state, "move", "BIG", 6.0, t0)
    ok(not movers.should_alert(state, "move", "BIG", 6.5, cfg, "rearm_step_pct"),
       "same symbol silent after the first alert")
    ok(movers.should_alert(state, "vol", "BIG", 4.2, cfg, "rearm_step_mult"),
       "volume alert has its own key")
    ok(movers.should_alert(state, "move", "BIG", 8.5, dict(cfg, rearm_step_pct=2.0), "rearm_step_pct"),
       "re-arm when the move extends")


def test_movers_end_to_end():
    print("movers: end to end")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg["state_dir"] = tmp
        cfg["warmup_quiet"] = False
        provider = FixtureProvider(os.path.join(ROOT, "fixtures", "snapshots_demo.json"))
        now = datetime(2026, 12, 9, 11, 45, tzinfo=NY)
        sent = run_pass(cfg, provider, None, Universe(cfg), dry_run=True, now=now)
        ok(sent == 2, f"two up-moves alert, the loser does not (got {sent})")
        sent2 = run_pass(cfg, provider, None, Universe(cfg), dry_run=True, now=now + timedelta(minutes=1))
        ok(sent2 == 0, "second poll is silent")

    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_movers(os.path.join(ROOT, "config.spike.fixture.json"))
        cfg["state_dir"] = tmp
        cfg["warmup_quiet"] = False
        provider = FixtureProvider(os.path.join(ROOT, "fixtures", "spike_demo.json"))
        now = datetime(2026, 12, 9, 11, 47, tzinfo=NY)
        sent = run_pass(cfg, provider, None, Universe(cfg), dry_run=True, now=now)
        ok(sent == 1, f"volume spike alert fires (got {sent})")




# ------------------------------------------------------------- sessions ---
def test_session_windows():
    print("session windows")
    from scanner.movers_runner import feed_for

    cfg = load_movers(None)
    windows = cfg["sessions"]
    ok(cal.active_window(datetime(2026, 12, 9, 5, 0, tzinfo=NY), windows) == "premarket", "05:00 ET is premarket")
    ok(cal.active_window(datetime(2026, 12, 9, 11, 0, tzinfo=NY), windows) == "regular", "11:00 ET is regular")
    ok(cal.active_window(datetime(2026, 12, 9, 18, 0, tzinfo=NY), windows) == "afterhours", "18:00 ET is afterhours")
    ok(cal.active_window(datetime(2026, 12, 9, 2, 0, tzinfo=NY), windows) is None, "02:00 ET is outside")
    ok(cal.active_window(datetime(2026, 12, 9, 21, 0, tzinfo=NY), windows) is None, "21:00 ET is outside")
    ok(cal.active_window(datetime(2026, 12, 12, 11, 0, tzinfo=NY), windows) is None, "Saturday is closed")
    ok(cal.active_window(datetime(2026, 12, 25, 11, 0, tzinfo=NY), windows) is None, "Christmas is closed")
    ok(cal.market_is_open(datetime(2026, 12, 9, 5, 0, tzinfo=NY), windows), "pre-market counts as open now")

    ok(feed_for(cfg, datetime(2026, 12, 9, 11, 0, tzinfo=NY)) == "iex", "regular session uses the live feed")
    ok(feed_for(cfg, datetime(2026, 12, 9, 5, 0, tzinfo=NY)) == "delayed_sip", "pre-market uses the delayed feed")
    ok(feed_for(cfg, datetime(2026, 12, 9, 18, 0, tzinfo=NY)) == "delayed_sip", "after-hours uses the delayed feed")
    ok(feed_for(cfg, datetime(2026, 12, 9, 23, 0, tzinfo=NY)) is None, "outside the windows no feed is polled")

    # a delayed row must not be stamped with the send time
    now = datetime(2026, 12, 9, 11, 0, tzinfo=NY)
    row = {"symbol": "X", "price": 2.0, "prev_close": 1.0, "dollar_volume": 5e6,
           "ts": "2026-12-09T15:45:00Z"}
    movers_out = movers.find_movers([row], dict(cfg, warmup_quiet=False), now)
    ok(movers_out and movers_out[0].at.minute == 45, "alert time comes from the data timestamp")


def test_run_deadline():
    print("hosted run deadline")
    from scanner.movers_runner import loop

    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg["state_dir"] = tmp
        cfg["poll_seconds"] = 1
        provider = FixtureProvider(os.path.join(ROOT, "fixtures", "snapshots_demo.json"))
        started = datetime.now(NY)
        loop(cfg, provider, None, run_for_minutes=0.0001)
        spent = (datetime.now(NY) - started).total_seconds()
        ok(spent < 5, f"loop returns once the run window is over ({spent:.2f}s)")


def test_warmup():
    print("warm-up")
    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg["state_dir"] = tmp
        cfg["warmup_quiet"] = True
        provider = FixtureProvider(os.path.join(ROOT, "fixtures", "snapshots_demo.json"))
        now = datetime(2026, 12, 9, 11, 45, tzinfo=NY)
        first = run_pass(cfg, provider, None, Universe(cfg), dry_run=True, now=now)
        ok(first == 0, f"first pass is quiet ({first})")
        state = json.load(open(os.path.join(tmp, "movers.json")))
        ok(state.get("warmed") is True, "warm-up recorded")
        ok(any(k.startswith("move:AUID") for k in state["alerted"]), "already-moved names are baselined")
        later = run_pass(cfg, provider, None, Universe(cfg), dry_run=True, now=now + timedelta(minutes=1))
        ok(later == 0, "a baselined name does not alert afterwards")

# --------------------------------------------------------- repeat alerts ----
def _one_mover_fixture(tmp, pct, symbol="AUID", tag=None):
    """A snapshot file where only AUID moved, by pct, and nothing else did."""
    with open(os.path.join(ROOT, "fixtures", "snapshots_demo.json"), encoding="utf-8") as fh:
        data = json.load(fh)
    for row in data["snapshots"]:
        pre = float(row["pre_close"])
        row["price"] = f"{pre * (1 + pct / 100):.4f}" if row["symbol"] == symbol else row["pre_close"]
    path = os.path.join(tmp, f"snap_{tag or pct}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return path


def _read_state(tmp):
    return json.load(open(os.path.join(tmp, "movers.json")))


def test_followups():
    print("repeat alerts up the ladder")
    cfg = load_movers(None)
    ok(movers.move_step(4.9, cfg) is None, "below the bar is no step")
    ok(movers.move_step(5.0, cfg) == 5.0, "the crossing is the entry rung")
    ok(movers.move_step(9.99, cfg) == 5.0, "still the entry rung below 10%")
    ok(movers.move_step(10.0, cfg) == 10.0, "10% is the first follow-up rung")
    ok(movers.move_step(25.5, cfg) == 20.0, "25.5% sits on the 20% rung")
    ok(movers.move_step(125.05, cfg) == 120.0, "125% sits on the 120% rung")

    at = datetime(2026, 12, 9, 11, 54, tzinfo=NY)
    m = movers.Mover("FFAI", 10.4, 0.44, 0.3987, 94_550_000, at)
    lines = movers.format_alert(m, minute_volume=150_100, cfg=cfg, level=10,
                                followup=1).split("\n")
    ok(lines[0] == "🚀 استمرار", f"continuation header, not a fresh buy ({lines[0]})")
    ok(lines[2] == "🔹 الحالة | حركة 10%", f"level named in the message ({lines[2]})")
    ok(lines[-2] == "🔂 متابعة رقم 1", f"follow-up is numbered ({lines[-2]})")
    ok(lines[-1] == "⏰ الوقت | 11:54:00", "time stays last")
    ok("🔂" not in movers.format_alert(m, cfg=cfg), "a first alert carries no counter line")

    with tempfile.TemporaryDirectory() as tmp:
        cfg2 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg2["state_dir"] = tmp
        cfg2["warmup_quiet"] = False
        cfg2["baseline_digest"] = False
        cfg2["enable_volume_alerts"] = False
        cfg2["send_gap_seconds"] = 0
        now = datetime(2026, 12, 9, 11, 45, tzinfo=NY)

        def run(pct, minute, tag=None):
            provider = FixtureProvider(_one_mover_fixture(tmp, pct, tag=tag))
            return run_pass(cfg2, provider, None, Universe(cfg2), dry_run=True,
                            now=now + timedelta(minutes=minute))

        ok(run(5.5, 0) == 1, "first crossing alerts once")
        entry = _read_state(tmp)["alerted"]["move:AUID"]
        ok(entry["level"] == 5.0 and entry["followups"] == 0,
           f"crossing recorded at the entry rung ({entry})")

        ok(run(12.0, 1) == 1, "12% sends one follow-up")
        entry = _read_state(tmp)["alerted"]["move:AUID"]
        ok(entry["level"] == 10.0 and entry["followups"] == 1, f"follow-up 1 recorded ({entry})")

        ok(run(12.5, 2) == 0, "same rung does not repeat")
        ok(run(22.0, 3) == 1, "22% sends the second follow-up")
        ok(run(35.0, 4) == 1, "35% sends the third follow-up")
        ok(run(65.0, 5) == 1, "65% sends a fourth, so no cap stops it")
        entry = _read_state(tmp)["alerted"]["move:AUID"]
        ok(entry["level"] == 60.0 and entry["followups"] == 4, f"ladder kept going ({entry})")

        ok(run(4.0, 6) == 0, "a pullback under 4.5% sends nothing")
        ok(_read_state(tmp)["alerted"]["move:AUID"].get("armed") is True, "the pullback re-arms the name")
        ok(run(5.6, 7) == 1, "a fresh cross after the pullback alerts again")
        entry = _read_state(tmp)["alerted"]["move:AUID"]
        ok(entry["level"] == 5.0 and entry["followups"] == 0,
           f"the fresh cross starts a new sequence ({entry})")

        ok(run(4.9, 8) == 0, "chop just under the entry line stays quiet")

    # a pass that raises is retried, so state has to reach disk per alert,
    # otherwise the retry sends the same message twice (XHG got one twice today)
    with tempfile.TemporaryDirectory() as tmp:
        cfg5 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg5["state_dir"] = tmp
        cfg5["warmup_quiet"] = False
        cfg5["baseline_digest"] = False
        cfg5["enable_volume_alerts"] = False
        cfg5["send_gap_seconds"] = 0
        with open(os.path.join(ROOT, "fixtures", "snapshots_demo.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        for i, row in enumerate(data["snapshots"]):
            pre = float(row["pre_close"])
            row["price"] = f"{pre * (1 + (6 + i) / 100):.4f}"
            row["turnover"] = "5000000"
        path5 = os.path.join(tmp, "burst5.json")
        with open(path5, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        calls = []
        real_save = mr.save_state
        mr.save_state = lambda c, s: (calls.append(1), real_save(c, s))
        try:
            n = run_pass(cfg5, FixtureProvider(path5), None, Universe(cfg5), dry_run=True,
                         now=datetime(2026, 12, 9, 11, 45, tzinfo=NY))
        finally:
            mr.save_state = real_save
        ok(len(calls) >= max(1, n), f"state is saved as each alert goes out ({len(calls)} saves for {n} alerts)")

    # a burst of many crossings is paced, strongest first, and the rest wait
    with tempfile.TemporaryDirectory() as tmp:
        cfg3 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg3["state_dir"] = tmp
        cfg3["warmup_quiet"] = False
        cfg3["baseline_digest"] = False
        cfg3["enable_volume_alerts"] = False
        cfg3["send_gap_seconds"] = 0
        cfg3["max_alerts_per_poll"] = 3
        with open(os.path.join(ROOT, "fixtures", "snapshots_demo.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        movers_only = []
        for i, row in enumerate(data["snapshots"]):
            pre = float(row["pre_close"])
            pct = 6 + i
            row["price"] = f"{pre * (1 + pct / 100):.4f}"
            row["turnover"] = "5000000"
            movers_only.append((row["symbol"], pct))
        path = os.path.join(tmp, "burst.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        now = datetime(2026, 12, 9, 11, 45, tzinfo=NY)
        first = run_pass(cfg3, FixtureProvider(path), None, Universe(cfg3), dry_run=True, now=now)
        ok(first == 3, f"one poll sends at most the ceiling ({first})")
        second = run_pass(cfg3, FixtureProvider(path), None, Universe(cfg3), dry_run=True,
                          now=now + timedelta(minutes=1))
        ok(second == min(3, len(movers_only) - 3), f"the rest follow on the next poll ({second})")
        alerted = set(_read_state(tmp)["alerted"].keys())
        strongest = sorted(movers_only, key=lambda kv: -kv[1])[:3]
        ok(all(f"move:{sym}" in alerted for sym, _ in strongest),
           "the strongest names go first")


# --------------------------------------------------- jump off the rolling low --
def test_pop_alert():
    print("jump off the rolling low")
    cfg = load_movers(None)
    now = datetime(2026, 12, 9, 11, 55, tzinfo=NY)
    base = datetime(2026, 12, 9, 10, 30, tzinfo=NY)
    bars = []
    for i in range(12):
        low = 1.58 if i < 6 else 1.60
        bars.append({"t": base + timedelta(minutes=5 * i), "o": low, "h": low + 0.01,
                     "l": low, "c": low + 0.005, "v": 1000})
    bars_map = {"AAA": bars}
    state = {"date": "2026-12-09"}

    ok(movers.find_pops(bars_map, {"AAA": 1.60}, state, cfg, now, volume_by={"AAA": 4.0}) == [],
       "no pop without the 5% jump")
    ok(movers.find_pops(bars_map, {"AAA": 1.68}, state, cfg, now, volume_by={}) == [],
       "no pop without a volume burst")
    hits = movers.find_pops(bars_map, {"AAA": 1.68}, state, cfg, now, volume_by={"AAA": 4.0})
    ok(len(hits) == 1, "pop fires on 5% off the low, with volume")
    pop = hits[0]
    ok(abs(pop.ref - 1.60) < 1e-9, f"reference is the rolling low ({pop.ref})")
    ok(abs(pop.pct - 5.0) < 1e-9 and pop.multiple == 4.0, "pop carries the gain and the volume multiple")
    ok(movers.find_pops(bars_map, {"AAA": 1.60}, state, cfg, now,
                        volume_by={"AAA": 4.0}) == [], "the same low does not re-fire")

    state["pop"]["AAA"] = {"ref": 1.68, "ts": now.isoformat()}
    ok(movers.find_pops(bars_map, {"AAA": 1.70}, state, cfg, now, volume_by={"AAA": 4.0}) == [],
       "after a pop the next one needs another 5% from the alert price")
    again = movers.find_pops(bars_map, {"AAA": 1.77}, state, cfg, now, volume_by={"AAA": 4.0})
    ok(len(again) == 1 and abs(again[0].ref - 1.68) < 1e-9, "a second pop measures from the last alert")

    state["pop"]["AAA"] = {"ref": 1.90, "ts": now.isoformat()}
    ok(movers.find_pops(bars_map, {"AAA": 1.62}, state, cfg, now, volume_by={"AAA": 4.0}) == [],
       "a faded name does not pop off a stale high")
    ok(abs(state["pop"]["AAA"]["ref"] - 1.60) < 1e-9, "the reference follows the price down")

    lines = movers.format_pop_alert(pop, cfg, liquidity=12_500_000).split("\n")
    ok(lines[0] == "🚀 قفزة", f"jump header ({lines[0]})")
    ok(lines[2] == "🔹 الحالة | قفزة 5.0% من 1.60$", f"jump states the gain and the base ({lines[2]})")
    ok(lines[4] == "💰 السعر الحالي | 1.68$ (+5.0% من القاع)", f"price line names the low ({lines[4]})")
    ok(lines[5] == "📊 فوليوم 5 دقايق | 4.0x", f"volume multiple shown ({lines[5]})")
    ok(lines[6] == "💵 السيولة | 12.50M$", "liquidity line")
    ok(lines[-1] == "⏰ الوقت | 11:55:00", "time last")


# ------------------------------------ one card per move, one message per event --
def test_duplicate_and_merge():
    print("one card per move, one message per event")
    cfg = load_movers(None)
    now = datetime(2026, 12, 9, 11, 45, tzinfo=NY)

    ok(movers.duplicate_within({}, "move:AAA", "5|0", now, cfg) is None,
       "nothing sent yet is never a duplicate")
    book = {"move:AAA": {"level": "5|0", "ts": (now - timedelta(minutes=2)).isoformat()}}
    ok(movers.duplicate_within(book, "move:AAA", "5|0", now, cfg) == 2.0,
       "the same card two minutes later is a duplicate")
    ok(movers.duplicate_within(book, "move:AAA", "10|1", now, cfg) is None,
       "a continuation at the next rung is new information")
    old = {"move:AAA": {"level": "5|0", "ts": (now - timedelta(minutes=6)).isoformat()}}
    ok(movers.duplicate_within(old, "move:AAA", "5|0", now, cfg) is None,
       "outside the five-minute window the same card goes out again")
    ok(movers.duplicate_within(book, "move:AAA", "5|0", now, {"dedupe_minutes": 0}) is None,
       "a zero window switches the guard off")

    # WDC, Dec 15: two identical 5% cards six seconds apart
    with tempfile.TemporaryDirectory() as tmp:
        cfg2 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg2["state_dir"] = tmp
        cfg2["warmup_quiet"] = False
        cfg2["baseline_digest"] = False
        cfg2["enable_volume_alerts"] = False
        cfg2["send_gap_seconds"] = 0
        base = datetime(2026, 12, 9, 11, 45, tzinfo=NY)

        def run(pct, minute):
            provider = FixtureProvider(_one_mover_fixture(tmp, pct, tag=f"d{minute}"))
            return run_pass(cfg2, provider, None, Universe(cfg2), dry_run=True,
                            now=base + timedelta(minutes=minute))

        ok(run(5.5, 0) == 1, "the first 5% card goes out")
        ok(run(4.0, 1) == 0, "a dip under 4.5% arms the name")
        ok(run(5.6, 2) == 0, "the same 5% card two minutes later is not repeated")
        ok(run(4.0, 3) == 0, "another dip arms it again")
        ok(run(12.0, 4) == 0,
           "a re-armed cross still reads the same card, so it waits for the window (TE)")
        ok(run(12.0, 8) == 1, "after the window the same cross goes out")

    # a jump and the volume burst behind it are one message, not two
    with tempfile.TemporaryDirectory() as tmp:
        cfg3 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg3["state_dir"] = tmp
        cfg3["warmup_quiet"] = False
        cfg3["baseline_digest"] = False
        cfg3["send_gap_seconds"] = 0
        cfg3["plan_card"] = False
        cfg3["pop_enabled"] = True
        cfg3["enable_volume_alerts"] = True
        start = datetime(2026, 12, 9, 9, 30, tzinfo=NY)
        bars = []
        for i in range(27):
            t = start + timedelta(minutes=5 * i)
            if i == 26:
                bars.append([t.isoformat(), 1.00, 1.12, 1.00, 1.10, 400000])
            else:
                bars.append([t.isoformat(), 1.00, 1.005, 0.995, 1.00, 1000])
        path = os.path.join(tmp, "pop.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"symbol": "POPX",
                       "sessions": [{"date": "2026-12-09", "bars": bars}],
                       "snapshots": [{"symbol": "POPX", "price": "1.10", "pre_close": "1.00",
                                      "volume": "900000", "turnover": "5000000",
                                      "minute_volume": 50000}]}, fh)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            n = run_pass(cfg3, FixtureProvider(path), None, Universe(cfg3), dry_run=True,
                         now=datetime(2026, 12, 9, 11, 46, tzinfo=NY))
        out = buf.getvalue()
        ok(n == 1, f"a jump and a volume burst send one message, not two ({n})")
        ok(out.count("🔹 الرمز | POPX") == 1, "the symbol appears in exactly one card")
        ok("⚡ قفزة" in out and "فوليوم" in out, "that one card carries both the volume and the jump")
        ok(_read_state(tmp)["pop"]["POPX"]["ref"] == 1.10,
           "the jump is remembered, so the next one measures from here")

    # a dropped connection must not kill the pass: three passes died on
    # ConnectionResetError from requests on Dec 16 and every alert behind them
    # waited for the next poll
    class _DropTelegram:
        def __init__(self):
            self.calls = 0

        def send_message(self, text):
            self.calls += 1
            raise ConnectionResetError(104, "Connection reset by peer")

    with tempfile.TemporaryDirectory() as tmp:
        cfg4 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg4["state_dir"] = tmp
        cfg4["warmup_quiet"] = False
        cfg4["baseline_digest"] = False
        cfg4["enable_volume_alerts"] = False
        cfg4["send_gap_seconds"] = 0
        cfg4["plan_card"] = False
        cfg4["send_retry_seconds"] = 0        # no real waiting inside the suite
        dropper = _DropTelegram()
        n = run_pass(cfg4, FixtureProvider(_one_mover_fixture(tmp, 6.0, tag="drop")), dropper,
                     Universe(cfg4), dry_run=False,
                     now=datetime(2026, 12, 9, 11, 45, tzinfo=NY))
        ok(n == 1, "a dropped telegram connection does not abort the pass")
        ok(dropper.calls == 3, "the send is tried three times before it is given up on")
        ok("move:AUID" not in _read_state(tmp).get("alerted", {}),
           "a send that failed is not recorded, so the next pass tries again")
        lost = os.path.join(tmp, "lost_alerts.jsonl")
        ok(os.path.exists(lost), "a message that never went out is written to lost_alerts.jsonl")
        with open(lost, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        ok(len(rows) == 1 and rows[0]["symbol"] == "AUID" and rows[0]["kind"] == "alert",
           "the lost row names the symbol and the kind")
        ok("Connection reset" in rows[0]["error"], "and keeps the exact error")

    # a send that drops once and then goes through is not a lost alert
    class _FlakyTelegram:
        def __init__(self, fail_first=1):
            self.calls = 0
            self.fail_first = fail_first

        def send_message(self, text):
            self.calls += 1
            if self.calls <= self.fail_first:
                raise ConnectionResetError(104, "Connection reset by peer")

    with tempfile.TemporaryDirectory() as tmp:
        cfg6 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg6["state_dir"] = tmp
        cfg6["warmup_quiet"] = False
        cfg6["baseline_digest"] = False
        cfg6["enable_volume_alerts"] = False
        cfg6["send_gap_seconds"] = 0
        cfg6["plan_card"] = False
        cfg6["send_retry_seconds"] = 0
        flaky = _FlakyTelegram()
        n = run_pass(cfg6, FixtureProvider(_one_mover_fixture(tmp, 6.0, tag="flaky")), flaky,
                     Universe(cfg6), dry_run=False,
                     now=datetime(2026, 12, 9, 11, 46, tzinfo=NY))
        ok(n == 1, "a single reset still delivers the alert")
        ok(flaky.calls == 2, "the retry is what delivered it")
        ok("move:AUID" in _read_state(tmp).get("alerted", {}),
           "a delivered retry is recorded, so the next pass does not repeat it")
        ok(not os.path.exists(os.path.join(tmp, "lost_alerts.jsonl")),
           "nothing is written to lost_alerts when the retry works")

    # a name on the day's block list never reaches a rule (reverse splits)
    with tempfile.TemporaryDirectory() as tmp:
        cfg5 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg5["state_dir"] = tmp
        cfg5["warmup_quiet"] = False
        cfg5["baseline_digest"] = False
        cfg5["enable_volume_alerts"] = False
        cfg5["send_gap_seconds"] = 0
        cfg5["plan_card"] = False
        cfg5["skip_symbols"] = ["AUID"]
        n = run_pass(cfg5, FixtureProvider(_one_mover_fixture(tmp, 400.0, tag="skip")), None,
                     Universe(cfg5), dry_run=True,
                     now=datetime(2026, 12, 9, 11, 45, tzinfo=NY))
        ok(n == 0, "a symbol on the block list sends nothing, even at +400%")
        ok("move:AUID" not in _read_state(tmp).get("alerted", {}),
           "and it is not recorded either, so it can alert once it comes off the list")


# ------------------------------------------------------------------ plan card --
def test_plan_card():
    print("plan card")
    from scanner import plan as planmod

    cfg = load_movers(None)
    now = datetime(2026, 12, 9, 12, 4, tzinfo=NY)

    # stop band: tight base with a small ATR hits the 5% floor
    stop, pct, note, atr_pct, base_dist = planmod.stop_for(99.9, 100.3, 1.0, cfg)
    ok(abs(pct - 5.0) < 1e-9 and abs(stop - 100.3 * 0.95) < 1e-9,
       f"tight base and small atr sit on the 5% floor ({pct})")
    ok("ضيِّق" in note or "ضيّق" in note, "the card says why the stop is tight")
    # a jumpy name is pushed to the wide end but never past it
    stop, pct, note, atr_pct, base_dist = planmod.stop_for(99.9, 100.3, 20.0, cfg)
    ok(abs(pct - 8.0) < 1e-9, f"a large atr is capped at 8% ({pct})")
    ok("واسع" in note, "the card says why the stop is wide")
    # a middle case stays where the maths puts it
    stop, pct, note, atr_pct, base_dist = planmod.stop_for(96.0, 100.0, 4.0, cfg)
    ok(5.0 < pct < 8.0, f"a middle case lands inside the band ({pct:.2f})")
    ok("جوّه النطاق" in note, "the card explains the middle case")

    # bars: a drift up, a tight 3-bar base, then a breakout bar
    t0 = datetime(2026, 12, 9, 9, 30, tzinfo=NY)
    bars, t, px = [], t0, 95.0
    for _ in range(12):
        bars.append({"t": t, "o": px, "h": px + 1.0, "l": px - 0.6, "c": px + 0.4, "v": 1000})
        t, px = t + timedelta(minutes=5), px + 0.4
    for _ in range(3):
        bars.append({"t": t, "o": 100.0, "h": 100.3, "l": 99.9, "c": 100.1, "v": 900})
        t += timedelta(minutes=5)
    bars.append({"t": t, "o": 100.2, "h": 101.6, "l": 100.2, "c": 101.5, "v": 5000})

    base = planmod.find_base(bars)
    ok(base is not None and abs(base.hi - 100.3) < 1e-9 and abs(base.lo - 99.9) < 1e-9,
       f"base found from the bars ({base})")
    ok(base.bars == 3 and base.bars_since == 0, "base is the three bars before the breakout")

    plan = planmod.build_plan("TEST", bars, [], 101.5, cfg, now, liquidity=5_000_000)
    ok(plan is not None, "plan built for a breakout still near the base")
    ok(len(plan.targets) == 4, "four rungs")
    rungs = [round(pct, 2) for _, pct, _ in plan.targets]
    ok(rungs == [5.0, 10.0, 15.0, 25.0], f"rungs are the fixed ladder ({rungs})")
    tops = [round(level, 4) for level, _, _ in plan.targets]
    ok(tops == [round(100.3 * r, 4) for r in (1.05, 1.10, 1.15, 1.25)],
       f"rungs measured from the top of the zone ({tops})")
    ok(plan.stop < 100.3 * 0.95 + 1e-6, "stop is below the zone top by at least 5%")

    # the day percentage is mandatory on the card, from the consolidated close
    plan_pct = planmod.build_plan("TEST", bars, [], 101.5, cfg, now, liquidity=5_000_000,
                                  day_pct=31.1, delayed=True, delay_minutes=15)
    card_pct = planmod.format_plan(plan_pct, cfg).split("\n")
    ok(any(l.startswith("💰 السعر الحالي |") and "(+31.1% اليوم)" in l for l in card_pct),
       f"the price line always carries the day percentage ({[l for l in card_pct if l.startswith('💰')]})")
    ok(any(l.startswith("📊 فوق القاعدة |") for l in card_pct),
       "how far it is above the zone is a second line, never instead of the day %")
    ok(any(l.startswith("⏱ البيانات | سعر مجمع متأخر ~15") for l in card_pct),
       "a delayed mark is flagged on the card")
    live_card = planmod.format_plan(plan, cfg)
    ok("متأخر" not in live_card, "a live card carries no delay note")

    text = planmod.format_plan(plan, cfg)
    lines = text.split("\n")
    ok(lines[0] == "🧭 خطة TEST", f"card header ({lines[0]})")
    from scanner.movers import fmt_price as fmt_price_test
    exit_line = [l for l in lines if l.startswith("📤 الخروج |")]
    ok(len(exit_line) == 1, "the card carries a staged-exit line")
    ok(fmt_price_test(100.3 * 1.05) in exit_line[0] and fmt_price_test(100.3 * 1.10) in exit_line[0],
       f"a third out at the first two rungs, priced from the card ({exit_line[0]})")
    stop_line = [l for l in lines if l.startswith("🛑 إدارة الوقف |")]
    ok(len(stop_line) == 1 and fmt_price_test(100.3) in stop_line[0],
       f"the stop moves to the zone top after the first target ({stop_line})")
    ok("شمعة 5 دقايق" in stop_line[0], "and the 5-minute close rule is stated")
    ok(any(l.startswith("🟦 منطقة الشراء | 99.90$ - 100.30$") for l in lines), "zone line is a range")
    ok(any(l.startswith("🛑 الوقف |") and "خسارة" in l for l in lines), "stop line carries the % risk")
    ok(sum(1 for l in lines if l.startswith("🎯 هدف")) == 4, "four target lines")
    ok(any(l.startswith("📈 VWAP |") for l in lines), "vwap line")
    ok(any(l.startswith("🔴 مقاومة قريبة |") for l in lines), "resistance line")
    ok(any(l.startswith("⚖️") for l in lines), "the card says which way the stop leaned")
    ok(any(l.startswith("📝 ليه المنطقة هنا |") for l in lines), "the why line")
    ok(lines[-1].startswith("⏰ الوقت |"), "time last")

    # a real level just under a rung is named, and the rung stays
    prior = [{"t": t0 - timedelta(days=1), "o": 100, "h": 104.6, "l": 99, "c": 100, "v": 1000}]
    plan2 = planmod.build_plan("TEST", bars, [prior], 101.5, cfg, now)
    noted = [note for _, _, note in plan2.targets]
    ok(any("مقاومة على" in n for n in noted), f"resistance under a rung is named ({noted})")
    ok(len(plan2.targets) == 4, "naming a level does not drop the rung")

    ok(planmod.build_plan("TEST", bars, [], 100.0, cfg, now) is None,
       "no card while the price is back inside the base")


# ------------------------------------------------------------- block digest ---
def test_digest():
    print("block digest")
    cfg = load_movers(None)
    at = datetime(2026, 12, 9, 11, 54, tzinfo=NY)
    ms = [
        movers.Mover("AAA", 12.34, 2.5, 2.0, 3_000_000, at),
        movers.Mover("BBB", 125.05, 0.2102, 0.0934, 94_550_000, at),
        movers.Mover("CCC", 5.02, 40.055, 38.14, 296_770_000, at),
    ]
    lines = movers.format_digest(ms, at, cfg).split("\n")
    ok(lines[0] == "📊 فوق 5% دلوقتي", f"digest header ({lines[0]})")
    ok(lines[1] == "🔢 العدد | 3", f"digest count ({lines[1]})")
    ok(lines[2] == "⏰ الوقت | 11:54", f"digest time ({lines[2]})")
    names = [l for l in lines if l.startswith("🔹 ")]
    ok(names == ["🔹 BBB | +125.0%", "🔹 AAA | +12.3%", "🔹 CCC | +5.0%"],
       f"digest sorted by move, strongest first ({names})")
    ok("💰 0.2102$ | 💵 94.55M$" in lines, "digest row carries price and turnover")
    ok(sum(1 for l in lines if l.startswith("🔹 ")) == 3, "one block per name")

    many = [movers.Mover(f"S{i:02d}", 20 - i, 1.0, 0.9, 2_000_000, at) for i in range(30)]
    capped = movers.format_digest(many, at, cfg).split("\n")
    ok(sum(1 for l in capped if l.startswith("🔹 ")) == cfg["digest_cap"],
       f"cap limits the listed names ({cfg['digest_cap']})")
    ok(capped[-1] == "➕ وكمان 5 سهم فوق الحد", f"tail counts the hidden names ({capped[-1]})")
    ok("🔢 العدد | 30" in capped, "header counts every qualifier, not just the listed ones")

    empty = movers.format_digest([], at, cfg).split("\n")
    ok(empty[:2] == ["📊 فوق 5% دلوقتي", "🔢 العدد | 0"], "a quiet block still says zero")

    with tempfile.TemporaryDirectory() as tmp:
        cfg2 = load_movers(os.path.join(ROOT, "config.movers.fixture.json"))
        cfg2["state_dir"] = tmp
        provider = FixtureProvider(os.path.join(ROOT, "fixtures", "snapshots_demo.json"))
        now = datetime(2026, 12, 9, 11, 45, tzinfo=NY)
        sent = run_pass(cfg2, provider, None, Universe(cfg2), dry_run=True, now=now, digest=True)
        ok(sent == 1, f"the digest counts as one message ({sent})")
        state = json.load(open(os.path.join(tmp, "movers.json")))
        ok(any(k.startswith("move:AUID") for k in state["alerted"]),
           "names listed in the digest are baselined")
        after = run_pass(cfg2, provider, None, Universe(cfg2), dry_run=True, now=now + timedelta(minutes=1))
        ok(after == 0, "no individual repeat for a name the digest already listed")


# ------------------------------------------------- bars built from snapshots ---
def test_volbuild():
    print("volbuild")
    from scanner import volbuild
    from datetime import timezone

    state = {"date": "2026-12-09"}
    t0 = datetime(2026, 12, 9, 15, 0, 30, tzinfo=timezone.utc)
    volbuild.observe(state, [{"symbol": "AUID", "price": 1.0, "volume": 1000}], t0)
    ok(volbuild.minute_volume(state, "AUID") is None, "first poll has no minute volume yet")

    cum = 1000
    for i in range(1, 7):
        cum += 600
        volbuild.observe(
            state,
            [{"symbol": "AUID", "price": 1.0 + i / 100, "volume": cum}],
            t0 + timedelta(minutes=i),
        )
    bars = volbuild.bars_map(state, ["AUID"]).get("AUID") or []
    # minutes 15:01-15:04 close the 15:00 window; 15:05 opens the 15:05 window
    ok(len(bars) == 2, f"two 5-minute windows touched (got {len(bars)})")
    ok(abs(sum(b["v"] for b in bars) - 3000) < 1, "every polled share lands in exactly one bar")
    ok(abs(bars[0]["v"] - 2400) < 1, f"15:00 window holds four minutes (got {bars[0]['v']})")
    ok(abs(bars[1]["v"] - 600) < 1, "15:05 window holds the fifth minute")
    ok(bars[0]["h"] >= bars[0]["c"] >= bars[0]["l"], "bar high/low bracket the close")
    ok(abs(volbuild.minute_volume(state, "AUID") - 600) < 1, "last completed minute volume")

    # a three minute gap spreads its delta over three minutes
    state2 = {"date": "2026-12-09"}
    volbuild.observe(state2, [{"symbol": "X", "price": 2.0, "volume": 0}], t0)
    volbuild.observe(state2, [{"symbol": "X", "price": 2.0, "volume": 900}], t0 + timedelta(minutes=3))
    volbuild.observe(state2, [{"symbol": "X", "price": 2.0, "volume": 900}], t0 + timedelta(minutes=6))
    bars2 = volbuild.bars_map(state2, ["X"]).get("X") or []
    ok(sum(b["v"] for b in bars2) > 0, "gap delta lands in the bar series")

    # a volume counter that resets (new session) must not produce a negative bar
    state3 = {"date": "2026-12-09"}
    volbuild.observe(state3, [{"symbol": "Y", "price": 3.0, "volume": 5000}], t0)
    volbuild.observe(state3, [{"symbol": "Y", "price": 3.0, "volume": 200}], t0 + timedelta(minutes=1))
    volbuild.observe(state3, [{"symbol": "Y", "price": 3.0, "volume": 200}], t0 + timedelta(minutes=6))
    ok(not volbuild.bars_map(state3, ["Y"]), "counter reset is ignored")

    # seeding never overwrites bars the bot already built
    state4 = {"date": "2026-12-09"}
    volbuild.observe(state4, [{"symbol": "Z", "price": 1.0, "volume": 0}], t0)
    volbuild.observe(state4, [{"symbol": "Z", "price": 1.0, "volume": 100}], t0 + timedelta(minutes=1))
    volbuild.observe(state4, [{"symbol": "Z", "price": 1.0, "volume": 100}], t0 + timedelta(minutes=6))
    built = len(volbuild.bars_map(state4, ["Z"]).get("Z") or [])
    seed = {"Z": [{"t": t0 - timedelta(minutes=5), "o": 1, "h": 1, "l": 1, "c": 1, "v": 50},
                  {"t": t0 - timedelta(minutes=10), "o": 1, "h": 1, "l": 1, "c": 1, "v": 40}]}
    added = volbuild.seed(state4, seed, t0 + timedelta(minutes=6))
    after = len(volbuild.bars_map(state4, ["Z"]).get("Z") or [])
    ok(added == 2 and after == built + 2, "seed adds older bars without replacing built ones")


class _Resp:
    def __init__(self, body, status=200):
        self._body = body
        self.status_code = status
        self.text = str(body)

    def json(self):
        return self._body


class _Session:
    """Stands in for requests.Session with canned Alpaca payloads."""

    def __init__(self, routes):
        self.routes = routes
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        path = url.split("data.alpaca.markets")[-1]
        self.calls.append((path, params))
        for key, body in self.routes.items():
            if path.startswith(key):
                return _Resp(body)
        return _Resp({"message": "not found"}, 404)


def test_stale_bar_guard():
    print("stale bar guard")
    now = datetime(2026, 12, 9, 11, 47, tzinfo=NY)
    cfg = load_movers(None)
    bars = []
    start = now - timedelta(minutes=120)
    for i in range(22):
        bars.append({"t": start + timedelta(minutes=5 * i), "o": 1, "h": 1, "l": 1, "c": 1, "v": 1000})
    bars[-1]["v"] = 900_000  # a big bar, but it closed more than 12 minutes ago
    ok(movers.find_volume_spikes({"X": bars}, cfg, now) == [], "a stale bar does not alert")
    fresh = [dict(b) for b in bars]
    for i, b in enumerate(fresh):
        b["t"] = now - timedelta(minutes=5 * (len(fresh) - i))
    fresh[-1]["t"] = now - timedelta(minutes=6)
    fresh[-1]["v"] = 900_000
    ok(len(movers.find_volume_spikes({"X": fresh}, cfg, now)) == 1, "a fresh bar does alert")


def test_alpaca_provider():
    print("alpaca provider")
    from scanner.providers.alpaca import AlpacaProvider

    universe_body = {
        "most_actives": [
            {"symbol": "FFAI", "volume": 225934603, "trade_count": 170739},
            {"symbol": "AUID", "volume": 167374976, "trade_count": 276077},
            {"symbol": "SOXL", "volume": 130779349, "trade_count": 940632},
        ]
    }
    trades_body = {"most_actives": [{"symbol": "MOBX", "volume": 107554439, "trade_count": 359548},
                                    {"symbol": "FFAI", "volume": 225934603, "trade_count": 170739}]}
    # IEX snapshots: real-time marks. AUID is the normal case, WIDE has a
    # 20%-wide quote, OLD is a name IEX has barely traded for a week.
    iex_snap = {
        "AUID": {
            "latestTrade": {"p": 0.50, "t": "2026-12-09T16:14:00Z"},
            "latestQuote": {"bp": 0.495, "ap": 0.505, "t": "2026-12-09T16:14:01Z"},
            "dailyBar": {"c": 0.50, "v": 434315, "vw": 0.56, "o": 0.54, "h": 0.62, "l": 0.49},
            "prevDailyBar": {"c": 0.3949, "t": "2026-12-02T05:00:00Z"},
        },
        "WIDE": {
            "latestTrade": {"p": 5.88, "t": "2026-12-09T16:13:00Z"},
            "latestQuote": {"bp": 4.91, "ap": 6.00, "t": "2026-12-09T16:14:01Z"},
            "dailyBar": {"c": 5.88, "v": 22456, "vw": 4.64, "o": 4.04, "h": 6.02, "l": 3.29},
            "prevDailyBar": {"c": 3.335, "t": "2026-12-02T05:00:00Z"},
        },
        "OLD": {
            "latestTrade": {"p": 1.10, "t": "2026-12-09T16:14:00Z"},
            "latestQuote": {"bp": 1.09, "ap": 1.11, "t": "2026-12-09T16:14:01Z"},
            "dailyBar": {"c": 1.10, "v": 5000, "vw": 1.10, "o": 1.1, "h": 1.1, "l": 1.1},
            "prevDailyBar": {"c": 1.00, "t": "2026-12-02T05:00:00Z"},
        },
    }
    # consolidated tape (15 minutes behind): the honest previous close, plus the
    # last consolidated print used when the IEX quote is too wide to trust.
    cons_snap = {
        "AUID": {
            "latestTrade": {"p": 0.49, "t": "2026-12-09T16:00:00Z"},
            "prevDailyBar": {"c": 0.40, "t": "2026-12-08T05:00:00Z"},
        },
        "WIDE": {
            "latestTrade": {"p": 4.79, "t": "2026-12-09T16:00:00Z"},
            "prevDailyBar": {"c": 3.21, "t": "2026-12-08T05:00:00Z"},
        },
        "OLD": {
            "latestTrade": {"p": 1.10, "t": "2026-12-09T16:00:00Z"},
            # no session close for a week: there is no honest denominator
            "prevDailyBar": {"c": 1.00, "t": "2026-12-02T05:00:00Z"},
        },
    }
    session = _Session({
        "/v1beta1/screener/stocks/most-actives": universe_body,
        "/v2/stocks/snapshots": iex_snap,
        "/v2/stocks/bars": {"bars": {"AUID": [{"t": "2026-12-09T15:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 10}]}},
    })
    p = AlpacaProvider("key", "secret")
    p.s = session

    def get(url, params=None, timeout=None):
        path = url.split("data.alpaca.markets")[-1]
        session.calls.append((path, params))
        if path.startswith("/v1beta1/screener/stocks/most-actives"):
            return _Resp(trades_body if (params or {}).get("by") == "trades" else universe_body)
        if path.startswith("/v2/stocks/snapshots"):
            feed = (params or {}).get("feed")
            return _Resp(cons_snap if feed and feed != "iex" else iex_snap)
        return _Resp({"bars": {"AUID": [{"t": "2026-12-09T15:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 10},
                                         {"t": "2026-12-09T15:05:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 20}]}})
    session.get = get

    symbols = p.movers_universe(200)
    ok(symbols == ["FFAI", "AUID", "SOXL", "MOBX"], f"universe merges volume and trades ({symbols})")
    ok(p.consolidated_volume["FFAI"] == 225934603, "consolidated volume captured from the screener")

    now = datetime(2026, 12, 9, 16, 15, tzinfo=timezone.utc)
    rows = p.snapshot_rows(["AUID", "WIDE", "OLD"], now=now)
    ok(len(rows) == 2, f"snapshots parsed, stale-close name dropped ({len(rows)})")
    ok(p.dropped_stale_prev_close == 1, "a name with no fresh consolidated close is dropped")
    by_symbol = {r["symbol"]: r for r in rows}

    row = by_symbol["AUID"]
    ok(abs(row["dollar_volume"] - 167374976 * 0.50) < 1, "liquidity uses consolidated volume x price")
    ok(row["dollar_volume_feed"] < row["dollar_volume"], "IEX-only turnover kept separately")
    ok(row["prev_close_src"] == "consolidated" and abs(row["prev_close"] - 0.40) < 1e-9,
       "previous close comes from the consolidated tape, not the stale IEX bar")
    ok(abs(movers.pct_change(row) - 25.0) < 0.05,
       f"move computed off the consolidated close ({movers.pct_change(row):.2f}%)")
    ok(row["price_src"] == "iex" and row["delayed"] is False, "a tight quote keeps the real-time IEX mark")

    wide = by_symbol["WIDE"]
    ok(wide["spread_pct"] > 3, f"wide spread detected ({wide['spread_pct']}%)")
    ok(wide["price_src"] == "consolidated" and wide["delayed"] is True,
       "a 20%-wide quote hands the mark to the consolidated tape")
    ok(abs(wide["price"] - 4.79) < 1e-9, f"price line uses the consolidated print ({wide['price']})")
    ok(abs(movers.pct_change(wide) - 49.2) < 0.05,
       f"and its percentage uses the consolidated close ({movers.pct_change(wide):.2f}%)")
    ok(wide["delay_minutes"] == 15, f"delay in minutes carried on the row ({wide['delay_minutes']})")

    late = p.snapshot_rows(["AUID"], now=datetime(2026, 12, 9, 17, 30, tzinfo=timezone.utc))[0]
    ok(late["price_src"] == "consolidated" and late["delayed"] is True,
       "a stale IEX print also hands the mark to the tape")

    digest = movers.format_digest(
        [movers.Mover("WIDE", 49.2, 4.79, 3.21, 72_900_000, datetime(2026, 12, 9, 12, 0, tzinfo=NY),
                      price_src="consolidated", delayed=True, delay_minutes=15)],
        datetime(2026, 12, 9, 12, 0, tzinfo=NY), {}, cap=25)
    ok("مجمعة متأخرة ~15" in digest, "digest says the tape is behind")
    alert = movers.format_alert(
        mover=movers.Mover("WIDE", 49.2, 4.79, 3.21, 72_900_000, datetime(2026, 12, 9, 12, 0, tzinfo=NY),
                           price_src="consolidated", delayed=True, delay_minutes=15),
        cfg={"move_pct": 5, "show_liquidity": True})
    ok("سعر مجمع متأخر ~15" in alert, "alert says the price is a delayed consolidated print")
    live_alert = movers.format_alert(
        mover=movers.Mover("AUID", 25.0, 0.50, 0.40, 5_000_000, datetime(2026, 12, 9, 12, 0, tzinfo=NY)),
        cfg={"move_pct": 5, "show_liquidity": True})
    ok("متأخر" not in live_alert, "a live mark carries no delay note")

    bars = p.fetch_bars(["AUID"], count=1)
    ok(len(bars["AUID"]) == 1, "fetch_bars honours count")
    ok(p.minute_volume(["AUID"]) == {}, "no recent minute bars on the free plan")
    ok(p.supports_minute_bars is False, "provider declares that bars are built locally")


def test_extra_chats():
    """The owner's chat is the only one that can fail a send; extras never cost him."""
    from scanner import telegram as tgmod

    calls = []
    fail_ids = set()

    class _Resp:
        status_code = 200
        def __init__(self, body):
            self._body = body
        def json(self):
            return self._body

    def fake_post(url, data=None, files=None, timeout=None):
        cid = str((data or {}).get("chat_id"))
        calls.append(cid)
        if cid in fail_ids:
            return _Resp({"ok": False, "description": "chat not found"})
        return _Resp({"ok": True, "result": {"message_id": len(calls)}})

    real_post = tgmod.requests.post
    tgmod.requests.post = fake_post
    try:
        t = tgmod.Telegram("tok", "100", extra_chat_ids=["200", "100", " 300 "])
        ok(t.extra_chat_ids == ["200", "300"], "extra chats: the owner's own id is not repeated")
        calls.clear()
        t.send_message("hello")
        ok(calls == ["100", "200", "300"], "extra chats: owner first, then each extra, same text")
        calls.clear()
        t.send_message("his own question", fanout=False)
        ok(calls == ["100"], "extra chats: an answer to his own question stays in his chat")
        fail_ids.add("200")
        calls.clear()
        body = t.send_message("again")
        ok(body.get("ok") is True and calls == ["100", "200", "300"],
           "extra chats: a failed extra does not stop the others")
        ok(t.extra_failures == 1, "extra chats: the failure is counted")
        fail_ids.clear()
        calls.clear()
        tgmod.Telegram("tok", "100", extra_chat_ids=[]).send_message("solo")
        ok(calls == ["100"], "no extra chats configured: one send, exactly as before")
    finally:
        tgmod.requests.post = real_post

    os.environ["TELEGRAM_EXTRA_CHAT_IDS"] = "111, 222"
    try:
        ok(load_movers(None)["telegram_extra_chat_ids"] == ["111", "222"],
           "env: TELEGRAM_EXTRA_CHAT_IDS becomes a list")
    finally:
        os.environ.pop("TELEGRAM_EXTRA_CHAT_IDS", None)
    ok(load_movers(None)["telegram_extra_chat_ids"] == [], "env: unset means no extra chats")


if __name__ == "__main__":
    test_calendar()
    test_indicators()
    test_sessions()
    test_strategy()
    test_webull_parse()
    test_text_and_card()
    test_timing()
    test_movers_parsing()
    test_movers_format()
    test_movers_rules()
    test_movers_end_to_end()
    test_session_windows()
    test_warmup()
    test_digest()
    test_followups()
    test_pop_alert()
    test_duplicate_and_merge()
    test_plan_card()
    test_run_deadline()
    test_volbuild()
    test_stale_bar_guard()
    test_alpaca_provider()
    test_extra_chats()
    # --- the wide scan: every US equity, not just the screener's 100 ------
    class _WideProvider:
        name = "wide"
        def __init__(self, hits):
            self.hits = hits
            self.scans = 0
        def all_symbols(self):
            return ["AAA", "BBB", "CCC"]
        def prev_closes(self, symbols, batch=500, days=10):
            return {s: 10.0 for s in symbols}
        def wide_day_moves(self, prev, threshold_pct, symbols=None, batch=500, feed=None,
                           lookback_minutes=15):
            self.scans += 1
            return dict(self.hits)

    wide_cfg = dict(CFG)
    wide_cfg.update({"wide_scan": True, "wide_scan_minutes": 5, "watch_max": 250})
    wst = {"date": "2026-12-10", "alerted": {}}
    wp = _WideProvider({"SKYD": 6.0, "TOPP": 7.5})
    t1 = datetime(2026, 12, 10, 14, 33, tzinfo=NY)
    got = wide_scan_merge(wide_cfg, wp, wst, t1)
    ok(sorted(got) == ["SKYD", "TOPP"], "wide scan watches a mover the screener never listed")
    ok(wst["watch"]["SKYD"] == 6.0, "wide scan keeps the day move with the name")
    wp2 = _WideProvider({})
    got2 = wide_scan_merge(wide_cfg, wp2, wst, datetime(2026, 12, 10, 14, 34, tzinfo=NY))
    ok(sorted(got2) == ["SKYD", "TOPP"] and wp2.scans == 0,
       "wide scan does not rescan inside its cadence")
    wide_scan_merge(wide_cfg, wp2, wst, datetime(2026, 12, 10, 14, 39, tzinfo=NY))
    ok(wp2.scans == 1, "wide scan runs again once the cadence has passed")
    capped = dict(wide_cfg); capped["watch_max"] = 2
    got4 = wide_scan_merge(capped, _WideProvider({"A": 1.0, "B": 9.0, "C": 5.0}),
                           {"date": "2026-12-10", "alerted": {}}, t1)
    ok(len(got4) == 2 and "B" in got4 and "A" not in got4,
       "watch set keeps the strongest names when it hits the cap")
    off = dict(wide_cfg); off["wide_scan"] = False
    ok(wide_scan_merge(off, _WideProvider({"X": 9.0}), {"date": "d", "alerted": {}}, t1) == [],
       "wide scan can be switched off")

    # --- a name already past the line at block start still alerts ---------
    wcfg = load_movers(None)
    wcfg.update({"baseline_digest": False, "warmup_quiet": True, "plan_card": False,
                 "max_alerts_per_poll": 20, "send_gap_seconds": 0})
    wtmp = tempfile.mkdtemp()
    wcfg["state_dir"] = wtmp
    with open(os.path.join(ROOT, "fixtures", "snapshots_demo.json"), encoding="utf-8") as fh:
        wdata = json.load(fh)
    for row in wdata["snapshots"]:
        row["price"] = f"{float(row['pre_close']) * 1.07:.4f}"
        row["turnover"] = "5000000"
    wpath = os.path.join(wtmp, "start.json")
    with open(wpath, "w", encoding="utf-8") as fh:
        json.dump(wdata, fh)
    wnow = datetime(2026, 12, 9, 11, 45, tzinfo=NY)
    wsent = run_pass(wcfg, FixtureProvider(wpath), None, Universe(wcfg), dry_run=True, now=wnow)
    ok(wsent > 0, f"a name already past 5% at block start alerts, it is not filed as baseline ({wsent})")
    wstate = _read_state(wtmp)
    ok(any(k.startswith("move:") for k in wstate["alerted"]),
       "the block-start alert is remembered so it does not repeat every poll")

    # --- the previous close must be yesterday's session, nothing older -----
    from scanner.providers.alpaca import AlpacaProvider, _prev_session
    from datetime import date as _date
    ok(_prev_session(_date(2026, 12, 10)) == _date(2026, 12, 9),
       "the session before Thursday Dec 10 is Wednesday Dec 9")
    ok(_prev_session(_date(2026, 12, 14)) == _date(2026, 12, 11),
       "the session before Monday Dec 14 is Friday Dec 11, not Sunday")
    prov = AlpacaProvider("k", "s")
    premkt = datetime(2026, 12, 10, 8, 45, tzinfo=NY)
    row = {"symbol": "XHG", "bid": 7.35, "ask": 7.45, "last_trade_price": 7.40,
           "last_trade_ts": "2026-12-10T13:45:00Z"}
    snap = {"prevDailyBar": {"t": "2026-12-08T21:00:00Z", "c": 3.21},
            "dailyBar": {"t": "2026-12-09T21:00:00Z", "c": 7.92},
            "latestTrade": {"p": 7.40, "t": "2026-12-10T13:45:00Z"}}
    prov._apply_consolidated(row, snap, premkt)
    ok(row["prev_close"] == 7.92,
       "before the bell the previous close is yesterday's session, not the one before it")
    row2 = {"symbol": "XHG", "bid": 9.1, "ask": 9.2, "last_trade_price": 9.15,
            "last_trade_ts": "2026-12-10T16:00:00Z"}
    snap2 = {"prevDailyBar": {"t": "2026-12-09T21:00:00Z", "c": 7.92},
             "dailyBar": {"t": "2026-12-10T15:00:00Z", "c": 9.0},
             "latestTrade": {"p": 9.15, "t": "2026-12-10T16:00:00Z"}}
    prov._apply_consolidated(row2, snap2, datetime(2026, 12, 10, 11, 0, tzinfo=NY))
    ok(row2["prev_close"] == 7.92, "during the session the previous close is still yesterday's")
    row3 = {"symbol": "XHG", "bid": 7.35, "ask": 7.45, "last_trade_price": 7.40,
            "last_trade_ts": "2026-12-10T13:45:00Z"}
    prov._apply_consolidated(row3, {"prevDailyBar": {"t": "2026-12-08T21:00:00Z", "c": 3.21}}, premkt)
    ok(row3["prev_close"] is None and row3["prev_close_src"] == "stale",
       "a close from two sessions back is refused, not used as a denominator")

    # --- the 45-minute repeat rule (off until he turns it on) --------------
    cool_cfg = dict(CFG)
    cool_cfg.update({"alert_cooldown_minutes": 45, "alert_step_pct": 3.0})
    seen = {"value": 10.0, "ts": datetime(2026, 12, 11, 10, 0, tzinfo=NY).isoformat()}
    ok(movers.cooldown_gate(seen, 15.0, datetime(2026, 12, 11, 10, 20, tzinfo=NY), cool_cfg) is False,
       "45-minute rule: a bigger move 20 minutes later stays quiet")
    ok(movers.cooldown_gate(seen, 12.0, datetime(2026, 12, 11, 11, 0, tzinfo=NY), cool_cfg) is False,
       "45-minute rule: an hour later still needs 3 points past the last alert")
    ok(movers.cooldown_gate(seen, 13.5, datetime(2026, 12, 11, 11, 0, tzinfo=NY), cool_cfg) is True,
       "45-minute rule: an hour later with 3 points more alerts")
    ok(movers.cooldown_gate(seen, 50.0, datetime(2026, 12, 11, 10, 1, tzinfo=NY), dict(CFG)) is True,
       "the rule is off by default, so the 10% ladder decides")
    ok(movers.cooldown_gate(None, 50.0, datetime(2026, 12, 11, 10, 1, tzinfo=NY), cool_cfg) is True,
       "a name with no previous alert is never held back")

    # --- the state handoff between blocks ---------------------------------
    today = "2026-12-11"
    local = {"date": today,
             "alerted": {"move:CAL": {"value": 5.07, "ts": "2026-12-11T13:21:21-05:00"}},
             "sends": {"date": today, "count": 100}}
    remote = {"date": today,
              "alerted": {"move:CAL": {"value": 5.07, "ts": "2026-12-11T13:21:21-05:00"},
                          "move:TWFG": {"value": 6.11, "ts": "2026-12-11T13:23:05-05:00"}},
              "sends": {"date": today, "count": 103},
              "watch": {"SKYD": 6.0}}
    merged = mr.merge_state(local, remote, today)
    ok(sorted(merged["alerted"]) == ["move:CAL", "move:TWFG"],
       "handoff: the new block keeps the alerts the old block had already sent")
    ok(merged["sends"]["count"] == 103, "handoff: the sent counter takes the higher number")
    ok(merged.get("watch") == {"SKYD": 6.0}, "handoff: the watch list comes from the fresher copy")
    stale = {"date": "2026-12-10",
             "alerted": {"move:OLD": {"value": 9.0, "ts": "2026-12-10T10:00:00-05:00"}}}
    ok(mr.merge_state(local, stale, today) == local, "handoff: yesterday's state is ignored")
    ok(mr.merge_state(local, None, today) == local, "handoff: no GitHub copy leaves the checkout copy alone")

    # the dedupe book: newest entry wins, whichever copy it came from
    local_d = {"date": today,
               "recent": {"move:KOS": {"level": "5|0", "ts": "2026-12-31T04:58:12-05:00"},
                          "move:AAA": {"level": "5|0", "ts": "2026-12-31T09:00:00-05:00"}}}
    remote_d = {"date": today,
                "recent": {"move:KOS": {"level": "5|0", "ts": "2026-12-31T08:35:47-05:00"},
                           "move:BBB": {"level": "10|1", "ts": "2026-12-31T08:40:00-05:00"}}}
    merged_d = mr.merge_state(local_d, remote_d, today)
    ok(merged_d["recent"]["move:KOS"]["ts"] == "2026-12-31T08:35:47-05:00",
       "handoff: the dedupe book takes the newer copy, so the card just sent is not repeated")
    ok(merged_d["recent"]["move:AAA"]["ts"] == "2026-12-31T09:00:00-05:00",
       "handoff: a newer checkout entry survives an older GitHub copy")
    ok("move:BBB" in merged_d["recent"], "handoff: a card only GitHub knows about is kept")

    # --- the recommendation command ---------------------------------------
    card = recommend.handle("NXL 2.05", lambda s: s == "NXL")
    ok("🟢 Buy — NXL" in card and "منطقة الدخول: 2.05" in card,
       "recommend: the card names the symbol and the entry")
    ok([l for l in card.splitlines() if l.startswith("1️⃣")][0].endswith("2.19"),
       "recommend: +7% off 2.05 is 2.19")
    ok([l for l in card.splitlines() if l.startswith("2️⃣")][0].endswith("2.36"),
       "recommend: +15% rounds half up to 2.36, not 2.35")
    ok([l for l in card.splitlines() if l.startswith("4️⃣")][0].endswith("2.77"),
       "recommend: +35% off 2.05 is 2.77")
    ok("1.95 / 1.91" in card, "recommend: the stops are -5% and -7% off the entry")
    ok("ليست توصية" in card, "recommend: the card carries the disclaimer")
    ok("أقصى خسارة" not in card, "recommend: no line reads like a guarantee against a 7% loss")
    ok("مستويات الوقف المخططة" in card and "التنفيذ قد يختلف عن السعر المحدد" in card,
       "recommend: the stops are planned levels and the fill may differ")
    rng = recommend.handle("NXL 2.05 2.00", lambda s: True)
    ok("منطقة الدخول: 2.00 – 2.05" in rng and "2️⃣ +15% → 2.36" in rng,
       "recommend: a range shows low to high and prices off the top of it")
    small = recommend.handle("OLOX 0.4523", lambda s: True)
    ok("منطقة الدخول: 0.452" in small and "+7% → 0.484" in small,
       "recommend: a sub-dollar entry keeps three decimals")
    ok(recommend.handle("NXL", lambda s: True) == recommend.BAD_FORMAT,
       "recommend: a bare symbol gets the format message")
    ok(recommend.handle("NXL abc", lambda s: True) == recommend.BAD_FORMAT,
       "recommend: a price that is not a number gets the format message")
    ok(recommend.handle("ZZZZ 2.05", lambda s: s == "NXL") == recommend.BAD_FORMAT,
       "recommend: an unknown symbol gets the format message")

    # --- the split guard --------------------------------------------------
    zc = {"symbol": "ZCMD", "price": 2.53, "prev_close": 0.0306}
    r, f = mr.split_guard_rows([zc], {"ZCMD": [{"c": 2.54}, {"c": 2.5}]})
    ok(r == 1 and f == 0 and abs(zc["prev_close"] - 2.54) < 1e-9,
       "split guard: a pre-split previous close is restated in today's basis")
    ok(abs((2.53 / zc["prev_close"] - 1) * 100) < 1,
       "split guard: the restated close turns the fake +8168% into nothing")
    future = {"symbol": "COHX", "price": 13.88, "prev_close": 13.025}
    r, f = mr.split_guard_rows([future], {"COHX": [{"c": 52.1}, {"c": 50.48}]})
    ok(f == 1 and future["prev_close"] is None,
       "split guard: when the split has not happened yet the row is refused, not repriced")
    real = {"symbol": "YSXT", "price": 3.34, "prev_close": 0.5299}
    r, f = mr.split_guard_rows([real], {"YSXT": [{"c": 0.5}, {"c": 3.34}]})
    ok(r == 1 and real["prev_close"] == 0.5 and (3.34 / 0.5 - 1) > 5,
       "split guard: a genuine six-fold day keeps its alert")

    # a 1:5 reverse split is below the old 6x test: DCX on Dec 18 read 0.10 ->
    # 0.5821 (+480%) while its adjusted series runs 0.602 -> 0.6013
    dcx = {"symbol": "DCX", "price": 0.5821, "prev_close": 0.10}
    dcx_bars = {"DCX": [
        {"t": "2026-12-15T05:00:00Z", "c": 0.9445},
        {"t": "2026-12-16T05:00:00Z", "c": 0.7155},
        {"t": "2026-12-17T05:00:00Z", "c": 0.602},
        {"t": "2026-12-18T05:00:00Z", "c": 0.6013},
    ]}
    r, f = mr.split_guard_rows([dcx], dcx_bars, today=date(2026, 12, 18))
    ok(r == 1 and f == 0 and abs(dcx["prev_close"] - 0.602) < 1e-9,
       f"reverse split below the old threshold is restated, not alerted (prev {dcx['prev_close']})")
    ok(abs((dcx["price"] / dcx["prev_close"] - 1) * 100) < 5,
       "and the card reads a move near zero, not +480%")

    # a real big move with no split keeps its own previous close
    nbtx = {"symbol": "NBTX", "price": 19.91, "prev_close": 32.36}
    nbtx_bars = {"NBTX": [
        {"t": "2026-12-17T05:00:00Z", "c": 32.36},
        {"t": "2026-12-18T05:00:00Z", "c": 19.7},
    ]}
    r, f = mr.split_guard_rows([nbtx], nbtx_bars, today=date(2026, 12, 18))
    ok(r == 1 and f == 0 and abs(nbtx["prev_close"] - 32.36) < 1e-9,
       "a genuine 39% drop keeps its real previous close, it is not refused")
    ok(abs((nbtx["price"] / nbtx["prev_close"] - 1) * 100 + 38.5) < 1,
       "and its percentage stays the real one")

    # no data at all: the old rule still refuses the impossible ratios only
    class _NoBars:
        def _get(self, *a, **k):
            raise RuntimeError("no data")

    five_x = {"symbol": "AAAA", "price": 5.0, "prev_close": 1.0}
    eight_x = {"symbol": "BBBB", "price": 8.0, "prev_close": 1.0}
    n = mr.guard_split_rows(_NoBars(), [five_x, eight_x])
    ok(n == 1 and eight_x["prev_close"] is None and five_x["prev_close"] == 1.0,
       "without daily bars only the impossible ratio is refused, the 5x keeps its card")

    class NoCall:
        def _get(self, *a, **k):
            raise AssertionError("the guard must not call the API when nothing is suspicious")

    ok(mr.guard_split_rows(NoCall(), [{"symbol": "AAPL", "price": 200.0, "prev_close": 198.0}]) == 0,
       "split guard: an ordinary row costs nothing")

    print(f"\n{checks} checks passed")
