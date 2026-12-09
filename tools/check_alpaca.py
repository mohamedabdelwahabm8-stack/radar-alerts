"""Live diagnostic for the Alpaca market-data account.

Reads the Key ID and Secret from the two vault files (never prints them), then
reports: account status, what the IEX feed returns for liquid names and for a
thin small cap, and whether recent historical bars are permitted on the plan.

Usage:
    python3 tools/check_alpaca.py --key-file PATH --secret-file PATH
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

DATA = "https://data.alpaca.markets"
API = "https://paper-api.alpaca.markets"

SYMBOLS = ["AAPL", "MSFT", "SPY", "AUID", "GMM", "SNDL"]


def call(url: str, key: str, secret: str) -> tuple[int, object]:
    req = urllib.request.Request(
        url, headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, body[:300]
    except urllib.error.URLError as e:
        return 0, f"network error: {e.reason}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--secret-file", required=True)
    args = ap.parse_args()

    key = open(args.key_file).read().strip()
    secret = open(args.secret_file).read().strip()
    print(f"key id length {len(key)}, starts with {key[:2]!r}; secret length {len(secret)}")

    status, acct = call(f"{API}/v2/account", key, secret)
    if isinstance(acct, dict):
        print(f"account: http {status} status={acct.get('status')} paper={acct.get('account_number','')[:0] or 'n/a'}")
    else:
        print(f"account: http {status} {acct}")

    qs = urllib.parse.urlencode({"symbols": ",".join(SYMBOLS), "feed": "iex"})
    status, snaps = call(f"{DATA}/v2/stocks/snapshots?{qs}", key, secret)
    print(f"\nsnapshots (feed=iex): http {status}")
    if isinstance(snaps, dict) and "snapshots" in snaps:
        got = snaps["snapshots"]
        print(f"  returned {len(got)} of {len(SYMBOLS)} symbols")
        for sym in SYMBOLS:
            s = got.get(sym)
            if not s:
                print(f"  {sym:6s} MISSING (no IEX data)")
                continue
            trade = (s.get("latestTrade") or {})
            daily = (s.get("dailyBar") or {})
            prev = (s.get("prevDailyBar") or {})
            price = trade.get("p")
            pct = None
            if price and prev.get("c"):
                pct = (price / float(prev["c"]) - 1) * 100
            print(
                f"  {sym:6s} last={price} at={trade.get('t')} "
                f"dayVol={daily.get('v')} dayVWAP={daily.get('vw')} "
                f"prevClose={prev.get('c')} pct={None if pct is None else round(pct, 2)}"
            )
    else:
        print(f"  {snaps}")

    qs = urllib.parse.urlencode(
        {"timeframe": "5Min", "limit": 6, "feed": "iex", "adjustment": "raw"}
    )
    status, bars = call(f"{DATA}/v2/stocks/AAPL/bars?{qs}", key, secret)
    print(f"\nrecent 5-min bars AAPL (feed=iex): http {status}")
    if isinstance(bars, dict) and bars.get("bars"):
        for b in bars["bars"]:
            print(f"  {b['t']} o={b['o']} h={b['h']} l={b['l']} c={b['c']} v={b['v']}")
    else:
        print(f"  {bars}")

    status, actives = call(f"{DATA}/v1beta1/screener/stocks/most-actives?by=volume&top=5", key, secret)
    print(f"\nmost-actives screener: http {status} {actives if status != 200 else actives.get('most_actives', actives)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
