#!/usr/bin/env python3
"""
How many finished TWAPs never made it into `orders`? (bet #42)

Compares the newest twapHistory dump with twap.db. Read-only, no API calls.

One TWAP = one twapId. It is placed at its earliest state.timestamp and counts
when it has a 'finished' entry. It is missing when `orders` has no row with the
same wallet and the exact same placed_at_ms.

Blind spot: the dump only holds wallets with more than 50 rows in `orders`, so
wallets we missed completely cannot show up here.

    venv/bin/python scripts/measure_twap_misses.py
    venv/bin/python scripts/measure_twap_misses.py --start 2026-10-01 --end 2026-12-21
"""
import argparse
import gzip
import json
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

DUMPS = Path("data/twap_history_dump")
BURST_MS = 10_000
CAP = 2000


def ms(text):
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def finished_twaps(entries):
    """Collapse one wallet's entries to finished TWAPs, oldest first."""
    groups = defaultdict(list)
    for e in entries:
        s = e["state"]
        key = e.get("twapId")
        if key is None:
            key = (s["timestamp"], s["coin"], s["side"], s["sz"])
        groups[key].append(e)
    out = []
    for es in groups.values():
        done = next((e for e in es if e["status"].get("status") == "finished"), None)
        if done:
            s = done["state"]
            out.append({"placed": min(e["state"]["timestamp"] for e in es),
                        "coin": s["coin"], "mins": s["minutes"],
                        "ntl": float(s.get("executedNtl") or 0)})
    return sorted(out, key=lambda x: x["placed"])


def size_group(n):
    for i, (top, name) in enumerate(((1e3, "under $1k"), (1e4, "$1k-10k"),
                                     (1e5, "$10k-100k"), (1e6, "$100k-1M"))):
        if n < top:
            return f"{i} {name}"
    return "4 over $1M"


def length_group(m):
    for i, (top, name) in enumerate(((5, "up to 5 min"), (30, "6-30 min"),
                                     (240, "31 min-4 h"), (1440, "4-24 h"))):
        if m <= top:
            return f"{i} {name}"
    return "4 over 24 h"


def market(coin):
    if ":" in coin:
        return "HIP-3"
    return "spot" if coin.startswith("@") or "/" in coin else "perp"


def table(title, counts, keys=None, strip=False):
    print(f"\n{title:<14} {'finished':>9} {'missing':>8} {'%':>6} {'missing $':>15}")
    for k in keys or sorted(counts):
        n, m, usd = counts[k]
        label = k[2:] if strip else k
        print(f"{label:<14} {n:>9,} {m:>8,} {100 * m / n:>6.1f} {usd:>15,.0f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="/data/twap.db")
    ap.add_argument("--dump", help="default: the newest file in data/twap_history_dump")
    ap.add_argument("--start", default="2026-12-06", help="UTC, included")
    ap.add_argument("--end", default="2026-12-12", help="UTC, not included")
    a = ap.parse_args()
    lo, hi = ms(a.start), ms(a.end)
    dump = Path(a.dump) if a.dump else max(DUMPS.glob("twap_history_*.jsonl.gz"))
    print(f"dump: {dump.name}\nwindow: {a.start} to {a.end} UTC (end not included)")

    print("reading orders, this can take a few minutes...", flush=True)
    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=30)
    stored = Counter(con.execute(
        "SELECT lower(address), placed_at_ms FROM orders "
        "WHERE placed_at_ms >= ? AND placed_at_ms < ?", (lo, hi)))
    con.close()
    print(f"{sum(stored.values()):,} stored orders start in this window")

    groups = {g: defaultdict(lambda: [0, 0, 0.0])
              for g in ("day", "size", "length", "market", "clicking", "wallet")}
    n_wallets = failed = cut_off = 0
    total = missing = 0
    usd_all = usd_missing = 0.0
    with gzip.open(dump, "rt") as fh:
        for line in fh:
            rec = json.loads(line)
            n_wallets += 1
            entries = rec["entries"]
            if entries is None:
                failed += 1
                continue
            addr = rec["address"].lower()
            if (len(entries) >= CAP
                    and min(e["state"]["timestamp"] for e in entries) > lo):
                cut_off += 1
            twaps = finished_twaps(entries)
            for i, t in enumerate(twaps):
                if not lo <= t["placed"] < hi:
                    continue
                key = (addr, t["placed"])
                miss = stored[key] <= 0
                if not miss:
                    stored[key] -= 1
                near = [twaps[j]["placed"] for j in (i - 1, i + 1) if 0 <= j < len(twaps)]
                burst = any(abs(t["placed"] - p) <= BURST_MS for p in near)
                total += 1
                missing += miss
                usd_all += t["ntl"]
                usd_missing += t["ntl"] * miss
                day = datetime.fromtimestamp(t["placed"] / 1000, timezone.utc)
                for g, k in (("day", f"{day:%Y-%m-%d}"), ("size", size_group(t["ntl"])),
                             ("length", length_group(t["mins"])),
                             ("market", market(t["coin"])),
                             ("clicking", "within 10 s" if burst else "on its own"),
                             ("wallet", addr)):
                    c = groups[g][k]
                    c[0] += 1
                    c[1] += miss
                    c[2] += t["ntl"] * miss

    print(f"{n_wallets:,} wallets in the dump, {failed} failed, "
          f"{cut_off} with history starting inside the window")
    if not total:
        print("no finished TWAPs in this window")
        return
    table("day", groups["day"])
    table("size", groups["size"], strip=True)
    table("length", groups["length"], strip=True)
    table("market", groups["market"])
    table("placed", groups["clicking"])

    w = groups["wallet"]
    hit = [k for k in w if w[k][1]]
    rates = [100 * m / n for n, m, _ in w.values()]
    print(f"\nwallets: {len(w):,} with finished TWAPs, {len(hit):,} missing at least one "
          f"({100 * len(hit) / len(w):.0f}%), median wallet {statistics.median(rates):.1f}% missing")
    if hit:
        top = sorted(hit, key=lambda k: -w[k][1])[:10]
        share = 100 * sum(w[k][1] for k in top) / missing
        print(f"the 10 most affected wallets hold {share:.0f}% of all misses:")
        for k in top:
            print(f"  {k}  {w[k][1]:>6,} of {w[k][0]:>6,}  ${w[k][2]:>14,.0f}")

    print(f"\nTOTAL: {missing:,} of {total:,} missing = {100 * missing / total:.2f}%")
    if usd_all:
        print(f"VALUE: ${usd_missing:,.0f} of ${usd_all:,.0f} missing = "
              f"{100 * usd_missing / usd_all:.2f}%")


if __name__ == "__main__":
    main()