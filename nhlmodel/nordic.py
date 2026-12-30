"""Finnish Liiga ("fi") and Swedish SHL ("se") lineups and points, from the leagues' public pages.

- Liiga: liiga.fi JSON per game; every player has a `line` (1-4, empty before the lineup is out).
- SHL:   stats.swehockey.se, one LineUps page (1st-4th Line) and one Events page per game. The page does not
         exist until the league makes it, and game numbers run on through the season.
Extra players (Liiga's "7. P" / "8. P" / "13. H", SHL's "Extra Players") get line EXTRA: they dress but hardly play.
Used by nordicprobe.py (when do lineups come out, do prices move) and nordicstudy.py (do line moves matter).
"""
import json
import re
from datetime import date, datetime

from zoneinfo import ZoneInfo

from .api import DATA
from .pullfeeds import fetch, se_list, sec, text

NAMES = {"fi": "Liiga", "se": "SHL"}
SEASON = 2026  # the year the season starts in
PRAGUE = ZoneInfo("Europe/Prague")
EXTRA = 5
LIIGA = "https://liiga.fi/api/v2/games"
SWE = "https://stats.swehockey.se"
FI_POS = {"H": "F", "KH": "F", "OL": "F", "VL": "F", "13. H": "F", "P": "D", "OP": "D", "VP": "D", "7. P": "D", "8. P": "D"}


# ---- Liiga ---------------------------------------------------------------------------------------
def fi_url(gid):
    return f"{LIIGA}/{SEASON + 1}/{gid}"


def fi_schedule():
    """[(id, start in Prague time, home, away, finished)] of the regular season."""
    return [(str(g["id"]), datetime.fromisoformat(g["start"].replace("Z", "+00:00")).astimezone(PRAGUE),
             g["homeTeam"]["teamName"], g["awayTeam"]["teamName"], bool(g["ended"]))
            for g in json.loads(fetch(f"{LIIGA}?tournament=runkosarja&season={SEASON + 1}") or "[]")]


def fi_lineup(j):
    """Skaters with a line; [] before the lineup is out."""
    out = []
    for side, k in (("h", "homeTeamPlayers"), ("a", "awayTeamPlayers")):
        for p in j.get(k) or []:
            pos = FI_POS.get(p.get("roleCode"))
            if pos and p.get("line"):
                extra = p["roleCode"] in ("7. P", "8. P", "13. H")
                out.append({"side": side, "pid": p["id"], "name": f'{p["firstName"]} {p["lastName"]}', "pos": pos,
                            "line": EXTRA if extra else p["line"]})
    return out


def fi_goalies(j):
    return {(side, p["id"]) for side, k in (("h", "homeTeamPlayers"), ("a", "awayTeamPlayers"))
            for p in j.get(k) or [] if p.get("roleCode") == "MV"}


def fi_points(j):
    """{(side, player id): points}; the shoot-out winner (VL) and missed penalty shots (…0) are not goals."""
    pts = {}
    for side, k in (("h", "homeTeam"), ("a", "awayTeam")):
        for e in j["game"][k]["goalEvents"] or []:
            if "VL" in e["goalTypes"] or any(x.endswith("0") for x in e["goalTypes"]):
                continue
            for pid in [e["scorerPlayerId"], *(e["assistantPlayerIds"] or [])]:
                pts[(side, pid)] = pts.get((side, pid), 0) + 1
    return pts


# ---- SHL -----------------------------------------------------------------------------------------
def se_url(gid, page="LineUps"):
    return f"{SWE}/Game/{page}/{gid}"


def se_head(page):
    """(home, away, 'YYYY-MM-DD HH:MM', last update) from the top of a game page, None if it is not one."""
    m = re.search(r"\(document\)\); (.+?) - (.+?) (\d{4}-\d\d-\d\d \d\d:\d\d) ", text(page or ""))
    if not m:
        return None
    up = re.search(r"Last update: ([\d-]+ [\d:]+)", text(page))
    return m[1], m[2], m[3], up[1] if up else ""


def se_lineup(page):
    """Skaters with side, shirt number, position and line; [] when no lines are on the page.
    The home block runs 1st to 4th line with the defencemen on top, the away block below it 4th to 1st
    with the forwards on top, so the second '4th Line' heading starts the away team."""
    out, side, line, row, fourths = [], "h", None, 0, 0
    for r in re.split(r"<tr[^>]*>", page or ""):
        ps = [text(x) for x in re.findall(r"lineUpPlayer[^>]*>(.*?)</div>", r, re.S)]
        m = re.match(r"(\d)(?:st|nd|rd|th) Line|(Extra Players)|(Goalies)", text(r))
        if m:
            line, row = (int(m[1]) if m[1] else EXTRA if m[2] else None), 0
            fourths += m[1] == "4"
            if fourths == 2:
                side = "a"
        if not ps:
            continue
        row += 1
        for x in ps:
            n = re.match(r"(\d+)\. ([^,]+), ([^(]+)", x)
            if not n or line is None:
                continue
            if line == EXTRA:
                pos = "D" if re.search(r"\((LD|RD|D)\)", x) else "F"
            else:
                pos = "D" if (row == 1) == (side == "h") else "F"
            name = f"{n[3].strip()} {n[2].strip()}"
            out.append({"side": side, "num": int(n[1]), "pid": name, "name": name, "pos": pos, "line": line})
    return out


def se_goalies(page):
    """{(side, shirt number)}: the home goalies stand above the home lines, the away goalies below the away lines."""
    out, goalies, fourths = set(), False, 0
    for r in re.split(r"<tr[^>]*>", page or ""):
        m = re.match(r"(\d)(?:st|nd|rd|th) Line|Extra Players|(Goalies)", text(r))
        if m:
            goalies, fourths = bool(m[2]), fourths + (m[1] == "4")
        if goalies:
            for x in re.findall(r"lineUpPlayer[^>]*>(.*?)</div>", r, re.S):
                if n := re.match(r"(\d+)\. ", text(x)):
                    out.add(("a" if fourths else "h", int(n[1])))
    return out


def se_codes(page):
    """{'SKE': 'h', 'LHF': 'a'}: the team codes used on the Events page, from the page title."""
    m = re.match(r"(\S+) - (\S+) \(", text(page or ""))
    return {m[1]: "h", m[2]: "a"} if m else {}


def se_points(page, codes):
    """{(side, shirt number): points} from the Events page; the shoot-out has no goal rows with a time."""
    pts, start = {}, False
    for r in re.split(r"<tr[^>]*>", page or ""):
        cells = [text(c) for c in re.findall(r"<td[^>]*>(.*?)(?=<td|</tr>)", r + "</tr>", re.S)]
        if len(cells) < 4 or not re.fullmatch(r"\d+:\d\d", cells[0]) or not re.match(r"\d+-\d+ \(", cells[1]):
            continue
        if sec(cells[0]) > 65 * 60 or cells[2] not in codes:
            continue
        for n in re.findall(r"(\d+)\. [^\d,(]+,", cells[3]):
            k = (codes[cells[2]], int(n))
            pts[k] = pts.get(k, 0) + 1
    return pts


# ---- finished games ------------------------------------------------------------------------------
CACHE = DATA / "nordic"


def finished(lg):
    """[(id, date, home, away)] of the season's finished games, oldest first."""
    if lg == "fi":
        x = [(i, s.date(), h, a) for i, s, h, a, done in fi_schedule() if done]
    else:
        x = [(g["id"], date.fromisoformat(g["date"]), g["home"], g["away"]) for g in se_list(SEASON)]
    return sorted(x, key=lambda g: (g[1], g[0]))


def game(lg, gid, day, home, away, get=True):
    """One finished game: its skaters with line and points. Kept in data/nordic/, one small file per game."""
    p = CACHE / f"{lg}_{gid}.json"
    if p.exists():
        g = json.loads(p.read_text(encoding="utf-8"))
        if not g["lost"] or "goalies" in g or not get:
            return g  # files from before 31 Dec 2026 counted a goalie's point as lost: read those once more
    if not get:
        return None
    if lg == "fi":
        j = json.loads(fetch(fi_url(gid)))
        rows, pts, goalies = fi_lineup(j), fi_points(j), fi_goalies(j)
        key = "pid"
    else:
        page = fetch(se_url(gid))
        rows, pts, goalies = se_lineup(page), se_points(fetch(se_url(gid, "Events")), se_codes(page)), se_goalies(page)
        key = "num"
    known = {(r["side"], r[key]) for r in rows} | goalies
    for r in rows:
        r["pts"] = pts.get((r["side"], r[key]), 0)
    g = {"lg": lg, "id": gid, "date": str(day), "home": home, "away": away, "rows": rows,
         "points": sum(pts.values()), "lost": sum(v for k, v in pts.items() if k not in known),
         "goalies": sum(v for k, v in pts.items() if k in goalies)}
    CACHE.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
    return g


def last_lines(lg, games, teams):
    """{team: {player id: line}} from each team's latest finished game (extra players included)."""
    out = {}
    for t in teams:
        g = next((g for g in reversed(games) if t in g[2:4]), None)
        if g:
            side = "h" if g[2] == t else "a"
            out[t] = {r["pid"]: r["line"] for r in game(lg, *g)["rows"] if r["side"] == side}
    return out
