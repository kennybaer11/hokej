"""Czech Extraliga lineup-change study:  py -m nhlmodel.elhstudy [--fetch]

Question: is there an Extraliga player-points edge in line changes, like the NHL one?
  1. Do line changes matter?  For every skater in every game this season: his line in that game
     (from the public onlajny lineup file behind hokej.cz's "Rozestavení") vs his line in his
     team's previous game, and his points (goals + assists from the hokej.cz commentary, overtime
     included, shootout not). Compares the 1+ point rate of players moved up / down / unchanged
     against their own season-to-date rate.
  2. Do the books react?  For the games the lineup probe watched (data/elh_betano.csv), the
     players whose line changed, and whether Betano's price moved after the lineups were public.

--fetch downloads what is missing into data/elh/ (one public file per game, slowly); without it
only the cached files are used.
"""
import csv
import json
import statistics
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from . import elhtext
from .api import DATA
from .elhprobe import COMMENTARY, ROSTER, SCOREBOARD, get

CACHE = DATA / "elh"
SEASON = 2026
SEASON_START = date(2026, 9, 1)
PAUSE = 0.5  # seconds between downloads
TEAM_ALIAS = {"HKM": "MHK"}  # commentary code -> scoreboard shortcut


def _cached(name, url, fetch):
    p = CACHE / name
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    if not fetch:
        return None
    time.sleep(PAUSE)
    st, _, body = get(url)
    if st != 200:
        return None
    js = json.loads(body)
    CACHE.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(js, ensure_ascii=False), encoding="utf-8")
    return js


def games(fetch, until):
    """Finished Extraliga games from SEASON_START to `until` (inclusive), oldest first."""
    out, d = [], SEASON_START
    while d <= until:
        sb = _cached(f"sb_{d}.json", SCOREBOARD.format(d=d), fetch and d < date.today())
        for m in ((sb or {}).get("101") or {}).get("matches", []):
            if m.get("match_status") == "po zápase":
                out.append({"date": d, "time": m["time"], "oid": m["onlajny_id"], "hid": m["hokejcz_id"],
                            "home": m["home"]["shortcut"], "away": m["visitor"]["shortcut"]})
        d += timedelta(days=1)
    return out


def norm(s):
    import unicodedata
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower().strip()


def game_rows(g, fetch):
    """One row per skater: team, name, pos, line (1-4), points, goals."""
    ros = _cached(f"r_{g['oid']}.json", ROSTER.format(season=SEASON, oid=g["oid"]), fetch)
    com = _cached(f"c_{g['hid']}.json", COMMENTARY.format(season=SEASON, hid=g["hid"]), fetch)
    if com is None:
        return []
    if ros and ros.get("rosters"):
        elhtext.remember(g["home"], ros["rosters"].get("home"))
        elhtext.remember(g["away"], ros["rosters"].get("guest"))
    else:  # no lineup file for this game: the lineup text in the commentary
        x, _ = elhtext.rosters(com, g["home"], g["away"])
        if not x:
            return []
        ros = {"rosters": x}
    pts, gls = defaultdict(int), defaultdict(int)
    items = next(iter((com.get("comments") or {}).values()), [])
    for it in items:
        if it["@attributes"].get("label") != "goal" or not isinstance(it.get("details"), dict):
            continue
        t = it.get("time")
        if isinstance(t, str) and t.count(":") == 1 and int(t.split(":")[0]) >= 65:
            continue  # shootout
        det = it["details"].get("detail") or {}
        team = ((det.get("opponent") or {}).get("@attributes") or {}).get("code")
        team = TEAM_ALIAS.get(team, team)
        for i, k in enumerate(("player1", "player2", "player3")):
            a = (det.get(k) or {}).get("@attributes")
            if a and a.get("surname"):
                key = (team, norm(a.get("firstname", "")).split(" ")[0], norm(a["surname"]))
                pts[key] += 1
                if i == 0:
                    gls[key] += 1
    rows = []
    for side, team in (("home", g["home"]), ("guest", g["away"])):
        for slot, p in ((ros["rosters"].get(side)) or {}).items():
            if p.get("position") == "GK" or not p.get("attended", True) or len(slot) != 3:
                continue
            # first given name only: the lineup file may say "Nick Alexander", the commentary "Nick"
            key = (team, norm(p.get("name", "")).split(" ")[0], norm(p.get("surname", "")))
            rows.append({"team": team, "pid": p["id"], "name": f'{p.get("name", "")} {p.get("surname", "")}',
                         "pos": "D" if slot[0] == "2" else "F", "line": int(slot[1]),
                         "pts": pts.get(key, 0), "g": gls.get(key, 0)})
    return rows


def build(fetch, until):
    gl = games(fetch, until)
    data = []
    for i, g in enumerate(gl):
        rows = game_rows(g, fetch)
        for r in rows:
            r.update(date=g["date"], game=f'{g["home"]}-{g["away"]}', oid=g["oid"])
        data.extend(rows)
        if fetch and i % 25 == 0:
            print(f"  {i + 1}/{len(gl)} games", flush=True)
    return gl, data


def with_history(data):
    """Adds prev_line (player's line in his team's previous game, None if he didn't play) and
    season-to-date games / 1+ rate before this game."""
    by_team = defaultdict(list)
    for r in data:
        by_team[r["team"]].append(r)
    for team, rs in by_team.items():
        dates = sorted({(r["date"], r["oid"]) for r in rs})
        prev_of = {dates[i]: dates[i - 1] for i in range(1, len(dates))}
        line_at = {((r["date"], r["oid"]), r["pid"]): r["line"] for r in rs}
        hist = defaultdict(list)
        for d in dates:
            for r in [x for x in rs if (x["date"], x["oid"]) == d]:
                pv = prev_of.get(d)
                r["prev_line"] = line_at.get((pv, r["pid"])) if pv else None
                h = hist[r["pid"]]
                r["gp_before"], r["rate_before"] = len(h), (sum(h) / len(h) if h else None)
            for r in [x for x in rs if (x["date"], x["oid"]) == d]:
                hist[r["pid"]].append(r["pts"] >= 1)
    return data


def report(data):
    print(f"\n{len({r['oid'] for r in data})} games, {len(data)} skater-games")
    print("\n1+ point rate by line (season):")
    for pos in ("F", "D"):
        for ln in (1, 2, 3, 4):
            s = [r["pts"] >= 1 for r in data if r["pos"] == pos and r["line"] == ln]
            if s:
                print(f"   {pos} line {ln}: n={len(s):4d}  1+ {statistics.mean(s):.1%}  "
                      f"avg pts {statistics.mean(r['pts'] for r in data if r['pos'] == pos and r['line'] == ln):.2f}")
    print("\nline vs previous game, players with 5+ earlier games (actual 1+ rate vs their own rate so far):")
    groups = defaultdict(list)
    for r in data:
        if r["gp_before"] < 5 or r["rate_before"] is None:
            continue
        pl = r["prev_line"]
        if pl is None:
            k = "back in lineup"
        elif r["line"] < pl:
            k = f"moved up {pl - r['line']}" if pl - r["line"] < 2 else "moved up 2+"
        elif r["line"] > pl:
            k = f"moved down {r['line'] - pl}" if r["line"] - pl < 2 else "moved down 2+"
        else:
            k = "same line"
        groups[(r["pos"], k)].append(r)
    for pos in ("F", "D"):
        for k in ("moved up 2+", "moved up 1", "same line", "moved down 1", "moved down 2+", "back in lineup"):
            rs = groups.get((pos, k), [])
            if len(rs) < 10:
                continue
            act = statistics.mean(r["pts"] >= 1 for r in rs)
            exp = statistics.mean(r["rate_before"] for r in rs)
            se = (act * (1 - act) / len(rs)) ** 0.5
            print(f"   {pos} {k:15s} n={len(rs):4d}  actual {act:.1%}  own rate {exp:.1%}  "
                  f"diff {act - exp:+.1%} (±{2 * se:.1%})")
    # does the line add information beyond the player's own rate? fit rate by line for movers
    print("\nfor movers: actual 1+ rate vs what the new line's average rate says:")
    line_rate = {}
    for pos in ("F", "D"):
        for ln in (1, 2, 3, 4):
            s = [r["pts"] >= 1 for r in data if r["pos"] == pos and r["line"] == ln]
            if s:
                line_rate[(pos, ln)] = statistics.mean(s)
    for pos in ("F",):
        for up in (True, False):
            rs = [r for r in data if r["pos"] == pos and r["gp_before"] >= 5 and r["prev_line"]
                  and (r["line"] < r["prev_line"] if up else r["line"] > r["prev_line"])]
            if not rs:
                continue
            act = statistics.mean(r["pts"] >= 1 for r in rs)
            own = statistics.mean(r["rate_before"] for r in rs)
            blend = statistics.mean(0.5 * r["rate_before"] + 0.5 * line_rate.get((pos, r["line"]), line_rate[(pos, 4)]) for r in rs)
            print(f"   {'up' if up else 'down':4s} n={len(rs)}  actual {act:.1%}  own {own:.1%}  "
                  f"half own/half new line {blend:.1%}")


def betano_check(data, day):
    """Players whose line changed on `day`, and Betano's 1+ price before vs after the lineups."""
    path = DATA / "elh_betano.csv"
    if not path.exists():
        return
    lup = {}
    with open(DATA / "elh_lineups.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["ts"].startswith(str(day)) and r["http"] == "200" and r["game"] not in lup:
                lup[r["game"]] = r["ts"][11:16]
    prices = defaultdict(list)
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["ts"].startswith(str(day)) and r["line"] == "0.5":
                prices[norm(r["player"])].append((r["ts"][11:16], float(r["over"]), r["slug"]))
    print(f"\nBetano on {day}: players whose line changed vs their previous game")
    print(f"   {'player':24s} {'game':8s} {'line':>8s} {'lineups':>7s}  1+ price: first / at lineups / last  (when it moved)")
    moved_rows = []
    for r in data:
        if r["date"] != day or r["prev_line"] is None or r["line"] == r["prev_line"]:
            continue
        g = r["game"]
        t0 = lup.get(g)
        key = norm(r["name"])
        ps = prices.get(key)
        if not ps:
            last = key.split()[-1]
            cand = [k for k in prices if k.split()[-1] == last]
            ps = prices[cand[0]] if len(cand) == 1 else None
        if not ps or not t0:
            continue
        ps.sort()
        before = [p for p in ps if p[0] <= t0]
        at = before[-1][1] if before else ps[0][1]
        moves = [f"{b[0]} {a[1]}->{b[1]}" for a, b in zip(ps, ps[1:]) if a[1] != b[1]]
        moved_rows.append((r, at, ps[-1][1]))
        print(f"   {r['name']:24s} {g:8s} {r['prev_line']}->{r['line']} ({r['pos']}) {t0:>7s}  "
              f"{ps[0][1]:.2f} / {at:.2f} / {ps[-1][1]:.2f}  {'; '.join(moves) or 'no move'}")
    if moved_rows:
        ok = sum(1 for r, at, last in moved_rows
                 if (r["line"] < r["prev_line"] and last < at) or (r["line"] > r["prev_line"] and last > at))
        print(f"   price moved the right way after the lineups for {ok} of {len(moved_rows)}")


def main():
    fetch = "--fetch" in sys.argv
    until = date.today() - timedelta(days=1)
    gl, data = build(fetch, until)
    if not data:
        print("no cached games - run with --fetch")
        return
    with_history(data)
    report(data)
    for day in sorted({r["ts"][:10] for r in csv.DictReader(open(DATA / "elh_lineups.csv", encoding="utf-8"))}
                      if (DATA / "elh_lineups.csv").exists() else []):
        betano_check(data, date.fromisoformat(day))


if __name__ == "__main__":
    main()
