"""Turn one game's play-by-play + shift charts into per-player situational stats.

States (from each team's point of view, built second by second from shifts):
  ev  = 5v5 with both goalies in, regulation
  pp  = own skaters > opponent skaters (5v4, 5v3, 4v3), both goalies in
  sh  = the mirror of pp
  oth = everything else (OT 3v3, 4v4, empty net, ...)
"""
from collections import defaultdict
from itertools import combinations

FIELDS = (
    "ev_sec", "pp_sec", "sh_sec", "oth_sec",
    "ev_gf", "ev_ga", "pp_gf",
    "ev_pts", "pp_pts", "sh_pts", "oth_pts", "pts", "g",
)
MIRROR = {"ev": "ev", "pp": "sh", "sh": "pp", "oth": "oth"}


def _sec(mmss):
    m, s = mmss.split(":")
    return int(m) * 60 + int(s)


def _state(own_sk, opp_sk, goalies_in, period):
    if period > 3 or not goalies_in or own_sk < 3 or opp_sk < 3:
        return "oth"
    if own_sk == 5 and opp_sk == 5:
        return "ev"
    if own_sk > opp_sk:
        return "pp"
    if own_sk < opp_sk:
        return "sh"
    return "oth"


def process_game(pbp, shift_data):
    home, away = pbp["homeTeam"], pbp["awayTeam"]
    t2a = {home["id"]: home["abbrev"], away["id"]: away["abbrev"]}
    H, A = home["abbrev"], away["abbrev"]
    opp = {H: A, A: H}

    roster = {}
    for r in pbp.get("rosterSpots", []):
        if r["teamId"] in t2a:
            roster[r["playerId"]] = {
                "team": t2a[r["teamId"]],
                "pos": r["positionCode"],
                "name": f'{r["firstName"]["default"]} {r["lastName"]["default"]}',
            }
    goalies = {p for p, r in roster.items() if r["pos"] == "G"}

    rows = []
    for x in shift_data.get("data", []):
        if x.get("typeCode") != 517 or not x.get("startTime") or not x.get("endTime"):
            continue
        per = x["period"]
        ab = t2a.get(x["teamId"])
        if per > 4 or ab is None:
            continue
        a0 = (per - 1) * 1200 + _sec(x["startTime"])
        b0 = (per - 1) * 1200 + _sec(x["endTime"])
        if b0 > a0:
            rows.append((ab, x["playerId"], a0, b0))
    if not rows:
        return None

    T = max(r[3] for r in rows)
    on = {H: [set() for _ in range(T)], A: [set() for _ in range(T)]}
    for ab, pid, a0, b0 in rows:
        lst = on[ab]
        for t in range(a0, b0):
            lst[t].add(pid)

    P = defaultdict(lambda: dict.fromkeys(FIELDS, 0))
    team = {H: defaultdict(int), A: defaultdict(int)}
    pairs = {"ev": defaultdict(int), "pp": defaultdict(int)}
    state_at = {H: [None] * T, A: [None] * T}

    for t in range(T):
        per = t // 1200 + 1
        sk = {ab: on[ab][t] - goalies for ab in (H, A)}
        g_in = all(on[ab][t] & goalies for ab in (H, A))
        for ab in (H, A):
            st = _state(min(5, len(sk[ab])), min(5, len(sk[opp[ab]])), g_in, per)
            state_at[ab][t] = st
            team[ab][st + "_sec"] += 1
            for p in sk[ab]:
                P[p][st + "_sec"] += 1
            if st in ("ev", "pp") and len(sk[ab]) <= 6:
                for x, y in combinations(sorted(sk[ab]), 2):
                    pairs[st][(x, y)] += 1

    for pl in pbp.get("plays", []):
        if pl.get("typeDescKey") != "goal":
            continue
        per = pl["periodDescriptor"]["number"]
        d = pl.get("details", {})
        ab = t2a.get(d.get("eventOwnerTeamId"))
        if per > 4 or ab is None:
            continue  # shootout
        t = (per - 1) * 1200 + _sec(pl["timeInPeriod"])
        i = min(max(t - 1, 0), T - 1)
        sc = pl.get("situationCode") or ""
        if len(sc) == 4 and sc.isdigit():
            ag, ask, hsk, hg = map(int, sc)
            own, oth = (hsk, ask) if ab == H else (ask, hsk)
            st = _state(own, oth, bool(ag and hg), per)
        else:
            st = state_at[ab][i]
        team[ab][st + "_gf"] += 1
        team[opp[ab]][MIRROR[st] + "_ga"] += 1
        if st == "ev":
            for p in on[ab][i] - goalies:
                P[p]["ev_gf"] += 1
            for p in on[opp[ab]][i] - goalies:
                P[p]["ev_ga"] += 1
        elif st == "pp":
            for p in on[ab][i] - goalies:
                P[p]["pp_gf"] += 1
        for key in ("scoringPlayerId", "assist1PlayerId", "assist2PlayerId"):
            pid = d.get(key)
            if pid:
                P[pid][st + "_pts"] += 1
                P[pid]["pts"] += 1
                if key == "scoringPlayerId":
                    P[pid]["g"] += 1

    players = []
    for pid, v in P.items():
        r = roster.get(pid)
        if pid in goalies or r is None:
            continue
        players.append({"id": pid, **r, **v})

    return {
        "game_id": pbp["id"],
        "date": pbp["gameDate"],
        "season": pbp["season"],
        "home": H,
        "away": A,
        "teams": {ab: dict(team[ab]) for ab in (H, A)},
        "players": players,
        "pairs": {st: [[x, y, s] for (x, y), s in pairs[st].items() if s >= 10] for st in pairs},
    }
