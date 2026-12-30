"""Do teams pull the goalie when they trail by three?   py -m nhlmodel pulls [--no-fetch] [--league se]

European leagues, the NHL and the AHL, last season and this one (pullfeeds.py reads the reports, pullcoach.py the coaches).

A SITUATION is a team trailing by exactly three in the last ten minutes (from 50:00) for at least MIN_DOWN
seconds, or pulling its goalie at three down at any time in the third period. One per team and game.
When nobody was pulled, the deficit must have been there by 57:00 (LATEST): with less than three minutes left the
coach hardly had the chance. A pull always counts.
Only this season counts; until the end of October last season is added, because there is too little yet (in_use).
  pulled    the net was emptied while three down. Not counted: a delayed penalty (the goalie leaves for an extra
            skater until the whistle: a short spell that ends with a penalty on the opponent, or with a goal within
            seconds, unless a power play was on already or he left again soon after that goal).
  how       pp   the opponent had more men in the box when the goalie left
            ev   even strength, sh  shorthanded
  after     every goal from the first pull to the final whistle, with the net empty or not; `first` says who
            scored first after the pull, `en_for` / `en_against` count only while the net was empty
  late      the deficit became three only by a goal into the empty net. The game is then usually given up, so
            these are kept apart and not counted in the rates.
The chance for the next game is the team's record under its CURRENT coach, pulled towards the league's average
(PRIOR situations' worth of it), because a coach has only a handful of such games. His record is of both seasons and all
his clubs, although everything else counts this season only: predicting each situation from the games before it, that
beat this season alone, for this chance and for clock().
clock() answers a second question: three down with 5, 4 or 3 minutes left, will they pull, and does somebody score after?
"""
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone

from . import config, pullcoach, pullfeeds, pullgames

FROM, LATEST, MIN_DOWN, PRIOR, MAX_EMPTY = 3000, 3420, 60, 8, 480


def seasons(day=None):
    """The last season and this one, by the year they start in; a new one starts in August."""
    d = day or datetime.now()
    y = d.year if d.month >= 8 else d.year - 1
    return y - 1, y


def in_use(day=None):
    """The seasons that count: this one, from August to October the last one too."""
    d = day or datetime.now()
    return seasons(d) if 8 <= d.month <= 10 else seasons(d)[1:]


OUT = pullfeeds.ROOT / "situations.json"


def _margin(goals, side, t):
    """Goals the side trails by after everything up to second t."""
    own = sum(1 for x, s in goals if x <= t and s == side)
    return sum(1 for x, s in goals if x <= t) - 2 * own


def _strength(pens, side, t):
    opp = sum(1 for s, a, b in pens if s != side and a <= t < b)
    own = sum(1 for s, a, b in pens if s == side and a <= t < b)
    return "pp" if opp > own else "sh" if own > opp else "ev"


def _delayed(g, side, a, b):
    """Did the goalie leave only for an extra skater while a penalty on the opponent was coming? That is no comeback."""
    if _strength(g["pens"], side, a) == "pp":
        return False  # a power play was on already: he left for six against four
    again = any(b < x <= b + 180 and y - x > 12 and _margin(g["goals"], side, x) > 0 for x, y in g["empty"][side])
    if again and any(s == side and abs(t - b) <= 1 for t, s in g["goals"]):
        return False  # they scored and he left again soon after: they were chasing the game
    if b - a <= 12 and any(s == side and abs(t - b) <= 1 for t, s in g["goals"]):
        return True  # they scored within seconds: the coming penalty was wiped out and is not in the report
    # before 48:20 nobody chases a game for a minute: a longer wait for the whistle
    return b - a <= (40 if a >= 2900 else 90) and any(s != side and abs(x - b) <= 2 for s, x, _ in g["pens"])


def situations(g):
    """The three-down situations of one game (at most one per team)."""
    out = []
    goals = [tuple(x) for x in g["goals"] if x[0] <= 3600]
    for side in "ha":
        other = "a" if side == "h" else "h"
        nets = [(a, min(b, 3600)) for a, b in g["empty"][side] if a < 3600 and b > 2400]
        # longer than MAX_EMPTY is a change of goalies with the new one's "in" missing (DEL, at an intermission)
        nets = [n for n in nets if not _delayed(g, side, *n) and n[1] - n[0] <= MAX_EMPTY]
        # when was it exactly three?
        marks = [2400] + [t for t, _ in goals if 2400 < t < 3600] + [3600]
        spans = [(a, b) for a, b in zip(marks, marks[1:]) if b > a and _margin(goals, side, a) == 3]
        down = sum(max(0, b - max(a, FROM)) for a, b in spans if a <= LATEST)
        pulls = []
        for a, b in nets:
            if _margin(goals, side, a) == 3:
                pulls.append((a, b))
                continue
            # already out, a goal made it three, and he stayed out
            for x, y in spans:
                if a < x < b and min(b, y) - x >= 10:
                    pulls.append((x, b))
        if not pulls and down < MIN_DOWN:
            continue
        start = spans[0][0] if spans else None
        by_net = lambda t: any(a < t <= b for a, b in nets)
        # three down only through a goal into the empty net
        late = all(any(t == a and s == other for t, s in goals) and by_net(a) for a, _ in spans)
        r = {"league": g["league"], "season": g["season"], "date": g["date"], "game": g["id"],
             "team": g["home" if side == "h" else "away"], "opp": g["away" if side == "h" else "home"],
             "home": side == "h", "coach": g["coach"][side], "down_from": start, "down": down, "late": late,
             "pulled": bool(pulls), "approx": g["approx"] and bool(pulls),
             "score": [sum(s == side for _, s in goals), sum(s == other for _, s in goals)]}
        if pulls:
            a0 = pulls[0][0]
            after = [(t, s) for t, s in goals if t > a0]
            r.update(at=a0, how=_strength(g["pens"], side, a0), times=len(pulls),
                     all_how=[_strength(g["pens"], side, a) for a, _ in pulls],
                     empty=sum(b - a for a, b in nets if b > a0) - sum(max(0, a0 - a) for a, b in nets if a < a0 < b),
                     first=(("for" if after[0][1] == side else "against") if after else None),
                     first_at=after[0][0] if after else None,
                     en_for=sum(s == side and by_net(t) for t, s in after),
                     en_against=sum(s == other and by_net(t) for t, s in after),
                     gf=sum(s == side for _, s in after), ga=sum(s == other for _, s in after))
        out.append(r)
    return out


CLOCK = (5, 4, 3)  # minutes left
CLOCK_PRIOR = 8  # situations' worth of the league's rate; best of 2-16 when each game was predicted from the others


def clock(g, side, left):
    """The side at exactly three down with `left` minutes to play: did it pull from then on (or was the net already
    empty), and did anybody score after that? None when it was not three down, or only through an empty-net goal."""
    now = 3600 - 60 * left
    goals = [tuple(x) for x in g["goals"] if x[0] <= 3600]
    if _margin(goals, side, now) != 3:
        return None
    nets = [(a, min(b, 3600)) for a, b in g["empty"][side] if a < 3600 and b > 2400]
    nets = [n for n in nets if not _delayed(g, side, *n) and n[1] - n[0] <= MAX_EMPTY]
    last = max((x for x in goals if x[0] <= now), default=None)
    if last and last[1] != side and any(a < last[0] <= b for a, b in nets):
        return None
    out = [max(a, now) for a, b in nets if b > now and _margin(goals, side, max(a, now)) == 3]
    after = [s for t, s in goals if out and t > min(out)]
    return {"pulled": bool(out), "goal": bool(after), "own": side in after, "opp": any(s != side for s in after),
            "any": any(t > now for t, _ in goals)}


def clocks(games):
    """({league or 'all': {left: counts}}, chance(league, coach, left) of a pull from then on)."""
    seen = [(g["season"] in in_use(), g["league"], g["coach"][s], left, r) for g in games for s in "ha"
            for left in CLOCK if (r := clock(g, s, left))]
    table = defaultdict(lambda: {left: Counter() for left in CLOCK})
    coach = defaultdict(Counter)
    for counts, lg, c, left, r in seen:  # the coach's own record is of all seasons loaded
        for t in (table["all"][left], table[lg][left], coach[c, left]) if counts else (coach[c, left],):
            t["n"] += 1
            t["pulled"] += r["pulled"]
            t["any"] += r["any"]
            for k in ("goal", "own", "opp"):
                t[k] += r[k]

    def chance(lg, c, left):
        a, b, his = table["all"][left], table[lg][left], coach[c, left] if c else Counter()
        if not a["n"]:
            return None
        league = (b["pulled"] + 3 * a["pulled"] / a["n"]) / (b["n"] + 3)
        return (his["pulled"] + CLOCK_PRIOR * league) / (his["n"] + CLOCK_PRIOR)
    return dict(table), chance


def load(leagues, fetch=True, log=print, reparse=False, failed=None):
    """`fetch` may name the leagues to read; `failed` (a dict) gets the errors."""
    games = []
    for lg in leagues:
        for season in seasons():
            f = pullfeeds.ROOT / f"{lg}_{season}.json"
            try:
                # a finished season is read once
                if (fetch is True or fetch and lg in fetch) and (season == seasons()[-1] or not f.exists()) or reparse:
                    pullfeeds.collect(lg, season, log, reparse and not fetch)
            except Exception as e:  # one league's site being down must not stop the others
                log(f"{lg} {season}: {e.__class__.__name__}: {str(e)[:150]}")
                if failed is not None:
                    failed[lg] = e
            if f.exists():
                games += json.loads(f.read_text(encoding="utf-8")).values()
    return games


def rate(rows):
    n = len(rows)
    k = sum(r["pulled"] for r in rows)
    return n, k


def teams(games, rows):
    """One row per team of this season: current coach, his record and the one before him, next-time chance."""
    latest, since, prev = {}, {}, {}
    newest = {}  # per league: before its first game of a new season the teams of the last one are shown
    for g in games:
        newest[g["league"]] = max(newest.get(g["league"], 0), g["season"])
    stood = Counter(((g["league"], g[t]), g["coach"][s]) for g in games for s, t in (("h", "home"), ("a", "away")))
    for g in sorted(games, key=lambda g: (g["date"], g["id"])):
        if g["season"] != newest[g["league"]]:
            continue
        for s, t in (("h", g["home"]), ("a", g["away"])):
            k, c = (g["league"], t), g["coach"][s]
            if c and c != latest.get(k):
                latest[k], since[k] = c, g["date"]
    # when he took over, last season included: back to the last game of a real predecessor, so that neither a night he
    # stood in earlier counts, nor one when somebody stood in for him ends it
    closed = set()
    for g in sorted(games, key=lambda g: g["date"], reverse=True):
        for s, t in (("h", g["home"]), ("a", g["away"])):
            k, c = (g["league"], t), g["coach"][s]
            if k not in latest or k in closed or not c:
                continue
            if c == latest[k]:
                since[k] = min(since[k], g["date"])
            elif stood[k, c] >= 4:
                closed.add(k)
    for g in sorted(games, key=lambda g: g["date"]):  # who was there before him (maybe last season)
        for s, t in (("h", g["home"]), ("a", g["away"])):
            k = (g["league"], t)
            c = g["coach"][s]
            if k in latest and g["date"] < since[k] and c and c != latest[k] and (stood[k, c] >= 4 or k not in prev):
                prev[k] = c  # not somebody who stood in for a night or two
    # the coach may have changed since the last game
    for lg in pullcoach.SEED:
        for t, h in pullcoach.history(lg).items():
            k = (lg, t)
            c = pullcoach.on_day(h, f"{datetime.now():%Y-%m-%d}")
            if k in latest and c and c != latest[k]:
                prev[k], latest[k] = latest[k], c
                since[k] = next(d for d, x in reversed(h) if x == c)
    clean = [r for r in rows if not r["late"]]
    lg_rate = {}
    for lg in {r["league"] for r in clean}:
        n, k = rate([r for r in clean if r["league"] == lg])
        lg_rate[lg] = k / n
    out, chance = [], clocks(games)[1]
    career = defaultdict(Counter)
    for r in coaches(games):
        career[r["coach"]].update(n=r["n"], k=r["k"])
    for (lg, t), c in latest.items():
        mine = [r for r in clean if r["league"] == lg and r["team"] == t]
        his = [r for r in clean if r["coach"] == c]  # with other clubs too
        here = [r for r in mine if r["coach"] == c]
        n, k = rate(his)
        base = lg_rate.get(lg, 0)
        ats = sorted(r["at"] for r in his if r["pulled"])
        out.append({"league": lg, "team": t, "coach": c, "since": since[lg, t], "prev": prev.get((lg, t)),
                    "n": n, "k": k, "n_here": len(here), "k_here": rate(here)[1],
                    "n_team": len(mine), "k_team": rate(mine)[1],
                    "pp": sum(r["pulled"] and r["how"] == "pp" for r in his),
                    "median_at": ats[len(ats) // 2] if ats else None,
                    "gf": sum(r["en_for"] for r in his if r["pulled"]),
                    "ga": sum(r["en_against"] for r in his if r["pulled"]),
                    "chance": (career[c]["k"] + PRIOR * base) / (career[c]["n"] + PRIOR),
                    **{f"pull{left}": chance(lg, c, left) for left in CLOCK}})
    return sorted(out, key=lambda r: (r["league"], -r["chance"], r["team"]))


def coaches(games):
    """The pull record of every coach, one row per season and club, in all seasons loaded: what to expect of him when
    he turns up somewhere else. Same counting as everywhere."""
    out = {}
    for g in games:
        for s, t in (("h", "home"), ("a", "away")):
            if c := g["coach"][s]:
                r = out.setdefault((c, g["season"], g["league"], g[t]), {
                    "coach": c, "season": g["season"], "league": g["league"], "team": g[t], "games": 0, "n": 0, "k": 0,
                    "pp": 0, "ats": [], "scored": 0, "conceded": 0, "first_day": g["date"], "last_day": g["date"]})
                r["games"] += 1
                r["first_day"], r["last_day"] = min(r["first_day"], g["date"]), max(r["last_day"], g["date"])
        for x in situations(g):
            if x["coach"] and not x["late"]:
                r = out[x["coach"], g["season"], g["league"], x["team"]]
                r["n"] += 1
                if x["pulled"]:
                    r["k"] += 1
                    r["pp"] += x["how"] == "pp"
                    r["ats"].append(x["at"])
                    r["scored"] += x["first"] == "for"
                    r["conceded"] += x["first"] == "against"
    return [{**r, "ats": sorted(r["ats"])} for _, r in sorted(out.items())]


mmss = lambda t: "-" if t is None else "%d:%02d" % divmod(int(t), 60)


def report(games, rows, log=print):
    clean = [r for r in rows if not r["late"]]
    n = sum(g["season"] in in_use() for g in games)
    log(f"\n{n} games in {' and '.join(f'{y}/{y % 100 + 1}' for y in in_use())}; {len(clean)} times a team trailed by three late on"
        f" (+ {len(rows) - len(clean)} only after an empty-net goal, not counted)\n")
    log(f"{'league':16} {'trailed':>7} {'pulled':>7} {'rate':>5} {'on PP':>6} {'even':>5} {'median':>7} "
        f"{'earliest':>8} {'scored 1st':>10} {'conceded 1st':>12} {'neither':>8}")
    for lg in list(pullfeeds.LEAGUES) + [None]:
        x = [r for r in clean if lg in (None, r["league"])]
        p = [r for r in x if r["pulled"]]
        if not x:
            continue
        ats = sorted(r["at"] for r in p)
        log(f"{pullfeeds.LEAGUES[lg][0] if lg else 'all':16} {len(x):7} {len(p):7} {len(p) / len(x):5.0%} "
            f"{sum(r['how'] == 'pp' for r in p):6} {sum(r['how'] == 'ev' for r in p):5} "
            f"{mmss(ats[len(ats) // 2] if ats else None):>7} {mmss(ats[0] if ats else None):>8} "
            f"{sum(r['first'] == 'for' for r in p):10} {sum(r['first'] == 'against' for r in p):12} "
            f"{sum(r['first'] is None for r in p):8}")


SCHEMA = """
CREATE SCHEMA IF NOT EXISTS hockey;
CREATE TABLE IF NOT EXISTS hockey.pull (      -- a team trailing by three late in a game, see nhlmodel/pulls.py
    key text PRIMARY KEY, league text NOT NULL, season int NOT NULL, day date NOT NULL,
    team text NOT NULL, opp text NOT NULL, home boolean NOT NULL, coach text,
    late boolean NOT NULL, pulled boolean NOT NULL, approx boolean NOT NULL,
    at int, how text, times int, empty int, first text, first_at int, en_for int, en_against int,
    gf int, ga int, score_for int NOT NULL, score_against int NOT NULL, down int NOT NULL
);
CREATE TABLE IF NOT EXISTS hockey.pull_team ( -- one row per team: its coach now and the chance next time
    league text NOT NULL, team text NOT NULL, coach text, since date, prev text,
    n int, k int, n_here int, k_here int, n_team int, k_team int, pp int, median_at int, gf int, ga int,
    chance numeric, games int, updated timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (league, team)
);
-- a team three down with 5, 4, 3 minutes left: chance that it pulls from then on
ALTER TABLE hockey.pull_team ADD COLUMN IF NOT EXISTS pull5 numeric, ADD COLUMN IF NOT EXISTS pull4 numeric,
    ADD COLUMN IF NOT EXISTS pull3 numeric;
CREATE TABLE IF NOT EXISTS hockey.pull_clock ( -- the counts behind it, league 'all' = together
    league text NOT NULL, minutes int NOT NULL, n int NOT NULL, pulled int NOT NULL, goal int NOT NULL,
    own int NOT NULL, opp int NOT NULL, any_goal int NOT NULL, PRIMARY KEY (league, minutes)
);
CREATE TABLE IF NOT EXISTS hockey.pull_coach ( -- every coach's record per season and club; older seasons are kept
    coach text NOT NULL, season int NOT NULL, league text NOT NULL, team text NOT NULL, games int NOT NULL,
    n int NOT NULL, k int NOT NULL, pp int NOT NULL, ats int[] NOT NULL, scored int NOT NULL, conceded int NOT NULL,
    first_day date NOT NULL, last_day date NOT NULL, PRIMARY KEY (coach, season, league, team)
);
CREATE TABLE IF NOT EXISTS hockey.pull_game ( -- fixtures for the "today" list, see nhlmodel/pullgames.py
    league text NOT NULL, start timestamptz NOT NULL, home text NOT NULL, away text NOT NULL,
    PRIMARY KEY (league, start, home)
);
"""
COLS = ("key league season day team opp home coach late pulled approx at how times empty first first_at en_for "
        "en_against gf ga score_for score_against down").split()
TCOLS = "league team coach since prev n k n_here k_here n_team k_team pp median_at gf ga chance games pull5 pull4 pull3".split()


CCOLS = "coach season league team games n k pp ats scored conceded first_day last_day".split()


def push(games, rows, log=print, fixtures=None):
    """Replace both tables in betken.cz's database in one transaction."""
    url = config.get("DATABASE_URL")
    if not url:
        return log("pulls: DATABASE_URL not found - not published")
    import psycopg
    n = defaultdict(int)
    for g in games:
        n[g["league"]] += g["season"] in in_use()
    a = [[{**r, "key": f"{r['league']}|{r['game']}|{r['team']}", "day": r["date"], "score_for": r["score"][0],
           "score_against": r["score"][1]}.get(c) for c in COLS] for r in rows]
    b = [[{**t, "games": n[t["league"]]}.get(c) for c in TCOLS] for t in teams(games, rows)]
    with psycopg.connect(url, connect_timeout=20) as conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        cur.execute("DELETE FROM hockey.pull")
        cur.execute("DELETE FROM hockey.pull_team")
        cur.executemany(f"INSERT INTO hockey.pull ({', '.join(COLS)}) VALUES ({', '.join(['%s'] * len(COLS))})", a)
        cur.executemany(f"INSERT INTO hockey.pull_team ({', '.join(TCOLS)}) VALUES ({', '.join(['%s'] * len(TCOLS))})", b)
        cur.execute("DELETE FROM hockey.pull_clock")
        cur.executemany("INSERT INTO hockey.pull_clock VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        [(lg, left, *(c[k] for k in ("n", "pulled", "goal", "own", "opp", "any")))
                         for lg, x in clocks(games)[0].items() for left, c in x.items()])
        cur.execute("DELETE FROM hockey.pull_coach WHERE season = ANY(%s)", [sorted({g["season"] for g in games})])
        cur.executemany(f"INSERT INTO hockey.pull_coach ({', '.join(CCOLS)}) VALUES ({', '.join(['%s'] * len(CCOLS))})",
                        [[r[c] for c in CCOLS] for r in coaches(games)])
        for lg, fx in (fixtures or {}).items():  # a league that could not be read keeps its old ones
            cur.execute("DELETE FROM hockey.pull_game WHERE league = %s", [lg])
            cur.executemany("INSERT INTO hockey.pull_game (league, start, home, away) VALUES (%s, %s, %s, %s)",
                            [(lg, *g) for g in fx])
    log(f"pulls: published {len(a)} situations, {len(b)} teams"
        + (f", {sum(map(len, fixtures.values()))} coming games" if fixtures else ""))


def start_daily(log=print, every_h=20, again_h=6):
    """In the watcher: the stand-in for the server's daily update (pullserver.py), in a thread of its own, never disturbing
    the watch. When the database can't say who read what, once every `every_h` hours."""
    import threading
    import time

    def loop():
        time.sleep(300)  # the watch gets going first
        while True:
            try:
                from . import pullserver
                age = (time.time() - OUT.stat().st_mtime) / 3600 if OUT.exists() else 1e9
                try:
                    turn = age > again_h and pullserver.laptop_due()  # a league that fails here too: again in some hours
                except Exception:
                    turn = age > every_h
                if turn:
                    lines, failed = [], {}
                    run(publish=True, log=lines.append, failed=failed)
                    pullserver.left_alone(datetime.now(pullgames.PRAGUE), failed)  # not asked again today
                    log(f"[{datetime.now():%H:%M}] goalie pulls: " + "; ".join(x for x in lines if x.startswith(("coach", "pulls:")))
                        + (" - " + "; ".join(x for x in lines if "Error" in x) if any("Error" in x for x in lines) else ""))
            except Exception as e:
                log(f"goalie pulls: {e!r}")
            time.sleep(3600)

    threading.Thread(target=loop, daemon=True, name="pulls").start()


def run(leagues=None, fetch=True, publish=False, log=print, reparse=False, failed=None):
    from . import pullsk  # Slovakia: proven pulls only, kept apart from everything below
    if leagues == ["sk"]:
        return pullsk.run([g for g in load(pullfeeds.LEAGUES, False, log) if g["ok"]], fetch, publish, log)
    from . import pullserver
    failed = {} if failed is None else failed
    whole, leagues = not leagues, leagues or list(pullfeeds.LEAGUES)
    pullfeeds.ROOT.mkdir(parents=True, exist_ok=True)
    share = whole and publish and bool(config.get("DATABASE_URL"))
    if share and pullserver.HOST == "laptop":  # the server has done this already
        try:
            pullserver.adopt(log)
        except Exception as e:
            log(f"share: {e.__class__.__name__}: {str(e)[:150]}")
    if fetch:
        pullcoach.refresh(seasons()[-1], log)
    games = [g for g in load(leagues, fetch, log, reparse, failed) if g["ok"]]
    pullcoach.assign(games)
    rows = sorted((r for g in games if g["season"] in in_use() for r in situations(g)), key=lambda r: (r["date"], r["league"], r["team"]))
    OUT.write_text(json.dumps({"updated": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ}", "rows": rows,
                               "teams": teams(games, rows), "clock": clocks(games)[0],
                               "coaches": coaches(games)}, ensure_ascii=False, indent=0), encoding="utf-8")
    report(games, rows, log)
    if publish:
        gone = [lg for lg in pullfeeds.LEAGUES if not any(g["league"] == lg for g in games)]
        if gone:  # both tables are replaced whole
            log(f"pulls: not published, no games of {', '.join(gone)}")
        else:
            push(games, rows, log, pullgames.read_all(log, None if fetch is True else [*fetch, "sp"], failed) if fetch else None)
    if whole:
        try:
            pullsk.run(games, fetch is True or bool(fetch) and "sk" in fetch, publish, log)
        except Exception as e:  # must not stop the others
            log(f"sk: {e.__class__.__name__}: {str(e)[:150]}")
            failed["sk"] = e
    if share:
        try:
            pullserver.store([lg for lg in pullserver.KEYS if lg not in failed and (fetch is True or fetch and lg in fetch)], log)
        except Exception as e:
            log(f"share: {e.__class__.__name__}: {str(e)[:150]}")
    return games, rows
