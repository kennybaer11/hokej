"""Step 4: settle paper picks and measure closing line value (CLV).

For every row in data/paper_bets.csv:
  - result: player's points in the game, from the processed NHL data (includes overtime, like the
    Czech books' 'včetně prodloužení' markets). Player didn't play -> void (books refund).
  - closing price: the same book's last saved price before faceoff that was taken after the pick
    (watcher 'closing' snapshot, or a later `paste`). CLV = pick price / closing price - 1.
    If the closing market quotes both sides, the no-vig closing probability also gives
    'EV at close' = pick price x p_close - 1, the best single estimate of a pick's true edge.
Flat 1-unit stakes. Output: data/paper_results.csv and a printed summary.
When the NHL corrects a goal or assist later (ingest.reread), a settled pick follows; every such change is kept with the
old result in data/tip_corrections.csv. A bookmaker may well leave its own settlement as it was.
"""
import csv
import json
import math
import unicodedata
from datetime import datetime, timedelta

from .api import DATA, PROCESSED
from .odds import offers as odds_api_offers

PAPER = DATA / "paper_bets.csv"
RESULTS = DATA / "paper_results.csv"
CORRECTED = DATA / "tip_corrections.csv"
VOIDED = DATA / "paper_void.csv"  # picks withdrawn by hand (a rule bug let them through): event_id, player_id, side, point, why


def _voided():
    """Withdrawn picks as (event_id, player_id, side, point, logged_at). logged_at names the one
    logged row the void is for, so the same line can be picked again later from real news
    (20 Dec 2026: a morning void blocked Burakovsky's pick from the 13:40 Senators lineup)."""
    if not VOIDED.exists():
        return set()
    with open(VOIDED, encoding="utf-8", newline="") as f:
        return {(x["event_id"], str(x["player_id"]), x["side"], float(x["point"]), x.get("logged_at") or "")
                for x in csv.DictReader(f)}


def is_voided(r, voided=None):
    voided = _voided() if voided is None else voided
    k = (r["event_id"], str(r["player_id"]), r["side"], float(r["point"]))
    return k + (r["logged_at"],) in voided or k + ("",) in voided


def pick_keys(rows):
    """One id per logged pick: event|player|side|line, plus '|logged_at' for a line logged again."""
    seen = set()
    for r in rows:
        k = f"{r['event_id']}|{r['player_id']}|{r['side']}|{r['point']}"
        r["key"] = k if k not in seen else f"{k}|{r['logged_at']}"
        seen.add(k)
    return rows
ODDS_DIR = DATA / "odds"


def _norm(s):
    return " ".join(unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().replace(".", " ").split())


def _ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _local_ts(s):
    """logged_at is local naive time; make it comparable with UTC snapshot times."""
    t = datetime.fromisoformat(s)
    return t.astimezone() if t.tzinfo is None else t


# ---------------- results ----------------
def _find_game(row, games_index):
    eid = row["event_id"]
    if eid.startswith("nhl-"):
        return eid[4:]
    # Odds API pick: match by teams and date (NHL dates are US-local, commence is UTC).
    c = _ts(row["commence"]).date()
    for d in (c, c - timedelta(days=1)):
        gid = games_index.get((d.isoformat(), frozenset((row["team"], row["opp"]))))
        if gid:
            return gid
    return None


def _games_index():
    idx = {}
    for p in PROCESSED.glob("*.json"):
        g = json.loads(p.read_text(encoding="utf-8"))
        idx[(g["date"], frozenset((g["home"], g["away"])))] = str(g["game_id"])
    return idx


def result(row, games_index):
    """('win'|'loss'|'void'|'pending', points or None)"""
    gid = _find_game(row, games_index)
    path = PROCESSED / f"{gid}.json" if gid else None
    if not path or not path.exists():
        return "pending", None
    g = json.loads(path.read_text(encoding="utf-8"))
    pl = next((p for p in g["players"] if str(p["id"]) == str(row["player_id"])), None)
    if pl is None:
        return "void", None
    pts, point = pl["pts"], float(row["point"])
    won = pts > point if row["side"] == "over" else pts < point
    return ("win" if won else "loss"), pts


# ---------------- closing prices ----------------
def _snapshots(team, opp):
    out = []
    for a, h in ((team, opp), (opp, team)):
        for p in ODDS_DIR.glob(f"*/{a}@{h}_*.json"):
            try:
                js = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if "offers" in js:  # Czech books (books.save_snapshot)
                out.append((_ts(js["fetched"]), js["book"], js["offers"], p.name))
            elif "bookmakers" in js:  # Odds API: one entry per bookmaker
                m = odds_api_offers(js)
                for bk in {d["book"] for lst in m.values() for d in lst}:
                    sub = {n: [d for d in lst if d["book"] == bk] for n, lst in m.items()}
                    out.append((_ts(js["_fetched"]), bk, {n: v for n, v in sub.items() if v}, p.name))
    return out


def _quote(offer_map, player, point):
    n = _norm(player)
    names = list(offer_map)
    hit = [k for k in names if _norm(k) == n]
    if not hit:
        last = n.split(" ", 1)[-1]
        hit = [k for k in names if _norm(k).split(" ", 1)[-1] == last or _norm(k).endswith(" " + last)]
    if len(hit) != 1:
        return None
    return next((d for d in offer_map[hit[0]] if float(d["point"]) == float(point)), None)


CLOSE_WINDOW = timedelta(minutes=60)
MIN_AFTER_PICK = timedelta(minutes=15)  # for an early close (no read in the last hour)
MIN_AFTER_PICK_LATE = timedelta(minutes=1)  # in the last hour any later read counts: a pick logged at T-20 has
# only the T-15 closing read after it (PHI 20 Dec had no close at all under the 15-minute rule)
MAX_EARLY_CLOSE = timedelta(hours=6)  # an older read says too little about the close


def closing(row, snaps):
    """(closing quote dict, snapshot file, minutes before faceoff) for the pick's book, or
    (None, None, None). The price read in the last CLOSE_WINDOW before faceoff is the closing
    price. When there is none (PC shut down for the night), the last price read at least
    MIN_AFTER_PICK after the pick stands in - an earlier close, so its minutes are recorded.
    The snapshot the pick came from never counts: it would make CLV a meaningless 0%."""
    start, picked = _ts(row["commence"]), _local_ts(row["logged_at"])
    def counts(when):
        if start - CLOSE_WINDOW <= when <= start:
            return when >= picked + MIN_AFTER_PICK_LATE
        return max(picked + MIN_AFTER_PICK, start - MAX_EARLY_CLOSE) <= when <= start
    cands = sorted((s for s in snaps if s[1] == row["book"] and counts(s[0])), key=lambda s: s[0])
    for when, _, offer_map, name in reversed(cands):
        q = _quote(offer_map, row["player"], row["point"])
        if q and q.get(row["side"]):
            return q, name, round((start - when).total_seconds() / 60)
    return None, None, None


def market_close(row, snaps):
    """The market's no-vig chance for the pick's side in the last CLOSE_WINDOW before faceoff, from
    any book quoting both sides (latest read per book, median). Measures Chance / Sazkabet picks,
    whose own book is only read on request, against the closing market. None if no such read."""
    from statistics import median
    start = _ts(row["commence"])
    last = {}
    for when, book, offer_map, _ in snaps:
        if not (start - CLOSE_WINDOW <= when <= start):
            continue
        q = _quote(offer_map, row["player"], row["point"])
        if q and q.get("over") and q.get("under") and (book not in last or when > last[book][0]):
            last[book] = (when, (1 / q["over"]) / (1 / q["over"] + 1 / q["under"]))
    if not last:
        return None
    po = median(p for _, p in last.values())
    return po if row["side"] == "over" else 1 - po


# ---------------- settle + report ----------------
FIELDS_OUT = ["status", "pts", "profit", "close_price", "clv", "close_p_novig", "ev_at_close", "close_file",
              "close_min_before", "mkt_close_p", "ev_at_mkt_close"]


def _corrections(out, voided):
    """The picks settled before whose points are different now: [row for CORRECTED]."""
    try:
        with open(RESULTS, encoding="utf-8", newline="") as f:
            old = {r["key"]: r for r in csv.DictReader(f)}
    except (OSError, KeyError):
        return []
    rows = []
    for r in out:
        o = old.get(r["key"])
        if o and o["status"] in ("win", "loss", "void") and r["status"] != "pending" and o["pts"] != str(r["pts"]) \
                and not is_voided(r, voided):
            rows.append({"at": f"{datetime.now():%Y-%m-%dT%H:%M:%S}", "key": r["key"], "commence": r["commence"], "player": r["player"],
                         "side": r["side"], "point": r["point"], "price": r["price"], "old_pts": o["pts"], "pts": r["pts"],
                         "old_status": o["status"], "status": r["status"], "old_profit": o["profit"], "profit": r["profit"]})
    return rows


def settle(log=None):
    """`log` gets a line for every settled pick the NHL's corrections changed."""
    if not PAPER.exists():
        return []
    with open(PAPER, encoding="utf-8", newline="") as f:
        rows = pick_keys(list(csv.DictReader(f)))
    idx, snap_cache, out, voided = _games_index(), {}, [], _voided()
    for r in rows:
        status, pts = result(r, idx)
        if is_voided(r, voided):
            status = "void"
        price = float(r["price"])
        r["status"], r["pts"] = status, "" if pts is None else pts
        r["profit"] = {"win": price - 1, "loss": -1.0, "void": 0.0}.get(status, "")
        key = frozenset((r["team"], r["opp"]))
        if key not in snap_cache:
            snap_cache[key] = _snapshots(r["team"], r["opp"])
        q, fname, mins = closing(r, snap_cache[key])
        r["close_price"] = r["clv"] = r["close_p_novig"] = r["ev_at_close"] = r["close_file"] = ""
        r["close_min_before"] = "" if mins is None else mins
        if q:
            cp = q[r["side"]]
            r["close_price"], r["clv"], r["close_file"] = cp, price / cp - 1, fname
            if q.get("over") and q.get("under"):
                po = (1 / q["over"]) / (1 / q["over"] + 1 / q["under"])
                pc = po if r["side"] == "over" else 1 - po
                r["close_p_novig"], r["ev_at_close"] = pc, price * pc - 1
        mc = market_close(r, snap_cache[key])
        r["mkt_close_p"] = "" if mc is None else round(mc, 4)
        r["ev_at_mkt_close"] = "" if mc is None else round(price * mc - 1, 4)
        out.append(r)
    fixed = _corrections(out, voided)
    if fixed:
        head = not CORRECTED.exists()
        with open(CORRECTED, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, list(fixed[0]))
            if head:
                w.writeheader()
            w.writerows(fixed)
        for r in fixed if log else ():
            log(f"  NHL correction: {r['player']} {r['side']} {r['point']} @ {r['price']}: {r['old_pts'] or '-'} -> {r['pts']} points, "
                + (f"{r['old_status']} -> {r['status']}" if r["old_status"] != r["status"] else f"still a {r['status']}"))
    with open(RESULTS, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, list(rows[0].keys()) if rows else FIELDS_OUT)
        w.writeheader()
        w.writerows(out)
    return out


def _mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def report(rows, log=print):
    if not rows:
        log(f"No paper picks yet ({PAPER} does not exist). Run the watcher on game days.")
        return
    done = [r for r in rows if r["status"] in ("win", "loss")]
    pend = [r for r in rows if r["status"] == "pending"]
    void = [r for r in rows if r["status"] == "void"]
    log(f"Paper picks: {len(rows)}   settled {len(done)}   pending {len(pend)}   void {len(void)}")

    def block(title, rs):
        if not rs:
            return
        wins = sum(r["status"] == "win" for r in rs)
        prof = [float(r["profit"]) for r in rs]
        roi = _mean(prof)
        se = math.sqrt(sum((p - roi) ** 2 for p in prof) / max(len(prof) - 1, 1)) / math.sqrt(len(prof))
        clv = [float(r["clv"]) for r in rs if r["clv"] != ""]
        evc = [float(r["ev_at_close"]) for r in rs if r["ev_at_close"] != ""]
        log(f"\n{title}  n={len(rs)}  W-L {wins}-{len(rs) - wins}  profit {sum(prof):+.2f}u  "
            f"ROI {roi:+.1%}" + (f" (±{1.96 * se:.1%})" if len(rs) > 1 else ""))
        log(f"  model expected: win rate {_mean([float(r['model_p']) for r in rs]):.3f} vs actual "
            f"{wins / len(rs):.3f};  EV at pick {_mean([float(r['ev']) for r in rs]):+.1%}")
        early = [float(r["clv"]) for r in rs if r["clv"] != "" and r.get("close_min_before") not in ("", None)
                 and float(r["close_min_before"]) > CLOSE_WINDOW.total_seconds() / 60]
        if early:
            log(f"  of which {len(early)} closed early (PC off before faceoff; last read 1-6 h before): "
                f"mean {_mean(early):+.1%}")
        if clv:
            log(f"  CLV (n={len(clv)}): mean {_mean(clv):+.1%}, beat the close {sum(c > 0 for c in clv) / len(clv):.0%}, "
                f"same {sum(c == 0 for c in clv) / len(clv):.0%}"
                + (f";  EV at no-vig close {_mean(evc):+.1%} (n={len(evc)})" if evc else ""))
        else:
            log("  CLV: no closing prices found (run the watcher through faceoff, or paste again before it)")
        real = [float(r["clv"]) for r in rs if r["clv"] != "" and r.get("close_min_before") not in ("", None)
                and float(r["close_min_before"]) <= CLOSE_WINDOW.total_seconds() / 60]
        mk = [float(r["ev_at_mkt_close"]) for r in rs if r.get("ev_at_mkt_close") not in ("", None)]
        log(f"  true close (same book, last hour): {len(real)} of {len(rs)}"
            + (f", CLV {_mean(real):+.1%}" if real else "")
            + (f";  EV at the closing market (any book, last hour) {_mean(mk):+.1%} (n={len(mk)})" if mk else ""))

    block("ALL SETTLED", done)
    for key, label in (("book", "book"), ("side", "side")):
        for v in sorted({r[key] for r in done}):
            block(f"{label} = {v}", [r for r in done if r[key] == v])
    from . import toicheck
    try:
        toi = toicheck.for_pick()
    except Exception:  # the ice-time file is extra information; never break the results report
        toi = {}
    log("\nLast picks (ice time = his usual / what the lines said / what he played, EV + PP minutes):")
    log(f"  {'date':10} {'player':20} {'bet':10} {'book':8} {'price':>5} {'model':>6} {'EV':>6} "
        f"{'close':>5} {'CLV':>6} {'result':>7} {'pts':>3}  ice time")
    for r in rows[-15:]:
        clv = f"{float(r['clv']):+.1%}" if r["clv"] != "" else "-"
        day = (_ts(r["commence"]) - timedelta(hours=5)).date().isoformat()
        t = toi.get((day, str(r["player_id"])))
        log(f"  {r['commence'][:10]:10} {r['player'][:20]:20} {r['side'] + ' ' + r['point']:10} {r['book'][:8]:8} "
            f"{float(r['price']):5.2f} {float(r['model_p']):6.3f} {float(r['ev']):+6.1%} "
            f"{r['close_price'] or '-':>5} {clv:>6} {r['status']:>7} {r['pts'] if r['pts'] != '' else '-':>3}"
            + (f"  {t[0]:.1f} / {t[1]:.1f} / {t[2]:.1f}" if t else ""))
    log("")
    try:
        toicheck.report(log)
    except Exception as e:
        log(f"Ice time check failed: {e}")
    from . import roletest
    try:
        roletest.report(log)
    except Exception as e:
        log(f"Role-change test failed: {e}")
    log("\nHow to read it: CLV says whether you got better prices than the market settled on - it becomes"
        "\nmeaningful after ~50-100 picks. ROI needs many hundreds of picks before it means much; the ± is a"
        "\n95% interval.")
