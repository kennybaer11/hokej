"""The daily update of the goalie-pull statistics on betken.cz's server:  python -m nhlmodel pulls-server   (HOKEJ_ROLE=backup)

Cron starts it in the morning, after the last NHL games (posession/deploy/run_hokej_pulls.sh), and twice more for the
leagues that failed. The laptop's watcher is the stand-in: when a league has not been read by HELP hours after the
start of the day, it does the whole update itself (pulls.start_daily).

Both machines share what they have read through one row of hockey.pull_share: the parsed games, the lists and the
coaches found (about 1 MB packed, not the saved pages), and when each league was last read. Files are merged game by
game and nothing is ever dropped, so the server never has to download a past season. On the server the laptop's version
of a game wins, because a change of the readers is applied there (`pulls --reparse --publish`); on the laptop its own.
Without that row the server does nothing. Its last output: hockey.sync, path log/pulls.
"""
import io
import json
import tarfile
import urllib.error
from datetime import datetime, timedelta

from . import config, pullfeeds, pulls, sync
from .pullcoach import _same
from .pullgames import PRAGUE

DAY, HELP = 7, 3  # a day of updates starts at 7:00 in Prague; the laptop helps out from 10:00
HOST = "server" if sync.ROLE == "backup" else "laptop"
KEYS = [*pullfeeds.LEAGUES, "sk"]
DDL = """
CREATE SCHEMA IF NOT EXISTS hockey;
CREATE TABLE IF NOT EXISTS hockey.pull_share ( -- one row, see nhlmodel/pullserver.py
    id int PRIMARY KEY, host text NOT NULL, at timestamptz NOT NULL DEFAULT now(), leagues jsonb NOT NULL, body bytea NOT NULL
);
"""


def _connect():
    import psycopg
    return psycopg.connect(config.get("DATABASE_URL"), connect_timeout=20)


def _files():
    return [p for p in sorted(pullfeeds.ROOT.glob("*.json")) if p.name[:3].rstrip("_") in KEYS or p.name == "coaches.json"]


def pack():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as t:
        for p in _files():
            t.add(p, p.name)
    return buf.getvalue()


def merge(name, mine, theirs, prefer_theirs):
    """One file of both machines as one. Nothing is dropped; where both have a game, one of them is preferred."""
    if mine is None:
        return theirs
    if name == "coaches.json":  # the day a coach was first seen is the better one
        out = {**theirs, **mine}
        for lg in {k for k in (*mine, *theirs) if k != "checked"}:
            out[lg] = {}
            for team in {**theirs.get(lg, {}), **mine.get(lg, {})}:
                rows = []
                for d, c in sorted(mine.get(lg, {}).get(team, []) + theirs.get(lg, {}).get(team, [])):
                    if not rows or not _same(rows[-1][1], c):
                        rows.append([d, c])
                out[lg][team] = rows
        return out
    a, b = (mine, theirs) if prefer_theirs else (theirs, mine)
    if isinstance(mine, list):
        return list({**{g["id"]: g for g in a}, **{g["id"]: g for g in b}}.values())
    return {**a, **b}


def unpack(body, prefer_theirs):
    pullfeeds.ROOT.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:xz") as t:
        for m in t.getmembers():
            if not m.isfile() or "/" in m.name or not m.name.endswith(".json"):
                continue
            theirs = json.loads(t.extractfile(m).read().decode("utf-8"))
            p = pullfeeds.ROOT / m.name
            mine = json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
            new = merge(m.name, mine, theirs, prefer_theirs)
            if new != mine:
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
                tmp.replace(p)


def adopt(log=print):
    """Take over what the other machine has read. False when nothing was ever shared."""
    with _connect() as c:
        c.execute(DDL)
        r = c.execute("SELECT host, at::text, body FROM hockey.pull_share WHERE id = 1").fetchone()
    if not r:
        return False
    if r[0] != HOST or not _files():
        unpack(bytes(r[2]), HOST == "server" and r[0] != HOST)
        log(f"share: took over the {r[0]}'s games of {r[1][:16]}")
    return True


def store(done, log=print):
    """Leave everything for the other machine; `done` are the leagues read just now."""
    body, now = pack(), f"{datetime.now(PRAGUE):%Y-%m-%dT%H:%M:%S%z}"
    with _connect() as c:
        c.execute(DDL)
        c.execute("INSERT INTO hockey.pull_share (id, host, leagues, body) VALUES (1, %s, %s::jsonb, %s) ON CONFLICT (id) DO UPDATE "
                  "SET host = EXCLUDED.host, at = now(), leagues = hockey.pull_share.leagues || EXCLUDED.leagues, body = EXCLUDED.body",
                  [HOST, json.dumps({lg: now for lg in done}), body])
    log(f"share: {len(done)} leagues read, {len(body) / 1e6:.1f} MB left for the other machine")


def day_start(now):
    t = now.replace(hour=DAY, minute=0, second=0, microsecond=0)
    return t if now >= t else t - timedelta(days=1)


def due(now=None):
    """The leagues not read since this morning, by either machine."""
    start = day_start(now or datetime.now(PRAGUE))
    with _connect() as c:
        c.execute(DDL)
        r = c.execute("SELECT leagues FROM hockey.pull_share WHERE id = 1").fetchone()
    at = r[0] if r else {}
    return [lg for lg in KEYS if lg not in at or datetime.fromisoformat(at[lg]) < start]


def laptop_due(now=None):
    """Is it the laptop's turn? Not before the server had its time, and not for sites that have refused it today."""
    now = now or datetime.now(PRAGUE)
    return now >= day_start(now) + timedelta(hours=HELP) and bool(set(due(now)) - left_alone(now))


def refused(e):
    return isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 429)


def left_alone(now, failed=None):
    """The leagues whose sites have refused this machine today ("2026-12-30 cz"), the refusals in `failed` added."""
    f, day = pullfeeds.ROOT / "refused.txt", f"{day_start(now):%Y-%m-%d}"
    no = {x.split()[1] for x in (f.read_text().splitlines() if f.exists() else []) if x.startswith(day)}
    if new := {lg for lg, e in (failed or {}).items() if refused(e)} - no:
        no |= new
        f.write_text("".join(f"{day} {lg}\n" for lg in sorted(no)))
    return no


def main(log=print):
    now, lines = datetime.now(PRAGUE), []

    def say(m=""):
        lines.append(str(m))
        log(m)

    no = left_alone(now)
    todo = [lg for lg in due(now) if lg not in no]
    if not todo:
        return
    say(f"===== {now:%Y-%m-%d %H:%M} reading {', '.join(todo)} =====")
    try:
        if not adopt(say):
            return say("no games in the database yet: the laptop has to publish once")
        failed = {}
        pulls.run(fetch=todo, publish=True, log=say, failed=failed)
        no = left_alone(now, failed)
        say(f"===== {datetime.now(PRAGUE):%H:%M} done"
            + (f", failed: {', '.join(failed)}" + (f" (refused: {', '.join(sorted(no))})" if no else "") if failed else ", all read") + " =====")
    except Exception as e:
        say(f"error: {e!r}"[:600])
        raise
    finally:
        sync.send_log("\n".join(lines), "pulls")
