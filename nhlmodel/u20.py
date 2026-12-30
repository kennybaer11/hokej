"""World Juniors (U20) paper picks - log only:  py -m nhlmodel.u20 [--once | --report]

Idea: the books price player points mostly by name, while the projected lines are public hours before
faceoff. A player whose line does not fit his price (or who changed line) may be mispriced.

- Prices: Betano's U20 player points (1+ / no point), every 15 min in the last 3 h before a game,
  otherwise hourly. Fortuna's 1+ point prices (it has no 'no point' side) once an hour; they also stand in
  for the market when no book has both sides, less its usual margin (1.08, measured 26 Dec on 122 players).
  If Betano is off, the games come from the hockey.com schedule. Prices read by hand at Chance / SazkaBet (data/u20/<day>/prices_HHMM.json) are used
  too while they are less than 3 h old.
- Lines: four sources, see nhlmodel/u20lines.py. Every pick says how sure they are (official / agreed /
  single); where two projections disagree about a player there is no pick on him.
- Power play: units reported in the press, typed by hand into data/u20/pp_units.json
  ({"USA": {"PP1": [...], "PP2": [...]}}), otherwise players with a power-play point here (2+ = like the
  first unit, 1 = like the second). About a quarter of all points are scored on the power play.
- Flags (flags.csv): a forward of the two top lines or the first power play priced far below his mates
  (his market mu under 70% of theirs, 50% for first-unit players from lower lines). Not picks; settled
  the same way at '1+ point', to see whether the bookmakers miss such roles.
- Rule since 27 Dec 2026: only official line-up news. A pick needs the official line-up of his team to give the
  player a clearly different role than the projections did (share of his line at least 1.4x or at most 0.7x, or not
  projected at all), a bet in that direction, and a price that has not moved: at least 97% of what the same book
  offered in the 90 minutes before the line-up was seen. Prices read before the line-up do not count. Official
  line-ups are found only for Czechia's (hokej.cz) and Sweden's games (vmhockey.se), so other games give no picks.
  Every such role change is logged as LINEUP NEWS, pick or not. In picks.csv lines = official, prev_slot = projected.
  (The first 14 picks, 26 Dec, came from projections alone: 1 or 2 won, about -6 to -10 units.)
- Price estimate (fixed before the first result, 26 Dec 2026):
    market mu = -ln(1 - no-vig chance of 1+ point), averaged over the books
    role mu   = the team's total market mu x the share of his line (SHARE, from 406 Extraliga team-games) and power play
    fair mu   = market mu^0.7 x role mu^0.3;  a pick when EV at the best price >= 3%,
    at most the 2 best per team, and no '1+ point' above 5.00 (long shots carry most of the margin, so
    their no-vig chance is too high)
  No 'no point' pick on a first-unit power-play man, nor on a defenceman, 4th-line or extra forward who has a power-play point in an earlier game here
  (warm-ups included): such players are power-play specialists and their line says little.
- Results: hockey.com box scores (overtime counts, shootout does not; not in the game lineup = void). The site can take
  days to add the lineup: until then a player counts as dressed unless our official line-up or void.json
  ({"start|player": reason}) says otherwise, the report marks him 'not confirmed', and it is redone every time.
- Form (form.csv, since 29 Dec 2026, a separate test, not picks): the price says how good the market thinks a player
  is; what he has scored in his games here (warm-ups included) corrects it: fair mu = (points + 12 x market mu) /
  (games + 12). Logged once per player and side, from 12 h before the game, when he has 3+ games and EV >= 5% at the
  best price (kind 'form'), or when one book alone is 5%+ above the no-vig price of all of them (kind 'gap').
  On the first 10 games (377 priced players) this beat the prices in 8 (log loss .561 against .570); replayed at EV 5%+,
  '1+ point' won 9 of 16 (5.1 to break even, 3 of them 'gap'), 'no point' 8 of 13 (5.4). The 12 was chosen on those same
  games, so only games from 29 Dec on count. A team's own scoring and its opponent's conceding showed nothing clear: both
  are written down (team_pts, opp_pts, points per game) but not used. The books hardly ever differ (1 of 207 by 5%).
Nothing goes to Telegram or betken. The weights are a guess and the sample will be small.
Files in data/u20/: prices.csv (Betano), prices_fortuna.csv, lines.csv, picks.csv, results.csv, games.json, u20.log
"""
import csv
import difflib
import html
import json
import math
import re
import statistics
import sys
import time
import unicodedata
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .api import DATA
from . import u20lines
from .books import Betano, Blocked, Fortuna, parse_betano_json

PRAGUE = ZoneInfo("Europe/Prague")
DIR = DATA / "u20"
PRICES, LINES, PICKS, RESULTS = (DIR / f"{n}.csv" for n in ("prices", "lines", "picks", "results"))
PRICES_F, SOURCES, FLAGS = DIR / "prices_fortuna.csv", DIR / "sources.csv", DIR / "flags.csv"
FORM = DIR / "form.csv"
FORM_GAMES, FORM_WEIGHT, FORM_EV, FORM_FROM = 3, 12, 0.05, timedelta(hours=12)
PP_UNITS, VOID = DIR / "pp_units.json", DIR / "void.json"
ROLE_UP, ROLE_DOWN, HELD = 1.4, 0.7, 0.97
FORTUNA_EVERY, ONE_SIDED_MARGIN = timedelta(hours=1), 1.08
GAMES, LOG = DIR / "games.json", DIR / "u20.log"
LEAGUE = "/api/sport/ledni-hokej/mezinarodni/mistrovstvi-sveta-u20/181818/"
POSTS = ("https://insidetherink.com/wp-json/wp/v2/posts?search=IIHF+WJC+Game+Preview&per_page=20"
         "&_fields=link,date,title,content")
SITE = "https://www.hockey.com/world-juniors/2027"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
MIN_EV, ROLE_WEIGHT, MIN_PRICED, MAX_OVER, MAX_PER_TEAM = 0.03, 0.3, 8, 5.0, 2
SHARE = {"F1": .086, "F2": .082, "F3": .052, "F4": .029, "F5": .020, "D1": .048, "D2": .037, "D3": .037, "D4": .015}
# the same split into even strength and power play (a guess, 26 Dec 2026): 75% / 25% of the points
EVEN = {"F1": .080, "F2": .075, "F3": .058, "F4": .040, "F5": .020, "D1": .040, "D2": .037, "D3": .032, "D4": .015}
PP_PART, PP_SHARE = .25, {"PP1": .14, "PP2": .06}
TEAMS = {"CZE": ("cesko", "Czechia"), "NOR": ("norsko", "Norway"), "SWE": ("svedsko", "Sweden"),
         "FIN": ("finsko", "Finland"), "CAN": ("kanada", "Canada"), "SUI": ("svycarsko", "Switzerland"),
         "USA": ("usa", "United States"), "GER": ("nemecko", "Germany"), "SVK": ("slovensko", "Slovakia"),
         "LAT": ("lotyssko", "Latvia")}
ENGLISH = {**{v[1].lower(): k for k, v in TEAMS.items()}, "usa": "USA", "czech republic": "CZE", "united state": "USA"}
PICK_FIELDS = ["logged_at", "start", "game", "team", "player", "slot", "prev_slot", "side", "book", "price",
               "p_est", "p_market", "ev", "role_mu", "market_mu", "pp_points", "lines", "pp_unit"]
FORM_FIELDS = PICK_FIELDS + ["kind", "games", "points", "team_pts", "opp_pts"]
END = datetime(2027, 1, 7, tzinfo=PRAGUE)


def log(msg):
    line = f"{datetime.now(PRAGUE):%Y-%m-%d %H:%M:%S} {msg}"
    if sys.stdout:  # None under pythonw
        print(line.encode(sys.stdout.encoding or "utf-8", "replace").decode(sys.stdout.encoding or "utf-8"), flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def get(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30).read().decode("utf-8", "replace")


def append(path, rows, fields):
    new = not path.exists()
    old = [] if new else read(path)
    if old and list(old[0]) != fields:  # columns were added since the file was started
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fields, extrasaction="ignore", restval="")
            w.writeheader()
            w.writerows(old)
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fields)
        if new:
            w.writeheader()
        w.writerows(rows)


def read(path):
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


# ---------------- names ----------------
def tokens(name):
    s = name.translate(str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "ł": "l", "đ": "d", "ß": "ss"}))
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().replace(".", "").replace("'", "")
    return frozenset(re.findall(r"[a-z]+", s.replace("-", " ")))


def match(name, names):
    """The one entry of `names` that is this player, or None. Exact words, then one name inside the
    other, then one shared word plus another that starts alike (Mitch / Mitchell), then a small spelling
    difference. Books write 'Lev Jakub', so a shared word alone may be just a first name."""
    t = tokens(name)
    for test in (lambda n: tokens(n) == t,
                 lambda n: len(tokens(n) & t) >= 2 and (tokens(n) <= t or t <= tokens(n)),
                 lambda n: any(len(w) >= 4 for w in tokens(n) & t)
                 and (len(tokens(n) & t) >= 2 or any(a[:2] == b[:2] for a in tokens(n) - t for b in t - tokens(n))),
                 lambda n: difflib.SequenceMatcher(None, " ".join(sorted(tokens(n))), " ".join(sorted(t))).ratio() >= .88):
        hit = [n for n in names if test(n)]
        if len(hit) == 1:
            return hit[0]
        if hit:
            return None
    return None


def same(a, b):
    """'CZE-NOR' and 'NOR-CZE' are one game: sources differ in who they list first."""
    return set(a.split("-")) == set(b.split("-"))


# ---------------- lines ----------------
def parse_lines(text):
    """{team: {player: slot}} from one preview. Rows of three = forward lines, of two = pairs, a single
    name before the pairs = 13th forward; the last two singles are the goalies."""
    out = {}
    for name, body in re.findall(r"(?is)<h2[^>]*>\s*((?:(?!</h2>).)*?)\s*Projected Lines\s*</h2>(.*?)(?=<h2|$)", text):
        team = ENGLISH.get(re.sub(r"<[^>]+>", "", html.unescape(name)).strip().lower())
        if not team:
            continue
        body = re.sub(r"(?i)<br\s*/?>|</p>", "\n", body)
        rows = [re.split(r"\s+[–—-]\s+", r.strip()) for r in html.unescape(re.sub(r"<[^>]+>", "", body)).split("\n") if r.strip()]
        slots, f, d, tail = {}, 0, 0, []
        for r in rows:
            r = [x.strip() for x in r if x.strip()]
            if len(r) == 3 and d == 0:
                f += 1
                slots.update({x: f"F{min(f, 5)}" for x in r})
            elif len(r) == 2:
                d += 1
                slots.update({x: f"D{min(d, 4)}" for x in r})
            elif len(r) == 1 and d == 0:
                slots[r[0]] = "F5"
            elif len(r) == 1:
                tail.append(r[0])
        slots.update({x: "D4" for x in tail[:-2]})
        if f >= 3 and d >= 2:
            out[team] = slots
    return out


def previews():
    """{(day, frozenset of teams): {team: {player: slot}}} from the newest previews."""
    out = {}
    for p in json.loads(get(POSTS)):
        m = re.search(r"-(\d+)-(\d+)-(\d{4})/?$", p["link"])
        if not m or "wjc-game-preview" not in p["link"]:
            continue
        x = parse_lines(p["content"]["rendered"])
        if len(x) == 2:
            out[(f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}", frozenset(x))] = x
    return out


def gather(g, state, now, full):
    """All line sources for one game: {team: [(source, official, {player: slot})]}. Keeps what it has if a site fails."""
    teams = g["game"].split("-")
    itr = state["itr"].get((g["day"], frozenset(teams)), {})
    out = {t: [("insidetherink", False, itr[t])] if t in itr else [] for t in teams}
    for x in state.get("flo_articles", []):
        if x[0] in out and set(x[:2]) == set(teams) and timedelta(0) < g["start"] - x[2] < timedelta(hours=36):
            out[x[0]].append(("flohockey", False, x[3]))
    key = (g["game"], g["start"])
    if "CZE" in teams and g["start"] - now < timedelta(hours=2):
        pools = [n for r in state["results"].values() if set(r["teams"]) & set(teams) for n in r["lineup"]], [n for x in itr.values() for n in x]
        try:
            x = u20lines.hokej(get, g["start"], pools, tokens)
            if x:
                state["official"][key] = x
        except Exception as e:
            log(f"hokej.cz failed: {e!r}")
    if "SWE" in teams and g["start"] - now < timedelta(hours=4):
        try:  # each team has its own article, one may come an hour before the other
            state["vm"].setdefault(key, {}).update(u20lines.vm(get, g["start"], teams))
        except Exception as e:
            log(f"vmhockey.se failed: {e!r}")
    for t, x in state["vm"].get(key, {}).items():
        out[t].append(("vmhockey.se", True, x))
    for t, x in state["official"].get(key, {}).items():
        if t in out:
            out[t].append(("hokej.cz", True, x))
    return out


def save_lines(day, game, sources, merged, now):
    """sources.csv: each source as read. lines.csv: the line-up used (OUT = no longer in it)."""
    ts = f"{now:%Y-%m-%d %H:%M}"
    old = {(r["day"], r["team"], r["source"], r["player"]): r["slot"] for r in read(SOURCES)}
    rows = [{"ts": ts, "day": day, "game": game, "team": t, "source": n, "official": int(o), "player": p, "slot": s}
            for t, v in sources.items() for n, o, x in v for p, s in x.items() if old.get((day, t, n, p)) != s]
    if rows:
        append(SOURCES, rows, ["ts", "day", "game", "team", "source", "official", "player", "slot"])
        log(f"{game}: lines from " + ", ".join(sorted({f"{r['source']} ({r['team']})" for r in rows})))
    for t, x in merged.items():
        old = {r["player"]: r["slot"] for r in read(LINES) if r["day"] == day and r["team"] == t}
        new = {p: v[0] for p, v in x.items()}
        new.update({p: "OUT" for p in old if p not in new})
        rows = [{"ts": ts, "day": day, "game": game, "team": t, "player": p, "slot": s} for p, s in new.items() if old.get(p) != s]
        if x and rows:
            append(LINES, rows, ["ts", "day", "game", "team", "player", "slot"])


def previous_slots(team, day):
    rows = [r for r in read(LINES) if r["team"] == team and r["day"] < day]
    last = max((r["day"] for r in rows), default=None)
    return {p: s for p, s in {r["player"]: r["slot"] for r in rows if r["day"] == last}.items() if s != "OUT"}


# ---------------- games and results (hockey.com) ----------------
def schedule():
    """[{id, start (UTC iso), teams}] for every game including the warm-ups."""
    out = {}
    for name, gid, start in re.findall(r'"@type":"SportsEvent".{0,200}?"name":"([^"]+?), World Juniors 2027".*?/games/(\d+)",.*?"startDate":"([^"]+)"',
                                       get(SITE + "/schedule")):
        t = [ENGLISH.get(x.strip().lower()) for x in re.split(r"\s+vs\.?\s+", name)]
        if len(t) == 2 and all(t):
            out[gid] = {"id": gid, "start": datetime.fromisoformat(start).astimezone(PRAGUE).isoformat(), "teams": t}
    return list(out.values())


def parse_result(s):
    """{final, points, pp, lineup, goals} from a game page. Players go by their shown name: those without
    a page of their own on the site are not linked."""
    s = re.sub(r"(?s)<(script|style).*?</\1>", "", s)
    title = re.search(r"<title>(.*?)</title>", s, re.S)
    final = bool(title and "(Final" in title[1])
    points, pp = defaultdict(int), defaultdict(int)
    i = s.find(">Goals</h2>")
    j = s.find("Box score</h2>", i)
    for period, body in re.findall(r"(?s)<h3[^>]*>([^<]*)</h3><ul[^>]*>(.*?)</ul>", s[i:j] if i >= 0 else ""):
        if "shootout" in period.lower():
            continue
        for li in body.split("<li ")[1:]:
            t = re.sub(r"(?s)<!--.*?-->|<span title=\"[^\"]*Draft[^\"]*\".*?</span>|<a [^>]*hockeytech.*?</a>", "", li)
            t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "|", t)))
            m = re.search(r"\d+:\d\d[\s|]*([^|]+)", t)
            who = [m[1].strip()] if m else []
            a = re.search(r"Assists?[\s|]*·(.*)", t)
            if a:  # 'A , B' - whatever follows the last name (goalie, score) is not an assist
                who += [x[1].strip() for x in (re.search(r"([^|\s][^|]*)", y.strip(" |")) for y in a[1].split(",")[:2]) if x]
            for w in who:
                points[w] += 1
                pp[w] += ">PP<" in li
    lineup = [html.unescape(w).strip() for b in re.findall(r"(?s)Game lineup.*?</details>", s)
              for w in re.findall(r"<span[^>]*>\d+</span><(?:a|span)[^>]*>([^<]+)<", b)]
    score = re.search(r"(\d+), [^(]*?(\d+) \(Final", title[1]) if final else None
    return {"final": final, "points": dict(points), "pp": {k: v for k, v in pp.items() if v}, "lineup": lineup,
            "goals": int(score[1]) + int(score[2]) if score else None}


def update_results(now):
    """Box scores of finished games, each downloaded once it is final. {id: {...}}"""
    have = json.loads(GAMES.read_text(encoding="utf-8")) if GAMES.exists() else {}
    for g in schedule():
        old = have.get(g["id"], {})
        if old.get("final") and (len(old["lineup"]) >= 30 or now - datetime.fromisoformat(g["start"]) > timedelta(days=4)) or datetime.fromisoformat(g["start"]) + timedelta(hours=2, minutes=15) > now:
            continue
        time.sleep(1)
        try:
            r = parse_result(get(f"{SITE}/games/{g['id']}"))
        except Exception as e:
            log(f"result {g['id']} failed: {e}")
            continue
        if r["final"] and (r["points"] or r["goals"] == 0):
            have[g["id"]] = {**g, **r}
    GAMES.write_text(json.dumps(have, ensure_ascii=False), encoding="utf-8")
    return have


# ---------------- prices ----------------
def betano_games(bt):
    out = []
    for b in bt._get(LEAGUE).get("blocks", []):
        for e in b.get("events", []):
            t = re.match(r"/zapas-sance/(.+?)-u20-(.+?)-u20/", e.get("url", ""))
            code = {v[0]: k for k, v in TEAMS.items()}
            if t and t[1] in code and t[2] in code and e.get("startTime"):
                out.append({"game": f"{code[t[1]]}-{code[t[2]]}", "url": e["url"],
                            "start": datetime.fromtimestamp(e["startTime"] / 1000, PRAGUE)})
    return out


class U20Fortuna(Fortuna):
    LIST = "https://www.ifortuna.cz/sazeni/hokej/mezinarodni-11/ms-do-20-let-1"

    def match_url(self, page, home, away):
        if not self._links:
            self._goto(page, self.LIST)
            for _ in range(4):
                hrefs = page.evaluate("() => [...document.querySelectorAll('a')].map(a => a.getAttribute('href') || '')")
                code = {v[0]: k for k, v in TEAMS.items()}
                for h in hrefs:
                    t = re.search(r"/ms-do-20-let-1/([a-z]+)-u20-([a-z]+)-u20", h)
                    if t and t[1] in code and t[2] in code:
                        self._links[frozenset((code[t[1]], code[t[2]]))] = "https://www.ifortuna.cz" + h.split("?")[0]
                if self._links:
                    break
                page.wait_for_timeout(3000)
        return self._links.get(frozenset((home, away)))

    def _save(self, *a):
        pass  # not an NHL game: goes to prices_fortuna.csv


def fortuna_round(state, games, force=False):
    """Read every game's Fortuna page once an hour, or now for these games (force). state = {at, offers, off}; offers = {(game, start): {player: price}}"""
    now = datetime.now(PRAGUE)
    if state.get("off") == now.date() or not force and state.get("at") and now - state["at"] < FORTUNA_EVERY - timedelta(minutes=2):
        return
    if force:
        for g in games:  # too old to use, also when the new read fails
            state.setdefault("offers", {}).pop((g["game"], g["start"]), None)
    else:
        state["at"], state["offers"] = now, {}
    f = None
    try:
        f = U20Fortuna(log=log)
        for g in games:
            try:
                offers = f.prices(*g["game"].split("-"))
            except Blocked:
                state["off"] = now.date()
                return
            except Exception as e:
                log(f"fortuna {g['game']} failed: {e!r}")
                if f.dead:
                    return
                continue
            x = {n: q["over"] for n, v in offers.items() for q in v if float(q["point"]) == .5 and q.get("over")}
            ts = datetime.now(PRAGUE)
            if x and ts < g["start"]:
                state["offers"][(g["game"], g["start"])] = x
                append(PRICES_F, [{"ts": f"{ts:%Y-%m-%d %H:%M}", "start": f"{g['start']:%Y-%m-%d %H:%M}", "game": g["game"],
                                   "player": n, "over": p} for n, p in x.items()], ["ts", "start", "game", "player", "over"])
            log(f"{g['game']}: fortuna {len(x)} players")
    except Exception as e:
        log(f"fortuna failed: {e!r}")
    finally:
        if f:
            f.close()


def manual(game, now, after=None):
    """Newest Chance / SazkaBet prices read by hand for this game, if under 3 h old (and not before `after`)."""
    out = {}
    for f in sorted(DIR.glob("20*-*-*/prices_*.json")):
        ts = datetime.strptime(f.parent.name + f.stem[-4:], "%Y-%m-%d%H%M").replace(tzinfo=PRAGUE)
        if not timedelta(0) <= now - ts <= timedelta(hours=3) or after and ts < after:
            continue
        for k, v in json.loads(f.read_text(encoding="utf-8")).items():
            if same(k.split("|")[0], game):
                out[v["name"]] = {b: q for b, q in v.items() if b in ("chance", "sazka")}
    return out


def pp_role(who, pp, units):
    """(unit, share of the team's power-play points) - reported unit first, else what the box scores say."""
    for u in ("PP1", "PP2"):
        if match(who, units.get(u, [])):
            return u, PP_SHARE[u]
    n = pp.get(match(who, list(pp)), 0)
    if n and not units:
        return ("PP1?", PP_SHARE["PP1"]) if n >= 2 else ("PP2?", PP_SHARE["PP2"])
    return "", None


def role_share(slot, base, unit, units):
    """Share of the team's points. base = SHARE of his line (averaged when sources differ)."""
    name, part = unit
    if part is None:
        return (1 - PP_PART) * EVEN[slot] if units else base  # his team's units are known and he is in neither
    x = (1 - PP_PART) * EVEN[slot] + PP_PART * part
    return x if units else max(x, base)


def evaluate(merged, prices, prev, pp, units=None):
    """One team. merged = {player: (slot, tag, share)}, prices = {player: {book: [over, under]}};
    returns a row per player and side with a price."""
    units = units or {}
    lines = {p: v[0] for p, v in merged.items()}
    unit = {p: pp_role(p, pp, units) for p in lines}
    share = {p: role_share(v[0], v[2], unit[p], units) for p, v in merged.items()}
    got = {}
    for name, books in prices.items():
        who = match(name, list(lines))
        if who:
            for b, q in books.items():
                got.setdefault(who, {})[b] = q
    mu = {}
    for who, books in got.items():
        p = [(1 / o) / (1 / o + 1 / u) for o, u in books.values() if o and u]
        if not p:
            p = [1 / o / ONE_SIDED_MARGIN for o, u in books.values() if o]
        if p:
            mu[who] = -math.log(1 - statistics.mean(p))
    if len(mu) < MIN_PRICED:
        return []
    total = sum(mu.values()) / sum(share[w] for w in mu)
    rows = []
    for who, m in mu.items():
        slot = lines[who]
        role = total * share[who]
        p1 = 1 - math.exp(-(m ** (1 - ROLE_WEIGHT)) * role ** ROLE_WEIGHT)
        pw = match(who, list(prev)) if prev else None
        ppn = pp.get(match(who, list(pp)), 0)
        for side, p, pm in (("over", p1, 1 - math.exp(-m)), ("under", 1 - p1, math.exp(-m))):
            q = [(v[side == "under"], b) for b, v in got[who].items() if v[side == "under"]]
            if q:
                price, book = max(q)
                rows.append({"player": who, "slot": slot, "prev_slot": prev.get(pw, "") if pw else "", "side": side,
                             "book": book, "price": price, "p_est": round(p, 4), "p_market": round(pm, 4),
                             "ev": round(p * price - 1, 4), "role_mu": round(role, 3), "market_mu": round(m, 3), "pp_points": ppn,
                             "lines": merged[who][1], "pp_unit": unit[who][0]})
    return rows


def outliers(rows):
    """'1+ point' rows of top-role forwards whose price is far longer than their mates' (see Flags above)."""
    over = {r["player"]: r for r in rows if r["side"] == "over" and r["lines"] != "disputed"}
    out = []
    for r in over.values():
        if r["slot"] in ("F1", "F2"):
            mates, limit = [x for x in over.values() if x["slot"] == r["slot"] and x is not r], .7
            enough = 2
        elif r["pp_unit"] == "PP1" and r["slot"][0] == "F":
            mates, limit = [x for x in over.values() if x["pp_unit"] == "PP1" and x is not r], .5
            enough = 3
        else:
            continue
        if len(mates) >= enough and r["market_mu"] < limit * statistics.mean(x["market_mu"] for x in mates):
            out.append(r)
    return out


def is_pick(r):
    if r["lines"] == "disputed" or r["side"] == "under" and r["pp_unit"] in ("PP1", "PP1?"):
        return False
    if r["side"] == "under" and r["slot"] not in ("F1", "F2", "F3") and r["pp_points"]:
        return False
    return r["ev"] >= MIN_EV and (r["side"] == "under" or r["price"] <= MAX_OVER)


def official_since(day, team):
    """When the team's official line-up was first seen, or None."""
    ts = min((r["ts"] for r in read(SOURCES) if r["day"] == day and r["team"] == team and r["official"] == "1"), default=None)
    return datetime.strptime(ts, "%Y-%m-%d %H:%M").replace(tzinfo=PRAGUE) if ts else None


def role_news(slots, projected):
    """{player: (projected slot, 'over' | 'under')} for those whose official role is clearly not the projected one."""
    out, used = {}, set()
    pair = {p: match(p, list(projected)) for p in slots}
    used = {q for q in pair.values() if q}
    left = [tokens(q) for q in projected if q not in used]
    for p, v in slots.items():
        q = pair[p]
        if q:
            x = SHARE[v[0]] / projected[q][2]
            if x >= ROLE_UP or x <= ROLE_DOWN:
                out[p] = (projected[q][0], "over" if x >= ROLE_UP else "under")
        elif v[0] in ("F1", "F2", "F3", "D1", "D2") and not any(tokens(p) & t for t in left):  # else maybe a misspelt name
            out[p] = ("new", "over")
    return out


def price_before(book, start, player, side, seen):
    """The book's usual price in the 90 minutes before the line-up was seen, or None."""
    if book not in ("betano", "fortuna") or book == "fortuna" and side == "under":
        return None
    lo, hi = (f"{seen - timedelta(minutes=m):%Y-%m-%d %H:%M}" for m in (90, 4))
    rows = [r for r in read(PRICES if book == "betano" else PRICES_F)
            if r["start"] == start and lo <= r["ts"] <= hi and r.get("line", "0.5") in ("0.5", ".5") and r[side]]
    who = match(player, sorted({r["player"] for r in rows}))
    return statistics.median(float(r[side]) for r in rows if r["player"] == who) if who else None


def why_not(r, news, start, seen):
    """None when the row is a pick, else the reason it is not."""
    if r["side"] != news[1]:
        return "other side"
    if not is_pick(r):
        return f"EV {r['ev']:+.0%} or excluded"
    if r["book"] in ("chance", "sazka"):
        return None  # read by hand after the line-up came out, so still on offer
    old = price_before(r["book"], start, r["player"], r["side"], seen)
    if not old:
        return "no price from before the line-up"
    return None if r["price"] >= HELD * old else f"price already moved from {old:.2f}"


def check(g, lines, offers, now, pp, fortuna=None, state=None, projected=None):
    """Log new picks for one game (once per game, player and side): official line-up news only."""
    picked = read(PICKS)
    done = {(p["start"], p["team"], p["player"], p["side"]) for p in picked}
    prices = {n: {"betano": next(([q["over"], q["under"]] for q in v if float(q["point"]) == .5), [None, None])} for n, v in offers.items()}
    since = {t: official_since(g["day"], t) for t in lines}
    for n, v in manual(g["game"], now, max((x for x in since.values() if x), default=None)).items():
        prices.setdefault(match(n, list(prices)) or n, {}).update(v)
    for n, over in (fortuna or {}).items():
        prices.setdefault(match(n, list(prices)) or n, {})["fortuna"] = [over, None]
    start, new, seen = f"{g['start']:%Y-%m-%d %H:%M}", [], 0
    units = json.loads(PP_UNITS.read_text(encoding="utf-8")) if PP_UNITS.exists() else {}
    flagged = {(p["start"], p["team"], p["player"]) for p in read(FLAGS)}
    for team, slots in lines.items():
        u = {k: v for k, v in units.get(team, {}).items() if k in ("PP1", "PP2")}
        rows = evaluate(slots, prices, previous_slots(team, g["day"]), pp, u)
        for r in outliers(rows):
            if (start, team, r["player"]) not in flagged:
                append(FLAGS, [{"logged_at": f"{now:%Y-%m-%d %H:%M}", "start": start, "game": g["game"], "team": team, **r}], PICK_FIELDS)
                log(f"U20 FLAG {g['game']} {r['player']} ({team} {r['slot']} {r['pp_unit']}, lines {r['lines']}): "
                    f"1+ point @ {r['price']} {r['book']} is long for his linemates, EV by the rule {r['ev']:+.0%}")
        if state is not None and prices:
            bare = sorted(p for p, v in slots.items() if (v[0] in ("F1", "F2") or match(p, u.get("PP1", []))) and v[1] != "disputed"
                          and not match(p, list(prices)))
            if bare != state["bare"].get((start, team), []):
                state["bare"][(start, team)] = bare
                log(f"{g['game']} {team}: top role but no price anywhere: {', '.join(bare) or 'nobody any more'}")
        seen += len({r["player"] for r in rows})
        room = MAX_PER_TEAM - sum(p["start"] == start and p["team"] == team for p in picked)
        news, fresh = {}, []
        if since[team] and any(v[1] == "official" for v in slots.values()) and (projected or {}).get(team):
            news = role_news(slots, projected[team])
        for who, (was, side) in news.items():
            r = next((r for r in rows if r["player"] == who and r["side"] == side), None)
            no = why_not(r, (was, side), start, since[team]) if r else "no price"
            if not no and (start, team, who, side) not in done:
                fresh.append({**r, "prev_slot": was})
            text = (f"LINEUP NEWS {g['game']} {who} ({team} {was}->{slots[who][0]}) {'1+ point' if side == 'over' else 'no point'}"
                    + (f" @ {r['price']} {r['book']}, est {r['p_est']:.0%}, EV {r['ev']:+.0%}" if r else "") + f": {no or 'pick'}")
            if state is not None and state["news"].get((start, team, who)) != text:
                state["news"][(start, team, who)] = text
                log(text)
        fresh.sort(key=lambda r: -r["ev"])
        for r in fresh[:max(room, 0)]:
            new.append({"logged_at": f"{now:%Y-%m-%d %H:%M}", "start": start, "game": g["game"], "team": team, **r})
    if new:
        append(PICKS, new, PICK_FIELDS)
    for r in new:
        log(f"U20 PAPER PICK {g['game']} {r['player']} ({r['team']} {r['prev_slot'] + '->' if r['prev_slot'] else ''}{r['slot']} "
            f"{r['pp_unit']}, lines {r['lines']}) {'1+ point' if r['side'] == 'over' else 'no point'} @ {r['price']} {r['book']}, est {r['p_est']:.0%}, EV {r['ev']:+.0%}")
    return seen, new


# ---------------- form ----------------
def team_players():
    """{team: names} from every line-up read here."""
    out = {t: set() for t in TEAMS}
    for r in read(LINES):
        out[r["team"]].add(r["player"])
    return out


def form_history(results, before):
    """Finished games before `before`, oldest first, each with its points per team."""
    names, hist = team_players(), []
    for g in sorted((g for g in results.values() if g["final"]), key=lambda g: g["start"]):
        if datetime.fromisoformat(g["start"]) >= before:
            continue
        by = dict.fromkeys(g["teams"], 0)
        for n, v in g["points"].items():
            t = [t for t in g["teams"] if match(n, sorted(names[t]))]
            if len(t) == 1:
                by[t[0]] += v
        hist.append({**g, "by_team": by})
    return hist


def form_rows(g, prices, lines, hist, names):
    """One row per player and side with a price. prices = {name: {book: [over, under]}}, lines = today's {team: {player: ...}}."""
    rows, teams = [], g["game"].split("-")
    mean = lambda x: round(statistics.mean(x), 1) if x else ""  # noqa: E731
    for name, books in prices.items():
        t = [t for t in teams if match(name, sorted(names[t] | set(lines.get(t, {}))))]
        if len(t) != 1:
            continue
        t, opp = t[0], next(x for x in teams if x != t[0])
        who = match(name, list(lines.get(t, {})))
        if lines.get(t) and not who:
            continue  # not in today's line-up
        p = [(1 / o) / (1 / o + 1 / u) for o, u in books.values() if o and u] or [1 / o / ONE_SIDED_MARGIN for o, u in books.values() if o]
        if not p:
            continue
        mu = -math.log(1 - statistics.mean(p))
        games, points = 0, 0
        for h in hist:
            if t in h["teams"]:
                scored = match(name, list(h["points"]))
                if scored or len(h["lineup"]) < 30 or match(name, h["lineup"]):
                    games, points = games + 1, points + h["points"].get(scored, 0)
        fair = (points + FORM_WEIGHT * mu) / (games + FORM_WEIGHT)
        slot = lines[t][who] if who else ("", "", 0)
        for i, side in enumerate(("over", "under")):
            q = [(v[i], b) for b, v in books.items() if v[i]]
            if not q:
                continue
            price, book = max(q)
            pf, pm = (1 - math.exp(-fair), 1 - math.exp(-mu)) if side == "over" else (math.exp(-fair), math.exp(-mu))
            rows.append({"game": g["game"], "team": t, "player": who or name, "slot": slot[0], "side": side, "book": book, "price": price,
                         "p_est": round(pf, 4), "p_market": round(pm, 4), "ev": round(pf * price - 1, 4), "role_mu": round(fair, 3),
                         "market_mu": round(mu, 3), "lines": "single" if slot[1] == "disputed" else slot[1],
                         "gap": round(pm * price - 1, 4) if len(books) > 1 else -1, "games": games, "points": points,
                         "team_pts": mean([h["by_team"][t] for h in hist if t in h["teams"]]),
                         "opp_pts": mean([h["by_team"][next(x for x in h["teams"] if x != opp)] for h in hist if opp in h["teams"]])})
    return rows


def form_kind(r):
    if r["side"] == "over" and r["price"] > MAX_OVER:
        return None
    if r["gap"] >= FORM_EV:
        return "gap"
    return "form" if r["games"] >= FORM_GAMES and r["ev"] >= FORM_EV else None


def form_check(g, lines, offers, now, fortuna, results):
    """Log the form test's bets for one game (once per player and side)."""
    if g["start"] - now > FORM_FROM or not results:
        return []
    prices = {}
    for n, v in offers.items():
        q = next(([q["over"], q["under"]] for q in v if float(q["point"]) == .5), None)
        if q:
            prices[n] = {"betano": q}
    for n, v in manual(g["game"], now).items():
        prices.setdefault(match(n, list(prices)) or n, {}).update(v)
    for n, over in (fortuna or {}).items():
        prices.setdefault(match(n, list(prices)) or n, {})["fortuna"] = [over, None]
    start = f"{g['start']:%Y-%m-%d %H:%M}"
    done = [r for r in read(FORM) if r["start"] == start]
    new = []
    for r in form_rows(g, prices, lines, form_history(results, g["start"]), team_players()):
        kind = form_kind(r)
        if kind and not match(r["player"], sorted({x["player"] for x in done if x["team"] == r["team"] and x["side"] == r["side"]})):
            new.append({k: r.get(k, "") for k in FORM_FIELDS} | {"logged_at": f"{now:%Y-%m-%d %H:%M}", "start": start, "kind": kind})
    if new:
        append(FORM, new, FORM_FIELDS)
    for r in new:
        log(f"U20 {r['kind'].upper()} TEST {g['game']} {r['player']} ({r['team']} {r['slot'] or '-'}, {r['points']} points in {r['games']} games) "
            f"{'1+ point' if r['side'] == 'over' else 'no point'} @ {r['price']} {r['book']}, est {r['p_est']:.0%}, EV {r['ev']:+.0%}")
    return new


# ---------------- settle ----------------
def settle(results, quiet=False, path=None):
    picks, prices, out = read(path or PICKS), read(PRICES), []
    voids = json.loads(VOID.read_text(encoding="utf-8")) if VOID.exists() else {}
    dressed = defaultdict(set)  # official line-ups as we read them
    for r in read(SOURCES):
        if r["official"] == "1":
            dressed[(r["day"], r["team"])].add(r["player"])
    for p in picks:
        res = next((r for r in results.values() if r["final"] and set(r["teams"]) == set(p["game"].split("-"))
                    and abs(datetime.fromisoformat(r["start"]) - datetime.strptime(p["start"], "%Y-%m-%d %H:%M").replace(tzinfo=PRAGUE)) < timedelta(hours=12)), None)
        p.update(status="pending", pts="", profit="", close_price="", clv="")
        if res:
            full, scored = len(res["lineup"]) >= 30, match(p["player"], list(res["points"]))
            day = f"{datetime.fromisoformat(res['start']).astimezone(ZoneInfo('America/Edmonton')):%Y-%m-%d}"
            ours = dressed.get((day, p["team"]))
            who = match(p["player"], res["lineup"]) if full else scored or (match(p["player"], list(ours)) if ours else p["player"])
            if f"{p['start']}|{p['player']}" in voids or not who:
                p.update(status="void", profit=0.0)
            else:
                p["unsure"] = not full and not scored and not ours
                pts = res["points"].get(match(who, list(res["points"])), 0)
                won = pts >= 1 if p["side"] == "over" else pts == 0
                p.update(status="win" if won else "loss", pts=pts, profit=round(float(p["price"]) - 1, 2) if won else -1.0)
        later = [x for x in prices if same(x["game"], p["game"]) and x["start"] == p["start"] and p["logged_at"] < x["ts"] <= p["start"]
                 and x[p["side"]]]
        w = match(p["player"], sorted({x["player"] for x in later})) if later else None
        if w:
            c = float(max((x for x in later if x["player"] == w), key=lambda x: x["ts"])[p["side"]])
            p.update(close_price=c, clv=round(float(p["price"]) / c - 1, 4))
        out.append(p)
    if out:
        with open(path.with_name(path.stem + "_results.csv") if path else RESULTS, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, (FORM_FIELDS if path == FORM else PICK_FIELDS) + ["status", "pts", "profit", "close_price", "clv"],
                               restval="", extrasaction="ignore")
            w.writeheader()
            w.writerows(out)
    if not quiet:
        for side in ("over", "under"):
            for tag in ("official", "agreed", "single"):
                x = [p for p in out if p["side"] == side and (p.get("lines") or "single") == tag]
                d = [p for p in x if p["status"] in ("win", "loss")]
                if x:
                    log(f"U20 {path.stem if path else 'paper'} {side}, lines {tag}: {len(x)} logged, {len(d)} settled, "
                        f"{sum(p['status'] == 'win' for p in d)} won, {sum(p['profit'] for p in d):+.2f}u")
    return out


# ---------------- loop ----------------
def scheduled(now):
    """The next day's games from hockey.com, for when Betano is off."""
    out = []
    for s in schedule():
        start = datetime.fromisoformat(s["start"])
        if now < start < now + timedelta(hours=24):
            seen = [p["game"] for p in read(PRICES) + read(PRICES_F) if same(p["game"], "-".join(s["teams"]))]  # keep Betano's order
            out.append({"game": seen[-1] if seen else "-".join(s["teams"]), "url": None, "start": start.astimezone(PRAGUE)})
    return sorted(out, key=lambda g: g["start"])


def new_state():
    return {"full": datetime(2026, 1, 1, tzinfo=PRAGUE), "itr": {}, "flo": {}, "official": {}, "vm": {}, "results": {}, "bare": {}, "news": {}, "reread": set(), "known": {}, "warned": set()}


def near(g):
    """Minutes before the start from which a game is read every 5 minutes: Sweden's line-ups come 1-2 hours before."""
    return timedelta(minutes=150 if "SWE" in g["game"] else 80)


def remembered(games, state, now):
    """The games plus those seen earlier that the list has dropped though they have not started (27 Dec 2026:
    the reader slept through the hour before LAT-CZE)."""
    for g in games:
        for k in [k for k, x in state["known"].items() if same(x["game"], g["game"]) and abs(x["start"] - g["start"]) < timedelta(hours=12)]:
            del state["known"][k]  # moved or listed the other way round
        state["known"][(g["game"], g["start"])] = g
    state["known"] = {k: g for k, g in state["known"].items() if g["start"] > now}
    return sorted(state["known"].values(), key=lambda g: g["start"])


def no_official(g, sources, now):
    """A warning when a game that should have an official line-up has none shortly before it starts, else None."""
    left = g["start"] - now
    for team, site, minutes in (("SWE", "vmhockey.se", 60), ("CZE", "hokej.cz", 30)):
        if team in g["game"] and timedelta(0) < left < timedelta(minutes=minutes) and not any(o for _, o, _ in sources.get(team, [])):
            return f"WARNING {g['game']}: no official line-up of {team} from {site} {left.seconds // 60} min before the start"
    return None


def pause(games, now, blocked):
    """Seconds to the next round: 5 min when a game is near, otherwise longer but never past the moment one gets near."""
    left = [(g["start"] - now, near(g)) for g in games if g["start"] > now]
    if any(a < b for a, b in left):
        return 300
    if not left:  # nothing found: a failed list, or a day off
        return 7200 if blocked else 900
    usual = 900 if min(a for a, _ in left) < timedelta(hours=3) else 3600
    return max(60, min(usual, min((a - b).total_seconds() for a, b in left) + 5))


def one_round(bt, now, pp, state, fo):
    """Read lines and prices once. Returns the games still to come within a day. Between the quarter-hour
    rounds only games about to start are read (see near)."""
    try:
        full = now - state["full"] >= timedelta(minutes=14)
        if full:
            state["full"] = now
            state["itr"].update(previews())
    except Exception as e:
        log(f"previews failed: {e}")
    if full:
        try:
            state["flo_articles"] = u20lines.flo(get, ENGLISH, state["flo"], log)
        except Exception as e:
            log(f"flohockey failed: {e!r}")
    try:
        games = [g for g in betano_games(bt) if now < g["start"] < now + timedelta(hours=24)]
    except Exception as e:
        if not isinstance(e, Blocked):
            log(f"betano league page failed: {e!r}")
        games = scheduled(now)
    games = remembered(games or scheduled(now), state, now)
    upcoming = games
    if not full:
        games = [g for g in games if g["start"] - now < near(g)]
    offers = {}
    for g in games:
        try:
            offers[g["game"]] = parse_betano_json(bt._get("/api" + g["url"])) if g["url"] else {}
        except Exception as e:
            offers[g["game"]] = {}
            if not isinstance(e, Blocked):
                log(f"betano {g['game']} failed: {e!r}")
        rows = [{"ts": f"{now:%Y-%m-%d %H:%M}", "start": f"{g['start']:%Y-%m-%d %H:%M}", "game": g["game"], "player": n,
                 "line": q["point"], "over": q["over"], "under": q["under"]} for n, v in offers[g["game"]].items() for q in v]
        if rows:
            append(PRICES, rows, ["ts", "start", "game", "player", "line", "over", "under"])
    if full:
        fortuna_round(fo, games)
    now = datetime.now(PRAGUE)
    for g in games:
        if now >= g["start"]:
            continue
        # the previews carry the local date in Alberta
        g["day"] = f"{g['start'].astimezone(ZoneInfo('America/Edmonton')):%Y-%m-%d}"
        sources = gather(g, state, now, full)
        late = no_official(g, sources, now)
        if late and (g["game"], g["start"]) not in state["warned"]:
            state["warned"].add((g["game"], g["start"]))
            log(late)
        lines = {t: u20lines.merge(v, SHARE, match) for t, v in sources.items()}
        projected = {t: u20lines.merge([x for x in v if not x[1]], SHARE, match) for t, v in sources.items()}
        save_lines(g["day"], g["game"], sources, lines, now)
        fresh = {(g["game"], g["start"], t) for t, v in sources.items() if any(o for _, o, _ in v)} - state["reread"]
        if fresh:  # Fortuna's prices are up to an hour old: read them again now that the line-up is out
            state["reread"] |= fresh
            fortuna_round(fo, [g], force=True)
            now = datetime.now(PRAGUE)
            if now >= g["start"]:
                continue
        fx = fo.get("offers", {}).get((g["game"], g["start"]), {})
        seen, new = check(g, lines, offers[g["game"]], now, pp, fx, state, projected)
        try:
            form_check(g, lines, offers[g["game"]], now, fx, state["results"])
        except Exception as e:  # a test: it must not stop the reader
            log(f"form check failed: {e!r}")
        log(f"{g['game']} {g['start']:%H:%M}: betano {len(offers[g['game']])} players, fortuna {len(fx)}, lines "
            + (", ".join(f"{t} {'official' if any(o for _, o, _ in v) else '+'.join(n for n, _, _ in v)}" for t, v in sources.items() if v) or "not out") + ", "
            f"{seen} compared, {len(new)} new picks")
    return upcoming


def main():
    DIR.mkdir(exist_ok=True)
    now = datetime.now(PRAGUE)
    if "--report" in sys.argv:
        res = update_results(now)
        settle(res, path=FLAGS)
        settle(res, path=FORM)
        for p in settle(res):
            print(f"{p['start']} {p['game']} {p['player']:26s} {p['slot']} {p['side']:5s} @{float(p['price']):5.2f} {p['book']:6s} "
                  f"EV {float(p['ev']):+.0%} close {p['close_price'] or '-'} {p['status']} {p['pts']}{' (not confirmed that he played)' if p.get('unsure') else ''}")
        return
    if now > END:
        return
    import socket
    lock = socket.socket()
    try:  # one reader at a time (started on a schedule and at logon)
        lock.bind(("127.0.0.1", 47615))
    except OSError:
        return
    bt, last_day, fo = Betano(log=log), now.date(), {}
    state = new_state()
    pp = {}
    settled_at = None
    while datetime.now(PRAGUE) < END:
        now = datetime.now(PRAGUE)
        if now.date() != last_day:  # a new day: a blocked reader may try again
            bt, last_day = Betano(log=log), now.date()
        if settled_at is None or now - settled_at > timedelta(hours=3):
            try:
                res = update_results(now)
                settle(res)
                settle(res, path=FLAGS)
                settle(res, path=FORM)
                state["results"] = res
                pp = defaultdict(int)
                for r in res.values():
                    for k, v in r["pp"].items():
                        pp[k] += v
                settled_at = now
            except Exception as e:
                log(f"results failed: {e!r}")
        games = []
        try:
            games = one_round(bt, now, pp, state, fo)
        except Blocked:
            pass
        except Exception as e:
            log(f"round failed: {e!r}")
        if "--once" in sys.argv:
            return
        games = games or [g for g in state["known"].values() if g["start"] > now]  # the round failed
        wake = datetime.now(PRAGUE) + timedelta(seconds=pause(games, now, bt.blocked))
        while (left := (wake - datetime.now(PRAGUE)).total_seconds()) > 0:  # short naps: a long sleep stands still while the PC does
            time.sleep(min(left, 60))


if __name__ == "__main__":
    main()
