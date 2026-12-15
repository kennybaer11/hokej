"""Goalie save rates from play-by-play.

For every game: each team's starting goalie (in net for the first shot against) and, per goalie,
shots on goal faced and goals allowed (regulation + OT, no shootout, no empty net).
Cached in data/goalies.json; new games are added from data/raw/pbp on each load.

The model uses it as: opponent factor = tonight's starter's goals-per-shot / the opponent team's
usual goals-per-shot, both recency-weighted and shrunk toward the league rate. The team's usual
rate is already inside its defence rating, so only the difference to the usual goalie is applied.
"""
import json

from .api import DATA, RAW

CACHE = DATA / "goalies.json"


def extract(pbp):
    home, away = pbp["homeTeam"], pbp["awayTeam"]
    t2a = {home["id"]: home["abbrev"], away["id"]: away["abbrev"]}
    opp = {home["abbrev"]: away["abbrev"], away["abbrev"]: home["abbrev"]}
    names = {r["playerId"]: f'{r["firstName"]["default"]} {r["lastName"]["default"]}'
             for r in pbp.get("rosterSpots", []) if r.get("positionCode") == "G"}
    out = {ab: {"starter": None, "g": {}} for ab in opp}
    for p in pbp.get("plays", []):
        if p.get("typeDescKey") not in ("shot-on-goal", "goal"):
            continue
        if p.get("periodDescriptor", {}).get("periodType") == "SO":
            continue
        d = p.get("details", {})
        gid, shooter = d.get("goalieInNetId"), t2a.get(d.get("eventOwnerTeamId"))
        if not gid or not shooter:
            continue  # empty net
        ab = opp[shooter]
        T = out[ab]
        if T["starter"] is None:
            T["starter"] = gid
        s = T["g"].setdefault(str(gid), [0, 0])
        s[0] += 1
        s[1] += p["typeDescKey"] == "goal"
    return {"date": pbp.get("gameDate"), "teams": out,
            "names": {str(k): v for k, v in names.items()}}


def load(log=None):
    data = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    new = 0
    for f in sorted((RAW / "pbp").glob("*.json")):
        if f.stem in data:
            continue
        pbp = json.loads(f.read_text(encoding="utf-8"))
        if pbp.get("gameState") not in ("OFF", "FINAL"):
            continue
        data[f.stem] = extract(pbp)
        new += 1
    if new:
        CACHE.write_text(json.dumps(data), encoding="utf-8")
        if log:
            log(f"goalies: {new} new games")
    return data
