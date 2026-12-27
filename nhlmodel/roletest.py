"""Paper test of three kinds of lineup change:  py -m nhlmodel.roletest

On 27 Dec 2026 the size of a role change said nothing about beating the price, but two kinds of change looked
better than the rest among about 15 groups tried on 14-26 Dec, which luck alone can produce. So the rules were
fixed that day and only games from START on count:

  drop: a forward listed at least one line lower than his usual line      -> 'no point'
  pp1:  a player listed on the first power play who is not usually on it  -> '1+ point'
  cold: a 'drop' player without a point in his last COLD or more games    -> 'no point'
        (added the same day on the user's idea, before looking: 36 of 42 won on 15-26 Dec, the price said 68.5%. A cold
        streak without a line drop was priced right. These bets are also in 'drop', so never add the two up.)

One paper bet of 1 unit per player and game, at the first report that puts him in the group, at the best price
among the books that quote both sides (Betano; Chance and SazkaBet when read) in the first 10 minutes of prices
after we saw that report. Nothing is chosen by the model's edge, and nothing goes to Telegram or betken.
Main measure: how often the bet wins against the market's no-vig chance at that moment (it needs far fewer bets than
the return does). Decide only at DECIDE bets: keep a rule if the whole 90% range is above 0 AND the return is positive.
Everything is worked out again from toi_expected.csv, model_market.csv and the processed games on each run;
data/role_test.csv is the list. Games are missing when this computer was off (the ice-time file is not synced).
"""
import csv
import json
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .api import DATA, PROCESSED

START = "2026-12-27"
DECIDE = {"drop": 400, "pp1": 200, "cold": 100}
SIDE = {"drop": "under", "pp1": "over", "cold": "under"}
COLD, COLD_GAMES = 3, 10  # games in a row without a point; games played this season to be judged at all
NAME = {"drop": "dropped a line, bet 'no point'", "pp1": "onto first power play, bet '1+ point'",
        "cold": f"line drop + {COLD}+ games no point, 'no point'"}
OUT = DATA / "role_test.csv"


def histories():
    """{player_id: [(day, had a point)]} of this season's games, oldest first."""
    from .ingest import load_games
    first = f"{int(START[:4])}-09-01"
    out = defaultdict(list)
    for g in sorted(load_games(), key=lambda g: g["date"]):
        if g["date"] >= first:
            for p in g["players"]:
                out[str(p["id"])].append((g["date"], p["pts"] >= 1))
    return out


def streak(history, day):
    """Games in a row without a point before `day`, or None with fewer than COLD_GAMES games this season."""
    x = [had for d, had in history if d < day]
    if len(x) < COLD_GAMES:
        return None
    return next((i for i, had in enumerate(reversed(x)) if had), len(x))


def groups(r, dry=None):
    """Which rules a toi_expected row meets. dry = his streak without a point (see streak)."""
    line = lambda s: int(s[1]) if s[:1] == "L" and s[1:].isdigit() else None
    now, usual = line(r["slot"]), line(r["usual_slot"])
    out = ["drop"] if now and usual and now > usual else []
    out += ["cold"] if out and dry is not None and dry >= COLD else []
    return out + (["pp1"] if r["pp"] == "PP1" and r["usual_pp"] != "PP1" and r["usual_slot"] else [])


def _utc(s):
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t.astimezone(timezone.utc)  # a time without a zone is this computer's local time


def bets():
    with open(DATA / "toi_expected.csv", encoding="utf-8", newline="") as f:
        toi = list(csv.DictReader(f))
    prices, start = defaultdict(list), {}
    with open(DATA / "model_market.csv", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if float(r["point"]) == 0.5:
                com = _utc(r["commence"])
                k = ((com - timedelta(hours=6)).date().isoformat(), r["player_id"])
                prices[k].append((_utc(r["logged_at"]), r))
                start[k] = com
    done, out, results, past = set(), [], {}, histories()
    for r in sorted(toi, key=lambda r: (r["lines_updated"], r["logged_at"])):
        k = (r["day"], r["player_id"])
        if k not in start:
            continue
        seen = _utc(r["logged_at"])
        if seen > start[k]:  # rebuilt after the game (toicheck.backfill)
            seen = _utc(r["lines_updated"])
        dry = streak(past.get(r["player_id"], []), r["day"])
        for g in groups(r, dry):
            if (k, g) in done:
                continue
            x = sorted((q for q in prices[k] if seen - timedelta(minutes=5) <= q[0] < start[k]), key=lambda q: q[0])
            x = [q for t, q in x if t - x[0][0] <= timedelta(minutes=10)]
            if not x:
                continue
            done.add((k, g))
            best = max(x, key=lambda q: float(q[SIDE[g]] or 0))
            over = sum(float(q["market_p"]) for q in x) / len(x)
            p = over if SIDE[g] == "over" else 1 - over
            gid = best["event_id"].split("-", 1)[-1]
            if gid not in results:
                path = PROCESSED / f"{gid}.json"
                results[gid] = {str(q["id"]): q["pts"] for q in json.loads(path.read_text(encoding="utf-8"))["players"]} if path.exists() else None
            pts, status, profit = "", "pending", ""
            if results[gid] is not None:
                pts = results[gid].get(r["player_id"])
                win = pts is not None and (pts >= 1) == (SIDE[g] == "over")
                status = "void" if pts is None else "win" if win else "loss"
                profit = 0 if pts is None else round(float(best[SIDE[g]]) - 1, 2) if win else -1
            out.append({"day": r["day"], "group": g, "team": r["team"], "player": r["player"],
                        "change": f"{r['usual_slot']}/{r['usual_pp']} -> {r['slot']}/{r['pp']}", "side": SIDE[g], "dry": "" if dry is None else dry,
                        "book": best["book"], "price": float(best[SIDE[g]]), "market_p": round(p, 4), "status": status,
                        "pts": "" if pts is None else pts, "profit": profit, "event_id": best["event_id"]})
    return sorted(out, key=lambda b: (b["day"], b["group"], b["team"]))


def _range(rows, f):
    """90% range of the mean, drawing whole games."""
    g = defaultdict(list)
    for r in rows:
        g[r["event_id"]].append(f(r))
    g, rnd, m = list(g.values()), random.Random(1), []
    for _ in range(500):
        z = [v for _ in g for v in rnd.choice(g)]
        m.append(sum(z) / len(z))
    m.sort()
    return m[25], m[474]


def report(log=print):
    rows = bets()
    if rows:
        with open(OUT, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    log(f"\nRole-change test (rules fixed 27 Dec 2026, paper only, games from {START}):")
    for g in SIDE:
        for new in (True, False):
            x = [r for r in rows if r["group"] == g and (r["day"] >= START) == new]
            d = [r for r in x if r["status"] in ("win", "loss")]
            head = f"  {NAME[g]:44} " if new else "    (before the start, does not count)          "
            wait = sum(r["status"] == "pending" for r in x)
            if not d:
                log(head + f"0 of {DECIDE[g]} settled" + (f", {wait} waiting" if wait else ""))
                continue
            edge = lambda r: 100 * ((r["status"] == "win") - r["market_p"])
            n, (lo, hi) = len(d), _range(d, edge)
            log(head + (f"{n} of {DECIDE[g]} settled" if new else f"{n} settled") + (f", {wait} waiting" if wait else "")
                + f"; won {sum(r['status'] == 'win' for r in d) / n:.1%}, market said {sum(r['market_p'] for r in d) / n:.1%}"
                f" -> {sum(map(edge, d)) / n:+.1f} points (90% {lo:+.1f} to {hi:+.1f}); {sum(r['profit'] for r in d):+.2f}u,"
                f" {sum(r['profit'] for r in d) / n:+.1%} per bet")
            if new and n >= DECIDE[g]:
                log("    DECIDE NOW: " + ("keep the rule" if lo > 0 and sum(r["profit"] for r in d) > 0 else "drop the rule"))
    return rows


if __name__ == "__main__":
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for b in report():
        if b["day"] >= START:
            print(f"    {b['day']} {b['team']} {b['player']:24} {b['change']:20} {b['group']:4} {b['side']:5} @{b['price']:.2f} {b['book']:6} {b['status']} {b['pts']}")
