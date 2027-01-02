"""Bookmaker prices for player points props, judged by the line change.

The fair chance of a bet is anchored on the market, not on the model: the bookmakers' own no-vig
1+ chance for the player from *before* tonight's line news (the latest read before the team's
first lineup report; the current price when there is none), turned into a Poisson mean and moved
only by the model's lineup effect (mean with tonight's lines / mean with his recent role). So a
pick is a price that has not caught up with a promotion - not a model that rates a player higher
than the market does. Why: on 2,231 priced player-lines (15-19 Dec 2026) the market's own chance
beat the model's (log loss .6005 vs .6041; .6310 vs .6435 where the role moved), and where the
model disagreed by 5+ points the market was the closer one ('over' side: hit .399, market .440,
model .512).
"""
import csv
import math
from datetime import datetime
from statistics import median

from .api import DATA
from .model import american

PAPER = DATA / "paper_bets.csv"
PAPER_FIELDS = ["logged_at", "event_id", "commence", "team", "opp", "player", "player_id", "market", "side",
                "point", "book", "price", "model_p", "market_p", "ev", "reason", "lines_updated", "stake",
                "model_raw", "anchor"]
MIN_EV = 0.05  # EV (at the market-anchored fair chance) for a pick. 3% until 20 Dec 2026: the 3-5% picks
# went 5 of 18, -8.3u; picks from 5% up 14 of 29, +5.6u.
ONE_SIDED_MARGIN = 1.09  # one-sided 1+ price (Fortuna) -> no-vig chance: on 273 players (20 Dec 2026) Fortuna's
# implied 1+ chance was 1.09x the two-way no-vig chance at Chance / Sazkabet / Betano (1.08-1.11 by price)
RESULTS = DATA / "paper_results.csv"
MAX_PER_TEAM = 2  # picks per team per game: one lineup report often flags 3-4 teammates (PHI 20 Dec), and they
# win or lose together on the team's scoring - keep the best by EV (voided picks don't count)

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


def novig_1plus(quotes):
    """The market's no-vig 1+ chance from a list of offer dicts: median of the two-way quotes, else
    the best one-sided 'yes' price less a typical margin. (p, 'two-way'|'one-sided') or (None, None)."""
    two = [(1 / d["over"]) / (1 / d["over"] + 1 / d["under"]) for d in quotes
           if d["point"] == 0.5 and d.get("over") and d.get("under")]
    if two:
        return median(two), "two-way"
    one = [d["over"] for d in quotes if d["point"] == 0.5 and d.get("over")]
    if one:
        return min(0.95, 1 / max(one) / ONE_SIDED_MARGIN), "one-sided"
    return None, None


def role_change(r):
    """Size of a projected player's role change (1+ chance), always at the weights before 31 Dec 2026, so that MIN_ROLE
    and CANCEL_ROLE keep their meaning whatever share of a change the price now trusts (model.line_weight)."""
    return r["lines"].get("p1_ref", r["lines"]["p1"]) - r["base"]["p1"]


def evaluate(model, proj_rows, offer_map, teams, anchors=None):
    """proj_rows: output of Model.project_lineup (both teams). Returns one row per player/line/side.
    anchors: {player_id: market no-vig 1+ chance before tonight's line news} (see module doc).
    model_p is the market-anchored fair chance; model_raw the model's own."""
    anchors = anchors or {}
    by_id = {r["id"]: r for r in proj_rows}
    out = []
    # one entry per player: bookmakers spell some names differently ('Viggo Bjorck' / 'Viggo Björck', 'Mitch' /
    # 'Mitchell' Marner), and by name each spelling became its own row and its own tip (31 Dec 2026)
    by_pid = {}
    for name, lines in offer_map.items():
        pid = _match(model, name, teams)
        if pid in by_id:
            by_pid.setdefault(pid, []).extend(lines)
    for pid, lines in by_pid.items():
        r = by_id[pid]
        lam, lam_base = r["lines"]["lam"], r["base"]["lam"]
        # the market's 1+ chance before the news (else now), as a Poisson mean, times the lineup effect
        p1_now, kind = novig_1plus(lines)
        p1 = anchors.get(pid)
        anchor = "pre-news" if p1 is not None else (kind and kind + " now")
        p1 = p1 if p1 is not None else p1_now
        lam_fair = -math.log(1 - p1) * (lam / lam_base) if p1 is not None and lam_base > 0 else None
        for point in sorted({d["point"] for d in lines}):
            ls = [d for d in lines if d["point"] == point]
            po = p_over(lam, point)
            pf = p_over(lam_fair, point) if lam_fair is not None else None
            two_way = [(1 / d["over"]) / (1 / d["over"] + 1 / d["under"]) for d in ls if d["over"] and d["under"]]
            mkt = median(two_way) if two_way else None
            for side, p, f in (("over", po, pf), ("under", 1 - po, None if pf is None else 1 - pf)):
                quotes = [d for d in ls if d[side]]
                if not quotes:
                    continue
                best = max(quotes, key=lambda d: d[side])
                out.append({
                    "player": r["name"], "player_id": pid, "team": model.info[pid]["team"], "slot": r["slot"],
                    "pp": r["pp"], "usual_slot": r.get("usual_slot"), "usual_pp": r.get("usual_pp"),
                    "point": point, "side": side, "model_raw": p,
                    "model_p": f if f is not None else p, "anchor": anchor if f is not None else None,
                    "market_p": (mkt if side == "over" else 1 - mkt) if mkt is not None else None,
                    "book": best["book"], "price": best[side],
                    "season": tuple(getattr(model, "season", {}).get(pid, (0, 0))),
                    "quotes": [(d["book"], d[side]) for d in quotes],
                    "ev": (f if f is not None else p) * best[side] - 1,
                    "n_books": len(quotes), "role_diff": role_change(r),
                    # the player's own ice time (seconds) tonight vs his recent usage (line / PP unit moves only,
                    # not linemate quality): negative = he was moved down
                    "toi_diff": (r["lines"]["ev_toi"] + r["lines"]["pp_toi"])
                    - (r["base"]["ev_toi"] + r["base"]["pp_toi"]),
                    # the same before the model's weighting: what the slot itself implies
                    "toi_full_diff": (r["lines"].get("ev_toi_full", r["lines"]["ev_toi"])
                                      + r["lines"].get("pp_toi_full", r["lines"]["pp_toi"]))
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
    head = (f"{'player':22} {'tm':3} {'role':8} {'bet':10} {'fair':>6} {'model':>6} {'mkt':>6} {'best':>6} {'(US)':>5} "
            f"{'book':12} {'EV':>6} {'role':>6}")
    lines = [head]
    for r in rows:
        mkt = f"{r['market_p']:.3f}" if r["market_p"] is not None else "  -  "
        lines.append(f"{r['player'][:22]:22} {r['team']:3} {r['slot'] + '/' + r['pp']:8} "
                     f"{r['side'] + ' ' + str(r['point']):10} {r['model_p']:6.3f} {r.get('model_raw', r['model_p']):6.3f} "
                     f"{mkt:>6} {r['price']:6.2f} "
                     f"{american(1 / r['price']) if r['price'] > 1 else '':>+5} {r['book'][:12]:12} "
                     f"{r['ev']:+6.1%} {r['role_diff']:+6.3f}" + ("  PICK" if is_pick(r, MIN_EV) else
                                                           f"  (a point in only {r['season'][1]} of {r['season'][0]} games)"
                                                           if r["ev"] >= MIN_EV and weak_record(r) else "")
                     + ("  (no market anchor)" if not r.get("anchor") else ""))
    return "\n".join(lines)


MIN_ROLE = 0.02  # a pick must be backed by a role change in the same direction (the strategy's thesis)


UNDERS_PAUSED = True  # except real demotions (see demoted) - 20 Dec 2026: unders went 8 of 20, -4.85u, CLV -0.1%, beat the close 18%; the model
# expected 57% of them to win. Shown in the tables, never logged, until the overs' CLV says the method works.

MIN_TOI_DROP = 60  # seconds of the slot's implied ice time: an under needs the player himself moved down (line or PP unit).
# Unders backed only by linemate changes went 2 of 8, -4.6u, CLV ~0 (15-19 Dec 2026: Makar x3,
# Nylander x2) - the model fading stars on a teammate's shuffle, not line news.


DEMOTION_TOI = 150  # seconds of his own ice time lost (the slot's implied change): L1->L3 and L2->L4 cost ~3-3.7 min, L1->L4 5-6


def demoted(r):
    """A real demotion of the player himself: two or more lines below the line his recent ice time
    looks like (L1 -> L3, L1 -> L4, L2 -> L4, D1 -> D3), or off PP1 when that is his usual unit - and at least 2.5
    minutes of his own ice time gone. Not a star whose linemate moved (the unders that lost)."""
    slot, usual = r.get("slot") or "-", r.get("usual_slot") or "-"
    lines_down = (int(slot[1:]) - int(usual[1:])) if slot[:1] == usual[:1] and slot[1:].isdigit() \
        and usual[1:].isdigit() else 0
    off_pp1 = r.get("usual_pp") == "PP1" and r.get("pp") != "PP1"
    toi_lost = -r.get("toi_full_diff", 0.0)
    return (lines_down >= 2 or off_pp1) and toi_lost >= DEMOTION_TOI


MIN_OWN, OWN_GAMES = 0.5, 10


def weak_record(r):
    """True for an over when the player's own season (from OWN_GAMES games) gives him less than half the chance the
    price needs. The fair chance starts from the bookmakers' price, so a price too generous to a player who hardly ever
    scores becomes a pick. 27 Dec 2026: such overs went 0 of 6 (Willander 4 of 35 games with a point at 3.65, Danielson
    2 of 22 at 4.50), and 100 priced players like that scored 18% against the market's 22% - a hint, not proof. Low
    scorers in general are priced about right, so nothing wider than this."""
    n, k = r.get("season") or (0, 0)
    if r["side"] != "over" or n < OWN_GAMES:
        return False
    own = p_over(-math.log(1 - min(k / n, 0.99)), r["point"])
    return own * r["price"] < MIN_OWN


def is_pick(r, min_ev=MIN_EV, min_role=MIN_ROLE):
    """+EV at the market-anchored fair chance *and* the player's role moved the bet's way.
    The fair chance is the market's own (before the news) moved by the lineup effect alone, so
    the edge can only come from a price that has not caught up with the line change - the old
    'line change must explain the gap' check is built in. A row with no market anchor is never a
    pick (the model's own level is not trusted: see the module doc)."""
    if not r.get("anchor") or weak_record(r):
        return False
    role = r["role_diff"] if r["side"] == "over" else -r["role_diff"]
    if r["ev"] < min_ev or role < min_role:
        return False
    if r["side"] == "under" and (r.get("toi_full_diff", 0.0) > -MIN_TOI_DROP or (UNDERS_PAUSED and not demoted(r))):
        return False
    return True


BIG_EV = 0.12  # above this edge a pick also needs a second bookmaker to agree (CONFIRM_EV at its price).
# 22 Dec 2026: overs with EV 12%+ went 2 of 10, -3.5u (expected 3.6 wins); 5-8% went 11 of 22, +6.3u. A gap that big
# is usually the model missing something (scratch, wrong report, injury) or one stale price, not a real edge.
CONFIRM_EV = 0.05
# Chance and SazkaBet share one source for player points (26-27 Dec 2026: 1201 of 1206 players with the same Chance
# price also had the same SazkaBet price, about 1.6% lower, and they move together), so neither confirms the other.
SAME_SOURCE = {"sazka": "chance"}


def source(book):
    return SAME_SOURCE.get(book, book)


def confirmed(r, others):
    """True when r needs no confirmation (EV below BIG_EV) or another bookmaker (see source) also shows >= CONFIRM_EV
    at the same fair chance. others: {book: offer_map} of saved prices (books.latest_offers); the row's own quotes count
    too (the books read together with it). Returns (ok, note)."""
    if r["ev"] < BIG_EV:
        return True, ""
    from .books import name_key
    prices = [(b, p) for b, p in r.get("quotes", []) if source(b) != source(r["book"])]
    key = name_key(r["player"])
    for book, offers in others.items():
        if source(book) == source(r["book"]):
            continue
        for name, lines in offers.items():
            if name_key(name) == key:
                prices += [(book, d[r["side"]]) for d in lines if d["point"] == r["point"] and d.get(r["side"])]
    if not prices:
        return False, "no second bookmaker priced it"
    book, price = max(prices, key=lambda x: x[1])
    ev = r["model_p"] * price - 1
    return ev >= CONFIRM_EV, f"second-best {book} {price:.2f} = EV {ev:+.1%}"


_paper_lock = __import__("threading").Lock()


def log_paper(*a, **k):
    with _paper_lock:
        return _log_paper(*a, **k)


def own_first(reason, player):
    """The explanation stored with a tip: the whole list of line changes, the tipped player's own one first."""
    from .books import name_key
    head, _, rest = reason.partition(": ")
    if head != "lines changed":
        return reason
    key = name_key(player)
    own = lambda c: name_key(c[5:].split(":")[0]) == key  # noqa: E731 - "MOVE Name: ..." / "IN   Name: ..."
    return f"{head}: " + " | ".join(sorted(rest.split(" | "), key=lambda c: not own(c)))


def role_note(r):
    """The player's own role tonight against his usual one, for tips from prices read by hand (no list of changes there)."""
    moves = []
    if (r.get("usual_slot") or "-")[1:].isdigit() and r["slot"] != r["usual_slot"]:
        moves.append((r["usual_slot"], r["slot"]))
    unit = lambda x: x if x in ("PP1", "PP2") else "no power play"  # noqa: E731
    if r.get("usual_pp") and unit(r["usual_pp"]) != unit(r["pp"]):
        moves.append((unit(r["usual_pp"]), unit(r["pp"])))
    known = (r.get("usual_slot") or "-") != "-"
    what = ", ".join(f"usually {a}, now {b}" for a, b in moves) or (
        f"{r['slot']} as usual, linemates changed" if known else f"now {r['slot']}")
    return f"{r['player']}: {what}"


def _log_paper(rows, event, team, opp, reason, lines_updated, min_ev, log=None):
    """Append new picks (see is_pick, and confirmed for edges over BIG_EV) to data/paper_bets.csv (once per
    event/player/side/line). reason: text, or a function of the row. Returns the newly logged rows."""
    seen, taken = set(), 0
    _migrate_paper()
    if PAPER.exists():
        with open(PAPER, encoding="utf-8", newline="") as f:
            from .settle import _voided, is_voided
            void = _voided()  # a withdrawn pick does not block the same line from being picked again
            live = [x for x in csv.DictReader(f) if not is_voided(x, void)]
            seen = {(x["event_id"], x["player_id"], x["side"], x["point"]) for x in live}
            taken = sum(1 for x in live if x["event_id"] == event["id"] and x["team"] == team)
    new = [r for r in rows if is_pick(r, min_ev) and r["team"] == team
           and (event["id"], str(r["player_id"]), r["side"], str(r["point"])) not in seen]
    if any(r["ev"] >= BIG_EV for r in new):
        from .books import latest_offers
        others, kept = latest_offers(team, opp), []
        for r in new:
            ok, note = confirmed(r, others)
            if ok:
                kept.append(r)
            elif log:
                log(f"   not logged: {r['player']} {r['side']} {r['point']} @ {r['price']:.2f} {r['book']} "
                    f"EV {r['ev']:+.1%} is over {BIG_EV:.0%} and no other bookmaker agrees ({note})")
        new = kept
    new = sorted(new, key=lambda r: -r["ev"])[:max(MAX_PER_TEAM - taken, 0)]
    from . import sync  # the laptop and the server never log the same tip twice
    tip = lambda r: f"{event['id']}|{r['player_id']}|{r['side']}|{r['point']}"  # noqa: E731
    mine = sync.claim([tip(r) for r in new])
    if log and len(mine) < len(new):
        log("   already logged by the other machine: " + ", ".join(r["player"] for r in new if tip(r) not in mine))
    new = [r for r in new if tip(r) in mine]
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
                        "model_p": round(r["model_p"], 4), "model_raw": round(r.get("model_raw", r["model_p"]), 4),
                        "anchor": r.get("anchor") or "",
                        "market_p": round(r["market_p"], 4) if r["market_p"] is not None else "",
                        "ev": round(r["ev"], 4), "reason": reason(r) if callable(reason) else own_first(reason, r["player"]),
                        "lines_updated": lines_updated or "",
                        "stake": r["stake"]})
    return new


# ---------------- tips whose reason is gone ----------------
CANCELLED = DATA / "paper_cancelled.csv"  # tips already called off; they stay in paper_bets.csv and count in the results
CANCEL_FIELDS = ["at", "event_id", "player_id", "side", "point", "logged_at", "player", "why"]
CANCEL_ROLE = MIN_ROLE / 2  # a tip is called off when less than this is left of the role change it was logged for.
# Replay of 15-28 Dec 2026: 6 of 83 tips fell that low before faceoff (all to 0.006 or less), no other went below MIN_ROLE.


def lost_reason(proj_rows, event_id, team, unmatched=()):
    """Logged tips of `team` in this game that its new lineup no longer supports, not called off yet: the player is not
    in the lineup, or his role is back to about his usual one. Judged by the role alone, so it needs no prices.
    unmatched: names in the report that were not recognised - such a player is not taken for missing."""
    if not PAPER.exists():
        return []
    from .books import name_key
    from .settle import _voided, is_voided
    key = lambda r: tuple(r[k] for k in ("event_id", "player_id", "side", "point", "logged_at"))  # noqa: E731
    done = set()
    if CANCELLED.exists():
        with open(CANCELLED, encoding="utf-8", newline="") as f:
            done = {key(r) for r in csv.DictReader(f)}
    with _paper_lock, open(PAPER, encoding="utf-8", newline="") as f:
        void = _voided()
        tips = [r for r in csv.DictReader(f) if r["event_id"] == event_id and r["team"] == team
                and key(r) not in done and not is_voided(r, void)]
    by_id = {str(r["id"]): r for r in proj_rows}
    odd = {word for n in unmatched for word in name_key(n)}
    out = []
    for t in tips:
        r = by_id.get(t["player_id"])
        if r is None:
            if len(by_id) >= 16 and not name_key(t["player"].split()[-1]) & odd:  # fewer: a half-filled report
                out.append(dict(t, why="out"))
            continue
        role = role_change(r)
        if (role if t["side"] == "over" else -role) < CANCEL_ROLE:
            out.append(dict(t, why="role"))
    return out


def mark_cancelled(tips):
    new = not CANCELLED.exists()
    with open(CANCELLED, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, CANCEL_FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(dict(t, at=datetime.now().isoformat(timespec="seconds")) for t in tips)
