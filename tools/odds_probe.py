"""One-time check: does OddsPapi carry PrizePicks NBA props? (~5 requests)"""
import json, os, urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone
KEY = os.environ["ODDSPAPI_KEY"].strip()
BASE = "https://api.oddspapi.io/v4"
def call(path, **p):
    p["apiKey"] = KEY
    with urllib.request.urlopen(urllib.request.Request(f"{BASE}{path}?{urllib.parse.urlencode(p)}", headers={"User-Agent": "sleeperbuild"}), timeout=40) as r:
        return json.loads(r.read().decode())
items = lambda x, k: x if isinstance(x, list) else x.get(k, x.get("data", []))
sports = items(call("/sports"), "sports")
bb = [s for s in sports if "basket" in json.dumps(s).lower()]
print("basketball sports:", json.dumps(bb)[:300])
sid = bb[0].get("sportId", bb[0].get("id"))
tours = items(call("/tournaments", sportId=sid), "tournaments")
nba = [t for t in tours if str(t.get("tournamentName", t.get("name", ""))).strip().upper() == "NBA" or "nba" == str(t.get("tournamentSlug", "")).lower()]
print("NBA tournament:", json.dumps(nba)[:400])
tid = nba[0].get("tournamentId", nba[0].get("id"))
now = datetime.now(timezone.utc)
fx = items(call("/fixtures", sportId=sid, tournamentId=tid, **{"from": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}), "fixtures")
print("fixtures next 2 days:", len(fx), json.dumps(fx[:1])[:500])
f = next((x for x in fx if x.get("hasOdds")), fx[0])
odds = call("/odds", fixtureId=f["fixtureId"], bookmakers="prizepicks")
pp = ((odds.get("bookmakerOdds") or {}).get("prizepicks") or {}).get("markets") or {}
print("prizepicks markets for", f.get("participant1Name"), "vs", f.get("participant2Name"), ":", len(pp))
mids = list(pp.keys())
players = set()
for mid, m in pp.items():
    for oid, o in (m.get("outcomes") or {}).items():
        for plid, leg in (o.get("players") or {}).items():
            players.add(leg.get("playerName"))
print("players with lines:", len(players), sorted(p for p in players if p)[:12])
print("market ids sample:", mids[:15])
sample = next(iter(pp.values()), {})
print("sample market:", json.dumps(sample)[:600])
cat = items(call("/markets"), "markets")
byid = {str(m.get("marketId", m.get("id"))): m for m in cat}
names = {}
for mid in pp:
    m = byid.get(str(mid), {})
    nm = m.get("marketName") or m.get("name")
    names.setdefault(nm, []).append(m.get("handicap"))
for nm, hs in sorted(names.items(), key=lambda x: str(x[0])):
    print("MARKET:", nm, "| lines:", sorted(h for h in hs if h is not None)[:8])
# mainLine flag: how many legs are marked main
mains = sum(1 for m in pp.values() for o in (m.get("outcomes") or {}).values() for l in (o.get("players") or {}).values() if l.get("mainLine"))
print("legs marked mainLine:", mains)
