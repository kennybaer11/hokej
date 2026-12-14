"""Download completed regular-season games and store processed per-game stats."""
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

from . import api
from .process import process_game


def current_season(today=None):
    today = today or date.today()
    y = today.year if today.month >= 9 else today.year - 1
    return f"{y}{y + 1}"


def season_games(season):
    """[(game_id, date)] for completed regular-season games of `season` (e.g. '20262027')."""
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
                    out.append((g["id"], wk["date"]))
        day = sched.get("nextStartDate")
    return out


def _fetch_and_process(game_id):
    pbp = api.play_by_play(game_id)
    sh = api.shifts(game_id, pbp)
    g = process_game(pbp, sh)
    if g is None:
        return game_id, False
    path = api.PROCESSED / f"{game_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(g), encoding="utf-8")
    return game_id, True


def update(seasons, workers=4, log=print):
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


def load_games():
    games = [json.loads(p.read_text(encoding="utf-8")) for p in api.PROCESSED.glob("*.json")]
    games.sort(key=lambda g: (g["date"], g["game_id"]))
    return games
