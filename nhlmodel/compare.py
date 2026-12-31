"""Model vs market on every priced player, not just the picks.

The watcher logs data/model_market.csv: for each player and line that a book quotes both ways
(Betano over/under, Sazkabet yes/no from the clipboard), the market's no-vig chance next to the
model's. Once the games are processed (data/processed/<game id>.json) this scores both:

- log loss of market, model and blends (market + k * (model - market)): the best k says how much
  of the model's disagreement with the market is worth keeping (0 = ignore the model);
- the line weight replayed (lam_base + w / weight used * (lam - lam_base)): is a reported line
  change worth more or less than the 0.5 the backtest chose? (rows of players moved down logged from
  26 Dec 2026 on already use 0.25 for their ice time, so for them this replay is only approximate)
- the players whose role changed, and the ones where the model disagrees most - where picks come
  from.

Per player, line and book the last price before faceoff is used (the closing read when there is
one). `py -m nhlmodel compare`.
"""
import csv
import json
import math
from collections import defaultdict

from .api import PROCESSED
from .model import LINE_WEIGHT, OTHER_WEIGHT, TOP_WEIGHT, WEIGHTS_SINCE, line_weight
from .watch import MODEL_MARKET

ROLE_MIN = 0.02  # same threshold as the PICK rule


def _p_over(lam, point):
    """P(Poisson(lam) > point) for point = 0.5, 1.5, ..."""
    k = int(point + 0.5)
    return 1 - sum(math.exp(-lam) * lam ** i / math.factorial(i) for i in range(k))


def _ll(p, y):
    p = min(max(p, 1e-6), 1 - 1e-6)
    return -math.log(p if y else 1 - p)


def load():
    """Last pre-game row per (game, player, line, book), with the result: list of dicts with y."""
    if not MODEL_MARKET.exists():
        return [], 0
    last = {}
    with open(MODEL_MARKET, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r["logged_at"] > r["commence"].replace("Z", "+00:00"):
                continue
            k = (r["event_id"], r["player_id"], r["point"], r["book"])
            if k not in last or r["logged_at"] >= last[k]["logged_at"]:
                last[k] = r
    games, out, pending = {}, [], 0
    for r in last.values():
        gid = r["event_id"].split("-", 1)[-1]
        if gid not in games:
            path = PROCESSED / f"{gid}.json"
            games[gid] = ({str(p["id"]): p["pts"] for p in json.loads(path.read_text(encoding="utf-8"))["players"]}
                          if path.exists() else None)
        pts = games[gid]
        if pts is None:
            pending += 1
            continue
        if r["player_id"] not in pts:  # did not play: void
            continue
        point = float(r["point"])
        out.append({**r, "y": pts[r["player_id"]] > point, "point": point,
                    **{k: float(r[k]) for k in ("market_p", "model_p", "lam", "lam_base", "role_diff")}})
    return out, pending


def _used(r):
    """The line weight a logged row was made with."""
    return line_weight(r["slot"], r["pp"]) if r["logged_at"] >= WEIGHTS_SINCE else LINE_WEIGHT


def _score(rows, f):
    return sum(_ll(f(r), r["y"]) for r in rows) / len(rows)


def _block(rows, title, log):
    n = len(rows)
    log(f"\n{title}: n={n}" + ("   (fewer than 300 - read as a hint only)" if n < 300 else ""))
    if not n:
        return
    act = sum(r["y"] for r in rows) / n
    log(f"  hit rate {act:.3f}   market says {sum(r['market_p'] for r in rows) / n:.3f}   "
        f"model says {sum(r['model_p'] for r in rows) / n:.3f}")
    mk = _score(rows, lambda r: r["market_p"])
    log(f"  log loss (lower is better; vs market)")
    for k in (0, 0.25, 0.5, 0.75, 1.0):
        s = _score(rows, lambda r: r["market_p"] + k * (r["model_p"] - r["market_p"]))
        name = "market" if k == 0 else "model" if k == 1 else f"market + {k:.2f} x (model - market)"
        log(f"    {name:38} {s:.5f}  {s - mk:+.5f}")
    log(f"  line weight replayed (model only; now {TOP_WEIGHT} first line + PP1, {OTHER_WEIGHT} the rest)")
    for w in (0, 0.25, 0.5, 0.75, 1.0):
        def p(r, w=w):
            lam = max(1e-6, r["lam_base"] + (w / _used(r)) * (r["lam"] - r["lam_base"]))
            return _p_over(lam, r["point"])
        s = _score(rows, p)
        log(f"    weight {w:<4}  {s:.5f}  {s - mk:+.5f}")


def report(log=print):
    rows, pending = load()
    if not rows:
        log(f"No finished games in {MODEL_MARKET.name} yet" + (f" ({pending} rows waiting for results)" if pending else ""))
        return
    games = len({r["event_id"] for r in rows})
    log(f"Model vs market: {len(rows)} player-lines from {games} finished games"
        + (f"; {pending} more waiting for results" if pending else ""))
    log("by book: " + ", ".join(f"{b} {n}" for b, n in sorted(_count(rows, 'book').items())))
    _block(rows, "All 1+ and 2+ lines", log)
    _block([r for r in rows if abs(r["role_diff"]) >= ROLE_MIN], f"Role changed (|role| >= {ROLE_MIN})", log)
    hi = [r for r in rows if r["model_p"] - r["market_p"] >= 0.05]
    lo = [r for r in rows if r["market_p"] - r["model_p"] >= 0.05]
    log("\nWhere the model disagrees by 5+ points (where picks come from):")
    for name, rs in (("model higher -> 'over' side", hi), ("model lower -> 'under' side", lo)):
        if rs:
            n = len(rs)
            log(f"  {name:28} n={n:<4} hit {sum(r['y'] for r in rs) / n:.3f}   market {sum(r['market_p'] for r in rs) / n:.3f}"
                f"   model {sum(r['model_p'] for r in rs) / n:.3f}")
    log("\nRead: if 'model' or a blend beats 'market' (negative difference) on a few hundred rows, the model"
        " adds information. The best line weight says whether line changes should count more or less.")


def _count(rows, key):
    c = defaultdict(int)
    for r in rows:
        c[r[key]] += 1
    return c
