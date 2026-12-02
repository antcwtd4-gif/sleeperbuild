"""
nba_data.py
Builds nba.js (window.NBA_DATA) for SleeperBuild's NBA side, from ESPN's free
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
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (SleeperBuild)"})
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
                    "fga": int(num(fg[-1])), "fta": int(num(ft[-1])),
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
    if cache.get("boxv") != 2:                 # v2 box scores keep offensive rebounds (for pace)
        cache.pop("boxes", None)
        cache["boxv"] = 2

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
                               "fga": r["fga"], "3a": r["3a"], "fta": r["fta"], "pm": r["pm"]})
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

    # The Hub's gaming tab is the same for both sports: borrow it from data.js
    hub = {"nba": news}
    try:
        with open(os.path.join(HERE, "data.js"), encoding="utf-8") as f:
            txt = f.read()
        hub["games"] = json.loads(txt[txt.index("=") + 1:].rstrip().rstrip(";")).get("hub", {}).get("games", [])
    except Exception:
        pass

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
        "ppLines": {}, "ppHistory": {}, "ppNote": "", "ppUpdated": "",
        "hub": hub,
    }
    with open(os.path.join(HERE, "nba.js"), "w", encoding="utf-8") as f:
        f.write("window.NBA_DATA = ")
        json.dump(data, f, separators=(",", ":"))
        f.write(";\n")
    print(f"Done! Saved {len(players)} NBA players to nba.js")


if __name__ == "__main__":
    main()
