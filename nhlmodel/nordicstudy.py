"""Liiga and SHL line-change study:  py -m nhlmodel.nordicstudy [--fetch]

The same questions as elhstudy.py asks for the Extraliga: does a skater who moved up (down) a line since his
team's previous game score more (less) often than his own season rate says, and how good is the estimate
"half his own rate, half the rate of his new line"? Lines are those of the league's page after the game.
--fetch downloads the finished games that are missing (small files in data/nordic/).
"""
import statistics
import sys
from collections import defaultdict
from datetime import date

from . import elhstudy
from . import nordic as N


def load(lg, get=False):
    """Skater-games in the shape elhstudy works with; a game with a goal scorer missing is left out."""
    data, bad = [], 0
    for x in N.finished(lg):
        g = N.game(lg, *x, get=get)
        if not g:
            continue
        sides = {s: sum(r["side"] == s and r["line"] < N.EXTRA for r in g["rows"]) for s in "ha"}
        if min(sides.values()) < 15:
            bad += 1
            continue
        for r in g["rows"]:
            data.append({"team": g["home"] if r["side"] == "h" else g["away"], "pid": r["pid"], "name": r["name"],
                         "pos": r["pos"], "line": r["line"], "pts": r["pts"], "g": 0,
                         "date": date.fromisoformat(g["date"]), "game": f'{g["home"]}-{g["away"]}', "oid": g["id"]})
    return elhstudy.with_history(data), bad


def estimates(data):
    """Movers with 5+ games: how often they scored against own rate and the half-and-half estimate. The line's
    rate is taken only from games before that day, as a live estimate would have to."""
    days, seen, groups = sorted({r["date"] for r in data}), defaultdict(lambda: [0, 0]), defaultdict(list)
    by_day = defaultdict(list)
    for r in data:
        by_day[r["date"]].append(r)
    for d in days:
        for r in by_day[d]:
            n, hit = seen[(r["pos"], r["line"])]
            if r["gp_before"] < 5 or not r["prev_line"] or r["line"] == r["prev_line"] or n < 50:
                continue
            est = (r["rate_before"] + hit / n) / 2
            step = r["prev_line"] - r["line"]
            groups[(r["pos"], "up" if step > 0 else "down", min(abs(step), 2))].append((r["pts"] >= 1, r["rate_before"], est))
        for r in by_day[d]:
            seen[(r["pos"], r["line"])][0] += 1
            seen[(r["pos"], r["line"])][1] += r["pts"] >= 1
    print("\nmovers against an estimate made only from earlier games:")
    for pos in "FD":
        for way in ("up", "down"):
            for k in (1, 2, 0):
                x = [y for s in ((k,) if k else (1, 2)) for y in groups[(pos, way, s)]]
                if len(x) < 10:
                    continue
                a, o, e = (statistics.mean(y[i] for y in x) for i in range(3))
                se = (a * (1 - a) / len(x)) ** 0.5
                print(f"   {pos} {way:4} {('all', '1 line', '2+ lines')[k]:8} n={len(x):4}  scored {a:.1%} (±{2 * se:.1%})  "
                      f"own rate {o:.1%}  half and half {e:.1%}")


def main():
    for lg in ("fi", "se"):
        data, bad = load(lg, "--fetch" in sys.argv)
        print(f"\n===== {N.NAMES[lg]} (games left out for an incomplete lineup: {bad})")
        elhstudy.report(data)
        estimates(data)


if __name__ == "__main__":
    main()
