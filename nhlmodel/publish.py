"""Mirror the paper picks into betken.cz's database (hockey.tip), which the Hockey page reads.

data/paper_bets.csv stays the record; this re-settles it (settle.settle) and upserts every pick,
so it is safe to run again and again. The 'placed' flag is never touched here.
Runs after the watcher logs a pick, after `paste`, after the daily settlement and with
`py -m nhlmodel publish`.
"""
from datetime import datetime, timedelta, timezone

from . import books, config, settle, sync

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS hockey;
CREATE TABLE IF NOT EXISTS hockey.tip (
    key           text PRIMARY KEY,        -- event id | player id | side | line
    event_id      text NOT NULL,           -- nhl-<game id> (or an Odds API event id)
    created       timestamptz NOT NULL,    -- when the pick was logged
    kickoff       timestamptz NOT NULL,
    team          text NOT NULL,           -- player's team, NHL code
    opp           text NOT NULL,
    player        text NOT NULL,
    player_id     bigint,
    side          text NOT NULL,           -- over | under
    line          numeric NOT NULL,        -- 0.5 = 1+ point, 1.5 = 2+ points
    book          text NOT NULL,           -- fortuna | sazka | betano
    price         numeric NOT NULL,
    p_model       numeric,                 -- model chance the bet wins
    p_market      numeric,                 -- book's no-vig chance, when both sides were quoted
    ev            numeric,                 -- p_model * price - 1 when logged
    reason        text,                    -- the line change behind the pick
    status        text NOT NULL DEFAULT 'open',   -- open | settled | void
    pts           integer,                 -- player's points incl. overtime
    won           boolean,
    pnl           numeric,                 -- 1 unit staked
    close_price   numeric,                 -- same book, last price before faceoff
    clv           numeric,                 -- price / close_price - 1
    close_p       numeric,                 -- no-vig closing chance (two-sided books)
    ev_close      numeric,                 -- price * close_p - 1
    settled_at    timestamptz,
    placed        boolean NOT NULL DEFAULT false
);
ALTER TABLE hockey.tip ADD COLUMN IF NOT EXISTS stake integer;  -- 0-10 rating, 10 = 1 unit
ALTER TABLE hockey.tip ADD COLUMN IF NOT EXISTS placed_at timestamptz;  -- set by betken.cz's tick
ALTER TABLE hockey.tip ADD COLUMN IF NOT EXISTS url text;  -- the match (or NHL) page on the book
"""

COLS = ["key", "event_id", "created", "kickoff", "team", "opp", "player", "player_id", "side", "line", "book",
        "price", "p_model", "p_market", "ev", "reason", "status", "pts", "won", "pnl", "close_price", "clv",
        "close_p", "ev_close", "stake", "url"]


def _num(v):
    return None if v in ("", None) else float(v)


def _row(r):
    created = settle._local_ts(r["logged_at"])
    status = r["status"] if r["status"] in ("void",) else ("settled" if r["status"] in ("win", "loss") else "open")
    return {
        "key": r.get("key") or f"{r['event_id']}|{r['player_id']}|{r['side']}|{r['point']}",
        "event_id": r["event_id"], "created": created, "kickoff": settle._ts(r["commence"]),
        "team": r["team"], "opp": r["opp"], "player": r["player"],
        "player_id": int(r["player_id"]) if r["player_id"] else None,
        "side": r["side"], "line": float(r["point"]), "book": r["book"], "price": float(r["price"]),
        "p_model": _num(r["model_p"]), "p_market": _num(r["market_p"]), "ev": _num(r["ev"]),
        "reason": r.get("reason") or None, "status": status,
        "pts": int(r["pts"]) if r["pts"] not in ("", None) else None,
        "won": {"win": True, "loss": False}.get(r["status"]),
        "pnl": _num(r["profit"]) if status == "settled" else None,
        "close_price": _num(r["close_price"]), "clv": _num(r["clv"]),
        "close_p": _num(r["close_p_novig"]), "ev_close": _num(r["ev_at_close"]),
        "stake": int(r["stake"]) if r.get("stake") not in ("", None) else None,
        "url": _url(r),
    }


def _url(r):
    """Book link, looked up only before faceoff; afterwards the stored one is kept (see push)."""
    try:
        if status_open(r) and datetime.fromisoformat(r["commence"].replace("Z", "+00:00")) > datetime.now(timezone.utc):
            return books.match_link(r["book"], r["team"], r["opp"])
    except ValueError:
        pass
    return None


def status_open(r):
    return r["status"] not in ("win", "loss", "void")


def push(rows=None, log=print):
    """Upsert all paper picks. Returns the number pushed, or None when the database is unavailable."""
    url = config.get("DATABASE_URL")
    if not url:
        log("publish: DATABASE_URL not found - skipped")
        return None
    try:
        import psycopg
    except ImportError:
        log("publish: psycopg not installed (py -m pip install \"psycopg[binary]\") - skipped")
        return None
    rows = settle.settle(log) if rows is None else rows
    if sync.ROLE == "backup":  # it has only the last days' prices: older tips would lose their closing price
        cut = datetime.now(timezone.utc) - timedelta(days=sync.KEEP_DAYS)
        rows = [r for r in rows if settle._ts(r["commence"]) > cut]
    data = [_row(r) for r in rows]
    upd = ", ".join(f"{c} = EXCLUDED.{c}" for c in COLS[1:] if c not in ("created", "url"))
    upd += ", url = COALESCE(EXCLUDED.url, hockey.tip.url)"
    with psycopg.connect(url, connect_timeout=20) as conn, conn.cursor() as cur:
        cur.execute(SCHEMA)
        for d in data:
            cur.execute(f"INSERT INTO hockey.tip ({', '.join(COLS)}) VALUES ({', '.join(['%s'] * len(COLS))}) "
                        f"ON CONFLICT (key) DO UPDATE SET {upd}, "
                        f"settled_at = CASE WHEN EXCLUDED.status <> 'open' "
                        f"THEN COALESCE(hockey.tip.settled_at, now()) END",
                        [d[c] for c in COLS])
        cur.execute("SELECT count(*), count(*) FILTER (WHERE status <> 'open') FROM hockey.tip")
        total, closed = cur.fetchone()
    log(f"publish: hockey.tip has {total} picks, {closed} settled or void")
    return len(data)


def safe_push(log=print):
    """push() that never raises - for the watcher."""
    try:
        return push(log=log)
    except Exception as e:
        log(f"publish failed: {e.__class__.__name__}: {str(e)[:200]}")
        return None
