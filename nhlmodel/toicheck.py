"""Ice time: what the reported lines said a player would play vs what he played.

When a team's lines for tonight come in, the watcher writes each player's usual ice time (his
recent EV + PP minutes), the ice time the new slot implies (the full shift, before the line weight)
and the slots, to data/toi_expected.csv. After the game the shift data has the real minutes.

`py -m nhlmodel toi` compares them:
  - moved players: did the minutes move the way the lines said, and by how much of the
    implied change? (the share that holds is what model.line_weight should be, for ice time)
  - real demotions (edges.demoted, the rule for unders): did they really play less?
  - logged picks: usual / expected / actual minutes per pick.
Coaches reshuffle lines during games, so a reported demotion is worth only what holds on the ice.
"""
import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

from . import model as M

DATA = Path(__file__).resolve().parent.parent / "data"
FILE = DATA / "toi_expected.csv"
FIELDS = ["day", "team", "opp", "player_id", "player", "slot", "usual_slot", "pp", "usual_pp",
          "toi_base", "toi_exp", "lines_updated", "logged_at"]


def _row(day, team, opp, r, updated):
    b = r["base"]["ev_toi"] + r["base"]["pp_toi"]
    full = r["lines"]["ev_toi_full"] + r["lines"]["pp_toi_full"]  # the slot's own implied minutes
    return {"day": day, "team": team, "opp": opp, "player_id": r["id"], "player": r["name"],
            "slot": r["slot"], "usual_slot": r.get("usual_slot") or "", "pp": r["pp"],
            "usual_pp": r.get("usual_pp") or "", "toi_base": round(b / 60, 2), "toi_exp": round(full / 60, 2),
            "lines_updated": updated, "logged_at": datetime.now().isoformat(timespec="seconds")}


def record(day, team, opp, rows, updated):
    """Append one row per player for tonight's report (the latest row per day/team/player counts)."""
    new = not FILE.exists()
    with open(FILE, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow(_row(day, team, opp, r, updated))


def backfill(log=print):
    """Rebuild rows from the saved lines files of past days (the last report before each game,
    if it was posted on game day and is not the 'Last Game' page)."""
    from . import news
    from .ingest import load_games
    from .model import Model
    games = load_games()
    have = {(r["day"], r["team"]) for r in _read()}
    n = 0
    for d in sorted((DATA / "lines").iterdir()):
        day = d.name
        todo = []
        for f in sorted(d.glob("*.json")):
            team = f.stem
            if (day, team) in have:
                continue
            st = json.loads(f.read_text(encoding="utf-8"))
            src = (st.get("meta", {}).get("source_name") or "").lower()
            up = st.get("updated")
            if not up or src.startswith("last game"):
                continue
            et = (datetime.fromisoformat(up.replace("Z", "+00:00")) - timedelta(hours=5)).date().isoformat()
            g = next((g for g in games if g["date"] == day and team in (g["home"], g["away"])), None)
            if et != day or g is None:
                continue
            todo.append((team, st, g))
        if not todo:
            continue
        m = Model(games, asof=day)
        for team, st, g in todo:
            opp = g["away"] if g["home"] == team else g["home"]
            lu = dict(st["lineup"])
            lu["opp"] = opp
            try:
                lu = news.order_by_toi(lu, m)
                rows = m.project_lineup(lu)
            except KeyError as e:
                log(f"  {day} {team}: skipped ({e})")
                continue
            record(day, team, opp, rows, st["updated"])
            n += 1
    log(f"toi backfill: {n} team reports added")


def _read():
    if not FILE.exists():
        return []
    with open(FILE, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    latest = {}
    for r in rows:  # last report before the game wins
        latest[(r["day"], r["team"], r["player_id"])] = r
    return list(latest.values())


def actuals():
    """{(day, player_id): minutes EV + PP} from finished games."""
    from .ingest import load_games
    out = {}
    for g in load_games():
        for p in g["players"]:
            out[(g["date"], str(p["id"]))] = (p["ev_sec"] + p["pp_sec"]) / 60
    return out


def joined():
    act = actuals()
    out = []
    for r in _read():
        a = act.get((r["day"], str(r["player_id"])))
        if a is None:
            continue
        r = dict(r, toi_actual=round(a, 2), toi_base=float(r["toi_base"]), toi_exp=float(r["toi_exp"]))
        out.append(r)
    return out


def for_pick(rows=None):
    """{(day, player_id): (usual, expected, actual)} for the settle report."""
    return {(r["day"], str(r["player_id"])): (r["toi_base"], r["toi_exp"], r["toi_actual"]) for r in (rows or joined())}


def report(log=print, min_move=1.5):
    from . import edges
    rows = joined()
    if not rows:
        log("Ice time check: no finished games with recorded lines yet.")
        return
    log(f"Ice time check ({len(rows)} player-games with tonight's lines, "
        f"{min(r['day'] for r in rows)} to {max(r['day'] for r in rows)}). Minutes = EV + PP.")

    def block(name, rs):
        if not rs:
            log(f"  {name:34} none yet")
            return
        n = len(rs)
        b = sum(r["toi_base"] for r in rs) / n
        e = sum(r["toi_exp"] for r in rs) / n
        a = sum(r["toi_actual"] for r in rs) / n
        same = sum((r["toi_actual"] - r["toi_base"]) * (r["toi_exp"] - r["toi_base"]) > 0 for r in rs) / n
        held = (a - b) / (e - b) if abs(e - b) > 1e-9 else float("nan")
        log(f"  {name:34} n={n:4}  usual {b:5.1f}  lines said {e:5.1f}  played {a:5.1f}  "
            f"moved the lines' way {same:4.0%}  share of the change that held {held:+.0%}")

    up = [r for r in rows if r["toi_exp"] - r["toi_base"] >= min_move]
    dn = [r for r in rows if r["toi_base"] - r["toi_exp"] >= min_move]
    still = [r for r in rows if abs(r["toi_exp"] - r["toi_base"]) < min_move]
    block(f"lines said +{min_move} min or more", up)
    block(f"lines said -{min_move} min or more", dn)
    dem = []
    for r in rows:
        x = {"slot": r["slot"], "usual_slot": r["usual_slot"], "pp": r["pp"], "usual_pp": r["usual_pp"],
             "toi_full_diff": (r["toi_exp"] - r["toi_base"]) * 60}
        if edges.demoted(x):
            dem.append(r)
    block("real demotions (rule for unders)", dem)
    n = len(still)
    if n:
        a = sum(abs(r["toi_actual"] - r["toi_base"]) for r in still) / n
        log(f"  {'no big change said':34} n={n:4}  usual vs played differ by {a:.1f} min on average (game-to-game noise)")
    log(f"  (the model trusts {M.TOP_WEIGHT:.0%} of a change to first line + PP1, {M.OTHER_WEIGHT:.0%} of any other; "
        "'share that held' is what the games say)")
    if dem:
        log("  real demotions, one by one:")
        for r in sorted(dem, key=lambda r: r["day"])[-15:]:
            log(f"    {r['day']} {r['team']} {r['player'][:22]:22} {r['usual_slot']}/{r['usual_pp']} -> {r['slot']}/{r['pp']}"
                f"  usual {r['toi_base']:.1f}  said {r['toi_exp']:.1f}  played {r['toi_actual']:.1f}")
