"""5% mover alert bot.

    python3 -m scanner.movers_runner --config config.movers.json
    python3 -m scanner.movers_runner --config config.movers.json --once --dry-run

Polls batched snapshots during US hours (one request per 100 symbols), sends one
line per symbol that crosses the threshold, and stays quiet after that until the
next session.
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import market_calendar as cal
from . import recommend
from . import volbuild
from .config import load_movers
from .movers import (
    find_movers,
    find_pops,
    format_digest,
    format_pop_alert,
    move_step,
    pct_change,
    find_volume_spikes,
    format_alert,
    new_state,
    record_alert,
    should_alert,
    cooldown_gate,
    duplicate_within,
)
from .plan import format_plan, plan_from_bars
from .providers import AlpacaProvider, FixtureProvider
from .providers.base import ProviderError
from .telegram import Telegram, TelegramError

NY = ZoneInfo("America/New_York")
log = logging.getLogger("movers")


def build_provider(cfg: dict):
    name = cfg["provider"]
    if name == "webull":
        from .providers.webull import WebullProvider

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
    if name == "fixture":
        return FixtureProvider(cfg["fixture_path"])
    raise ProviderError(f"unknown provider {name}")


# ------------------------------------------------------------------ state ---
def state_path(cfg: dict) -> str:
    os.makedirs(cfg["state_dir"], exist_ok=True)
    return os.path.join(cfg["state_dir"], "movers.json")


def load_state(cfg: dict, today: str) -> dict:
    path = state_path(cfg)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        if state.get("date") == today:
            return state
    return new_state(today)


def save_state(cfg: dict, state: dict) -> None:
    path = state_path(cfg)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def note_send(state: dict, now: datetime, kind: str) -> None:
    """Count one delivered message: a per-day total plus the exact time.

    Lives in the state file, so the count survives a crash, carries into the
    next block, and can be read from GitHub between blocks instead of only from
    the log at the end of a run.
    """
    t = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    day = t.astimezone(NY).date().isoformat()
    counter = state.get("sends") or {}
    if counter.get("date") != day:
        counter = {"date": day, "count": 0}
    counter["count"] = int(counter.get("count") or 0) + 1
    counter["last_at"] = t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    counter["last_at_et"] = t.astimezone(NY).strftime("%Y-%m-%dT%H:%M:%S%z")
    counter["last_kind"] = kind
    state["sends"] = counter


def push_state_to_github(cfg: dict, state: dict, now: datetime, force: bool = False) -> None:
    """Put the state file on GitHub every few minutes while a block runs.

    The end-of-run commit still happens; this only makes the sent counter
    readable mid-block. A failure here must never stop the alerts.
    """
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return
    t = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    every = float(cfg.get("state_push_seconds", 300))
    last = state.get("state_push_at")
    if last and not force:
        try:
            if (t - datetime.fromisoformat(last)).total_seconds() < every:
                return
        except ValueError:
            pass
    api = f"https://api.github.com/repos/{repo}/contents/state/movers.json"
    head = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "radar-alerts-bot",
    }
    sends = state.get("sends") or {}
    try:
        sha = json.load(urllib.request.urlopen(urllib.request.Request(api, headers=head), timeout=20)).get("sha")
        body = {
            "message": "sent counter %s today, last %s" % (sends.get("count", 0), sends.get("last_at") or "-"),
            "content": base64.b64encode(json.dumps(state, ensure_ascii=False, indent=2).encode()).decode(),
            "branch": os.environ.get("GITHUB_REF_NAME") or "main",
        }
        if sha:
            body["sha"] = sha
        req = urllib.request.Request(api, data=json.dumps(body).encode(), method="PUT", headers=head)
        urllib.request.urlopen(req, timeout=30)
        state["state_push_at"] = t.isoformat()
        log.info("state pushed to GitHub: %s sent today", sends.get("count", 0))
    except Exception as exc:  # a failed push is not a reason to stop alerting
        log.warning("state push failed (%s)", exc)


def fetch_state_from_github() -> dict | None:
    """The state file as it stands on main, or None when it cannot be read."""
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    api = f"https://api.github.com/repos/{repo}/contents/state/movers.json"
    head = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.raw",
        "User-Agent": "radar-alerts-bot",
    }
    try:
        raw = urllib.request.urlopen(urllib.request.Request(api, headers=head), timeout=20).read()
        return json.loads(raw) or None
    except Exception as exc:
        log.warning("could not read the state from GitHub (%s)", exc)
        return None


def merge_state(local: dict, remote: dict | None, today: str) -> dict:
    """Take the newer of the two copies, entry by entry.

    A block that starts seconds after the previous one stopped inherits a state
    that is up to one push old: on Dec 11 that sent CAL and TWFG twice and left
    three messages out of the sent counter.
    """
    if not remote or remote.get("date") != today:
        return local
    out = dict(local)
    alerted = dict(local.get("alerted") or {})
    for key, entry in (remote.get("alerted") or {}).items():
        current = alerted.get(key)
        if not current or str(entry.get("ts") or "") >= str(current.get("ts") or ""):
            alerted[key] = entry
    out["alerted"] = alerted
    local_sends = local.get("sends") or {}
    remote_sends = remote.get("sends") or {}
    if int(remote_sends.get("count") or 0) > int(local_sends.get("count") or 0):
        out["sends"] = remote_sends
    for key in ("warmed", "last_bar", "bars_seeded_date", "wide_scan_at", "vol", "pop"):
        if key in remote and key not in local:
            out[key] = remote[key]
    # the dedupe book has to survive the handoff too, or a block that starts
    # right after another one can repeat the card the previous block just sent
    # entry by entry, newest timestamp wins: the checkout copy is only as fresh
    # as the last commit, and on Dec 31 a block that started 28 seconds after
    # the previous one stopped inherited an older KOS entry from its checkout
    # and sent the same 5% card again 8 minutes later
    recent = dict(local.get("recent") or {})
    for key, entry in (remote.get("recent") or {}).items():
        current = recent.get(key)
        if not current or str(entry.get("ts") or "") >= str(current.get("ts") or ""):
            recent[key] = entry
    if recent:
        out["recent"] = recent
    if remote.get("watch"):
        out["watch"] = remote["watch"]
    return out


def freshen_state_at_startup(cfg: dict) -> None:
    """Wait one poll, then start from the freshest state main has.

    Only in a hosted run: locally there is no other block to race with.
    """
    if not os.environ.get("GITHUB_TOKEN") or not os.environ.get("GITHUB_REPOSITORY"):
        return
    time.sleep(min(60.0, float(cfg.get("poll_seconds", 60))))
    today = datetime.now(NY).date().isoformat()
    local = load_state(cfg, today)
    merged = merge_state(local, fetch_state_from_github(), today)
    save_state(cfg, merged)
    log.info("state at startup: %d alerted, %s sent today",
             len(merged.get("alerted") or {}), (merged.get("sends") or {}).get("count", 0))


def poll_commands(cfg: dict, provider, tg) -> int:
    """Answer any "SYMBOL PRICE" message waiting in the chat.

    A separate path from the alerts: it reads updates, replies with the card and
    remembers only the update offset. It never touches the watch list, and every
    failure is logged and dropped so it cannot cost an alert.
    """
    if tg is None or not cfg.get("recommend_enabled", True):
        return 0
    today = datetime.now(NY).date().isoformat()
    state = load_state(cfg, today)
    offset = state.get("tg_offset")
    updates = tg.get_updates(offset)
    if not updates:
        return 0
    known = None
    sent = 0
    for update in updates:
        state["tg_offset"] = int(update.get("update_id") or 0) + 1
        message = update.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != str(tg.chat_id):
            continue
        text = (message.get("text") or "").strip()
        if not text:
            continue
        if known is None:
            try:
                known = {s.upper() for s in provider.all_symbols()}
            except Exception as exc:
                log.warning("recommend: symbol list unavailable (%s)", exc)
                known = set()
        reply = recommend.handle(text, (lambda s: not known or s in known))
        tg.send_message(reply, fanout=False)   # an answer to his own question, not an alert
        sent += 1
        log.info("recommend: answered %r", text[:40])
    save_state(cfg, state)
    return sent


def log_alert(cfg: dict, mover, line: str, sent: bool) -> None:
    os.makedirs(cfg["state_dir"], exist_ok=True)
    with open(os.path.join(cfg["state_dir"], "movers.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({**mover.to_dict(), "line": line, "sent": sent}, ensure_ascii=False) + "\n")


def log_lost(cfg: dict, now: datetime, kind: str, symbol: str | None, text: str, error: str) -> None:
    """Keep every alert that never reached Telegram, so a lost line is visible."""
    os.makedirs(cfg["state_dir"], exist_ok=True)
    path = os.path.join(cfg["state_dir"], "lost_alerts.jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": now.isoformat(), "kind": kind, "symbol": symbol,
                             "error": error, "line": text}, ensure_ascii=False) + "\n")


def send_with_retry(tg, text: str, cfg: dict, now: datetime, kind: str,
                    symbol: str | None = None, tries: int = 3,
                    delay: float | None = None, budget: dict | None = None) -> bool:
    """Send one message; a dropped connection gets three tries a minute apart.

    Telegram resets a connection now and then, and a single reset used to lose
    the alert for good. After the last attempt the line goes to
    state/lost_alerts.jsonl so the gap is recorded instead of vanishing. If a
    whole run is failing (Telegram down), the first message that loses all three
    tries flips budget["broken"], and the rest of that pass tries once so the
    block does not sit in retries while the market moves.
    """
    if delay is None:
        delay = float(cfg.get("send_retry_seconds", 60))
    budget = budget if budget is not None else {}
    attempts = 1 if budget.get("broken") else max(1, int(tries))
    last = None
    for attempt in range(1, attempts + 1):
        try:
            tg.send_message(text)
            budget["broken"] = False
            return True
        except Exception as exc:
            last = exc
            log.warning("telegram failed (%s, attempt %d/%d): %s",
                        symbol or kind, attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(delay)
    budget["broken"] = True
    log.error("telegram lost: %s after %d attempt(s): %s", symbol or kind, attempts, last)
    log_lost(cfg, now, kind, symbol, text, str(last))
    return False


def log_message(cfg: dict, kind: str, text: str, sent: bool, **extra) -> None:
    """Keep the exact text of a non-alert message (the digest) in the audit log."""
    os.makedirs(cfg["state_dir"], exist_ok=True)
    with open(os.path.join(cfg["state_dir"], "movers.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": kind, "text": text, "sent": sent, **extra},
                            ensure_ascii=False) + "\n")


# ------------------------------------------------------------------- pass ---
class Universe:
    """Cached symbol list, refreshed every universe_refresh_minutes."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.symbols: list[str] = []
        self.built_at: datetime | None = None

    def get(self, provider) -> list[str]:
        now = datetime.now(NY)
        fresh = self.built_at and (now - self.built_at) < timedelta(minutes=self.cfg["universe_refresh_minutes"])
        if fresh and self.symbols:
            return self.symbols
        try:
            base = provider.movers_universe(self.cfg["universe_size"])
            self.symbols = list(dict.fromkeys([s.upper() for s in self.cfg.get("symbols") or []] + base))
            self.built_at = now
            log.info("universe refreshed: %d symbols", len(self.symbols))
        except ProviderError as exc:
            log.warning("universe refresh failed (%s), keeping %d symbols", exc, len(self.symbols))
        return self.symbols


def last_closed_bar(now: datetime) -> datetime:
    """Start time of the most recent completed 5-minute bar (NY clock)."""
    local = now.astimezone(NY)
    return local.replace(minute=local.minute - local.minute % 5, second=0, microsecond=0)


def bar_direction(bars: list[dict], now: datetime) -> float | None:
    """Percent move of the last bar's close against the previous session's close.

    Used only when the symbol has no snapshot row (so no previous close of its
    own): the volume rule still needs to know whether the name is up or down.
    """
    from .providers.base import split_sessions

    sessions = split_sessions(bars, now)
    if len(sessions) < 2 or not sessions[-1]:
        return None
    today_close = sessions[-1][-1]["c"]
    prev_close = sessions[-2][-1]["c"]
    if not prev_close:
        return None
    return (today_close / prev_close - 1.0) * 100.0


def feed_for(cfg: dict, now: datetime) -> str | None:
    """Which feed to poll: real-time inside the regular session, the delayed
    consolidated feed outside it (the free plan serves no other extended data)."""
    window = cal.active_window(now, cfg.get("sessions"))
    if window is None:
        return None
    if window == "regular":
        return cfg.get("feed_regular") or None
    return cfg.get("feed_extended") or cfg.get("feed_regular") or None


def wide_scan_merge(cfg: dict, provider, state: dict, now: datetime) -> list[str]:
    """Keep every US equity that is already moving in the watch set.

    The screener ranks only the 100 busiest names by volume and by trade count,
    so a 5% move on a quieter name never reaches the snapshot poll at all: on
    Dec 10 SKYD traded above +5% for twelve minutes, MOBX and TOPP crossed
    before their turnover passed the liquidity floor, and none of the three was
    ever polled. This walks the whole tradable list instead and keeps whatever
    is at or above the trigger, so the normal rules see those names live.
    """
    watch = state.get("watch") or {}
    if not cfg.get("wide_scan", True):
        return list(watch)
    every = float(cfg.get("wide_scan_minutes", 5))
    stamp = state.get("wide_scan_at")
    if stamp:
        try:
            if (now - datetime.fromisoformat(stamp)).total_seconds() < every * 60:
                return list(watch)
        except ValueError:
            pass
    try:
        symbols = provider.all_symbols()
    except (ProviderError, AttributeError) as exc:
        log.warning("wide scan skipped, symbol list unavailable (%s)", exc)
        return list(watch)
    if not symbols:
        return list(watch)
    prev = getattr(provider, "_prev_close_cache", None)
    if not prev:
        try:
            prev = provider.prev_closes(symbols)
        except (ProviderError, AttributeError) as exc:
            log.warning("wide scan skipped, no previous closes (%s)", exc)
            return list(watch)
        provider._prev_close_cache = prev
    threshold = float(cfg.get("wide_scan_threshold_pct", 4.0))
    try:
        # The bars endpoint serves only the "sip" feed on the free plan, and it
        # serves it 15 minutes behind: asked for IEX it returns nothing, and a
        # 15-minute window falls entirely inside the lag. Measured on Dec 11 at
        # 04:38 ET: iex/15min gave 0 hits, sip/15min gave 0, sip/30min gave 42.
        hits = provider.wide_day_moves(prev, threshold, symbols=symbols,
                                       batch=int(cfg.get("wide_scan_batch", 500)),
                                       feed="sip", lookback_minutes=30)
    except (ProviderError, AttributeError) as exc:
        log.warning("wide scan failed (%s)", exc)
        return list(watch)
    added = 0
    for sym, pct in hits.items():
        if sym not in watch:
            added += 1
        watch[sym] = pct
    cap = int(cfg.get("watch_max", 250))
    if len(watch) > cap:
        for sym, _ in sorted(watch.items(), key=lambda kv: -float(kv[1]))[cap:]:
            watch.pop(sym, None)
    state["watch"] = watch
    state["wide_scan_at"] = now.isoformat()
    log.info("wide scan: %d symbol(s) scanned, %d new, %d watched",
             len(symbols), added, len(watch))
    return list(watch)


# A row whose price sits this far from its previous close is checked against
# the split-adjusted daily series: a reverse split between the two sessions is
# the only thing that produces a move like this without a real move behind it.
SUSPECT_HIGH = 1.5          # price 50% above the previous close
SUSPECT_LOW = 1 / 1.5       # ... or a third below it
SPLIT_HARD = 6.0            # the old threshold: below this no real move reaches it
# Even after the adjustment a move beyond this is not a day move, it is a basis
# we could not resolve, and a card with it would be a wrong number.
MAX_DAY_MOVE_PCT = 1000.0


def _bar_date(value):
    """The session date of a daily bar, in New York terms."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(NY).date()
    except (TypeError, ValueError):
        return None


def split_guard_rows(rows: list[dict], bars: dict, today=None) -> tuple[int, int]:
    """Restate or refuse a row whose price and previous close sit in two bases.

    A split between the two sessions turns an ordinary print into a fake move:
    ZCMD on Dec 14 read 0.0306 -> 2.53 (+8000%), and on Dec 18 a 1:5 reverse
    split would have read +400% and slipped under the old 6x test. The fix is
    to take the previous close from the split-adjusted daily series, from the
    session before today, whatever the size of the ratio.

    The old rule stays as the fallback for a series with no dates: it is only
    usable when its latest close matches today's price, and when it does not the
    row is refused rather than repriced on a guess.
    """
    today = today or datetime.now(NY).date()
    restated = refused = 0
    for row in rows:
        raw = bars.get(row["symbol"].upper()) or []
        closes = [float(b["c"]) for b in raw]
        price = row.get("price")
        prev_adj = None
        if price:
            dated = [(b.get("t"), float(b["c"])) for b in raw if b.get("t")]
            if dated and len(dated) == len(raw):
                before = [c for t, c in dated
                          if (_bar_date(t) is not None and _bar_date(t) < today)]
                if before:
                    prev_adj = before[-1]
            if prev_adj is None and len(closes) >= 2 and abs(closes[-1] / price - 1) < 0.05:
                prev_adj = closes[-2]
        if prev_adj is None or not price:
            row["prev_close"] = None
            row["prev_close_src"] = "suspect-split"
            refused += 1
            continue
        if abs((price / prev_adj - 1) * 100) > MAX_DAY_MOVE_PCT:
            row["prev_close"] = None
            row["prev_close_src"] = "suspect-split"
            refused += 1
            continue
        row["prev_close"] = prev_adj
        row["prev_close_src"] = "split-adjusted"
        restated += 1
    return restated, refused


def guard_split_rows(provider, rows: list[dict], today=None) -> int:
    """Catch the split case before a card is built. Cheap: no suspect, no call."""
    suspects = [r for r in rows
                if r.get("prev_close") and r.get("price")
                and (r["price"] / r["prev_close"] > SUSPECT_HIGH
                     or r["price"] / r["prev_close"] < SUSPECT_LOW)]
    if not suspects:
        return 0
    bars: dict = {}
    try:
        body = provider._get("/v2/stocks/bars", {
            "symbols": ",".join(r["symbol"] for r in suspects),
            "timeframe": "1Day",
            "start": (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": 10000, "feed": "sip", "adjustment": "split",
        })
        bars = body.get("bars") or {}
    except Exception as exc:
        log.warning("split guard could not read daily bars (%s)", exc)
    if not bars:
        # No data to adjust against: keep the old rule, which only refuses the
        # ratios that cannot be a real day move (ZCMD's +8000%). A name that is
        # merely up 60% keeps its own previous close rather than losing its card.
        hard = [r for r in suspects
                if r["price"] / r["prev_close"] > SPLIT_HARD
                or r["price"] / r["prev_close"] < 1 / SPLIT_HARD]
        for row in hard:
            row["prev_close"] = None
            row["prev_close_src"] = "suspect-split"
        log.warning("split guard: no daily bars; %d of %d suspect(s) refused at %.0fx",
                    len(hard), len(suspects), SPLIT_HARD)
        return len(hard)
    restated, refused = split_guard_rows(suspects, bars, today=today)
    log.warning("split guard: %d row(s) past %.1fx, restated %d previous close(s), refused %d",
                len(suspects), SUSPECT_HIGH, restated, refused)
    return restated + refused


def run_pass(cfg, provider, tg, universe: Universe, dry_run=False, now=None,
             digest: bool = False) -> int:
    now = now or datetime.now(NY)
    # one pass = one retry budget: if Telegram is down for the whole pass, stop
    # paying two minutes per message and record the losses instead
    send_budget: dict = {}
    today = now.astimezone(NY).date().isoformat()
    feed = feed_for(cfg, now)
    state = load_state(cfg, today)
    symbols = universe.get(provider)
    watched = wide_scan_merge(cfg, provider, state, now)
    if watched:
        symbols = list(dict.fromkeys(list(symbols) + watched))
    # a manual block list for the day: a name with a corporate action (a reverse
    # split the guard cannot see, a halt, a pending ticker change) is dropped
    # before any rule runs, so nothing can alert on it
    skip = {s.upper() for s in (cfg.get("skip_symbols") or [])}
    if skip:
        dropped = [s for s in symbols if s.upper() in skip]
        if dropped:
            symbols = [s for s in symbols if s.upper() not in skip]
            log.info("skipping %d symbol(s) today: %s", len(dropped), ", ".join(sorted(dropped)))
    if not symbols:
        log.warning("empty universe, nothing to poll")
        return 0

    pending: dict[str, dict] = {}
    rows: list[dict] = []
    pct_by: dict[str, float | None] = {}

    if cfg["enable_move_alerts"] or cfg["enable_volume_alerts"]:
        dropped_before = getattr(provider, "dropped_stale_prev_close", 0)
        delayed_before = getattr(provider, "priced_from_consolidated", 0)
        try:
            rows = provider.snapshot_rows(symbols, batch=cfg["snapshot_batch"], feed=feed)
        except TypeError:  # a provider without a feed switch
            rows = provider.snapshot_rows(symbols, batch=cfg["snapshot_batch"])
        dropped_now = getattr(provider, "dropped_stale_prev_close", 0) - dropped_before
        if dropped_now:
            names = list(getattr(provider, "dropped_symbols", [])[-dropped_now:])
            log.warning("refused %d alert(s): no previous-session close to measure against: %s",
                        dropped_now, ", ".join(names[:12]) + (" ..." if len(names) > 12 else ""))
        guard_split_rows(provider, rows)
        delayed_now = getattr(provider, "priced_from_consolidated", 0) - delayed_before
        if delayed_now:
            log.info("%d marks taken from the delayed consolidated tape (wide or stale IEX quote)",
                     delayed_now)
        # every poll feeds the local 1-minute / 5-minute series (volbuild)
        volbuild.observe(state, rows, now)
        pct_by = {row["symbol"]: pct_change(row) for row in rows}
        # The start of a block always gets a pass of its own: the plan card and
        # the "already past the line" bookkeeping happen there. Whether the list
        # of names is also sent as one digest message is a separate switch.
        digest_due = bool(digest and rows)
        send_digest = bool(cfg.get("baseline_digest", True))
        rearm_below = float(cfg.get("rearm_below_pct", 4.5))
        # A name already past the line when a block starts must alert once, not
        # be filed away as baseline: with the list digest off there is nothing
        # else that would ever tell him about it (MOBX, Dec 10, +16% and silent).
        warmup = (cfg.get("warmup_quiet") and not state.get("warmed")
                  and not digest_due and send_digest)
        # individual alerts are held back on the block-start pass only when the
        # digest is going out, because those names are in it
        if cfg["enable_move_alerts"] and not warmup and not (digest_due and send_digest):
            # One alert on every fresh cross of the entry threshold (re-armed
            # once the name drops below the hysteresis line), then one alert per
            # further 10% rung. No daily limit on either.
            # names that fell back under the hysteresis line are armed again,
            # so their next cross of the entry threshold is a new alert
            for symbol, pct_now in pct_by.items():
                if pct_now is None or pct_now >= rearm_below:
                    continue
                seen = state["alerted"].get(f"move:{symbol}")
                if seen and not seen.get("armed"):
                    seen["armed"] = True
            for mover in find_movers(rows, cfg, now):
                step = move_step(mover.pct, cfg)
                seen = state["alerted"].get(f"move:{mover.symbol}")
                if seen is None:
                    pending.setdefault(mover.symbol, {}).update({
                        "mover": mover,
                        "level": cfg["move_pct"],
                        "state_level": step if step is not None else cfg["move_pct"],
                        "followup": None,
                    })
                    continue
                if step is None:
                    continue
                if not cooldown_gate(seen, mover.pct, now, cfg):
                    continue  # the 45-minute repeat rule, when he has it switched on
                if seen.get("armed"):
                    pending.setdefault(mover.symbol, {}).update({
                        "mover": mover,
                        "level": cfg["move_pct"],
                        "state_level": step,
                        "followup": None,
                        "rearm": True,
                    })
                    continue
                done = float(seen.get("level", cfg["move_pct"]))
                if step > done:
                    pending.setdefault(mover.symbol, {}).update({
                        "mover": mover,
                        "level": step,
                        "state_level": step,
                        "followup": int(seen.get("followups", 0)) + 1,
                    })

    # Preload the 5-minute baseline once per session from whatever history the
    # provider can serve; after that the bars come from the poll stream.
    if state.get("bars_seeded_date") != today and rows:
        try:
            try:
                seed = provider.fetch_bars(symbols, count=cfg["bars_count"], feed=feed)
            except TypeError:
                seed = provider.fetch_bars(symbols, count=cfg["bars_count"])
            added = volbuild.seed(state, seed, now)
            log.info("seeded %d historical 5-minute bars", added)
        except Exception as exc:
            log.warning("bar seed unavailable (%s); volume alerts need %d minutes of polls",
                        exc, cfg["spike_lookback"] * 5)
        state["bars_seeded_date"] = today

    digest_sent = 0
    if digest_due:
        # Start of a block: he wants the whole picture, not silence. Everything
        # already past the threshold goes out as one message, strongest first,
        # and is recorded so those names do not each alert again today.
        baseline = find_movers(rows, cfg, now)
        ok_sent = False
        if send_digest:
            text = format_digest(baseline, now, cfg)
            if dry_run or tg is None:
                print(text)
                ok_sent = True
            else:
                ok_sent = send_with_retry(tg, text, cfg, now, "digest", budget=send_budget)
                if ok_sent:
                    note_send(state, now, "digest")
            for mover in baseline:
                record_alert(state, "move", mover.symbol, mover.pct, now,
                             level=move_step(mover.pct, cfg))
            log_message(cfg, "digest", text, ok_sent, count=len(baseline),
                        delayed=sum(1 for m in baseline if m.delayed))
        else:
            # no list message: these names alert on their own crossings instead
            log.info("digest off: %d names already past %.1f%% left to alert individually",
                     len(baseline), cfg["move_pct"])
        state["warmed"] = True
        digest_sent = 1 if ok_sent else 0
        if cfg.get("plan_card", True) and baseline:
            try:
                # the strongest few, because the biggest runner of the day is
                # often too extended to have a base worth planning around
                # Look past the first few: the biggest movers of the day are
                # exactly the ones too extended to have a base, so the card has
                # to be allowed to come from further down the list.
                ranked = sorted(baseline, key=lambda m: -m.pct)[:int(cfg.get("plan_candidates", 25))]
                syms = [m.symbol for m in ranked]
                try:
                    bars = provider.fetch_bars(syms, count=cfg["bars_count"] * 2, feed=feed)
                except TypeError:
                    bars = provider.fetch_bars(syms, count=cfg["bars_count"] * 2)
                plan = None
                top = None
                for cand in ranked:
                    plan = plan_from_bars(cand.symbol, (bars or {}).get(cand.symbol) or [],
                                          cand.price, cfg, now, liquidity=cand.dollar_volume,
                                          day_pct=cand.pct, delayed=cand.delayed,
                                          delay_minutes=cand.delay_minutes)
                    if plan is not None:
                        top = cand
                        break
                if plan is not None:
                    card = format_plan(plan, cfg)
                    if dry_run or tg is None:
                        print(card)
                        log.info("plan card for %s rendered", top.symbol)
                    else:
                        if send_with_retry(tg, card, cfg, now, "plan", symbol=top.symbol,
                                           budget=send_budget):
                            note_send(state, now, "plan")
                            log.info("plan card for %s sent", top.symbol)
                    log_alert(cfg, plan, card, True)
            except Exception as exc:  # a card is context, never a reason to fail the pass
                log.warning("plan card unavailable (%s)", exc)
        if send_digest:
            log.info("digest: %d symbols already past %.1f%% sent as one message (ok=%s)",
                     len(baseline), cfg["move_pct"], ok_sent)
    elif cfg.get("warmup_quiet") and not state.get("warmed") and rows and send_digest:
        # Everything already past the threshold at startup is old news, not a
        # move we watched happen. Record it so only new crossings alert.
        baseline = find_movers(rows, cfg, now)
        for mover in baseline:
            record_alert(state, "move", mover.symbol, mover.pct, now,
                         level=move_step(mover.pct, cfg))
        state["warmed"] = True
        log.info("warm-up: %d symbols already past %.1f%% recorded as baseline",
                 len(baseline), cfg["move_pct"])

    # The volume rule needs a closed 5-minute bar, so it runs once per bar, not
    # on every poll. Bar batches are the expensive call, so this keeps the
    # request rate down.
    boundary = last_closed_bar(now)
    due = (now - boundary).total_seconds() >= cfg["bar_settle_seconds"]
    already = state.get("last_bar") == boundary.isoformat()
    spikes: list = []
    pops: list = []
    if (cfg["enable_volume_alerts"] or cfg.get("pop_enabled", True)) and due and not already:
        if getattr(provider, "supports_minute_bars", True):
            try:
                bars_map = provider.fetch_bars(symbols, count=cfg["bars_count"], feed=feed)
            except TypeError:
                bars_map = provider.fetch_bars(symbols, count=cfg["bars_count"])
        else:
            bars_map = volbuild.bars_map(state, symbols)
        spikes = find_volume_spikes(bars_map, cfg, now)
        if cfg["enable_volume_alerts"]:
            for spike in spikes:
                pct = pct_by.get(spike.symbol)
                if pct is None:
                    pct = bar_direction(bars_map.get(spike.symbol) or [], now)
                if cfg.get("volume_requires_up") and cfg.get("direction") == "up" and pct is not None and pct < 0:
                    continue  # up-only: a volume spike on a falling name is noise
                if should_alert(state, "vol", spike.symbol, spike.multiple, cfg, "rearm_step_mult"):
                    pending.setdefault(spike.symbol, {})["spike"] = spike
        if cfg.get("pop_enabled", True):
            # the jump needs a volume burst behind it: the spike test is the gate
            prices = {row["symbol"]: row.get("price") for row in rows}
            pops = find_pops(bars_map, prices, state, cfg, now,
                             volume_by={s.symbol: s.multiple for s in spikes})
        state["last_bar"] = boundary.isoformat()

    dollar_by = {row["symbol"]: row.get("dollar_volume") for row in rows}
    vols: dict[str, float] = {}
    if pending:
        for symbol in pending:
            value = volbuild.minute_volume(state, symbol)
            if value is not None:
                vols[symbol] = value
        missing = [s for s in pending if s not in vols]
        if missing and getattr(provider, "supports_minute_bars", True):
            try:
                vols.update(provider.minute_volume(missing, now=now))
            except Exception as exc:  # the 1-minute line is nice to have, not required
                log.warning("1-minute volume unavailable (%s)", exc)

    sent = 0
    ceiling = int(cfg.get("max_alerts_per_poll", 20))
    gap = float(cfg.get("send_gap_seconds", 1.0))
    recent = state.setdefault("recent", {})
    # a jump and the volume burst behind it are one event: whichever name is
    # already going out with a card carries the jump line, and does not also
    # get a jump card of its own a second later
    pop_by = {p.symbol: p for p in pops}
    ordered = sorted(
        pending.items(),
        key=lambda kv: -((kv[1]["mover"].pct if kv[1].get("mover") else 0.0)),
    )
    for symbol, hit in ordered:
        if sent >= ceiling:
            log.info("send ceiling %d reached; %d alert(s) wait for the next poll",
                     ceiling, len(pending) - sent)
            break
        mover = hit.get("mover")
        spike = hit.get("spike")
        followup_n = hit.get("followup")
        pop = pop_by.get(symbol)
        # the key is what the card prints, not the rung behind it: a fresh cross
        # and a re-armed cross both read "حركة 5%", and two of those inside the
        # window are the same message twice
        sig = ("move:" if mover is not None else "vol:") + symbol
        if mover is not None:
            shown = hit.get("level")
            if shown is None:
                shown = cfg.get("move_pct", 5)
            sig_level = f"{float(shown):g}|{followup_n or 0}"
        else:
            sig_level = f"vol|{round(float(spike.multiple), 1):g}" if spike is not None else None
        age = duplicate_within(recent, sig, sig_level, now, cfg)
        if age is not None:
            log.info("same card already sent %.1f min ago, not repeating: %s %s",
                     age, symbol, sig_level)
            continue
        # one line per send with the key and what the book held for it: a repeat
        # that gets through has to be explainable from the log alone
        log.info("send %s key=%s book=%s", symbol, sig_level, recent.get(sig))
        line = format_alert(
            mover,
            spike,
            minute_volume=vols.get(symbol),
            pct=pct_by.get(symbol),
            liquidity=dollar_by.get(symbol),
            cfg=cfg,
            level=hit.get("level"),
            followup=followup_n or None,
            pop=pop,
        )
        ok = False
        if dry_run or tg is None:
            print(line)
            ok = True
        else:
            ok = send_with_retry(tg, line, cfg, now, "alert", symbol=symbol,
                                 budget=send_budget)
            if ok:
                note_send(state, now, "alert")
                time.sleep(gap)
        # only a message that actually went out is recorded: a failed send must
        # stay unrecorded so the next pass tries the same alert again
        if ok and mover is not None:
            if hit.get("rearm"):
                state["alerted"].pop(f"move:{symbol}", None)
            record_alert(state, "move", symbol, mover.pct, now,
                         level=hit.get("state_level"), followup=bool(followup_n))
        if ok and spike is not None:
            record_alert(state, "vol", symbol, spike.multiple, now)
        if ok:
            recent[sig] = {"level": sig_level, "ts": now.isoformat()}
        if pop is not None and ok:
            # the jump went out inside this card, so it is not sent again
            pop_by.pop(symbol, None)
            state.setdefault("pop", {})[symbol] = {"ref": pop.price, "ts": now.isoformat()}
        log_alert(cfg, mover or spike, line, ok)
        # Save as soon as a message is out. The loop retries a pass that raises,
        # and a state file that was only written at the end of the pass would
        # make the retry send the same alert twice (it did, for XHG).
        save_state(cfg, state)
        sent += 1

    for pop in [p for p in pops if p.symbol in pop_by]:
        if sent >= ceiling:
            log.info("send ceiling %d reached; %d jump alert(s) wait for the next bar",
                     ceiling, len(pop_by))
            break
        pop_sig = f"pop:{pop.symbol}"
        pop_level = f"pop|{round(float(pop.pct), 1):g}"
        age = duplicate_within(recent, pop_sig, pop_level, now, cfg)
        if age is not None:
            log.info("same jump card already sent %.1f min ago, not repeating: %s",
                     age, pop.symbol)
            continue
        line = format_pop_alert(pop, cfg, liquidity=dollar_by.get(pop.symbol))
        ok = False
        if dry_run or tg is None:
            print(line)
            ok = True
        else:
            ok = send_with_retry(tg, line, cfg, now, "pop", symbol=pop.symbol,
                                 budget=send_budget)
            if ok:
                note_send(state, now, "pop")
                time.sleep(gap)
        if ok:
            # next jump for this name is measured from here, not from the old low
            state.setdefault("pop", {})[pop.symbol] = {"ref": pop.price, "ts": now.isoformat()}
            recent[pop_sig] = {"level": pop_level, "ts": now.isoformat()}
        log_alert(cfg, pop, line, ok)
        save_state(cfg, state)
        sent += 1

    sent += digest_sent
    save_state(cfg, state)
    push_state_to_github(cfg, state, now)
    log.info("poll %s: %d symbols, %d snapshots, %d spikes, %d alert(s)",
             now.strftime("%H:%M"), len(symbols), len(rows), len(spikes), sent)
    return sent


def loop(cfg, provider, tg, run_for_minutes: float | None = None) -> None:
    """Poll until the process is stopped, or until run_for_minutes elapse.

    The deadline exists for hosted runs with a hard job cap (GitHub Actions cuts
    a job at six hours): the bot stops itself in time to save state and exit
    cleanly instead of being killed mid-write.
    """
    universe = Universe(cfg)
    deadline = (
        datetime.now(NY) + timedelta(minutes=run_for_minutes) if run_for_minutes else None
    )
    log.info(
        "mover bot starting | provider=%s | move %.1f%% | volume %.1fx | min liquidity %s",
        provider.name, cfg["move_pct"], cfg["volume_spike_mult"], cfg["min_dollar_volume"],
    )
    freshen_state_at_startup(cfg)
    first_pass = True
    while True:
        now = datetime.now(NY)
        if deadline and now >= deadline:
            log.info("run window finished (%s), exiting cleanly", now.strftime("%H:%M"))
            # the next block reads this; do not leave the last poll unsaved
            try:
                push_state_to_github(cfg, load_state(cfg, now.astimezone(NY).date().isoformat()),
                                     now, force=True)
            except Exception as exc:
                log.warning("final state push failed (%s)", exc)
            return
        if not cal.market_is_open(now, cfg.get("sessions")):
            nxt = cal.next_open(now)
            sleep = min(1800, max(30, (nxt - now).total_seconds()))
            if deadline:
                # never idle past the run window: a closed market plus a deadline
                # means exit, not a nap
                sleep = min(sleep, max(0.5, (deadline - now).total_seconds()))
            log.info("outside the trading windows; next open %s NY", nxt.strftime("%Y-%m-%d %H:%M"))
            time.sleep(sleep)
            continue
        try:
            run_pass(cfg, provider, tg, universe, digest=first_pass)
        except ProviderError as exc:
            log.error("provider error: %s", exc)
            time.sleep(min(300, cfg["poll_seconds"] * 5))
            continue
        except Exception as exc:
            log.exception("pass failed: %s", exc)
            time.sleep(30)
            continue
        # The recommendation command runs in its own workflow (recommend.yml):
        # two getUpdates readers would confirm each other's messages, so this
        # loop leaves the chat alone.
        first_pass = False
        nap = cfg["poll_seconds"]
        if deadline:
            nap = min(nap, max(1, (deadline - datetime.now(NY)).total_seconds()))
        time.sleep(nap)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="US stock 5% mover alerts")
    ap.add_argument("--config", default="config.movers.json")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--symbols", help="comma separated extra symbols")
    ap.add_argument("--move-pct", type=float)
    ap.add_argument("--min-liquidity", type=float)
    ap.add_argument("--now", help="freeze now (ISO) for testing")
    ap.add_argument("--run-for-minutes", type=float, default=None,
                    help="stop cleanly after this many minutes (hosted job cap)")
    ap.add_argument("--log-level", default=None)
    args = ap.parse_args(argv)

    cfg = load_movers(args.config)
    if args.symbols:
        cfg["symbols"] = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if args.move_pct is not None:
        cfg["move_pct"] = args.move_pct
    if args.min_liquidity is not None:
        cfg["min_dollar_volume"] = args.min_liquidity
    logging.basicConfig(
        level=getattr(logging, (args.log_level or cfg["log_level"]).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    provider = build_provider(cfg)
    tg = None if args.dry_run else Telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"],
                                                 extra_chat_ids=cfg.get("telegram_extra_chat_ids"))

    if args.once:
        now = datetime.fromisoformat(args.now) if args.now else None
        sent = run_pass(cfg, provider, tg, Universe(cfg), dry_run=args.dry_run, now=now)
        print(f"pass done, {sent} alert(s)")
        return 0

    loop(cfg, provider, tg, run_for_minutes=args.run_for_minutes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
