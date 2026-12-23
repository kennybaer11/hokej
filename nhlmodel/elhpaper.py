"""Czech Extraliga paper picks from line changes:  py -m nhlmodel.elhpaper   (settle + results)

Based on the lineup study (nhlmodel/elhstudy.py, 189 games of 2026-27): a forward or defenceman
moved up a line scores more than his own season rate says, one moved down less, and Betano barely
moves its player-points prices when the lineups come out (about 55 min before faceoff).

When the lineup probe (nhlmodel/elhprobe.py) sees a game's lineup, every skater with 5+ games who
changed line since his team's previous game gets an estimate of his 1+ point chance:
    p = 1/2 x his season 1+ rate + 1/2 x the season 1+ rate of his new line (forwards / D apart)
(in the study, movers up still beat that and movers down fell below it, so it is cautious).
Moved up -> '1+ point' (over 0.5), moved down -> 'no point' (under 0.5), logged once per
game/player/side when Betano's price gives EV = p x price - 1 >= 3%. Flat 1-unit paper stakes.

Settled the next day from the hokej.cz commentary (overtime counts, shootout does not); the
closing price is the probe's last Betano read before faceoff.
Files: data/elh_paper.csv (picks), data/elh_paper_results.csv (settled).
"""
import csv
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta

from . import elhstudy
from .api import DATA

PICKS = DATA / "elh_paper.csv"
RESULTS = DATA / "elh_paper_results.csv"
PRICES = DATA / "elh_betano.csv"
MIN_EV, MIN_GP, LINE_WEIGHT = 0.03, 5, 0.5
FIELDS = ["logged_at", "date", "faceoff", "game", "oid", "hid", "slug", "team", "player", "pid", "pos",
          "prev_line", "line", "side", "price", "p_est", "p_book", "ev", "own_rate", "gp"]
# Betano's match URL words for each hokej.cz team shortcut
SLUG = {"CEB": "ceske-budejovice", "KLA": "kladno", "KOM": "kometa", "KVA": "karlovy-vary", "LIB": "liberec",
        "LIT": "litvinov", "MBL": "mlada-boleslav", "MHK": "hradec", "OLO": "olomouc", "PCE": "pardubice",
        "PLZ": "plzen", "SPA": "sparta", "TRI": "trinec", "VIT": "vitkovice"}


class Model:
    """Season-to-date 1+ rates per player and per line, and every team's last lineup."""

    def __init__(self, until, fetch=True, log=print):
        _, data = elhstudy.build(fetch, until)
        elhstudy.with_history(data)
        hits = defaultdict(list)
        self.line_rate = {}
        by_line = defaultdict(list)
        last = {}
        for r in sorted(data, key=lambda r: (r["date"], r["oid"])):
            hits[r["pid"]].append(r["pts"] >= 1)
            by_line[(r["pos"], min(r["line"], 4))].append(r["pts"] >= 1)
            last.setdefault(r["team"], {})
            if last[r["team"]].get("_oid") != r["oid"]:
                last[r["team"]] = {"_oid": r["oid"]}
            last[r["team"]][r["pid"]] = r["line"]
        self.hits = hits
        self.line_rate = {k: statistics.mean(v) for k, v in by_line.items()}
        self.last_lineup = last
        log(f"elh paper model: {len({r['oid'] for r in data})} games through {until}, {len(hits)} players")

    def movers(self, team, side_roster):
        """Skaters in today's lineup (one team's part of the onlajny roster file) who changed line."""
        out = []
        prev = self.last_lineup.get(team, {})
        # 'attended' is filled in only once the game is on: before faceoff nobody has it, and filtering on it
        # hid every line change until 23 Dec 2026 (8 games, 0 movers; the same files later showed 30+)
        played = any(p.get("attended") for p in (side_roster or {}).values())
        for slot, p in (side_roster or {}).items():
            if p.get("position") == "GK" or len(slot) != 3 or (played and not p.get("attended", True)):
                continue
            pid, line, pos = p["id"], int(slot[1]), "D" if slot[0] == "2" else "F"
            pl, h = prev.get(pid), self.hits.get(pid, [])
            if pl is None or pl == line or len(h) < MIN_GP:
                continue
            own = sum(h) / len(h)
            p_est = (1 - LINE_WEIGHT) * own + LINE_WEIGHT * self.line_rate[(pos, min(line, 4))]
            out.append({"team": team, "player": f'{p.get("name", "")} {p.get("surname", "")}'.strip(),
                        "surname": p.get("surname", ""), "pid": pid, "pos": pos, "prev_line": pl, "line": line,
                        "side": "over" if line < pl else "under", "p_over": p_est, "own_rate": own, "gp": len(h)})
        return out


def slug_for(game, slugs):
    home, away = game["game"].split("-")
    hit = [s for s in slugs if SLUG.get(home, "#") in s and SLUG.get(away, "#") in s]
    return hit[0] if len(hit) == 1 else None


def _logged():
    if not PICKS.exists():
        return set()
    with open(PICKS, encoding="utf-8", newline="") as f:
        return {(r["oid"], r["pid"], r["side"]) for r in csv.DictReader(f)}


def _find(offers, m):
    n = elhstudy.norm(m["player"])
    if n in {elhstudy.norm(k): k for k in offers}:
        return offers[{elhstudy.norm(k): k for k in offers}[n]]
    sur = elhstudy.norm(m["surname"])
    hit = [k for k in offers if elhstudy.norm(k).split(" ")[-1] == sur.split(" ")[-1]]
    return offers[hit[0]] if len(hit) == 1 else None


def check(game, movers, slug, offers, now, log=print):
    """Log a paper pick for every mover whose Betano price clears MIN_EV. Returns the new picks."""
    if now >= game["start"]:
        return []
    done, new = _logged(), []
    for m in movers:
        if (str(game["oid"]), str(m["pid"]), m["side"]) in done:
            continue
        q = next((q for q in (_find(offers, m) or []) if float(q["point"]) == 0.5), None)
        if not q or not q.get(m["side"]):
            continue
        price = float(q[m["side"]])
        p = m["p_over"] if m["side"] == "over" else 1 - m["p_over"]
        ev = p * price - 1
        p_book = None
        if q.get("over") and q.get("under"):
            po = (1 / q["over"]) / (1 / q["over"] + 1 / q["under"])
            p_book = po if m["side"] == "over" else 1 - po
        if ev < MIN_EV:
            continue
        row = {"logged_at": f"{now:%Y-%m-%d %H:%M}", "date": f"{game['start']:%Y-%m-%d}",
               "faceoff": f"{game['start']:%H:%M}", "game": game["game"], "oid": game["oid"], "hid": game["hid"],
               "slug": slug, "team": m["team"], "player": m["player"], "pid": m["pid"], "pos": m["pos"],
               "prev_line": m["prev_line"], "line": m["line"], "side": m["side"], "price": price,
               "p_est": round(p, 4), "p_book": "" if p_book is None else round(p_book, 4), "ev": round(ev, 4),
               "own_rate": round(m["own_rate"], 3), "gp": m["gp"]}
        new_file = not PICKS.exists()
        with open(PICKS, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, FIELDS)
            if new_file:
                w.writeheader()
            w.writerow(row)
        new.append(row)
        what = "1+ point" if m["side"] == "over" else "no point"
        log(f"ELH PAPER PICK {game['game']} {m['player']} ({m['team']} {m['pos']} line {m['prev_line']}->{m['line']}) "
            f"{what} @ {price} Betano, est {p:.0%}, EV {ev:+.0%}")
    return new


# ---------------- settle + report ----------------
def _closing(r):
    """The probe's last Betano read of this player before faceoff, after the pick."""
    if not PRICES.exists():
        return None
    start = f'{r["date"]} {r["faceoff"]}'
    best = None
    with open(PRICES, encoding="utf-8") as f:
        for x in csv.DictReader(f):
            if (x["slug"] == r["slug"] and x["line"] == "0.5" and r["logged_at"] < x["ts"] <= start
                    and elhstudy.norm(x["player"]).split(" ")[-1] == elhstudy.norm(r["player"]).split(" ")[-1]
                    and x[r["side"]]):
                if best is None or x["ts"] >= best["ts"]:
                    best = x
    return float(best[r["side"]]) if best else None


def settle(log=print, fetch=True):
    if not PICKS.exists():
        return []
    with open(PICKS, encoding="utf-8", newline="") as f:
        picks = list(csv.DictReader(f))
    today = date.today()
    days = sorted({p["date"] for p in picks if date.fromisoformat(p["date"]) < today})
    pts = {}
    if days:
        gl = [g for g in elhstudy.games(fetch, date.fromisoformat(days[-1])) if str(g["date"]) in days]
        for g in gl:
            for r in elhstudy.game_rows(g, fetch):
                pts[(str(g["oid"]), str(r["pid"]))] = r["pts"]
    out = []
    for p in picks:
        price = float(p["price"])
        k = (p["oid"], p["pid"])
        if date.fromisoformat(p["date"]) >= today or not any(o == p["oid"] for o, _ in pts):
            p["status"], p["pts"], p["profit"] = "pending", "", ""
        elif k not in pts:
            p["status"], p["pts"], p["profit"] = "void", "", 0.0  # not in the final lineup
        else:
            won = pts[k] >= 1 if p["side"] == "over" else pts[k] == 0
            p["status"], p["pts"], p["profit"] = ("win" if won else "loss"), pts[k], (price - 1 if won else -1.0)
        cp = _closing(p)
        p["close_price"], p["clv"] = ("", "") if cp is None else (cp, round(price / cp - 1, 4))
        out.append(p)
    with open(RESULTS, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, FIELDS + ["status", "pts", "profit", "close_price", "clv"])
        w.writeheader()
        w.writerows(out)
    done = [p for p in out if p["status"] in ("win", "loss")]
    clv = [float(p["clv"]) for p in out if p["clv"] != ""]
    msg = f"Extraliga paper: {len(out)} picks, {len(done)} settled"
    if done:
        msg += (f", {sum(p['status'] == 'win' for p in done)} won, profit {sum(float(p['profit']) for p in done):+.2f}u "
                f"(ROI {sum(float(p['profit']) for p in done) / len(done):+.1%})")
    if clv:
        msg += f", mean CLV {statistics.mean(clv):+.1%} (n={len(clv)})"
    log(msg)
    return out


def main():
    rows = settle()
    for p in rows:
        what = "1+" if p["side"] == "over" else "no pt"
        print(f'{p["date"]} {p["game"]:8s} {p["player"]:26s} {p["pos"]} {p["prev_line"]}->{p["line"]} {what:5s} '
              f'@{float(p["price"]):5.2f} est {float(p["p_est"]):.0%} EV {float(p["ev"]):+.0%}  '
              f'close {p["close_price"] or "-":>5}  {p["status"]:7s} {p["pts"]}')


if __name__ == "__main__":
    main()
