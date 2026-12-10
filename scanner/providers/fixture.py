"""Offline provider: replays a recorded JSON file.

File shape:
{"symbol": "AUID", "sessions": [{"date": "2026-12-03", "bars": [[iso, o,h,l,c,v], ...]}, ...]}
Used by tests, by `--replay`, and to render example cards without any keys.
"""
from __future__ import annotations

import json
from datetime import datetime

from .base import normalize_bars


class FixtureProvider:
    name = "fixture"

    def __init__(self, path: str, symbol: str | None = None):
        with open(path, encoding="utf-8") as fh:
            self.data = json.load(fh)
        self.symbol = (symbol or self.data.get("symbol") or "TEST").upper()
        self.sessions = [
            normalize_bars([self._bar(row) for row in s["bars"]]) for s in self.data["sessions"]
        ]

    @staticmethod
    def _bar(row) -> dict:
        if isinstance(row, dict):
            t = row["t"]
            return {
                "t": datetime.fromisoformat(t) if isinstance(t, str) else t,
                "o": row["o"], "h": row["h"], "l": row["l"], "c": row["c"], "v": row["v"],
            }
        t, o, h, l, c, v = row
        return {"t": datetime.fromisoformat(t), "o": o, "h": h, "l": l, "c": c, "v": v}

    def fetch_bars(self, symbols=None, count=None, days=None) -> dict[str, list[dict]]:
        return {self.symbol: [b for sess in self.sessions for b in sess]}

    def universe(self, size: int = 60) -> list[str]:
        return [self.symbol]

    def movers_universe(self, size: int = 300) -> list[str]:
        return [r["symbol"] for r in self.snapshot_rows()][:size] or [self.symbol]

    def all_symbols(self) -> list[str]:
        return [r["symbol"] for r in self.snapshot_rows()] or [self.symbol]

    def prev_closes(self, symbols, batch: int = 500, days: int = 10) -> dict[str, float]:
        return {s: 1.0 for s in (symbols or [])}

    def wide_day_moves(self, prev, threshold_pct, symbols=None, batch: int = 500,
                       feed=None, lookback_minutes: int = 15) -> dict[str, float]:
        return {}

    def minute_volume(self, symbols=None, now=None) -> dict[str, float]:
        out = {}
        for row in self.data.get("snapshots") or []:
            if row.get("minute_volume") is not None:
                out[str(row["symbol"]).upper()] = float(row["minute_volume"])
        if not out and self.sessions:
            out[self.symbol] = self.sessions[-1][-1]["v"] / 5.0
        if symbols:
            wanted = {s.upper() for s in symbols}
            out = {k: v for k, v in out.items() if k in wanted}
        return out

    def snapshot_rows(self, symbols=None, batch: int = 100) -> list[dict]:
        """Recorded snapshots if the file has them, otherwise derived from bars."""
        from ..movers import parse_snapshot_rows

        if self.data.get("snapshots"):
            rows = parse_snapshot_rows(self.data["snapshots"])
            if symbols:
                wanted = {s.upper() for s in symbols}
                rows = [r for r in rows if r["symbol"] in wanted]
            return rows
        last = self.sessions[-1]
        prev = self.sessions[-2] if len(self.sessions) > 1 else last
        price = last[-1]["c"]
        prev_close = prev[-1]["c"]
        volume = sum(b["v"] for b in last)
        return [
            {
                "symbol": self.symbol,
                "price": price,
                "prev_close": prev_close,
                "change_ratio": None,
                "volume": volume,
                "dollar_volume": volume * price,
                "ts": last[-1]["t"],
            }
        ]
