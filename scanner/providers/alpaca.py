"""Alpaca market data provider - kept as the alternative feed.

Free plan = IEX real-time + 15-minute delayed SIP. Absolute volume is a small
fraction of consolidated tape, so the scanner scales the dollar-volume filter
(config volume_scale) and compares RVOL against an IEX baseline.
"""
from __future__ import annotations

import time as _time
from datetime import datetime, timedelta, timezone

import requests

from .base import ProviderError, normalize_bars
from ..movers import parse_snapshot_rows

DATA = "https://data.alpaca.markets"


class AlpacaProvider:
    name = "alpaca"
    supports_minute_bars = False   # recent bars are not served on the free plan

    def __init__(self, key_id: str, secret: str, feed: str = "iex"):
        if not key_id or not secret:
            raise ProviderError("Alpaca key id / secret missing")
        self.feed = feed
        # consolidated (all-exchange) volume per symbol, taken from the screener.
        # Snapshot volume is IEX only, so this is what the liquidity figures use.
        self.consolidated_volume: dict[str, float] = {}
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret})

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
                "feed": feed or self.feed,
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

    def snapshot_rows(self, symbols: list[str], batch: int = 100, feed: str | None = None) -> list[dict]:
        rows: list[dict] = []
        syms = [s.upper() for s in symbols]
        for i in range(0, len(syms), batch):
            body = self._get(
                "/v2/stocks/snapshots",
                {"symbols": ",".join(syms[i:i + batch]), "feed": feed or self.feed},
            )
            for row in parse_snapshot_rows(body):
                symbol = row["symbol"]
                consolidated = self.consolidated_volume.get(symbol)
                price = row.get("price") or 0.0
                row["dollar_volume_feed"] = row.get("dollar_volume") or 0.0
                if consolidated:
                    row["volume_consolidated"] = consolidated
                    row["dollar_volume"] = consolidated * price
                rows.extend([row])
        return rows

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
                    "feed": self.feed,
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
