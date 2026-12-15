"""Reported line combinations from Daily Faceoff (team line-combination pages).

Only the public HTML team pages are read (robots.txt allows them; /api/ is disallowed).
Each page embeds its data as Next.js JSON: lines f1-f4, pairs d1-d3, pp1/pp2, goalies g1/g2,
injuries, plus the source (usually a beat writer's tweet) and an update timestamp.
"""
import json
import re
import urllib.request

from .api import UA

DFO = "https://www.dailyfaceoff.com/teams/{slug}/line-combinations"
SLUGS = {
    "ANA": "anaheim-ducks", "BOS": "boston-bruins", "BUF": "buffalo-sabres", "CGY": "calgary-flames",
    "CAR": "carolina-hurricanes", "CHI": "chicago-blackhawks", "COL": "colorado-avalanche",
    "CBJ": "columbus-blue-jackets", "DAL": "dallas-stars", "DET": "detroit-red-wings",
    "EDM": "edmonton-oilers", "FLA": "florida-panthers", "LAK": "los-angeles-kings", "MIN": "minnesota-wild",
    "MTL": "montreal-canadiens", "NSH": "nashville-predators", "NJD": "new-jersey-devils",
    "NYI": "new-york-islanders", "NYR": "new-york-rangers", "OTT": "ottawa-senators",
    "PHI": "philadelphia-flyers", "PIT": "pittsburgh-penguins", "SJS": "san-jose-sharks",
    "SEA": "seattle-kraken", "STL": "st-louis-blues", "TBL": "tampa-bay-lightning",
    "TOR": "toronto-maple-leafs", "UTA": "utah-mammoth", "VAN": "vancouver-canucks",
    "VGK": "vegas-golden-knights", "WSH": "washington-capitals", "WPG": "winnipeg-jets",
}
_NEXT = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def fetch(team):
    """Raw Daily Faceoff combinations dict for an NHL team code."""
    req = urllib.request.Request(DFO.format(slug=SLUGS[team]), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    m = _NEXT.search(html)
    if not m:
        raise ValueError(f"{team}: page layout changed (no __NEXT_DATA__)")
    return json.loads(m.group(1))["props"]["pageProps"]["combinations"]


def to_lineup(comb, team, opp, model):
    """Convert to the lineup format used by Model.project_lineup (NHL player ids).

    Returns (lineup, meta). Names that cannot be matched to NHL data (e.g. a call-up with no
    NHL games yet) are left out and listed in meta['unmatched'].
    """
    groups, unmatched, goalie, injuries, known = {}, [], None, [], {}
    players = sorted(comb.get("players", []), key=lambda p: p.get("categoryIdentifier") != "ev")
    for p in players:
        g, name = p.get("groupIdentifier"), p.get("name")
        if g == "g" and p.get("positionIdentifier") == "g1":
            goalie = name
            continue
        if p.get("categoryIdentifier") == "oi" or g in ("ir",):
            injuries.append(f'{name} ({p.get("injuryStatus") or "out"})')
            continue
        if not g or g[:1] not in ("f", "d", "p") or g.startswith("pk"):
            continue
        pos = {"ld": "D", "rd": "D", "lw": "F", "c": "F", "rw": "F"}.get(p.get("positionIdentifier"))
        if pos is None and g[:1] in ("f", "d"):
            pos = "D" if g[0] == "d" else "F"
        pid = known.get(p.get("playerId"))
        for attempt in () if pid else (name, name.split(" ", 1)[-1], name.split()[-1]):
            for ps in (pos, None) if pos else (None,):
                try:
                    pid = model.find(attempt, team, ps)
                    break
                except KeyError:
                    pass
            if pid is not None:
                break
        if pid is None:
            unmatched.append(name)
            continue
        known[p.get("playerId")] = pid
        groups.setdefault(g, []).append(pid)
    lineup = {
        "team": team, "opp": opp,
        "forwards": [groups[k] for k in ("f1", "f2", "f3", "f4") if groups.get(k)],
        "defense": [groups[k] for k in ("d1", "d2", "d3") if groups.get(k)],
        "pp1": groups.get("pp1", []), "pp2": groups.get("pp2", []), "goalie": goalie,
    }
    meta = {"updated": comb.get("updatedAt"), "source_name": comb.get("sourceName"),
            "source": comb.get("source"), "goalie": goalie, "injuries": injuries, "unmatched": unmatched}
    return lineup, meta


def order_by_toi(lineup, model):
    """Renumber lines / pairs by the members' recent 5v5 TOI. Sources number lines inconsistently
    (an unchanged trio can be 'L2' one day and 'L1' the next); TOI rank is what drives minutes."""
    out = dict(lineup)
    for key in ("forwards", "defense"):
        out[key] = sorted(lineup.get(key, []),
                          key=lambda grp: -sum(model.rates(p)["ev_toi"] for p in grp) / max(len(grp), 1))
    return out


def roles(lineup):
    """{player_id: (ev_slot, pp_unit)}"""
    out = {}
    for pref, key in (("L", "forwards"), ("D", "defense")):
        for i, grp in enumerate(lineup.get(key, []), 1):
            for p in grp:
                out[p] = [f"{pref}{i}", "-"]
    for key in ("pp1", "pp2"):
        for p in lineup.get(key, []):
            out.setdefault(p, ["-", "-"])[1] = key.upper()
    return {p: tuple(v) for p, v in out.items()}


def _mates(lineup):
    m = {}
    for key in ("forwards", "defense"):
        for grp in lineup.get(key, []):
            for p in grp:
                m[p] = frozenset(grp) - {p}
    return m


def diff(old, new, name):
    """Real role changes from lineup `old` to `new`: new linemates, PP unit change, in/out.
    A pure renumbering of an unchanged line is ignored. `name(pid)` -> display name."""
    a, b = roles(old), roles(new)
    ma, mb = _mates(old), _mates(new)
    out = []
    for p in b:
        if p not in a:
            out.append(f"IN   {name(p)}: {b[p][0]} {b[p][1]}")
            continue
        parts = []
        if ma.get(p) != mb.get(p):
            with_ = ", ".join(name(x).split(" ", 1)[-1] for x in sorted(mb.get(p, ())))
            parts.append(f"{a[p][0]} -> {b[p][0]}" + (f" (with {with_})" if with_ else ""))
        if a[p][1] != b[p][1]:
            parts.append(f"{a[p][1]} -> {b[p][1]}")
        if parts:
            out.append(f"MOVE {name(p)}: " + "; ".join(parts))
    for p in a:
        if p not in b:
            out.append(f"OUT  {name(p)} (was {a[p][0]} {a[p][1]})")
    return out
