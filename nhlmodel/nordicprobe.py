"""Liiga and SHL lineup-timing probe:  py -m nhlmodel.nordicprobe

The same question as elhprobe.py asks for the Extraliga: how long before faceoff do the lines become public,
and does Betano move its player-points prices then? Runs on a game day until the last game has started.

- Lineups (nordic.py) every 3 minutes. A row in data/nordic_lineups.csv only when something changes; the lineup
  itself is kept in data/nordic/live/. SHL pages do not exist until the league makes them, under one of the
  season's next unused game numbers, so those few numbers are looked up until all of today's games are found.
- The players who changed line since their team's last game go to data/nordic_moves.csv.
- Betano's over/under prices every 10 minutes, and at once when a lineup comes out, into data/nordic_betano.csv.
Paper tips from the line changes go to data/nordic_paper.csv (nordicpaper.py), log only.
It never works around a refusal (Betano's reader switches itself off for the day).
"""
import csv
import hashlib
import json
import socket
import time
import unicodedata
import urllib.error
from datetime import datetime, timedelta

from . import nordic as N
from . import nordicpaper
from .api import DATA
from .books import Betano, Blocked, parse_betano_json
from .elhprobe import when_online
from .pullfeeds import fetch
from .pullgames import READ

BETANO = {"fi": "/api/sport/ledni-hokej/finsko/liiga/11766/", "se": "/api/sport/ledni-hokej/svedsko/shl/181676/"}
LINEUP_EVERY, BETANO_EVERY = 180, 600
LOG, LINEUPS = DATA / "nordic_probe.log", DATA / "nordic_lineups.csv"
MOVES, PRICES = DATA / "nordic_moves.csv", DATA / "nordic_betano.csv"
# a word of Betano's match address for each team whose own name is not in it
SLUG = {"K-Espoo": "espoo", "HIFK": "ifk", "JYP": "jyvaskyla", "HPK": "hameenlinna", "Pelicans": "lahti",
        "HV 71": "hv-71", "IF Björklöven": "bjorkloven", "IF Malmö Redhawks": "malmo", "Djurgårdens IF": "djurg",
        "Timrå IK": "timra", "Brynäs IF": "brynas", "Örebro HK": "orebro", "Rögle BK": "rogle",
        "Färjestad BK": "farjestad", "Luleå HF": "lulea", "Linköping HC": "linkoping", "Växjö Lakers HC": "vaxjo",
        "Skellefteå AIK": "skelleftea", "Frölunda HC": "frolunda"}


def log(msg):
    line = f"{datetime.now(N.PRAGUE):%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def append(path, header, rows):
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


def word(team):
    return SLUG.get(team) or unicodedata.normalize("NFKD", team).encode("ascii", "ignore").decode().lower()


def todays_games(now):
    out = [{"lg": "fi", "id": i, "start": s, "home": h, "away": a} for i, s, h, a, _ in N.fi_schedule()
           if s.date() == now.date()]
    out += [{"lg": "se", "id": None, "start": s, "home": h, "away": a}
            for s, h, a in READ["se"](N.SEASON, [now.date()]) if s.date() == now.date()]
    return sorted((g for g in out if g["start"] > now), key=lambda g: (g["start"], g["home"]))


def free_numbers(done):
    """SHL game numbers not used yet: the holes in the run, and the next ones after it."""
    ids = {int(g[0]) for g in done}
    top = max(ids)
    return [i for i in range(min(ids), top) if i not in ids][-12:] + list(range(top + 1, top + 9))


def find_shl(games, numbers):
    """Looks up the unused numbers and gives each of today's games its number once its page exists."""
    want = {(g["home"], g["away"], f'{g["start"]:%Y-%m-%d}'): g for g in games if g["lg"] == "se" and not g["id"]}
    for n in list(numbers):
        if not want:
            return
        head = N.se_head(fetch(N.se_url(n)))
        if head:
            numbers.remove(n)
            g = want.pop((head[0], head[1], head[2][:10]), None)
            if g:
                g["id"] = str(n)
                log(f'{g["home"]} - {g["away"]}: page {n} exists')


def read_lineup(g):
    """(skaters, the source's own time of the last change)."""
    if g["lg"] == "fi":
        j = json.loads(fetch(N.fi_url(g["id"])))
        return N.fi_lineup(j), (j["game"].get("cacheUpdateDate") or "")
    page = fetch(N.se_url(g["id"]))
    head = N.se_head(page)
    return N.se_lineup(page), head[3] if head else ""


def betano_round(bt, now, lgs):
    """Saves the prices of today's games still to start; returns {(league, match address): offers}."""
    got = {}
    for lg in lgs:
        try:
            events = [e for b in bt._get(BETANO[lg]).get("blocks", []) for e in b.get("events", [])]
        except Blocked:
            return got
        except Exception as e:
            log(f"betano {N.NAMES[lg]} page failed: {e}")
            continue
        for e in events:
            slug = e.get("url", "")
            start = datetime.fromtimestamp(e.get("startTime", 0) / 1000, N.PRAGUE)
            if start.date() != now.date() or start <= now or "/zapas" not in slug:
                continue
            try:
                offers = parse_betano_json(bt._get("/api" + slug))
            except Blocked:
                return got
            except Exception as ex:
                log(f"betano {slug} failed: {ex}")
                continue
            mins = round((start - now).total_seconds() / 60)
            rows = [[f"{datetime.now(N.PRAGUE):%Y-%m-%d %H:%M}", lg, slug, mins, p, q["point"], q["over"], q["under"]]
                    for p, qs in offers.items() for q in qs]
            append(PRICES, ["ts", "lg", "slug", "min_before", "player", "line", "over", "under"], rows)
            log(f"betano {slug.split('/')[2]}: {len(rows)} prices, {mins} min before")
            got[(lg, slug)] = offers
    return got


def tips(g, movers, got, now):
    """Paper tips for one game whose line-up is out, from the prices just read."""
    slugs = [s for lg, s in got if lg == g["lg"] and word(g["home"]) in s and word(g["away"]) in s]
    if movers and len(slugs) == 1:
        nordicpaper.check(g, movers, slugs[0], got[(g["lg"], slugs[0])], now, log=log)


def note(g, rows, updated, now, before, last):
    """Writes down a new or changed lineup."""
    mins = round((g["start"] - now).total_seconds() / 60)
    name = f'{g["home"]} - {g["away"]}'
    n = [sum(r["side"] == s and r["line"] < N.EXTRA for r in rows) for s in "ha"]
    sig = signature(rows)
    append(LINEUPS, ["ts", "lg", "id", "game", "faceoff", "min_before", "home", "away", "source_time", "sig"],
           [[f"{now:%Y-%m-%d %H:%M:%S}", g["lg"], g["id"], name, f'{g["start"]:%H:%M}', mins, *n, updated, sig]])
    live = N.CACHE / "live"
    live.mkdir(parents=True, exist_ok=True)
    (live / f'{g["lg"]}_{g["id"]}_{now:%H%M%S}.json').write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    moves = []
    for r in rows:
        old = last.get(g["home"] if r["side"] == "h" else g["away"], {})
        if old and old.get(r["pid"]) != r["line"]:
            moves.append([f"{now:%Y-%m-%d %H:%M:%S}", g["lg"], g["id"], name, mins, g["home"] if r["side"] == "h" else g["away"],
                          r["name"], r["pid"], r["pos"], old.get(r["pid"], ""), r["line"]])
    append(MOVES, ["ts", "lg", "id", "game", "min_before", "team", "player", "pid", "pos", "prev_line", "line"], moves)
    log(f'{name}: lineup {"changed" if before else "out"}, {n[0]}+{n[1]} skaters on lines, {mins} min before faceoff '
        f'(source {updated or "-"}); {len(moves)} not on the line of their last game')


def signature(rows):
    x = sorted(f'{r["side"]}{r["pid"]}{r["line"]}' for r in rows)
    return hashlib.md5("|".join(x).encode()).hexdigest()[:10] if x else ""


def main():
    lock = socket.socket()
    try:  # one probe at a time (it is started both on a schedule and at logon)
        lock.bind(("127.0.0.1", 47616))
    except OSError:
        return
    games = when_online(lambda: todays_games(datetime.now(N.PRAGUE)), log)
    if games is None:
        return
    try:  # also on a day without games
        nordicpaper.settle(log=log)
    except Exception as e:
        log(f"settling the paper tips failed: {e!r}")
    now = datetime.now(N.PRAGUE)
    if not games:
        log("no Liiga or SHL games left today - nothing to probe")
        return
    end = max(g["start"] for g in games)
    log("probing " + ", ".join(f'{g["home"]}-{g["away"]} {g["start"]:%H:%M}' for g in games))
    done = when_online(lambda: {lg: N.finished(lg) for lg in {g["lg"] for g in games}}, log)
    if done is None:
        return
    numbers = free_numbers(done["se"]) if "se" in done else []
    last = {}
    for lg, gl in done.items():
        try:
            last.update(N.last_lines(lg, gl, [t for g in games if g["lg"] == lg for t in (g["home"], g["away"])]))
        except Exception as e:
            log(f"{N.NAMES[lg]}: last lineups failed ({e}) - line moves of today are not listed")
    models, movers = {}, {}
    try:
        models = {lg: nordicpaper.Model(lg, now.date()) for lg in done}
    except Exception as e:  # the probe runs on without the tips
        log(f"paper tips are off or incomplete: {e!r}")
    seen, off, bt, last_bt = {}, set(), Betano(log=log), 0.0
    while (now := datetime.now(N.PRAGUE)) < end:
        fresh, todo = set(), [g for g in games if g["start"] > now and g["lg"] not in off]
        try:
            if any(g["lg"] == "se" for g in todo):
                find_shl(todo, numbers)
        except Exception as e:
            refused(e, "se", off)
        for g in todo:
            if not g["id"] or g["lg"] in off:
                continue
            try:
                rows, updated = read_lineup(g)
            except Exception as e:
                refused(e, g["lg"], off)
                continue
            sig, old = signature(rows), seen.get(g["id"], "")
            if sig != old:
                note(g, rows, updated, now, old, last)
                seen[g["id"]] = sig
                fresh.add(g["lg"])
                if g["lg"] in models:
                    movers[g["id"]] = models[g["lg"]].movers(g, rows, last)
        due = time.monotonic() - last_bt >= BETANO_EVERY
        if not bt.blocked and (due or fresh):
            if due:
                last_bt = time.monotonic()
            got = betano_round(bt, now, sorted({g["lg"] for g in todo} if due else fresh))
            for g in todo:
                try:
                    tips(g, movers.get(g["id"]), got, datetime.now(N.PRAGUE))
                except Exception as e:
                    log(f"paper tips failed: {e!r}")
        time.sleep(LINEUP_EVERY)
    log("all games started - probe done")


def refused(e, lg, off):
    log(f"{N.NAMES[lg]} lineup check failed: {e}")
    if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 429):
        off.add(lg)
        log(f"{N.NAMES[lg]} refused the reader - off for today")


if __name__ == "__main__":
    main()
