"""The live box read on betken.cz's server instead of the laptop:  python -m nhlmodel live-server   (HOKEJ_ROLE=backup)

Cron starts it (posession/deploy/run_hokej_live.sh); it runs until it is stopped and starts itself anew when its code
changes. The laptop then reads only the leagues the server cannot, and all of them when the server falls silent
(pulllive.Share). A site that refuses the server is left alone for the day, never worked around.

check(): can the server read every source?   Run once by the backup after a new CHECK, answer in hockey.sync, path log/live.
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import api, pullfeeds, pullgames, pulllive

CHECK = 1  # raise it to have the server test the sources once more
CODE = [Path(__file__).with_name(f"{n}.py") for n in ("api", "config", "liveserver", "pullfeeds", "pullgames", "pulllive", "pulls")]


_asked = [0.0]


def week():
    """The NHL's games of the week, as the laptop's watcher leaves them for the live box."""
    now = time.time()
    if now - _asked[0] > 3600 and (not api.WEEK.exists() or now - api.WEEK.stat().st_mtime > 6 * 3600):
        _asked[0] = now  # after a failure again in an hour
        api.DATA.mkdir(parents=True, exist_ok=True)
        api.schedule(datetime.now(ZoneInfo("America/New_York")).date())


def _check(lg):
    """One league: its fixtures, then the page of one game of the last days, read the way the live box does."""
    t, now, said = time.time(), datetime.now(pullgames.PRAGUE), []
    try:
        if lg == "nh":
            week()
        season = pullgames._season(now)
        said.append(f"{len(list(pullgames.READ[lg](season, [now.date()])))} fixtures")
        game = None
        if lg == "ah":
            i = pulllive.ah_first(season)
            game = next(((i + k, "", "", "", {}, [pullfeeds.ah_url(i + k)]) for k in range(1, 6)), None)
        for back in range(8) if not game else ():
            started = [g for g in pulllive.GAMES[lg](season, now.date() - timedelta(back)) if g[1] < now - timedelta(minutes=10)]
            if started:
                game = max(started, key=lambda g: g[1])
                break
        if not game and lg == "nh":  # the week starts today: a page of a game to come answers as well
            game = next(iter(pulllive.GAMES[lg](season, now.date())), None)
        if not game:
            return f"{lg}: list ok, no game to try ({', '.join(said)}, {time.time() - t:.0f} s)"
        raw = [pullfeeds.fetch(u) for u in game[5]]
        s = pulllive.NOW[lg](raw, {"id": str(game[0]), "season": season, "extra": game[4]})
        said.append(f"game {game[0]} {sum(len(x or '') for x in raw) // 1000} kB, "
                    + (f"{s['phase']} {s.get('h', '?')}:{s.get('a', '?')}" if s else "not started"))
        return f"{lg}: ok ({', '.join(said)}, {time.time() - t:.0f} s)"
    except Exception as e:
        return f"{lg}: FAILED {e.__class__.__name__}: {str(e)[:150]} (after: {', '.join(said) or 'nothing'}, {time.time() - t:.0f} s)"


def check(log=print):
    pullfeeds.ROOT.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(7) as ex:
        out = [f"live sources {datetime.now():%Y-%m-%d %H:%M}", *ex.map(_check, pulllive.GAMES)]
    log("\n".join(out))
    return "\n".join(out)


def main(log=print):
    pullfeeds.ROOT.mkdir(parents=True, exist_ok=True)
    was = [p.stat().st_mtime for p in CODE]

    class Changed:
        """Asked between two rounds: is there newer code? Also keeps the NHL week fresh."""
        @staticmethod
        def is_set():
            try:
                week()
            except Exception as e:
                log(f"NHL week: {e!r}"[:200])
            return [p.stat().st_mtime for p in CODE] != was

    pulllive.run(publish=True, log=lambda m: log(f"[{datetime.now():%d.%m. %H:%M}] {m}"), stop=Changed, host="server")
    log(f"[{datetime.now():%d.%m. %H:%M}] new code, starting again")
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, "-m", "nhlmodel", "live-server"])
