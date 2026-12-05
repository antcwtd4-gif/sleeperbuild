"""
nba_data.py
Builds nba.js (window.NBA_DATA) for CrazyBuild's NBA side, from ESPN's free
NBA data: the daily schedule, every game's box score, and the injury list.

It uses the same shape as data.js (the NFL side), so the site's board, charts,
slip builder and tracking work the same way. The one twist: NFL games are
grouped by week, NBA games by day. Each game's "week" here is a day number
(day 1 = Oct 1), and a team plays at most once a day, so (team, day) works
exactly like (team, week) does for football.

Box scores of finished games never change, so they're kept in nba_cache.json
and only new games are downloaded on each run.
"""

import json
import os
import re
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ET = ZoneInfo("America/New_York")
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "nba_cache.json")
GAMES_KEPT = 15          # recent games kept per player (more than NFL: they play 3-4 a week)
DAYS_AHEAD = 7           # schedule shown this far ahead

# Our stat names = PrizePicks' names, so lines and screenshots match up
STATS = ["Points", "Rebounds", "Assists", "3-PT Made", "Pts+Rebs+Asts", "Pts+Rebs", "Pts+Asts",
         "Rebs+Asts", "Blks+Stls", "Steals", "Blocked Shots", "Turnovers"]


def season_start(today):
    """Day 1 of the day count: Oct 1 of the season's first year."""
    year = today.year if today.month >= 8 else today.year - 1
    return date(year, 10, 1)


def get_json(url, tries=3):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (CrazyBuild)"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 + attempt * 3)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def et_parts(iso):
    """ESPN's UTC time -> (ET day 'YYYY-MM-DD', ET time 'HH:MM')."""
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ET)
    return t.strftime("%Y-%m-%d"), t.strftime("%H:%M")


def pos_group(abbr):
    a = (abbr or "").upper()
    if a.startswith("C"):
        return "C"
    if a in ("F", "SF", "PF", "F-C", "F-G"):
        return "F"
    return "G" if a else "F"


# ---------------------------------------------------------------------------
# 1. Schedule: every regular-season game, by ET day
# ---------------------------------------------------------------------------
def read_day(d):
    data = get_json(f"{ESPN}/scoreboard?dates={d.strftime('%Y%m%d')}&limit=50")
    games = []
    for ev in data.get("events") or []:
        season = ev.get("season") or {}
        if season.get("type") not in (2, 3, 5, None):     # 2 regular, 3 playoffs, 5 play-in; skip preseason
            continue
        comp = (ev.get("competitions") or [{}])[0]
        teams = {c.get("homeAway"): c for c in comp.get("competitors") or []}
        if "home" not in teams or "away" not in teams:
            continue
        st = (ev.get("status") or {}).get("type") or {}
        day, tm = et_parts(ev.get("date") or comp.get("date"))
        g = {"id": ev.get("id"), "start": ev.get("date"), "day": day, "time": tm,
             "home": teams["home"]["team"]["abbreviation"], "away": teams["away"]["team"]["abbreviation"],
             "state": st.get("state"), "done": bool(st.get("completed"))}
        if g["done"]:
            g["hs"], g["as"] = int(num(teams["home"].get("score"))), int(num(teams["away"].get("score")))
        odds = (comp.get("odds") or [None])[0]
        if odds:
            g["odds"] = read_odds(odds, g["home"], g["away"])
        games.append(g)
    return games


def read_odds(o, home, away):
    """ESPN odds -> the same fields the NFL side uses (spread + = home favored)."""
    out = {"total": o.get("overUnder")}
    m = re.match(r"([A-Z]+)\s+(-?\d+(\.\d+)?)", o.get("details") or "")
    if m:
        fav, pts = m.group(1), abs(float(m.group(2)))
        out["spread"] = pts if fav == home else -pts if fav == away else None
    ho, ao = o.get("homeTeamOdds") or {}, o.get("awayTeamOdds") or {}
    out["homeML"], out["awayML"] = ho.get("moneyLine"), ao.get("moneyLine")
    return out


def schedule(cache, today):
    """Re-read recent and upcoming days; older days come from the cache."""
    start = season_start(today)
    days = cache.setdefault("days", {})
    want = []
    d = start
    while d <= today + timedelta(days=DAYS_AHEAD):
        key = d.isoformat()
        fresh_needed = d >= today - timedelta(days=2) or key not in days
        if fresh_needed:
            want.append(d)
        d += timedelta(days=1)
    with ThreadPoolExecutor(8) as ex:
        for d, games in zip(want, ex.map(lambda x: _safe(read_day, x), want)):
            if games is not None:
                days[d.isoformat()] = games
    games = [g for k in sorted(days) for g in days[k]]
    # ESPN files games under their US date; one game can show up on two days near midnight
    seen, out = set(), []
    for g in games:
        if g["id"] not in seen:
            seen.add(g["id"])
            out.append(g)
    return out


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception as err:
        print(f"  {fn.__name__}{a} didn't work ({err})")
        return None


# ---------------------------------------------------------------------------
# 2. Box scores
# ---------------------------------------------------------------------------
def read_box(game_id):
    data = get_json(f"{ESPN}/summary?event={game_id}")
    rows = []
    for team in (data.get("boxscore") or {}).get("players") or []:
        abbr = (team.get("team") or {}).get("abbreviation")
        for st in team.get("statistics") or []:
            keys = st.get("keys") or []
            for a in st.get("athletes") or []:
                if a.get("didNotPlay") or not a.get("stats"):
                    continue
                v = dict(zip(keys, a["stats"]))
                made3 = (v.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted") or "0-0").split("-")
                fg = (v.get("fieldGoalsMade-fieldGoalsAttempted") or "0-0").split("-")
                ft = (v.get("freeThrowsMade-freeThrowsAttempted") or "0-0").split("-")
                ath = a.get("athlete") or {}
                rows.append({
                    "id": ath.get("id"), "name": ath.get("displayName"), "team": abbr,
                    "pos": (ath.get("position") or {}).get("abbreviation"), "jersey": ath.get("jersey"),
                    "start": 1 if a.get("starter") else 0,
                    "min": int(num(v.get("minutes"))), "pts": int(num(v.get("points"))),
                    "reb": int(num(v.get("rebounds"))), "ast": int(num(v.get("assists"))),
                    "stl": int(num(v.get("steals"))), "blk": int(num(v.get("blocks"))),
                    "to": int(num(v.get("turnovers"))), "pm": int(num(v.get("plusMinus"))),
                    "3m": int(num(made3[0])), "3a": int(num(made3[-1])),
                    "fga": int(num(fg[-1])), "fgm": int(num(fg[0])), "fta": int(num(ft[-1])),
                    "oreb": int(num(v.get("offensiveRebounds"))),
                })
    return rows


def box_scores(cache, games):
    boxes = cache.setdefault("boxes", {})
    need = [g["id"] for g in games if g["done"] and g["id"] not in boxes]
    print(f"  {len(boxes)} box scores saved, {len(need)} new to download")
    with ThreadPoolExecutor(8) as ex:
        for gid, rows in zip(need, ex.map(lambda x: _safe(read_box, x), need)):
            if rows:
                boxes[gid] = rows
    return boxes


def stat_line(r):
    p, rb, a, s, b = r["pts"], r["reb"], r["ast"], r["stl"], r["blk"]
    return {"Points": p, "Rebounds": rb, "Assists": a, "3-PT Made": r["3m"],
            "Pts+Rebs+Asts": p + rb + a, "Pts+Rebs": p + rb, "Pts+Asts": p + a, "Rebs+Asts": rb + a,
            "Blks+Stls": b + s, "Steals": s, "Blocked Shots": b, "Turnovers": r["to"]}


# ---------------------------------------------------------------------------
# 3. Injuries
# ---------------------------------------------------------------------------
def injuries(players, team_injuries):
    try:
        data = get_json(f"{ESPN}/injuries")
    except Exception as err:
        print(f"  injuries didn't work ({err})")
        return
    by_id = {p["espn"]: p for p in players.values()}
    now = datetime.now(timezone.utc)
    tagged = 0
    order = {"Out": 0, "Doubtful": 1, "Questionable": 2, "Day-To-Day": 3}
    for team in data.get("injuries") or []:
        for i in team.get("injuries") or []:
            a = i.get("athlete") or {}
            m = re.search(r"/id/(\d+)", json.dumps(a.get("links") or []))
            p = by_id.get(m.group(1)) if m else None
            status = (i.get("status") or "").strip()
            if not p or not status:
                continue
            try:
                age = (now - datetime.fromisoformat(str(i.get("date", "")).replace("Z", "+00:00"))).days
            except Exception:
                age = 99
            what = ((i.get("details") or {}).get("type") or "").strip()
            if not what:
                mm = re.search(r"\(([^)]+)\)", i.get("shortComment") or "")
                what = mm.group(1).capitalize() if mm else ""
            if status.lower() == "active":
                if age <= 5 and i.get("shortComment"):
                    p["note"] = {"t": i["shortComment"][:240], "d": str(i.get("date", ""))[:10], "s": "Active"}
                continue
            p["injury"] = f"{status} ({what})" if what else status
            if i.get("shortComment") and age <= 7:
                p["note"] = {"t": i["shortComment"][:240], "d": str(i.get("date", ""))[:10], "s": status}
            team_injuries[p["team"]].append({"name": p["name"], "pos": p["pos"], "status": status,
                                             "practice": "", "injury": what})
            tagged += 1
    for t in team_injuries:
        team_injuries[t].sort(key=lambda x: order.get(x["status"], 4))
    print(f"  {tagged} players on the injury list")


# ---------------------------------------------------------------------------
# 4. News for the Hub (ESPN NBA news API)
# ---------------------------------------------------------------------------
def nba_news():
    try:
        data = get_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/news?limit=40")
    except Exception as err:
        print(f"  news didn't work ({err})")
        return []
    out = []
    for a in data.get("articles") or []:
        link = ((a.get("links") or {}).get("web") or {}).get("href")
        if not link or not a.get("headline"):
            continue
        img = next((x.get("url") for x in a.get("images") or [] if x.get("url")), "")
        try:
            d = datetime.fromisoformat(str(a.get("published")).replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            d = ""
        out.append({"t": a["headline"], "u": link, "s": "ESPN", "d": d, "x": (a.get("description") or "")[:160], **({"i": img} if img else {})})
    print(f"  {len(out)} NBA stories")
    return out


NBA_FANTASY_FEEDS = [("RotoWire", "https://www.rotowire.com/rss/news.php?sport=NBA"),
                     ("Razzball", "https://basketball.razzball.com/feed")]


def nba_fantasy_news():
    """Fantasy basketball headlines (the same feed reader the NFL side uses)."""
    try:
        from update_data import read_feed
    except Exception as err:
        print(f"  fantasy feeds unavailable ({err})")
        return []
    seen, items, per = set(), [], defaultdict(int)
    for source, url in NBA_FANTASY_FEEDS:
        try:
            got = read_feed(source, url)
        except Exception as err:
            print(f"  fantasy: {source} didn't work ({err})")
            continue
        for it in got:
            if source == "ESPN Fantasy" and re.search(r"\b(nfl|football|quarterback|wide receiver|running back|tight end|qb|wr|rb|te)\b", it["t"] + " " + it.get("x", ""), re.I):
                continue                                   # ESPN's feed mixes in football
            key = re.sub(r"\W+", "", it["t"].lower())[:60]
            if key in seen or per[source] >= 12:
                continue
            seen.add(key); per[source] += 1
            items.append(it)
    items.sort(key=lambda x: x["d"], reverse=True)
    print(f"  {len(items)} fantasy basketball stories")
    return items[:30]


# ---------------------------------------------------------------------------
# 5. PrizePicks lines (OddsPapi). Shares the monthly request count with the
#    NFL side (prizepicks_cache.json), so both stay under the plan together.
# ---------------------------------------------------------------------------
ODDS = "https://api.oddspapi.io/v4"
NBA_SPORT, NBA_TOURNAMENT = 11, 132
MONTHLY_BUDGET = 4500                    # same cap as the NFL side (plan: ~5,000)
NBA_PULLS_AT_HOURS = [30, 12, 6, 4, 3, 2, 1.5, 1, 0.5]   # each game's lines, this many hours before tip-off
# The extra close-to-tip checks (lines move most on late injury news) only run
# while the month's requests are on pace, so the NFL side never runs short.
NBA_EXTRA_PULLS = {4, 2, 1, 0.5}
PP_AT = {}                               # prop -> when its line was last checked (epoch seconds)
PP_NBA = [                               # OddsPapi market name -> our stat (order matters: combos first)
    (r"points \+ assists \+ rebounds|points \+ rebounds \+ assists", "Pts+Rebs+Asts"),
    (r"points \+ rebounds", "Pts+Rebs"),
    (r"points \+ assists", "Pts+Asts"),
    (r"assists \+ rebounds|rebounds \+ assists", "Rebs+Asts"),
    (r"steals \+ blocks|blocks \+ steals", "Blks+Stls"),
    (r"3 point fg|three point|3-pt", "3-PT Made"),
    (r"player points", "Points"), (r"player rebounds", "Rebounds"), (r"player assists", "Assists"),
    (r"player steals", "Steals"), (r"player blocks", "Blocked Shots"), (r"player turnovers", "Turnovers"),
]


def _pp_stat(name):
    n = (name or "").lower()
    if "quarter" in n or "half" in n:
        return None                      # 1st-quarter props aren't on the board
    return next((st for pat, st in PP_NBA if re.search(pat, n)), None)


def _key_name(n):
    n = n or ""
    if "," in n:
        last, first = n.split(",", 1)
        n = f"{first.strip()} {last.strip()}"
    n = re.sub(r"[.'’]", "", n.lower())
    return re.sub(r"\s+(jr|sr|ii|iii|iv)$", "", n).strip()


def _pick_standard(vals, player, stat):
    """Goblin / standard / demon: the standard sits closest to his last-10 average."""
    vals = sorted(set(v for v in vals if v is not None))
    if len(vals) <= 1:
        return vals[0] if vals else None
    nums = [g.get(stat) for g in (player or {}).get("games", [])[:10] if isinstance(g.get(stat), (int, float))]
    if len(nums) >= 3:
        avg = sum(nums) / len(nums)
        return min(vals, key=lambda v: (abs(v - avg), v))
    return vals[len(vals) // 2]


PP_ALTS = {}


def prizepicks_nba(players, dnum):
    key = os.environ.get("ODDSPAPI_KEY", "").strip()
    if not key:
        try:
            key = open(os.path.join(HERE, "oddspapi_key.txt")).read().strip()
        except Exception:
            key = ""
    if not key:
        return {}, {}, "", ""
    shared_path = os.path.join(HERE, "prizepicks_cache.json")
    try:
        shared = json.load(open(shared_path, encoding="utf-8"))
    except Exception:
        shared = {}
    month = datetime.now().strftime("%Y-%m")
    shared.setdefault("usage", {})
    path = os.path.join(HERE, "nba_odds_cache.json")
    try:
        c = json.load(open(path, encoding="utf-8"))
    except Exception:
        c = {}
    c.setdefault("fixtures", {"at": 0, "list": []})
    c.setdefault("lines", {})
    c.setdefault("markets", {"at": 0, "map": {}})
    made = 0

    def call(p, **params):
        nonlocal made
        if shared["usage"].get(month, 0) >= MONTHLY_BUDGET:
            raise RuntimeError("monthly budget reached")
        params["apiKey"] = key
        url = f"{ODDS}{p}?{urllib.parse.urlencode(params)}"
        shared["usage"][month] = shared["usage"].get(month, 0) + 1
        made += 1
        time.sleep(1.2)
        req = urllib.request.Request(url, headers={"User-Agent": "sleeperbuild"})
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read().decode("utf-8"))

    now = time.time()
    note = ""
    try:
        mmap = (shared.get("markets") or {}).get("map") or c["markets"]["map"]
        if not mmap or not any(_pp_stat(m.get("name")) for m in mmap.values()):     # the NFL side keeps the full catalog
            cat = call("/markets")
            items = cat if isinstance(cat, list) else cat.get("markets", cat.get("data", []))
            mmap = {}
            for m in items or []:
                outs = {str(o.get("outcomeId", o.get("id"))): (o.get("outcomeName") or o.get("name") or "") for o in (m.get("outcomes") or [])}
                mmap[str(m.get("marketId", m.get("id", "")))] = {"name": m.get("marketName") or m.get("name") or "", "line": m.get("handicap"), "outcomes": outs}
            c["markets"] = {"at": now, "map": mmap}
        if now - c["fixtures"]["at"] > 12 * 3600:
            start = datetime.now(timezone.utc)
            fx = call("/fixtures", sportId=NBA_SPORT, tournamentId=NBA_TOURNAMENT,
                      **{"from": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "to": (start + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")})
            items = fx if isinstance(fx, list) else fx.get("fixtures", fx.get("data", []))
            c["fixtures"] = {"at": now, "list": [{"id": f.get("fixtureId"), "start": f.get("startTime"), "hasOdds": f.get("hasOdds", True)} for f in items or []]}
        for f in c["fixtures"]["list"]:
            if not f.get("id") or not f.get("hasOdds", True):
                continue
            try:
                ks = datetime.fromisoformat(str(f["start"]).replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            hours = (ks - now) / 3600
            prev = c["lines"].get(f["id"], {})
            on_pace = shared["usage"].get(month, 0) < MONTHLY_BUDGET * (datetime.now().day / 31) - 150
            due = [h for h in NBA_PULLS_AT_HOURS if hours <= h and (on_pace or h not in NBA_EXTRA_PULLS)]
            stage = min(due) if due else None
            if not (0 < hours and stage is not None and stage < prev.get("stage", 10 ** 6)):
                continue
            odds = call("/odds", fixtureId=f["id"], bookmakers="prizepicks")
            pp = ((odds.get("bookmakerOdds") or {}).get("prizepicks") or {}).get("markets") or {}
            props = []
            for mid, market in pp.items():
                info = mmap.get(str(mid), {})
                stat = _pp_stat(info.get("name"))
                if not stat or info.get("line") is None:
                    continue
                for oid, outcome in (market.get("outcomes") or {}).items():
                    side = info.get("outcomes", {}).get(str(oid), "")
                    if side and not side.lower().startswith("over"):
                        continue
                    for plid, leg in (outcome.get("players") or {}).items():
                        if str(plid) == "0" or not leg.get("playerName"):
                            continue
                        props.append({"name": leg["playerName"], "stat": stat, "line": info["line"], "active": bool(leg.get("active", True))})
            if not props and prev.get("props"):
                props = prev["props"]
            c["lines"][f["id"]] = {"at": now, "start": f["start"], "stage": stage, "props": props}
            print(f"  PrizePicks NBA: {sum(1 for p in props if p['active'])} live lines for game {f['id']} ({hours:.1f}h out)")
    except Exception as err:
        note = f"stopped early: {err}"
        print(f"  PrizePicks NBA {note}")

    # forget games that started over a day ago
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    c["lines"] = {k: v for k, v in c["lines"].items() if str(v.get("start", "")) >= cutoff}
    json.dump(c, open(path, "w", encoding="utf-8"))
    json.dump(shared, open(shared_path, "w", encoding="utf-8"))

    # match to our players and pick the standard line
    by_name = defaultdict(list)
    for p in players.values():
        by_name[_key_name(p["name"])].append(p)
    cands, starts = defaultdict(list), {}
    for fid, v in c["lines"].items():
        try:
            if datetime.fromisoformat(str(v["start"]).replace("Z", "+00:00")).timestamp() < now:
                continue                                    # already started
        except Exception:
            continue
        for pr in v["props"]:
            m = by_name.get(_key_name(pr["name"]), [])
            if len(m) != 1 or not pr["active"]:
                continue
            k = f"{m[0]['id']}|{pr['stat']}"
            cands[k].append(pr["line"])
            starts[k] = v["start"]
            PP_AT[k] = int(v.get("at") or 0)
    lines = {}
    for k, vals in cands.items():
        pid, stat = k.split("|", 1)
        lines[k] = _pick_standard(vals, players.get(pid), stat)
        if len(set(vals)) > 1:
            PP_ALTS[k] = sorted(set(vals))       # goblin / standard / demon, for Jim Bot's screenshot check
    used = shared["usage"].get(month, 0)
    print(f"  PrizePicks NBA: {len(lines)} lines · {made} requests this run · {used}/{MONTHLY_BUDGET} used this month (NFL + NBA)")
    updated = datetime.now(timezone.utc).isoformat(timespec="seconds") if lines else ""
    return lines, starts, note or f"{len(lines)} lines · {used}/{MONTHLY_BUDGET} requests used this month", updated


def nba_line_history(lines, starts, players, dnum):
    """Every PrizePicks NBA line by game day: {"playerId|stat": {"62": [opening, latest]}}."""
    path = os.path.join(HERE, "nba_line_history.json")
    try:
        hist = json.load(open(path, encoding="utf-8"))
    except Exception:
        hist = {}
        # saved copy lost (cache reset): start from what the live site is showing
        try:
            req = urllib.request.Request("https://antcwtd4-gif.github.io/sleeperbuild/nba.js", headers={"User-Agent": "sleeperbuild"})
            with urllib.request.urlopen(req, timeout=40) as r:
                txt = r.read().decode("utf-8")
            hist = json.loads(txt[txt.index("=") + 1:].rstrip().rstrip(";")).get("ppHistory") or {}
            print(f"  picked up {len(hist)} NBA line histories from the live site")
        except Exception as err:
            print(f"  (starting a new NBA line history: {err})")
    for k, line in lines.items():
        day = str(dnum(et_parts(starts[k])[0]))
        cur = hist.setdefault(k, {}).get(day)
        hist[k][day] = [cur[0] if cur else line, line]
    json.dump(hist, open(path, "w", encoding="utf-8"))
    days = sorted({d for v in hist.values() for d in v}, key=int)
    print(f"  NBA line history: {len(hist)} props over {len(days)} game days")
    return hist


# ---------------------------------------------------------------------------
def main():
    today = datetime.now(ET).date()
    start = season_start(today)
    dnum = lambda day: (date.fromisoformat(day) - start).days + 1
    try:
        with open(CACHE, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    if cache.get("season") != start.year:
        cache = {"season": start.year}
    if cache.get("boxv") != 3:                 # v3 box scores keep made shots (for missed-shot rebound chances)
        cache.pop("boxes", None)
        cache["boxv"] = 3

    print("NBA 1) Schedule")
    games = schedule(cache, today)
    print(f"  {len(games)} games this season so far + next {DAYS_AHEAD} days")

    print("NBA 2) Box scores")
    boxes = box_scores(cache, games)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, separators=(",", ":"))

    # ---- players + game logs ----
    finals = {g["id"]: g for g in games if g["done"]}
    lineups = defaultdict(dict)                              # team -> {day: [espn ids who played]}
    players = {}
    def_totals = defaultdict(lambda: defaultdict(float))     # (opp, pos) -> totals
    def_games = defaultdict(set)
    team_games = defaultdict(list)                           # team -> [(day, result, pf, pa, home)]
    for gid, g in sorted(finals.items(), key=lambda kv: kv[1]["start"]):
        wk = dnum(g["day"])
        for team, opp, us, them, home in ((g["home"], g["away"], g["hs"], g["as"], 1), (g["away"], g["home"], g["as"], g["hs"], 0)):
            team_games[team].append((wk, "W" if us > them else "L", us, them, home))
        for r in boxes.get(gid) or []:
            if not r.get("id"):
                continue
            team = r["team"]
            opp = g["away"] if team == g["home"] else g["home"]
            home = 1 if team == g["home"] else 0
            margin = (g["hs"] - g["as"]) * (1 if home else -1)
            pid = "nba" + r["id"]
            lineups[team].setdefault(str(wk), []).append(r["id"])
            p = players.setdefault(pid, {"id": pid, "espn": r["id"], "name": r["name"], "sport": "nba",
                                         "pos": pos_group(r["pos"]), "team": team, "games": []})
            p["team"] = team                                  # latest team wins (trades)
            if r.get("jersey"):
                p["jersey"] = r["jersey"]
            stats = stat_line(r)
            p["games"].append({"week": wk, "day": g["day"], "opp": opp, "home": home, "margin": margin,
                               **stats, "Touches": r["min"], "min": r["min"], "start": r["start"],
                               "fga": r["fga"], "fgm": r.get("fgm", 0), "3a": r["3a"], "fta": r["fta"], "pm": r["pm"]})
            if r["min"] >= 10:
                for k, v in stats.items():
                    def_totals[(opp, p["pos"])][k] += v
                def_games[(opp, p["pos"])].add(gid)
    for p in players.values():
        p["games"].sort(key=lambda x: x["week"], reverse=True)
        p["gp"] = len(p["games"])
        p["games"] = p["games"][:GAMES_KEPT]
    # Drop deep-bench players: under 8 minutes a game lately and nothing to bet on
    for pid in [pid for pid, p in players.items()
                if sum(x["min"] for x in p["games"][:5]) / max(len(p["games"][:5]), 1) < 8]:
        del players[pid]
    print(f"  {len(players)} players with real minutes")

    # ---- pace + ratings: possessions = FGA + 0.44 x FTA + turnovers - offensive rebounds ----
    tot = defaultdict(lambda: {"g": 0, "poss": 0.0, "pts": 0, "opp_pts": 0, "opp_poss": 0.0})
    for gid, g in finals.items():
        rows = boxes.get(gid) or []
        side = {}
        for t in (g["home"], g["away"]):
            rs = [r for r in rows if r["team"] == t]
            side[t] = sum(r["fga"] + 0.44 * r["fta"] + r["to"] - r.get("oreb", 0) for r in rs)
        if not all(side.values()):
            continue
        for t, o, us, them in ((g["home"], g["away"], g["hs"], g["as"]), (g["away"], g["home"], g["as"], g["hs"])):
            x = tot[t]
            x["g"] += 1; x["poss"] += side[t]; x["pts"] += us; x["opp_pts"] += them; x["opp_poss"] += side[o]
    adv = {}
    for t, x in tot.items():
        if x["g"]:
            adv[t] = {"pace": round((x["poss"] + x["opp_poss"]) / 2 / x["g"], 1),
                      "ortg": round(x["pts"] / x["poss"] * 100, 1), "drtg": round(x["opp_pts"] / x["opp_poss"] * 100, 1)}
    for key, best_high in (("pace", True), ("ortg", True), ("drtg", False)):
        for rank, t in enumerate(sorted(adv, key=lambda t: adv[t][key], reverse=best_high), start=1):
            adv[t][key + "Rank"] = rank           # pace #1 = fastest, ortg #1 = best offense, drtg #1 = best defense
    # ---- rebounding: missed shots are rebound chances ----
    # miss = a team's missed field goals a game (what the OTHER team gets to rebound)
    # reb / oppReb = rebounds a game it grabs / gives up
    rb = defaultdict(lambda: {"g": 0, "miss": 0, "reb": 0, "oppReb": 0, "oreb": 0})
    for gid, g in finals.items():
        rows = boxes.get(gid) or []
        if not rows or any("fgm" not in r for r in rows):
            continue
        side = {t: [r for r in rows if r["team"] == t] for t in (g["home"], g["away"])}
        if not all(side.values()):
            continue
        for t, o in ((g["home"], g["away"]), (g["away"], g["home"])):
            x = rb[t]
            x["g"] += 1
            x["miss"] += sum(r["fga"] - r["fgm"] for r in side[t])
            x["reb"] += sum(r["reb"] for r in side[t])
            x["oreb"] += sum(r.get("oreb", 0) for r in side[t])
            x["oppReb"] += sum(r["reb"] for r in side[o])
    for t, x in rb.items():
        if x["g"] and t in adv:
            adv[t].update({k: round(x[k] / x["g"], 1) for k in ("miss", "reb", "oppReb", "oreb")})
    for key in ("miss", "reb", "oppReb"):
        have = [t for t in adv if key in adv[t]]
        for rank, t in enumerate(sorted(have, key=lambda t: adv[t][key], reverse=True), start=1):
            adv[t][key + "Rank"] = rank           # 1 = most missed shots / most rebounds / gives up the most
    print(f"  pace + ratings for {len(adv)} teams")

    # ---- defense ranks: 1 = allows the fewest of that stat to that position ----
    def_ranks = defaultdict(dict)
    def_avg = defaultdict(dict)                 # what each defense allows a game to each position
    for pos in ("G", "F", "C"):
        teams = [t for (t, ps) in def_totals if ps == pos]
        for stat in STATS:
            per_game = {t: def_totals[(t, pos)][stat] / max(len(def_games[(t, pos)]), 1) for t in teams}
            for t, v in per_game.items():
                def_avg[t].setdefault(pos, {})[stat] = round(v, 1)
            for rank, t in enumerate(sorted(per_game, key=lambda t: per_game[t]), start=1):
                def_ranks[t].setdefault(pos, {})[stat] = rank

    # ---- standings ----
    teams = {}
    for team, res in team_games.items():
        res.sort()
        rs = [x[1] for x in res]
        streak = 0
        for x in reversed(rs):
            if x != rs[-1]:
                break
            streak += 1
        teams[team] = {"w": rs.count("W"), "l": rs.count("L"), "t": 0,
                       "pf": sum(x[2] for x in res), "pa": sum(x[3] for x in res),
                       "last5": "".join(rs[-5:]), "streak": f"{rs[-1]}{streak}" if rs else "",
                       "homeRec": [sum(1 for x in res if x[4] and x[1] == "W"), sum(1 for x in res if x[4] and x[1] == "L"), 0],
                       "roadRec": [sum(1 for x in res if not x[4] and x[1] == "W"), sum(1 for x in res if not x[4] and x[1] == "L"), 0],
                       "status": "early", "days": [x[0] for x in res[-6:]]}

    for t, a in adv.items():
        if t in teams:
            teams[t].update(a)
    try:
        st = get_json("https://site.api.espn.com/apis/v2/sports/basketball/nba/standings")
        for conf in st.get("children") or []:
            cname = "East" if "East" in conf.get("name", "") else "West"
            for e in (conf.get("standings") or {}).get("entries") or []:
                t = (e.get("team") or {}).get("abbreviation")
                vals = {x.get("name"): x.get("value") for x in e.get("stats") or []}
                if t in teams:
                    teams[t].update({"conf": cname, "seed": int(vals.get("playoffSeed") or 0) or None,
                                     "gb": vals.get("gamesBehind")})
        print("  standings: conference seeds added")
    except Exception as err:
        print(f"  standings didn't work ({err})")

    # ---- next game per team + today's slate ----
    upcoming = sorted([g for g in games if not g["done"]], key=lambda g: g["start"])
    next_game = {}
    for g in upcoming:
        info = {"day": g["day"], "time": g["time"], "week": str(dnum(g["day"])), "id": g["id"]}
        next_game.setdefault(g["home"], {**info, "opp": g["away"], "home": True})
        next_game.setdefault(g["away"], {**info, "opp": g["home"], "home": False})
    # Rest: days since each team's last game, and back-to-backs
    for team, n in next_game.items():
        last = max((x[0] for x in team_games.get(team, [])), default=None)
        if last is not None:
            n["rest"] = int(n["week"]) - last - 1          # 0 = second night of a back-to-back
    today_s = today.isoformat()
    slate_days = sorted({g["day"] for g in games if g["day"] >= today_s})[:2]
    if slate_days and all(g["done"] for g in games if g["day"] == slate_days[0]) and len(slate_days) > 1:
        slate_days = slate_days[1:]                          # tonight's done: show tomorrow
    week_games = []
    for g in games:
        if g["day"] in slate_days[:2]:
            week_games.append({"id": g["id"], "week": str(dnum(g["day"])), "away": g["away"], "home": g["home"],
                               "day": g["day"], "time": g["time"],
                               "awayScore": g.get("as"), "homeScore": g.get("hs"),
                               "odds": g.get("odds") or {}, "espn": g["id"]})
    week_games.sort(key=lambda g: (g["day"], g["time"]))
    need = [g for g in week_games if g["homeScore"] is None and not (g["odds"] or {}).get("total")]
    def pick_odds(g):
        s = get_json(f"{ESPN}/summary?event={g['id']}")
        for pc in s.get("pickcenter") or []:
            if pc.get("overUnder") or pc.get("spread") is not None:
                o = {"total": pc.get("overUnder"),
                     "spread": -pc["spread"] if pc.get("spread") is not None else None,   # ESPN: - = home favored
                     "homeML": (pc.get("homeTeamOdds") or {}).get("moneyLine"),
                     "awayML": (pc.get("awayTeamOdds") or {}).get("moneyLine"),
                     "book": (pc.get("provider") or {}).get("name")}
                return o
        return None
    with ThreadPoolExecutor(8) as ex:
        for g, o in zip(need, ex.map(lambda x: _safe(pick_odds, x), need)):
            if o:
                g["odds"] = o
    print(f"  odds for {sum(1 for g in week_games if (g['odds'] or {}).get('total'))} of {len(week_games)} games")
    print(f"  slate: {', '.join(slate_days[:2])} ({len(week_games)} games)")

    # ---- injuries ----
    print("NBA 3) Injuries")
    for p in players.values():
        p["injury"] = ""
    team_injuries = defaultdict(list)
    injuries(players, team_injuries)

    # ---- featured: the rotation (top 7 by minutes lately), minus anyone out ----
    featured = defaultdict(list)
    by_team = defaultdict(list)
    for p in players.values():
        recent = p["games"][:5]
        p["usage"] = round(sum(x["min"] for x in recent) / max(len(recent), 1), 1)
        if re.match(r"out", p["injury"], re.I):
            continue
        team_last = max(teams.get(p["team"], {}).get("days") or [0])
        if p["games"][0]["week"] < team_last - 10:
            continue                                       # hasn't played in 10+ days
        by_team[p["team"]].append(p)
    for team, group in by_team.items():
        group.sort(key=lambda p: p["usage"], reverse=True)
        featured[team] = [p["id"] for p in group[:7]]

    print("NBA 4) News")
    news = nba_news()

    # The Hub's gaming and movies/TV tabs are the same for both sports: borrow them from data.js
    hub = {"nba": news}
    try:
        with open(os.path.join(HERE, "data.js"), encoding="utf-8") as f:
            txt = f.read()
        nfl_hub = json.loads(txt[txt.index("=") + 1:].rstrip().rstrip(";")).get("hub", {})
        hub["games"] = nfl_hub.get("games", [])
        hub["tv"] = nfl_hub.get("tv", [])
        hub["nfl"] = nfl_hub.get("nfl", [])          # NFL headlines show in the NBA side's Hub too
        hub["fantasy_nfl"] = nfl_hub.get("fantasy", [])   # and NFL fantasy news in the Fantasy tab
    except Exception:
        pass
    hub["fantasy"] = nba_fantasy_news()

    print("NBA 5) PrizePicks lines")
    try:
        pp_lines, pp_starts, pp_note, pp_updated = prizepicks_nba(players, dnum)
        pp_hist = nba_line_history(pp_lines, pp_starts, players, dnum)
    except Exception as err:
        print(f"  PrizePicks NBA didn't work ({err})")
        pp_lines, pp_hist, pp_note, pp_updated = {}, {}, "", ""

    sched = [[dnum(g["day"]), g["away"], g["home"], g["start"]] for g in games]
    data = {
        "sport": "nba",
        "season": start.year + 1,
        "dayOne": start.isoformat(),          # day numbers count from here
        "updated": datetime.now().strftime("%b %d, %I:%M %p"),
        "updatedISO": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "players": sorted(players.values(), key=lambda p: p["name"] or ""),
        "defRanks": def_ranks,
        "defAvg": def_avg,
        "lineups": lineups,
        "nextGame": next_game,
        "weekGames": week_games,
        "schedule": sched,
        "teams": teams,
        "featured": featured,
        "teamInjuries": team_injuries,
        "teamRz": {},
        "ppLines": pp_lines, "ppAlts": PP_ALTS, "ppHistory": pp_hist, "ppNote": pp_note, "ppUpdated": pp_updated, "ppAt": PP_AT,
        "hub": hub,
    }
    # Smaller file: combo stats (PRA, Pts+Rebs...) are added back by the app, and fields it never reads are dropped
    DROP = {"day", "Pts+Rebs+Asts", "Pts+Rebs", "Pts+Asts", "Rebs+Asts", "Blks+Stls", "Touches", "pm"}
    for p in data["players"]:
        p["games"] = [{k: v for k, v in g.items() if k not in DROP} for g in p["games"]]
    with open(os.path.join(HERE, "nba.js"), "w", encoding="utf-8") as f:
        f.write("window.NBA_DATA = ")
        json.dump(data, f, separators=(",", ":"))
        f.write(";\n")
    print(f"Done! Saved {len(players)} NBA players to nba.js")


if __name__ == "__main__":
    main()
