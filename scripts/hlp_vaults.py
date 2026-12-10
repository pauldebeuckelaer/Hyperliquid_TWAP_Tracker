import json, urllib.request
from collections import Counter
from datetime import datetime, timezone

URL = "https://api.hyperliquid.xyz/info"
def post(body):
    req = urllib.request.Request(URL, json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req))

def ts(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).strftime("%Y-%m-%d %H:%M") if ms else "-"

CUTOFF = int(datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc).timestamp() * 1000)
HLP = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"

kids = post({"type": "vaultDetails", "vaultAddress": HLP})["relationship"]["data"]["childAddresses"]
for a in kids:
    name = post({"type": "vaultDetails", "vaultAddress": a})["name"]
    fills = post({"type": "userFills", "user": a})
    recent = [f for f in fills if f["time"] >= CUTOFF]
    oldest = min((f["time"] for f in fills), default=None)
    print(f"\n{name}  {a}")
    print(f"  fills={len(fills)}  oldest={ts(oldest)} UTC")
    print(f"  all coins: {Counter(f['coin'] for f in fills).most_common(15)}")
    print(f"  since FOMC (Dec 9 19:00 UTC): {len(recent)} fills")
    if recent:
        by = Counter((f["coin"], f["side"]) for f in recent)
        print(f"    {by.most_common(10)}")
        print(f"    first {ts(min(f['time'] for f in recent))}, last {ts(max(f['time'] for f in recent))}")