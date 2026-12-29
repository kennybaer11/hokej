"""Download completed regular-season games and store processed per-game stats.

A game is processed as soon as it is final, so that tips are settled the same night. The NHL's shift list is
often cut short at that time, so the shifts are read again SETTLED_H hours after the start and the game is
processed anew (reread, called before the model is fitted). The goals and assists are read again then too, and daily
for RECENT_D days, because the NHL corrects some of them; what changed is returned, and settle.py logs the tips it changes."""
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime

from . import api
from .process import process_game

SETTLED_H = 6    # hours after the start; lists read 4+ hours after it were whole (Dec 2026)
RECENT_D = 3     # games this young are read again even when nothing looks missing
RETRY_H = 12     # a game still cut short, or a young one's goals and assists, are read again after this long


def current_season(today=None):
    today = today or date.today()
    y = today.year if today.month >= 9 else today.year - 1
    return f"{y}{y + 1}"


def season_games(season):
    """[(game_id, start time)] for completed regular-season games of `season` (e.g. '20262027')."""
    y = int(season[:4])
    first = api.schedule(f"{y}-10-01")
    day = first.get("regularSeasonStartDate", f"{y}-10-01")
    end = min(first.get("regularSeasonEndDate", f"{y + 1}-04-30"), date.today().isoformat())
    out, seen = [], set()
    while day and day <= end:
        sched = api.schedule(day)
        for wk in sched.get("gameWeek", []):
            for g in wk.get("games", []):
                if (g.get("gameType") == 2 and g.get("gameState") in ("OFF", "FINAL")
                        and str(g["id"]).startswith(season[:4]) and g["id"] not in seen):
                    seen.add(g["id"])
                    out.append((g["id"], datetime.fromisoformat(g["startTimeUTC"].replace("Z", "+00:00")).timestamp()))
        day = sched.get("nextStartDate")
    return out


def _fetch_and_process(game_id, shifts=api.shifts, pbp=None):
    pbp = pbp or api.play_by_play(game_id)
    g = process_game(pbp, shifts(game_id, pbp))
    if g is None:
        return game_id, False
    api.write_json(api.PROCESSED / f"{game_id}.json", g)
    return game_id, True


def cut_short(g):
    """True when a processed game lacks ice time: it ends before 60 minutes or has too few skaters on the ice.
    Whole games have 4.6 or more skaters a side on average."""
    total = lambda d: sum(d.get(k, 0) for k in ("ev_sec", "pp_sec", "sh_sec", "oth_sec"))
    length = total(g["teams"][g["home"]])
    return length < 3600 or sum(map(total, g["players"])) / length / 2 < 4.5


def _points(g):
    return {p["id"]: (p["name"], p["team"], p["g"], p["pts"]) for p in g["players"]}


def changed_points(old, new):
    """[text] of the players whose goals or points differ between two versions of a processed game."""
    a, b = _points(old), _points(new)
    out = []
    for i in sorted({*a, *b}):
        name, team, *_ = b.get(i) or a[i]
        was, now = (x[i][2:] if i in x else (0, 0) for x in (a, b))
        if was != now:
            out.append(f"{old['date']} {old['away']}@{old['home']} {name} ({team}): {was[0]} G {was[1]} P -> {now[0]} G {now[1]} P")
    return out


def _again(gid, with_shifts):
    path = api.PROCESSED / f"{gid}.json"
    old = json.loads(path.read_text(encoding="utf-8"))
    pbp = api.play_by_play_again(gid)
    good = _fetch_and_process(gid, api.shifts_again if with_shifts else api.shifts, pbp)[1]
    return good, changed_points(old, json.loads(path.read_text(encoding="utf-8")))


def reread(games, workers=4, log=print, everything=False):
    """Read games processed too early once more and process them anew; for some days the goals and assists daily.
    games: season_games(); everything: the goals and assists of all of them. Returns the changed points as text."""
    now, due, fixed = time.time(), {}, []
    for gid, start in games:
        path, settled = api.PROCESSED / f"{gid}.json", start + SETTLED_H * 3600
        if now < settled or not path.exists():
            continue
        built = path.stat().st_mtime
        early = built < settled
        if (early and now - start < RECENT_D * 86400
                or (early or now - built > RETRY_H * 3600) and cut_short(json.loads(path.read_text(encoding="utf-8")))):
            due[gid] = True
        elif everything or now - start < RECENT_D * 86400 and now - built > RETRY_H * 3600:
            due[gid] = False  # its shifts are whole
    done = 0
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(_again, gid, s): gid for gid, s in due.items()}
        for f in as_completed(futs):
            try:
                good, diff = f.result()
                done += good
                fixed += diff
            except Exception as e:  # the old file stays; tried again next time
                log(f"  error: {futs[f]} again: {e}")
    if due:
        log(f"read again: {done} of {len(due)} games, {sum(due.values())} with shifts, {len(fixed)} changes of points")
    return sorted(fixed)


def update(seasons, workers=4, log=print, again=True, everything=False):
    """again=False: only the new games, for settling tips quickly. Returns the points the NHL has changed (reread)."""
    fixed = []
    for season in seasons:
        games = season_games(season)
        todo = [gid for gid, _ in games if not (api.PROCESSED / f"{gid}.json").exists()]
        log(f"{season}: {len(games)} completed games, {len(todo)} to download")
        ok = missing = 0
        with ThreadPoolExecutor(workers) as ex:
            futs = [ex.submit(_fetch_and_process, gid) for gid in todo]
            for n, f in enumerate(as_completed(futs), 1):
                try:
                    _, good = f.result()
                    ok += good
                    missing += not good
                except Exception as e:  # keep going; the game is retried next update
                    missing += 1
                    log(f"  error: {e}")
                if n % 100 == 0:
                    log(f"  {n}/{len(todo)}")
        log(f"{season}: processed {ok}, skipped {missing} (no shift data yet / errors)")
        if again:
            fixed += reread(games, workers, log, everything)
    return fixed


def load_games():
    games = [json.loads(p.read_text(encoding="utf-8")) for p in api.PROCESSED.glob("*.json")]
    games.sort(key=lambda g: (g["date"], g["game_id"]))
    return games
