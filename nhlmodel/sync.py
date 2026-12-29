"""Two machines, one tip list: the laptop watches; the server (backup) takes over when it goes silent.

Everything goes through betken.cz's database (schema `hockey`):
- beat:  when each machine last showed it is working. The laptop beats every 4 minutes; after
  STALE minutes of silence `py -m nhlmodel backup` on the server starts watching, and it stops
  as soon as the laptop is back.
- sync:  the files the other machine needs to carry on - reported lines, saved prices (without the
  copied page text), the tip list, voided tips, the pre-news prices. Files are merged, never removed.
- claim: one row per tip. A tip is logged only by the machine that claimed it, so the same tip can
  not be logged (or sent to Telegram) twice, even in the minutes when both are awake.
- base:  the processed games the model is fitted on, one archive, for the server's first start.

If the database can't be reached the laptop carries on alone, as before; the backup logs nothing,
because it can't know what the laptop did. Off until enable() is called (watcher, paste, backup),
so tests and one-off commands never touch it.
"""
import csv
import hashlib
import io
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from . import config
from .api import DATA, PROCESSED

ROLE = os.environ.get("HOKEJ_ROLE", "laptop")  # laptop | backup
PEER = "laptop" if ROLE == "backup" else "backup"
S = os.environ.get("HOKEJ_SYNC_SCHEMA", "hockey")
STATE = DATA / "sync_state.json"
STALE = 15  # minutes without a beat before the backup takes over
BEAT_EVERY = 240  # seconds
STUCK_AFTER = 30 * 60  # no progress for this long: stop beating, so the backup takes over
KEEP_DAYS = 3  # days of lines, prices and market rows that are shared

DDL = f"""
CREATE SCHEMA IF NOT EXISTS {S};
CREATE TABLE IF NOT EXISTS {S}.beat (host text PRIMARY KEY, at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS {S}.sync (path text PRIMARY KEY, body text NOT NULL, host text NOT NULL,
                                     updated timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS {S}.claim (key text PRIMARY KEY, host text NOT NULL, at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS {S}.base (id int PRIMARY KEY, body bytea NOT NULL, at timestamptz NOT NULL);
"""

_on = False
_log = print
_lock = threading.RLock()
_progress = time.monotonic()
_last_round = None  # wall clock of the last round: a gap means the PC slept
_peer_seen = False  # the other machine worked recently: pull every round


def enable(log=print):
    """Turn sharing on for this process. False when there is no database to share through."""
    global _on, _log
    _log = log
    try:
        with _connect() as c:
            c.execute(DDL)
        _on = True
    except Exception as e:
        _on = False
        log(f"sharing with the backup is off: {_why(e)}")
    return _on


def _why(e):
    return f"{e.__class__.__name__}: {str(e).splitlines()[0][:150] if str(e) else ''}"


def _connect():
    import psycopg
    url = config.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL not found")
    return psycopg.connect(url, connect_timeout=15)


def progress():
    """Called wherever the watcher gets something done; a stuck watcher stops beating."""
    global _progress
    _progress = time.monotonic()


# ---------------- who is awake ----------------
def beat():
    """Record that this machine works; returns the other one's silence in minutes (None = never seen)."""
    global _peer_seen
    with _connect() as c:
        c.execute(f"INSERT INTO {S}.beat VALUES (%s, now()) ON CONFLICT (host) DO UPDATE SET at = now()", [ROLE])
        age = _age(c, PEER)
    _peer_seen = _peer_seen or (age is not None and age < 20)
    return age


def _age(c, host):
    r = c.execute(f"SELECT extract(epoch FROM now() - at) / 60 FROM {S}.beat WHERE host = %s", [host]).fetchone()
    return float(r[0]) if r else None


def peer_age():
    with _connect() as c:
        return _age(c, PEER)


def start_beating():
    def loop():
        while True:
            if time.monotonic() - _progress < STUCK_AFTER:
                try:
                    beat()
                except Exception:
                    pass  # no network: the next one will do
            time.sleep(BEAT_EVERY)
    threading.Thread(target=loop, daemon=True, name="beat").start()


# ---------------- one tip, one machine ----------------
def claim(keys):
    """The keys this machine may log. Database down: the laptop may log all, the backup none."""
    if not _on or not keys:
        return set(keys)
    try:
        ok = set()
        with _connect() as c:
            for k in keys:
                if c.execute(f"INSERT INTO {S}.claim VALUES (%s, %s, now()) ON CONFLICT (key) DO UPDATE "
                             f"SET at = now() WHERE {S}.claim.host = EXCLUDED.host RETURNING key",
                             [k, ROLE]).fetchone():
                    ok.add(k)
        return ok
    except Exception as e:
        _log(f"   tip claim failed ({_why(e)}) - " + ("logging anyway" if ROLE == "laptop" else "not logged"))
        return set(keys) if ROLE == "laptop" else set()


# ---------------- files ----------------
def _state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"sent": {}, "cursor": None}


def _save_state(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    tmp.replace(STATE)


def _sha(body):
    return hashlib.sha1(body.encode("utf-8")).hexdigest()


def _read(p):
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


def _csv_text(fields, rows):
    f = io.StringIO()
    w = csv.DictWriter(f, fields, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return f.getvalue()


def _outgoing(st):
    """{path: body} of everything this machine shares now."""
    out = {}
    first = (datetime.now() - timedelta(days=KEEP_DAYS)).date().isoformat()
    for kind in ("lines", "odds"):
        for d in (DATA / kind).glob("20*"):
            if d.name < first:
                continue
            for p in d.glob("*.json"):
                path = f"{kind}/{d.name}/{p.name}"
                if kind == "odds":
                    if path in st["sent"]:  # a saved price file never changes
                        continue
                    try:
                        js = json.loads(p.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    js["raw"] = None
                    out[path] = json.dumps(js, ensure_ascii=False)
                elif (body := _read(p)):
                    out[path] = body
    for name in ("paper_bets.csv", "paper_void.csv", "team_goals.csv"):
        if (body := _read(DATA / name)):
            out[f"csv/{name}/{ROLE}"] = body
    if (body := _read(DATA / "odds" / "links.json")):
        out[f"links/{ROLE}"] = body
    mm = DATA / "model_market.csv"
    if mm.exists():
        cut, by = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat(), {}
        with open(mm, encoding="utf-8", newline="") as f:
            rd = csv.DictReader(f)
            for r in rd:
                if r["logged_at"] >= cut:
                    by.setdefault(r["event_id"], []).append(r)
        for ev, rows in by.items():
            out[f"market/{ev}/{ROLE}"] = _csv_text(rd.fieldnames, rows)
    return out


def push():
    """Send what changed since the last push. Returns the number of files sent."""
    with _lock:
        st = _state()
        todo = {p: b for p, b in _outgoing(st).items() if st["sent"].get(p) != _sha(b)}
        if not todo:
            return 0
        with _connect() as c, c.cursor() as cur:
            cur.executemany(
                f"INSERT INTO {S}.sync VALUES (%s, %s, %s, clock_timestamp()) ON CONFLICT (path) DO UPDATE "
                f"SET body = EXCLUDED.body, host = EXCLUDED.host, updated = EXCLUDED.updated "
                # the newer lineup report wins, whoever saw it
                f"WHERE CASE WHEN {S}.sync.path LIKE 'lines/%%' THEN "
                f"COALESCE({S}.sync.body::json->>'updated', '') <= COALESCE(EXCLUDED.body::json->>'updated', '') "
                f"ELSE true END",
                [(p, b, ROLE) for p, b in todo.items()])
            c.execute(f"DELETE FROM {S}.sync WHERE updated < now() - interval '30 days' "
                      f"AND split_part(path, '/', 1) IN ('lines', 'odds', 'market')")
        st["sent"].update({p: _sha(b) for p, b in todo.items()})
        old = (datetime.now() - timedelta(days=KEEP_DAYS + 5)).date().isoformat()
        st["sent"] = {p: h for p, h in st["sent"].items()
                      if p.split("/")[0] not in ("lines", "odds") or p.split("/")[1] >= old}
        _save_state(st)
        return len(todo)


def pull():
    """Merge what the other machine sent. Returns the teams whose reported lines changed here."""
    with _lock:
        st, teams = _state(), set()
        with _connect() as c:
            rows = c.execute(f"SELECT path, body, updated FROM {S}.sync WHERE host <> %s AND (%s::timestamptz IS NULL "
                             f"OR updated > %s::timestamptz - interval '10 minutes') ORDER BY updated",
                             [ROLE, st["cursor"], st["cursor"]]).fetchall()
        for path, body, updated in rows:
            kind, _, rest = path.partition("/")
            if kind == "lines":
                if _merge_lines(DATA / path, body):
                    teams.add(path.rsplit("/", 1)[-1][:-5])
                    st["sent"][path] = _sha(_read(DATA / path))
            elif kind == "odds":
                p = DATA / path
                if not p.exists():
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(body, encoding="utf-8")
                st["sent"][path] = "theirs"
            elif kind == "csv":
                _merge_csv(rest.split("/")[0], body)
            elif kind == "market":
                _merge_csv("model_market.csv", body)
            elif kind == "links":
                _merge_links(body)
            st["cursor"] = updated.isoformat()
        if rows:
            _save_state(st)
        return teams


def _merge_lines(p, body):
    new = json.loads(body)
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = None
    if old and (old.get("updated") or "") >= (new.get("updated") or ""):
        return False
    firsts = [x["first"] for x in (old, new) if x and x.get("first")]
    new["first"] = min(firsts) if firsts else None
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(new), encoding="utf-8")
    return True


CSV_KEY = {"paper_bets.csv": ("logged_at", "event_id", "player_id", "side", "point"),
           "model_market.csv": ("logged_at", "event_id", "player_id", "point", "book"),
           "team_goals.csv": ("day", "team", "logged")}  # others: the whole row


def _merge_csv(name, body):
    """Append the rows this machine doesn't have. Nothing is ever changed or removed."""
    from . import edges, watch
    lock = {"paper_bets.csv": edges._paper_lock, "model_market.csv": watch._mm_lock}.get(name, _lock)
    theirs = csv.DictReader(io.StringIO(body))
    p, key = DATA / name, CSV_KEY.get(name)
    with lock:
        fields, have = theirs.fieldnames, set()
        k = lambda r: tuple(r.get(x) or "" for x in (key or fields))  # noqa: E731
        if p.exists():
            with open(p, encoding="utf-8", newline="") as f:
                rd = csv.DictReader(f)
                fields = rd.fieldnames or fields
                have = {k(r) for r in rd}
        new = [r for r in theirs if k(r) not in have]
        if not new:
            return
        head = not p.exists()
        with open(p, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fields, extrasaction="ignore")
            if head:
                w.writeheader()
            w.writerows(new)


def _merge_links(body):
    p = DATA / "odds" / "links.json"
    new, old = json.loads(body), json.loads(_read(p) or "{}")
    for k, e in new.items():
        if k not in old or old[k]["at"] < e["at"]:
            old[k] = e
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(old, indent=0), encoding="utf-8")


# ---------------- hooks in the watcher ----------------
def round_start(w):
    """Before a round of team checks: take over what the other machine saw, if it was working."""
    global _last_round, _peer_seen
    progress()
    if not _on:
        return
    now = time.time()
    slept = _last_round is None or now - _last_round > 10 * 60
    _last_round = now
    if ROLE == "backup" or (not slept and not _peer_seen):
        return
    try:
        for t in pull():
            w.latest.pop(t, None)
        _peer_seen = False
    except Exception as e:
        _log(f"[{datetime.now():%H:%M:%S}] could not read the backup's work: {_why(e)}")


def catch_up():
    """At the start of a day: the tips, prices and lines the other machine saved. Never raises."""
    progress()
    if _on:
        try:
            pull()
        except Exception as e:
            _log(f"could not read the backup's work: {_why(e)}")


def share():
    """Send changes; never raises."""
    if not _on:
        return
    try:
        push()
    except Exception as e:
        _log(f"[{datetime.now():%H:%M:%S}] could not share with the backup: {_why(e)}")


# ---------------- the server's first start ----------------
def send_base(log=print):
    """Pack the processed games + goalie table into the database."""
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as t:
        t.add(PROCESSED, "processed")
        t.add(DATA / "goalies.json", "goalies.json")
    with _connect() as c:
        c.execute(DDL)
        c.execute(f"INSERT INTO {S}.base VALUES (1, %s, now()) ON CONFLICT (id) DO UPDATE "
                  f"SET body = EXCLUDED.body, at = now()", [buf.getvalue()])
    log(f"base data sent: {len(buf.getvalue()) / 1e6:.1f} MB")


def ensure_base(log=print):
    """Unpack the base data when this machine has no processed games. False when there is none."""
    import tarfile
    if sum(1 for _ in PROCESSED.glob("*.json")) > 500:
        return True
    with _connect() as c:
        r = c.execute(f"SELECT body FROM {S}.base WHERE id = 1").fetchone()
    if not r:
        log("no base data in the database yet (py -m nhlmodel share-base on the laptop)")
        return False
    DATA.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(bytes(r[0])), mode="r:xz") as t:
        t.extractall(DATA, filter="data")
    log(f"base data unpacked: {sum(1 for _ in PROCESSED.glob('*.json'))} games")
    return True


def send_log(text, name=ROLE):
    """The server's last log lines, readable from the laptop (there is no other way to see them)."""
    try:
        with _connect() as c:
            c.execute(f"INSERT INTO {S}.sync VALUES ('log/' || %s, %s, %s, clock_timestamp()) ON CONFLICT (path) "
                      f"DO UPDATE SET body = EXCLUDED.body, updated = EXCLUDED.updated", [name, text[-12000:], ROLE])
    except Exception:
        pass
