"""Render a plan card from live data, without waiting for an alert.

    python3 tools/plan_now.py --best            # strongest qualifying mover
    python3 tools/plan_now.py --symbol AVAV
    python3 tools/plan_now.py --best --send     # also send it to the chat
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scanner.config import load_movers
from scanner.movers import pct_change
from scanner.plan import format_plan, plan_from_bars
from scanner.providers import AlpacaProvider
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="plan card from live data")
    ap.add_argument("--config", default="config.movers.json")
    ap.add_argument("--symbol")
    ap.add_argument("--best", action="store_true")
    ap.add_argument("--send", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_movers(args.config)
    prov = AlpacaProvider(
        cfg["alpaca_key_id"], cfg["alpaca_secret"],
        prev_close_feed=cfg.get("prev_close_feed", "delayed_sip"),
        spread_max_pct=float(cfg.get("spread_max_pct", 3.0)),
        max_last_trade_age_minutes=float(cfg.get("max_last_trade_age_minutes", 10.0)),
        stale_prev_close_max_days=int(cfg.get("stale_prev_close_max_days", 4)),
    )
    now = datetime.now(NY)

    if args.symbol:
        symbols = [args.symbol.upper()]
    else:
        uni = prov.movers_universe(int(cfg.get("universe_size", 300)))
        rows = prov.snapshot_rows(uni, batch=int(cfg.get("snapshot_batch", 100)), feed=cfg.get("feed_regular"))
        rows = [r for r in rows if r.get("prev_close") and r.get("price")
                and (pct_change(r) or 0) >= cfg["move_pct"]
                and (r.get("dollar_volume") or 0) >= cfg["min_dollar_volume"]]
        rows.sort(key=lambda r: -(pct_change(r) or 0))
        symbols = [r["symbol"] for r in rows[:40]]

    snaps = {r["symbol"]: r for r in prov.snapshot_rows(symbols, batch=int(cfg.get("snapshot_batch", 100)),
                                                        feed=cfg.get("feed_regular"))}
    bars = prov.fetch_bars(symbols, count=cfg["bars_count"] * 2, days=3, feed=cfg.get("feed_regular"))

    plans = []
    for sym in symbols:
        snap = snaps.get(sym)
        if not snap:
            continue
        plan = plan_from_bars(sym, bars.get(sym) or [], snap["price"], cfg, now,
                              liquidity=snap.get("dollar_volume"),
                              day_pct=pct_change(snap), delayed=bool(snap.get("delayed")),
                              delay_minutes=snap.get("delay_minutes"))
        if plan:
            plans.append(plan)

    if not plans:
        print("no name currently has a base it broke and is still holding", file=sys.stderr)
        return 1

    plans.sort(key=lambda p: -(p.day_pct or 0))
    best = plans[0]
    card = format_plan(best, cfg)
    print(card)
    if args.send:
        from scanner.telegram import Telegram
        Telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"]).send_message(card)
        print("\n[card sent]", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
