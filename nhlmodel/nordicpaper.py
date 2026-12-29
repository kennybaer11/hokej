"""Liiga and SHL paper tips from line changes, log only:  py -m nhlmodel.nordicpaper   (settle + results)

The Extraliga's rule (elhpaper.py), unchanged: when the probe (nordicprobe.py) sees a line-up, every skater with 5+ games
who is on another line than in his team's last game gets
    p = 1/2 x his season 1+ point rate + 1/2 x the season 1+ rate of his new line (forwards / D apart)
moved up -> '1+ point', moved down -> 'no point', logged once per game, player and side when Betano's price gives
EV = p x price - 1 >= 3%, before faceoff. Flat 1-unit stakes; nothing goes to Telegram or betken.

What the season says so far (295 Liiga and 177 SHL games, 28 Dec 2026): only SHL players dropped two or more lines scored
clearly less than their own rate (18% against 30%, 142 cases); moving up showed no usable effect in either league and
Liiga's drops hardly any. So the report keeps league, direction and size apart: 'SHL no point, 2+ lines' is the real test, the
rest is there to compare. On 28 Dec Betano moved none of 112 SHL prices by more than 5% after the line-ups.
Files: data/nordic_paper.csv (tips), data/nordic_paper_results.csv (settled).
"""
import csv
import statistics
from collections import defaultdict
from datetime import date, datetime

from . import nordic as N
from .api import DATA
from .elhstudy import norm

PICKS, RESULTS, PRICES = DATA / "nordic_paper.csv", DATA / "nordic_paper_results.csv", DATA / "nordic_betano.csv"
MIN_EV, MIN_GP, LINE_WEIGHT = 0.03, 5, 0.5
FIELDS = ["logged_at", "date", "faceoff", "lg", "id", "game", "slug", "team", "player", "pid", "pos", "prev_line", "line",
          "side", "price", "p_est", "p_book", "ev", "own_rate", "gp"]


def read(path):
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def name_key(name):
    return tuple(sorted(norm(name).replace("-", " ").split()))


class Model:
    """Season-to-date 1+ rates per player and per line of one league, from games before `before`."""

    def __init__(self, lg, before, get=True):
        from .nordicstudy import load
        hits, by_line = defaultdict(list), defaultdict(list)
        for r in load(lg, get)[0]:
            if r["date"] < before:
                hits[(r["team"], str(r["pid"]))].append(r["pts"] >= 1)
                if r["line"] < N.EXTRA:
                    by_line[(r["pos"], min(r["line"], 4))].append(r["pts"] >= 1)
        self.hits, self.line_rate = hits, {k: statistics.mean(v) for k, v in by_line.items()}

    def movers(self, g, rows, last):
        """rows = today's skaters (nordic line-up), last = {team: {player id: line}} of the teams' previous games."""
        out = []
        for r in rows:
            team = g["home"] if r["side"] == "h" else g["away"]
            old, h = last.get(team, {}).get(r["pid"]), self.hits.get((team, str(r["pid"])), [])
            rate = self.line_rate.get((r["pos"], min(r["line"], 4)))
            if not old or max(old, r["line"]) >= N.EXTRA or old == r["line"] or len(h) < MIN_GP or rate is None:
                continue
            own = sum(h) / len(h)
            out.append({"team": team, "player": r["name"], "pid": str(r["pid"]), "pos": r["pos"], "prev_line": old,
                        "line": r["line"], "side": "over" if r["line"] < old else "under",
                        "p_over": (1 - LINE_WEIGHT) * own + LINE_WEIGHT * rate, "own_rate": round(own, 3), "gp": len(h)})
        return out


def check(g, movers, slug, offers, now, log=print):
    """Log a tip for every mover whose Betano price clears MIN_EV. Returns the new tips."""
    if now >= g["start"]:
        return []
    done = {(r["lg"], r["id"], r["pid"], r["side"]) for r in read(PICKS)}
    by_name, new = {name_key(n): q for n, q in offers.items()}, []
    for m in movers:
        q = next((q for q in by_name.get(name_key(m["player"]), []) if float(q["point"]) == 0.5), None)
        if not q or not q.get(m["side"]) or (g["lg"], str(g["id"]), m["pid"], m["side"]) in done:
            continue
        price, p = float(q[m["side"]]), m["p_over"] if m["side"] == "over" else 1 - m["p_over"]
        if p * price - 1 < MIN_EV:
            continue
        book = ""
        if q.get("over") and q.get("under"):
            book = round((1 / price) / (1 / q["over"] + 1 / q["under"]), 4)
        new.append({**{k: m[k] for k in FIELDS if k in m}, "logged_at": f"{now:%Y-%m-%d %H:%M}", "date": f"{g['start']:%Y-%m-%d}",
                    "faceoff": f"{g['start']:%H:%M}", "lg": g["lg"], "id": g["id"], "game": f"{g['home']} - {g['away']}", "slug": slug,
                    "price": price, "p_est": round(p, 4), "p_book": book, "ev": round(p * price - 1, 4)})
    if new:
        head = not PICKS.exists()
        with open(PICKS, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, FIELDS)
            if head:
                w.writeheader()
            w.writerows(new)
    for r in new:
        log(f"{N.NAMES[r['lg']]} PAPER TIP {r['game']} {r['player']} ({r['team']} {r['pos']} line {r['prev_line']}->{r['line']}) "
            f"{'1+ point' if r['side'] == 'over' else 'no point'} @ {r['price']} Betano, est {r['p_est']:.0%}, EV {r['ev']:+.0%}")
    return new


def settle(log=print):
    """Settles from the league's box scores (overtime counts, shootout does not; not in the line-up = void)."""
    tips = read(PICKS)
    if not tips:
        return []
    today, games = date.today().isoformat(), {}
    for lg in {t["lg"] for t in tips if t["date"] < today}:
        for x in N.finished(lg):
            if any(t["lg"] == lg and t["id"] == str(x[0]) for t in tips):
                games[(lg, str(x[0]))] = N.game(lg, *x)
    prices = defaultdict(list)
    slugs = {t["slug"] for t in tips}
    for x in read(PRICES):
        if x["slug"] in slugs and float(x["line"]) == 0.5:
            prices[(x["slug"], name_key(x["player"]))].append(x)
    for t in tips:
        g = games.get((t["lg"], t["id"]))
        t.update(status="pending", pts="", profit="", close_price="", clv="")
        if g and not g["lost"]:
            r = next((r for r in g["rows"] if str(r["pid"]) == t["pid"] and t["team"] == g["home" if r["side"] == "h" else "away"]), None)
            if r is None:
                t.update(status="void", profit=0.0)
            else:
                won = (r["pts"] >= 1) == (t["side"] == "over")
                t.update(status="win" if won else "loss", pts=r["pts"], profit=round(float(t["price"]) - 1, 2) if won else -1.0)
        late = [x for x in prices[(t["slug"], name_key(t["player"]))]
                if t["logged_at"] < x["ts"] < f"{t['date']} {t['faceoff']}" and x[t["side"]]]
        if late:
            c = float(max(late, key=lambda x: x["ts"])[t["side"]])
            t.update(close_price=c, clv=round(float(t["price"]) / c - 1, 4))
    with open(RESULTS, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, FIELDS + ["status", "pts", "profit", "close_price", "clv"])
        w.writeheader()
        w.writerows(tips)
    for lg in ("se", "fi"):
        for side, what in (("under", "no point"), ("over", "1+ point")):
            for big in (True, False):
                x = [t for t in tips if t["lg"] == lg and t["side"] == side and (abs(int(t["line"]) - int(t["prev_line"])) >= 2) == big]
                d = [t for t in x if t["status"] in ("win", "loss")]
                if x:
                    log(f"{N.NAMES[lg]} paper, {what}, {'2+ lines' if big else '1 line'}: {len(x)} logged, {len(d)} settled, "
                        f"{sum(t['status'] == 'win' for t in d)} won ({sum(1 / float(t['price']) for t in d):.1f} to break even), "
                        f"{sum(t['profit'] for t in d):+.2f}u")
    return tips


def main():
    for t in settle():
        print(f"{t['date']} {N.NAMES[t['lg']]:5} {t['game']:34} {t['player']:24} {t['pos']} {t['prev_line']}->{t['line']} "
              f"{'1+' if t['side'] == 'over' else 'no pt':5} @{float(t['price']):5.2f} EV {float(t['ev']):+.0%} close {t['close_price'] or '-':>5}  {t['status']} {t['pts']}")


if __name__ == "__main__":
    main()
