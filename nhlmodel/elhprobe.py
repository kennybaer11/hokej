"""Czech Extraliga lineup-timing probe:  py -m nhlmodel.elhprobe

Question it answers: how long before faceoff do Extraliga lines become public, and do the
books move their player-points prices when they do? Runs on a game day until the last game
has started, then exits.

- Today's games come from the hokej.cz scoreboard feed (league "101" = Tipsport extraliga).
- Lines: the public onlajny file behind hokej.cz's "Rozestavení" tab, every 2 minutes.
  404 = not published yet. A row is written only when something changes (first publication,
  a player moved), so data/elh_lineups.csv is a timeline.
- Betano: player-points over/under for the same games every 10 minutes, into
  data/elh_betano.csv. Same polite reader as the NHL one (it switches itself off if blocked).
"""
import csv
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .api import DATA
from . import elhtext
from .books import Betano, Blocked, parse_betano_json

PRAGUE = ZoneInfo("Europe/Prague")
SCOREBOARD = "https://json.esports.cz/hokejcz/scoreboard/{d}.json"
ROSTER = "https://s3-eu-west-1.amazonaws.com/data.onlajny.com/hockey/roster/{season}/{oid}.json"
COMMENTARY = "https://s3-eu-west-1.amazonaws.com/hokej.cz/match/{season}/full/{hid}.json"
BETANO_ELH = "/api/sport/ledni-hokej/cesko/extraliga/11763/"
LINEUP_EVERY, BETANO_EVERY, AFTER_START = 120, 600, timedelta(minutes=20)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
LOG = DATA / "elh_probe.log"
LINEUPS = DATA / "elh_lineups.csv"
PRICES = DATA / "elh_betano.csv"


def log(msg):
    line = f"{datetime.now(PRAGUE):%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        r = urllib.request.urlopen(req, timeout=30)
        return r.status, r.headers.get("Last-Modified", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, "", b""


def when_online(f, log=log, nap=60):
    """f(), tried again every minute while the internet or the site is down (30 Dec 2026: no connection at 9:00,
    both probes crashed and 18 games were missed). None when the day is over first. A refusal is not retried."""
    day, waiting = datetime.now(PRAGUE).date(), False
    while datetime.now(PRAGUE).date() == day:
        try:
            out = f()
            if waiting:
                log("connection is back")
            return out
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                raise
            if not waiting:
                log(f"no connection ({e}) - trying again every minute")
            waiting = True
        time.sleep(nap)
    log("no connection all day - giving up")
    return None


def todays_games(now):
    st, _, body = get(SCOREBOARD.format(d=f"{now:%Y-%m-%d}"))
    if st >= 500:
        raise urllib.error.URLError(f"scoreboard HTTP {st}")
    if st != 200:
        return []
    games = []
    for m in (json.loads(body).get("101") or {}).get("matches", []):
        start = datetime.strptime(f'{m["date"]} {m["time"]}', "%d-%m-%Y %H:%M").replace(tzinfo=PRAGUE)
        games.append({"oid": m["onlajny_id"], "hid": m["hokejcz_id"], "start": start,
                      "game": f'{m["home"]["shortcut"]}-{m["visitor"]["shortcut"]}'})
    return games


def lineup_state(season, oid):
    """(status, last_modified, players with a line slot, signature of who is where, roster json)."""
    st, lm, body = get(ROSTER.format(season=season, oid=oid))
    if st != 200:
        return st, lm, 0, "", None
    j = json.loads(body)
    slots = []
    for side, ros in (j.get("rosters") or {}).items():
        for slot, p in (ros or {}).items():
            slots.append(f'{side}:{slot}:{p.get("surname")}')
    slots.sort()
    sig = hashlib.md5("|".join(slots).encode()).hexdigest()[:10] if slots else ""
    return st, lm, len(slots), sig, j


def commentary_lineup(season, hid):
    """(when hokej.cz's live commentary posted 'Úvodní sestavy' or None if not yet, the commentary)."""
    st, _, body = get(COMMENTARY.format(season=season, hid=hid))
    if st != 200:
        return None, None
    com = json.loads(body)
    items = next(iter((com.get("comments") or {}).values()), [])
    times = [it["@attributes"]["written"] for it in items
             if isinstance(it.get("message"), str) and re.search(r"vodní sestavy|těchto sestav", it["message"], re.I)]
    return (min(times) if times else None), com


def append(path, header, row):
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


def betano_round(bt, now, games):
    """Reads today's Betano player-points prices; returns {match slug: offers}."""
    got = {}
    try:
        lg = bt._get(BETANO_ELH)
    except Blocked:
        return got
    except Exception as e:  # network hiccup: try next round
        log(f"betano league page failed: {e}")
        return got
    events = [e for b in lg.get("blocks", []) for e in b.get("events", [])]
    for e in events:
        slug = e.get("url", "")
        start = datetime.fromtimestamp(e.get("startTime", 0) / 1000, PRAGUE) if e.get("startTime") else None
        if start and start.date() != now.date():
            continue
        try:
            offers = parse_betano_json(bt._get("/api" + slug))
        except Blocked:
            return got
        except Exception as ex:
            log(f"betano {slug} failed: {ex}")
            continue
        got[slug] = offers
        mins = round((start - now).total_seconds() / 60) if start else ""
        n = 0
        for player, quotes in offers.items():
            for q in quotes:
                append(PRICES, ["ts", "slug", "min_before", "player", "line", "over", "under"],
                       [f"{now:%Y-%m-%d %H:%M}", slug, mins, player, q["point"], q["over"], q["under"]])
                n += 1
        log(f"betano {slug.split('/')[2] if slug.count('/') > 2 else slug}: {n} prices, {mins} min before")
    return got


def main():
    import socket
    lock = socket.socket()
    try:  # one probe at a time (it is started both on a schedule and at logon)
        lock.bind(("127.0.0.1", 47614))
    except OSError:
        return
    games = when_online(lambda: todays_games(datetime.now(PRAGUE)))
    if games is None:
        return
    now = datetime.now(PRAGUE)
    if not games:
        log("no Extraliga games today - nothing to probe")
        return
    season = now.year if now.month >= 8 else now.year - 1
    end = max(g["start"] for g in games) + AFTER_START
    log("probing " + ", ".join(f'{g["game"]} {g["start"]:%H:%M}' for g in games) + f" until {end:%H:%M}")
    seen, movers = {}, {}
    try:  # paper picks from line changes (nhlmodel/elhpaper.py); the probe runs on without them
        from . import elhpaper
        elhpaper.settle(log=log)
        model = elhpaper.Model(now.date() - timedelta(days=1), log=log)
    except Exception as e:
        log(f"elh paper model unavailable: {e}")
        model = None
    bt = Betano(log=log)
    last_bt = 0.0
    while datetime.now(PRAGUE) < end:
        now = datetime.now(PRAGUE)
        for g in games:
            if now > g["start"] + AFTER_START:
                continue
            try:
                st, lm, n, sig, ros = lineup_state(season, g["oid"])
            except Exception as e:
                log(f'{g["game"]} lineup check failed: {e}')
                continue
            state = (st, n, sig)
            if seen.get(g["oid"]) != state:
                mins = round((g["start"] - now).total_seconds() / 60)
                append(LINEUPS, ["ts", "game", "faceoff", "min_before", "http", "last_modified", "slots", "sig"],
                       [f"{now:%Y-%m-%d %H:%M:%S}", g["game"], f'{g["start"]:%H:%M}', mins, st, lm, n, sig])
                what = "not published" if st == 404 else f"published, {n} slots" if g["oid"] not in seen or seen[g["oid"]][0] != 200 else f"changed, {n} slots"
                log(f'{g["game"]}: lineup {what} ({mins} min before faceoff, Last-Modified {lm or "-"})')
                seen[g["oid"]] = state
                if st == 200 and model and ros and ros.get("rosters"):
                    home, away = g["game"].split("-")
                    movers[g["oid"]] = (model.movers(home, ros["rosters"].get("home"))
                                        + model.movers(away, ros["rosters"].get("guest")))
                    log(f'{g["game"]}: {len(movers[g["oid"]])} players changed line since their last game '
                        f'({sum(bool(p.get("attended")) for r in ros["rosters"].values() for p in (r or {}).values())}'
                        ' marked attended)')
                    last_bt = 0.0  # read Betano now, not in up to 10 minutes
            if ("c", g["hid"]) not in seen:
                try:
                    w, com = commentary_lineup(season, g["hid"])
                except Exception as e:
                    log(f'{g["game"]} commentary check failed: {e}')
                    w = com = None
                if w:
                    seen[("c", g["hid"])] = w
                    mins = round((g["start"] - now).total_seconds() / 60)
                    append(LINEUPS, ["ts", "game", "faceoff", "min_before", "http", "last_modified", "slots", "sig"],
                           [f"{now:%Y-%m-%d %H:%M:%S}", g["game"], f'{g["start"]:%H:%M}', mins, "commentary", w, "", ""])
                    log(f'{g["game"]}: commentary posted lineups at {w[11:16]} (seen {mins} min before faceoff)')
                    if model and g["oid"] not in movers:  # the lineup file isn't out (or never comes): use the text
                        home, away = g["game"].split("-")
                        x, miss = elhtext.rosters(com, home, away)
                        if x:
                            movers[g["oid"]] = model.movers(home, x["home"]) + model.movers(away, x["guest"])
                            last_bt = 0.0
                            log(f'{g["game"]}: {len(movers[g["oid"]])} players changed line since their last game '
                                f'(from the text{"; not matched: " + ", ".join(miss) if miss else ""})')
                        else:
                            log(f'{g["game"]}: lineup text not usable - {"; ".join(miss)}')
        if not bt.blocked and time.monotonic() - last_bt >= BETANO_EVERY:
            last_bt = time.monotonic()
            got = betano_round(bt, now, games)
            for g in games:
                if movers.get(g["oid"]) and now < g["start"]:
                    slug = elhpaper.slug_for(g, got)
                    if slug:
                        elhpaper.check(g, movers[g["oid"]], slug, got[slug], now, log=log)
        time.sleep(LINEUP_EVERY)
    log("all games started - probe done")


if __name__ == "__main__":
    main()
