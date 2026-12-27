"""Fixtures of the European leagues, for the "today" list on betken.cz/hockey/pulls.

fixtures(league) -> [(start as an aware datetime, home, away)] from today to DAYS ahead, games already
played today included. Team names are spelled as in the game reports (pullfeeds.py).
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .pullfeeds import DEL_MONTHS, LEAGUES, S3, SWE, fetch, me_rows, text, uk_rows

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


def _me(season, days):
    for _, _, day, t, home, away, _, _ in me_rows(season):
        yield _local(day, t, ZoneInfo("Europe/Helsinki")).astimezone(PRAGUE), home, away


READ = {"fi": _fi, "me": _me, "de": _de, "ch": _ch, "at": _hz("icehl.hokejovyzapis.cz"), "se": _se("se"), "sa": _se("sa"),
        "dk": _hz("den.hokejovyzapis.cz"), "cz": _cz, "uk": _uk}


def fixtures(league):
    today = datetime.now(PRAGUE).date()
    days = [today + timedelta(i) for i in range(DAYS + 1)]
    return sorted({g for g in READ[league](_season(today), days) if today <= g[0].date() <= days[-1]})


def read_all(log=print):
    """league -> fixtures; a league whose site fails is left out, so its saved fixtures stay."""
    def one(lg):
        try:
            return lg, fixtures(lg)
        except Exception as e:
            log(f"fixtures {lg}: {e.__class__.__name__}: {str(e)[:120]}")
            return lg, None
    with ThreadPoolExecutor(len(LEAGUES)) as ex:
        return {lg: g for lg, g in ex.map(one, LEAGUES) if g is not None}
