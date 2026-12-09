"""Webull OpenAPI market data provider (official Python SDK).

Auth is an App Key + App Secret from developer.webull.com, not the account
password. US stock quotes/bars through the API need an OpenAPI market data
subscription on that app (Nasdaq Basic for Level 1); without it the API answers
403 MARKET_DATA_NOT_SUBSCRIBED and we say so plainly instead of looking broken.

Install: pip install webull-openapi-python-sdk
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from .base import ProviderError, normalize_bars
from ..movers import parse_snapshot_rows

CATEGORY = "US_STOCK"
TIMESPAN = "M5"


def _parse_time(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e11:  # milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    text = str(value).strip()
    if text.isdigit():
        return _parse_time(int(text))
    text = text.replace("Z", "+00:00")
    if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":
        text = text[:-2] + ":" + text[-2:]  # +0000 -> +00:00
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_bars_payload(payload: dict) -> dict[str, list[dict]]:
    """Turn a /market-data/stocks/bars/list response into {symbol: [bar, ...]}.

    Documented shape is {"result": [{"symbol": "AAPL", "result": [bars]}]},
    but field names have moved between SDK versions, so accept the variants.
    """
    out: dict[str, list[dict]] = {}
    blocks = payload.get("result") or payload.get("data") or []
    if isinstance(blocks, dict):
        blocks = [blocks]
    for block in blocks:
        if not isinstance(block, dict):
            continue
        symbol = block.get("symbol") or block.get("ticker")
        rows = block.get("result") or block.get("bars") or block.get("data") or []
        if not symbol or not isinstance(rows, list):
            continue
        bars = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            t = _parse_time(row.get("time") or row.get("t") or row.get("timestamp"))
            if t is None:
                continue
            bars.append(
                {
                    "t": t,
                    "o": row.get("open", row.get("o")),
                    "h": row.get("high", row.get("h")),
                    "l": row.get("low", row.get("l")),
                    "c": row.get("close", row.get("c")),
                    "v": row.get("volume", row.get("v", 0)),
                }
            )
        out[str(symbol).upper()] = normalize_bars(bars)
    return out


class WebullProvider:
    name = "webull"

    def __init__(self, app_key: str, app_secret: str, region: str = "us", endpoint: str | None = None):
        if not app_key or not app_secret:
            raise ProviderError("Webull app key / secret missing")
        try:
            from webull.core.client import ApiClient
            from webull.data.data_client import DataClient
        except ImportError as exc:  # pragma: no cover
            raise ProviderError(
                "webull-openapi-python-sdk not installed: pip install webull-openapi-python-sdk"
            ) from exc
        logging.getLogger("webull").setLevel(logging.WARNING)
        try:
            api_client = ApiClient(app_key, app_secret, region)
            if endpoint:
                api_client.add_endpoint(region, endpoint)
            self.client = DataClient(api_client)
        except Exception as exc:
            text = str(exc)
            if "UNAUTHORIZED" in text or "401" in text:
                raise ProviderError(
                    "Webull rejected the credentials (401 UNAUTHORIZED). Check the App Key / "
                    "App Secret and that they belong to the same region (us)."
                ) from exc
            raise ProviderError(f"Webull client init failed: {text[:200]}") from exc
        # the SDK logs every request at INFO on stdout; keep the scanner log readable
        logging.getLogger("webull").setLevel(logging.WARNING)
        self._bars_cache: dict[str, list[dict]] = {}

    # ---- low level -------------------------------------------------------
    def _call(self, what: str, fn, *args, **kwargs):
        try:
            res = fn(*args, **kwargs)
        except Exception as exc:
            raise ProviderError(f"{what} failed: {exc}") from exc
        status = getattr(res, "status_code", None)
        body = res.json() if hasattr(res, "json") else {}
        if status == 401:
            raise ProviderError(f"{what}: 401 unauthorized - check the App Key / App Secret")
        if status == 403:
            msg = ""
            if isinstance(body, dict):
                msg = body.get("message") or body.get("error_code") or ""
            raise ProviderError(
                f"{what}: 403 {msg or 'forbidden'} - the app has no OpenAPI market data "
                "subscription (Advanced Quotes > OpenAPI Advanced Quotes)"
            )
        if status and status != 200:
            raise ProviderError(f"{what}: HTTP {status} {str(body)[:200]}")
        return body or {}

    def fetch_bars(self, symbols: list[str], count: int = 500) -> dict[str, list[dict]]:
        symbols = [s.upper() for s in symbols]
        if not symbols:
            return {}
        body = self._call(
            "get_batch_history_bar",
            self.client.market_data.get_batch_history_bar,
            symbols,
            CATEGORY,
            TIMESPAN,
            count=str(count),
            real_time_required=True,
        )
        parsed = parse_bars_payload(body)
        self._bars_cache.update(parsed)
        return parsed

    def universe(self, size: int = 60) -> list[str]:
        body = self._call(
            "list_most_active",
            self.client.screener.list_most_active,
            CATEGORY,
            rank_type="RELATIVE_VOLUME_10D",
            direction="DESC",
        )
        rows = body.get("result") or body.get("data") or []
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("list") or []
        symbols = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                sym = row.get("symbol") or row.get("ticker")
                if sym:
                    symbols.append(str(sym).upper())
        if not symbols:
            raise ProviderError("universe: most-active returned no symbols")
        return symbols[:size]

    def snapshot_rows(self, symbols: list[str], batch: int = 100) -> list[dict]:
        """Batched snapshots: 100 symbols per request, 300 requests/minute limit."""
        syms = [s.upper() for s in symbols]
        rows: list[dict] = []
        for i in range(0, len(syms), batch):
            body = self._call(
                "get_snapshot",
                self.client.market_data.get_snapshot,
                syms[i:i + batch],
                CATEGORY,
            )
            rows.extend(parse_snapshot_rows(body))
        return rows

    @staticmethod
    def _symbols_from(body: dict) -> list[str]:
        rows = body.get("result") or body.get("data") or []
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("list") or []
        out = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and (row.get("symbol") or row.get("ticker")):
                out.append(str(row.get("symbol") or row.get("ticker")).upper())
        return out

    def minute_volume(self, symbols: list[str], now=None) -> dict[str, float]:
        """Volume of the last completed 1-minute bar, per symbol.

        Used for the حجم 1 دقيقة line. Total traded volume, not buy-side volume:
        the REST bars carry no aggressor side.
        """
        from datetime import datetime, timedelta, timezone

        now = now or datetime.now(timezone.utc)
        out: dict[str, float] = {}
        syms = [s.upper() for s in symbols]
        for i in range(0, len(syms), 100):
            body = self._call(
                "get_batch_history_bar",
                self.client.market_data.get_batch_history_bar,
                syms[i:i + 100],
                CATEGORY,
                "M1",
                count="3",
                real_time_required=True,
            )
            for sym, bars in parse_bars_payload(body).items():
                done = [b for b in bars if b["t"] + timedelta(minutes=1) <= now]
                if done:
                    out[sym] = done[-1]["v"]
        return out

    def movers_universe(self, size: int = 300) -> list[str]:
        """Top gainers + top losers + most active, in that order, de-duplicated."""
        symbols: list[str] = []
        for direction in ("DESC", "ASC"):
            body = self._call(
                "list_gainers_losers",
                self.client.screener.list_gainers_losers,
                "DAY_1",
                CATEGORY,
                "CHANGE_RATIO",
                direction,
            )
            symbols.extend(self._symbols_from(body))
        body = self._call(
            "list_most_active",
            self.client.screener.list_most_active,
            CATEGORY,
            rank_type="VOLUME",
            direction="DESC",
        )
        symbols.extend(self._symbols_from(body))
        deduped = list(dict.fromkeys(symbols))
        if not deduped:
            raise ProviderError("movers_universe returned no symbols")
        return deduped[:size]

    def snapshots(self, symbols: list[str]) -> dict[str, dict]:
        body = self._call(
            "get_snapshot",
            self.client.market_data.get_snapshot,
            [s.upper() for s in symbols],
            CATEGORY,
        )
        rows = body.get("result") or body.get("data") or []
        if isinstance(rows, dict):
            rows = [rows]
        out = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get("symbol"):
                out[str(row["symbol"]).upper()] = row
        return out
