#!/usr/bin/env python3
"""
add_missed_twaps.py — add TWAPs that Hyperliquid ran but `orders` never got.

Why: Hypurrscan marks some running TWAPs as ended right after placement. The
tracker only stores orders it sees as active, so those never reach `orders`.
The nightly twapHistory dump does have them. No API calls.

DRY RUN BY DEFAULT: without --write the database is opened read-only.

What gets added: TWAPs from the dump that
  - ended on chain (finished / terminated / error / stopped),
  - traded something (executedSz > 0),
  - were placed after the capture cutoff (last row without placed_at_ms; never
    before 2026-10-01), so older rows can't be added twice,
  - were placed more than 25 h ago: they have left Hypurrscan's 24 h list, so
    the tracker can't insert the same order later,
  - have no row in `orders` yet: not by twap_id, not by (address, placed_at_ms).

How to recognise added rows: order_hash = 'twap:<twapId>', end_source =
'twapHistory'. Undo everything:  DELETE FROM orders WHERE order_hash LIKE 'twap:%'
first_seen_at is the placement time, NOT when we saw it: leave these rows out
of any backtest that pretends to be live. `events` and `snapshots` stay as is.

symbol / product_type / asset_id are learned from orders we do have, so names
match the tracker's own. A coin we never stored is skipped and listed.

    venv/bin/python scripts/add_missed_twaps.py                     # dry run
    venv/bin/python scripts/add_missed_twaps.py --limit 5 --write   # oldest 5
    venv/bin/python scripts/add_missed_twaps.py --write             # all
"""
import argparse
import gzip
import json
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

DUMPS = Path("data/twap_history_dump")
TERMINAL = {"finished", "terminated", "error", "stopped"}
SIDE = {"B": "BUY", "A": "SELL"}
FLOOR_MS = int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
SETTLE_MS = 25 * 3600 * 1000
BATCH = 200

INSERT = """
INSERT OR IGNORE INTO orders (
    order_hash, address, symbol, side, size, product_type, duration_minutes,
    status, first_seen_at, last_seen_at, completed_at, canceled_at, asset_id,
    placed_at_ms, end_source, chain_status, executed_sz, executed_ntl,
    chain_end_s, twap_id
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'twapHistory', ?, ?, ?, ?, ?)"""


def iso(seconds):
    """Same format as the tracker: UTC without an offset."""
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


def cutoff_ms(con):
    cut = con.execute(
        "SELECT MAX(first_seen_at) FROM orders WHERE placed_at_ms IS NULL").fetchone()[0]
    if not cut:
        return FLOOR_MS
    dt = datetime.fromisoformat(cut)
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return max(FLOOR_MS, int(dt.timestamp() * 1000) + 1)


def ended_orders(entries):
    """Same collapse rules as verify_twap_dryrun.py; ended orders only."""
    groups = defaultdict(list)
    for e in entries:
        if e.get("twapId") is not None:
            groups[e["twapId"]].append(e)
    for tid, es in groups.items():
        done = [e for e in es if e["status"]["status"] in TERMINAL]
        if not done:
            continue
        best = max(done, key=lambda e: e["time"])
        s = best["state"]
        yield dict(twap_id=tid, placed=min(e["state"]["timestamp"] for e in es),
                   coin=s["coin"], side=SIDE.get(s["side"], s["side"]),
                   size=float(s["sz"]), mins=int(s["minutes"] or 0),
                   chain=best["status"]["status"], end_s=int(best["time"]),
                   ex_sz=float(s.get("executedSz") or 0),
                   ex_ntl=float(s.get("executedNtl") or 0))


def collect(con, dumps, lo, hi):
    by_key, known_ids = defaultdict(list), {}
    for addr, placed, tid, symbol, ptype, asset in con.execute(
            "SELECT lower(address), placed_at_ms, twap_id, symbol, product_type, asset_id "
            "FROM orders WHERE placed_at_ms >= ?", (lo,)):
        by_key[(addr, placed)].append(tid)
        if tid is not None:
            known_ids[tid] = (symbol, ptype, asset)

    names, missed, seen, n = defaultdict(Counter), [], set(), Counter()
    for dump in dumps:
        with gzip.open(dump, "rt") as fh:
            for line in fh:
                rec = json.loads(line)
                if rec["entries"] is None:
                    n["failed wallets"] += 1
                    continue
                addr = rec["address"].lower()
                left = defaultdict(list)
                for o in ended_orders(rec["entries"]):
                    if o["twap_id"] in known_ids:
                        names[o["coin"]][known_ids[o["twap_id"]]] += 1
                    elif lo <= o["placed"] < hi and o["twap_id"] not in seen:
                        seen.add(o["twap_id"])
                        left[o["placed"]].append(o)
                for placed, group in left.items():
                    # rows at this moment that are not tied to a twapId yet
                    loose = sum(t is None for t in by_key.get((addr, placed), ()))
                    if loose >= len(group):
                        n["already stored, not verified yet"] += len(group)
                    elif loose:
                        n["skipped: unclear which one is missing"] += len(group)
                    else:
                        for o in group:
                            if o["ex_sz"] <= 0:
                                n["skipped: never traded"] += 1
                            else:
                                missed.append(dict(o, addr=addr))

    add, unknown, mixed = [], Counter(), {}
    for o in missed:
        if o["coin"] not in names:
            unknown[o["coin"]] += 1
            continue
        c = names[o["coin"]]
        if len({k[:2] for k in c}) > 1:
            mixed[o["coin"]] = c
        o["symbol"], o["ptype"], o["asset"] = c.most_common(1)[0][0]
        add.append(o)
    add.sort(key=lambda o: (o["placed"], o["twap_id"]))
    return add, n, unknown, mixed


def row(o):
    end = iso(o["end_s"])
    finished = o["chain"] == "finished"
    return (f"twap:{o['twap_id']}", o["addr"], o["symbol"], o["side"], o["size"],
            o["ptype"], o["mins"], "completed" if finished else "canceled",
            iso(o["placed"] / 1000), end, end if finished else None,
            None if finished else end, o["asset"], o["placed"], o["chain"],
            o["ex_sz"], o["ex_ntl"], o["end_s"], o["twap_id"])


def report(add, n, unknown, mixed):
    def line(label, xs):
        print(f"  {label:<14} {len(xs):>7,}  ${sum(o['ex_ntl'] for o in xs):>16,.0f}")

    for title, key in (("month", lambda o: iso(o["placed"] / 1000)[:7]),
                       ("ended as", lambda o: o["chain"]),
                       ("market", lambda o: "HIP-3" if ":" in o["coin"] else o["ptype"])):
        print(f"\nby {title}")
        groups = defaultdict(list)
        for o in add:
            groups[key(o)].append(o)
        for k in sorted(groups):
            line(k, groups[k])
    print("\nother:")
    for k, v in sorted(n.items()):
        print(f"  {k}: {v:,}")
    if unknown:
        print(f"  skipped: coin never stored: {sum(unknown.values()):,} "
              f"({', '.join(f'{k} {v}' for k, v in unknown.most_common(8))})")
    for coin, c in sorted(mixed.items())[:8]:
        print(f"  CHECK {coin} has several names: "
              + ", ".join(f"{k[0]}/{k[1]} x{v}" for k, v in c.most_common(3)))
    print("\n5 largest to add:")
    for o in sorted(add, key=lambda o: -o["ex_ntl"])[:5]:
        print(f"  {iso(o['placed'] / 1000)[5:19]}  {o['addr'][:8]}  {o['side']:<4} "
              f"{o['size']:>14,.2f} {o['symbol']:<10} {o['ptype']} {o['mins']:>5}min "
              f"{o['chain']:<10} ${o['ex_ntl']:>13,.0f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="/data/twap.db")
    ap.add_argument("--dump", nargs="+", help="default: the newest dump")
    ap.add_argument("--limit", type=int, help="only the oldest N")
    ap.add_argument("--write", action="store_true", help="really add the rows")
    a = ap.parse_args()

    dumps = ([Path(d) for d in a.dump] if a.dump
             else [max(DUMPS.glob("twap_history_*.jsonl.gz"))])
    con = sqlite3.connect(f"file:{a.db}?mode={'rw' if a.write else 'ro'}",
                          uri=True, timeout=30)
    print("WRITE" if a.write else "DRY RUN, nothing is written", f" db={a.db}")
    print("dumps:", ", ".join(d.name for d in dumps))
    print("reading orders, this can take a few minutes...", flush=True)
    lo, hi = cutoff_ms(con), int(time.time() * 1000) - SETTLE_MS
    print(f"placed from {iso(lo / 1000)[:19]} to {iso(hi / 1000)[:19]} UTC")

    add, n, unknown, mixed = collect(con, dumps, lo, hi)
    if a.limit is not None:
        add = add[:a.limit]
    report(add, n, unknown, mixed)
    usd = sum(o["ex_ntl"] for o in add)

    if not a.write:
        con.close()
        print(f"\nTOTAL: would add {len(add):,} TWAPs, ${usd:,.0f} traded. Nothing written.")
        return
    added = 0
    for i in range(0, len(add), BATCH):       # short transactions: the bots write too
        with con:
            for o in add[i:i + BATCH]:
                added += con.execute(INSERT, row(o)).rowcount
        time.sleep(0.05)
    con.close()
    print(f"\nTOTAL: added {added:,} of {len(add):,} TWAPs, ${usd:,.0f} traded.")


if __name__ == "__main__":
    main()