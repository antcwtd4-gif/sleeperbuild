"""
update_data.py
Downloads free NFL data from nflverse and saves it as data.js for Slip Builder.

Run it from the slip-builder folder:
    python update_data.py

Run it again whenever you want fresh stats (for example, Tuesday after the
week's games finish).
"""

import csv
import email.utils
import gzip
import html as ihtml
import io
import xml.etree.ElementTree as ET
import json
import os
import sys
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

BASE = "https://github.com/nflverse/nflverse-data/releases/download"
GAMES_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
POSITIONS = {"QB", "RB", "WR", "TE"}
DEF_GROUPS = {"DL", "LB"}   # pass rushers, for sack props

# Home stadium locations (latitude, longitude) for the weather forecast
STADIUMS = {
    "ARI": (33.5276, -112.2626), "ATL": (33.7554, -84.4008), "BAL": (39.2780, -76.6227),
    "BUF": (42.7738, -78.7870), "CAR": (35.2258, -80.8528), "CHI": (41.8623, -87.6167),
    "CIN": (39.0955, -84.5161), "CLE": (41.5061, -81.6995), "DAL": (32.7473, -97.0945),
    "DEN": (39.7439, -105.0201), "DET": (42.3400, -83.0456), "GB": (44.5013, -88.0622),
    "HOU": (29.6847, -95.4107), "IND": (39.7601, -86.1639), "JAX": (30.3239, -81.6373),
    "KC": (39.0489, -94.4839), "LV": (36.0909, -115.1833), "LAC": (33.9535, -118.3392),
    "LA": (33.9535, -118.3392), "MIA": (25.9580, -80.2389), "MIN": (44.9737, -93.2581),
    "NE": (42.0909, -71.2643), "NO": (29.9511, -90.0812), "NYG": (40.8135, -74.0745),
    "NYJ": (40.8135, -74.0745), "PHI": (39.9008, -75.1675), "PIT": (40.4468, -80.0158),
    "SF": (37.4030, -121.9700), "SEA": (47.5952, -122.3316), "TB": (27.9759, -82.5033),
    "TEN": (36.1665, -86.7713), "WAS": (38.9078, -76.8645),
}
# Stadiums with a fixed or (usually closed) roof
INDOOR = {"ARI", "ATL", "DAL", "DET", "HOU", "IND", "LV", "LAC", "LA", "MIN", "NO"}
GAMES_KEPT = 10  # how many recent games to keep per player

# Divisions, for the standings and the playoff race
DIVISIONS = {
    "AFC East": ["BUF", "MIA", "NE", "NYJ"], "AFC North": ["BAL", "CIN", "CLE", "PIT"],
    "AFC South": ["HOU", "IND", "JAX", "TEN"], "AFC West": ["DEN", "KC", "LV", "LAC"],
    "NFC East": ["DAL", "NYG", "PHI", "WAS"], "NFC North": ["CHI", "DET", "GB", "MIN"],
    "NFC South": ["ATL", "CAR", "NO", "TB"], "NFC West": ["ARI", "LA", "SF", "SEA"],
}
REG_SEASON_GAMES = 17


def team_standings(season_games):
    """Record, form and playoff picture for every team, from final scores.

    The playoff part is a simple projection (7 teams per conference: the
    4 division leaders + the 3 best other records). Real tiebreakers are
    much more complicated, so the site words it as "if the season ended today".
    """
    t = {team: {"w": 0, "l": 0, "t": 0, "pf": 0, "pa": 0, "results": [],
                "home": [0, 0, 0], "road": [0, 0, 0]}
         for teams in DIVISIONS.values() for team in teams}
    finals = [g for g in season_games
              if (g.get("game_type") or "REG") == "REG" and g.get("home_score") not in ("", "NA", None)]
    finals.sort(key=lambda g: (g.get("gameday", ""), g.get("gametime", "")))
    for g in finals:
        home, away = g.get("home_team"), g.get("away_team")
        if home not in t or away not in t:
            continue
        hs, as_ = int(num(g.get("home_score"))), int(num(g.get("away_score")))
        neutral = (g.get("location") or "").lower() == "neutral"
        for team, us, them, where in ((home, hs, as_, "home"), (away, as_, hs, "road")):
            r = t[team]
            r["pf"] += us
            r["pa"] += them
            res = "W" if us > them else "L" if us < them else "T"
            r[{"W": "w", "L": "l", "T": "t"}[res]] += 1
            r["results"].append(res)
            if not neutral:
                r[where]["WLT".index(res)] += 1

    def pct(r):
        played = r["w"] + r["l"] + r["t"]
        return (r["w"] + 0.5 * r["t"]) / played if played else 0

    def order(teams):   # best record first, point differential breaks ties
        return sorted(teams, key=lambda x: (pct(t[x]), t[x]["pf"] - t[x]["pa"]), reverse=True)

    def games_back(a, b):  # how many games team a trails team b
        return ((t[b]["w"] - t[a]["w"]) + (t[a]["l"] - t[b]["l"])) / 2

    out = {}
    for conf in ("AFC", "NFC"):
        divs = {d: order(teams) for d, teams in DIVISIONS.items() if d.startswith(conf)}
        leaders = order([teams[0] for teams in divs.values()])
        others = order([x for teams in divs.values() for x in teams[1:]])
        seeds = leaders + others[:3]
        last_in = seeds[-1]
        for d, teams in divs.items():
            for rank, team in enumerate(teams, start=1):
                r = t[team]
                played = r["w"] + r["l"] + r["t"]
                left = max(REG_SEASON_GAMES - played, 0)
                seed = seeds.index(team) + 1 if team in seeds else None
                gb = 0 if seed else games_back(team, last_in)
                div_gb = games_back(team, teams[0])
                res = r["results"]
                streak = 0
                for x in reversed(res):
                    if x != res[-1]:
                        break
                    streak += 1
                if played < 5:
                    status = "early"            # too soon to talk playoffs
                elif seed and rank == 1:
                    status = "division"         # leads the division
                elif seed:
                    status = "wildcard"         # in as a wild card today
                elif gb <= 1.5:
                    status = "bubble"           # one good week from a playoff spot
                elif gb < left:
                    status = "chasing"          # needs to win out and get help
                else:
                    status = "out"              # all but out of it
                out[team] = {
                    "w": r["w"], "l": r["l"], "t": r["t"], "pf": r["pf"], "pa": r["pa"],
                    "last5": "".join(res[-5:]), "streak": f"{res[-1]}{streak}" if res else "",
                    "div": d, "divRank": rank, "divGB": div_gb,
                    "seed": seed, "playoffGB": gb, "left": left, "status": status,
                    "homeRec": r["home"], "roadRec": r["road"],
                }
    return out


# Old team codes -> today's codes (for draft teams and old games)
TEAM_FIX = {"OAK": "LV", "SD": "LAC", "STL": "LA", "LAR": "LA", "WSH": "WAS", "JAC": "JAX", "ARZ": "ARI",
            "BLT": "BAL", "CLV": "CLE", "HST": "HOU", "SL": "LA"}
fix_team = lambda t: TEAM_FIX.get(t or "", t or "")


def final_games(games):
    """Only games with a final score."""
    return [g for g in games if g.get("home_score") not in ("", "NA", None)]


def betting_records(season_games):
    """Against the spread (ATS) and over/under records for every team.

    nflverse spread_line: + means the HOME team was favored by that much.
    """
    rec = defaultdict(lambda: {"ats": [0, 0, 0], "ou": [0, 0, 0]})
    for g in final_games(season_games):
        if (g.get("game_type") or "REG") != "REG":
            continue
        try:
            hs, as_ = float(g["home_score"]), float(g["away_score"])
            spread, total = float(g.get("spread_line")), float(g.get("total_line"))
        except (TypeError, ValueError):
            continue
        home, away = g.get("home_team"), g.get("away_team")
        cover = (hs - as_) - spread            # > 0: home covered
        for team, sign in ((home, 1), (away, -1)):
            c = cover * sign
            rec[team]["ats"][0 if c > 0 else 1 if c < 0 else 2] += 1
            pts = hs + as_
            rec[team]["ou"][0 if pts > total else 1 if pts < total else 2] += 1
    return rec


def last_meetings(games, a, b, how_many=3, skip_id=None):
    """The most recent finished games between two teams, any season (not counting this one)."""
    met = [g for g in final_games(games) if {g.get("home_team"), g.get("away_team")} == {a, b}
           and g.get("game_id") != skip_id]
    met.sort(key=lambda g: g.get("gameday", ""), reverse=True)
    return [{"season": int(num(g.get("season"))), "week": g.get("week"), "home": g.get("home_team"),
             "away": g.get("away_team"), "homeScore": int(num(g.get("home_score"))),
             "awayScore": int(num(g.get("away_score")))} for g in met[:how_many]]


def season_schedule(season_games):
    """Every game this season with its kickoff in UTC: [week, away, home, "2026-12-04T01:15Z"].

    The site uses this to tell which week a tracked slip was for
    (the first game the player's team plays after you tracked it).
    nflverse game times are US Eastern.
    """
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    eastern, out = ZoneInfo("America/New_York"), []
    for g in season_games:
        day, tm = g.get("gameday") or "", g.get("gametime") or "13:00"
        if not day:
            continue
        try:
            k = _dt.strptime(f"{day} {tm[:5]}", "%Y-%m-%d %H:%M").replace(tzinfo=eastern).astimezone(timezone.utc)
        except ValueError:
            continue
        out.append([int(num(g.get("week"))), g.get("away_team"), g.get("home_team"), k.strftime("%Y-%m-%dT%H:%MZ")])
    out.sort(key=lambda r: r[3])
    return out


def current_season():
    today = date.today()
    # NFL seasons run Sept -> Feb, so January/February belong to last year's season
    return today.year if today.month >= 3 else today.year - 1


def download_csv(urls, tries=3):
    """Try each URL in order and return the rows of the first one that works.

    GitHub's download links sometimes fail for a moment (e.g. "jwt:expired"),
    so each URL gets a few tries with a short wait before moving on.
    A 404 means the file isn't there, so that one isn't retried.
    """
    for url in urls:
        for attempt in range(1, tries + 1):
            try:
                print(f"  downloading {url}" + (f" (try {attempt})" if attempt > 1 else ""))
                req = urllib.request.Request(url, headers={"User-Agent": "slip-builder"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    text = resp.read().decode("utf-8")
                return list(csv.DictReader(io.StringIO(text)))
            except Exception as err:
                print(f"    didn't work ({err})")
                if "404" in str(err) or attempt == tries:
                    break
                time.sleep(10 * attempt)
    return None


def red_zone_work(season, tries=3):
    """Who gets the ball near the goal line, from nflverse play-by-play.

    Returns (per_player, per_team):
      per_player[(player_id, week)] = {"rz": red-zone carries+targets, "i5": carries
          inside the 5, "gl": carries from the 1-2 (sneaks / tush push), "rzTd": TDs inside the 20}
      per_team[team] = red-zone trips a game, TD rate on those trips, red-zone looks a game,
          and what the team's DEFENSE allows (trips + TD rate)
    """
    url = f"{BASE}/pbp/play_by_play_{season}.csv.gz"
    raw = None
    for attempt in range(1, tries + 1):
        try:
            print(f"  downloading {url}" + (f" (try {attempt})" if attempt > 1 else ""))
            req = urllib.request.Request(url, headers={"User-Agent": "slip-builder"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()
            break
        except Exception as err:
            print(f"    didn't work ({err})")
            if "404" in str(err) or attempt == tries:
                return {}, {}, {}
            time.sleep(10 * attempt)

    per = defaultdict(lambda: defaultdict(int))
    trips = defaultdict(set)        # team -> {(game, drive)} that reached the 20
    td_trips = defaultdict(set)     # team -> {(game, drive)} that ended in a TD inside the 20
    allowed = defaultdict(set)      # defense -> trips it allowed
    allowed_td = defaultdict(set)
    looks = defaultdict(int)        # team -> red-zone carries + targets
    # Who the QB looks for when it matters: per game, his targets and his team's,
    # overall / on 3rd-4th down / in the 4th quarter of a close game.
    vs_opp = defaultdict(lambda: defaultdict(int))   # (defense, week) -> that offense's target totals
    games = defaultdict(set)        # team -> games played
    key_plays = defaultdict(int)    # team -> 3rd/4th-down plays (runs + passes)
    def_games = defaultdict(set)

    rows = csv.DictReader(io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(raw)), encoding="utf-8"))
    for r in rows:
        if r.get("season_type", "REG") not in ("REG", "POST") or r.get("two_point_attempt") == "1":
            continue
        team, dteam = r.get("posteam") or "", r.get("defteam") or ""
        yl = r.get("yardline_100")
        if not team or yl in ("", "NA", None):
            continue
        yl, week, gid = num(yl), int(num(r.get("week"))), r.get("game_id")
        drive = (gid, r.get("fixed_drive") or r.get("drive"))
        games[team].add(gid)
        def_games[dteam].add(gid)
        rush = r.get("rush_attempt") == "1" and r.get("qb_kneel") != "1"
        pas = r.get("pass_attempt") == "1" and r.get("sack") != "1"
        rusher = r.get("rusher_player_id") if rush else ""
        target = r.get("receiver_player_id") if pas else ""
        if (rush or pas) and (r.get("down") or "") in ("3", "4", "3.0", "4.0"):
            key_plays[team] += 1
            if rusher and rusher != "NA":
                per[(rusher, week)]["k3r"] += 1
        if pas and target and target != "NA":
            down = r.get("down") or ""
            key_down = down in ("3", "4", "3.0", "4.0")
            try:
                late_close = int(float(r.get("qtr") or 0)) >= 4 and abs(float(r.get("score_differential") or 99)) <= 8
            except ValueError:
                late_close = False
            t = vs_opp[(dteam, week)]
            mine = per[(target, week)]
            mine["tgt"] += 1; t["ttm"] += 1
            if key_down:
                mine["k3"] += 1; t["k3t"] += 1
                if r.get("first_down") == "1" or r.get("touchdown") == "1":
                    mine["k3c"] += 1
            if late_close:
                mine["cl"] += 1; t["clt"] += 1
        if yl <= 20 and (rush or pas):
            trips[team].add(drive)
            allowed[dteam].add(drive)
            for pid in (rusher, target):
                if pid and pid != "NA":
                    per[(pid, week)]["rz"] += 1
                    looks[team] += 1
            if rusher and rusher != "NA":
                if yl <= 5:
                    per[(rusher, week)]["i5"] += 1
                if yl <= 2 and r.get("qb_scramble") != "1":
                    per[(rusher, week)]["gl"] += 1
        if yl <= 20 and r.get("touchdown") == "1" and r.get("td_team") == team:
            td_trips[team].add(drive)
            allowed_td[dteam].add(drive)
            scorer = r.get("td_player_id")
            if scorer and scorer != "NA":
                per[(scorer, week)]["rzTd"] += 1

    per_team = {}
    for team, gs in games.items():
        n, dn = max(len(gs), 1), max(len(def_games.get(team, ())), 1)
        t, a = len(trips[team]), len(allowed[team])
        per_team[team] = {
            "trips": round(t / n, 1),
            "tdPct": round(100 * len(td_trips[team]) / t) if t else 0,
            "looks": round(looks[team] / n, 1),
            "allowTrips": round(a / dn, 1),
            "allowTdPct": round(100 * len(allowed_td[team]) / a) if a else 0,
            "k3pg": round(key_plays[team] / n, 1),        # 3rd/4th-down plays a game
        }
    return per, per_team, vs_opp



# =========================================================
# THE HUB: headlines for NFL, fantasy and video games (RSS feeds)
# Only the headline, a short teaser, the picture and the link are kept.
# Tapping a story opens it on the original site.
# =========================================================
HUB_FEEDS = {
    "nfl": [("CBS Sports", "https://www.cbssports.com/rss/headlines/nfl/"),
            ("Yahoo Sports", "https://sports.yahoo.com/nfl/rss/"),
            ("Pro Football Talk", "https://www.nbcsports.com/profootballtalk.rss")],
    "fantasy": [("RotoWire", "https://www.rotowire.com/rss/news.php?sport=NFL"),
                ("Razzball", "https://football.razzball.com/feed")],
    "games": [("IGN", "https://feeds.ign.com/ign/news"),
              ("GameSpot", "https://www.gamespot.com/feeds/news/"),
              ("Polygon", "https://www.polygon.com/rss/index.xml"),
              ("Kotaku", "https://kotaku.com/rss"),
              ("Eurogamer", "https://www.eurogamer.net/feed")],
    "tv": [("Deadline", "https://deadline.com/feed/"),
           ("Collider", "https://collider.com/feed/"),
           ("/Film", "https://www.slashfilm.com/feed/"),
           ("IGN", "https://feeds.ign.com/ign/movies-articles"),
           ("IGN", "https://feeds.ign.com/ign/tv-articles")],
}
# Gaming sites also run movie and TV stories: those move to the Movies & TV tab
_GAME_WORDS = re.compile(r"\b(game|games|gaming|gamer|ps5|ps4|playstation|xbox|nintendo|switch 2|switch|steam|pc port|dlc|patch|update|gameplay|"
                         r"console|rpg|mmo|esports?|fortnite|minecraft|roblox|gta|call of duty|zelda|mario|pokemon|pokémon|elden ring|"
                         r"early access|trophy|achievement|speedrun|indie|studio|developer|remaster|remake|demo|beta|season pass|battle pass)\b", re.I)
_TV_WORDS = re.compile(r"\b(movie|movies|film|films|tv|series|season \d+|episode|episodes|finale|premiere|trailer|netflix|hbo|max|disney\+|"
                       r"hulu|prime video|apple tv|peacock|paramount\+|box office|theaters?|cast|casting|showrunner|sequel|"
                       r"ending explained|streaming|anime|documentary|sitcom|director)\b", re.I)


def _is_tv(it):
    text = it["t"] + " " + it.get("x", "")
    return bool(_TV_WORDS.search(text)) and not _GAME_WORDS.search(it["t"])
HUB_KEEP = 30


def _hub_date(text):
    """RSS/Atom dates -> UTC ISO string (or "")."""
    text = (text or "").strip()
    if not text:
        return ""
    d = None
    if re.search(r"\d [AP]M ", text):
        # RotoWire style: "Mon, 30 Nov 2026 9:30:00 PM PST"
        m = re.match(r"\w+, (\d+ \w+ \d{4} \d+:\d+:\d+ [AP]M) ([A-Z]{3})", text)
        if m:
            try:
                d = datetime.strptime(m.group(1), "%d %b %Y %I:%M:%S %p")
                off = {"PST": -8, "PDT": -7, "MST": -7, "MDT": -6, "CST": -6, "CDT": -5, "EST": -5, "EDT": -4, "GMT": 0, "UTC": 0}.get(m.group(2), 0)
                d = d.replace(tzinfo=timezone(timedelta(hours=off)))
            except Exception:
                d = None
    if d is None:
        try:
            d = email.utils.parsedate_to_datetime(text)
        except Exception:
            d = None
    if d is None:
        try:
            d = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _plain(html, limit=160):
    t = re.sub(r"<[^>]+>", " ", html or "")
    t = re.sub(r"\s+", " ", ihtml.unescape(t)).strip()
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


def read_feed(source, url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (CrazyBuild news hub)"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        root = ET.fromstring(resp.read())
    local = lambda el: el.tag.rsplit("}", 1)[-1]
    items = [el for el in root.iter() if local(el) in ("item", "entry")]
    out = []
    for it in items:
        f = {}
        img = ""
        link = ""
        for c in it:
            name = local(c)
            if name == "link":
                link = link or (c.get("href") if c.get("href") and c.get("rel", "alternate") == "alternate" else (c.text or "").strip())
            elif name in ("content", "thumbnail") and c.get("url") and not img:
                if (c.get("medium") or c.get("type") or "image").startswith("image") or name == "thumbnail":
                    img = c.get("url")
            elif name == "enclosure" and c.get("url") and (c.get("type") or "image").startswith("image") and not img:
                img = c.get("url")
            elif name == "group" and not img:
                for g in c:
                    if local(g) in ("content", "thumbnail") and g.get("url"):
                        img = g.get("url"); break
            else:
                f.setdefault(name, c.text or "")
        title = _plain(f.get("title"), 200)
        if not title or not link:
            continue
        if not img:   # some feeds tuck the picture inside the description
            m = re.search(r'<img[^>]+src="([^"]+)"', f.get("description") or f.get("encoded") or f.get("content") or "")
            img = m.group(1) if m else ""
        out.append({"t": title, "u": link.strip(), "s": source,
                    "d": _hub_date(f.get("pubDate") or f.get("published") or f.get("updated") or f.get("date")),
                    "x": _plain(f.get("description") or f.get("summary") or ""),
                    **({"i": img} if img.startswith("http") else {})})
    return out


SITE_DATA_URL = "https://antcwtd4-gif.github.io/sleeperbuild/data.js"


def _previous_hub_images():
    """Pictures we already found last run (so we don't look them up again)."""
    try:
        req = urllib.request.Request(SITE_DATA_URL, headers={"User-Agent": "slip-builder"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
        old = json.loads(text[text.index("{"):text.rstrip().rstrip(";").rindex("}") + 1]).get("hub") or {}
        return {it["u"]: it.get("i", "") for cat in old.values() for it in cat if it.get("i") or it.get("n")}
    except Exception as err:
        print(f"  (no earlier pictures: {err})")
        return {}


def _page_image(url):
    """The story's share picture (og:image), read from the top of its page."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; CrazyBuild news hub)"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            head = resp.read(300_000).decode("utf-8", "ignore")
        for pat in (r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)(?::src)?["\'][^>]*content=["\']([^"\']+)',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)'):
            m = re.search(pat, head, re.I)
            if m:
                img = ihtml.unescape(m.group(1)).strip()
                if img.startswith("//"):
                    img = "https:" + img
                if img.startswith("http"):
                    return img
    except Exception:
        pass
    return ""


def add_hub_pictures(hub, limit=90):
    known = _previous_hub_images()
    todo = []
    for cat in hub.values():
        for it in cat:
            if it.get("i"):
                continue
            if it["u"] in known:
                if known[it["u"]]:
                    it["i"] = known[it["u"]]
                else:
                    it["n"] = 1                     # looked before, no picture
            else:
                todo.append(it)
    todo = todo[:limit]
    with ThreadPoolExecutor(max_workers=10) as pool:
        for it, img in zip(todo, pool.map(lambda x: _page_image(x["u"]), todo)):
            if img:
                it["i"] = img
            else:
                it["n"] = 1
    have = sum(1 for cat in hub.values() for it in cat if it.get("i"))
    total = sum(len(cat) for cat in hub.values())
    print(f"  pictures: {have} of {total} stories ({len(todo)} looked up this run)")


def hub_news():
    hub = {}
    for cat, feeds in HUB_FEEDS.items():
        seen, items = set(), []
        for source, url in feeds:
            try:
                got = read_feed(source, url)
                print(f"  {cat}: {source} {len(got)} stories")
            except Exception as err:
                print(f"  {cat}: {source} didn't work ({err})")
                continue
            for it in got:
                key = re.sub(r"\W+", "", it["t"].lower())[:60]
                if key in seen:
                    continue
                seen.add(key)
                items.append(it)
        items.sort(key=lambda x: x["d"], reverse=True)
        # don't let one site take over the list: at most 12 from each
        per, kept = defaultdict(int), []
        for it in items:
            if per[it["s"]] < 12:
                per[it["s"]] += 1
                kept.append(it)
        hub[cat] = kept[:HUB_KEEP]
    # sort the gaming sites' movie/TV stories into their own tab
    games = hub.get("games", [])
    moved = [it for it in games if _is_tv(it)]
    if moved:
        hub["games"] = [it for it in games if not _is_tv(it)]
        have = {re.sub(r"\W+", "", it["t"].lower())[:60] for it in hub.get("tv", [])}
        hub["tv"] = sorted(hub.get("tv", []) + [it for it in moved if re.sub(r"\W+", "", it["t"].lower())[:60] not in have],
                           key=lambda x: x["d"], reverse=True)[:HUB_KEEP]
        print(f"  moved {len(moved)} movie/TV stories from gaming")
    try:
        add_hub_pictures(hub)
    except Exception as err:
        print(f"  pictures didn't work ({err})")
    return hub


def espn_injuries(players, team_injuries):
    data = download_json("https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries")
    if not data:
        print("  ESPN injury list unavailable")
        return
    key = lambda n: re.sub(r"\s+(jr|sr|ii|iii|iv)$", "", re.sub(r"[.'’]", "", (n or "").lower())).strip()
    by_name = defaultdict(list)
    for p in players.values():
        by_name[key(p["name"])].append(p)
    now = datetime.now(timezone.utc)
    added = notes = 0
    for team in data.get("injuries") or []:
        for i in team.get("injuries") or []:
            status = (i.get("status") or "").strip()
            a = i.get("athlete") or {}
            if not status or not a.get("displayName"):
                continue
            if status.lower() == "active":
                # an Active note is news (back at practice, on track to play): keep fresh ones
                try:
                    fresh_note = (now - datetime.fromisoformat(str(i.get("date", "")).replace("Z", "+00:00"))).days <= 5
                except Exception:
                    fresh_note = False
                m = by_name.get(key(a["displayName"]), [])
                if fresh_note and len(m) == 1 and i.get("shortComment"):
                    m[0]["note"] = {"t": i["shortComment"][:240], "d": str(i.get("date", ""))[:10], "s": "Active"}
                    notes += 1
                continue
            long_term = re.search(r"injured reserve|pup|suspen|reserve", status, re.I)
            try:
                fresh = (now - datetime.fromisoformat(str(i.get("date", "")).replace("Z", "+00:00"))).days <= 6
            except Exception:
                fresh = False
            if not long_term and not fresh:
                continue                      # an old short-term tag is stale
            matches = by_name.get(key(a["displayName"]), [])
            if len(matches) != 1:
                continue                      # unknown or ambiguous name
            p = matches[0]
            # the official weekly report wins for game-day tags; long-term moves always apply
            if p["injury"] and not long_term:
                continue
            d = i.get("details") or {}
            label = "Injured Reserve" if re.search(r"injured reserve", status, re.I) else status
            detail = d.get("type") or ""
            p["injury"] = f"{label} ({detail})" if detail else label
            if i.get("shortComment") and fresh:
                p["note"] = {"t": i["shortComment"][:240], "d": str(i.get("date", ""))[:10], "s": label}
            if not any(x["name"] == p["name"] for x in team_injuries[p["team"]]):
                team_injuries[p["team"]].append({"name": p["name"], "pos": p["pos"], "status": "IR" if label == "Injured Reserve" else label,
                                                 "practice": "", "injury": detail})
            added += 1
    print(f"  ESPN: {added} more injury tags (IR, out, suspensions), {notes} fresh notes on active players")


def download_json(url, tries=3):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "slip-builder"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 + attempt * 3)     # the weather site sometimes drops the first try


def weather_kind(code):
    """Turn a weather code into rain / snow / storm / sun / cloud / fog."""
    if code in (95, 96, 99):
        return "storm"
    if 71 <= code <= 77 or code in (85, 86):
        return "snow"
    if 51 <= code <= 67 or 80 <= code <= 82:
        return "rain"
    if code in (45, 48):
        return "fog"
    if code in (0, 1):
        return "sun"
    return "cloud"


def game_weather(g):
    """Forecast at kickoff from Open-Meteo (free, no key). None if indoors or unknown."""
    home = g["home"]
    roof = (g.get("roof") or "").lower()
    if roof in ("dome", "closed") or (home in INDOOR and roof != "open"):
        return {"kind": "dome"}
    if g.get("neutral") or home not in STADIUMS:
        return None
    lat, lon = STADIUMS[home]
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={lat}&longitude={lon}"
           "&hourly=temperature_2m,precipitation_probability,weather_code,wind_speed_10m"
           "&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=America%2FNew_York"
           f"&start_date={g['day']}&end_date={g['day']}")
    try:
        hourly = download_json(url)["hourly"]
        hour = int((g.get("time") or "13:00").split(":")[0])

        def at(i):
            return {
                "hour": hourly["time"][i][-5:],
                "kind": weather_kind(int(hourly["weather_code"][i] or 0)),
                "temp": round(hourly["temperature_2m"][i]),
                "wind": round(hourly["wind_speed_10m"][i]),
                "rainChance": hourly["precipitation_probability"][i],
            }

        last = len(hourly["time"]) - 1
        kickoff = at(min(hour, last))
        kickoff["hours"] = [at(i) for i in range(min(hour, last), min(hour + 4, last + 1))]
        return kickoff
    except Exception as err:
        print(f"    Open-Meteo didn't answer for {g['away']} @ {home} ({err}), trying the National Weather Service")
        try:
            return nws_weather(lat, lon, g)
        except Exception as err2:
            print(f"    no forecast for {g['away']} @ {home} ({err2})")
            return None


def nws_weather(lat, lon, g):
    """Backup forecast from the US National Weather Service (free, no key)."""
    def get(url):
        req = urllib.request.Request(url, headers={"User-Agent": "CrazyBuild (sports research site)", "Accept": "application/geo+json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    hourly_url = get(f"https://api.weather.gov/points/{lat:.4f},{lon:.4f}")["properties"]["forecastHourly"]
    periods = get(hourly_url)["properties"]["periods"]

    def kind_of(text):
        t = (text or "").lower()
        if "thunder" in t: return "storm"
        if "snow" in t or "flurr" in t or "sleet" in t: return "snow"
        if "rain" in t or "shower" in t or "drizzle" in t: return "rain"
        if "fog" in t: return "fog"
        if "sunny" in t or "clear" in t: return "sun"
        return "cloud"

    from zoneinfo import ZoneInfo
    kick = datetime.fromisoformat(f"{g['day']}T{g.get('time') or '13:00'}").replace(tzinfo=ZoneInfo("America/New_York"))
    # first hour block that contains kickoff (NWS times carry their own time zone)
    idx = next((i for i, p in enumerate(periods)
                if datetime.fromisoformat(p["endTime"]) > kick), None)
    if idx is None:
        return None

    def at(p):
        wind = int(re.findall(r"\d+", p.get("windSpeed") or "0")[-1]) if re.findall(r"\d+", p.get("windSpeed") or "") else 0
        return {"hour": p["startTime"][11:16], "kind": kind_of(p.get("shortForecast")),
                "temp": p.get("temperature"), "wind": wind,
                "rainChance": ((p.get("probabilityOfPrecipitation") or {}).get("value") or 0)}
    kickoff = at(periods[idx])
    kickoff["hours"] = [at(p) for p in periods[idx:idx + 4]]
    return kickoff


def optional_float(value):
    try:
        return None if value in ("", "NA", None) else float(value)
    except ValueError:
        return None


def optional_int(value):
    v = optional_float(value)
    return None if v is None else int(v)


def num(value):
    try:
        return float(value) if value not in ("", "NA", None) else 0.0
    except ValueError:
        return 0.0


def stat_values(row):
    """Turn one row of the stats file into the stats the site uses."""
    rush = num(row.get("rushing_yards"))
    rec_yds = num(row.get("receiving_yards"))
    tds = num(row.get("rushing_tds")) + num(row.get("receiving_tds"))
    return {
        "Pass Yds": num(row.get("passing_yards")),
        "Pass TDs": num(row.get("passing_tds")),
        "Rush Yds": rush,
        "Rec Yds": rec_yds,
        "Receptions": num(row.get("receptions")),
        "Rush + Rec Yds": rush + rec_yds,
        "Anytime TD": 1.0 if tds > 0 else 0.0,
        "Rush + Rec TDs": tds,
    }


# =========================================================
# PRIZEPICKS LINES (optional) through the OddsPapi data service
# Needs a free key from oddspapi.io, saved in oddspapi_key.txt next to this
# script, or in the ODDSPAPI_KEY setting (GitHub secret). Without a key this
# whole part is skipped. The paid plan has ~5,000 requests a month (shared with
# the NBA side); MONTHLY_BUDGET keeps count so it never goes over.
# =========================================================
ODDS_BASE = "https://api.oddspapi.io/v4"
NFL_SPORT, NFL_TOURNAMENT = 14, 31
MONTHLY_BUDGET = 4500                      # paid plan: ~5,000 a month (keeps room for NBA later)
FIXTURES_EVERY_HOURS = 48                  # the schedule (8 days ahead) rarely changes: every 2 days
# Each game's lines are pulled twice: ~2.5 days out (the opening line) and a few
# hours before kickoff (the closing line), plus checks in between (LINE_PULLS_AT_HOURS).
# Spare requests fill in past weeks' lines from OddsPapi's history (see backfill_history).
LINE_PULLS_AT_HOURS = [72, 48, 36, 24, 18, 12, 8, 5, 3, 1.5]   # paid plan: check often so moves show up within hours
MID_PULL = None      # (free plan only: held back the day-before check)
PP_STATS = [                               # PrizePicks market name -> our stat
    (r"rush(ing)?\s*\+\s*rec(eiving)?\s*(yards|yds)|rush\s*\+\s*rec\s*yds", "Rush + Rec Yds"),
    (r"pass(ing)?\s*(touchdowns|tds?)|^td\s*passes", "Pass TDs"),
    (r"pass(ing)?\s*(yards|yds)", "Pass Yds"),
    (r"rush(ing)?\s*(yards|yds)", "Rush Yds"),
    (r"rec(eiving)?\s*(yards|yds)", "Rec Yds"),
    (r"^receptions$|^receptions\b", "Receptions"),
    (r"rush(ing)?\s*\+\s*rec(eiving)?\s*(touchdowns|tds?)|^touchdowns$|^tds?$|anytime", "Rush + Rec TDs"),
    (r"^sacks$", "Sacks"),
]


def oddspapi_key(here):
    key = os.environ.get("ODDSPAPI_KEY", "").strip()
    path = os.path.join(here, "oddspapi_key.txt")
    if not key and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    return key


def _market_stat(market_name):
    """OddsPapi market name -> our stat (only full-game lines), or None."""
    raw = (market_name or "").lower()
    # Full-game lines say "(incl. overtime)". The others are 1st half / 1st quarter lines.
    if "overtime" not in raw or "longest" in raw:   # skip 1st-half lines and "longest play" props
        return None
    mname = re.sub(r"^over\s*under\s*player\s*", "", raw)
    mname = re.sub(r"\(.*?\)", "", mname).strip()
    return next((s for pat, s in PP_STATS if re.search(pat, mname)), None)


def pick_standard(vals, player=None, stat=None):
    """PrizePicks often posts 2-3 lines for one prop: an easier "goblin", the
    standard, and a harder "demon". The standard sits closest to what he
    usually does, so pick the line nearest his last-10 average. Without
    enough games, take the middle one."""
    vals = sorted(set(v for v in vals if v is not None))
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    if stat and (stat.endswith("TDs") or stat in ("Anytime TD", "Sacks")):
        return vals[0]                     # 0.5 is the standard; 1.5+ is the "demon"
    games = (player or {}).get("games") or []
    nums = [g.get(stat) for g in games[:10] if isinstance(g.get(stat), (int, float))]
    if stat and len(nums) >= 3 and not stat.endswith("TDs") and stat not in ("Anytime TD", "Sacks"):
        avg = sum(nums) / len(nums)
        return min(vals, key=lambda v: (abs(v - avg), v))
    return vals[len(vals) // 2]


def _week_of(schedule, team, start_iso):
    """Which week a game kicking off at start_iso was, for this team."""
    try:
        st = datetime.fromisoformat(str(start_iso).replace("Z", "+00:00"))
    except Exception:
        return None
    for wk, away, home, ko in schedule or []:
        if team in (away, home):
            k = datetime.strptime(ko, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            if abs((k - st).total_seconds()) < 14 * 3600:
                return wk
    return None


PP_ALTS = {}   # "playerId|stat" -> every line PrizePicks posts for it (goblin, standard, demon), for Jim Bot's screenshot check
PP_AT = {}          # "id|stat" -> when its PrizePicks line was last checked


def prizepicks_lines(players, here, schedule=None):
    """Returns ({"playerId|stat": line}, note, updated, {"playerId|stat": kickoff}, backfilled).

    backfilled = [(name, stat, kickoff, open_line, close_line)] read from OddsPapi's
    history for games already played (filled in slowly with spare monthly requests).
    Uses a cache so most runs make zero requests."""
    key = oddspapi_key(here)
    cache_path = os.path.join(here, "prizepicks_cache.json")
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    cache.setdefault("usage", {})
    cache.setdefault("fixtures", {"at": 0, "list": []})
    cache.setdefault("lines", {})            # fixtureId -> {"at": time, "props": [...]}
    cache.setdefault("markets", {"at": 0, "map": {}})
    cache.setdefault("plnames", {})          # OddsPapi player id -> name (learned from live lines)
    cache.setdefault("backfill", {"weeks": {}, "raw": {}})
    if not key:
        return {}, "no key (add oddspapi_key.txt to turn on PrizePicks lines)", "", {}, []

    month = datetime.now().strftime("%Y-%m")
    used = cache["usage"].get(month, 0)
    now = time.time()
    last_call = [0.0]

    def call(path, **params):
        nonlocal used
        if used >= MONTHLY_BUDGET:
            raise RuntimeError(f"monthly budget reached ({used} requests)")
        # OddsPapi answers "too many requests" (429) if calls come back to back
        wait = 1.5 - (time.time() - last_call[0])
        if wait > 0:
            time.sleep(wait)
        last_call[0] = time.time()
        params["apiKey"] = key
        url = f"{ODDS_BASE}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": "sleeperbuild"})
        used += 1
        cache["usage"][month] = used
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    note = ""
    try:
        # Market catalogue: what each market ID means (refresh weekly)
        if now - cache["markets"]["at"] > 7 * 86400 or not cache["markets"]["map"]:
            cat = call("/markets")
            items = cat if isinstance(cat, list) else cat.get("markets", cat.get("data", []))
            mmap = {}
            for m in items or []:
                mid = str(m.get("marketId", m.get("id", "")))
                outs = {str(o.get("outcomeId", o.get("id"))): (o.get("outcomeName") or o.get("name") or "")
                        for o in (m.get("outcomes") or [])}
                mmap[mid] = {"name": m.get("marketName") or m.get("name") or "", "line": m.get("handicap"), "outcomes": outs}
            cache["markets"] = {"at": now, "map": mmap}

        # This week's NFL games (refresh twice a day)
        if now - cache["fixtures"]["at"] > FIXTURES_EVERY_HOURS * 3600:
            start = datetime.now(timezone.utc)
            fx = call("/fixtures", sportId=NFL_SPORT, tournamentId=NFL_TOURNAMENT,
                      **{"from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "to": (start + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")})
            items = fx if isinstance(fx, list) else fx.get("fixtures", fx.get("data", []))
            cache["fixtures"] = {"at": now, "list": [
                {"id": f.get("fixtureId"), "start": f.get("startTime"), "hasOdds": f.get("hasOdds", True),
                 "teams": [f.get("participant1Name", ""), f.get("participant2Name", "")]} for f in items or []]}

        # Lines for games starting soon
        for f in cache["fixtures"]["list"]:
            if not f.get("id") or not f.get("hasOdds", True):
                continue
            try:
                ks = datetime.fromisoformat(str(f["start"]).replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            hours_away = (ks - now) / 3600
            prev = cache["lines"].get(f["id"], {})
            # Which pull is due: the smallest checkpoint we've reached and haven't done yet
            mid_ok = cache["backfill"].get("done") and _month_spare(used) > 0
            pulls = [h for h in LINE_PULLS_AT_HOURS if h != MID_PULL or mid_ok]
            due = [h for h in pulls if hours_away <= h]
            stage = min(due) if due else None
            if 0 < hours_away and stage is not None and stage < prev.get("stage", 10**6):
                # One game failing shouldn't stop the rest: on "too many requests"
                # wait and try once more, otherwise skip it until the next run.
                odds = None
                for attempt in (1, 2):
                    try:
                        odds = call("/odds", fixtureId=f["id"], bookmakers="prizepicks")
                        break
                    except Exception as err:
                        if "monthly budget" in str(err):
                            raise
                        if attempt == 1 and "429" in str(err):
                            time.sleep(8)
                            continue
                        print(f"    lines for {' vs '.join(f.get('teams') or [])} didn't work ({err}), next run tries again")
                        note = note or f"some games skipped this run: {err}"
                        break
                if odds is None:
                    continue
                props = []
                pp = ((odds.get("bookmakerOdds") or {}).get("prizepicks") or {}).get("markets") or {}
                for mid, market in pp.items():
                    info = cache["markets"]["map"].get(str(mid), {})
                    for oid, outcome in (market.get("outcomes") or {}).items():
                        side = info.get("outcomes", {}).get(str(oid), "")
                        if side and not side.lower().startswith("over"):
                            continue                     # one side is enough to read the line
                        for plid, leg in (outcome.get("players") or {}).items():
                            if str(plid) == "0" or not leg.get("active", True):
                                continue
                            props.append({"player": leg.get("playerName", ""), "market": info.get("name", ""),
                                          "line": info.get("line"), "pid": str(plid)})
                            if leg.get("playerName"):
                                cache["plnames"][str(plid)] = leg["playerName"]
                if not props and prev.get("props"):
                    props = prev["props"]                # nothing new posted: keep what we had
                cache["lines"][f["id"]] = {"at": now, "start": f["start"], "props": props, "stage": stage}

        # Past weeks' lines from OddsPapi's history (spare requests only).
        # Its own errors (like "too many requests") just wait for the next run.
        try:
            backfill_history(call, cache, schedule, lambda: used)
        except Exception as err:
            print(f"    backfill paused: {err}")
    except Exception as err:
        note = f"stopped early: {err}"

    # Forget games that already started a day ago
    cache["lines"] = {k: v for k, v in cache["lines"].items()
                      if str(v.get("start", "")) >= (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")}
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(cache, f)

    # Match PrizePicks names ("Last, First") and stats to our players
    def key_name(n):
        if "," in n:
            last, first = n.split(",", 1)
            n = f"{first.strip()} {last.strip()}"
        n = re.sub(r"[.'’]", "", n.lower())
        return re.sub(r"\s+(jr|sr|ii|iii|iv)$", "", n).strip()
    by_name = defaultdict(list)
    for p in players.values():
        by_name[key_name(p["name"] or "")].append(p)

    found = defaultdict(list)          # several lines for one prop = goblin / standard / demon
    starts = {}
    for fx in cache["lines"].values():
        for prop in fx["props"]:
            stat = _market_stat(prop["market"])
            if not stat or prop["line"] is None:
                continue
            for p in by_name.get(key_name(prop["player"]), []):
                found[f"{p['id']}|{stat}"].append(float(prop["line"]))
                starts[f"{p['id']}|{stat}"] = fx.get("start")
                PP_AT[f"{p['id']}|{stat}"] = int(fx.get("at") or 0)     # when this game's lines were last checked
    out = {}
    for k, vals in found.items():
        pid, stat = k.split("|", 1)
        out[k] = pick_standard(vals, players.get(pid), stat)    # the standard line, not a goblin/demon
        if len(set(vals)) > 1:
            PP_ALTS[k] = sorted(set(vals))
        if k.endswith("|Rush + Rec TDs") and out[k] == 0.5:
            out[k.replace("Rush + Rec TDs", "Anytime TD")] = 0.5
            starts[k.replace("Rush + Rec TDs", "Anytime TD")] = starts.get(k)
    # Backfilled past lines, matched to our players by name
    backfilled = []
    for fid, rows in cache["backfill"]["raw"].items():
        for r in rows:
            name = r.get("name") or cache["plnames"].get(r.get("pid", ""), "")
            for p in by_name.get(key_name(name), []) if name else []:
                op = pick_standard(r.get("opens") or [r["open"]], p, r["stat"])
                cl = pick_standard(r.get("closes") or [r["close"]], p, r["stat"])
                backfilled.append((p["id"], r["stat"], r["start"], op, cl))
    used_now = cache["usage"].get(month, 0)
    newest = max([v.get("at", 0) for v in cache["lines"].values()] or [0])
    updated = datetime.fromtimestamp(newest).strftime("%b %d, %I:%M %p") if newest else ""
    return out, note or f"{len(out)} lines · {used_now}/{MONTHLY_BUDGET} requests used this month", updated, starts, backfilled

# How many requests the regular line pulls need per day (so backfill never eats into them)
def _daily_need(pulls=None):
    return (pulls or len(LINE_PULLS_AT_HOURS) - 1) * 16 / 7 + 24 / FIXTURES_EVERY_HOURS


def _month_spare(used):
    """Requests left this month after the must-have pulls (opening + closing lines)."""
    now = datetime.now(timezone.utc)
    days_left = (datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc) - now).days + 1
    return MONTHLY_BUDGET - used - int(_daily_need() * days_left + 0.999) - 5


BACKFILL_WEEKS = 18           # paid plan: fill in every finished week this season
BACKFILL_PER_RUN = 15          # the history endpoint wants 5 seconds between calls


def backfill_history(call, cache, schedule, used_now):
    """Fill in PrizePicks lines for games already played, from OddsPapi's history.

    Only spends requests the month can spare after the regular pulls, a few per
    run, newest weeks first. Results go in cache["backfill"]["raw"][fixtureId].
    """
    if not schedule:
        return
    now = datetime.now(timezone.utc)
    spare = lambda: _month_spare(used_now())
    bf = cache["backfill"]
    if bf.get("v") != 2:                   # v2 keeps every posted line so the standard one can be picked
        bf.update({"weeks": {}, "raw": {}, "done": False, "v": 2})
        print("    redoing past weeks with better goblin/demon handling")
    # finished weeks: every game kicked off 6+ hours ago
    by_week = defaultdict(list)
    for wk, away, home, ko in schedule:
        by_week[wk].append(datetime.strptime(ko, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc))
    upcoming = min([w for w, ks in by_week.items() if max(ks) > now] or [99])
    before = bf.setdefault("before", upcoming)        # weeks from here on are recorded live
    done_weeks = sorted([w for w, ks in by_week.items() if max(ks) < now - timedelta(hours=6) and w < before], reverse=True)[:BACKFILL_WEEKS]
    calls = 0
    for wk in done_weeks:
        w = bf["weeks"].setdefault(str(wk), {"fixtures": None, "done": []})
        if w["fixtures"] is None:
            if spare() <= 0:
                return
            time.sleep(6)                     # OddsPapi wants a pause between calls
            ks = by_week[wk]
            fx = call("/fixtures", sportId=NFL_SPORT, tournamentId=NFL_TOURNAMENT,
                      **{"from": (min(ks) - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "to": (max(ks) + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")})
            items = fx if isinstance(fx, list) else fx.get("fixtures", fx.get("data", []))
            w["fixtures"] = [{"id": f.get("fixtureId"), "start": f.get("startTime")} for f in items or [] if f.get("fixtureId")]
            print(f"    backfill week {wk}: {len(w['fixtures'])} games")
        for f in w["fixtures"]:
            if f["id"] in w["done"]:
                continue
            if calls >= BACKFILL_PER_RUN or spare() <= 0:
                return
            time.sleep(6)                     # the history endpoint allows one call every 5 seconds
            calls += 1
            try:
                hist = call("/historical-odds", fixtureId=f["id"], bookmakers="prizepicks")
                rows = _parse_history(hist, cache, f["start"])
                bf["raw"][f["id"]] = rows
                named = sum(1 for r in rows if r.get("name") or cache["plnames"].get(r["pid"]))
                print(f"    backfill week {wk} game {f['id']}: {len(rows)} lines ({named} with names)")
                if not rows:   # show the shape once, to help fix the reader if OddsPapi changes it
                    print("      sample:", json.dumps(hist)[:400])
            except Exception as err:
                print(f"    backfill {f['id']} didn't work ({err})")
                if "429" in str(err):
                    return                    # too fast: same game gets tried next run
                if "404" not in str(err):
                    continue                  # a hiccup: try this game again next run
            w["done"].append(f["id"])
    if all(bf["weeks"].get(str(wk), {}).get("fixtures") is not None and
           len(bf["weeks"][str(wk)]["done"]) >= len(bf["weeks"][str(wk)]["fixtures"]) for wk in done_weeks):
        if not bf.get("done"):
            print("    backfill finished: turning on the day-before line check")
        bf["done"] = True


def _parse_history(hist, cache, start):
    """History for one game -> [{pid, name, stat, open, close, start}].

    Each market is one line (e.g. 235.5 pass yards); a player's snapshots under it
    say when PrizePicks had it up. Opening line = the first one posted;
    closing line = the one still up at the end."""
    pp = ((hist or {}).get("bookmakers") or {}).get("prizepicks") or {}
    seen = defaultdict(list)       # (pid, stat) -> [(first time, last time, active at end, line)]
    names = {}
    for mid, market in (pp.get("markets") or {}).items():
        info = cache["markets"]["map"].get(str(mid), {})
        stat = _market_stat(info.get("name", ""))
        if not stat or info.get("line") is None:
            continue
        for oid, outcome in (market.get("outcomes") or {}).items():
            side = info.get("outcomes", {}).get(str(oid), "")
            if side and not side.lower().startswith("over"):
                continue
            for plid, snaps in (outcome.get("players") or {}).items():
                if str(plid) == "0":
                    continue
                snaps = snaps if isinstance(snaps, list) else [snaps]
                snaps = [x for x in snaps if isinstance(x, dict)]
                if not snaps:
                    continue
                for x in snaps:
                    if x.get("playerName"):
                        names[str(plid)] = x["playerName"]
                times = sorted(str(x.get("createdAt", "")) for x in snaps)
                last = max(snaps, key=lambda x: str(x.get("createdAt", "")))
                seen[(str(plid), stat)].append((times[0], times[-1], last.get("active", True), float(info["line"])))
    rows = []
    for (pid, stat), lines in seen.items():
        lines.sort()
        first_t = lines[0][0]
        opening = sorted(l for (t0, t1, a, l) in lines if t0[:13] <= first_t[:13]) or [lines[0][3]]
        closing = sorted(l for (t0, t1, a, l) in lines if a) or sorted(l for (*_, l) in lines)
        rows.append({"pid": pid, "name": names.get(pid, ""), "stat": stat, "start": start,
                     "opens": opening, "closes": closing,
                     "open": opening[len(opening) // 2], "close": closing[len(closing) // 2]})
    return rows


LINE_HISTORY_FILE = "line_history.json"


def update_line_history(here, season, players, schedule, pp_lines, starts, backfilled, backfill_before=None):
    """Every PrizePicks line by week: {"playerId|stat": {"13": [opening, latest]}}.

    Kept between runs in line_history.json (the workflow caches it). If that file
    is ever lost, it starts again from the copy the live site is showing."""
    path = os.path.join(here, LINE_HISTORY_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            hist = json.load(f)
    except Exception:
        hist = None
    if not hist or hist.get("season") != season:
        hist = {"season": season, "lines": {}}
        try:
            req = urllib.request.Request(SITE_DATA_URL, headers={"User-Agent": "slip-builder"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8")
            old = json.loads(text[text.index("{"):text.rstrip().rstrip(";").rindex("}") + 1])
            if old.get("season") == season and old.get("ppHistory"):
                hist["lines"] = old["ppHistory"]
                print(f"  picked up {len(hist['lines'])} line histories from the live site")
        except Exception as err:
            print(f"  (starting a new line history: {err})")
    lines = hist["lines"]
    if hist.get("bf_v") != 2 and backfill_before:
        for v in lines.values():
            for wk in [w for w in v if int(w) < backfill_before]:
                del v[wk]
        hist["bf_v"] = 2
        print(f"  cleared backfilled weeks before {backfill_before} (refilling with the standard lines)")
    # backfilled past games (don't overwrite what we saw live)
    for pid, stat, start, op, cl in backfilled:
        if pid not in players:
            continue
        wk = _week_of(schedule, players[pid]["team"], start)
        if wk is None:
            continue
        lines.setdefault(f"{pid}|{stat}", {}).setdefault(str(wk), [op, cl])
    # this week's lines as we see them now
    for pid_stat, line in pp_lines.items():
        pid = pid_stat.split("|")[0]
        if pid not in players or not starts.get(pid_stat):
            continue
        wk = _week_of(schedule, players[pid]["team"], starts[pid_stat])
        if wk is None:
            continue
        cur = lines.setdefault(pid_stat, {}).get(str(wk))
        lines[pid_stat][str(wk)] = [cur[0] if cur else line, line]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(hist, f)
    weeks = sorted({w for v in lines.values() for w in v}, key=int)
    print(f"  line history: {len(lines)} props, weeks {', '.join(weeks) or 'none yet'}")
    return lines


def main():
    season = current_season()
    print(f"Season: {season}")

    # ---------- 1. Player game logs ----------
    print("\n1) Player stats")
    rows = download_csv([
        f"{BASE}/stats_player/stats_player_week_{season}.csv",
        f"{BASE}/player_stats/player_stats_{season}.csv",
    ])
    if not rows:
        print("\nCould not download player stats. Send this whole window to Claude.")
        sys.exit(1)

    rows = [r for r in rows if r.get("season_type", "REG") in ("REG", "POST")]
    print(f"  got {len(rows)} rows")

    players = {}
    def_totals = defaultdict(lambda: defaultdict(float))  # (opp, pos) -> stat totals
    def_games = defaultdict(set)                          # (opp, pos) -> weeks

    sacks_allowed = defaultdict(float)   # offense team -> sacks it gave up
    offense_weeks = defaultdict(set)

    for r in rows:
        pos = r.get("position", "")
        team = r.get("team") or r.get("recent_team") or ""
        if num(r.get("sacks_suffered")):
            sacks_allowed[team] += num(r.get("sacks_suffered"))
        if pos in POSITIONS:
            offense_weeks[team].add(int(num(r.get("week"))))

        # Pass rushers: keep their sacks and QB hits
        if pos not in POSITIONS and r.get("position_group") in DEF_GROUPS:
            pid = r.get("player_id")
            d = players.setdefault(pid, {
                "id": pid,
                "name": r.get("player_display_name") or r.get("player_name"),
                "pos": pos, "team": team, "games": [], "defense": True,
            })
            d["team"] = team
            d["games"].append({"week": int(num(r.get("week"))), "opp": r.get("opponent_team", ""),
                               "Sacks": num(r.get("def_sacks")), "QB Hits": num(r.get("def_qb_hits")),
                               "Touches": num(r.get("def_sacks")) + 0.5 * num(r.get("def_qb_hits"))})
            continue
        if pos not in POSITIONS:
            continue
        team = r.get("team") or r.get("recent_team") or ""
        opp = r.get("opponent_team", "")
        week = int(num(r.get("week")))
        stats = stat_values(r)

        pid = r.get("player_id")
        p = players.setdefault(pid, {
            "id": pid,
            "name": r.get("player_display_name") or r.get("player_name"),
            "pos": pos,
            "team": team,
            "games": [],
        })
        p["team"] = team  # latest team wins (handles trades)
        p["games"].append({"week": week, "opp": opp, **stats,
                           # pass attempts + carries + targets = how involved he was
                           "Touches": num(r.get("attempts")) + num(r.get("carries")) + num(r.get("targets")),
                           # QBs: times sacked (for pass rushers' sack props)
                           **({"Sacked": num(r.get("sacks_suffered"))} if pos == "QB" else {}),
                           # how he scored (only when he did): rushing / receiving TDs,
                           # so Slip Autopsy can say who scored instead
                           **({"rTD": num(r.get("rushing_tds"))} if num(r.get("rushing_tds")) else {}),
                           **({"cTD": num(r.get("receiving_tds"))} if num(r.get("receiving_tds")) else {})})

        # What each defense has allowed to each position
        for stat, value in stats.items():
            def_totals[(opp, pos)][stat] += value
        def_games[(opp, pos)].add(week)

    # Only keep defenders who actually get after the QB
    for pid in [pid for pid, p in players.items() if p.get("defense")]:
        g = players[pid]["games"]
        if sum(x["Sacks"] for x in g) < 1 and sum(x["QB Hits"] for x in g) < 4:
            del players[pid]

    for p in players.values():
        p["games"].sort(key=lambda g: g["week"], reverse=True)  # newest first
        p["games"] = p["games"][:GAMES_KEPT]

    # ---------- 2. Defense ranks ----------
    # rank 1 = allows the FEWEST of that stat to that position (toughest)
    def_ranks = defaultdict(dict)
    stat_names = list(stat_values({}).keys())
    for pos in POSITIONS:
        teams = [t for (t, p) in def_totals if p == pos and t]
        for stat in stat_names:
            per_game = {t: def_totals[(t, pos)][stat] / max(len(def_games[(t, pos)]), 1) for t in teams}
            ordered = sorted(per_game, key=lambda t: per_game[t])
            for rank, t in enumerate(ordered, start=1):
                def_ranks[t].setdefault(pos, {})[stat] = rank

    # Sacks: rank the OFFENSE a pass rusher faces. Rank 1 = gives up the fewest sacks.
    per_game = {t: sacks_allowed[t] / max(len(offense_weeks[t]), 1) for t in offense_weeks if t}
    def_positions = {p["pos"] for p in players.values() if p.get("defense")}
    for rank, t in enumerate(sorted(per_game, key=lambda t: per_game[t]), start=1):
        for pos in def_positions:
            def_ranks[t].setdefault(pos, {})["Sacks"] = rank

    # ---------- 3. Schedule: next game per team + this week's games ----------
    print("\n2) Schedule")
    games = download_csv([GAMES_URL]) or []
    season_games = [g for g in games if str(g.get("season")) == str(season)]
    unplayed = lambda g: g.get("home_score") in ("", "NA", None)

    next_game = {}
    upcoming = sorted([g for g in season_games if unplayed(g)],
                      key=lambda g: (g.get("gameday", ""), g.get("gametime", "")))
    for g in upcoming:
        home, away = g.get("home_team"), g.get("away_team")
        info = {"day": g.get("gameday", ""), "time": g.get("gametime", ""), "week": g.get("week", "")}
        next_game.setdefault(home, {**info, "opp": away, "home": True})
        next_game.setdefault(away, {**info, "opp": home, "home": False})

    # "This week" = every game in the week of the next unplayed game.
    # When that week is nearly done (only Monday night left), the next
    # week's games are added too, so Thursday and Sunday show up early.
    week_games = []
    if upcoming:
        this_week = upcoming[0].get("week")
        weeks = {this_week}
        left = sum(1 for g in upcoming if g.get("week") == this_week)
        if left < 4:
            weeks.add(str(int(num(this_week)) + 1))
        print(f"  showing week(s) {', '.join(sorted(weeks, key=lambda w: int(num(w))))} ({left} game(s) left in week {this_week})")
        for g in season_games:
            if g.get("week") in weeks:
                score = lambda k: None if g.get(k) in ("", "NA", None) else int(num(g.get(k)))
                week_games.append({
                    "id": g.get("game_id", g.get("away_team", "") + g.get("home_team", "")),
                    "week": g.get("week"),
                    "away": g.get("away_team"), "home": g.get("home_team"),
                    "day": g.get("gameday", ""), "time": g.get("gametime", ""),
                    "awayScore": score("away_score"), "homeScore": score("home_score"),
                    "roof": g.get("roof", ""),
                    # Betting lines from the nflverse schedule (free consensus lines)
                    "odds": {
                        "awayML": optional_int(g.get("away_moneyline")),
                        "homeML": optional_int(g.get("home_moneyline")),
                        "spread": optional_float(g.get("spread_line")),   # + = home favored
                        "total": optional_float(g.get("total_line")),
                        "overOdds": optional_int(g.get("over_odds")),
                        "underOdds": optional_int(g.get("under_odds")),
                    },
                    "neutral": (g.get("location") or "").lower() == "neutral",
                })
        week_games.sort(key=lambda g: (g["day"], g["time"]))
    print(f"  {len(week_games)} games this week")

    teams = team_standings(season_games)
    for team, r in betting_records(season_games).items():
        if team in teams:
            teams[team].update(r)
    print(f"  standings for {len(teams)} teams")

    # Final margin of every game, so the site can split a player's games
    # into "his team was losing" vs "his team was winning" (game script)
    margin = {}
    at_home = {}                       # (team, week) -> True home / False road (neutral sites left out)
    for g in final_games(season_games):
        hs, as_ = int(num(g.get("home_score"))), int(num(g.get("away_score")))
        wk = int(num(g.get("week")))
        margin[(g.get("home_team"), wk)] = hs - as_
        margin[(g.get("away_team"), wk)] = as_ - hs
        if (g.get("location") or "").lower() != "neutral":
            at_home[(g.get("home_team"), wk)] = True
            at_home[(g.get("away_team"), wk)] = False
    for p in players.values():
        for g in p["games"]:
            m = margin.get((p["team"], g["week"]))
            if m is None:                       # traded: look it up by opponent instead
                m = next((-v for (t, w), v in margin.items() if t == g["opp"] and w == g["week"]), None)
            if m is not None:
                g["margin"] = m
            h = at_home.get((p["team"], g["week"]))
            if h is None:                       # traded: his opponent was the other side
                h = at_home.get((g["opp"], g["week"]))
                h = None if h is None else not h
            if h is not None:
                g["home"] = 1 if h else 0

    for g in week_games:
        g["h2h"] = last_meetings(games, g["away"], g["home"], skip_id=g["id"])

    print("\n   Weather forecasts")
    for g in week_games:
        g["weather"] = game_weather(g) if g["homeScore"] is None else None

    # ---------- 4. Injury report (optional) ----------
    print("\n3) Injury report")
    injuries = {}
    inj_rows = download_csv([f"{BASE}/injuries/injuries_{season}.csv"]) or []

    # Only reports for each team's UPCOMING game count. A report from a game
    # that's already been played is old news: a player who was Out last week
    # isn't Out this week until this week's report says so.
    upcoming_week = {t: int(num(n["week"])) for t, n in next_game.items()}
    PRACTICE = {"full": "Full", "limited": "Limited", "did not": "DNP", "out": "DNP"}

    def practice_short(text):
        t = (text or "").lower()
        return next((v for k, v in PRACTICE.items() if t.startswith(k)), "")

    def clean(v):
        return "" if v in (None, "", "NA") else v

    team_injuries = defaultdict(list)
    practice = {}
    for r in inj_rows:
        team = r.get("team")
        if team not in upcoming_week or int(num(r.get("week"))) != upcoming_week[team]:
            continue
        status = clean(r.get("report_status"))
        prac = practice_short(r.get("practice_status"))
        injury = clean(r.get("report_primary_injury")) or clean(r.get("practice_primary_injury"))
        pid = r.get("gsis_id")
        if prac and pid:
            practice[pid] = {"status": prac, "when": clean(r.get("date_modified"))[:10]}
        if status:
            injuries[pid] = f"{status} ({injury})" if injury else status
        if status or prac:
            team_injuries[team].append({
                "name": r.get("full_name", ""),
                "pos": r.get("position", ""),
                "status": status or "Practice",
                "practice": prac,
                "injury": injury,
            })
    order = {"Out": 0, "Doubtful": 1, "Questionable": 2}
    for team in team_injuries:
        team_injuries[team].sort(key=lambda i: order.get(i["status"], 3))
    print(f"  {len(injuries)} players with a game status, {len(practice)} on practice reports (upcoming games only)")

    for pid, p in players.items():
        p["injury"] = injuries.get(pid, "")
        if pid in practice:
            p["practice"] = practice[pid]

    # ESPN's league-wide injury list: catches roster moves the weekly report
    # doesn't have (injured reserve, PUP, suspensions) and fresh Out tags.
    try:
        espn_injuries(players, team_injuries)
    except Exception as err:
        print(f"  ESPN injuries didn't work ({err})")

    # ---------- 5. Featured players: who actually gets the ball ----------
    # QB1, top 2 RBs, top 3 WRs, top TE per team, by recent usage
    # (pass attempts + carries + targets over their last 5 games),
    # plus the top 2 pass rushers (sacks + half a point per QB hit).
    how_many = {"QB": 1, "RB": 2, "WR": 3, "TE": 1, "DEF": 2}
    featured = defaultdict(list)
    by_team = defaultdict(list)
    last_played_week = max((g["week"] for p in players.values() for g in p["games"]), default=0)
    for p in players.values():
        if re.match(r"(out|injured reserve|suspen|pup)", p["injury"], re.I) or not p["games"]:
            continue
        if p["games"][0]["week"] < last_played_week - 2 and not p.get("practice"):
            continue                                       # hasn't played in a while (IR, benched), unless he's back practicing
        recent = p["games"][:5]
        p["usage"] = round(sum(g["Touches"] for g in recent) / max(len(recent), 1), 1)
        by_team[(p["team"], "DEF" if p.get("defense") else p["pos"])].append(p)
    for (team, pos), group in by_team.items():
        group.sort(key=lambda p: p["usage"], reverse=True)
        featured[team] += [p["id"] for p in group[:how_many[pos]]]

    # ---------- 5b. Past matchups vs this week's opponent ----------
    # Every game each player has had against the team he plays next:
    # earlier this season plus all of last season. Last season's file never
    # changes, so it's saved next to this script after the first download.
    print("\n4) Past matchups")
    here = os.path.dirname(os.path.abspath(__file__))
    cache = os.path.join(here, f"stats_{season - 1}.csv")
    prev_rows = None
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as f:
            prev_rows = list(csv.DictReader(f))
    else:
        prev_rows = download_csv([f"{BASE}/stats_player/stats_player_week_{season - 1}.csv"])
        if prev_rows:
            keep = ["player_id", "season", "week", "season_type", "opponent_team", "team", "passing_yards", "passing_tds",
                    "rushing_yards", "rushing_tds", "receiving_yards", "receiving_tds", "receptions", "def_sacks"]
            with open(cache, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=keep, extrasaction="ignore")
                w.writeheader()
                w.writerows(prev_rows)
    vs_rows = defaultdict(list)       # player id -> past games vs his next opponent
    for r in (prev_rows or []) + rows:
        pid = r.get("player_id")
        p = players.get(pid)
        if not p or p["team"] not in next_game:
            continue
        if r.get("opponent_team") != next_game[p["team"]]["opp"]:
            continue
        g = {"season": int(num(r.get("season"))), "week": int(num(r.get("week"))), "team": r.get("team", "")}
        g.update(stat_values(r))
        g["Sacks"] = num(r.get("def_sacks"))
        g = {k: v for k, v in g.items() if v or k in ("season", "week")}   # skip zeros to keep the file small
        vs_rows[pid].append(g)
    for pid, games in vs_rows.items():
        games.sort(key=lambda g: (g["season"], g["week"]), reverse=True)
        players[pid]["vs"] = games[:6]
    print(f"  {len(vs_rows)} players have played their next opponent before")

    # ---------- 5b2. Old teams (revenge games) ----------
    old_teams = defaultdict(set)
    for r in (prev_rows or []) + rows:
        p = players.get(r.get("player_id"))
        t = fix_team(r.get("team") or r.get("recent_team"))
        if p and t and t != p["team"]:
            old_teams[p["id"]].add(t)

    # ---------- 5b3. Birthdays, draft team, snap counts ----------
    print("\n4b) Player bios + snap counts")
    bio = download_csv([f"{BASE}/players/players.csv"]) or []
    pfr_to_id = {}
    for r in bio:
        p = players.get(r.get("gsis_id"))
        if not p:
            continue
        if r.get("birth_date") not in ("", "NA", None):
            p["born"] = r["birth_date"][:10]
        if r.get("jersey_number") not in ("", "NA", None):
            p["jersey"] = str(int(num(r["jersey_number"])))
        drafted = fix_team(r.get("draft_team"))
        if drafted and drafted not in ("NA",):
            p["drafted"] = drafted
            if drafted != p["team"]:
                old_teams[p["id"]].add(drafted)
        if r.get("pfr_id") not in ("", "NA", None):
            pfr_to_id[r["pfr_id"]] = p["id"]
    for pid, ts in old_teams.items():
        players[pid]["oldTeams"] = sorted(ts)
    print(f"  {sum(1 for p in players.values() if p.get('born'))} birthdays, {len(old_teams)} players with old teams")

    snaps = download_csv([f"{BASE}/snap_counts/snap_counts_{season}.csv"]) or []
    snap_pct = {}
    for r in snaps:
        pid = pfr_to_id.get(r.get("pfr_player_id"))
        if not pid or r.get("offense_pct") in ("", "NA", None):
            continue
        v = num(r.get("offense_pct"))
        snap_pct[(pid, int(num(r.get("week"))))] = round(v * 100 if v <= 1.0 else v)
    for p in players.values():
        for g in p["games"]:
            v = snap_pct.get((p["id"], g["week"]))
            if v is not None:
                g["snap"] = v
    print(f"  snap % for {len({k[0] for k in snap_pct})} players")

    # ---------- 5b2. Red zone / goal line work (play-by-play) ----------
    print("\n4c) Red zone work")
    rz, team_rz, team_targets = red_zone_work(season)
    for p in players.values():
        if p.get("defense"):
            continue
        for g in p["games"]:
            for k, v in rz.get((p["id"], g["week"]), {}).items():
                g[k] = v
            # his team's target totals that game (so the site can work out his share)
            if p["pos"] in ("WR", "TE", "RB"):
                for k, v in team_targets.get((g.get("opp"), g["week"]), {}).items():
                    g[k] = v
    print(f"  red-zone touches for {len({k[0] for k in rz})} players, {len(team_rz)} teams")

    # ---------- 5c. PrizePicks lines (only if you added a key) ----------
    print("\n5) PrizePicks lines")
    schedule = season_schedule(season_games)
    pp_lines, pp_note, pp_updated, pp_starts, pp_backfilled = prizepicks_lines(players, here, schedule)
    try:
        pp_before = json.load(open(os.path.join(here, "prizepicks_cache.json"))).get("backfill", {}).get("before")
    except Exception:
        pp_before = None
    print(f"  {pp_note}")

    # Featured players, take 2: once PrizePicks has posted a team's lines, the
    # guys with a real line come first (a backup QB starting tonight beats the
    # starter who isn't on the board). Teams with no lines yet keep usage order.
    try:
        has_line = {k.split("|", 1)[0] for k in pp_lines}
        swapped = []
        for (team, pos), group in by_team.items():
            if not any(p["id"] in has_line for p in by_team.get((team, "QB"), []) + by_team.get((team, "WR"), [])):
                continue                                       # this team's lines aren't up yet
            before = group[:how_many[pos]]
            ranked = sorted(group, key=lambda p: (p["id"] in has_line, p["usage"]), reverse=True)
            after = [p for p in ranked[:how_many[pos]] if p["id"] in has_line or p in before]
            if {p["id"] for p in after} != {p["id"] for p in before}:
                featured[team] = [i for i in featured[team] if i not in {p["id"] for p in before}] + [p["id"] for p in after]
                swapped += [f"{team} {pos}: {', '.join(p['name'] for p in after)} (was {', '.join(p['name'] for p in before)})"]
        if swapped:
            print("  featured players with real lines first:\n    " + "\n    ".join(swapped))
    except Exception as err:
        print(f"  featured re-check didn't work ({err})")
    try:
        pp_history = update_line_history(here, season, players, schedule, pp_lines, pp_starts, pp_backfilled, pp_before)
    except Exception as err:
        print(f"  line history didn't work ({err})")
        pp_history = {}

    # ---------- 5d. The Hub: news headlines ----------
    print("\n6) Hub news")
    try:
        hub = hub_news()
    except Exception as err:
        print(f"  hub news didn't work ({err})")
        hub = {}
    # NBA headlines for the NFL side's Hub: borrowed from the NBA data already on the site
    try:
        req = urllib.request.Request("https://antcwtd4-gif.github.io/sleeperbuild/nba.js", headers={"User-Agent": "sleeperbuild"})
        with urllib.request.urlopen(req, timeout=40) as r:
            txt = r.read().decode("utf-8")
        nba_hub = json.loads(txt[txt.index("=") + 1:].rstrip().rstrip(";")).get("hub") or {}
        hub["nba"] = nba_hub.get("nba", [])
        hub["fantasy_nba"] = nba_hub.get("fantasy", [])   # NBA fantasy news for the Fantasy tab
        print(f"  NBA headlines: {len(hub['nba'])} from the live site")
    except Exception as err:
        print(f"  NBA headlines didn't work ({err})")

    # ---------- 6. Save data.js ----------
    data = {
        "season": season,
        "updated": datetime.now().strftime("%b %d, %I:%M %p"),
        "updatedISO": datetime.now(timezone.utc).isoformat(timespec="seconds"),   # the page shows it in your own time zone
        "players": sorted(players.values(), key=lambda p: p["name"] or ""),
        "defRanks": def_ranks,
        "nextGame": next_game,
        "weekGames": week_games,
        "schedule": schedule,
        "teams": teams,   # record, last 5, streak, division + playoff race
        "featured": featured,
        "teamInjuries": team_injuries,
        "teamRz": team_rz,   # red-zone trips + TD rate, for offense and defense
        "ppLines": pp_lines,
        "ppAlts": PP_ALTS,
        "ppHistory": pp_history,   # PrizePicks line by week: {"id|stat": {"13": [opening, latest]}}
        "hub": hub,          # news headlines for the Hub page
        "ppNote": pp_note,
        "ppUpdated": pp_updated,
        "ppAt": PP_AT,       # when each prop's PrizePicks line was last checked (epoch seconds)
    }
    # Save next to this script, so it works no matter where it's run from
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.js")
    with open(out, "w", encoding="utf-8") as f:
        f.write("window.NFL_DATA = ")
        json.dump(data, f, separators=(",", ":"))
        f.write(";\n")

    print(f"\nDone! Saved {len(players)} players to data.js")


if __name__ == "__main__":
    main()
