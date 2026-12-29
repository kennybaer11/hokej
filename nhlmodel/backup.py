"""The server's side: `python -m nhlmodel backup`, started by cron every 5 minutes (HOKEJ_ROLE=backup).

Most runs end within a second: no game in the next hours, or the laptop is alive. When the laptop
has been silent for sync.STALE minutes it watches the rest of the night itself - line news and
Fortuna's prices, no Betano (it refuses the server) - and hands back when the laptop returns.
Finished tips are settled here only while the laptop is silent.
"""
import json
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from . import liveserver, sync
from .api import DATA

AHEAD = timedelta(hours=14)  # start this long before the first faceoff at the earliest: morning prices
STATE = DATA / "backup_state.json"


def _load():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _starts(st):
    """Today's faceoff times (NHL date), asked once a day."""
    from .watch import nhl_today, todays_games
    day = nhl_today()
    if st.get("day") != day:
        st.update(day=day, starts=[g["start"] for g in todays_games(day)])
    return [datetime.fromisoformat(s.replace("Z", "+00:00")) for s in st["starts"]]


def _tips_due(c):
    return c.execute("SELECT count(*) FROM hockey.tip WHERE status = 'open' "
                     "AND kickoff < now() - interval '4 hours'").fetchone()[0]


def main(log=print):
    DATA.mkdir(parents=True, exist_ok=True)
    st, now = _load(), datetime.now(timezone.utc)
    try:
        if st.get("live_check") != liveserver.CHECK:  # once: can this machine read the sources of the live box?
            st["live_check"] = liveserver.CHECK
            if sync.enable(log):
                sync.send_log(liveserver.check(log), "live")
        games = any(now < s <= now + AHEAD for s in _starts(st)) and st.get("fortuna_blocked") != st["day"]
        settle = time.time() - st.get("settle_checked", 0) > 3600
        if not games and not settle:
            return
        age = sync.peer_age() if sync.enable(log) else None
        if settle:
            st["settle_checked"] = time.time()
        if age is not None and not st.get("ready"):
            st["ready"] = _self_check(log)
        if age is None or age < sync.STALE:  # never seen: not set up yet, so don't guess
            return
        due = False
        if settle:
            with sync._connect() as c:
                due = bool(_tips_due(c))
        if games or due:
            _take_over(st, games, due, age, log)
    finally:
        STATE.write_text(json.dumps(st), encoding="utf-8")


def _self_check(log):
    """Once, right after installation: is everything here for the first night? The answer goes to
    the database (sync path log/backup), the only place it can be read from the laptop."""
    from . import books, ingest
    from .model import Model
    out, ok, f = [f"self-check {datetime.now():%Y-%m-%d %H:%M}"], False, None
    try:
        if sync.ensure_base(out.append):
            t = time.monotonic()
            Model(ingest.load_games())
            out.append(f"model fitted in {time.monotonic() - t:.0f} s")
            f = books.Fortuna(log=out.append)
            url = f.LIST
            page = f._ctx.new_page()
            f._goto(page, url)
            page.wait_for_timeout(8000)
            n = page.evaluate("() => document.querySelectorAll('a[href^=\"/sazeni/hokej/\"]').length")
            out.append(f"Fortuna: page open, {n} hockey links")
            ok = n > 0
    except Exception as e:
        out.append(f"error: {e!r}"[:600])
    finally:
        if f:
            f.close()
    out.append("ready" if ok else "not ready - tried again in an hour")
    log("\n".join(out))
    sync.send_log("\n".join(out))
    return ok


def _take_over(st, games, due, age, log):
    from . import edges, publish, settle, watch
    tail = deque(maxlen=250)

    def say(msg=""):
        tail.append(str(msg))
        log(msg)

    say(f"\n===== {datetime.now():%Y-%m-%d %H:%M} laptop silent for {age:.0f} min: "
        + ("watching" if games else "settling") + " =====")
    w = None
    try:
        if not sync.ensure_base(say):
            return
        sync.beat()
        sync.pull()
        if not settle.RESULTS.exists():
            settle.settle()  # first start: the laptop's settled tips are no news (and they set the stake)
        watch.settle_due(watch._already_settled(), say)
        if due:  # also when the games were already on file here, which settle_due takes for done
            publish.safe_push(log=say)
        if not games:
            return
        w = watch.Watcher(min_ev=edges.MIN_EV, betano=False, log=say)
        checked = [time.monotonic(), False]

        def laptop_back():
            if not checked[1] and time.monotonic() - checked[0] > 60:
                checked[0] = time.monotonic()
                try:
                    a = sync.beat()
                    checked[1] = a is not None and a < sync.STALE
                except Exception:
                    pass  # can't tell: keep watching; tips need the database anyway
                sync.send_log("\n".join(tail))
            return checked[1]

        w.run(stop=laptop_back)
        if w.fortuna_blocked():
            st["fortuna_blocked"] = st["day"]
        if checked[1]:
            say(f"[{datetime.now():%H:%M}] the laptop is back - handing over")
    except Exception as e:
        say(f"[{datetime.now():%H:%M:%S}] backup error: {e!r}")
    finally:
        if w:
            w.close()
        sync.share()
        sync.send_log("\n".join(tail))
