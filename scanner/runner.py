"""The scanner process.

    python3 -m scanner.runner --config config.json          # live loop, US hours
    python3 -m scanner.runner --config config.json --once    # single pass
    python3 -m scanner.runner --replay fixtures/demo.json    # offline dry run
    python3 -m scanner.runner --replay fixtures/demo.json --save-cards cards

Loop shape: sleep outside the session, wake on every 5-minute boundary a few
seconds after it closes, pull bars for the universe in one batch, evaluate,
deliver, then track the signals that are still open.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import card, market_calendar as cal, strategy
from .config import load
from .providers import AlpacaProvider, FixtureProvider, WebullProvider
from .providers.base import ProviderError, split_sessions
from .text import build_caption, build_update
from .telegram import Telegram, TelegramError

NY = ZoneInfo("America/New_York")
log = logging.getLogger("scanner")


def build_provider(cfg: dict, replay: str | None = None):
    if replay:
        return FixtureProvider(replay)
    name = cfg["provider"]
    if name == "fixture":
        return FixtureProvider(cfg["fixture_path"])
    if name == "webull":
        return WebullProvider(
            cfg["webull_app_key"],
            cfg["webull_app_secret"],
            cfg.get("webull_region") or "us",
            cfg.get("webull_endpoint") or None,
        )
    if name == "alpaca":
        return AlpacaProvider(
            cfg["alpaca_key_id"], cfg["alpaca_secret"],
            prev_close_feed=cfg.get("prev_close_feed", "delayed_sip"),
            spread_max_pct=float(cfg.get("spread_max_pct", 3.0)),
            max_last_trade_age_minutes=float(cfg.get("max_last_trade_age_minutes", 10.0)),
            stale_prev_close_max_days=int(cfg.get("stale_prev_close_max_days", 4)),
        )
    raise ProviderError(f"unknown provider {name}")


# ---------------------------------------------------------------- state ----
def _state_path(cfg: dict) -> str:
    os.makedirs(cfg["state_dir"], exist_ok=True)
    return os.path.join(cfg["state_dir"], "state.json")


def load_state(cfg: dict) -> dict:
    path = _state_path(cfg)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {"open": [], "last_fire": {}}


def save_state(cfg: dict, state: dict) -> None:
    path = _state_path(cfg)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def log_signal(cfg: dict, record: dict) -> None:
    os.makedirs(cfg["state_dir"], exist_ok=True)
    with open(os.path.join(cfg["state_dir"], "signals.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


# ------------------------------------------------------------- delivery ----
def deliver(cfg: dict, signal, bars: list[dict], tg: Telegram | None, dry_run: bool) -> dict:
    os.makedirs(cfg["card_dir"], exist_ok=True)
    stamp = signal.bar_time.astimezone(NY).strftime("%Y%m%d-%H%M")
    png = os.path.join(cfg["card_dir"], f"{signal.symbol}-{stamp}.png")
    card.render_card(signal, bars, png, source_label=cfg["feed_label"])
    caption = build_caption(signal, source_label=cfg["feed_label"], feed_note=cfg.get("feed_note") or None)
    if dry_run or tg is None:
        log.info("[dry-run] %s signal %s\n%s\ncard: %s", signal.symbol, signal.grade, caption, png)
        return {"sent": False, "card": png, "caption": caption}
    try:
        if cfg.get("send_cards"):
            tg.send_photo(png, caption)
        else:
            tg.send_message(caption)
        return {"sent": True, "card": png, "caption": caption}
    except TelegramError as exc:
        log.error("telegram failed (%s); falling back to text", exc)
        tg.send_message(caption)
        return {"sent": True, "card": png, "caption": caption}


def handle_signal(cfg, state, signal, bars, tg, dry_run) -> bool:
    key = signal.symbol
    now = signal.bar_time
    last = state["last_fire"].get(key)
    if last:
        prev = datetime.fromisoformat(last)
        if prev.astimezone(NY).date() == now.astimezone(NY).date():
            log.debug("%s already fired today", key)
            return False
        if (now - prev).total_seconds() < cfg["cooldown_minutes"] * 60:
            log.debug("%s inside cooldown", key)
            return False
    result = deliver(cfg, signal, bars, tg, dry_run)
    state["last_fire"][key] = now.isoformat()
    state["open"].append(
        {
            "symbol": signal.symbol,
            "bar_time": now.isoformat(),
            "stop": signal.stop,
            "targets": signal.targets,
            "hit": 0,
            "stopped": False,
            "card": result["card"],
        }
    )
    log_signal(
        cfg,
        {
            "type": "signal",
            "ts": datetime.now(NY).isoformat(),
            "symbol": signal.symbol,
            "bar_time": now.isoformat(),
            "grade": signal.grade,
            "zone": [signal.zone_lo, signal.zone_hi],
            "stop": signal.stop,
            "targets": signal.targets,
            "risk_pct": signal.risk_pct,
            "rr": signal.rr,
            "rvol": signal.rvol,
            "vol_ratio": signal.vol_ratio,
            "sent": result["sent"],
            "reasons": signal.reasons,
        },
    )
    return True


def track_open(cfg, state, bars_map, tg, dry_run) -> None:
    still_open = []
    for pos in state["open"]:
        symbol = pos["symbol"]
        bars = bars_map.get(symbol) or []
        if not bars:
            still_open.append(pos)
            continue
        since = datetime.fromisoformat(pos["bar_time"])
        later = [b for b in bars if b["t"] > since]
        if not later:
            still_open.append(pos)
            continue
        if pos["stopped"]:
            continue
        # targets first, in order, using highs after the signal bar
        while pos["hit"] < len(pos["targets"]):
            tgt = pos["targets"][pos["hit"]]
            if any(b["h"] >= tgt for b in later):
                pos["hit"] += 1
                msg = build_update(symbol, str(pos["hit"]), tgt)
                log.info("%s hit target %s", symbol, pos["hit"])
                if not dry_run and tg:
                    try:
                        tg.send_message(msg)
                    except TelegramError as exc:
                        log.error("update failed: %s", exc)
                log_signal(cfg, {"type": "target", "ts": datetime.now(NY).isoformat(), "symbol": symbol, "target": tgt, "n": pos["hit"]})
            else:
                break
        if any(b["c"] < pos["stop"] for b in later):
            pos["stopped"] = True
            msg = build_update(symbol, "stop", pos["stop"])
            log.info("%s stopped", symbol)
            if not dry_run and tg:
                try:
                    tg.send_message(msg)
                except TelegramError as exc:
                    log.error("update failed: %s", exc)
            log_signal(cfg, {"type": "stop", "ts": datetime.now(NY).isoformat(), "symbol": symbol, "stop": pos["stop"]})
            continue
        if pos["hit"] < len(pos["targets"]):
            still_open.append(pos)
    state["open"] = still_open


# ----------------------------------------------------------------- pass ----
def run_pass(cfg, provider, tg, dry_run=False, now=None) -> int:
    now = now or datetime.now(NY)
    state = load_state(cfg)
    extra = [s.upper() for s in cfg.get("symbols") or []]
    universe = provider.universe(cfg["universe_size"])
    symbols = list(dict.fromkeys(extra + universe))
    log.info("pass %s | %d symbols", now.strftime("%Y-%m-%d %H:%M"), len(symbols))
    bars_map = provider.fetch_bars(symbols, count=cfg["history_bars"]) if provider.name == "webull" else provider.fetch_bars(symbols)

    fired = 0
    rejects: dict[str, int] = {}
    for symbol, bars in bars_map.items():
        if len(bars) < cfg["min_session_bars"]:
            continue
        sessions = split_sessions(bars, now)
        if not sessions:
            continue
        today = sessions[-1]
        baseline = sessions[:-1][-5:]
        signal, reason = strategy.evaluate(symbol, today, baseline, cfg)
        if signal is None:
            rejects[reason.split(" ")[0]] = rejects.get(reason.split(" ")[0], 0) + 1
            log.debug("%s: %s", symbol, reason)
            continue
        if handle_signal(cfg, state, signal, today, tg, dry_run):
            fired += 1
    if rejects:
        log.info("reject summary: %s", dict(sorted(rejects.items(), key=lambda kv: -kv[1])[:6]))
    track_open(cfg, state, bars_map, tg, dry_run)
    save_state(cfg, state)
    return fired


def seconds_to_next_boundary(now: datetime, delay: int) -> float:
    base = now.replace(second=0, microsecond=0)
    base = base.replace(minute=base.minute - base.minute % 5) + timedelta(minutes=5, seconds=delay)
    return max(0.0, (base - now).total_seconds())


def loop(cfg, provider, tg) -> None:
    log.info("scanner starting | provider=%s | chat=%s", provider.name, cfg.get("telegram_chat_id") or "-")
    while True:
        now = datetime.now(NY)
        if not cal.market_is_open(now):
            nxt = cal.next_open(now)
            sleep = min(1800, max(30, (nxt - now).total_seconds()))
            log.info("market closed; next open %s NY (sleeping %ds)", nxt.strftime("%Y-%m-%d %H:%M"), sleep)
            time.sleep(sleep)
            continue
        wait = seconds_to_next_boundary(now, cfg["poll_delay_seconds"])
        if wait > 0:
            time.sleep(wait)
        try:
            run_pass(cfg, provider, tg)
        except ProviderError as exc:
            log.error("provider error: %s", exc)
            time.sleep(60)
        except Exception as exc:  # keep the process alive through one bad pass
            log.exception("pass failed: %s", exc)
            time.sleep(30)


# --------------------------------------------------------------- replay ----
def replay(cfg, provider, tg, save_cards: bool, dry_run: bool = True) -> None:
    """Walk the fixture session by session, bar by bar, and report every signal."""
    total = 0
    for s_idx, session in enumerate(provider.sessions):
        fired = False
        baseline = provider.sessions[max(0, s_idx - 5):s_idx]
        for i in range(cfg["min_session_bars"], len(session) + 1):
            window = session[:i]
            signal, reason = strategy.evaluate(provider.symbol, window, baseline, cfg)
            if signal and not fired:
                total += 1
                fired = True
                print(f"\n=== {provider.symbol} signal at {signal.bar_time.astimezone(NY):%Y-%m-%d %H:%M} NY ===")
                print(f"zone {signal.zone_lo}-{signal.zone_hi} stop {signal.stop} targets {signal.targets}")
                print(f"grade {signal.grade} rvol {signal.rvol} vol {signal.vol_ratio}x risk {signal.risk_pct}% rr {signal.rr}")
                print(build_caption(signal, source_label=cfg["feed_label"]))
                if save_cards:
                    os.makedirs(cfg["card_dir"], exist_ok=True)
                    stamp = signal.bar_time.astimezone(NY).strftime("%Y%m%d-%H%M")
                    path = os.path.join(cfg["card_dir"], f"{signal.symbol}-{stamp}.png")
                    card.render_card(signal, window, path, source_label=cfg["feed_label"])
                    print("card:", path)
            elif signal is None:
                continue
    print(f"\nreplay done: {total} signal(s)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="5-minute US stock setup scanner")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--once", action="store_true", help="run a single pass and exit")
    ap.add_argument("--replay", help="replay a fixture JSON instead of live data")
    ap.add_argument("--save-cards", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="render and log, do not send")
    ap.add_argument("--symbols", help="comma separated extra symbols")
    ap.add_argument("--now", help="freeze 'now' for a pass (ISO time, for testing)")
    ap.add_argument("--log-level", default=None)
    args = ap.parse_args(argv)

    cfg = load(args.config)
    if args.symbols:
        cfg["symbols"] = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    logging.basicConfig(
        level=getattr(logging, (args.log_level or cfg["log_level"]).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    provider = build_provider(cfg, args.replay)

    if args.replay:
        replay(cfg, provider, None, args.save_cards, dry_run=True)
        return 0

    tg = None
    if not args.dry_run:
        tg = Telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"])

    if args.once:
        now = datetime.fromisoformat(args.now) if args.now else None
        fired = run_pass(cfg, provider, tg, dry_run=args.dry_run, now=now)
        print(f"pass done, {fired} signal(s)")
        return 0

    loop(cfg, provider, tg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
