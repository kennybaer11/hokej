"""Model vs bookmaker prices for player points props.

For each player offered: P(points > line) from the model's Poisson mean, expected value at every
book's price, the best price, and the market's own no-vig probability (median across books that
quote both sides), for comparison.
"""
import csv
import math
from datetime import datetime
from statistics import median

from .api import DATA
from .model import american

PAPER = DATA / "paper_bets.csv"
PAPER_FIELDS = ["logged_at", "event_id", "commence", "team", "opp", "player", "player_id", "market", "side",
                "point", "book", "price", "model_p", "market_p", "ev", "reason", "lines_updated", "stake"]
RESULTS = DATA / "paper_results.csv"

# Stake rating 0-10, the same rule as the other sports on betken.cz (posession model.stake_rating):
# quarter Kelly mapped 0 -> 0.25 of bankroll onto 0 -> 10, capped by how many picks have been
# settled. 10/10 = 1 unit, so N/10 = N tenths of a unit.
KELLY_FRACTION = 0.25
EVIDENCE_LADDER = ((10, 1), (25, 2), (50, 3), (100, 5), (200, 7), (10 ** 9, 10))


def n_settled():
    if not RESULTS.exists():
        return 0
    with open(RESULTS, encoding="utf-8", newline="") as f:
        return sum(1 for r in csv.DictReader(f) if r.get("status") in ("win", "loss"))


def stake_rating(p, price, settled=None):
    b = price - 1
    if b <= 0 or p * price <= 1:
        return 0
    f = (p * b - (1 - p)) / b * KELLY_FRACTION
    score = max(1, min(10, round(f / 0.025)))
    settled = n_settled() if settled is None else settled
    cap = next(c for limit, c in EVIDENCE_LADDER if settled < limit)
    return min(score, cap)


def _migrate_paper():
    """Add columns that were introduced later (stake) to an existing paper_bets.csv."""
    if not PAPER.exists():
        return
    with open(PAPER, encoding="utf-8", newline="") as f:
        rd = csv.DictReader(f)
        if rd.fieldnames == PAPER_FIELDS:
            return
        rows = list(rd)
    for r in rows:
        if not r.get("stake"):
            r["stake"] = stake_rating(float(r["model_p"]), float(r["price"]), 0)
    with open(PAPER, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, PAPER_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def p_over(lam, point):
    k = math.floor(point) + 1  # over 0.5 -> 1+, over 1.5 -> 2+
    return 1 - sum(math.exp(-lam) * lam ** i / math.factorial(i) for i in range(k))


def evaluate(model, proj_rows, offer_map, teams):
    """proj_rows: output of Model.project_lineup (both teams). Returns one row per player/line/side."""
    by_id = {r["id"]: r for r in proj_rows}
    out = []
    for name, lines in offer_map.items():
        pid = _match(model, name, teams)
        r = by_id.get(pid)
        if r is None:
            continue
        lam = r["lines"]["lam"]
        # 1+ market's no-vig gap: the reference for lines quoted one-sided only (2+, 3+), where the
        # market's own chance is unknown and the 'line change explains the gap' check would be skipped
        two05 = [(1 / d["over"]) / (1 / d["over"] + 1 / d["under"])
                 for d in lines if d["point"] == 0.5 and d["over"] and d["under"]]
        gap05 = p_over(lam, 0.5) - median(two05) if two05 else None
        for point in sorted({d["point"] for d in lines}):
            ls = [d for d in lines if d["point"] == point]
            po = p_over(lam, point)
            two_way = [(1 / d["over"]) / (1 / d["over"] + 1 / d["under"]) for d in ls if d["over"] and d["under"]]
            mkt = median(two_way) if two_way else None
            for side, p in (("over", po), ("under", 1 - po)):
                quotes = [d for d in ls if d[side]]
                if not quotes:
                    continue
                best = max(quotes, key=lambda d: d[side])
                out.append({
                    "player": r["name"], "player_id": pid, "team": model.info[pid]["team"], "slot": r["slot"],
                    "pp": r["pp"], "point": point, "side": side, "model_p": p,
                    "market_p": (mkt if side == "over" else 1 - mkt) if mkt is not None else None,
                    "book": best["book"], "price": best[side], "ev": p * best[side] - 1,
                    "ref_gap": (gap05 if side == "over" else -gap05)
                    if mkt is None and gap05 is not None and point != 0.5 else None,
                    "n_books": len(quotes), "role_diff": r["lines"]["p1"] - r["base"]["p1"],
                    # the player's own ice time (seconds) tonight vs his recent usage (line / PP unit moves only,
                    # not linemate quality): negative = he was moved down
                    "toi_diff": (r["lines"]["ev_toi"] + r["lines"]["pp_toi"])
                    - (r["base"]["ev_toi"] + r["base"]["pp_toi"]),
                    "lam": lam, "lam_base": r["base"]["lam"],
                    "two_way": [(d["book"], d["over"], d["under"]) for d in ls if d["over"] and d["under"]],
                })
    return sorted(out, key=lambda x: -x["ev"])


_cache = {}


def _match(model, name, teams):
    key = (name, tuple(teams))
    if key not in _cache:
        pid = None
        for attempt in (name, name.split(" ", 1)[-1], name.split()[-1]):
            for t in teams:
                try:
                    pid = model.find(attempt, t)
                    break
                except KeyError:
                    pass
            if pid:
                break
        _cache[key] = pid
    return _cache[key]


def format_rows(rows, min_ev=None, limit=None):
    if min_ev is not None:
        rows = [r for r in rows if r["ev"] >= min_ev]
    rows = rows[:limit] if limit else rows
    head = (f"{'player':22} {'tm':3} {'role':8} {'bet':10} {'model':>6} {'mkt':>6} {'best':>6} {'(US)':>5} "
            f"{'book':12} {'EV':>6} {'role':>6}")
    lines = [head]
    for r in rows:
        mkt = f"{r['market_p']:.3f}" if r["market_p"] is not None else "  -  "
        lines.append(f"{r['player'][:22]:22} {r['team']:3} {r['slot'] + '/' + r['pp']:8} "
                     f"{r['side'] + ' ' + str(r['point']):10} {r['model_p']:6.3f} {mkt:>6} {r['price']:6.2f} "
                     f"{american(1 / r['price']) if r['price'] > 1 else '':>+5} {r['book'][:12]:12} "
                     f"{r['ev']:+6.1%} {r['role_diff']:+6.3f}" + ("  PICK" if is_pick(r, 0.03) else ""))
    return "\n".join(lines)


MIN_ROLE = 0.02  # a pick must be backed by a role change in the same direction (the strategy's thesis)


MIN_ROLE_SHARE = 0.5  # the line change must explain at least half of the gap to the market

MIN_TOI_DROP = 30  # seconds (after LINE_WEIGHT): an under needs the player himself moved down (line or PP unit).
# Unders backed only by linemate changes went 2 of 8, -4.6u, CLV ~0 (15-19 Dec 2026: Makar x3,
# Nylander x2) - the model fading stars on a teammate's shuffle, not line news.


def is_pick(r, min_ev, min_role=MIN_ROLE, min_share=MIN_ROLE_SHARE):
    """+EV *and* the player's role moved the bet's way (promotion -> over, demotion -> under).
    Big model-vs-market gaps without a role change are usually model blind spots (trades, injuries).
    When the market's no-vig chance is known, the role change must also explain at least
    `min_share` of the model's disagreement with it: a small demotion on top of a big gap means
    the edge comes from the model's view of the player, not from the line news (e.g. Makar
    'no point' 15-17 Dec 2026: gap 0.06, role 0.023 - the base model just rates him lower)."""
    role = r["role_diff"] if r["side"] == "over" else -r["role_diff"]
    if r["ev"] < min_ev or role < min_role:
        return False
    if r["side"] == "under" and r.get("toi_diff", 0.0) > -MIN_TOI_DROP:
        return False
    if r.get("market_p") is not None:
        gap = r["model_p"] - r["market_p"]
    else:  # one-sided line (2+, 3+): judge it by the same player's 1+ market (Hagens 2+ 19 Dec 2026)
        gap = r.get("ref_gap")
    if gap is not None and gap > 0 and role < min_share * gap:
        return False
    return True


_paper_lock = __import__("threading").Lock()


def log_paper(*a, **k):
    with _paper_lock:
        return _log_paper(*a, **k)


def _log_paper(rows, event, team, opp, reason, lines_updated, min_ev):
    """Append new picks (see is_pick) to data/paper_bets.csv (once per event/player/side/line).
    Returns the newly logged rows."""
    seen = set()
    _migrate_paper()
    if PAPER.exists():
        with open(PAPER, encoding="utf-8", newline="") as f:
            seen = {(x["event_id"], x["player_id"], x["side"], x["point"]) for x in csv.DictReader(f)}
    new = [r for r in rows if is_pick(r, min_ev) and r["team"] == team
           and (event["id"], str(r["player_id"]), r["side"], str(r["point"])) not in seen]
    if not new:
        return []
    settled = n_settled()
    for r in new:
        r["stake"] = stake_rating(r["model_p"], r["price"], settled)
    write_head = not PAPER.exists()
    with open(PAPER, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, PAPER_FIELDS)
        if write_head:
            w.writeheader()
        for r in new:
            w.writerow({"logged_at": datetime.now().isoformat(timespec="seconds"), "event_id": event["id"],
                        "commence": event["commence_time"], "team": team, "opp": opp, "player": r["player"],
                        "player_id": r["player_id"], "market": "player_points", "side": r["side"],
                        "point": r["point"], "book": r["book"], "price": r["price"],
                        "model_p": round(r["model_p"], 4),
                        "market_p": round(r["market_p"], 4) if r["market_p"] is not None else "",
                        "ev": round(r["ev"], 4), "reason": reason, "lines_updated": lines_updated or "",
                        "stake": r["stake"]})
    return new
