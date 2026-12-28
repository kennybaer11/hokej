"""Head coaches for the goalie-pull study: who was behind the bench in each game.

Austria, Czechia, Denmark, Sweden and Switzerland name the coach in the game report; those names only need
tidying (typos, "Surname First", "R. Reichel"). Finland (both leagues) and Germany do not, so their coaches come from
SEED (checked by hand, 26 Dec 2026) plus a daily look at:
  Finland  the coach column of Wikipedia's season article, where a change carries the date of its source
  Mestis   the same column of the Finnish Wikipedia; a change without a date is dated to the day it was seen
  NHL, AHL Wikipedia: the coaching changes of the season's article with their day, and the coach columns of "List of
           NHL head coaches" and "American Hockey League", where a new name is dated to the day it was seen
           (seed checked 28 Dec 2026; the AHL's from that column at nine dates of both seasons)
  Germany  the "Trainer" on each club page of penny-del.org; a change is dated to the day it was seen
What the daily look finds is kept in data/pulls/coaches.json.
"""
import difflib
import html
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime

from .pullfeeds import ROOT, fetch

FILE = ROOT / "coaches.json"
WIKI = "https://en.wikipedia.org/w/index.php?action=raw&title={a}%E2%80%93{b:02d}_Liiga_season"
# team -> [(first day, coach)]
SEED = {
    "fi": {
        "HIFK": [("2025-08-01", "Olli Jokinen"), ("2026-10-21", "Tommi Miettinen")],
        "HPK": [("2025-08-01", "Mikko Manner")],
        "Ilves": [("2025-08-01", "Tommi Niemelä")],
        "Jokerit": [("2026-08-01", "Tomek Valtonen"), ("2026-09-27", "Juuso Hahl")],
        "Jukurit": [("2025-08-01", "Jonne Virtanen")],
        "JYP": [("2025-08-01", "Petri Matikainen")],
        "KalPa": [("2025-08-01", "Sami Tervonen")],
        "K-Espoo": [("2025-08-01", "Jyrki Aho")],
        "KooKoo": [("2025-08-01", "Jouko Myrrä"), ("2026-10-07", "Kai Suikkanen")],
        "Kärpät": [("2025-08-01", "Petri Karjalainen")],
        "Lukko": [("2025-08-01", "Tomi Lämsä")],
        "Pelicans": [("2025-08-01", "Sami Kapanen"), ("2026-12-14", "Andreas Johansson")],
        "SaiPa": [("2025-08-01", "Raimo Helminen")],
        "Sport": [("2025-08-01", "Juuso Hahl"), ("2025-10-14", "Doug Shedden"), ("2025-12-10", "Jussi Tapio"),
                  ("2026-08-01", "Lauri Mikkola")],
        "TPS": [("2025-08-01", "Toni Söderholm")],
        "Ässät": [("2025-08-01", "Jarno Pikkarainen")],
        "Tappara": [("2025-08-01", "Rikard Grönborg"), ("2026-08-01", "Kari Jalonen"),
                    ("2026-10-19", "Fredrik Norrena"), ("2026-11-24", "Jukka Rautakorpi")],
    },
    "me": {
        "Hermes": [("2025-08-01", "Anders Eriksén"), ("2025-11-24", "Simo Karjalainen")],
        "IPK": [("2025-08-01", "Marko Tuomainen")],
        "Jokerit": [("2025-08-01", "Tomek Valtonen")],
        "JoKP": [("2025-08-01", "Juha-Matti Kemppainen"), ("2026-08-01", "Risto Dufva")],
        "Ketterä": [("2025-08-01", "Janne Tuunanen"), ("2026-02-09", "Teemu Asikainen"), ("2026-08-01", "Joni Petrell")],
        "KeuPa HT": [("2025-08-01", "Niko Raiskio"), ("2026-02-03", "Janne Jokila")],
        "K-Vantaa": [("2025-08-01", "Jani Manninen"), ("2026-08-01", "Mikko Heiskanen")],
        "Pyry": [("2025-08-01", "Toni Rautakorpi")],
        "RoKi": [("2025-08-01", "Mikko Sirento-Manninen")],
        "TUTO Hockey": [("2025-08-01", "Samuli Marjeta")],
    },
    "de": {
        "Adler Mannheim": [("2025-08-01", "Dallas Eakins")],
        "Augsburger Panther": [("2025-08-01", "Bill Peters")],
        # Sundblad was let go the day after the 1:6 of 26 Nov; Fleming was presented on Monday 1 Dec
        "Dresdner Eislöwen": [("2025-08-01", "Niklas Sundblad"), ("2025-11-27", "interim"),
                              ("2025-12-01", "Gerry Fleming")],
        "EHC Red Bull München": [("2025-08-01", "Oliver David")],
        "ERC Ingolstadt": [("2025-08-01", "Mark French")],
        "Eisbären Berlin": [("2025-08-01", "Serge Aubin"), ("2026-08-01", "Éric Dubois")],
        "Grizzlys Wolfsburg": [("2025-08-01", "Mike Stewart"), ("2026-03-06", "Tyler Haskins")],
        "Iserlohn Roosters": [("2025-08-01", "Stefan Nyman")],
        "Krefeld Pinguine": [("2026-08-01", "Thomas Popiesch")],
        "Kölner Haie": [("2025-08-01", "Kari Jalonen"), ("2026-08-01", "Thomas Berglund"),
                        ("2026-12-24", "Manuel Kofler")],
        "Löwen Frankfurt": [("2025-08-01", "Tom Rowe"), ("2025-11-06", "Tom Pokel"), ("2026-12-14", "Rob Collins")],
        "Nürnberg Ice Tigers": [("2025-08-01", "Mitch O'Keefe")],
        "Pinguins Bremerhaven": [("2025-08-01", "Alexander Sulzer")],
        "Schwenninger Wild Wings": [("2025-08-01", "Steve Walker")],
        "Straubing Tigers": [("2025-08-01", "Craig Woodcroft")],
    },
    "nh": {
        "Anaheim Ducks": [("2025-08-01", "Joel Quenneville")],
        "Boston Bruins": [("2025-08-01", "Marco Sturm")],
        "Buffalo Sabres": [("2025-08-01", "Lindy Ruff")],
        "Calgary Flames": [("2025-08-01", "Ryan Huska")],
        "Carolina Hurricanes": [("2025-08-01", "Rod Brind'Amour")],
        "Chicago Blackhawks": [("2025-08-01", "Jeff Blashill")],
        "Colorado Avalanche": [("2025-08-01", "Jared Bednar")],
        "Columbus Blue Jackets": [("2025-08-01", "Dean Evason"), ("2026-01-12", "Rick Bowness")],
        "Dallas Stars": [("2025-08-01", "Glen Gulutzan")],
        "Detroit Red Wings": [("2025-08-01", "Todd McLellan")],
        "Edmonton Oilers": [("2025-08-01", "Kris Knoblauch"), ("2026-08-01", "Mike Babcock")],
        "Florida Panthers": [("2025-08-01", "Paul Maurice")],
        "Los Angeles Kings": [("2025-08-01", "Jim Hiller"), ("2026-03-01", "D. J. Smith"), ("2026-08-01", "Peter Laviolette")],
        "Minnesota Wild": [("2025-08-01", "John Hynes")],
        "Montréal Canadiens": [("2025-08-01", "Martin St. Louis")],
        "Nashville Predators": [("2025-08-01", "Andrew Brunette")],
        "New Jersey Devils": [("2025-08-01", "Sheldon Keefe")],
        "New York Islanders": [("2025-08-01", "Patrick Roy"), ("2026-04-05", "Peter DeBoer")],
        "New York Rangers": [("2025-08-01", "Mike Sullivan")],
        "Ottawa Senators": [("2025-08-01", "Travis Green")],
        "Philadelphia Flyers": [("2025-08-01", "Rick Tocchet")],
        "Pittsburgh Penguins": [("2025-08-01", "Dan Muse")],
        "San Jose Sharks": [("2025-08-01", "Ryan Warsofsky")],
        "Seattle Kraken": [("2025-08-01", "Lane Lambert")],
        "St. Louis Blues": [("2025-08-01", "Jim Montgomery")],
        "Tampa Bay Lightning": [("2025-08-01", "Jon Cooper")],
        "Toronto Maple Leafs": [("2025-08-01", "Craig Berube"), ("2026-08-01", "Jim Hiller"), ("2026-12-27", "Gerard Gallant")],
        "Utah Mammoth": [("2025-08-01", "André Tourigny")],
        "Vancouver Canucks": [("2025-08-01", "Adam Foote"), ("2026-08-01", "Manny Malhotra")],
        "Vegas Golden Knights": [("2025-08-01", "Bruce Cassidy"), ("2026-03-29", "John Tortorella"), ("2026-08-01", "Ryan Craig")],
        "Washington Capitals": [("2025-08-01", "Spencer Carbery")],
        "Winnipeg Jets": [("2025-08-01", "Scott Arniel")],
    },
    "ah": {
        "Abbotsford Canucks": [("2025-08-01", "Manny Malhotra"), ("2026-08-01", "Ryan Papaioannou")],
        "Bakersfield Condors": [("2025-08-01", "Colin Chaulk")],
        "Belleville Senators": [("2025-08-01", "David Bell"), ("2025-12-17", "Andrew Campbell")],
        "Bridgeport Islanders": [("2025-08-01", "Rocky Thompson")],
        "Calgary Wranglers": [("2025-08-01", "Brett Sutter")],
        "Charlotte Checkers": [("2025-08-01", "Geordie Kinnear")],
        "Chicago Wolves": [("2025-08-01", "Cam Abbott"), ("2025-12-12", "Spiros Anastas")],
        "Cleveland Monsters": [("2025-08-01", "Trent Vogelhuber"), ("2026-08-01", "Nick Bootland")],
        "Coachella Valley Firebirds": [("2025-08-01", "Derek Laxdal")],
        "Colorado Eagles": [("2025-08-01", "Mark Letestu"), ("2026-08-01", "Jussi Ahokas")],
        "Grand Rapids Griffins": [("2025-08-01", "Dan Watson")],
        "Hamilton Hammers": [("2026-08-01", "Jay McKee")],
        "Hartford Wolf Pack": [("2025-08-01", "Grant Potulny"), ("2026-08-01", "Jay Leach")],
        "Henderson Silver Knights": [("2025-08-01", "Ryan Craig"), ("2026-08-01", "Joel Ward")],
        "Hershey Bears": [("2025-08-01", "Derek King")],
        "Iowa Wild": [("2025-08-01", "Greg Cronin"), ("2026-08-01", "Stu Bickel")],
        "Laval Rocket": [("2025-08-01", "Pascal Vincent"), ("2026-08-01", "Daniel Jacob")],
        "Lehigh Valley Phantoms": [("2025-08-01", "John Snowden")],
        "Manitoba Moose": [("2025-08-01", "Mark Morrison")],
        "Milwaukee Admirals": [("2025-08-01", "Karl Taylor")],
        "Ontario Reign": [("2025-08-01", "Andrew Lord")],
        "Providence Bruins": [("2025-08-01", "Ryan Mougenel"), ("2026-08-01", "Trent Whitfield")],
        "Rochester Americans": [("2025-08-01", "Michael Leone")],
        "Rockford IceHogs": [("2025-08-01", "Jared Nightingale")],
        "San Diego Gulls": [("2025-08-01", "Matt McIlvane"), ("2026-08-01", "Dave Manson")],
        "San Jose Barracuda": [("2025-08-01", "John McCarthy")],
        "Springfield Thunderbirds": [("2025-08-01", "Steve Konowalchuk"), ("2026-01-19", "Steve Ott")],
        "Syracuse Crunch": [("2025-08-01", "Joel Bouchard")],
        "Texas Stars": [("2025-08-01", "Toby Petersen")],
        "Toronto Marlies": [("2025-08-01", "John Gruden"), ("2026-08-01", "Steve Sullivan")],
        "Tucson Roadrunners": [("2025-08-01", "Steve Potvin")],
        "Utica Comets": [("2025-08-01", "Ryan Parent")],
        "Wilkes-Barre/Scranton Penguins": [("2025-08-01", "Kirk MacDonald")],
    },
}
WIKI_NAME = {"Kiekko-Espoo": "K-Espoo"}
MESTIS = "https://fi.wikipedia.org/w/index.php?action=raw&title=Mestis-kausi_{a}%E2%80%93{b}"
MESTIS_NAME = {"Kiekko-Vantaa": "K-Vantaa", "Tuto": "TUTO Hockey", "Kiekko-Pojat": "JoKP", "Pyry Hockey": "Pyry"}


ALIAS = {"Stewart Mike": "Mike Stewart", "m.ojanen": "Marko Ojanen",
         "Casper Stockfish": "Casper Stockfisch"}  # as typed in the reports


def key(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]+", " ", s).strip()


def _same(a, b):
    """Two spellings of one person?"""
    x, y = key(a).split(), key(b).split()
    if not x or not y:
        return False
    if sorted(x) == sorted(y):
        return True
    if x[-1] == y[-1] and x[0][0] == y[0][0] and (len(x[0]) == 1 or len(y[0]) == 1):
        return True  # R. Reichel
    return difflib.SequenceMatcher(None, " ".join(sorted(x)), " ".join(sorted(y))).ratio() >= 0.86


def _nice(s):
    return " ".join(w.capitalize() if w.isupper() or w.islower() else w for w in re.split(r"[ .]+", s) if w)


def tidy(games):
    """Give every coach one spelling per team: the most used one. Returns {(game id, side): coach}."""
    names = defaultdict(Counter)
    for g in games:
        for s in "ha":
            g["coach"][s] = ALIAS.get(g["coach"][s], g["coach"][s])
        for s, t in (("h", g["home"]), ("a", g["away"])):
            if g["coach"][s] and len(key(g["coach"][s])) > 4:
                names[g["league"], t][g["coach"][s]] += 1
    canon = {}
    for t, c in names.items():
        kept = []
        for n, _ in sorted(c.items(), key=lambda x: (-x[1], -len(x[0]))):
            # a surname alone, or a first name mistyped once or twice
            hit = next((k for k in kept if _same(n, k) or c[n] <= 3 and c[k] >= 10
                        and key(n).split()[-1] == key(k).split()[-1]), None)
            if not hit:
                kept.append(n)
            canon[t, n] = hit or n
    # one spelling across teams too: a coach keeps his record when he moves
    everyone = Counter()
    for g in games:
        for s, t in (("h", g["home"]), ("a", g["away"])):
            n = canon.get(((g["league"], t), g["coach"][s]))
            if n:
                everyone[n] += 1
    glob, by_words = {}, {}
    for n, _ in everyone.most_common():
        k = " ".join(sorted(key(n).split()))
        glob[n] = by_words.setdefault(k, n)
    out = {}
    for g in games:
        for s, t in (("h", g["home"]), ("a", g["away"])):
            n = canon.get(((g["league"], t), g["coach"][s]))
            if n:
                out[g["league"], g["id"], s] = _nice(glob[n])
    return out


def _load():
    return json.loads(FILE.read_text(encoding="utf-8")) if FILE.exists() else {}


def history(league):
    """team -> [(first day, coach)], seed and later finds, oldest first."""
    out = {t: [tuple(x) for x in v] for t, v in SEED.get(league, {}).items()}
    for t, v in _load().get(league, {}).items():
        out[t] = sorted(set(out.get(t, [])) | {tuple(x) for x in v})
    return out


def on_day(hist, day):
    now = None
    for d, c in hist or []:
        if d <= day:
            now = c
    return now


def _liiga(season):
    page = fetch(WIKI.format(a=season, b=(season + 1) % 100)) or ""
    table = page.split("!Head coach", 1)[-1].split("\n|}", 1)[0]
    out = {}
    for row in table.split("\n|-")[1:]:
        cells = [c for c in row.split("\n|") if c.strip()]
        if len(cells) < 3:
            continue
        link = lambda s: re.sub(r".*\|", "", s)
        team = re.search(r"\[\[([^\]]+)\]\]", cells[0])
        if not team:
            continue
        team = WIKI_NAME.get(link(team[1]), link(team[1]))
        # <s>[[old]]</s><ref>... date = ...</ref><small>14 Oct 2025</small><br/>[[new]]. The source is about his
        # leaving or his hiring, the small date is sometimes wrong: the later of the two is the change
        out[team], since = [], f"{season}-08-01"
        for part in re.split(r"<br ?/?>", cells[2]):
            who = re.search(r"\[\[([^\]]+)\]\]", part)
            who = link(who[1]) if who else re.sub(r"<ref.*|<[^>]+>|\{\{.*?\}\}", "", part, flags=re.S).strip()
            if who:
                out[team].append((since, who))
            ds = re.findall(r"\| *date *= *(\d{4}-\d\d-\d\d)", part)
            for x in re.findall(r"<small>\s*(\d{1,2} \w{3} \d{4})", part):
                try:
                    ds.append(f"{datetime.strptime(x, '%d %b %Y'):%Y-%m-%d}")
                except ValueError:
                    pass
            if "<s>" in part and ds:
                since = max(ds)
    return out


def _mestis(season):
    """team -> its last named head coach and the day he took over, None when the page gives no day."""
    page = fetch(MESTIS.format(a=season, b=season + 1)) or ""
    out = {}
    for row in page.split("Päävalmentaja", 1)[-1].split("\n|}", 1)[0].split("\n|-")[1:]:
        cells = [c for c in row.split("\n|") if c.strip()]
        team = re.search(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", cells[0]) if len(cells) >= 8 else None
        if not team:
            continue
        # <s>[[old]]</s> <small>24.11.2025</small><br />{{Suomen lippu}} [[new]]   or   {{LajiteltavaNimi|First|Last}}
        old, _, last = cells[-2].rpartition("<br")
        who = re.search(r"\{\{LajiteltavaNimi\|([^|}]+)\|([^|}]+)", last) or re.search(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", last)
        day = re.findall(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", old)
        if who and "<s>" not in last:
            out[MESTIS_NAME.get(team[1], team[1])] = (" ".join(who.groups()).strip(),
                                                      "%s-%02d-%02d" % (day[-1][2], int(day[-1][1]), int(day[-1][0])) if day else None)
    return out


def _del():
    out = {}
    teams = {t: re.sub(r"[^a-z]+", "-", t.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue"))
             for t in SEED["de"]}
    for t, slug in teams.items():
        if t == "Dresdner Eislöwen":  # relegated in 2026
            continue
        m = re.search(r"<th>Trainer:</th>\s*<td>(.*?)</td>", fetch(f"https://www.penny-del.org/teams/{slug}/infos") or "",
                      re.S)
        if m and m[1].strip():
            out[t] = html.unescape(re.sub(r"\s+", " ", m[1])).strip().split(",")[0]
    return out


RAW = "https://en.wikipedia.org/w/index.php?action=raw&title="
MONTHS = "January February March April May June July August September October November December".split()


def _plain(s):
    """Wikitext of a table cell as text; an interim coach (star or note) is a coach like any other here."""
    s = re.sub(r"<ref[^>]*/>|<ref.*?</ref>", "", s, flags=re.S)
    s = re.sub(r"\{\{sortname\|([^|}]*)\|([^|}]*)[^}]*\}\}", r"\1 \2", s, flags=re.I)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", s)
    return re.sub(r"\s+", " ", re.sub(r"\(interim\)|\*|'{2,}|<[^>]+>", " ", s)).strip()


def _changes(league, season):
    """[(team, coach, day)]: who came in during the season, by the season's article; the day the old one left."""
    page = fetch(f"{RAW}{season}%E2%80%93{(season + 1) % 100:02d}_{league}_season") or ""
    m = re.search(r"=+ ?Coaching changes ?=+", page)
    table = page[m.end():].split("\n|}", 1)[0] if m else ""
    for row in re.split(r"In.season", table)[-1].split("\n|-")[1:] if re.search(r"In.season", table) else []:
        cells = [_plain(c) for c in re.split(r"\n\|+|\|\|", "\n" + row.strip()) if c.strip()]
        d = re.search(rf"({'|'.join(MONTHS)}) (\d{{1,2}}), (\d{{4}})", cells[-1]) if len(cells) >= 4 else None
        if d and cells[2]:
            yield cells[0], cells[2], f"{d[3]}-{MONTHS.index(d[1]) + 1:02d}-{int(d[2]):02d}"


def _america(lg, season):
    """[(team, coach, day or None)] for the NHL or AHL: the dated changes first, then everybody's coach now."""
    out = list(_changes("NHL" if lg == "nh" else "AHL", season))
    page = fetch(RAW + ("List_of_NHL_head_coaches" if lg == "nh" else "American_Hockey_League")) or ""
    if lg == "ah":  # only the table with the coach column, not those of old champions
        page = page.partition("Head coach")[2].split("\n|}", 1)[0]
    for row in page.split("\n|-"):
        cells = [_plain(re.sub(r"^[^\[\]{}|]*\|(?!\|)", "", c)) for c in re.split(r"\n[|!]|\|\|", row) if c.strip()]
        team = next((i for i, c in enumerate(cells) if c.replace("Montreal", "Montréal") in SEED[lg]), None)
        if team is not None and len(cells) > team + 1:
            who = cells[team + 1] if lg == "nh" else cells[-2]  # AHL: the last column is the NHL affiliate
            if re.fullmatch(r"[^\d=|]{5,40}", who):
                out.append((cells[team].replace("Montreal", "Montréal"), who, None))
    return out


def refresh(season, log=print):
    """Look for new coaches in Finland (both leagues), Germany, the NHL and the AHL. Never raises."""
    st = _load()
    try:
        cur = history("fi")
        for t, rows in _liiga(season).items():
            last = cur.get(t, [])
            for d, c in rows:
                if not any(_same(c, x) for _, x in last) or not last:
                    st.setdefault("fi", {}).setdefault(t, []).append([d, c])
                    log(f"coach: {t} {c} since {d}")
    except Exception as e:
        log(f"coaches Finland: {e.__class__.__name__}: {str(e)[:120]}")
    try:
        cur = history("me")
        for t, (c, day) in _mestis(season).items():
            now = on_day(cur.get(t), "9999")
            if not now or not _same(c, now):
                st.setdefault("me", {}).setdefault(t, []).append([day or f"{date.today()}", c])
                log(f"coach: {t} {c} (was {now})")
    except Exception as e:
        log(f"coaches Mestis: {e.__class__.__name__}: {str(e)[:120]}")
    try:
        cur = history("de")
        for t, c in _del().items():
            now = on_day(cur.get(t), "9999")
            if not now or not _same(c, now):
                st.setdefault("de", {}).setdefault(t, []).append([f"{date.today()}", c])
                log(f"coach: {t} {c} (was {now})")
    except Exception as e:
        log(f"coaches Germany: {e.__class__.__name__}: {str(e)[:120]}")
    for lg in ("nh", "ah"):
        try:
            cur = history(lg)
            for t, c, day in _america(lg, season):
                h = cur.get(t)
                # a dated change is news unless he was already there; without a day only the coach of today counts
                if h and not (any(_same(c, x) and d >= f"{season}-08-01" for d, x in h) if day else _same(c, h[-1][1])) \
                        and not (day and _same(c, on_day(h, day) or "")):
                    row = [day or f"{date.today()}", c]
                    st.setdefault(lg, {}).setdefault(t, []).append(row)
                    cur[t] = sorted(set(h) | {tuple(row)})
                    log(f"coach: {t} {c} since {row[0]} (was {h[-1][1]})")
        except Exception as e:
            log(f"coaches {lg}: {e.__class__.__name__}: {str(e)[:120]}")
    st["checked"] = f"{datetime.now():%Y-%m-%d %H:%M}"
    FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def assign(games):
    """Fill g['coach'] of every game in place; gaps in a report take the coach of the games around it."""
    names = tidy(games)
    hist = {lg: history(lg) for lg in SEED}
    by_team = defaultdict(list)
    for g in games:
        for s, t in (("h", g["home"]), ("a", g["away"])):
            c = names.get((g["league"], g["id"], s))
            if not c and g["league"] in hist:
                c = on_day(hist[g["league"]].get(t), g["date"])
            g["coach"][s] = c
            by_team[g["league"], t].append((g["date"], g, s))
    for rows in by_team.values():
        rows.sort(key=lambda r: (r[0], r[1]["id"]))
        for i, (_, g, s) in enumerate(rows):
            if g["coach"][s] is None:
                before = next((r[1]["coach"][r[2]] for r in rows[i - 1::-1] if r[1]["coach"][r[2]]), None) if i else None
                after = next((r[1]["coach"][r[2]] for r in rows[i + 1:] if r[1]["coach"][r[2]]), None)
                if before == after or not after:
                    g["coach"][s] = before
                elif not before:
                    g["coach"][s] = after
    return games
