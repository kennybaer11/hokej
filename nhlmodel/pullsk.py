"""Slovakia: PROVEN goalie pulls only, apart from all other leagues.   py -m nhlmodel pulls --league sk [--publish]

No report we may read says when a Slovak goalie leaves (the federation's site bars AI readers, so it is not read).
hockey-live.sk gives the goals and how many each goalie is charged with: a goal nobody is charged with went into an
empty net. So a pull is seen only when it ended with a goal against, and these counts are a MINIMUM. They never go
into the rates and chances of pulls.py.

  proven    the uncharged goals can only be the ones conceded while behind after CAND, and one of those was at three down
  unclear   somebody scored into the empty net, but it may have been another goal (at two or four down)
Tried on the leagues with known times (28 Dec 2026): 153 of 153 goals called proven really went into an empty net, of
76 unclear ones only 44. baseline() counts the other leagues the same way, to show how much this misses.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from . import config, pulls
from .pullfeeds import BERLIN, ROOT, WORKERS, fetch, text

SITE = "https://hockey-live.sk"
CAND = 3180  # 53:00
SPAN = {2026: (560911, 564191)}  # the season's reports, every tenth number; later ones come from the front page
NAMES = {"Lipt. Mikuláš": "Liptovský Mikuláš", "B.Bystrica": "Banská Bystrica", "Slovan": "Slovan Bratislava"}


def head(i):
    """Teams, date and score of report i, None when it is not a Slovak league game."""
    d = json.loads(fetch(f"{SITE}/includes/report_fetch.php?id={i}") or "null")
    if not isinstance(d, dict) or not d.get("datetime"):
        return None
    return {"id": str(i), "tour": str(d["league"]), "date": d["datetime"][:10], "home": d["team1long"], "away": d["team2long"],
            "score": [int(d["goals1"] or 0), int(d["goals2"] or 0)], "over": (d["kedy"] or "").startswith("kone")}


def goals(page):
    """[(second, 'h'/'a')] from the goal table, None when the score does not go up by one each time."""
    out, was = [], (0, 0)
    for m, s, h, a in re.findall(r"(\d{1,2})\.(\d\d) [A-Z0-9]{2,4} .*?(\d+):(\d+)", text(page)):
        now = int(h), int(a)
        if now not in ((was[0] + 1, was[1]), (was[0], was[1] + 1)):
            return None
        out.append((int(m) * 60 + int(s), "h" if now[0] > was[0] else "a"))
        was = now
    return out


def charged(page, home, away):
    """{'h': goals charged to the home goalies, 'a': ...}, None when a goalie line is missing."""
    t = text(re.sub(r"(?s)<script.*?</script>", " ", page))
    m = re.search(r"Vhadzovania Divákov (.*?) Góly ", t)
    if not m or not m[1].startswith(home + " "):
        return None
    k = m[1].find(f" {away} ", len(home))
    if k < 0:
        return None
    out = {s: [int(x) for x in re.findall(r" (\d+)/\d+", p)] for s, p in (("h", m[1][:k]), ("a", m[1][k:]))}
    return {s: sum(x) for s, x in out.items()} if all(out.values()) else None


def read(season, log=print):
    """Read the new games; returns every known game of the season."""
    f = ROOT / f"sk_{season}.json"
    have = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    now = datetime.now(BERLIN)
    today, recent = f"{now:%Y-%m-%d}", f"{now - timedelta(5):%Y-%m-%d}"
    front = fetch(f"{SITE}/") or ""
    tour = re.search(r'href="/games/(\d+)-tipsport-liga"', front)
    page = fetch(f"{SITE}/games/{tour[1]}-tipsport-liga") if tour else ""
    ids = set(re.findall(r'href="/(?:report|game)/(\d+)-', page or ""))
    lo, hi = SPAN.get(season, (0, -1))
    # a finished game is read again in its first days (corrections), a postponed one from its first date on.
    # The site has no goalie lines at all for 11-22 Nov 2026 (and a few other games): left out in usable()
    todo = [i for i in sorted(ids | {str(x) for x in range(lo, hi + 1, 10)})
            if i not in have or have[i] and have[i]["date"] <= today
            and (not have[i]["over"] or have[i]["date"] >= recent)]
    bad = []

    def one(i):
        try:
            g = head(i)
            if g and g["over"]:
                gs = goals(fetch(f"{SITE}/includes/report_goals.php?id={i}") or "")
                g["goals"] = gs
                g["charged"] = charged(fetch(f"{SITE}/report/{i}") or "", g["home"], g["away"])
            return i, g
        except Exception as e:  # tried again next time
            bad.append(f"{i} {e.__class__.__name__}")
            return i, 0
    with ThreadPoolExecutor(WORKERS) as ex:
        for i, g in ex.map(one, todo):
            if g != 0:
                have[i] = g if g and (not tour or g["tour"] == tour[1]) else None
    f.write_text(json.dumps(have, ensure_ascii=False), encoding="utf-8")
    log(f"sk {season}: {sum(bool(g) and g['over'] for g in have.values())} finished games, {len(todo)} read"
        + (f", {len(bad)} failed ({bad[0]})" if bad else ""))
    return [g for g in have.values() if g]


def usable(g):
    """Do the goals add up to the score, and is every goalie's line there?"""
    gs, c = g.get("goals"), g.get("charged")
    return bool(g["over"] and gs is not None and c and [sum(s == x for _, s in gs) for x in "ha"] == g["score"]
                and all(c[s] <= sum(w != s for _, w in gs) for s in "ha"))


def bare(gs, side, miss):
    """(goals surely conceded into an empty net, goals that may have been) when `miss` were charged to nobody."""
    cand = [t for t, w in gs if w != side and CAND < t <= 3600 and pulls._margin(gs, side, t - 1) >= 1]
    return (cand, []) if len(cand) <= miss else ([], cand if miss else [])


def judge(gs, miss, info):
    """The three-down situations of a game (pulls.situations), told from the uncharged goals alone."""
    out = []
    for side in "ha":
        sure, maybe = bare(gs, side, miss[side])
        g = {**info, "goals": gs, "pens": [], "coach": {"h": None, "a": None}, "approx": True,
             "empty": {side: [(t - 1, t) for t in sure], "a" if side == "h" else "h": []}}
        mine = info["home" if side == "h" else "away"]
        for r in pulls.situations(g):
            if r["team"] == mine and not r["late"]:
                r["at"] = next((t for t in sure if pulls._margin(gs, side, t - 1) == 3), None) if r["pulled"] else None
                r["unclear"] = not r["pulled"] and any(pulls._margin(gs, side, t - 1) == 3 for t in maybe)
                out.append(r)
    return out


def baseline(games):
    """(situations, really pulled, seen by this method) in the leagues with known times, this season."""
    n = k = seen = 0
    for g in games:
        if g["season"] not in pulls.in_use():
            continue
        real = [r for r in pulls.situations(g) if not r["late"]]
        n, k = n + len(real), k + sum(r["pulled"] for r in real)
        gs = [tuple(x) for x in g["goals"]]
        miss = {s: sum(w != s and any(a < t <= b for a, b in g["empty"][s]) for t, w in gs) for s in "ha"}
        seen += sum(r["pulled"] for r in judge(gs, miss, {x: g[x] for x in ("league", "season", "date", "id", "home", "away")}))
    return n, k, seen


SCHEMA = """
CREATE SCHEMA IF NOT EXISTS hockey;
CREATE TABLE IF NOT EXISTS hockey.pull_proven (       -- Slovakia, see nhlmodel/pullsk.py; a minimum, not a rate
    key text PRIMARY KEY, season int NOT NULL, day date NOT NULL, team text NOT NULL, opp text NOT NULL,
    home boolean NOT NULL, score_for int NOT NULL, score_against int NOT NULL,
    proven boolean NOT NULL, unclear boolean NOT NULL, at int   -- at: the goal into the empty net
);
CREATE TABLE IF NOT EXISTS hockey.pull_proven_info (  -- one row: Slovak games used, and the same method elsewhere
    games int NOT NULL, skipped int NOT NULL, n int NOT NULL, pulled int NOT NULL, seen int NOT NULL,
    updated timestamptz NOT NULL DEFAULT now()
);
"""


def push(rows, info, log=print):
    url = config.get("DATABASE_URL")
    if not url:
        return log("pulls sk: DATABASE_URL not found - not published")
    import psycopg
    with psycopg.connect(url, connect_timeout=20) as conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("DELETE FROM hockey.pull_proven")
        cur.executemany("INSERT INTO hockey.pull_proven VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        [(f"{r['game']}|{r['team']}", r["season"], r["date"], r["team"], r["opp"], r["home"], *r["score"],
                          r["pulled"], r["unclear"], r["at"]) for r in rows])
        cur.execute("DELETE FROM hockey.pull_proven_info")
        cur.execute("INSERT INTO hockey.pull_proven_info (games, skipped, n, pulled, seen) VALUES (%s, %s, %s, %s, %s)", info)
    log(f"pulls sk: published {len(rows)} situations")


def run(others, fetch=True, publish=False, log=print):
    """`others`: the games of the leagues with known times, for the comparison."""
    rows, used, skipped = [], 0, 0
    for season in pulls.in_use():
        f = ROOT / f"sk_{season}.json"
        if not fetch and not f.exists():
            continue
        for g in read(season, log) if fetch else filter(None, json.loads(f.read_text(encoding="utf-8")).values()):
            if not g["over"]:
                continue
            if not usable(g):
                skipped += 1
                continue
            used += 1
            gs = [tuple(x) for x in g["goals"]]
            miss = {s: sum(w != s for _, w in gs) - g["charged"][s] for s in "ha"}
            rows += judge(gs, miss, {"league": "sk", "season": season, "date": g["date"], "id": g["id"],
                                     "home": NAMES.get(g["home"], g["home"]), "away": NAMES.get(g["away"], g["away"])})
    rows.sort(key=lambda r: (r["date"], r["team"]))
    n, k, seen = baseline(others)
    log(f"Slovakia: {used} games ({skipped} left out), {len(rows)} situations, {sum(r['pulled'] for r in rows)} proven pulls, "
        f"{sum(r['unclear'] for r in rows)} unclear. The other leagues: {k} of {n} pulled, this method sees {seen}")
    if publish and used:
        push(rows, (used, skipped, n, k, seen), log)
    return rows, (used, skipped, n, k, seen)
