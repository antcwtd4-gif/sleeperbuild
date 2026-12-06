"""One-time check: how does OddsPapi mark PrizePicks goblin / standard / demon NFL lines? (~3 requests)"""
import json, os, urllib.request, urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
KEY = os.environ["ODDSPAPI_KEY"].strip()
BASE = "https://api.oddspapi.io/v4"
def call(path, **p):
    p["apiKey"] = KEY
    with urllib.request.urlopen(urllib.request.Request(f"{BASE}{path}?{urllib.parse.urlencode(p)}", headers={"User-Agent": "sleeperbuild"}), timeout=40) as r:
        return json.loads(r.read().decode())
items = lambda x, k: x if isinstance(x, list) else x.get(k, x.get("data", []))
now = datetime.now(timezone.utc)
fx = items(call("/fixtures", sportId=14, tournamentId=31, **{"from": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")}), "fixtures")
f = next((x for x in fx if x.get("hasOdds")), fx[0])
print("game:", f.get("participant1Name"), "vs", f.get("participant2Name"), f.get("startTime"))
odds = call("/odds", fixtureId=f["fixtureId"], bookmakers="prizepicks")
book = (odds.get("bookmakerOdds") or {}).get("prizepicks") or {}
print("bookmaker keys:", list(book.keys()))
pp = book.get("markets") or {}
cat = {str(m.get("marketId", m.get("id"))): m for m in items(call("/markets"), "markets")}
legs = defaultdict(list)   # (player, market name) -> [(line, outcome name, leg)]
for mid, m in pp.items():
    info = cat.get(str(mid), {})
    outs = {str(o.get("outcomeId", o.get("id"))): o.get("outcomeName") or o.get("name") for o in info.get("outcomes") or []}
    for oid, o in (m.get("outcomes") or {}).items():
        for plid, leg in (o.get("players") or {}).items():
            legs[(leg.get("playerName"), info.get("marketName") or info.get("name"))].append((info.get("handicap"), outs.get(str(oid)), leg))
print("market-level keys:", sorted({k for m in pp.values() for k in m.keys()}))
print("leg keys:", sorted({k for v in legs.values() for _, _, l in v for k in l.keys()}))
import re
for (name, mk), v in sorted(legs.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
    over = [(h, l) for h, side, l in v if str(side).lower().startswith("over") or side is None]
    act = [(h, re.search(r"projections=(\d+)", l.get("betslip") or "") and re.search(r"projections=(\d+)", l["betslip"]).group(1)) for h, l in over if l.get("active")]
    projs = sorted({str(re.search(r"projections=(\d+)", l.get("betslip") or "x=0").group(0)) for h, l in over})
    newest = sorted(over, key=lambda x: x[1].get("bookmakerChangedAt") or "")[-3:]
    print(f"{name} | {mk} | ACTIVE {act} | {len(over)} lines, {len(projs)} projection ids | newest {[ (h, l.get('active'), (l.get('bookmakerChangedAt') or '')[5:16]) for h, l in newest]}")
