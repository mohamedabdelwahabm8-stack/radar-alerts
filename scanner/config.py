"""Config defaults + loader. Any value can be overridden in config.json."""
from __future__ import annotations

import json
import os
from copy import deepcopy

DEFAULTS: dict = {
    # --- data source -----------------------------------------------------
    "provider": "webull",              # webull | alpaca | fixture
    "feed_label": "Webull OpenAPI",     # printed on the card footer
    "feed_note": "",                    # e.g. "بيانات لحظية" - appended to the source line
    "history_bars": 500,                # 5-min bars pulled per symbol (~6 sessions)
    "universe_size": 40,                # symbols scanned each pass
    "symbols": [],                      # extra symbols always scanned (his own list)
    "volume_scale": 1.0,                # 0.03 when running Alpaca IEX, 1.0 for full tape

    # --- strategy --------------------------------------------------------
    "min_session_bars": 24,             # 24 x 5m = first two hours
    "base_bars": 6,                     # length of the base that must hold
    "atr_len": 14,
    "vol_ratio_len": 20,
    "min_price": 0.30,
    "max_price": 20.0,
    "min_dollar_volume": 2_000_000,
    "rvol_min": 1.0,
    "trigger_vol_ratio": 1.2,           # reclaim candle vs 20-bar average
    "base_max_pct": 4.5,                # base height as % of price
    "base_vol_max_ratio": 1.0,          # base volume vs the bars before it
    "min_impulse_pct": 0.06,            # session high must be 6% above the base floor
    "touch_atr": 0.35,                  # how close to the floor counts as a test
    "min_close_pos": 0.55,              # reclaim close in the top part of the bar
    "min_body_ratio": 0.15,             # reclaim candle body / range
    "max_zone_pct": 3.0,                # reject if the reclaim closed this far above the floor
    "stop_atr": 0.5,                    # stop distance below the floor in ATR
    "min_risk_pct": 2.0,                # never tighter than this
    "max_risk_pct": 12.0,
    "r_ladder": [1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0],  # targets in multiples of risk

    # --- delivery --------------------------------------------------------
    "telegram_chat_id": "",
    "send_cards": True,
    "cooldown_minutes": 60,
    "state_dir": "state",
    "card_dir": "cards",

    # --- runtime ---------------------------------------------------------
    "poll_delay_seconds": 20,           # wait after the 5-min boundary for the bar to settle
    "max_symbols_per_request": 40,
    "log_level": "INFO",
}


MOVERS_DEFAULTS: dict = {
    # --- what counts as a mover -----------------------------------------
    "move_pct": 5.0,                    # percent move from the previous close
    "direction": "up",                  # up (his choice) | down | both
    "min_dollar_volume": 1_000_000,     # skip thin names, in dollars of turnover
    "min_price": 0.10,
    "max_price": 1000.0,
    "rearm_step_pct": 0,                # 0 = one alert per symbol per session
    "show_liquidity": True,             # سيولة line, session turnover

    # --- volume spike alert ----------------------------------------------
    "enable_move_alerts": True,
    "enable_volume_alerts": True,
    "volume_spike_mult": 3.0,           # 5-min volume vs the 20-bar average
    "spike_lookback": 20,
    "min_spike_dollar_volume": 250_000, # the spike bar itself must be real money
    "rearm_step_mult": 0,               # 0 = one spike alert per symbol per session
    "bars_count": 30,                   # 5-min bars pulled per symbol for the check
    "bar_settle_seconds": 20,           # wait this long after the bar closes
    "spike_max_bar_age_minutes": 10,    # ignore a spike whose bar is older than this
    "warmup_quiet": True,           # first pass sets a baseline instead of alerting
    "baseline_digest": True,        # ... and sends that baseline as one digest message
    "digest_cap": 25,               # names listed per digest; the rest are counted
    "followup_step_pct": 10,        # repeat alert at every further 10% move
    "alert_cooldown_minutes": 0,    # >0 = the 45-minute repeat rule instead of the ladder
    "dedupe_minutes": 5,            # the same card, same symbol, same % again inside this = no message
    "alert_step_pct": 3.0,          # ... and the move must extend by this much first
    "rearm_below_pct": 4.5,         # a name that falls under this can alert on a fresh cross
    "max_alerts_per_poll": 20,      # ceiling per poll; the rest go out on the next one
    "send_gap_seconds": 1.0,        # pacing between sends to the same chat

    # --- the recommendation command (separate path from the alerts) ------
    "recommend_enabled": True,      # answer "NXL 2.05" with the card
    "volume_requires_up": True,         # a volume spike on a falling name is not an alert

    # --- jump off the rolling low ("قفزة") --------------------------------
    "pop_enabled": True,                # a name that went quiet and then jumped
    "pop_pct": 5.0,                     # price >= 1.05 x the rolling low / last pop price
    "pop_window_minutes": 30,           # how far back the low is taken from

    # --- plan card -------------------------------------------------------
    "plan_card": True,
    "plan_candidates": 25,          # how far down the movers list the plan card may look                  # one plan card per block, for the strongest name
    "plan_stop_min_pct": 5.0,           # stop distance band under the zone top
    "plan_stop_max_pct": 8.0,
    "plan_rungs": [5.0, 10.0, 15.0, 25.0],

    # --- polling ---------------------------------------------------------
    "provider": "alpaca",               # alpaca (live) | webull | fixture
    "sessions": [                       # ET wall clock, trading days only
        {"name": "premarket", "start": "04:00", "end": "09:30"},
        {"name": "regular", "start": "09:30", "end": "16:00"},
        {"name": "afterhours", "start": "16:00", "end": "20:00"},
    ],
    "feed_regular": "iex",              # real-time single exchange, free plan
    "feed_extended": "delayed_sip",     # all exchanges, 15 minutes behind, free plan
    "poll_seconds": 60,
    "universe_size": 300,
    "universe_refresh_minutes": 15,
    # The screener only ranks the 100 busiest names. This walks every tradable
    # US equity every few minutes so a 5% move on a quieter name is not missed.
    "wide_scan": True,
    "wide_scan_minutes": 5,
    "wide_scan_threshold_pct": 4.0,
    "wide_scan_batch": 500,
    "watch_max": 250,
    "snapshot_batch": 100,              # symbols per snapshot request
    "prev_close_feed": "delayed_sip",   # previous close comes from the consolidated tape
    "spread_max_pct": 3.0,              # a wider IEX spread is not a usable price
    "max_last_trade_age_minutes": 10.0, # an older IEX print hands the mark to the tape
    "stale_prev_close_max_days": 4,     # a close that is not the last session is rejected
    "symbols": [],                      # extra symbols always watched
    "skip_symbols": [],                 # dropped for the day: reverse splits, halts, ticker changes
    "telegram_chat_id": "",
    "telegram_extra_chat_ids": [],   # extra chats that get the same alerts
    "send_retry_seconds": 60,          # wait between the three tries on a dropped send
    "state_dir": "state",
    "log_level": "INFO",
}


def _apply_env(cfg: dict) -> dict:
    cfg["webull_app_key"] = os.environ.get("WEBULL_APP_KEY", "")
    cfg["webull_app_secret"] = os.environ.get("WEBULL_APP_SECRET", "")
    cfg["webull_region"] = os.environ.get("WEBULL_REGION", "us")
    cfg["webull_endpoint"] = os.environ.get("WEBULL_ENDPOINT", "")
    cfg["alpaca_key_id"] = os.environ.get("APCA_API_KEY_ID", "")
    cfg["alpaca_secret"] = os.environ.get("APCA_API_SECRET_KEY", "")
    cfg["telegram_bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if os.environ.get("TELEGRAM_CHAT_ID"):
        cfg["telegram_chat_id"] = os.environ["TELEGRAM_CHAT_ID"]
    extra = os.environ.get("TELEGRAM_EXTRA_CHAT_IDS", "")
    if extra.strip():
        cfg["telegram_extra_chat_ids"] = [c.strip() for c in extra.split(",") if c.strip()]
    return cfg


def load_movers(path: str | None) -> dict:
    cfg = deepcopy(MOVERS_DEFAULTS)
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    return _apply_env(cfg)


def load(path: str | None) -> dict:
    cfg = deepcopy(DEFAULTS)
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    # secrets only ever come from the environment / a vault-injected env file
    return _apply_env(cfg)
