"""Walk-forward backtest of P(1+ point).

For each game day, the model is fit only on earlier games. Three forecasts per skater:
  naive : recency-weighted points per game -> Poisson
  base  : model with the player's own recent TOI and on-ice rates (no lineup info)
  lines : model told the lines / PP units actually used that night (proxy for line rushes)
The 'changed' subset is where the lineup moved the forecast by >= 5 points of probability:
the situations a line-change strategy would bet on.
"""
import math
from collections import defaultdict

from .model import Model, lineup_from_game


def _ll(p, y):
    p = min(max(p, 1e-6), 1 - 1e-6)
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def _prev(d):
    from datetime import date, timedelta
    return (date.fromisoformat(d) - timedelta(days=1)).isoformat()


def run(games, start, end="9999-12-31", min_gp=5, log=print, goalie_starter=True, context=True, **model_kw):
    """goalie_starter: tell the model the opponent's actual starting goalie (announced before
    games, so fair to use)."""
    from . import goalies as G
    gdata = G.load()
    model_kw.setdefault("goalies", gdata)
    days = sorted({g["date"] for g in games if start <= g["date"] <= end})
    played = defaultdict(set)
    for g in games:
        played[g["home"]].add(g["date"])
        played[g["away"]].add(g["date"])
    by_day = defaultdict(list)
    for g in games:
        by_day[g["date"]].append(g)
    recs = []
    for n, d in enumerate(days, 1):
        m = Model(games, asof=d, **model_kw)
        for g in by_day[d]:
            for ab in (g["home"], g["away"]):
                lu = lineup_from_game(g, ab, names=False)
                lu["forwards"] = [x for x in lu["forwards"] if all(p in m.info for p in x)]
                lu["defense"] = [x for x in lu["defense"] if all(p in m.info for p in x)]
                lu["pp1"] = [p for p in lu["pp1"] if p in m.info]
                lu["pp2"] = [p for p in lu["pp2"] if p in m.info]
                opp = lu["opp"]
                if context:
                    lu["home"], lu["b2b"] = ab == g["home"], _prev(d) in played[ab]
                if goalie_starter and str(g["game_id"]) in gdata:
                    lu["opp_goalie"] = gdata[str(g["game_id"])]["teams"].get(opp, {}).get("starter")
                proj = {x["id"]: x for x in m.project_lineup(lu)}
                for r in g["players"]:
                    x = proj.get(r["id"])
                    if r["team"] != ab or x is None or m.p[r["id"]]["n"] < min_gp:
                        continue
                    naive = 1 - math.exp(-m.rates(r["id"])["ppg"])
                    recs.append({"y": int(r["pts"] >= 1), "naive": naive, "team": ab, "pid": r["id"], "date": d,
                                 "base": x["base"]["p1"], "lines": x["lines"]["p1"],
                                 "lam": x["lines"]["lam"], "pts": r["pts"], "g_adj": x["g_adj"],
                                 "home": ab == g["home"], "b2b": _prev(d) in played[ab],
                                 "opp_b2b": _prev(d) in played[opp], "ctx": x.get("ctx", 1.0)})
        if n % 10 == 0:
            log(f"  {n}/{len(days)} days")
    return recs


def report(recs, log=print):
    def block(title, rs):
        if not rs:
            return
        log(f"\n{title}  (n={len(rs)}, actual 1+ pt rate {sum(r['y'] for r in rs) / len(rs):.3f})")
        log(f"  {'model':6} {'logloss':>8} {'brier':>7} {'mean p':>7}")
        for k in ("naive", "base", "lines"):
            ll = sum(_ll(r[k], r["y"]) for r in rs) / len(rs)
            br = sum((r[k] - r["y"]) ** 2 for r in rs) / len(rs)
            mp = sum(r[k] for r in rs) / len(rs)
            log(f"  {k:6} {ll:8.4f} {br:7.4f} {mp:7.3f}")

    block("ALL PLAYERS", recs)
    block("LINE-CHANGE SPOTS (|lines - base| >= 0.05)", [r for r in recs if abs(r["lines"] - r["base"]) >= 0.05])
    up = [r for r in recs if r["lines"] - r["base"] >= 0.05]
    dn = [r for r in recs if r["base"] - r["lines"] >= 0.05]
    for name, rs in (("promoted", up), ("demoted", dn)):
        if rs:
            log(f"  {name:9} n={len(rs):5}  base {sum(r['base'] for r in rs) / len(rs):.3f}"
                f"  lines {sum(r['lines'] for r in rs) / len(rs):.3f}  actual {sum(r['y'] for r in rs) / len(rs):.3f}")

    log("\nCalibration (lines model)")
    log(f"  {'bucket':12} {'n':>6} {'pred':>6} {'actual':>7}")
    edges = [0, .2, .3, .4, .5, .6, .7, 1.01]
    for lo, hi in zip(edges, edges[1:]):
        rs = [r for r in recs if lo <= r["lines"] < hi]
        if rs:
            log(f"  {lo:.1f}-{min(hi, 1):.1f}     {len(rs):6} {sum(r['lines'] for r in rs) / len(rs):6.3f}"
                f" {sum(r['y'] for r in rs) / len(rs):7.3f}")
