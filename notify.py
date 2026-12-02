"""SleeperBuild phone alerts.

Runs in the GitHub workflow after update_data.py. For every phone that turned
alerts on, it checks the slips that phone is tracking and sends a notification:
  ✅/❌ a leg hits or misses (live ESPN box scores)
  💰 a slip cashes (or 😬 misses)
  🚫 a player on your slip is ruled out / goes on IR before his game
  📉📈 the PrizePicks line on one of your legs moves a lot before kickoff
Each alert is sent once (remembered in notify_sent.json, kept by the workflow cache).
Does nothing without the alerts server (push_url.txt + CLOUDFLARE_API_TOKEN).
"""
import base64
import calendar
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

HERE = os.path.dirname(os.path.abspath(__file__))
SENT_FILE = os.path.join(HERE, "notify_sent.json")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
ESPN_NBA = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ESPN_TEAM_FIX = {"WSH": "WAS", "LAR": "LA"}
MAX_PER_PHONE = 6                 # per run; anything more is rolled into one summary
CONTACT = "https://antcwtd4-gif.github.io/sleeperbuild/"


# ---------------------------------------------------------------- web push
def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text):
    text = str(text)
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encrypt(payload, p256dh, auth):
    """RFC 8291 (aes128gcm): encrypt one message for one phone."""
    ua_pub = unb64u(p256dh)
    secret = unb64u(auth)
    as_key = ec.generate_private_key(ec.SECP256R1())
    as_pub = as_key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    shared = as_key.exchange(ec.ECDH(), ua_key)
    ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=secret,
               info=b"WebPush: info\x00" + ua_pub + as_pub).derive(shared)
    salt = os.urandom(16)
    cek = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt, info=b"Content-Encoding: nonce\x00").derive(ikm)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub
    return header + body


def vapid_header(endpoint, keys):
    """The signed note that proves these alerts come from our server."""
    aud = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(endpoint))
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64u(json.dumps({"aud": aud, "exp": int(time.time()) + 12 * 3600, "sub": CONTACT}).encode())
    d = int.from_bytes(unb64u(keys["privateKey"]), "big")
    priv = ec.derive_private_key(d, ec.SECP256R1())
    r, s = decode_dss_signature(priv.sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{claims}.{sig}, k={keys['publicKey']}"


def send_push(sub, message, keys):
    """Returns 'ok', 'gone' (phone unsubscribed) or 'error'."""
    data = encrypt(json.dumps(message).encode(), sub["keys"]["p256dh"], sub["keys"]["auth"])
    req = urllib.request.Request(sub["endpoint"], data=data, method="POST", headers={
        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
        "TTL": "21600", "Urgency": "high", "Authorization": vapid_header(sub["endpoint"], keys)})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return "ok" if resp.status < 300 else "error"
    except urllib.error.HTTPError as err:
        if err.code in (404, 410):
            return "gone"
        print(f"    push failed {err.code}: {err.read()[:200]!r}")
        return "error"
    except Exception as err:
        print(f"    push failed: {err}")
        return "error"


# ---------------------------------------------------------------- data
def get_json(url, headers=None, data=None, method=None):
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "sleeperbuild", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def norm(n):
    n = re.sub(r"[.'’]", "", (n or "").lower())
    return re.sub(r"\s+(jr|sr|ii|iii|iv)$", "", n).strip()


def load_site_data(name="data.js"):
    text = open(os.path.join(HERE, name), encoding="utf-8").read()
    return json.loads(text[text.index("{"):text.rstrip().rstrip(";").rindex("}") + 1])


def nba_day(iso, day_one):
    """ESPN UTC start -> NBA day number (day 1 = Oct 1), by the US Eastern date."""
    from datetime import datetime, date, timedelta, timezone
    from zoneinfo import ZoneInfo
    d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York")).date()
    return (d - date.fromisoformat(day_one)).days + 1


def live_games(nba_day_one=None):
    """This week's games from ESPN: team -> {state, week, final, box}. NBA: today's games, "week" = day number."""
    games = {}
    nba = nba_day_one is not None
    base, fix = (ESPN_NBA, {}) if nba else (ESPN, ESPN_TEAM_FIX)
    try:
        board = get_json(f"{base}/scoreboard")
    except Exception as err:
        print(f"  ESPN scoreboard didn't work ({err})")
        return games
    week = (board.get("week") or {}).get("number")
    for ev in board.get("events") or []:
        comp = (ev.get("competitions") or [{}])[0]
        state = ((comp.get("status") or {}).get("type") or {}).get("state", "pre")
        teams = [fix.get(c["team"]["abbreviation"], c["team"]["abbreviation"]) for c in comp.get("competitors") or []]
        box = None
        if state in ("in", "post"):
            try:
                box = get_json(f"{base}/summary?event={ev['id']}").get("boxscore")
            except Exception as err:
                print(f"  ESPN box score {ev['id']} didn't work ({err})")
        wk = week
        if nba:
            try:
                wk = nba_day(ev.get("date") or comp.get("date"), nba_day_one)
            except Exception:
                wk = None
        info = {"state": state, "week": wk, "box": box, "teams": teams}
        for t in teams:
            games[t] = info
    return games


NBA_STATS = {"Points": ["PTS"], "Rebounds": ["REB"], "Assists": ["AST"], "3-PT Made": ["3PT"],
             "Pts+Rebs+Asts": ["PTS", "REB", "AST"], "Pts+Rebs": ["PTS", "REB"], "Pts+Asts": ["PTS", "AST"],
             "Rebs+Asts": ["REB", "AST"], "Blks+Stls": ["BLK", "STL"], "Steals": ["STL"], "Blocked Shots": ["BLK"], "Turnovers": ["TO"]}


def nba_box_value(box, name, stat):
    """NBA: one stat group per team (MIN, PTS, FG, 3PT, FT, REB, AST, TO, STL, BLK...)."""
    if not box:
        return None
    for team in box.get("players") or []:
        for group in team.get("statistics") or []:
            a = next((x for x in group.get("athletes") or [] if norm((x.get("athlete") or {}).get("displayName")) == norm(name)), None)
            if not a:
                continue
            labels, vals = group.get("labels") or [], a.get("stats") or []
            if not vals:
                return 0
            total = 0
            for lab in NBA_STATS.get(stat, []):
                try:
                    total += float(str(vals[labels.index(lab)]).split("-")[0])
                except (ValueError, IndexError):
                    pass
            return total
    return 0


def box_value(box, name, stat, nba=False):
    """A player's number so far for one stat, from an ESPN box score (None = not in the box yet)."""
    if nba:
        return nba_box_value(box, name, stat)
    if not box:
        return None
    found = False

    def val(category, label):
        nonlocal found
        for team in box.get("players") or []:
            group = next((s for s in team.get("statistics") or [] if s.get("name") == category), None)
            if not group:
                continue
            a = next((x for x in group.get("athletes") or [] if norm((x.get("athlete") or {}).get("displayName")) == norm(name)), None)
            if not a:
                continue
            found = True
            labels = group.get("labels") or []
            if label not in labels:
                return 0
            try:
                return float(str(a["stats"][labels.index(label)]).split("/")[0])
            except (ValueError, IndexError):
                return 0
        return 0

    v = {
        "Rec Yds": lambda: val("receiving", "YDS"),
        "Receptions": lambda: val("receiving", "REC"),
        "Rush Yds": lambda: val("rushing", "YDS"),
        "Rush + Rec Yds": lambda: val("rushing", "YDS") + val("receiving", "YDS"),
        "Pass Yds": lambda: val("passing", "YDS"),
        "Pass TDs": lambda: val("passing", "TD"),
        "Sacks": lambda: val("defensive", "SACKS"),
    }.get(stat, lambda: val("rushing", "TD") + val("receiving", "TD"))()
    return v if found else (0 if box else None)


def fmt(v):
    return str(int(v)) if float(v).is_integer() else str(v)


def big_move(stat, frm, diff, nba=False):
    if nba:
        return abs(diff) >= 1 if frm < 6 else abs(diff) >= max(1.5, frm * 0.08)
    if "Yds" in stat:
        return abs(diff) >= max(5, frm * 0.08)
    if stat == "Receptions" or stat == "Pass TDs":
        return abs(diff) >= 1 if stat == "Receptions" else abs(diff) >= 0.5
    return False


# ---------------------------------------------------------------- the alerts
def alerts_for(device, ctx):
    """Every alert this phone should get right now: [(key, message)].
    ctx = {"nfl": (data, games, players_by_id), "nba": (...)}: each leg uses its own sport's."""
    prefs = device.get("prefs") or {}
    want = lambda k: prefs.get(k, True)
    out = []
    if prefs.get("testAt"):                              # the "Send me a test" button
        out.append((f"test|{prefs['testAt']}", {"title": "🧪 SleeperBuild test alert",
            "body": "If you can read this, alerts work. You'll hear from us when your legs hit. 💰", "tag": "test"}))
    for slip in device.get("slips") or []:
        legs = slip.get("legs") or []
        states = []
        for leg in legs:
            lid, name, stat, team = leg.get("id", ""), leg.get("name", ""), leg.get("stat", ""), leg.get("team", "")
            line, side, week = leg.get("line"), leg.get("side"), leg.get("week")
            nba = str(lid).startswith("nba")
            if line is None or not lid or (("nba" if nba else "nfl") not in ctx):
                states.append("open")
                continue
            data, games, players_by_id = ctx["nba" if nba else "nfl"]
            pp = data.get("ppLines") or {}
            g = games.get(team)
            this_week = g and (week is None or g["week"] is None or int(week) == int(g["week"]))
            short = name.split(" ")[-1] if name else "Your leg"
            base = f"{slip.get('id')}|{lid}|{side}|{line}"
            # --- live / final
            if this_week and g["state"] in ("in", "post"):
                v = box_value(g["box"], name, stat, nba)
                final = g["state"] == "post"
                st = "open"
                if v is not None:
                    if side == "Over":
                        st = "hit" if v > line else ("miss" if final else "open")
                    else:
                        st = "miss" if v > line else ("hit" if final else "open")
                states.append(st)
                if want("legs") and st == "hit":
                    out.append((f"hit|{base}", {"title": f"✅ {name} hit!",
                        "body": f"{side} {fmt(line)} {stat}: {fmt(v)}{'' if final else ' and counting'}. ({slip.get('name', 'Your slip')})", "tag": f"leg-{lid}"}))
                if want("legs") and st == "miss":
                    out.append((f"miss|{base}", {"title": f"❌ {name} missed",
                        "body": f"{side} {fmt(line)} {stat}: finished with {fmt(v)}. ({slip.get('name', 'Your slip')})" if side == "Over" or final
                        else f"{side} {fmt(line)} {stat}: already at {fmt(v)}. ({slip.get('name', 'Your slip')})", "tag": f"leg-{lid}"}))
                continue
            states.append("open")
            # --- before his game: injuries and line moves (only for his next game)
            nxt = (data.get("nextGame") or {}).get(team) or {}
            if week is not None and nxt.get("week") is not None and int(week) != int(nxt["week"]):
                continue
            pl = players_by_id.get(lid.split("|")[0])
            if pl and want("injuries"):
                inj = pl.get("injury") or ""
                if re.match(r"(out|injured reserve|suspen|pup|doubtful)", inj, re.I):
                    out.append((f"inj|{base}|{inj.split(' ')[0]}", {"title": f"🚫 {name}: {inj}",
                        "body": f"He's on your {slip.get('name', 'slip')} ({side} {fmt(line)} {stat}). {'Most apps void the leg if he sits.' if not inj.lower().startswith('doubtful') else 'Big risk he sits. Check before kickoff.'}",
                        "tag": f"inj-{lid}"}))
            now = pp.get(lid)
            if want("lines") and now is not None and now != line:
                diff = now - line
                if big_move(stat, line, diff, nba):
                    good = (diff > 0) == (side == "Over")       # line moved past yours = you got the better number
                    out.append((f"line|{base}|{now}", {"title": f"{'📈' if diff > 0 else '📉'} {name} line moved {fmt(line)} → {fmt(now)}",
                        "body": f"You have {side} {fmt(line)} {stat}. " + ("You locked in the better number. 👍" if good
                                else f"It's {'easier' if side == 'Over' else 'harder'} now than when you locked in, which usually means news or money on the {'Under' if side == 'Over' else 'Over'}. Check on him before kickoff."),
                        "tag": f"line-{lid}"}))
        # --- the whole slip
        if legs and want("legs") and all(s in ("hit", "miss") for s in states):
            if all(s == "hit" for s in states):
                pay = slip.get("payout")
                entry = slip.get("entry")
                won = f" · ${fmt(round(entry * pay, 2))}" if entry and pay else ""
                out.append((f"cashed|{slip.get('id')}", {"title": f"💰 {slip.get('name', 'Your slip')} CASHED!",
                    "body": f"{len(legs)} for {len(legs)}{f' at {fmt(pay)}x' if pay else ''}{won}. Go collect. 🎉", "tag": f"slip-{slip.get('id')}"}))
            else:
                hits = states.count("hit")
                out.append((f"lost|{slip.get('id')}", {"title": f"😬 {slip.get('name', 'Your slip')} came up short",
                    "body": f"{hits} of {len(legs)} hit. On to the next one.", "tag": f"slip-{slip.get('id')}"}))
    return out


# ---------------------------------------------------------------- pregame check-in
PREGAME_WINDOW = (20, 100)           # minutes before kickoff (inactives come out ~90 min before)
RETURN_RE = re.compile(r"practic\w*\s+fully|full(y)?\s+practic|full participant|did everything|on track to play|expected to play|will play|returning|activated|cleared", re.I)


def player_status(pl, data, nba=False):
    """(level, text): level 0 = fine, 1 = worth a look, 2 = not playing."""
    if not pl:
        return 0, ""
    inj = pl.get("injury") or ""
    if re.match(r"(out|injured reserve|suspen|pup|inactive)", inj, re.I):
        return 2, inj
    if re.match(r"doubtful", inj, re.I):
        return 2, inj
    if re.match(r"questionable", inj, re.I):
        return 1, inj
    games = pl.get("games") or []
    if games and nba:
        days = ((data.get("teams") or {}).get(pl.get("team")) or {}).get("days") or []
        missed = sum(1 for d in days if d > games[0]["week"])
        note = (pl.get("note") or {}).get("t", "")
        if missed >= 2 and not RETURN_RE.search(note):
            return 1, f"has missed his team's last {missed} games"
        return 0, ""
    if games:
        team_last = max((p["games"][0]["week"] for p in data.get("players") or [] if p.get("team") == pl.get("team") and p.get("games")), default=0)
        gap = team_last - games[0]["week"]
        note = (pl.get("note") or {}).get("t", "")
        if gap >= 2 and not RETURN_RE.search(note):
            return 1, f"hasn't played since week {games[0]['week']}"
    return 0, ""


def pregame_alerts(device, ctx):
    """One check-in per slip, per kickoff, about an hour before."""
    now = time.time()
    kick = {}                                            # (sport, week, team) -> kickoff timestamp
    for sp, (data, _, _) in ctx.items():
        for wk, away, home, ko in data.get("schedule") or []:
            try:
                t = calendar.timegm(time.strptime(ko, "%Y-%m-%dT%H:%MZ"))
            except Exception:
                continue
            kick[(sp, int(wk), away)] = kick[(sp, int(wk), home)] = t
    out = []
    for slip in device.get("slips") or []:
        groups = {}
        for leg in slip.get("legs") or []:
            sp = "nba" if str(leg.get("id", "")).startswith("nba") else "nfl"
            if sp not in ctx:
                continue
            data = ctx[sp][0]
            wk = leg.get("week")
            t = kick.get((sp, int(wk), leg.get("team"))) if wk is not None else None
            if t is None:
                nxt = (data.get("nextGame") or {}).get(leg.get("team")) or {}
                t = kick.get((sp, int(nxt["week"]), leg.get("team"))) if nxt.get("week") is not None else None
            if t is None:
                continue
            mins = (t - now) / 60
            if PREGAME_WINDOW[0] <= mins <= PREGAME_WINDOW[1]:
                groups.setdefault(int(t), []).append(leg)
        for t, legs in groups.items():
            issues = []
            nba = all(str(l.get("id", "")).startswith("nba") for l in legs)
            for leg in legs:
                lsp = "nba" if str(leg.get("id", "")).startswith("nba") else "nfl"
                ldata, _, lplayers = ctx[lsp]
                level, text = player_status(lplayers.get(str(leg.get("id", "")).split("|")[0]), ldata, lsp == "nba")
                if level:
                    issues.append((level, leg, text))
            name = slip.get("name", "Your slip")
            mins = max(5, round((t - now) / 60 / 5) * 5)
            if not issues:
                msg = {"title": f"✅ {name}: everyone's good to go",
                       "body": f"{'Your guy in this game is' if len(legs) == 1 else 'Both your guys in this game are' if len(legs) == 2 else f'All {len(legs)} of your guys in this game are'} good to go. Kickoff in about {mins} min. Good luck! 🍀"}
            else:
                worst = max(i[0] for i in issues)
                last = lambda nm: re.sub(r"\s+(jr\.?|sr\.?|ii|iii|iv|v)$", "", nm or "", flags=re.I).split(" ")[-1]
                lines = [f"{'🚫' if lvl == 2 else '⚠️'} {last(leg.get('name'))}: {text}" for lvl, leg, text in sorted(issues, key=lambda x: -x[0])]
                msg = {"title": f"{'🚫' if worst == 2 else '⚠️'} {name}: check before {'tip-off' if nba else 'kickoff'}",
                       "body": " · ".join(lines[:3]) + (f" (+{len(lines) - 3} more)" if len(lines) > 3 else "")
                       + (". Most apps void a leg if he doesn't play." if worst == 2 else ". Starting lineups drop about 30 min before tip-off." if nba else ". Inactives drop about 90 min before kickoff.")}
            out.append((f"pregame|{slip.get('id')}|{t}", {**msg, "tag": f"pregame-{slip.get('id')}"}))
    return out


def main():
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    url_file = os.path.join(HERE, "push_url.txt")
    if not token or not os.path.exists(url_file):
        print("Phone alerts are off (no alerts server yet).")
        return
    base = open(url_file).read().strip()
    auth = {"Authorization": "Bearer " + hashlib.sha256(("sleeperbuild-alerts:" + token).encode()).hexdigest()}
    # errors the app hit on people's phones (so they can be fixed)
    try:
        for entry in get_json(base + "/logs", auth).get("logs") or []:
            print(f"  📱 app error: {entry.get('text', '')[:600]}")
    except Exception:
        pass
    keys = get_json(base + "/keys", auth)
    devices = get_json(base + "/devices", auth).get("devices") or []
    print(f"  {len(devices)} phone{'s' if len(devices) != 1 else ''} with alerts on")
    if not devices:
        return
    data = load_site_data()
    players_by_id = {p["id"]: p for p in data.get("players") or []}
    legs_all = [l for d in devices for s in d.get("slips") or [] for l in s.get("legs") or []]
    any_nfl = any(not str(l.get("id", "")).startswith("nba") for l in legs_all)
    any_nba = any(str(l.get("id", "")).startswith("nba") for l in legs_all)
    games = live_games() if any_nfl else {}
    nba_data, nba_players, nba_games = {}, {}, {}
    if any_nba:
        try:
            nba_data = load_site_data("nba.js")
            nba_players = {p["id"]: p for p in nba_data.get("players") or []}
            nba_games = live_games(nba_data.get("dayOne"))
        except Exception as err:
            print(f"  NBA alerts didn't work this run ({err})")
    ctx = {"nfl": (data, games, players_by_id)}
    if nba_players:
        ctx["nba"] = (nba_data, nba_games, nba_players)
    try:
        sent = json.load(open(SENT_FILE))
    except Exception:
        sent = {}
    gone, total = [], 0
    for dev in devices:
        seen_key = f"{dev['id']}|__seen"
        found = alerts_for(dev, ctx)
        if (dev.get("prefs") or {}).get("pregame", True):
            found += pregame_alerts(dev, ctx)
        todo = [(k, m) for k, m in found if f"{dev['id']}|{k}" not in sent]
        first_time = seen_key not in sent
        sent[seen_key] = int(time.time())
        if first_time:
            # a phone that just turned alerts on: what already happened isn't news (tests still go out)
            for key, _ in todo:
                if not key.startswith("test|"):
                    sent[f"{dev['id']}|{key}"] = int(time.time())
            todo = [(k, m) for k, m in todo if k.startswith("test|")]
        if not todo:
            continue
        send_list = todo
        if len(todo) > MAX_PER_PHONE:                 # don't blow up the phone: roll the rest into one
            extra = len(todo) - (MAX_PER_PHONE - 1)
            send_list = todo[:MAX_PER_PHONE - 1] + [("summary", {"title": f"🔔 {extra} more updates on your slips",
                                                                   "body": "Open SleeperBuild to see them all.", "tag": "summary"})]
        for key, msg in send_list:
            msg = {**msg, "url": "./#myslips"}
            res = send_push(dev["sub"], msg, keys)
            if res == "gone":
                gone.append(dev["id"])
                break
            if res == "ok":
                total += 1
        for key, _ in todo:                            # remember all of them, even the rolled-up ones
            sent[f"{dev['id']}|{key}"] = int(time.time())
    if gone:
        try:
            get_json(base + "/drop", {**auth, "Content-Type": "application/json"}, json.dumps({"ids": gone}).encode(), "POST")
        except Exception as err:
            print(f"  couldn't clear old phones ({err})")
    cutoff = time.time() - 14 * 86400                 # forget alerts after 2 weeks
    sent = {k: v for k, v in sent.items() if v > cutoff}
    json.dump(sent, open(SENT_FILE, "w"))
    print(f"  sent {total} alert{'s' if total != 1 else ''}" + (f", {len(gone)} phone(s) unsubscribed" if gone else ""))


if __name__ == "__main__":
    try:
        main()
    except Exception as err:          # alerts must never break the site update
        print(f"  alerts didn't work: {err}")
        sys.exit(0)
