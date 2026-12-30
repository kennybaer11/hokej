"""European games being played right now, for the live box on betken.cz/hockey/pulls.   py -m nhlmodel pulls --live

Same sources and readers as pullfeeds.py, asked while the game is on. One round gives a list of
  {league, id, start, home, away, h, a, phase, period, clock, approx, net, pulls, since, seen}
  phase   play | break | ot | so | end        clock    seconds of play; approx = estimated, see _estimate
  net     'h' / 'a' when that team trails and its net is empty now, with net_at; None otherwise
  maybe   it may still be only a delayed penalty: out for 40 seconds at most, before 57:00, no power play
  pulls   {h: [[from, to]], a: ...} empty nets of the third period so far      since   second of the last goal
Only a game near a three-goal deficit late on is asked often (FAST), the others every SLOW seconds.
Liiga and the DEL need no coach here; the chances are added by the site from hockey.pull_team.

Where the clock comes from: Liiga, Mestis, Ligue Magnus, ICE, Metal Ligaen and Sweden show it. The National League gives whole minutes, the
Extraliga the minute of the last comment (its pulls too: 86 of 133 found this season, 5 false), the DEL and the Elite League only the time of the last event.
DEL2 (not read live at present, see GAMES) says nothing of goalies leaving, but the box score counts their minutes along: when the clock runs and the
goalie's time does not, the net is empty (d2_parsed). So does the AHL's report (ah_parsed), which
moves only with an event, about every two minutes: the minute between two is estimated.
"""
import json
import re
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import config, pullgames
from .api import WEB, WEEK
from .pullfeeds import (AH_IDS, AH_NAME, LEAGUES, NOT_YET, PULL_TXT, ROOT, S3, SWE, UK, ah_report, ah_spells, ah_url, d2_gone, d2_report, d2_rows, fetch, fr_data, fr_rows,
                        fr_team, fr_url, me_events, me_rows, me_url, nh_codes, nh_events, penalties, sec, spells, text, uk_rows)
from .pulls import MAX_EMPTY, _delayed, _margin, _strength

OUT = ROOT / "live.json"
PRAGUE = pullgames.PRAGUE
FAST, SLOW, INDEX = 20, 60, 240  # seconds between two reads of a hot game, of the others, of the list of games
LONGEST = timedelta(hours=3, minutes=30)
KEEP = 20 * 60  # a finished game stays in the box this long
RATIO = 0.65  # seconds of play per second in the hall while a period is on; 0.62-0.77 in four games on 27 Dec 2026


# ---- which games: (id, start, home, away, extra for the reader, urls) ----------------------------------------------
def _fi(season, day):
    for t in ("runkosarja", "playoffs"):
        for g in json.loads(fetch(f"https://liiga.fi/api/v2/games?tournament={t}&season={season + 1}") or "[]"):
            yield (g["id"], pullgames._utc(g["start"]), g["homeTeam"]["teamName"], g["awayTeam"]["teamName"], {},
                   [f"https://liiga.fi/api/v2/games/{g['season']}/{g['id']}"])


def _de(season, day):
    month = pullgames.DEL_MONTHS[(day.month - 9) % 12] if day.month not in (4, 5) else None
    base = f"https://www.penny-del.org/statistik/saison-{season}-{(season + 1) % 100}"
    for u in [f"{base}/hauptrunde/spielplan/monat/{month}"] * bool(month) + [f"{base}/playoffs/spielplan"] * (day.month in (3, 4, 5)):
        for r in re.findall(r"<tr.*?</tr>", fetch(u) or "", re.S):
            t = re.search(r'schedule__time">\s*(\d\d:\d\d)', r)
            # the report is linked once the game is on
            m = re.search(r"/statistik/spieldetails/((\d\d)(\d\d)(\d{4})_(.+?)_gg_(.+?)_(\d+))\"", r)
            teams = [text(x) for x in re.findall(r'<h6 class="team-meta__name[^>]*>(.*?)</h6>', r, re.S)]
            if t and m and len(teams) == 2:
                yield (m[7], pullgames._local(f"{m[4]}-{m[3]}-{m[2]}", t[1]), *teams, {"home": m[5], "away": m[6]},
                       [f"https://www.penny-del.org/statistik/spieldetails/{m[1]}"])


def _d2(season, day):
    for i, d, t, home, away, *_, u in d2_rows(season):
        if d == str(day):
            yield i, pullgames._local(d, t), home, away, {}, [f"{u}/spielbericht", f"{u}/boxscore"]


def _ch(season, day):
    for g in json.loads(fetch(f"https://www.nationalleague.ch/api/games?season={season + 1}") or "[]"):
        if g["gameId"].startswith(f"{season + 1}1105") and not g["isExhibition"]:
            yield (g["gameId"], pullgames._utc(g["date"]), g["homeTeamName"], g["awayTeamName"], {},
                   [f"https://www.nationalleague.ch/api/games/{g['gameId']}"])


def _hz(host):
    def read(season, day):
        for g in json.loads(fetch(f"{S3}{host}/league-matches/{season}/1.json") or '{"matches": []}')["matches"]:
            if g["start_date"].startswith(str(day)):
                yield (g["id"], pullgames._local(g["start_date"][:10], g["start_date"][11:16]), g["home"]["name"],
                       g["guest"]["name"], {}, [f"{S3}{host}/widget/esports/match/{g['id']}.json"])
    return read


def _se(league):
    """The schedule links a game only when it is over, the page of the day from its start on."""
    def read(season, day):
        teams = {(h, a): s for s, h, a in pullgames.READ[league](season, [day]) if s.date() == day}
        if not teams:
            return
        page = fetch(f"https://stats.swehockey.se/GamesByDate/{day}/ByTime/90") or ""
        for r in re.split(r"<tr[^>]*>", page):
            m = re.search(r"/Game/Events/(\d+)", r)
            pair = next((tuple(p.strip() for p in x.split(" - ", 1)) for x in
                         map(text, re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)) if " - " in x), None)
            if m and pair in teams:
                yield m[1], teams[pair], *pair, {}, [f"https://stats.swehockey.se/Game/Events/{m[1]}"]
    return read


def _cz(season, day):
    u = f"https://json.esports.cz/hokejcz/scoreboard/{day}.json"
    m = json.loads(fetch(u) or "{}")
    for g in (m.get("101") or {}).get("matches", []) if isinstance(m, dict) else []:
        if re.fullmatch(r"\d\d?:\d\d", g.get("time") or ""):
            hid = g["hokejcz_id"]
            yield (hid, pullgames._local(day, g["time"].zfill(5)), g["home"]["short_name"], g["visitor"]["short_name"], {},
                   [u, f"https://s3-eu-west-1.amazonaws.com/hokej.cz/match/{season}/full/{hid}.json"])


def _uk(season, day):
    for d, t, _, home, _, _, away, path in uk_rows(season):
        if d == str(day):
            yield (re.search(r"\d+", path)[0], pullgames._local(d, t, pullgames.ZoneInfo("Europe/London")).astimezone(PRAGUE),
                   home, away, {}, [f"{UK}{path}/events"])


def _fr(season, day):
    for g in fr_rows(season):
        if g["date_rencontre"].startswith(str(day)):
            yield (g["id"], pullgames._local(str(day), g["date_rencontre"][11:16]), fr_team(g["receveur"]), fr_team(g["visiteur"]), {},
                   [fr_url(g)])


def _me(season, day):
    for stage, i, d, t, home, away, _, _ in me_rows(season):
        if d == str(day):
            yield i, pullgames._local(d, t, pullgames.ZoneInfo("Europe/Helsinki")).astimezone(PRAGUE), home, away, {}, [me_url(season, stage, i)]


def _sp(season, day):
    if day.month == 12 and day.day >= 26:
        for i, start, home, away, url in pullgames.cup_games():
            yield i, start, home, away, {}, [url]


def _nh(season, day):
    """From the week the watcher last read: no request of its own."""
    for wk in json.loads(WEEK.read_text(encoding="utf-8"))["gameWeek"]:
        for g in wk["games"]:
            if g["gameType"] in (2, 3) and g.get("gameScheduleState", "OK") == "OK":
                yield (g["id"], pullgames._utc(g["startTimeUTC"]), pullgames.NHL_NAME[g["homeTeam"]["abbrev"]],
                       pullgames.NHL_NAME[g["awayTeam"]["abbrev"]], {}, [f"{WEB}/gamecenter/{g['id']}/play-by-play"])


_ah_seen = {}  # number of a report -> (home, away, day), once it has appeared
_ah_from = {}


def ah_first(season):
    """A number a little below tonight's reports: the last finished game on file, or, where the statistics are not kept
    (the server), found by halving: reports exist up to about today's games."""
    f = ROOT / f"ah_{season}_list.json"
    if f.exists():
        return max(int(g["id"]) for g in json.loads(f.read_text(encoding="utf-8")))
    if season not in _ah_from:
        lo, hi = AH_IDS[season]
        while hi - lo > 1:
            mid = (lo + hi) // 2
            # one number may be missing: a game that was put off
            if any("Gamesheet:" in text(fetch(ah_url(i)) or "") for i in range(mid, mid + 3)):
                lo = mid
            else:
                hi = mid
        _ah_from[season] = max(AH_IDS[season][0], lo - 25) - 1
    return _ah_from[season]


def _ah(season, day):
    """A report appears just before its game and the numbers do not follow the starting times, so they are tried upwards
    from the last finished game known until every game that should be on has its own."""
    now = datetime.now(PRAGUE)
    want = {}
    for start, home, away in pullgames.READ["ah"](season, [day]):
        if start - timedelta(minutes=5) <= now <= start + LONGEST:
            want[home, away, start.astimezone(timezone(timedelta(hours=-6))).date()] = start
    if not want:
        return
    i, missing = ah_first(season), 0
    while want and missing < 15:
        i += 1
        if i not in _ah_seen:
            m = re.search(r"Gamesheet: (.+?) at (.+?) - (\w{3} \d{1,2}, \d{4})", text(fetch(ah_url(i)) or ""))
            if not m:
                missing += 1
                continue
            _ah_seen[i] = (AH_NAME.get(m[2], m[2]), AH_NAME.get(m[1], m[1]), datetime.strptime(m[3], "%b %d, %Y").date())
        missing = 0
        if (start := want.pop(_ah_seen[i], None)):
            yield i, start, *_ah_seen[i][:2], {}, [ah_url(i)]


# without DEL2: del-2.org refused both machines on 30 Dec 2026, so it is read once a day for the statistics only. To bring
# it back add "d2": _d2 (its readers below are kept and work)
NIGHT = {"nh", "ah"}  # played across midnight in Prague
GAMES = {"nh": _nh, "ah": _ah, "fi": _fi, "me": _me, "de": _de, "ch": _ch, "at": _hz("icehl.hokejovyzapis.cz"), "se": _se("se"), "sa": _se("sa"),
         "dk": _hz("den.hokejovyzapis.cz"), "cz": _cz, "uk": _uk, "fr": _fr, "sp": _sp}


# ---- where the game stands: {phase, clock, h, a} or None before the start; clock None = only the events tell ---------
def fi_now(raw, g):
    j = json.loads(raw[0])["game"]
    if not j["started"]:
        return None
    t = j["gameTime"] or 0
    over = "end" if j["ended"] else None
    return {"phase": over or ("ot" if t > 3600 else "break" if t in (1200, 2400, 3600) else "play"), "clock": t,
            "h": j["homeTeam"]["goals"], "a": j["awayTeam"]["goals"]}


def de_now(raw, g):
    at = {k: [sec(t) for t in re.findall(rf'alc-highlight">(?:\s|<[^>]*>)*(\d+:\d\d)\s*<(?:(?!</tr>).)*?{k}', raw[0], re.S)]
          for k in ("Drittelstart", "Drittelende")}
    if not at["Drittelstart"]:
        return None
    end = max(at["Drittelende"], default=-1)
    stopped = end >= 0 and end not in at["Drittelstart"] and end >= max(at["Drittelstart"])
    over = 'data-gamedetail-live="0"' in raw[0] and end >= 3600
    return {"phase": "end" if over else "break" if stopped else "play", "clock": end if stopped else None,
            "period": max(at["Drittelstart"]) // 1200 + 1}


def ch_now(raw, g):
    o = json.loads(raw[0])["overview"]
    if o["status"] == "beforeStartOfPlay":
        return None
    over = o["status"] in ("finished", "end")
    brk = re.search("pause|break|intermission", o["status"] or "", re.I)
    return {"phase": "end" if over else "so" if o["isShootout"] else "ot" if o["isOvertime"] else "break" if brk else "play",
            "clock": 60 * o["gameTime"] if o["gameTime"] else None, "approx": True,
            "h": o["homeTeamResult"], "a": o["awayTeamResult"]}


def hz_now(raw, g):
    d = json.loads(raw[0])["data"]["gameData"]
    if not d["gameStatus"]:
        return None
    t, what = d["liveTime"] or 0, (d["liveTimeGamePhase"] or "").upper()
    phase = ("end" if d["gameStatus"] == 4 or "END OF GAME" in what else "so" if "SHOOT" in what else "ot" if "OVER" in what
             else "break" if re.search("BREAK|INTERM|END", what) or t in (1200, 2400) else "play")
    return {"phase": phase, "clock": t, "h": d["homeTeamScore"] or 0, "a": d["awayTeamScore"] or 0}


def se_now(raw, g):
    # "... 0 - 3 (0-3, 0-0) 2nd period 01:19" or "... Powerplay (5 on 4) for VIK (03:15)": it restarts in every period
    m = re.search(r"\) (?:Shots [^()]*\([^)]*\) )?(\d+) - (\d+) \([^)]*\) (.{0,90})", text(raw[0]))
    if not m:
        return None
    s = {"h": int(m[1]), "a": int(m[2])}
    p = re.match(r"(\d)(?:st|nd|rd|th) period (?:ended|(?:Powerplay|\d on \d)?.*?(\d+:\d\d))", m[3])
    if m[3].startswith(("Final", "Game Finished")):
        return {**s, "phase": "end", "clock": None}
    if p:
        n = int(p[1])
        return {**s, "phase": "play" if p[2] else "break", "clock": 1200 * (n - 1) + sec(p[2]) if p[2] else 1200 * n}
    if (o := re.match(r"(Overtime|Shoot|Game Winning)\D*(\d+:\d\d)?", m[3], re.I)):
        return {**s, "phase": "ot" if o[1].lower() == "overtime" else "so", "clock": 3600 + sec(o[2]) if o[2] else 3600}
    return None


def cz_now(raw, g):
    m = next((m for v in json.loads(raw[0]).values() for m in v.get("matches", []) if str(m["hokejcz_id"]) == g["id"]), None)
    if not m or m["match_status"] not in ("live", "po zápase"):
        return None
    what = m.get("match_actual_time_name") or ""
    done = re.match(r"(\d)\. přest", what)
    said = [sec(c["time"]) for c in cz_comments(raw) if re.fullmatch(r"\d+:\d\d", str(c.get("time")))]
    phase = ("end" if m["match_status"] == "po zápase" else "break" if "přest" in what else "so" if "nájezd" in what
             else "ot" if "prodl" in what else "play")
    return {"phase": phase, "clock": 1200 * int(done[1]) if done else None, "last": max(said, default=0),
            "h": int(m["score_home"] or 0), "a": int(m["score_visitor"] or 0)}


def cz_comments(raw):
    com = json.loads(raw[1]) if len(raw) > 1 and raw[1] else {}
    items = next(iter((com.get("comments") or {}).values()), []) or []
    return [items] if isinstance(items, dict) else items


def cz_parsed(raw, g):
    """The commentary carries the running score, so goals can be read from it; who left the ice only from the words."""
    goals, said, prev = [], [], [0, 0]
    for c in sorted((c for c in cz_comments(raw) if re.fullmatch(r"\d+:\d\d", str(c.get("time")))), key=lambda c: sec(c["time"])):
        t, a = sec(c["time"]), c.get("@attributes", {})
        now = [int(a.get("score1") or 0), int(a.get("score2") or 0)]
        for i, s in enumerate("ha"):
            goals += [[t, s]] * max(0, now[i] - prev[i])
        prev = now
        if t >= 3000 and PULL_TXT.search(str(c.get("message"))) and not NOT_YET.search(str(c.get("message"))):
            said.append(t)
    empty = {"h": [], "a": []}
    for t in said[:1]:
        diff = sum(1 if s == "h" else -1 for x, s in goals if x <= t)
        if diff:
            empty["h" if diff < 0 else "a"].append([t, next((x for x, _ in goals if x > t), 10 ** 6)])
    return {"goals": goals, "empty": empty, "end": 10 ** 6}


def uk_now(raw, g):
    # section headings, the newest first; the ticker above them has the other games' "final"
    m = re.search(r'font-size-bigger text-center[^>]*>\s*(before game|(\d)(?:st|nd|rd) (period|intermission)|overtime|shoot-?out|end)\s*<',
                  raw[0], re.I)
    if not m or m[1].lower() == "before game":
        return None
    what = m[1].lower()
    if m[2]:
        return {"phase": "play" if m[3].lower() == "period" else "break",
                "clock": None if m[3].lower() == "period" else 1200 * int(m[2]), "period": int(m[2])}
    return {"phase": "ot" if what == "overtime" else "so" if what.startswith("shoot") else "end", "clock": None}


def me_now(raw, g):
    head = re.search(r'class="head ([^"]*)".*?class="score">\s*(?:(\d+) &ndash; (\d+))?.*?class="status">\s*(\d+:\d\d)?', raw[0], re.S)
    if not head or "started" not in head[1]:
        return None
    t = sec(head[4]) if head[4] else None
    phase = ("end" if "finished" in head[1] else "so" if ">Shootout<" in raw[0] else "ot" if ">Overtime<" in raw[0]
             else "break" if t in (1200, 2400, 3600) else "play")
    return {"phase": phase, "clock": t, **({"h": int(head[2]), "a": int(head[3])} if head[2] else {})}


def _d2_status(page):
    """('play' | 'break' | 'ot' | 'so' | 'end', seconds or None) from "3. Drittel (55:02)"; None before the start."""
    m = re.search(r'game-hero-status[^>]*>(.*?)</div>', page or "", re.S)
    s = text(m[1]) if m else ""
    t = re.search(r"\((\d+:\d\d)\)", s)
    if (p := re.match(r"(\d)\. Drittel", s)):
        at = sec(t[1]) if t else 1200 * int(p[1])
        return "break" if at == 1200 * int(p[1]) else "play", at
    if re.match(r"(Spiel )?beendet", s, re.I):
        return "end", None
    if re.match(r"Overtime|Verl", s, re.I):
        return "ot", sec(t[1]) if t else 3600
    return ("so", 3900) if re.match(r"Penalty|Shoot", s, re.I) else None


def d2_now(raw, g):
    s = _d2_status(raw[0])
    score = re.search(r'game-hero-score">\s*(\d+)\s*<span>:</span>\s*(\d+)', raw[0])
    return {"phase": s[0], "clock": s[1], "h": int(score[1]), "a": int(score[2])} if s and score else None


def d2_follow(m, clock, gone, first):
    """One team's empty net from read to read; m = {clock, gone, on, nets} is kept between them. While the clock moves
    and the goalie's minutes do not, he is out."""
    if "clock" not in m:
        m.update(nets=first, on=False)  # what happened before the first look is an estimate
    else:
        dc, du = clock - m["clock"], gone - m["gone"]
        if dc <= 0 or du > dc + 2:  # a stoppage, or the box score was corrected
            m.update(clock=clock, gone=gone)
            return
        if m["on"]:
            if du < dc - 2:
                m["on"], m["nets"][-1][1] = False, m["clock"] + max(du, 0)
        elif du >= 3:
            m["on"], start = True, clock - du
            if m["nets"] and start - m["nets"][-1][1] <= 2:
                m["nets"][-1][1] = 10 ** 6
            else:
                m["nets"].append([start, 10 ** 6])
    m.update(clock=clock, gone=gone)


def d2_parsed(raw, g):
    goals, pens = d2_report(raw[0])
    at = _d2_status(raw[1])
    mem = g.setdefault("nets", {"h": {}, "a": {}})
    if at and at[0] in ("play", "break") and at[1] and at[1] >= 2400:
        for s, gone in d2_gone(raw[1], at[1]).items():
            if gone is not None and gone < 1200:
                d2_follow(mem[s], at[1], gone, [] if "clock" in mem[s] else spells(
                    gone, [x[:2] for x in goals], [t for t, w, how in goals if w != s and "EN" in how],
                    [t for t, w, how in goals if w == s and "EA" in how], s, end=at[1]))
    goals = [x[:2] for x in goals]
    return {"goals": goals, "pens": penalties(pens, goals), "empty": {s: [list(x) for x in mem[s].get("nets", [])] for s in "ha"},
            "end": 10 ** 6}


def fr_now(raw, g):
    d = fr_data(raw[0])
    if not d["est_debute"]:
        return None
    # while it runs, the clock is the time since "reference_debut", which the site moves on at every stoppage
    c = d["chronometre"] or {}
    t = (c.get("milisecondes_total") or 0) / 1000
    if not c.get("en_pause") and c.get("reference_debut"):
        t += (datetime.now(timezone.utc) - datetime.fromisoformat(c["reference_debut"].replace("Z", "+00:00"))).total_seconds()
    # an event can be typed in with a wrong time (59:35 while the clock stood at 44:05): only without a clock do they count
    t = int(t) if t > 0 else max([e["temps"] or 0 for e in d["evenements"]], default=0)
    over = d["est_terminee"] or d["etat"] == "T"
    score = {s["equipe_id"]: s["score"] or 0 for s in d["scores"]}
    h, a = (score.get(d[k]["id"], 0) for k in ("receveur", "visiteur"))
    if t > 3600 and h != a and not over:
        t = 3600  # left running after the third period
    return {"phase": "end" if over else "so" if d["tirs_aux_but"] else "ot" if t > 3600 else "break" if t in (1200, 2400, 3600) else "play",
            "clock": t, "h": h, "a": a}


CUP_PHASE = {"one_third": ("play", 1), "break_one": ("break", 1), "two_third": ("play", 2), "break_two": ("break", 2),
             "three_third": ("play", 3), "break_three": ("break", 3), "overtime": ("ot", 4), "penalty": ("so", 4),
             "end": ("end", 3), "end_overtime": ("end", 4), "end_penalty": ("end", 4)}


def _cup_game(raw):
    data = pullgames.cup_data(raw[0])
    for m in re.finditer(r'"game":(?=\{)', data):
        j = json.JSONDecoder().raw_decode(data, m.end())[0]
        if j.get("bundle") == "game" and "scorehome" in j:
            return {"ticker": [], **j}
    raise ValueError("no game on the page")


def _cup_sec(t):
    return int(t[:-2] or 0) * 60 + int(t[-2:])


def sp_now(raw, g):
    j = _cup_game(raw)
    if j["status"] not in CUP_PHASE:
        return None
    phase, period = CUP_PHASE[j["status"]]
    times = [_cup_sec(x["time"]) for x in j["ticker"] or []]
    return {"phase": phase, "period": period, "clock": 1200 * period if phase == "break" else None,
            "last": max(times + [1200 * (period - 1)]), "h": int(j["scorehome"] or 0), "a": int(j["scoreaway"] or 0)}


def sp_parsed(raw, g):
    """Goals and penalties in the form of pullfeeds.game(); the cup does not report goalies."""
    j = _cup_game(raw)
    side = {str((j[k] or {}).get("team_id")): s for k, s in (("teamhome", "h"), ("teamaway", "a"))}
    tick = [x for x in j["ticker"] or [] if str(x["team_id"]) in side]
    return {"goals": sorted((_cup_sec(x["time"]), side[str(x["team_id"])]) for x in tick if x["type"] == "goal"),
            "pens": [], "empty": {"h": [], "a": []}, "end": 3600}


def nh_now(raw, g):
    d = json.loads(raw[0])
    if d["gameState"] not in ("LIVE", "CRIT", "FINAL", "OFF"):
        return None
    n, kind, c = d["periodDescriptor"]["number"], d["periodDescriptor"]["periodType"], d["clock"]
    whole = 300 if kind == "OT" and d["gameType"] == 2 else 1200
    t = 1200 * (n - 1) + (whole if c["inIntermission"] else whole - c["secondsRemaining"])
    phase = ("end" if d["gameState"] in ("FINAL", "OFF") else "so" if kind == "SO" else "break" if c["inIntermission"]
             else "ot" if kind == "OT" else "play")
    return {"phase": phase, "clock": 3900 if kind == "SO" else t, "h": d["homeTeam"].get("score") or 0, "a": d["awayTeam"].get("score") or 0}


def nh_parsed(raw, g):
    """Every event says who is on the ice, so a pull shows at the next event (shot, hit, face-off), mostly within seconds."""
    d = json.loads(raw[0])
    goals, pens, marks, _ = nh_events(d)
    code = (d.get("situation") or {}).get("situationCode") or ""  # the state now, when the NHL gives it
    if len(code) == 4 and (s := nh_now(raw, g)) and s["phase"] == "play":
        for side, i in (("h", 3), ("a", 0)):
            if s["clock"] >= max((t for t, _ in marks[side]), default=0):
                marks[side].append((s["clock"], code[i] == "0"))
    return {"goals": goals, "pens": penalties(pens, goals), "empty": {s: nh_codes(marks[s], 10 ** 6) for s in "ha"}, "end": 10 ** 6}


def _ah_read(page):
    """The report during play: None before the start, else {phase, h, a, best, n}. "Game Status: 16:58 1st" counts down, but
    moves only with an event, and the goalies' minutes are often newer: best is the newest second of play in it."""
    t = text(page)
    m = re.search(r"Gamesheet: (.+?) at (.+?) - \w{3} \d{1,2}, \d{4}", t)
    score = m and re.search(rf"{re.escape(m[1])} (\d+) at {re.escape(m[2])} (\d+)", t)
    if not score:
        return None
    s = {"h": int(score[2]), "a": int(score[1])}
    what = (re.search(r"Game Status: (.*?) ?Game Length", t) or [None, ""])[1]
    if re.search(r"Game End: \d", t) or re.search("final", what, re.I):
        return {**s, "phase": "end"}
    if re.search(r"\bSO\b|shoot", what, re.I):
        return {**s, "phase": "so"}
    at = re.search(r"(\d+:\d\d) (?:(\d)(?:st|nd|rd|th)\b(?! OT)|.*OT)", what)
    best = max(ah_report(page)[4].values())
    # "Intermission", a word not met yet, or a clock far ahead of both goalies (a new period starts as "0:00 2nd" for a
    # few minutes): the goalies' minutes tell where it stands
    if not at or 1200 * int(at[2] or 0) - sec(at[1]) > best + 600:
        if not best:
            return None
        if re.search("intermission", what, re.I):
            best = 1200 * max(1, round(best / 1200))
            return {**s, "phase": "break", "best": best, "n": best // 1200}
        n = min(4, (best - 1) // 1200 + 1)
        return {**s, "phase": "ot" if n > 3 else "play", "best": best, "n": n}
    left, n = sec(at[1]), int(at[2] or 4)
    best = max([1200 * n - left if n < 4 else max(3600, 3900 - left), *(ah_report(page)[4].values())])
    if not best:
        return None
    n = max(n, min(4, (best - 1) // 1200 + 1))
    return {**s, "phase": "ot" if n > 3 else "break" if best == 1200 * n and not left else "play", "best": best, "n": n}


def ah_now(raw, g):
    """The server now and then hands out an older copy: the newest page stays, unless the older one comes four times."""
    s, was = _ah_read(raw[0]), g.get("page")
    if s and was and "best" in s and "best" in was[0] and (s["best"], s["h"] + s["a"]) < (was[0]["best"], was[0]["h"] + was[0]["a"]):
        g["older"] = g.get("older", 0) + 1
        if g["older"] < 4:
            s, raw[0] = was
    else:
        g["older"] = 0
    if not s:
        return None
    g["page"] = s, raw[0]
    out = {"phase": s["phase"], "h": s["h"], "a": s["a"], "clock": {"so": 3900}.get(s["phase"])}
    if "best" in s:
        out.update(last=s["best"], period=s["n"], clock=s["best"] if s["phase"] == "break" else None)
    return out


def ah_parsed(raw, g):
    """While one goalie's minutes grow slower than the clock, his net is empty."""
    goals, bare, own, pens, played = ah_report(raw[0])
    s = g["page"][0]
    mem = g.setdefault("nets", {"h": {}, "a": {}})
    if s["phase"] in ("play", "break") and s["best"] >= 2400 and all(played.values()):
        gone = {x: s["best"] - played[x] for x in "ha"}
        if all("clock" in mem[x] for x in "ha"):
            both = min(gone[x] - mem[x]["gone"] for x in "ha")
            if both > 0:  # both goalies at once: their minutes are late, nobody has left
                gone = {x: gone[x] - both for x in "ha"}
        for x in "ha":
            if gone[x] < 1200:
                d2_follow(mem[x], s["best"], gone[x], [] if "clock" in mem[x] else
                          ah_spells(gone[x], goals, bare[x], own[x], x, s["best"]))
    return {"goals": goals, "pens": penalties(pens, goals), "empty": {x: [list(y) for y in mem[x].get("nets", [])] for x in "ha"},
            "end": 10 ** 6}


NOW = {"nh": nh_now, "ah": ah_now, "fi": fi_now, "me": me_now, "de": de_now, "d2": d2_now, "ch": ch_now, "at": hz_now, "dk": hz_now, "se": se_now, "sa": se_now, "cz": cz_now,
       "uk": uk_now, "fr": fr_now, "sp": sp_now}


def _estimate(mem, last, period, now):
    """The clock when only events have a time: the newest event, plus RATIO of the time since we first saw it."""
    if mem.get("event") != last:
        mem.update(event=last, at=now)
    floor = max(last, 1200 * (period - 1) if period else 0)
    # never past the period that is on: the DEL once gave a goal of 58:04 as 60:00 for two minutes
    top = 1200 * (period or floor // 1200 + 1) - 1 if (period or 0) < 4 and (period or floor < 3600) else 3600 + 299
    return int(min(floor + RATIO * (now - mem["at"]), top))


def state(lg, g, raw, mem, now=None):
    """One game as the box shows it, or None before the opening face-off."""
    now = now or time.time()
    s = NOW[lg](raw, g)
    if not s:
        return None
    stub = {"id": g["id"], "league": lg, "season": g["season"], "date": g["start"][:10], "home": g["home"], "away": g["away"],
            "score": [0, 0], **g["extra"]}
    if lg in ("se", "sa") and (m := re.search(r"<title>\s*(\S+?)\s+-\s+(\S+)", raw[0])):
        stub["codes"] = [m[1], m[2]]
    own = {"nh": nh_parsed, "ah": ah_parsed, "cz": cz_parsed, "sp": sp_parsed, "d2": d2_parsed}.get(lg)
    p = own(raw, g) if own else LEAGUES[lg][3](stub, raw)
    goals = [x for x in p["goals"]]
    h, a = s.get("h"), s.get("a")
    if h is None:
        h, a = (sum(x == side for _, x in goals) for side in "ha")
    clock, approx = s["clock"], bool(s.get("approx"))
    if clock is None or lg == "ch":
        last = max([clock or 0, s.get("last", 0)] + [t for t, _ in goals] + [t for x in p["empty"].values() for t, _ in x]
                   + _events(lg, raw))
        if s["phase"] == "end":
            clock = max(3600, last)
        else:
            clock, approx = _estimate(mem, last, s.get("period"), now), True
    phase = s["phase"]
    if phase == "play" and clock >= 3600:
        phase = "ot"
    if phase == "break" and clock >= 3600 and h != a:
        phase = "end"  # nothing more can follow, the source just has not closed the game yet
    pulls, net, net_at, maybe = {"h": [], "a": []}, None, None, False
    p = {"pens": [], **p}
    for side in "ha":
        for x, y in p["empty"][side]:
            on = y >= p["end"] and phase == "play"  # nobody came back in so far; a spell up to 60:00 is over in overtime
            y = min(y, clock) if on or y >= p["end"] else y
            if not 2400 <= x < 3600 or y - x > MAX_EMPTY or _margin(goals, side, x) <= 0:
                continue  # a team that does not trail only waits for a penalty on the opponent; in overtime nobody trails
            if on:
                net, net_at = side, x
                # so may a trailing one: nobody can tell until the whistle
                maybe = (s["last"] if lg == "ah" else y) - x <= 40 and x < 3420 and _strength(p["pens"], side, x) != "pp"
            elif _delayed(p, side, x, y):
                continue
            pulls[side].append([x, max(x, y)])
    return {"league": lg, "id": g["id"], "start": g["start"], "home": g["home"], "away": g["away"], "h": h, "a": a,
            "phase": phase, "period": min(4, clock // 1200 + (phase not in ("break", "end"))) or 1, "clock": clock, "approx": approx,
            "net": net, "net_at": net_at, "maybe": maybe, "net_approx": lg == "cz", "pulls": pulls,
            "since": max((t for t, _ in goals), default=None), "goals": len(goals), "seen": int(now)}


def _events(lg, raw):
    """Seconds of everything in the play-by-play: any line tells that the game got that far."""
    if lg == "me":
        return [t for t, *_ in me_events(raw[0])]
    pat = {"de": r'alc-highlight">(?:\s|<[^>]*>)*(\d+:\d\d)\s*<', "uk": r'table__time[^>]*>\s*(\d+:\d\d)\s*<'}.get(lg)
    if lg == "ch":
        return [int(a["time"][:-2] or 0) * 60 + int(a["time"][-2:]) for t in json.loads(raw[0])["actions"] for a in t["actions"]]
    return [sec(t) for t in re.findall(pat, raw[0])] if pat else []


def hot(s):
    """Late and near three goals: worth asking often."""
    return s["phase"] in ("play", "ot") and s["clock"] >= 2700 and 2 <= abs(s["h"] - s["a"]) <= 4 or bool(s["net"])


class Live:
    def __init__(self, log=print, leagues=None):
        self.log, self.leagues = log, leagues or list(GAMES)
        self.games, self.next, self.mem, self.ended, self.now, self.failed = {}, {}, {}, {}, {}, {}
        self.index_at = {}
        self.starts = {}
        self.refused = {}  # league -> the day its site refused this machine

    def _refusal(self, lg, e):
        if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 429):
            self.refused[lg] = datetime.now(PRAGUE).date()

    def covered(self):
        """The leagues this machine can read today."""
        today = datetime.now(PRAGUE).date()
        return [lg for lg in self.leagues if self.refused.get(lg) != today and not self.failed.get(lg)]

    def _say(self, key, e):
        """One line per problem, again only when it changes."""
        msg = f"{e.__class__.__name__}: {str(e)[:120]}" if e else None
        if self.failed.get(key) != msg:
            self.failed[key] = msg
            self.log(f"live {key}: {msg or 'works again'}")

    def index(self, lg, now):
        """Today's games. Asked again while one of them has no report yet, otherwise rarely."""
        t = datetime.fromtimestamp(now, PRAGUE)
        mine = (lambda s: t - LONGEST <= s <= t + timedelta(hours=2)) if lg in NIGHT else (lambda s: s.date() == t.date())
        near = [s for s in self.starts.get(lg, []) if s - timedelta(minutes=5) <= t <= s + LONGEST]
        known = sum(g["league"] == lg for g in self.games.values())
        wait = INDEX if near and known < len(self.starts[lg]) else 3600
        if now < self.index_at.get(lg, 0) + wait:
            return
        self.index_at[lg] = now
        try:
            season = pullgames._season(t)
            day = t.date()
            coming = pullgames.READ[lg](season, [day]) if lg in NIGHT else pullgames.fixtures(lg)  # those of last evening too
            self.starts[lg] = [s for s, *_ in coming if mine(s)]
            if not self.starts[lg]:
                return
            for i, start, home, away, extra, urls in GAMES[lg](season, day):
                if mine(start):
                    self.games.setdefault((lg, str(i)), {"league": lg, "id": str(i), "season": season, "home": home, "away": away,
                                                         "start": start.isoformat(), "extra": extra, "urls": urls})
            self._say(lg, None) if self.failed.get(lg) else None
        except Exception as e:
            self.index_at[lg] = now - 3600 + INDEX  # not only in an hour
            self._refusal(lg, e)
            self._say(lg, e)

    def due(self, now):
        t = datetime.fromtimestamp(now, PRAGUE)
        for k, g in self.games.items():
            start = datetime.fromisoformat(g["start"])
            if start - timedelta(minutes=2) <= t <= start + LONGEST and k not in self.ended and now >= self.next.get(k, 0):
                yield k, g

    def read(self, k, g):
        now = time.time()
        try:
            raw = [fetch(u) for u in g["urls"]]
            s = state(g["league"], g, raw, self.mem.setdefault(k, {}), now) if raw[0] else None
            self._say("%s %s" % k, None) if self.failed.get("%s %s" % k) else None
        except Exception as e:
            self._say("%s %s" % k, e)
            self._refusal(k[0], e)
            s = self.now.get(k)
            self.next[k] = now + SLOW
            return
        self.next[k] = now + (FAST if s and hot(s) and k[0] != "sp" else SLOW)  # a page of the cup weighs 1 MB
        if s:
            was = self.now.get(k)
            if s["phase"] == "end":
                self.ended[k] = now
            if was and s["net"] and not was["net"]:
                self.log(f"live {k[0]}: {g['home']} - {g['away']} {s['h']}:{s['a']}, goalie of {g['home' if s['net'] == 'h' else 'away']} "
                         f"out at {s['net_at'] // 60}:{s['net_at'] % 60:02}, seen at {s['clock'] // 60}:{s['clock'] % 60:02}")
            self.now[k] = s

    def round(self):
        """Everything that is due, one thread per league; the games to show."""
        now = time.time()

        def one(lg):
            self.index(lg, now)
            for k, g in list(self.due(now)):
                if g["league"] == lg:
                    self.read(k, g)
        today = datetime.now(PRAGUE).date()
        mine = [lg for lg in self.leagues if self.refused.get(lg) != today]
        if mine:
            with ThreadPoolExecutor(len(mine)) as ex:
                list(ex.map(one, mine))
        t = time.time()
        for k in [k for k, g in self.games.items() if datetime.fromisoformat(g["start"]).timestamp() < t - 86400]:
            for d in (self.games, self.next, self.mem, self.ended, self.now):
                d.pop(k, None)
        # a game whose source stopped answering disappears rather than showing an old score
        return [s for k, s in sorted(self.now.items(), key=lambda x: (x[1]["start"], x[0]))
                if k[0] in mine and (t - self.ended[k] < KEEP if k in self.ended else t - s["seen"] < 300)]


SCHEMA = """
CREATE SCHEMA IF NOT EXISTS hockey;
CREATE TABLE IF NOT EXISTS hockey.pull_live ( -- one row: the games on now, see nhlmodel/pulllive.py
    id int PRIMARY KEY CHECK (id = 1), at timestamptz NOT NULL, games jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS hockey.pull_live_host ( -- what each machine reads itself: 'server' and 'laptop', see Share
    host text PRIMARY KEY, at timestamptz NOT NULL, leagues jsonb NOT NULL, games jsonb NOT NULL
);
"""
SILENT = 180  # seconds without a word from the server before the laptop reads everything again


class Table:
    """The one row on betken.cz; the connection stays open between rounds."""
    def __init__(self):
        self.conn = None

    def ask(self, sql, args=()):
        import psycopg
        try:
            if self.conn is None or self.conn.closed:
                self.conn = psycopg.connect(config.get("DATABASE_URL"), connect_timeout=20, autocommit=True)
                self.conn.execute(SCHEMA)
            c = self.conn.execute(sql, args)
            return c.fetchall() if c.description else None
        except Exception:
            conn, self.conn = self.conn, None
            if conn:
                conn.close()
            raise

    def put(self, games):
        self.ask("INSERT INTO hockey.pull_live VALUES (1, now(), %s::jsonb) ON CONFLICT (id) "
                              "DO UPDATE SET at = now(), games = EXCLUDED.games", [json.dumps(games)])

    def other(self, host):
        """(leagues, games) of the other machine while it is at work, else None."""
        r = self.ask("SELECT leagues, games FROM hockey.pull_live_host WHERE host = %s AND at > now() - %s * interval '1 second'",
                     [host, SILENT])
        return r[0] if r else None

    def tell(self, host, leagues, games):
        self.ask("INSERT INTO hockey.pull_live_host VALUES (%s, now(), %s::jsonb, %s::jsonb) ON CONFLICT (host) DO UPDATE SET "
                 "at = now(), leagues = EXCLUDED.leagues, games = EXCLUDED.games", [host, json.dumps(leagues), json.dumps(games)])


class Share:
    """Two machines, one box. The server reads what it can and writes the row the site shows. While it does, the laptop
    reads only the other leagues and hands them over; when the server is silent the laptop does it all, as before."""
    def __init__(self, table, host, live):
        self.table, self.host, self.live, self.all, self.server = table, host, live, list(live.leagues), None

    def before(self):
        if self.host == "laptop":
            try:
                self.server = self.table.other("server")
            except Exception:
                self.server = None  # no database: carry on alone
            self.live.leagues = [lg for lg in self.all if not self.server or lg not in self.server[0]]

    def put(self, games, quiet):
        """quiet: nothing on and nothing to take down; then only the server speaks up, to show it is alive."""
        if self.host == "server":
            mine = self.live.covered()
            games = [g for g in games if g["league"] in mine]
            self.table.tell("server", mine, games)
            rest = self.table.other("laptop") if len(mine) < len(self.all) else None
            games = sorted(games + [g for g in (rest[1] if rest else []) if g["league"] not in mine], key=lambda g: g["start"])
            quiet = quiet and not games
        elif self.server:
            return self.table.tell("laptop", self.live.leagues, games) if self.live.leagues else None
        if not quiet:
            self.table.put(games)
        return games


def run(publish=False, log=print, leagues=None, minutes=None, stop=None, host=None):
    """Round after round; writes live.json and, with publish, the site's table. Quiet while nobody plays.
    host: 'laptop' or 'server' when two machines share the box."""
    ROOT.mkdir(parents=True, exist_ok=True)
    live, table, until, shown = Live(log, leagues), Table(), time.time() + 60 * minutes if minutes else None, None
    share, was = Share(table, host, live) if publish and host else None, None
    while not (stop and stop.is_set()) and not (until and time.time() > until):
        t = time.time()
        if share:
            share.before()
            if host == "laptop" and bool(share.server) != was:
                was = bool(share.server)
                log("live: " + (f"the server reads the games, left for this PC: {' '.join(live.leagues) or 'none'}" if was else "read by this PC"))
        games = live.round()
        if share:
            try:
                merged = share.put(games, not (games or shown is None or shown))
                games = merged if host == "server" else games
                live._say("betken", None) if live.failed.get("betken") else None
            except Exception as e:
                live._say("betken", e)
        if games or shown is None or shown:
            OUT.write_text(json.dumps({"at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "games": games},
                                      ensure_ascii=False, indent=0), encoding="utf-8")
            if publish and not share:
                try:
                    table.put(games)
                    live._say("betken", None) if live.failed.get("betken") else None
                except Exception as e:
                    live._say("betken", e)
        shown = games
        time.sleep(max(5, FAST - (time.time() - t)))


def start(log=print):
    """In the watcher: a thread of its own."""
    import threading

    def loop():
        time.sleep(60)
        while True:
            try:
                run(publish=bool(config.get("DATABASE_URL")), host="laptop", log=lambda m: log(f"[{datetime.now():%H:%M}] {m}"))
            except Exception as e:
                log(f"live: {e!r}")
                time.sleep(300)
    threading.Thread(target=loop, daemon=True, name="pulllive").start()
