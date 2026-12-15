"""Test the market team-goals factor on games logged since it was added (data/team_goals.csv).

For each finished game the model's and the market's expected goals for each team are compared
with the goals actually scored (all goals except shootout). Score = Poisson log-likelihood.
After removing the average market/model level gap, blends with weight 0 (model only) to 1
(market only) are scored; the best weight is what watch.TG_WEIGHT should be.
"""
import csv
import math

from . import ingest
from .watch import TEAM_GOALS, TG_WEIGHT


def _ll(mu, k):
    return k * math.log(mu) - mu - math.lgamma(k + 1)


def report(log=print):
    if not TEAM_GOALS.exists():
        log("No team-goal prices logged yet (the watcher logs them from Betano's team totals).")
        return
    with open(TEAM_GOALS, encoding="utf-8", newline="") as f:
        last = {}
        for r in csv.DictReader(f):
            last[(r["day"], r["team"])] = r  # last price before the game
    goals = {}
    for g in ingest.load_games():
        for ab, tv in g["teams"].items():
            goals[(g["game_id"], ab)] = sum(tv.get(k, 0) for k in ("ev_gf", "pp_gf", "sh_gf", "oth_gf"))
    rows = [(float(r["market"]), float(r["model"]), goals[(int(r["game_id"]), r["team"])])
            for r in last.values() if r["game_id"] and (int(r["game_id"]), r["team"]) in goals]
    if not rows:
        log(f"{len(last)} team-games logged, none finished and processed yet (run `update` first).")
        return
    norm = math.exp(sum(math.log(m / x) for m, x, _ in rows) / len(rows))
    log(f"{len(rows)} finished team-games.  mean goals {sum(k for *_, k in rows) / len(rows):.2f}, "
        f"market {sum(m for m, *_ in rows) / len(rows):.2f}, model {sum(x for _, x, _ in rows) / len(rows):.2f}")
    log(f"{'weight':>7} {'log-lik / team-game':>20}")
    best = None
    for wgt in (0, .25, .5, .75, 1):
        ll = 0.0
        for m, x, k in rows:
            mu = x * norm * ((m / (x * norm)) ** wgt)
            ll += _ll(mu, k)
        ll /= len(rows)
        best = max(best or (ll, wgt), (ll, wgt))
        log(f"{wgt:7.2f} {ll:20.4f}" + ("   <- in use" if abs(wgt - TG_WEIGHT) < 1e-9 else ""))
    log(f"best weight so far: {best[1]}  (needs a few hundred team-games before it means much)")
