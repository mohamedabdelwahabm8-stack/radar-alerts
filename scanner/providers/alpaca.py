"""Alpaca market data provider - kept as the alternative feed.

Free plan = IEX real-time + 15-minute delayed SIP. Absolute volume is a small
fraction of consolidated tape, so the scanner scales the dollar-volume filter
(config volume_scale) and compares RVOL against an IEX baseline.
"""
from __future__ import annotations

import time as _time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .base import ProviderError, normalize_bars
from .. import market_calendar as cal
from ..movers import parse_snapshot_rows, parse_ts

NY = ZoneInfo("America/New_York")

DATA = "https://data.alpaca.markets"


def _prev_session(day):
    """The last trading session strictly before day."""
    d = day - timedelta(days=1)
    for _ in range(14):
        if cal.session_bounds(d) is not None:
            return d
        d -= timedelta(days=1)
    return d


class AlpacaProvider:
    name = "alpaca"
    supports_minute_bars = False   # recent bars are not served on the free plan

    def __init__(self, key_id: str, secret: str, feed: str = "iex",
                 prev_close_feed: str = "delayed_sip", spread_max_pct: float = 3.0,
                 max_last_trade_age_minutes: float = 10.0,
                 stale_prev_close_max_days: int = 4):
        if not key_id or not secret:
            raise ProviderError("Alpaca key id / secret missing")
        self.feed = feed
        # The previous close has to come from the consolidated tape. IEX's own
        # prevDailyBar is the last day IEX saw a trade, which for a thin name can
        # be days old (XHG: 108 shares on Dec 2, so every later day showed the
        # Dec 2 close as "yesterday" and the percentage was nonsense).
        self.prev_close_feed = prev_close_feed
        self.spread_max_pct = float(spread_max_pct)
        self.max_last_trade_age_minutes = float(max_last_trade_age_minutes)
        self.stale_prev_close_max_days = int(stale_prev_close_max_days)
        self.dropped_stale_prev_close = 0   # symbols skipped for want of a fresh close
        self.dropped_symbols: list[str] = []  # names of those, for the log
        self.priced_from_consolidated = 0   # symbols whose mark came from the delayed tape
        # consolidated (all-exchange) volume per symbol, taken from the screener.
        # Snapshot volume is IEX only, so this is what the liquidity figures use.
        self.consolidated_volume: dict[str, float] = {}
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret})

    @staticmethod
    def _bars_feed(feed: str | None) -> str:
        """The bars endpoint does not accept "delayed_sip" (HTTP 400); it calls
        that feed "sip" and serves it 15 minutes behind on the free plan."""
        return "sip" if feed == "delayed_sip" else (feed or "iex")

    def _get(self, path: str, params: dict, tries: int = 3) -> dict:
        for attempt in range(tries):
            r = self.s.get(DATA + path, params=params, timeout=20)
            if r.status_code == 429 and attempt < tries - 1:
                _time.sleep(2 + attempt * 2)
                continue
            if r.status_code == 401:
                raise ProviderError("Alpaca 401 - bad key id/secret")
            if r.status_code >= 400:
                raise ProviderError(f"Alpaca {path} HTTP {r.status_code}: {r.text[:200]}")
            return r.json()
        raise ProviderError(f"Alpaca {path} rate limited")

    def fetch_bars(self, symbols: list[str], count: int | None = None, days: int = 2, feed: str | None = None) -> dict[str, list[dict]]:
        start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        out: dict[str, list[dict]] = {}
        page_token = None
        while True:
            params = {
                "symbols": ",".join(s.upper() for s in symbols),
                "timeframe": "5Min",
                "start": start,
                "limit": 10000,
                "feed": self._bars_feed(feed or self.feed),
                "adjustment": "split",
                "sort": "asc",
            }
            if page_token:
                params["page_token"] = page_token
            body = self._get("/v2/stocks/bars", params)
            for sym, rows in (body.get("bars") or {}).items():
                out.setdefault(sym.upper(), []).extend(
                    {
                        "t": datetime.fromisoformat(r["t"].replace("Z", "+00:00")),
                        "o": r["o"], "h": r["h"], "l": r["l"], "c": r["c"], "v": r["v"],
                    }
                    for r in rows
                )
            page_token = body.get("next_page_token")
            if not page_token:
                break
        clean = {k: normalize_bars(v) for k, v in out.items()}
        if count:
            clean = {k: v[-count:] for k, v in clean.items() if v}
        return clean

    def universe(self, size: int = 60) -> list[str]:
        body = self._get("/v1beta1/screener/stocks/most-actives", {"top": min(size, 100), "by": "volume"})
        return [row["symbol"].upper() for row in body.get("most_actives", [])][:size]

    def _consolidated_snapshots(self, syms: list[str], batch: int, now: datetime) -> dict:
        """Delayed consolidated snapshots, used only for the previous close."""
        out: dict = {}
        if not self.prev_close_feed:
            return out
        for i in range(0, len(syms), batch):
            try:
                body = self._get(
                    "/v2/stocks/snapshots",
                    {"symbols": ",".join(syms[i:i + batch]), "feed": self.prev_close_feed},
                )
            except ProviderError:
                continue  # a missing previous close drops the name, never guesses one
            if isinstance(body, dict):
                out.update({str(k).upper(): v for k, v in body.items() if isinstance(v, dict)})
        return out

    def _fresh_prev_bar(self, prev_t: datetime | None, now: datetime) -> bool:
        """True only for the immediately preceding session.

        A close that is merely recent is not good enough: before the opening
        bell Alpaca's snapshot still calls the day before yesterday
        "prevDailyBar", so every pre-market alert on Dec 10 was measured from
        the Dec 8 close (XHG shown at +130% while it was -6.6% against the real
        Dec 9 close). Two sessions back is now a rejection, not a pass.
        """
        if prev_t is None:
            return False
        day = prev_t.astimezone(NY).date()
        return day == _prev_session(now.astimezone(NY).date())

    def _apply_consolidated(self, row: dict, snap: dict | None, now: datetime) -> dict:
        """Set the previous close and pick a mark that can be trusted.

        Previous close always comes from the consolidated tape, and a close that
        is not the last session before today is rejected (the symbol is dropped
        by the caller) rather than used as a denominator.
        The mark is the IEX last trade, except when the IEX quote is too wide to
        be a real price or the IEX print is stale; then the last consolidated
        print is used and the row is flagged delayed so the message says so.
        """
        snap = snap or {}
        prev = snap.get("prevDailyBar") or {}
        prev_t = parse_ts(prev.get("t"))
        # Before the bell the session bar Alpaca calls "dailyBar" is yesterday's
        # completed session and "prevDailyBar" is the one before it; during the
        # session it is the other way round. Take whichever bar really is the
        # previous session, and nothing else.
        want = _prev_session(now.astimezone(NY).date())
        best = None
        for bar in (prev, snap.get("dailyBar") or {}):
            close = float(bar.get("c") or 0.0)
            stamp = parse_ts(bar.get("t"))
            if close > 0 and stamp is not None and stamp.astimezone(NY).date() == want:
                if best is None or stamp > best[0]:
                    best = (stamp, close)
        if best is not None:
            row["prev_close"] = best[1]
            row["prev_close_src"] = "consolidated"
            row["prev_close_date"] = want.isoformat()
        else:
            row["prev_close"] = None
            row["prev_close_src"] = "stale"
            row["prev_close_date"] = prev_t.astimezone(NY).date().isoformat() if prev_t else None

        cons_trade = snap.get("latestTrade") or {}
        cons_price = float(cons_trade.get("p") or 0.0)
        cons_ts = parse_ts(cons_trade.get("t"))
        row["consolidated_price"] = cons_price or None
        row["consolidated_ts"] = cons_ts.isoformat() if cons_ts else None

        bid, ask = row.get("bid"), row.get("ask")
        spread = None
        if bid and ask and ask > bid:
            spread = (ask - bid) / ((ask + bid) / 2.0) * 100.0
        row["spread_pct"] = round(spread, 2) if spread is not None else None

        last_t = parse_ts(row.get("last_trade_ts"))
        age = (now - last_t).total_seconds() / 60.0 if last_t else None
        row["last_trade_age_minutes"] = round(age, 1) if age is not None else None
        iex_price = float(row.get("last_trade_price") or 0.0) or float(row.get("price") or 0.0)

        wide = spread is not None and spread > self.spread_max_pct
        stale = age is None or age > self.max_last_trade_age_minutes
        if cons_price > 0 and (wide or stale or iex_price <= 0):
            row["price"] = cons_price
            row["price_src"] = "consolidated"
            row["ts"] = cons_trade.get("t")
            row["delayed"] = True
            row["delay_minutes"] = (
                max(0, int(round((now - cons_ts).total_seconds() / 60.0))) if cons_ts else None
            )
            self.priced_from_consolidated += 1
        else:
            row["price"] = iex_price or cons_price
            row["price_src"] = "iex"
            row["delayed"] = False
            row["delay_minutes"] = None
        return row

    def snapshot_rows(self, symbols: list[str], batch: int = 100, feed: str | None = None,
                      now: datetime | None = None) -> list[dict]:
        rows: list[dict] = []
        syms = [s.upper() for s in symbols]
        now = now or datetime.now(timezone.utc)
        consolidated = self._consolidated_snapshots(syms, batch, now)
        for i in range(0, len(syms), batch):
            body = self._get(
                "/v2/stocks/snapshots",
                {"symbols": ",".join(syms[i:i + batch]), "feed": feed or self.feed},
            )
            for row in parse_snapshot_rows(body):
                symbol = row["symbol"]
                self._apply_consolidated(row, consolidated.get(symbol), now)
                if row.get("prev_close_src") != "consolidated":
                    # no previous-session close means no honest percentage: the
                    # symbol is dropped and named in the log instead of alerting
                    self.dropped_stale_prev_close += 1
                    self.dropped_symbols.append(
                        f"{symbol} (close dated {row.get('prev_close_date') or 'unknown'})")
                    continue
                consolidated_volume = self.consolidated_volume.get(symbol)
                price = row.get("price") or 0.0
                row["dollar_volume_feed"] = row.get("dollar_volume") or 0.0
                if consolidated_volume:
                    row["volume_consolidated"] = consolidated_volume
                    row["dollar_volume"] = consolidated_volume * price
                rows.extend([row])
        return rows

    TRADING = "https://paper-api.alpaca.markets"
    MAJOR_VENUES = ("NYSE", "NASDAQ", "AMEX", "ARCA", "BATS")

    def all_symbols(self) -> list[str]:
        """Every tradable US equity on a major venue, fetched once per process."""
        cached = getattr(self, "_all_symbols", None)
        if cached:
            return cached
        r = self.s.get(self.TRADING + "/v2/assets",
                       params={"status": "active", "asset_class": "us_equity"}, timeout=30)
        if r.status_code >= 400:
            raise ProviderError(f"Alpaca assets HTTP {r.status_code}: {r.text[:160]}")
        out = [str(a.get("symbol") or "").upper() for a in r.json()
               if a.get("tradable") and a.get("exchange") in self.MAJOR_VENUES]
        out = [s for s in out if s]
        self._all_symbols = out
        return out

    def prev_closes(self, symbols: list[str], batch: int = 500, days: int = 10) -> dict[str, float]:
        """The last close before today, per symbol, from the consolidated tape."""
        start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        today = datetime.now(NY).date()
        out: dict[str, float] = {}
        for i in range(0, len(symbols), batch):
            body = self._get("/v2/stocks/bars", {
                "symbols": ",".join(symbols[i:i + batch]),
                "timeframe": "1Day", "start": start, "limit": 10000,
                "feed": self._bars_feed(self.prev_close_feed), "adjustment": "split",
            })
            for sym, rows in (body.get("bars") or {}).items():
                before = [r for r in rows
                          if datetime.fromisoformat(r["t"].replace("Z", "+00:00")).astimezone(NY).date() < today]
                if before:
                    out[sym.upper()] = float(before[-1]["c"])
        return out

    def wide_day_moves(self, prev: dict[str, float], threshold_pct: float,
                       symbols: list[str] | None = None, batch: int = 500,
                       feed: str | None = None, lookback_minutes: int = 30) -> dict[str, float]:
        """Day move for every name, from its latest 5-minute bar.

        The screener only ranks the 100 busiest names by volume and by trade
        count, so a 5% move on a quieter name is invisible to it (SKYD, MOBX and
        TOPP on Dec 10 all moved without a single snapshot poll seeing them).
        This walks the whole tradable list instead. A batch that fails is
        skipped: one bad request must not cost the scan.
        """
        syms = symbols if symbols is not None else self.all_symbols()
        start = (datetime.now(timezone.utc) - timedelta(minutes=lookback_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        found: dict[str, float] = {}
        for i in range(0, len(syms), batch):
            chunk = [s for s in syms[i:i + batch] if s in prev]
            if not chunk:
                continue
            try:
                body = self._get("/v2/stocks/bars", {
                    "symbols": ",".join(chunk), "timeframe": "5Min", "start": start,
                    "limit": 10000, "feed": self._bars_feed(feed or self.feed),
                    "adjustment": "split",
                })
            except ProviderError:
                continue
            for sym, rows in (body.get("bars") or {}).items():
                if not rows:
                    continue
                close = max(rows, key=lambda r: r["t"])["c"]
                pc = prev.get(sym.upper())
                if not pc:
                    continue
                pct = (close / pc - 1) * 100
                if pct >= threshold_pct:
                    found[sym.upper()] = round(pct, 2)
        return found

    def minute_volume(self, symbols: list[str], now=None) -> dict[str, float]:
        # Recent 1-minute bars come back roughly an hour late on the free plan,
        # so the runner derives this from snapshot deltas instead (volbuild).
        return {}

    def _minute_volume_from_bars(self, symbols: list[str], now=None) -> dict[str, float]:
        from datetime import datetime, timedelta, timezone

        now = now or datetime.now(timezone.utc)
        start = (now - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        out: dict[str, float] = {}
        syms = [s.upper() for s in symbols]
        for i in range(0, len(syms), 100):
            body = self._get(
                "/v2/stocks/bars",
                {
                    "symbols": ",".join(syms[i:i + 100]),
                    "timeframe": "1Min",
                    "start": start,
                    "limit": 1000,
                    "feed": self._bars_feed(self.feed),
                    "adjustment": "split",
                    "sort": "asc",
                },
            )
            for sym, rows in (body.get("bars") or {}).items():
                done = [
                    r for r in rows
                    if datetime.fromisoformat(r["t"].replace("Z", "+00:00")) + timedelta(minutes=1) <= now
                ]
                if done:
                    out[sym.upper()] = done[-1]["v"]
        return out

    def movers_universe(self, size: int = 300) -> list[str]:
        """Most active by volume and by trade count.

        The free plan has no gainers/losers endpoint (it answers 404); most
        actives is the only screener available and it caps at 100 per call, so
        two calls are combined for a wider net.
        """
        symbols: list[str] = []
        volumes: dict[str, float] = {}
        for by in ("volume", "trades"):
            body = self._get(
                "/v1beta1/screener/stocks/most-actives",
                {"top": min(size, 100), "by": by},
            )
            for row in body.get("most_actives", []):
                symbol = str(row.get("symbol") or "").upper()
                if not symbol:
                    continue
                symbols.append(symbol)
                volume = row.get("volume")
                if volume:
                    volumes[symbol] = max(volumes.get(symbol, 0.0), float(volume))
        self.consolidated_volume = volumes
        deduped = list(dict.fromkeys(symbols))
        if not deduped:
            raise ProviderError("movers_universe returned no symbols")
        return deduped[:size]

    def clock(self) -> dict:
        return self._get("/v2/clock", {})
