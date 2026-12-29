"""Download completed regular-season games and store processed per-game stats.

A game is processed as soon as it is final, so that tips are settled the same night. The NHL's shift list is
often cut short at that time, so the shifts are read again SETTLED_H hours after the start and the game is
processed anew (reread, called before the model is fitted)."""
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime

from . import api
from .process import process_game

SETTLED_H = 6    # hours after the start; lists read 4+ hours after it were whole (Dec 2026)
RECENT_D = 3     # games this young are read again even when nothing looks missing
RETRY_H = 12     # a game still cut short is tried again after this long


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


def _fetch_and_process(game_id, shifts=api.shifts):
    pbp = api.play_by_play(game_id)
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


def reread(games, workers=4, log=print):
    """Read the shifts of games processed too early once more and process them anew. games: season_games()."""
    now, due = time.time(), []
    for gid, start in games:
        path, settled = api.PROCESSED / f"{gid}.json", start + SETTLED_H * 3600
        if now < settled or not path.exists():
            continue
        built = path.stat().st_mtime
        early = built < settled
        if (early and now - start < RECENT_D * 86400
                or (early or now - built > RETRY_H * 3600) and cut_short(json.loads(path.read_text(encoding="utf-8")))):
            due.append(gid)
    done = 0
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(_fetch_and_process, gid, api.shifts_again): gid for gid in due}
        for f in as_completed(futs):
            try:
                done += f.result()[1]
            except Exception as e:  # the old file stays; tried again next time
                log(f"  error: shifts of {futs[f]} again: {e}")
    if due:
        log(f"shifts read again: {done} of {len(due)} games")


def update(seasons, workers=4, log=print, again=True):
    """again=False: only the new games, for settling tips quickly."""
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
            reread(games, workers, log)


def load_games():
    games = [json.loads(p.read_text(encoding="utf-8")) for p in api.PROCESSED.glob("*.json")]
    games.sort(key=lambda g: (g["date"], g["game_id"]))
    return games
