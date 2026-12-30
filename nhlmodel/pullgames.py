"""Fixtures of all leagues, for the "today" list on betken.cz/hockey/pulls.

fixtures(league) -> [(start as an aware datetime, home, away)] from today to DAYS ahead, games already
played today included. Team names are spelled as in the game reports (pullfeeds.py).
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .api import WEEK
from .pullfeeds import AH, AH_NAME, DEL_MONTHS, S3, SWE, d2_rows, fetch, fr_rows, fr_team, me_rows, text, uk_rows

DAYS = 10
PRAGUE = ZoneInfo("Europe/Prague")  # Germany, Austria, Denmark, Sweden and Czechia share its time


def _season(d):
    return d.year if d.month >= 8 else d.year - 1


def _local(day, hhmm, zone=PRAGUE):
    return datetime.fromisoformat(f"{day} {hhmm}").replace(tzinfo=zone)


def _utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(PRAGUE)


def _fi(season, days):
    for t in ("runkosarja", "playoffs"):
        for g in json.loads(fetch(f"https://liiga.fi/api/v2/games?tournament={t}&season={season + 1}") or "[]"):
            yield _utc(g["start"]), g["homeTeam"]["teamName"], g["awayTeam"]["teamName"]


def _de(season, days):
    base = f"https://www.penny-del.org/statistik/saison-{season}-{(season + 1) % 100}"
    months = {(d.year, d.month) for d in days}
    pages = [f"{base}/hauptrunde/spielplan/monat/{m}" for i, m in enumerate(DEL_MONTHS)
             if ((season, 9 + i) if i < 4 else (season + 1, i - 3)) in months]
    if any(m in (3, 4, 5) for _, m in months):
        pages.append(f"{base}/playoffs/spielplan")
    for u in pages:
        for r in re.findall(r"<tr.*?</tr>", fetch(u) or "", re.S):
            d = re.search(r'schedule__date">[^<]*?(\d\d)\.(\d\d)\.(\d{4})<', r)
            t = re.search(r'schedule__time">\s*(\d\d:\d\d)', r)
            teams = [text(x) for x in re.findall(r'<h6 class="team-meta__name[^>]*>(.*?)</h6>', r, re.S)]
            if d and t and len(teams) == 2 and all(teams):
                yield _local(f"{d[3]}-{d[2]}-{d[1]}", t[1]), *teams


def _d2(season, days):
    for _, day, t, home, away, *_ in d2_rows(season):
        yield _local(day, t), home, away


def _ch(season, days):
    for g in json.loads(fetch(f"https://www.nationalleague.ch/api/games?season={season + 1}") or "[]"):
        if g["gameId"].startswith(f"{season + 1}1105") and not g["isExhibition"]:
            yield _utc(g["date"]), g["homeTeamName"], g["awayTeamName"]


def _hz(host):
    def read(season, days):
        for g in json.loads(fetch(f"{S3}{host}/league-matches/{season}/1.json") or '{"matches": []}')["matches"]:
            if not g["start_date"].startswith("0000"):
                yield _local(g["start_date"][:10], g["start_date"][11:16]), g["home"]["name"], g["guest"]["name"]
    return read


def _se(league):
    def read(season, days):
        for sid in SWE[league].get(season, []):
            day = None
            for r in re.findall(r"<tr>.*?(?=<tr>|</table>)",
                                fetch(f"https://stats.swehockey.se/ScheduleAndResults/Schedule/{sid}") or "", re.S):
                d = re.search(r">(\d{4}-\d\d-\d\d)<", r)
                day = d[1] if d else day
                t = re.search(r">\s*(\d\d:\d\d)\s*<", r)
                teams = next((x for x in map(text, re.findall(r"<td[^>]*>(.*?)</td>", r, re.S))
                              if " - " in x and not re.match(r"[\d(]", x)), None)
                if day and t and teams:
                    yield _local(day, t[1]), *(x.strip() for x in teams.split(" - ", 1))
    return read


def _cz(season, days):
    for d in days:
        m = json.loads(fetch(f"https://json.esports.cz/hokejcz/scoreboard/{d}.json") or "{}")
        for g in (m.get("101") or {}).get("matches", []) if isinstance(m, dict) else []:
            if re.fullmatch(r"\d\d?:\d\d", g.get("time") or ""):
                yield _local(d, g["time"].zfill(5)), g["home"]["short_name"], g["visitor"]["short_name"]


def _uk(season, days):
    for day, t, _, home, _, _, away, _ in uk_rows(season):  # the site gives British time
        yield _local(day, t, ZoneInfo("Europe/London")).astimezone(PRAGUE), home, away


def _fr(season, days):  # Paris shares Prague's time
    for g in fr_rows(season):
        yield (_local(g["date_rencontre"][:10], g["date_rencontre"][11:16]), fr_team(g["receveur"]), fr_team(g["visiteur"]))


NHL_NAME = {
    "ANA": "Anaheim Ducks", "BOS": "Boston Bruins", "BUF": "Buffalo Sabres", "CAR": "Carolina Hurricanes",
    "CBJ": "Columbus Blue Jackets", "CGY": "Calgary Flames", "CHI": "Chicago Blackhawks", "COL": "Colorado Avalanche",
    "DAL": "Dallas Stars", "DET": "Detroit Red Wings", "EDM": "Edmonton Oilers", "FLA": "Florida Panthers",
    "LAK": "Los Angeles Kings", "MIN": "Minnesota Wild", "MTL": "Montréal Canadiens", "NJD": "New Jersey Devils",
    "NSH": "Nashville Predators", "NYI": "New York Islanders", "NYR": "New York Rangers", "OTT": "Ottawa Senators",
    "PHI": "Philadelphia Flyers", "PIT": "Pittsburgh Penguins", "SEA": "Seattle Kraken", "SJS": "San Jose Sharks",
    "STL": "St. Louis Blues", "TBL": "Tampa Bay Lightning", "TOR": "Toronto Maple Leafs", "UTA": "Utah Mammoth",
    "VAN": "Vancouver Canucks", "VGK": "Vegas Golden Knights", "WPG": "Winnipeg Jets", "WSH": "Washington Capitals"}


def _nh(season, days):
    """The week the watcher last asked the NHL for anyway (api.schedule): no request of its own."""
    for wk in json.loads(WEEK.read_text(encoding="utf-8"))["gameWeek"]:
        for g in wk["games"]:
            if g["gameType"] in (2, 3) and g.get("gameScheduleState", "OK") == "OK":
                yield _utc(g["startTimeUTC"]), NHL_NAME[g["homeTeam"]["abbrev"]], NHL_NAME[g["awayTeam"]["abbrev"]]


# hours from UTC as the report names them: Alberta (ABT), Manitoba (CDT) and British Columbia (PCT) no longer turn the clock back
AH_ZONE = {"EST": -5, "EDT": -4, "CST": -6, "CDT": -5, "MST": -7, "MDT": -6, "ABT": -6, "PST": -8, "PDT": -7, "PCT": -7}


def _ah(season, days):
    """The coming week in the league's daily report: "Charlotte at Cleveland - 6:30 PM EST", the home team's time."""
    page, day = fetch(f"{AH}daily-report/ahl/daily-report.html") or "", None
    for a, b in re.findall(r"<td colspan='2'>(\w{3}, \w+ \d+)</td>|((?<=>)[^<>]+ at [^<>]+ - \d+:\d\d [AP]M \w+)", page):
        if a:
            month, n = a.split(", ")[1].title().split()
            m = datetime.strptime(month, "%B").month
            day = f"{season + (m < 8)}-{m:02d}-{int(n):02d}"
        elif day:
            away, home, t, zone = re.fullmatch(r"(.+?) at (.+) - (\d+:\d\d [AP]M) (\w+)", text(b)).groups()
            where = timezone(timedelta(hours=AH_ZONE[zone]))
            yield (_local(day, f"{datetime.strptime(t, '%I:%M %p'):%H:%M}", where).astimezone(PRAGUE),
                   AH_NAME.get(home, home), AH_NAME.get(away, away))


def _me(season, days):
    for _, _, day, t, home, away, _, _ in me_rows(season):
        yield _local(day, t, ZoneInfo("Europe/Helsinki")).astimezone(PRAGUE), home, away


# ---- the Spengler Cup (26-31 December in Davos): goals and penalties, but no word on goalies, so no pull statistics
CUP = "https://www.spenglercup.ch/de"
CUP_TEAMS = {"Ilves Tampere": "Ilves"}  # the others are spelled as in their league


def cup_data(page):
    """The text of the data inside a page of spenglercup.ch."""
    return "".join(json.loads(f'"{x}"') for x in re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', page or ""))


def cup_games():
    """[(id, start, home, away, address)]; the finals once their teams are known."""
    out, data = {}, cup_data(fetch(f"{CUP}/das-turnier/spiele-tabellen"))
    for m in re.finditer(r'\{"bundle":"game"', data):
        g = json.JSONDecoder().raw_decode(data, m.start())[0]
        teams = [(g[k] or {}).get("name") or "" for k in ("teamhome", "teamaway")]
        if all(teams) and not any(re.search(r"\bGroup\b|\b(Winner|Loser) Game\b", t) for t in teams):
            start = datetime.fromisoformat(g["time"] + "+00:00").astimezone(PRAGUE)
            out[g["game_id"]] = (g["game_id"], start, *(CUP_TEAMS.get(t, t) for t in teams), CUP + g["path"])
    return list(out.values())


def _sp(season, days):
    if any(d.month == 12 and d.day >= 26 for d in days):
        for _, start, home, away, _ in cup_games():
            yield start, home, away


READ = {"fi": _fi, "me": _me, "de": _de, "d2": _d2, "ch": _ch, "at": _hz("icehl.hokejovyzapis.cz"), "se": _se("se"), "sa": _se("sa"),
        "dk": _hz("den.hokejovyzapis.cz"), "cz": _cz, "uk": _uk, "fr": _fr, "nh": _nh, "ah": _ah, "sp": _sp}


def fixtures(league):
    today = datetime.now(PRAGUE).date()
    days = [today + timedelta(i) for i in range(DAYS + 1)]
    return sorted({g for g in READ[league](_season(today), days) if today <= g[0].date() <= days[-1]})


def read_all(log=print, leagues=None, failed=None):
    """league -> fixtures; a league whose site fails is left out, so its saved fixtures stay."""
    def one(lg):
        try:
            return lg, fixtures(lg)
        except Exception as e:
            log(f"fixtures {lg}: {e.__class__.__name__}: {str(e)[:120]}")
            if failed is not None:
                failed.setdefault(lg, e)
            return lg, None
    from .pullserver import refused  # a site that has just refused is not asked a second time
    no = {lg for lg, e in (failed or {}).items() if refused(e)}
    with ThreadPoolExecutor(len(READ)) as ex:
        return {lg: g for lg, g in ex.map(one, [lg for lg in READ if lg not in no and (not leagues or lg in leagues)]) if g is not None}
