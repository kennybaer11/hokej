"""Game reports of the European leagues, the NHL and the AHL for the goalie-pull study (pulls.py).

Every league's report is turned into the same shape:
  {id, league, season, date, home, away, coach: {h, a}, goals: [[second, side]],
   empty: {h: [[from, to]], a: [...]}, pens: [[side, from, to]], end, approx, ok}
Sides are 'h' and 'a', times are seconds of play. `ok` is False when the goals found do not add up to
the final score (such a game is left out of the study). `approx` marks a pull whose minute is estimated.

| League        | Source                                | Goalie out / in           | Coach          |
| Liiga         | liiga.fi JSON                         | empty-net from / to       | pullcoach.py   |
| Mestis        | mestis.fi play-by-play                | "Goalie pulled" / "in"    | pullcoach.py   |
| DEL           | penny-del.org play-by-play            | "aus dem Tor" / "ins Tor" | pullcoach.py   |
| DEL2          | del-2.org report + box score          | goalie's ice time, spells | lineup page    |
| National L.   | nationalleague.ch JSON                | out / in                  | in the report  |
| ICE (Austria) | JSON behind ice.hockey's game centre  | off / on                  | in the report  |
| SHL           | stats.swehockey.se                    | GK Out / GK In            | lineup page    |
| HockeyAllsv.  | the same                              | the same                  | lineup page    |
| Metal Ligaen  | JSON behind metalligaen.dk            | off / on                  | in the report  |
| Elite League  | eliteleague.co.uk events              | "Empty net" / "Incoming"  | lineup page    |
| Ligue Magnus  | data inside liguemagnus.com/rencontre | in / out                  | in the report  |
| NHL           | the watcher's own files (data/raw)    | goalies' shifts           | pullcoach.py   |
| AHL           | the league's official game report     | goalie's ice time, spells | pullcoach.py   |
| Extraliga     | hokej.cz box score + commentary       | goalie's ice time, see cz | in commentary  |
"""
import base64
import gzip
import html
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import api
from .api import DATA

ROOT = DATA / "pulls"
UA = "hokej-stats/1.0"
PAUSE, WORKERS = 0.3, 2  # per league: two requests at a time, a pause after each
GENTLE = {"d2": 2}  # one request at a time and so many seconds more after each: this site has refused us before
S3 = "https://s3.dualstack.eu-west-1.amazonaws.com/"
# season = the year it starts in
# swehockey ids: regular season, play-offs; add each new one by hand
SWE = {"se": {2025: ["18263", "19791"], 2026: ["20961"]},  # SHL
       "sa": {2025: ["18266"], 2026: ["20962"]}}  # HockeyAllsvenskan
DEL_MONTHS = ["september", "oktober", "november", "dezember", "januar", "februar", "maerz"]
BERLIN = ZoneInfo("Europe/Berlin")


def fetch(url):
    """Body as text, or None when the page does not exist. Raises on anything else."""
    for attempt in range(3):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30)
            body = r.read().decode("utf-8-sig")
            time.sleep(PAUSE)
            return body
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (401, 403, 429) or attempt == 2:
                raise  # a refusal is final: never retried, never worked around
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 2:
                raise
        time.sleep(2 + 3 * attempt)


def sec(mmss):
    m, s = str(mmss).strip().split(":")
    return int(m) * 60 + int(s)


def text(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def name(s):
    """'KOLLAR, Tomas' / 'Kollar, Tomas' -> 'Tomas Kollar'."""
    s = re.sub(r"\s+", " ", s or "").strip(" ,")
    if "," in s:
        a, b = s.split(",", 1)
        s = f"{b.strip()} {a.strip()}"
    return s or None


def stints(events, end):
    """[(second, 'in' | 'out')] of one team's goalies -> [[from, to]] with an empty net."""
    out, since = [], None
    # at the same second a swap is off + on: the net is only empty when nobody comes in
    for t, what in sorted(events, key=lambda e: (e[0], e[1] == "in")):
        if what == "out":
            # out twice in a row: the first was a change of goalies whose "in" was never written down
            since = t if since is None or t - since > 120 else since
        elif since is not None:
            if t > since:
                out.append([since, t])
            since = None
    if since is not None and since < end:
        out.append([since, end])
    return out


def penalties(raw, goals):
    """[(side, second, minutes, player)] without end times -> [[side, from, to]].
    2 and 5 minute penalties only (10 and 20 leave the team at full strength). Two at once on the same
    player run one after the other; a power-play goal ends the oldest minor of the shorthanded team."""
    out, last = [], {}
    for side, t, mins, player in sorted(raw, key=lambda p: p[1]):
        parts = {2: [120], 4: [120, 120], 5: [300], 7: [120, 300]}.get(mins)
        for d in parts or []:
            k = (side, player, t)
            start = last.get(k, t) if player else t
            out.append([side, start, start + d, d])
            last[k] = start + d
    for t, side in sorted(goals):
        other = "a" if side == "h" else "h"
        short = [p for p in out if p[0] == other and p[1] < t < p[2]]
        own = [p for p in out if p[0] == side and p[1] < t < p[2]]
        minors = sorted((p for p in short if p[3] == 120), key=lambda p: p[2])
        if len(short) > len(own) and minors:
            cut = minors[0][2] - t
            for p in out:  # the second half of a double minor starts at once
                if p[0] == other and p[1] == minors[0][2] and p is not minors[0]:
                    p[1] -= cut
                    p[2] -= cut
            minors[0][2] = t
    return [p[:3] for p in out]


def game(g, goals, empty, pens, coach=(None, None), end=None, approx=False):
    goals = sorted([t, s] for t, s in goals)
    h, a = (sum(1 for _, s in goals if s == x) for x in "ha")
    end = end or max([3600] + [t for t, _ in goals])
    # a shoot-out win is one goal on the scoreboard only
    ok = (h, a) == tuple(g["score"]) or (g.get("so") and h == a)
    return {**{k: g[k] for k in ("id", "league", "season", "date", "home", "away")},
            "coach": {"h": name(coach[0]), "a": name(coach[1])}, "goals": goals, "empty": empty,
            "pens": pens, "end": end, "approx": approx, "ok": bool(ok)}


# ---- Finland -------------------------------------------------------------------------------------
def fi_list(season):
    out = []
    for t in ("runkosarja", "playoffs"):
        for g in json.loads(fetch(f"https://liiga.fi/api/v2/games?tournament={t}&season={season + 1}") or "[]"):
            if g["ended"]:
                out.append({"id": f"{g['season']}-{t[:1]}-{g['id']}", "date": g["start"][:10],
                            "home": g["homeTeam"]["teamName"], "away": g["awayTeam"]["teamName"],
                            "score": [g["homeTeam"]["goals"], g["awayTeam"]["goals"]],
                            "so": "SHOOT" in (g["finishedType"] or "") or "WINNING" in (g["finishedType"] or ""),
                            "urls": [f"https://liiga.fi/api/v2/games/{g['season']}/{g['id']}"]})
    return out


def fi(g, raw):
    j = json.loads(raw[0])["game"]
    goals, empty, pens = [], {}, []
    for s, k in (("h", "homeTeam"), ("a", "awayTeam")):
        t = j[k]
        # VL = the shoot-out winner; a type ending in 0 (RL0, VT0) is a penalty shot that missed
        goals += [(e["gameTime"], s) for e in t["goalEvents"]
                  if "VL" not in e["goalTypes"] and not any(x.endswith("0") for x in e["goalTypes"])]
        empty[s] = [[e["beginTime"], e["endTime"] or j["gameTime"]] for e in t["goalKeeperEvents"]
                    if e.get("emptyNet") and (e["endTime"] or j["gameTime"]) > e["beginTime"]]
        pens += [[s, p["penaltyBegintime"], p["penaltyEndtime"]] for p in t["penaltyEvents"]
                 if p["penaltyMinutes"] in (2, 4, 5) and p["penaltyEndtime"]]
    return game(g, goals, empty, pens, end=j["gameTime"])


# ---- Germany -------------------------------------------------------------------------------------
def de_list(season):
    base = f"https://www.penny-del.org/statistik/saison-{season}-{(season + 1) % 100}"
    pages = [f"{base}/hauptrunde/spielplan/monat/{m}" for m in DEL_MONTHS] + [f"{base}/playoffs/spielplan"]
    today, out = date.today(), {}
    for i, u in enumerate(pages):
        y, m = (season, 9 + i) if i < 4 else (season + 1, min(i - 3, 3))
        if date(y, m, 1) > today:
            continue
        for path, d, gid, txt in re.findall(
                r'<a href="/statistik/spieldetails/((\d{8})_[^"/]+?_(\d+))">(.*?)</a>', fetch(u) or "", re.S):
            sc = re.match(r"(\d+) : (\d+)(.*)", text(txt))
            if sc:
                h, a = re.match(r"\d{8}_(.+)_gg_(.+)_\d+$", path).groups()
                out[gid] = {"id": gid, "date": f"{d[4:]}-{d[2:4]}-{d[:2]}", "home": h, "away": a,
                            "score": [int(sc[1]), int(sc[2])], "so": bool(re.search(r"SO|n\.? ?P", sc[3])),
                            "urls": [f"https://www.penny-del.org/statistik/spieldetails/{path}"]}
    return list(out.values())


def de(g, raw):
    rows, sides = [], {}
    for r in re.findall(r"<tr.*?</tr>", raw[0], re.S):
        m = re.search(r'alc-highlight">(?:\s|<[^>]*>)*(\d+:\d\d)\s*<', r)
        d = re.search(r'class="alc-(?:desc">(.*?)</span>|player-info__name[^>]*>(.*?)</div>)', r, re.S)
        team = re.search(r'alt="([^"]+)" class="alc-team-img"', r)
        if m and d and team:
            rows.append((sec(m[1]), html.unescape(team[1]), text(d[1] or d[2]),
                         [int(x) for x in re.findall(r'alc-font-bold">\s*(\d+)\s*<', r)]))
    slug = lambda s: re.sub(r"[^a-z]+", "-", s.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
                            .replace("ß", "ss")).strip("-")
    for _, t, _, _ in rows:
        sides[t] = "h" if slug(t) == g["home"] else "a" if slug(t) == g["away"] else None
    goals, ev, pens = [], {"h": [], "a": []}, []
    for t, team, d, sc in rows:
        s = sides[team]
        if s is None:
            return game(g, [], {"h": [], "a": []}, [])
        if d.startswith("Torhüter"):
            ev[s].append((t, "out" if "aus dem Tor" in d else "in"))
        elif len(sc) == 2:  # only goals carry the new score
            goals.append((t, s))
        elif (p := re.match(r"(\d+) Min\. +Strafe +gegen (.*)", d)):
            pens.append((s, t, int(p[1]), re.sub(r" wegen.*", "", p[2])))
    nice = {v: k for k, v in sides.items()}
    g = {**g, "home": nice.get("h", g["home"]), "away": nice.get("a", g["away"])}
    if g["score"][0] != g["score"][1] and abs(g["score"][0] - g["score"][1]) == 1 and \
            sum(s == "h" for _, s in goals) == sum(s == "a" for _, s in goals):
        g["so"] = True
    end = max([3600] + [t for t, *_ in rows])
    return game(g, goals, {s: stints(ev[s], end) for s in "ha"}, penalties(pens, goals), end=end)


# ---- Switzerland ---------------------------------------------------------------------------------
def ch_list(season):
    out = []
    for g in json.loads(fetch(f"https://www.nationalleague.ch/api/games?season={season + 1}") or "[]"):
        if g["gameId"].startswith(f"{season + 1}1105") and g["status"] == "finished" and not g["isExhibition"]:
            out.append({"id": g["gameId"], "date": g["date"][:10], "home": g["homeTeamName"],
                        "away": g["awayTeamName"], "score": [g["homeTeamResult"], g["awayTeamResult"]],
                        "so": g["isShootout"], "urls": [f"https://www.nationalleague.ch/api/games/{g['gameId']}"]})
    return out


def ch(g, raw):
    j = json.loads(raw[0])
    goals, ev, pens = [], {"h": [], "a": []}, []
    for a in (x for t in j["actions"] for x in t["actions"]):
        s = "h" if a["homeTeam"] else "a"
        t = int(a["time"][:-2] or 0) * 60 + int(a["time"][-2:])
        if a["action"] == "goal":
            goals.append((t, s, a["homeTeamResult"], a["awayTeamResult"]))
        elif a["action"] in ("in", "out"):
            ev[s].append((t, a["action"]))
        elif a["action"] == "foul":
            pens.append((s, t, a["foulMinutes"], a["playerNumber"]))
    # only goals that moved the score (not the disallowed ones)
    seen, kept = [0, 0], []
    for t, s, h, a in sorted(goals, key=lambda x: (x[0], x[2] + x[3])):
        if h + a == sum(seen) + 1:
            seen = [h, a]
            kept.append((t, s))
    o = j["overview"]
    end = 3600 if not (o["isOvertime"] or o["isShootout"]) else max([3600] + [t for t, _ in kept])
    return game(g, kept, {s: stints(ev[s], end) for s in "ha"}, penalties(pens, kept),
                (o["homeTeamCoach"], o["awayTeamCoach"]), end)


# ---- Austria (ICE) and Denmark: one supplier -----------------------------------------------------
def _hz_list(host, season):
    out = []
    for g in json.loads(fetch(f"{S3}{host}/league-matches/{season}/1.json") or '{"matches": []}')["matches"]:
        r = g["results"]
        if g["status"] == "AFTER_MATCH" and not r["contumacy"]:
            f = r["score"]["final"]
            out.append({"id": str(g["id"]), "date": g["start_date"][:10], "home": g["home"]["name"],
                        "away": g["guest"]["name"], "score": [f["score_home"], f["score_guest"]],
                        "so": r["shooting"], "urls": [f"{S3}{host}/widget/esports/match/{g['id']}.json"]})
    return out


def hz(g, raw):
    d = json.loads(raw[0])["data"]
    gd = d["gameData"]
    end = max(3600, gd["liveTime"] or 0)
    goals, empty, pens = [], {}, []
    for s, k in (("h", "home"), ("a", "away")):
        goals += [(x["gameTime"], s) for x in d[k + "Goals"] or []]
        pens += [[s, p["startTime"], p["endTime"]] for p in d[k + "Penalties"] or []
                 if p["penaltyLength"] in (120, 240, 300) and p["endTime"]]
        empty[s] = stints([(c["gametime"], "in" if c["action"] == "on" else "out")
                           for c in d[k + "GoalKeeperChanges"] or []], end)
    off = gd["teamOfficials"] or {}
    who = [" ".join(filter(None, (c.get("firstname"), c.get("lastname")))) if (c := off.get("headcoach" + k)) else None
           for k in ("home", "away")]
    return game(g, goals, empty, pens, who, end)


# ---- Sweden --------------------------------------------------------------------------------------
def se_list(season, league="se"):
    out = []
    for sid in SWE[league].get(season, []):
        day = None
        for r in re.findall(r"<tr>.*?(?=<tr>|</table>)", fetch(f"https://stats.swehockey.se/ScheduleAndResults/Schedule/{sid}")
                            or "", re.S):
            d = re.search(r">(\d{4}-\d\d-\d\d)<", r)
            day = d[1] if d else day
            m = re.search(r"/Game/Events/(\d+)'.*?>\s*(\d+)\s-\s(\d+)\s*</a>", r, re.S)
            t = next((x for x in map(text, re.findall(r"<td[^>]*>(.*?)</td>", r, re.S))
                      if " - " in x and not re.match(r"[\d(]", x)), None)
            if m and t:
                h, a = t.split(" - ", 1)
                out.append({"id": m[1], "date": day, "home": h.strip(), "away": a.strip(),
                            "score": [int(m[2]), int(m[3])],
                            "so": len(re.findall(r"\d+-\d+", (re.search(r"\([\d, -]+\)", r) or [""])[0])) > 4,
                            "urls": [f"https://stats.swehockey.se/Game/{k}/{m[1]}" for k in ("Events", "LineUps")]})
    return out


def se(g, raw):
    g = {**g, "away": re.split(r" (?:Kvartsfinal|Semifinal|Final|Åttondel|Play)", g["away"])[0]}
    if not g["date"] and (m := re.search(r"\b(20\d\d-\d\d-\d\d) \d\d:\d\d", text(raw[0]))):
        g["date"] = m[1]  # the play-off schedule has no dates
    # the page nests cells wrongly, so read the cells of each row in order
    rows = [[text(c) for c in re.findall(r"<td[^>]*>(.*?)(?=<td|</tr>)", r + "</tr>", re.S)]
            for r in re.split(r"<tr[^>]*>", raw[0])]
    start = next((i for i, r in enumerate(re.split(r"<tr[^>]*>", raw[0])) if "Goalkeeper Summary" in r), 0)
    codes = list(g.get("codes", []))  # given while the game is on (pulllive.py): there is no summary yet
    for r in [] if codes else rows[start:]:  # the goalie summary lists the home goalies first
        c = next((x for x in r if re.fullmatch(r"[A-ZÅÄÖa-z0-9]{2,5}", x)), None)
        if c and any("%" in x for x in r) and c not in codes:
            codes.append(c)
    goals, ev, pens, prev = [], {"h": [], "a": []}, [], [0, 0]
    act = [(sec(r[0]), r) for r in rows if len(r) >= 3 and re.fullmatch(r"\d+:\d\d", r[0])]
    act.reverse()  # newest first on the page
    if len(codes) != 2:
        return game(g, [], {"h": [], "a": []}, [])
    side = {codes[0]: "h", codes[1]: "a"}
    for t, r in act:
        s = side.get(r[2])
        if (m := re.match(r"(\d+)-(\d+) \(", r[1])):
            sc = [int(m[1]), int(m[2])]
            if sum(sc) == sum(prev) + 1:
                goals.append((t, "h" if sc[0] > prev[0] else "a"))
                prev = sc
        elif r[1].startswith("GK") and s:
            ev[s].append((t, r[1].split()[1].lower()))
        elif re.match(r"(2|5|4|2\+2) min", r[1]) and s and (m := re.search(r"\((\d+:\d\d) - (\d+:\d\d)\)", r[-1])):
            pens.append([s, sec(m[1]), sec(m[2])])
    end = max([3600] + [t for t, *_ in act])
    if g["score"][0] != g["score"][1] and prev[0] == prev[1]:
        g["so"] = True
    c = [None, None]
    if len(raw) > 1 and raw[1]:
        c = ([text(x) for x in re.findall(r"Head Coach:\s*</strong>(.*?)</td>", raw[1], re.S)] + [None, None])[:2]
        if raw[1].count("Head Coach:") != 2:
            c = [None, None]  # one is missing: we could not tell whose it is
    return game(g, goals, {s: stints(ev[s], end) for s in "ha"}, pens, c, end)


# ---- Czechia -------------------------------------------------------------------------------------
CZ_ALIAS = {"HKM": "MHK"}
PULL_TXT = re.compile(r"bez (?:brankář|gólman|golman)|(?:odvol|stah|stáh)\w* (?:\w+ ){0,3}(?:brankář|gólman)|"
                      r"brankář\w* (?:\w+ ){0,3}(?:odvol|opou|střídač|lavič)|v šesti\b|šest\w* (?:hráč|bruslař|v poli)|"
                      r"šest na (?:čtyři|pět|tři)|(?:vyj\w+|odj\w+) z bran|míří na (?:střídačku|lavičku)|"
                      r"\b(?:branka|brána|klec|svatyně)(?: \w+){0,2} prázdná|prázdná (?:\w+ ){0,2}(?:branka|brána|klec|svatyně)|"
                      r"hr\w+ (?:\w+ ){0,3}power ?play|power ?play", re.I)

NOT_YET = re.compile(r"uvidíme|\bzda\b|\baby\b|nepřipad|nedost|nepouštěj|k odvolání", re.I)  # "we will see whether..."


def cz_list(season):
    out, d = [], date(season, 9, 1)
    last = min(date.today(), date(season + 1, 5, 5))
    days = [d + timedelta(i) for i in range((last - d).days + 1)]
    cached = ROOT / f"cz_days_{season}.json"
    seen = json.loads(cached.read_text(encoding="utf-8")) if cached.exists() else {}
    def day(x):
        k = f"{x:%Y-%m-%d}"
        if k not in seen:
            m = (json.loads(fetch(f"https://json.esports.cz/hokejcz/scoreboard/{k}.json") or "{}") or {})
            return k, (m.get("101") or {}).get("matches", []) if isinstance(m, dict) else []
        return k, seen[k]
    with ThreadPoolExecutor(WORKERS) as ex:
        for k, ms in ex.map(day, days):
            if k < f"{date.today() - timedelta(2):%Y-%m-%d}":
                seen[k] = [{q: m[q] for q in ("hokejcz_id", "home", "visitor", "score_home", "score_visitor", "match_status")
                            if q in m} for m in ms]
            for m in ms:
                if m.get("match_status") == "po zápase":
                    hid = m["hokejcz_id"]
                    out.append({"id": str(hid), "date": k, "home": m["home"]["short_name"],
                                "away": m["visitor"]["short_name"], "score": [m["score_home"], m["score_visitor"]],
                                "codes": [m["home"]["shortcut"], m["visitor"]["shortcut"]],
                                "urls": [f"https://www.hokej.cz/zapas/{hid}",
                                         f"https://s3-eu-west-1.amazonaws.com/hokej.cz/match/{season}/full/{hid}.json"]})
    cached.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
    return out


def cz(g, raw):
    """The box score says how long each goalie played, and who was on the ice at each goal, but not when
    a goalie left. When: played to the end with an empty net and no goal -> the end minus the missing
    time; a goal into the empty net -> that goal minus the missing time; else the commentary's minute."""
    page = raw[0]
    side = {CZ_ALIAS.get(c, c): s for c, s in zip(g["codes"], "ha")}
    of = lambda c: side.get(CZ_ALIAS.get(c, c))
    parts = page.split("col-soupisky-visitor")
    goalies, toi = {"h": set(), "a": set()}, {"h": 0, "a": 0}
    for s, part in zip("ha", (parts[0].split("col-soupisky-home")[-1], parts[1] if len(parts) > 1 else "")):
        for pid, t in re.findall(r'<td>B</td>\s*<td[^>]*><strong>(?:<del>)?\s*<a href="/hrac/([^"]+)">.*?</td>\s*'
                                 r"<td[^>]*>([\d:]*)</td>", part, re.S):
            goalies[s].add(pid)
            toi[s] += sec(t) if ":" in t else 0
    goals, pens, on = [], [], []
    trs = re.findall(r"<tr.*?</tr>", page, re.S)
    for i, r in enumerate(trs):
        td = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
        if len(td) < 3 or not re.fullmatch(r"\s*\d+:\d\d\s*", td[0]) or not of(text(td[1])):
            continue
        t, s = sec(td[0]), of(text(td[1]))
        if len(td) >= 5:
            goals.append((t, s))
            ice = [set(re.findall(r'/hrac/([^"]+)"', x)) for x in trs[i + 1:i + 3] if "row-plus-minus" in x]
            if len(ice) == 2:
                for who, x in zip((s, "a" if s == "h" else "h"), ice):
                    if len(x) >= 4 and not x & goalies[who]:
                        on.append((t, who))  # no goalie of his team on the ice
        elif (m := re.match(r"(\d+)(?:\s*\+\s*(\d+))? min", text(td[3]))):
            pens.append((s, t, int(m[1]) + (int(m[2]) if m[2] and int(m[2]) == 2 else 0), text(td[2])))
    goals = sorted(goals)
    ot = len([1 for t, _ in goals if t > 3600]) > 0 or sum(1 for _, s in goals if s == "h") == sum(
        1 for _, s in goals if s == "a")
    fouls = [(t, w) for w, t, *_ in pens]
    over = [t for t, _ in goals if t > 3600]
    end = over[-1] if over else 3900
    com = json.loads(raw[1]) if len(raw) > 1 and raw[1] else {}
    items = next(iter((com.get("comments") or {}).values()), []) or []
    items = [items] if isinstance(items, dict) else items
    said, coach = [], [None, None]
    for it in items:
        m = it.get("message")
        if not isinstance(m, str):
            continue
        if re.search(r"vodní sestavy", m, re.I) and coach == [None, None]:
            c = [x.strip(" .") for x in re.findall(r"Trenér(?:i)?:?\s*(?:</b>)?:?\s*([^<\n,(]+)", m)]
            coach = c if len(c) == 2 else coach
        if isinstance(it.get("time"), str) and re.fullmatch(r"\d+:\d\d", it["time"]) and PULL_TXT.search(m) \
                and not NOT_YET.search(m):
            said.append(sec(it["time"]))
    empty, approx = {"h": [], "a": []}, False
    for s in "ha":
        gone = (end if ot else 3600) - toi[s]
        # up to 15 s is a delayed penalty, unless he was missing when they conceded
        if toi[s] < 1800 or gone < (4 if any(w == s and (t, s) not in goals for t, w in on) else 15):
            continue
        bare = [t for t, w in on if w == s]
        late = sorted(t for t in said if t >= 3000)
        first = min(bare + late, default=None)
        bare = sorted({t for t, w in on if w == s and t >= 2400})
        if ot and not bare:  # out until he tied the game
            bare = [t for t, w in goals if w == s and t <= 3600][-1:]
        words = sorted(t for t in said if t >= 2700)
        nets, prev, est = [], 2400, False
        for x in bare:  # each goal without a goalie ends a spell; the commentary says when it began
            w = next((t for t in words if prev < t <= x), None)
            nets.append([w, x])
            prev = x + 3
        tail = None if ot else next((t for t in words if t > prev), None)
        if len(nets) == 1 and tail is None and x - gone > 2400 and (w is None or w >= x - gone - 20):
            nets = [[x - gone, x]]  # one spell only: exact
        elif not nets:
            nets = [[3600 - gone, 3600]]
            if tail and tail < 3600 - gone - 45:  # gone, back, gone again
                nets, est = [[tail, min(3600, tail + gone)]], True
        else:
            est = True
            for i, n in enumerate(nets):
                back = nets[i - 1][1] if i else 0
                a = n[0] if n[0] is not None else n[1] - 15
                # out for a power play: the spell began with the penalty
                pen = [t for t, w in fouls if w != s and max(back, n[1] - 90) <= t <= max(a, n[1] - 15)]
                n[0] = min([a] + pen[-1:])
                n[0] = min(max(n[0], n[1] - gone, back), n[1] - 5)  # he left before the goal, not with it
            left = gone - sum(b - a for a, b in nets)
            if left > 0 and tail is None:  # nobody mentions another spell: the known ones were longer
                for i, n in enumerate(nets):
                    more = min(left, n[0] - (nets[i - 1][1] + 20 if i else 2700))
                    n[0] -= max(0, more)
                    left -= max(0, more)
            elif not ot and left > 10:
                nets.append([max(3600 - left, nets[-1][1] + 1), 3600])
        empty[s] = nets
        approx = approx or est
    if sum(1 for _, s in goals if s == "h") == sum(1 for _, s in goals if s == "a"):
        g = {**g, "so": True}
    return game(g, goals, empty, penalties(pens, goals), coach, end if ot else 3600, approx)


# ---- United Kingdom ------------------------------------------------------------------------------
UK = "https://www.eliteleague.co.uk"


def uk_rows(season):
    """The league's schedule (no Challenge Cup): (day, hh:mm in Britain, stage, home, score or None, extra, away, path)."""
    label = rf'id_season=(\d+)"[^>]*>[^<]*League {season}/{season + 1}'
    out = []
    for sid in dict.fromkeys(re.findall(label, fetch(f"{UK}/schedule") or "")):
        page = fetch(f"{UK}/schedule?id_season={sid}&id_team=0&id_month=999") or ""
        day = None
        for part in re.split(r'(?=<h2 class="delta)|(?=<div class="row align-items-center pt-3)', page)[1:]:
            if part.startswith("<h2"):
                d = re.search(r"(\d\d)\.(\d\d)\.(\d{4})", text(part.split("</h2>")[0]))
                day = f"{d[3]}-{d[2]}-{d[1]}" if d else None
                continue
            m = re.match(r"(\d\d:\d\d) (.*?) ?Details", text(part))
            c = re.search(r'font-size-small">(.*?)</div>.*?font-secondary">(.*?)<div[^>]*>(.*?)</div>(.*?)</div>', part, re.S)
            path = re.search(r'href="(/game/\d+-[^"/]+)', part)
            if day and m and c and path:
                stage, home, mid, away = map(text, c.groups())
                sc = re.match(r"(\d+):(\d+)\s*(.*)", mid)
                out.append((day, m[1], stage, home, [int(sc[1]), int(sc[2])] if sc else None, sc[3] if sc else "",
                            away, path[1]))
    return out


def uk_list(season):
    # the quarter-finals are two games on aggregate: three down on the night means something else there
    return [{"id": re.search(r"\d+", path)[0], "date": day, "home": h, "away": a, "score": sc, "so": "SO" in extra,
             "urls": [f"{UK}{path}/events", f"{UK}{path}/lineups"]}
            for day, _, stage, h, sc, extra, a, path in uk_rows(season) if sc and "uarter" not in stage]


def uk(g, raw):
    side = {g["home"]: "h", g["away"]: "a"}
    act = []
    for r in raw[0].split('<div class="row no-gutters pt-3 pb-3 border-bottom')[1:]:
        if (m := re.search(r'table__time[^>]*>\s*(\d+:\d\d)\s*<', r)):
            act.append((sec(m[1]), text(r[m.end():])))
    act.reverse()  # newest first on the page
    goals, ev, pens, prev = [], {"h": [], "a": []}, [], [0, 0]
    for t, d in act:
        if (m := re.search(r"(Shootout )?Goal for team (.+?) (\d+):(\d+)\.", d)):
            sc = [int(m[3]), int(m[4])]
            if not m[1] and sum(sc) == sum(prev) + 1:
                goals.append((t, side[m[2]]))
                prev = sc
        elif (m := re.search(r"Goalkeeper change for team (.+?) (Empty net|Incoming)", d)):
            ev[side[m[1]]].append((t, "out" if m[2] == "Empty net" else "in"))
        elif (m := re.search(r"([^>]+?), (\d+)-minute penalty\. (?:(#.+?)|Bench minor) called for", d)):
            pens.append((side[m[1].strip()], t, int(m[2]), m[3]))
    end = max([3600] + [t for t, _ in act])
    box = raw[1].split(">Coaches<")[1].split("font-size-bigger")[0] if len(raw) > 1 and ">Coaches<" in (raw[1] or "") else ""
    who = [re.search(rf'col-6 text-{x}">\s*<div[^>]*>(.*?)</div>', box, re.S) for x in ("right", "left")]
    return game(g, goals, {s: stints(ev[s], end) for s in "ha"}, penalties(pens, goals),
                [text(w[1]) if w else None for w in who], end)


# ---- Finland, second league ----------------------------------------------------------------------
def me_rows(season):
    """The schedule: (stage, id, day, hh:mm in Finland, home, away, score or None, 'JA' overtime / 'VL' shoot-out / '')."""
    for stage in ("runkosarja", "playoffs"):
        page = fetch(f"https://mestis.fi/fi/ottelut/{season}-{season + 1}/{stage}/") or ""
        for r in re.findall(r"<tr[^>]*data-time.*?</tr>", page, re.S):
            m = re.search(rf'data-time="(\d{{4}})(\d\d)(\d\d)".*?/{stage}/(\d+)/">(.*?)</a>', r, re.S)
            t, s = re.search(r">\s*(\d\d:\d\d)\s*<", r), re.search(r"<td>\s*(\d+) (?:&mdash;|—) (\d+)\s*</td>\s*<td>\s*(\w*)", r)
            if m and t and " - " in text(m[5]):
                yield (stage, m[4], f"{m[1]}-{m[2]}-{m[3]}", t[1], *text(m[5]).split(" - ", 1),
                       [int(s[1]), int(s[2])] if s else None, s[3] if s else "")


def me_url(season, stage, i):
    return f"https://mestis.fi/en/ottelut/{season}-{season + 1}/{stage}/{i}/seuranta/"


def me_list(season):
    # a score on the day itself may be of a game still on
    return [{"id": i, "date": d, "home": h, "away": a, "score": sc, "so": extra == "VL", "urls": [me_url(season, stage, i)]}
            for stage, i, d, _, h, a, sc, extra in me_rows(season) if sc and d < f"{date.today()}"]


def me_events(raw):
    """[(second, side, text)] of the play-by-play, oldest first."""
    out = []
    for r in re.findall(r"<tr.*?</tr>", raw, re.S):
        m = re.search(r'<td class="home">(.*?)</td>\s*<td class="time">\s*<i>\s*(\d+:\d\d)\s*</i>\s*</td>\s*<td class="away">(.*?)</td>', r, re.S)
        if m:
            h, a = text(m[1]), text(m[3])
            out += [(sec(m[2]), s, x) for s, x in (("h", h), ("a", a)) if x]
    return out


def me(g, raw):
    goals, ev, pens, prev = [], {"h": [], "a": []}, [], [0, 0]
    for t, s, x in me_events(raw[0]):
        if x.startswith("Goalie"):
            ev[s].append((t, "out" if x.startswith("Goalie pulled") else "in"))
        elif (m := re.search(r"\(\d+\) (\d+)-(\d+)\b", x)):
            sc = [int(m[1]), int(m[2])]
            if sum(sc) == sum(prev) + 1:
                goals.append((t, s))
                prev = sc
        elif (m := re.match(r"(.*?) ?(\d+)(?:\+(\d+))? min\b", x)):
            pens.append((s, t, int(m[2]) + (int(m[3]) if m[3] == "2" else 0), m[1]))
    end = max([3600] + [t for t, *_ in me_events(raw[0])])
    empty = {s: stints(ev[s], end) for s in "ha"}
    # after the game the goalie summary has the corrected times, "(out: 57:34-57:38, 57:53-58:48)"; the play-by-play
    # sometimes notes a pull only when the goal falls
    summary = re.search(r">Goalies</td>.*?(?=class=\"period\")", raw[0], re.S)
    if summary and re.search(r'class="head [^"]*finished', raw[0]):
        for s, side in (("h", "home"), ("a", "away")):
            cells = " ".join(map(text, re.findall(rf'<td class="{side}">(.*?)</td>', summary[0], re.S)))
            spells = [[sec(x), sec(y)] for x, y in re.findall(r"(\d+:\d\d) ?- ?(\d+:\d\d)", " ".join(re.findall(r"\(out: ([^)]*)\)", cells)))]
            empty[s] = sorted(x for x in spells if x[1] > x[0]) or empty[s]
    return game(g, goals, empty, penalties(pens, goals), end=end)


# ---- Germany, second league ----------------------------------------------------------------------
D2 = "https://www.del-2.org"
D2_FULL = 'class="games-info-box'  # below the games of every schedule page


def d2_fetch(url, has):
    """On a busy evening the site sends pages with the middle missing; such a page counts as a failure."""
    for wait in (3, 10, 0):
        page = fetch(url)
        if page is None or has in page:
            return page
        time.sleep(wait)
    raise ValueError(f"page without its content: {url}")


_d2_pages = {}  # season -> (when, pages): the games list and the coming games come from the same pages


def d2_rounds(season):
    """The rounds of a season that count: regular season, play-offs, play-downs; the newest comes with the page itself."""
    if season not in _d2_pages or time.time() - _d2_pages[season][0] > 1800:
        _d2_pages[season] = time.time(), _d2_rounds(season)
    return _d2_pages[season][1]


def _d2_rounds(season):
    page = d2_fetch(f"{D2}/spielplan/", D2_FULL) or ""
    ids = re.findall(rf'value="/spielplan/\?round=(\d+)"[^>]*>\s*{season}/{(season + 1) % 100:02d} – (?:Hauptrunde|Play)', page)
    now = re.search(r'\?round=(\d+)" selected', page)
    return [page if now and i == now[1] else d2_fetch(f"{D2}/spielplan/?round={i}", D2_FULL) or "" for i in ids]


def d2_rows(season):
    """(id, day, time, home, away, [goals] or None, 'OT' / 'SO' / '', status, address) of every game."""
    short = {}  # the play-off pages name the teams only by their letters
    for page in d2_rounds(season):
        for t, x in re.findall(r'class="games-team [^>]*title="([^"]*)".*?class="d-md-none">(\w+)<', page, re.S):
            short[x] = html.unescape(t)
        for r in page.split('<div class="d-flex align-items-center gap-2 px-3 py-1 border-top">')[1:]:
            d = re.search(r">\s*(\d\d)\.(\d\d)\.(?:<div[^>]*>(\d\d:\d\d))?", r)
            m = re.search(r'href="(/spiel/[^"]+_(\d+))"[^>]*>\s*(\w+) – (\w+)\s*</a>', r)
            score = re.search(r">(\d+):(\d+)(?:<sup[^>]*>(\w+))?", r[m.end():]) if m else None
            if d and m and m[3] in short and m[4] in short:
                day = f"{season + (int(d[2]) < 8)}-{d[2]}-{d[1]}"
                yield (m[2], day, d[3] or "19:30", short[m[3]], short[m[4]], [int(score[1]), int(score[2])] if score else None,
                       score[3] or "" if score else "", "played" if score and day < f"{date.today()}" else "upcoming", D2 + m[1])
        for block in re.split(r'<section class="games-day[" ]', page)[1:]:
            day = re.search(r'data-date="([\d-]+)"', block)[1]
            for r in re.split(r'<div class="games-row ', block)[1:]:
                link = re.search(r'href="(/spiel/[^"#?]+_(\d+))"', r)
                at = re.search(r'games-meta-time">\s*(\d\d:\d\d)', r)
                teams = [html.unescape(t) for t in re.findall(r'class="games-team games-team-(?:home|away)[^"]*" title="([^"]*)"', r)]
                score = re.search(r'games-score-value">\s*(\d+)\s*<span class="games-score-sep">:</span>\s*(\d+)', r)
                extra = re.search(r'games-score-extra">\s*(\w+)', r)
                if link and at and len(teams) == 2 and all(teams):
                    yield (link[2], day, at[1], *teams, [int(x) for x in score.groups()] if score else None,
                           extra[1] if extra else "", re.search(r'data-status="(\w+)"', r)[1], D2 + link[1])


def d2_list(season):
    return [{"id": i, "date": day, "home": h, "away": a, "score": score, "so": extra == "SO", "ot": bool(extra),
             "urls": [f"{u}/{x}" for x in ("spielbericht", "boxscore", "lineup")]}
            for i, day, _, h, a, score, extra, status, u in d2_rows(season)
            if status == "played" and score and extra != "OR"]  # OR: decided at the desk


def spells(gone, goals, bare, own, side, end=3600, gap=20, spill=20):
    """Where was the net empty, when only the seconds it was empty in all are known?   [[from, to]], third period on
    bare  goals of the opponent into the empty net        own  goals of the side with its own net empty
    Backwards from the end: such goals end a spell, else a coach pulls while he trails, not right after a goal, and
    leaves the goalie in once he has conceded into the empty net and is two or more down.
    Tried on eight leagues whose real times are known (2025/26 and 2026/27): 261 of 272 pulls at three down found, 10 false;
    the minute is right within 10 s in 68 %, within 30 s in 81 %."""
    goals = [tuple(x) for x in goals if x[0] <= end]
    bare = {t for t in bare if 2400 <= t <= end}
    must = sorted(bare | {t for t in own if 2400 <= t <= end})
    if gone < (4 if must else 15):
        return []
    out, left = [], gone
    cuts = sorted({t for t, _ in goals if 2400 < t < end})
    for a, b in reversed(list(zip([2400] + cuts, cuts + [end]))):
        if left <= 0 or out and b not in must and left < spill:
            break
        down = sum(1 if s != side else -1 for t, s in goals if t <= a)
        if b not in must and (down <= 0 or bare and a >= max(bare) and down > 1):
            continue
        need = 6 * sum(x < b for x in must)  # a few seconds for each earlier spell
        use = min(left - need if need < left else 1,
                  b - a if b in must and b - a < gap else b - a - (gap if a in cuts else 0))
        if use > 0:
            out.append([b - use, b])
            left -= use
    if out and left > 0:
        out[-1][0] = max(2400, out[-1][0] - left)
    return sorted(out)


def d2_report(page):
    """Goals [(second, side, 'EQ /EN')] and penalties of the play-by-play; the shoot-out is left out."""
    # an image address is a base32 text that starts with the number of the club's logo
    def club(x):
        return base64.b32decode(x + "=" * (-len(x) % 8)).split(b"_")[0]
    head = re.findall(r'game-hero-team-(home|away)[^>]*>\s*<img src="[^"]*/logo/(\w+)"', page)
    side = {club(x): s[0] for s, x in head}
    goals, pens, rows = [], [], []
    for r in re.findall(r'<article class="timelinerow.*?</article>', page, re.S):
        m = re.search(r'timelineclock">(.*?)</div>', r, re.S)
        m = re.fullmatch(r"(?:(\d+)\s*:\s*(\d+)\s+)?(\d+:\d\d)", text(m[1])) if m else None
        logo = re.search(r'class="img-fluid" src="[^"]*/logo/(\w+)"', r)
        if m and m[1]:
            how = re.search(r'text-muted">\(([^)]*)\)', r)
            rows.append((int(m[1]), int(m[2]), sec(m[3]), how[1] if how else ""))
        elif m and logo and (p := re.search(r">(\d+)' - <", r)) and club(logo[1]) in side:
            who = re.search(r'href="(/spieler/[^"]+)"', r)
            pens.append((side[club(logo[1])], sec(m[3]), int(p[1]), who[1] if who else ""))
    h = 0
    for x, _, t, how in sorted(rows):
        if "GWS" not in how:
            goals.append((t, "h" if x > h else "a", how))
        h = x
    return goals, pens


def d2_whole(raw):
    """Is everything on the pages? If not, the game is left for the next run."""
    return all(x in (page or "") for x, page in zip(("timelinerow", "tabelle--goalies", "(Coach)"), raw))


def d2_gone(page, end):
    """Seconds each team has played without a goalie up to `end`; None when the box score is not filled in."""
    tables = re.findall(r'<table id="tabelle--goalies.*?</table>', page or "", re.S)[:2]  # home, away
    toi = [sum(sec(t) for t in re.findall(r'</a></td><td class="text-center">(\d+:\d\d)</td>', x)) for x in tables]
    return {s: end - t if t else None for s, t in zip("ha", toi)}


def d2(g, raw):
    """The box score says how long each goalie played, the report which goals fell with a net empty (EN, and EA for the
    extra attacker), but not when a goalie left: see spells(). `raw` is the pages, or a game sheet typed in (pullsaved)."""
    sheet = raw if isinstance(raw, dict) else None
    goals, pens = d2_report(raw[0]) if not sheet else (sorted((sec(t), w, how) for w in "ha" for t, how in sheet["goals"][w]),
                                                       [(w, sec(t), m, str(n)) for w in "ha" for t, n, m in sheet["pens"][w]])
    over = [t for t, *_ in goals if t > 3600]
    end = 3600 if not g["ot"] else over[-1] if over and not g["so"] else 3900
    gone, empty = {w: end - sec(sheet["toi"][w]) for w in "ha"} if sheet else d2_gone(raw[1], end), {}
    for s in "ha":
        n = gone.get(s)
        # more than 8 minutes is a change of goalies never written down
        empty[s] = spells(n, [x[:2] for x in goals], [t for t, w, how in goals if w != s and "EN" in how],
                          [t for t, w, how in goals if w == s and "EA" in how], s) if n and n <= 480 else []
    if sheet:
        return game(g, [x[:2] for x in goals], empty, penalties(pens, [x[:2] for x in goals]), sheet["coach"], end, True)
    staff = re.split(r'bg-light fw-bold">', (raw[2] or "").split("<span>Coaches</span>")[-1].split("<span>Offizielle")[0])[1:3]
    coach = [next(iter(re.findall(r">([^<>]+)<span[^>]*>\(Coach\)", x)), None) for x in staff]
    return game(g, [x[:2] for x in goals], empty, penalties(pens, [x[:2] for x in goals]),
                [html.unescape(c) if c else None for c in coach] if len(coach) == 2 else (None, None), end, True)


# ---- France --------------------------------------------------------------------------------------
FR = "https://liguemagnus.com/"


def fr_rows(season):
    """Every game of the season as the site's calendar gets them: regular season, play-offs and play-downs."""
    def ask(what):
        return json.loads(fetch(f"{FR}wp-admin/admin-ajax.php?action={what}") or '{"data": {"data": []}}')["data"]["data"]
    for c in ask("get_competition_by_type&id_type=1"):
        if c["saison"] == season + 1:
            for p in ask(f"get_phases&competition_id={c['id']}"):
                for g in ask(f"get_rencontres&page=&equipe_id=&competition_id={c['id']}&phase_id={p['id']}"
                             "&date_min=&date_max=&par_page=300&journee=&limite=0"):
                    if g["receveur"] and g["visiteur"] and g["date_rencontre"]:
                        yield g


def fr_team(t):
    return t["libelle_court"].strip().title()  # CERGY-PONTOISE


def fr_url(g):
    return f"{FR}rencontre/{g['id']}"


def fr_list(season):
    out = []
    for g in fr_rows(season):
        won = {s["equipe_id"]: s["score"] for s in g["score"] or []}
        score = [won.get(g[k]["id"]) for k in ("receveur", "visiteur")]
        if g["etat"] == "T" and None not in score:
            out.append({"id": str(g["id"]), "date": g["date_rencontre"][:10], "home": fr_team(g["receveur"]),
                        "away": fr_team(g["visiteur"]), "score": score, "so": g["victoire_par"] == "TAB", "urls": [fr_url(g)]})
    return out


def fr_data(page):
    """The report as data; the page carries it for its own script."""
    return json.loads(html.unescape(re.search(r':data="(\{&quot;.*?)"', page, re.S)[1]))


def fr(g, raw):
    """Goalies in and out, goals and the real ends of the penalties, all to the second."""
    d = fr_data(raw[0])
    side = {d["receveur"]["id"]: "h", d["visiteur"]["id"]: "a"}
    goals, pens = [], []
    for e in d["evenements"]:
        s = side.get((e.get("equipe") or {}).get("id"))
        if e["type"] == "BUT":
            goals.append((e["temps"], s))
        elif e["type"] == "SANCTION" and (e["temps_penalite"] or 99) <= 5:
            a = e["temps"] if e["temps_debut_sanction"] is None else e["temps_debut_sanction"]
            pens.append([s, a, e["temps_fin_sanction"] or a + 60 * e["temps_penalite"]])
    end = max([3600] + [t for t, _ in goals])
    ev = {"h": [], "a": []}
    for m in d["mouvements"]:
        s = side[m["equipe"]["id"]]
        ev[s].append((m["temps_rentree_secondes"], "in"))
        if m["temps_sortie_secondes"] is not None:
            ev[s].append((m["temps_sortie_secondes"], "out"))
    coach = {side.get(x["equipe_id"]): f"{x['nom']}, {x['prenom']}" for x in d["staffs"]
             if "principal" in ((x["attributs"] or {}).get("libelle") or "")}
    return game(g, goals, {s: stints(ev[s], end) for s in "ha"}, pens, (coach.get("h"), coach.get("a")), end=end)


# ---- NHL -----------------------------------------------------------------------------------------
NHL_RAW = DATA / "raw"  # play-by-play and shifts, the watcher's own files (ingest.py)


def nh_raw(kind, i):
    p = NHL_RAW / kind / f"{i}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def nh_team(t):
    return f"{t['placeName']['default']} {t['commonName']['default']}"


def nh_shifts_again(i, settled):
    """Right after a game the shifts are often missing or incomplete: once more some hours later, kept when there are more."""
    p = NHL_RAW / "shifts" / f"{i}.json"
    if time.time() < settled or p.exists() and p.stat().st_mtime > settled:
        return
    new = api.get_json(f"{api.STATS}/shiftcharts?cayenneExp=gameId={i}")
    old = nh_raw("shifts", i) or {"data": []}
    if len(new.get("data") or []) >= max(1, len(old["data"])):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(new), encoding="utf-8")
    time.sleep(PAUSE)


def nh_new(season, known):
    """Download the finished games of the last days that the watcher has not; on the laptop it usually has them all."""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    last = max((g["date"] for g in known.values()), default=f"{season}-10-01")
    day, end = f"{date.fromisoformat(last) - timedelta(2)}", min(f"{today}", f"{season + 1}-06-30")
    while day and day <= end:
        week = api.schedule(day)
        for g in (g for d in week.get("gameWeek", []) for g in d["games"]):
            if g["gameType"] in (2, 3) and g["gameState"] in ("OFF", "FINAL") and str(g["id"]).startswith(str(season)):
                if not (NHL_RAW / "pbp" / f"{g['id']}.json").exists():
                    api.shifts(g["id"], api.play_by_play(g["id"]))
                    time.sleep(PAUSE)
                nh_shifts_again(g["id"], datetime.fromisoformat(g["startTimeUTC"].replace("Z", "+00:00")).timestamp() + 6 * 3600)
        day = week.get("nextStartDate")
    if not api.WEEK.exists() or time.time() - api.WEEK.stat().st_mtime > 12 * 3600:
        api.schedule(today)  # leaves the coming week for pullgames.py


def nh_list(season):
    """Every finished game on the disk; those listed before are not opened again."""
    f = ROOT / f"nh_{season}_list.json"
    known = {g["id"]: g for g in json.loads(f.read_text(encoding="utf-8"))} if f.exists() else {}
    nh_new(season, known)
    for p in sorted((NHL_RAW / "pbp").glob(f"{season}*.json")):
        if p.stem not in known:
            d = nh_raw("pbp", p.stem)
            if d["gameState"] in ("OFF", "FINAL") and d["gameType"] in (2, 3):
                known[p.stem] = {"id": p.stem, "date": d["gameDate"], "home": nh_team(d["homeTeam"]), "away": nh_team(d["awayTeam"]),
                                 "score": [d["homeTeam"]["score"], d["awayTeam"]["score"]],
                                 "so": (d.get("gameOutcome") or {}).get("lastPeriodType") == "SO", "urls": []}
    return list(known.values())


def nh_codes(marks, still=None):
    """[(second, net empty)] of all events -> [[from, to]], halfway between the events around each change.
    `still` is the end given to a net that is empty in the last event (a game being played)."""
    out, since, last = [], None, 0
    for t, bare in marks:
        at = (last + t) // 2 if t - last > 4 else t
        if bare and since is None:
            since = at
        elif not bare and since is not None:
            out.append([since, max(at, since + 1)])
            since = None
        last = t
    return out + ([[since, still or max(last, since + 1)]] if since is not None else [])


def nh_events(d):
    """(goals, penalties, {side: [(second, net empty)]}, last second) of a play-by-play."""
    home = d["homeTeam"]["id"]
    at = lambda p: 1200 * (p["periodDescriptor"]["number"] - 1) + sec(p["timeInPeriod"])
    plays = [p for p in d["plays"] if p["periodDescriptor"]["periodType"] != "SO"]
    who = lambda p: "h" if p["details"].get("eventOwnerTeamId") == home else "a"
    goals = [(at(p), who(p)) for p in plays if p["typeDescKey"] == "goal"]
    pens = [(who(p), at(p), p["details"].get("duration"), p["details"].get("committedByPlayerId") or p["details"].get("servedByPlayerId"))
            for p in plays if p["typeDescKey"] == "penalty"]
    marks = {s: sorted(((at(p), p["situationCode"][i] == "0") for p in plays if len(p.get("situationCode") or "") == 4),
                       key=lambda x: x[0]) for s, i in (("h", 3), ("a", 0))}  # by time only: the order within a second matters
    return goals, pens, marks, max([0] + [at(p) for p in plays])


def nh(g, raw):
    """The goalies' shifts to the second. About a third of the games of 2026/27 came without them: there the state of
    the ice in every event is used (situationCode: away goalie, away skaters, home skaters, home goalie), which gave the
    same answer in all 314 three-down situations where both exist, the minute within 12 s in nine of ten."""
    d = nh_raw("pbp", g["id"])
    home = d["homeTeam"]["id"]
    goals, pens, seen, last = nh_events(d)
    end = max(3600, last)
    goalies = {p["playerId"]: "h" if p["teamId"] == home else "a" for p in d["rosterSpots"] if p["positionCode"] == "G"}
    on = {"h": [], "a": []}
    for x in (nh_raw("shifts", g["id"]) or {"data": []})["data"]:
        if x["playerId"] in goalies and x.get("typeCode", 517) == 517 and x.get("duration"):
            base = 1200 * (x["period"] - 1)
            on[goalies[x["playerId"]]].append((base + sec(x["startTime"]), base + sec(x["endTime"])))
    empty = {}
    for s in "ha":
        marks = seen[s]
        if not on["h"] or not on["a"]:
            empty[s] = nh_codes(marks)
            continue
        now, out = 0, []
        for a, b in sorted(on[s]) + [(end, end)]:
            inside = [bare for t, bare in marks if now + 2 < t < a - 2]
            if a > now and (not inside or any(inside)):  # else a hole in the shifts: the events saw him in the net
                out.append([now, a])
            now = max(now, b)
        empty[s] = out
    return game(g, goals, empty, penalties(pens, goals), end=end, approx=not on["h"] or not on["a"])


# ---- AHL -----------------------------------------------------------------------------------------
AH = "https://lscluster.hockeytech.com/"
AH_IDS = {2025: (1027774, 1028925), 2026: (1029071, 1030222)}  # regular season, in the order of the schedule; add by hand
AH_NAME = {
    "Abbotsford": "Abbotsford Canucks", "Bakersfield": "Bakersfield Condors", "Belleville": "Belleville Senators",
    "Bridgeport": "Bridgeport Islanders", "Calgary": "Calgary Wranglers", "Charlotte": "Charlotte Checkers",
    "Chicago": "Chicago Wolves", "Cleveland": "Cleveland Monsters", "Coachella Valley": "Coachella Valley Firebirds",
    "Colorado": "Colorado Eagles", "Grand Rapids": "Grand Rapids Griffins", "Hamilton": "Hamilton Hammers",
    "Hartford": "Hartford Wolf Pack", "Henderson": "Henderson Silver Knights", "Hershey": "Hershey Bears", "Iowa": "Iowa Wild",
    "Laval": "Laval Rocket", "Lehigh Valley": "Lehigh Valley Phantoms", "Manitoba": "Manitoba Moose",
    "Milwaukee": "Milwaukee Admirals", "Ontario": "Ontario Reign", "Providence": "Providence Bruins",
    "Rochester": "Rochester Americans", "Rockford": "Rockford IceHogs", "San Diego": "San Diego Gulls",
    "San Jose": "San Jose Barracuda", "Springfield": "Springfield Thunderbirds", "Syracuse": "Syracuse Crunch",
    "Texas": "Texas Stars", "Toronto": "Toronto Marlies", "Tucson": "Tucson Roadrunners", "Utica": "Utica Comets",
    "Wilkes-Barre/Scranton": "Wilkes-Barre/Scranton Penguins"}


def ah_url(i):
    return f"{AH}game_reports/official-game-report.php?lang_id=1&client_code=ahl&game_id={i}"


def ah_head(i, page):
    """The game a report is about; None while it is not there or not finished."""
    m = re.search(r"Gamesheet: (.+?) at (.+?) - (\w{3} \d{1,2}, \d{4})", text(page or ""))
    t = text(page or "")
    score = re.search(rf"{re.escape(m[1])} (\d+) at {re.escape(m[2])} (\d+)", t) if m else None
    if not score or not re.search(r"Game End: \d", t):
        return None
    return {"id": str(i), "date": f"{datetime.strptime(m[3], '%b %d, %Y'):%Y-%m-%d}", "home": AH_NAME.get(m[2], m[2]),
            "away": AH_NAME.get(m[1], m[1]), "score": [int(score[2]), int(score[1])], "so": bool(re.search(r"SCORING 1 2 3 .*?SO T ", t)),
            "ot": bool(re.search(r"SCORING 1 2 3 OT", t)), "urls": [ah_url(i)]}


def ah_list(season):
    """The finished games. Reports appear with the game, so the numbers are tried upwards until twenty in a row are missing."""
    f, raw = ROOT / f"ah_{season}_list.json", ROOT / "raw" / "ah"
    known = {int(g["id"]): g for g in json.loads(f.read_text(encoding="utf-8"))} if f.exists() else {}
    lo, hi = AH_IDS.get(season, (0, -1))

    def one(i):
        p = raw / f"{i}.gz"
        page = json.loads(gzip.decompress(p.read_bytes()))[0] if p.exists() else fetch(ah_url(i))
        g = ah_head(i, page)
        if g and not p.exists():
            p.write_bytes(gzip.compress(json.dumps([page], ensure_ascii=False).encode("utf-8")))
        return i, g
    todo = [i for i in range(lo, hi + 1) if i not in known]
    with ThreadPoolExecutor(WORKERS) as ex:
        for k in range(0, len(todo), 20):
            found = {i: g for i, g in ex.map(one, todo[k:k + 20]) if g}
            known.update(found)
            if not found and todo[k] > max(known, default=0):
                break
    return [known[i] for i in sorted(known)]


def ah_spells(gone, goals, bare, own, side, end=3600):
    """spells(), but a short absence without a goal while the net was empty is no pull: here the goalie's minutes also
    leave out delayed penalties. Tried on 1,723 NHL games with exact times, such cases were wrong 16 times in 20.
    More than 8 minutes is a change of goalies never written down."""
    if not 0 < gone <= 480 or gone < 60 and not any(t >= 2400 for t in bare + own):
        return []
    return spells(gone, goals, bare, own, side, end=end)


def ah_report(page):
    """Goals, goals into each side's empty net, goals with six skaters, penalties, and how long each side had a goalie on."""
    rows = [[text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)] for r in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)]
    period = lambda p: {"1st": 0, "2nd": 1200, "3rd": 2400, "OT": 3600}.get(p, 3600 + 1200 * (int(p[0]) - 1) if re.fullmatch(r"\dOT", p) else None)
    goals, own, bare, pens, was = [], {"h": [], "a": []}, {"h": [], "a": []}, [], (0, 0)
    for c in rows:
        if len(c) >= 12 and re.fullmatch(r"\d+ - \d+", c[0]) and period(c[2]) is not None and re.fullmatch(r"\d+:\d\d", c[4]):
            now = tuple(map(int, c[0].split(" - ")))  # visitors first
            s, t = "a" if now[0] > was[0] else "h", period(c[2]) + sec(c[4])
            was = now
            goals.append((t, s))
            if "EN" in c[7]:
                bare["a" if s == "h" else "h"].append(t)
            on = c[9 if s == "a" else 11].split()
            if len(on) >= 6:
                own[s].append(t)
        elif len(c) >= 6 and c[1] in ("V", "H") and period(c[0]) is not None and re.fullmatch(r"\d+:\d\d", c[5]):
            pens.append(("h" if c[1] == "H" else "a", period(c[0]) + sec(c[5]), int(float(c[3] or 0)), c[2]))
    played = [sec(x) for x in re.findall(r"Totals: (\d+:\d\d) \d+ \d+ \d+", text(page))]  # visitors, home
    if len(played) != 2:
        raise ValueError("no goalie minutes")
    return goals, bare, own, pens, {"a": played[0], "h": played[1]}


def ah(g, raw):
    """Like DEL2: how long each goalie played, and which goals went into an empty net (EN); the times are worked out."""
    goals, bare, own, pens, played = ah_report(raw[0])
    over = [t for t, _ in goals if t > 3600]
    end = 3600 if not g["ot"] else over[-1] if over and not g["so"] else 3900
    empty = {s: ah_spells(end - played[s], goals, bare[s], own[s], s) for s in "ha"}
    return game(g, goals, empty, penalties(pens, goals), end=end, approx=True)


LEAGUES = {
    "fi": ("Liiga", "Finland", fi_list, fi),
    "me": ("Mestis", "Finland", me_list, me),
    "de": ("DEL", "Germany", de_list, de),
    "d2": ("DEL2", "Germany", d2_list, d2),
    "ch": ("National League", "Switzerland", ch_list, ch),
    "at": ("ICE Hockey League", "Austria", lambda s: _hz_list("icehl.hokejovyzapis.cz", s), hz),
    "se": ("SHL", "Sweden", se_list, se),
    "sa": ("HockeyAllsvenskan", "Sweden", lambda s: se_list(s, "sa"), se),
    "dk": ("Metal Ligaen", "Denmark", lambda s: _hz_list("den.hokejovyzapis.cz", s), hz),
    "cz": ("Extraliga", "Czechia", cz_list, cz),
    "uk": ("Elite League", "United Kingdom", uk_list, uk),
    "fr": ("Ligue Magnus", "France", fr_list, fr),
    "nh": ("NHL", "North America", nh_list, nh),
    "ah": ("AHL", "North America", ah_list, ah),
}


def collect(league, season, log=print, reparse=False):
    """Download the reports that are missing and return every parsed game of the season."""
    lister, parse = LEAGUES[league][2:]
    raw_dir = ROOT / "raw" / league
    raw_dir.mkdir(parents=True, exist_ok=True)
    out_file = ROOT / f"{league}_{season}.json"
    index = ROOT / f"{league}_{season}_list.json"
    have = json.loads(out_file.read_text(encoding="utf-8")) if out_file.exists() and not reparse else {}
    if reparse and index.exists():
        games = json.loads(index.read_text(encoding="utf-8"))
    else:
        games = lister(season)
        index.write_text(json.dumps(games, ensure_ascii=False), encoding="utf-8")
    recent = f"{datetime.now(BERLIN).date() - timedelta(2):%Y-%m-%d}"
    bad = []

    def one(g):
        g = {**g, "league": league, "season": season}
        p = raw_dir / f"{g['id']}.gz"
        if not g["urls"]:  # NHL: on the disk already
            try:
                return parse(g, None)
            except Exception as e:
                bad.append(f"{g['id']}: {e.__class__.__name__} {e}")
                return None
        # reports get corrected in the first days: read those again
        if not p.exists() or (not reparse and g["date"] >= recent):
            raw = []
            for u in g["urls"]:
                raw.append(fetch(u))
                time.sleep(GENTLE.get(league, 0))
            if raw[0] is None or league == "d2" and not d2_whole(raw):
                return None
            p.write_bytes(gzip.compress(json.dumps(raw, ensure_ascii=False).encode("utf-8")))
        raw = json.loads(gzip.decompress(p.read_bytes()))
        try:
            return parse(g, raw)
        except Exception as e:
            bad.append(f"{g['id']}: {e.__class__.__name__} {e}")
            return None

    todo = [g for g in games if g["id"] not in have or g["date"] >= recent]
    with ThreadPoolExecutor(1 if league in GENTLE else WORKERS) as ex:
        for r in ex.map(one, todo):
            if r:
                have[r["id"]] = r
    out_file.write_text(json.dumps(have, ensure_ascii=False), encoding="utf-8")
    log(f"{league} {season}: {len(games)} finished games, {len(todo)} read, "
        f"{sum(not g['ok'] for g in have.values())} with goals that do not add up"
        + (f", {len(bad)} unreadable ({bad[0][:120]})" if bad else ""))
    return list(have.values())
