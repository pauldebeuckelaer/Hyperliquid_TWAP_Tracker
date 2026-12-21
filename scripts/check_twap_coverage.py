#!/usr/bin/env python3
"""
Which finished TWAPs are missing from the `orders` table?

Asks Hyperliquid (twapHistory) for each wallet's finished TWAPs and looks for
each one in twap.db. Read-only: it never writes to the database.

A TWAP counts as found when an unused `orders` row has the same wallet, coin,
venue, side, size and duration, and was first seen between 5 s before and
180 s after the TWAP started. Each row can only be used once.

    python3 check_twap_coverage.py                              # bet #41
    python3 check_twap_coverage.py --start 2026-12-05T01 --end 2026-12-05T05
    python3 check_twap_coverage.py --list                       # show each missing TWAP
"""
import argparse
import json
import sqlite3
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

API = "https://api.hyperliquid.xyz/info"
WALLETS = [
    "0x939f95036d2e7b6d7419ec072bf9d967352204d2",
    "0x37b81ab9e3ab04b9e3738e4891621205aaa31fd5",
    "0xf02d028ffeddc120a3ec59602a6617303ca55eb3",
    "0xb829fd12a23c88e0f1eb85238799f8fd400a3a81",
]
EARLY_S, LATE_S = 5, 180


def info(body):
    for wait in (5, 10, 20, None):
        try:
            req = urllib.request.Request(
                API, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or wait is None:
                raise
            print(f"rate limited, waiting {wait}s")
            time.sleep(wait)


def parse_utc(text):
    dt = datetime.fromisoformat(text)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def spot_names():
    meta = info({"type": "spotMeta"})
    token = {t["index"]: t["name"] for t in meta["tokens"]}
    return {p["name"]: token[p["tokens"][0]] for p in meta["universe"]}


def api_twaps(wallet, start, end, spots):
    """Finished TWAPs in the window, plus the oldest start time the API returned."""
    history = info({"type": "twapHistory", "user": wallet}) or []
    oldest, out = None, []
    for h in history:
        s = h["state"]
        t = s["timestamp"] / 1000
        oldest = t if oldest is None else min(oldest, t)
        if h["status"].get("status") != "finished" or not start <= t < end:
            continue
        spot = s["coin"] in spots
        out.append({
            "t": t, "symbol": spots.get(s["coin"], s["coin"]),
            "venue": "SPOT" if spot else "PERP",
            "side": "BUY" if s["side"] == "B" else "SELL",
            "size": float(s["sz"]), "mins": int(s["minutes"]),
            "reduce": bool(s.get("reduceOnly")),
        })
    return sorted(out, key=lambda x: x["t"]), oldest


def db_rows(con, wallet, start, end):
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    rows = con.execute(
        "SELECT first_seen_at, symbol, side, size, product_type, duration_minutes "
        "FROM orders WHERE address = ? AND first_seen_at >= ? AND first_seen_at < ? "
        "ORDER BY first_seen_at",
        (wallet, iso(start - EARLY_S), iso(end + LATE_S + 1))).fetchall()
    return [{"t": parse_utc(r[0]).timestamp(), "symbol": r[1], "side": r[2].upper(),
             "size": r[3], "venue": r[4].upper(), "mins": r[5], "used": False} for r in rows]


def same_symbol(a, b, venue):
    # Spot BTC is "UBTC" in the API and may be stored as "BTC".
    return a == b or (venue == "SPOT" and (a == "U" + b or b == "U" + a))


def find(tw, rows):
    for r in rows:
        if (not r["used"] and -EARLY_S <= r["t"] - tw["t"] <= LATE_S
                and r["venue"] == tw["venue"] and r["side"] == tw["side"]
                and r["mins"] == tw["mins"]
                and abs(r["size"] - tw["size"]) <= 0.001 * tw["size"]
                and same_symbol(r["symbol"], tw["symbol"], tw["venue"])):
            r["used"] = True
            return True
    return False


def table(title, counts):
    print(f"\n{title:<12} {'finished':>8} {'found':>6} {'missing':>8} {'%':>6}")
    for key in sorted(counts):
        n, miss = counts[key]
        print(f"{key:<12} {n:>8} {n - miss:>6} {miss:>8} {100 * miss / n:>6.1f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="/data/twap.db")
    ap.add_argument("--start", default="2026-12-06T00", help="UTC, included")
    ap.add_argument("--end", default="2026-12-12T00", help="UTC, not included")
    ap.add_argument("--wallets", nargs="+", default=WALLETS)
    ap.add_argument("--list", action="store_true", help="print every missing TWAP")
    a = ap.parse_args()
    start, end = parse_utc(a.start).timestamp(), parse_utc(a.end).timestamp()

    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=30)
    spots = spot_names()
    by_wallet, by_day = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    missing = []
    print(f"window: {a.start} to {a.end} UTC")
    for w in a.wallets:
        time.sleep(1.5)
        w = w.lower()
        twaps, oldest = api_twaps(w, start, end, spots)
        if oldest is not None and oldest > start:
            print(f"WARNING {w[:8]}: API history only goes back to "
                  f"{datetime.fromtimestamp(oldest, timezone.utc):%Y-%m-%d %H:%M}")
        rows = db_rows(con, w, start, end)
        for tw in twaps:
            miss = not find(tw, rows)
            day = f"{datetime.fromtimestamp(tw['t'], timezone.utc):%Y-%m-%d}"
            for counts, key in ((by_wallet, w[:8]), (by_day, day)):
                counts[key][0] += 1
                counts[key][1] += miss
            if miss:
                missing.append((tw["t"], w[:8], tw))
    con.close()

    total = sum(n for n, _ in by_wallet.values())
    if not total:
        print("no finished TWAPs in this window")
        return
    table("wallet", by_wallet)
    table("day", by_day)
    print(f"\nTOTAL: {len(missing)} of {total} missing = {100 * len(missing) / total:.1f}%")
    if a.list:
        print("\nmissing (UTC start):")
        for t, w, tw in sorted(missing, key=lambda x: x[0]):
            print(f"{datetime.fromtimestamp(t, timezone.utc):%m-%d %H:%M:%S}  {w}  "
                  f"{tw['side']:<4} {tw['size']:>12,.2f} {tw['symbol']:<8} {tw['venue']} "
                  f"{tw['mins']:>4}min{'  reduce-only' if tw['reduce'] else ''}")


if __name__ == "__main__":
    main()