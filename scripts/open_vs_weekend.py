#!/usr/bin/env python3
"""
Frozen bet (Nov 30 2026): Paul predicts median BTC volume 09:30-09:35 ET on
weekdays is ~5x the same window on Saturdays.

Reads tape_prints (read-only), buckets BTC notional per minute, converts to
New York time (DST-aware), and compares weekdays vs Saturdays at the same
clock minutes. Days whose 09:15-09:45 ET window overlaps a tape_gaps row are
dropped. US market holidays are dropped from the weekday set.

Usage:
  python3 open_vs_weekend.py [path/to/twap.db]
"""
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, date, timezone
from statistics import median
from zoneinfo import ZoneInfo

DB = sys.argv[1] if len(sys.argv) > 1 else \
    "/home/paul/bots/Hyperliquid_TWAP_Analyzer/data/twap.db"
COIN = "BTC"
NY = ZoneInfo("America/New_York")

# NYSE full-day closures inside the tape's lifetime (tape starts Sep 4 2026)
HOLIDAYS = {date(2026, 9, 7), date(2026, 11, 26)}

WIN_START, WIN_END = (9, 15), (9, 45)          # minutes printed in the profile
BET_START, BET_END = (9, 30), (9, 35)          # the frozen-bet window

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)

# 1) per-minute notional for BTC, ONLY inside each day's 09:15-09:45 ET window
#    (uses idx_tape_coin_ts; ~2% of rows instead of the full tape)
from datetime import timedelta
lo, hi = con.execute(
    "SELECT MIN(ts), MAX(ts) FROM tape_prints WHERE coin = ?", (COIN,)
).fetchone()
first = datetime.fromtimestamp(lo / 1000, tz=timezone.utc).astimezone(NY).date()
last = datetime.fromtimestamp(hi / 1000, tz=timezone.utc).astimezone(NY).date()

rows = []
day = first
while day <= last:
    s = int(datetime(day.year, day.month, day.day, *WIN_START, tzinfo=NY).timestamp() * 1000)
    e = int(datetime(day.year, day.month, day.day, *WIN_END, tzinfo=NY).timestamp() * 1000)
    rows += con.execute(
        """SELECT ts / 60000 AS m, SUM(notional), COUNT(*)
           FROM tape_prints WHERE coin = ? AND ts >= ? AND ts < ?
           GROUP BY m""",
        (COIN, s, e),
    ).fetchall()
    day += timedelta(days=1)

# 2) gaps, to drop contaminated days
gaps = con.execute("SELECT * FROM tape_gaps").fetchall()
gap_cols = [d[0] for d in con.execute("SELECT * FROM tape_gaps LIMIT 0").description]
con.close()

def gap_bounds(g):
    d = dict(zip(gap_cols, g))
    s = d.get("start_ts") or d.get("gap_start") or d.get("start")
    e = d.get("end_ts") or d.get("gap_end") or d.get("end")
    return s, e

gap_list = [gap_bounds(g) for g in gaps]
if gap_list and gap_list[0][0] is None:
    print("WARNING: could not read tape_gaps columns", gap_cols,
          "- gap filter disabled")
    gap_list = []

# 3) bucket by (NY date, NY hh:mm)
vol = defaultdict(dict)          # day -> {(h, m): notional}
for m, notional, n in rows:
    t = datetime.fromtimestamp(m * 60, tz=timezone.utc).astimezone(NY)
    hm = (t.hour, t.minute)
    if WIN_START <= hm < WIN_END:
        vol[t.date()][hm] = notional or 0.0

def window_ms(day):
    s = datetime(day.year, day.month, day.day, *WIN_START, tzinfo=NY)
    e = datetime(day.year, day.month, day.day, *WIN_END, tzinfo=NY)
    return int(s.timestamp() * 1000), int(e.timestamp() * 1000)

def has_gap(day):
    s, e = window_ms(day)
    return any(gs is not None and ge is not None and gs < e and ge > s
               for gs, ge in gap_list)

weekdays, saturdays, dropped = [], [], []
for day in sorted(vol):
    if has_gap(day):
        dropped.append((day, "gap"))
        continue
    wd = day.weekday()
    if wd < 5:
        if day in HOLIDAYS:
            dropped.append((day, "holiday"))
            continue
        weekdays.append(day)
    elif wd == 5:
        saturdays.append(day)

minutes = sorted({hm for d in vol for hm in vol[d]})

def med(days, hm):
    vals = [vol[d].get(hm, 0.0) for d in days]
    return median(vals) if vals else float("nan")

print(f"Coin {COIN} | weekdays n={len(weekdays)} | saturdays n={len(saturdays)}"
      f" | dropped {len(dropped)}: {dropped}\n")
print(f"{'ET':>6} {'weekday med $':>15} {'saturday med $':>15} {'ratio':>7}")
for hm in minutes:
    w, s = med(weekdays, hm), med(saturdays, hm)
    r = w / s if s else float("inf")
    flag = "  <-- bet window" if BET_START <= hm < BET_END else ""
    print(f"{hm[0]:02d}:{hm[1]:02d} {w:15,.0f} {s:15,.0f} {r:7.2f}{flag}")

def window_sum(day):
    return sum(v for hm, v in vol[day].items() if BET_START <= hm < BET_END)

w_med = median(window_sum(d) for d in weekdays)
s_med = median(window_sum(d) for d in saturdays)
print(f"\nBET 09:30-09:35 ET  weekday median ${w_med:,.0f}  "
      f"saturday median ${s_med:,.0f}  RATIO {w_med / s_med:.2f}x  "
      f"(Paul's frozen bet: 5x)")

# peak-minute distribution on weekdays (feeds measurement 1 later)
peaks = defaultdict(int)
for d in weekdays:
    if vol[d]:
        peaks[max(vol[d], key=vol[d].get)] += 1
print("\nWeekday peak minute (09:15-09:45 ET):")
for hm in sorted(peaks):
    print(f"  {hm[0]:02d}:{hm[1]:02d}  {'#' * peaks[hm]} {peaks[hm]}")