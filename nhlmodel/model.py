"""Line-aware player points projection.

For each skater, expected points in a game is a sum of Poisson rates:

  lambda_ev  = EV TOI  x  line on-ice GF/60 (5v5)  x  individual point share (IPP) x  opp EV defence
  lambda_pp  = PP TOI  x  unit on-ice GF/60 (PP)   x  IPP on PP                     x  opp PK
  lambda_oth = small rate for OT / 4v4 / empty-net / shorthanded points

A line change moves EV TOI (slot), the line's GF/60 (linemates), and PP TOI + unit GF/60
(PP1 vs PP2). All rates are shrunk toward league averages and recency-weighted.
P(1+ point) = 1 - exp(-lambda).
"""
import math
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from itertools import combinations

from .process import FIELDS

# Shrinkage strengths (pseudo-observations at league average)
K_EV_MIN = 250       # minutes of 5v5 on-ice time
K_PP_MIN = 50        # minutes of PP on-ice time
A_IPP_EV = 8         # on-ice EV goals
A_IPP_PP = 5         # on-ice PP goals
B_OTH = 20           # games
# How much of the lineup-implied change to trust, by the new role. 31 Dec 2026: with the lines of each team's previous
# game as tonight's (186 game days, 47,588 player-games, nothing seen from the game itself), 51% of the change came
# true in points for players moved up to the first line AND first power play, 22% for all promotions (0-32% in the
# other roles), 23% for players moved down. On the lines as reported, 23% / 31% of the ice time change held.
TOP_WEIGHT = 0.5     # first line + first power play
OTHER_WEIGHT = 0.2   # every other change, up or down
WEIGHTS_SINCE = "2026-12-31T10:07:26+00:00"  # rows logged earlier used the weights below (see compare)


def line_weight(slot, pp):
    return TOP_WEIGHT if slot == "L1" and pp == "PP1" else OTHER_WEIGHT


# The weights before 31 Dec 2026. They still measure the SIZE of a role change ("p1_ref": edges.role_change), so the
# limits on it (edges.MIN_ROLE, CANCEL_ROLE) and the logged role_diff mean the same as before; they price nothing.
LINE_WEIGHT = 0.5    # tuned by backtest on the lines actually played
# The change split in two parts with their own weights (defaults = LINE_WEIGHT):
# ice time from the new slot (up / down separately) and the linemates' / PP unit's scoring rate.
TOI_UP = 0.5
TOI_DOWN = 0.25     # 26 Dec 2026: with the lines as reported before 46 games (14-22 Dec), players moved down scored
# 39.9% (usual role 38.8%, weight 0.5 said 35.5%); only ~26% of the implied ice time was really lost. The 0.5 was
# tuned on the lines actually played, which nobody knows beforehand. Players moved up scored 43.6% (39.7% said): kept.
# Retest in January.
MATE_WEIGHT = 0.5


def blend(base, toi_only, mates_only, both, toi_up=None, toi_down=None, mate=None):
    """Expected points from the parts of a line change: base + w_t * (ice time part)
    + w_m * (linemates part) + the interaction scaled by both weights."""
    toi_up = TOI_UP if toi_up is None else toi_up
    toi_down = TOI_DOWN if toi_down is None else toi_down
    mate = MATE_WEIGHT if mate is None else mate
    wt = toi_up if toi_only >= base else toi_down
    inter = both - toi_only - mates_only + base
    return max(base + wt * (toi_only - base) + mate * (mates_only - base) + math.sqrt(wt * mate) * inter, 1e-6)
# Game weights for scoring rates: a mix of a 120-day and a 480-day half-life. Pure 120 days
# overreacted to early-season form (hot players too high, cold too low), which bookmakers price
# toward the long-term level. Tuned by backtest; 0 = pure 120 days.
LONG_MIX = 0.3
# Calibration lam_cal = CAL_C * lam_raw ** CAL_K, fitted on Jan-Mar 2026 walk-forward results and
# checked on Nov-Dec 2026. The raw model was too compressed (depth players too high, stars too low).
CAL_C = 1.12
CAL_K = 1.2
K_TEAM_EV_MIN = 1500
K_TEAM_PK_MIN = 150
# Opponent's starting goalie: his goals-per-shot vs his team's usual goaltending, shrunk toward
# the league with GOALIE_K pseudo-shots (team rate: TEAM_GOALIE_K). Tuned by backtest.
GOALIE_K = 1500
TEAM_GOALIE_K = 1500
# Game context, multiplied into expected points. Fitted on 2025-26 (Nov-Mar), checked on Nov-Dec
# 2026: home +1.8% / away -1.8%; second night of a back-to-back about -7.5% vs rested (rested is
# 1.012 so the average level stays where the calibration put it). Opponent on a back-to-back: no
# effect found (its backup goalie is handled by the goalie factor).
HOME_ADJ = 1.018
B2B_ADJ = 0.936
REST_ADJ = 1.012


def context_adj(home=None, b2b=None):
    """Multiplier for home/away (None = unknown) and back-to-back (None = unknown)."""
    f = 1.0 if home is None else (HOME_ADJ if home else 2 - HOME_ADJ)
    return f * (1.0 if b2b is None else (B2B_ADJ if b2b else REST_ADJ))


def grp(pos):
    return "D" if pos == "D" else "F"


def _days(d1, d2):
    return (date.fromisoformat(d2) - date.fromisoformat(d1)).days


def _norm(s):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return " ".join(s.lower().replace(".", " ").split())


def poisson_ge(lam, k):
    return 1 - sum(math.exp(-lam) * lam ** i / math.factorial(i) for i in range(k))


def american(p):
    if p <= 0 or p >= 1:
        return None
    return round(-100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


class Model:
    def __init__(self, games, asof=None, half_life=120, toi_half_life=21, long_mix=None, long_half_life=480,
                 goalies="auto", goalie_k=None):
        """Fit on games strictly before `asof` (ISO date). Default: all games.
        goalies: goalies.load() output, "auto" to load it, None to switch the goalie factor off."""
        if asof:
            games = [g for g in games if g["date"] < asof]
            ref = asof
        else:
            ref = (date.fromisoformat(max(g["date"] for g in games)) + timedelta(days=1)).isoformat()
        if not games:
            raise ValueError("no games to fit on")
        self.ref = ref
        self.p = defaultdict(lambda: defaultdict(float))
        self.t = defaultdict(lambda: defaultdict(float))
        self.info = {}
        self.season = defaultdict(lambda: [0, 0])  # this season only: [games played, games with a point]
        season_start = f"{int(ref[:4]) - (ref[5:7] < '09')}-09-01"
        slot = defaultdict(lambda: [0.0, 0])
        tslot = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))  # team -> key -> [w*share, w]

        for g in games:
            age = _days(g["date"], ref)
            mix = LONG_MIX if long_mix is None else long_mix
            w = (1 - mix) * 0.5 ** (age / half_life) + mix * 0.5 ** (age / long_half_life)
            wt = 0.5 ** (age / toi_half_life)
            for ab, tv in g["teams"].items():
                T = self.t[ab]
                T["w"] += w
                T["wt"] += wt
                T["n"] += 1
                for k, v in tv.items():
                    T[k] += w * v
                for k in ("ev_sec", "pp_sec", "sh_sec"):
                    T[k + "_t"] += wt * tv.get(k, 0)
            by_team = defaultdict(list)
            for r in g["players"]:
                pid = r["id"]
                S = self.p[pid]
                S["w"] += w
                S["wt"] += wt
                S["n"] += 1
                if g["date"] >= season_start:
                    self.season[pid][0] += 1
                    self.season[pid][1] += r["pts"] >= 1
                for k in FIELDS:
                    S[k] += w * r[k]
                S["ev_sec_t"] += wt * r["ev_sec"]
                S["pp_sec_t"] += wt * r["pp_sec"]
                prev = self.info.get(pid)
                if prev is None or g["date"] >= prev["date"]:
                    self.info[pid] = {"name": r["name"], "team": r["team"], "pos": r["pos"], "date": g["date"]}
                by_team[r["team"]].append(r)
            for ab, rs in by_team.items():
                tev = g["teams"][ab].get("ev_sec", 0)
                tpp = g["teams"][ab].get("pp_sec", 0)
                if tev > 600:
                    fw = sorted((r for r in rs if grp(r["pos"]) == "F"), key=lambda r: -r["ev_sec"])
                    dm = sorted((r for r in rs if r["pos"] == "D"), key=lambda r: -r["ev_sec"])
                    segs = [(("F", i + 1), fw[3 * i:3 * i + 3]) for i in range(4)]
                    segs += [(("D", i + 1), dm[2 * i:2 * i + 2]) for i in range(3)]
                    for key, seg in segs:
                        if seg:
                            sh = sum(r["ev_sec"] for r in seg) / len(seg) / tev
                            _add(slot, key, sh)
                            tslot[ab][key][0] += wt * sh
                            tslot[ab][key][1] += wt
                if tpp >= 120:
                    al = sorted(rs, key=lambda r: -r["pp_sec"])
                    for key, seg in (("PP1", al[:5]), ("PP2", al[5:10]), ("PPX", al[10:])):
                        if seg:
                            sh = sum(r["pp_sec"] for r in seg) / len(seg) / tpp
                            _add(slot, key, sh)
                            tslot[ab][key][0] += wt * sh
                            tslot[ab][key][1] += wt
        self.slot = {k: s / n for k, (s, n) in slot.items()}
        self.tslot = tslot

        tt = lambda k: sum(T[k] for T in self.t.values())
        self.lg_ev = tt("ev_gf") / tt("ev_sec") * 3600
        self.lg_pp = tt("pp_gf") / tt("pp_sec") * 3600
        self.lg_pk = tt("sh_ga") / max(tt("sh_sec"), 1) * 3600
        self.lg_ipp_ev, self.lg_ipp_pp, self.lg_oth = {}, {}, {}
        for gr in ("F", "D"):
            ps = [S for pid, S in self.p.items() if grp(self.info[pid]["pos"]) == gr]
            self.lg_ipp_ev[gr] = sum(S["ev_pts"] for S in ps) / max(sum(S["ev_gf"] for S in ps), 1)
            self.lg_ipp_pp[gr] = sum(S["pp_pts"] for S in ps) / max(sum(S["pp_gf"] for S in ps), 1)
            self.lg_oth[gr] = sum(S["sh_pts"] + S["oth_pts"] for S in ps) / sum(S["w"] for S in ps)
        self.lg_team_pp = tt("pp_sec_t") / tt("wt")

        # goalies (same recency weights as the scoring rates)
        if goalies == "auto":
            from . import goalies as _g
            goalies = _g.load()
        self.goalie_k = GOALIE_K if goalie_k is None else goalie_k
        self.gs = defaultdict(lambda: [0.0, 0.0])        # goalie id -> [w*shots, w*goals]
        self.gteam = defaultdict(lambda: [0.0, 0.0])     # team -> [w*shots, w*goals]
        self.gname, self.gteam_of = {}, {}
        if goalies:
            gdate = {}
            for g in games:
                age = _days(g["date"], ref)
                mix = LONG_MIX if long_mix is None else long_mix
                w = (1 - mix) * 0.5 ** (age / half_life) + mix * 0.5 ** (age / long_half_life)
                x = goalies.get(str(g["game_id"]))
                if not x:
                    continue
                for ab, T in x["teams"].items():
                    for gid, (sh, ga) in T["g"].items():
                        gid = int(gid)
                        self.gs[gid][0] += w * sh
                        self.gs[gid][1] += w * ga
                        self.gteam[ab][0] += w * sh
                        self.gteam[ab][1] += w * ga
                        if g["date"] >= gdate.get(gid, ""):
                            gdate[gid] = g["date"]
                            self.gteam_of[gid] = ab
                            self.gname[gid] = x["names"].get(str(gid), str(gid))
        sh = sum(v[0] for v in self.gteam.values())
        self.lg_gps = sum(v[1] for v in self.gteam.values()) / sh if sh else None

    # ---------- rates ----------
    def rates(self, pid):
        S, gr = self.p[pid], grp(self.info[pid]["pos"])
        return {
            "ev_gf60": (S["ev_gf"] + self.lg_ev * K_EV_MIN / 60) / (S["ev_sec"] / 3600 + K_EV_MIN / 60),
            "pp_gf60": (S["pp_gf"] + self.lg_pp * K_PP_MIN / 60) / (S["pp_sec"] / 3600 + K_PP_MIN / 60),
            "ipp_ev": (S["ev_pts"] + A_IPP_EV * self.lg_ipp_ev[gr]) / (S["ev_gf"] + A_IPP_EV),
            "ipp_pp": (S["pp_pts"] + A_IPP_PP * self.lg_ipp_pp[gr]) / (S["pp_gf"] + A_IPP_PP),
            "oth_pg": (S["sh_pts"] + S["oth_pts"] + B_OTH * self.lg_oth[gr]) / (S["w"] + B_OTH),
            "ev_toi": S["ev_sec_t"] / S["wt"],
            "pp_toi": S["pp_sec_t"] / S["wt"],
            "ppg": S["pts"] / S["w"],
            "gp": S["n"],
        }

    def team_slot(self, ab, key, k=5.0):
        """Team's (recency-weighted) TOI share for a slot, shrunk toward the league share."""
        s, w = self.tslot[ab][key]
        return (s + k * self.slot.get(key, 0.0)) / (w + k)

    def team_ev_pg(self, ab):
        T = self.t[ab]
        return T["ev_sec_t"] / T["wt"]

    def team_pp_pg(self, ab):
        T = self.t[ab]
        return T["pp_sec_t"] / T["wt"]

    def exp_pp(self, ab, opp):
        """Expected PP seconds for `ab` vs `opp`: own PP time and opponent's penalty time."""
        T = self.t[opp]
        return 0.5 * (self.team_pp_pg(ab) + T["sh_sec_t"] / T["wt"])

    def opp_ev_adj(self, opp):
        T = self.t[opp]
        r = (T["ev_ga"] + self.lg_ev * K_TEAM_EV_MIN / 60) / (T["ev_sec"] / 3600 + K_TEAM_EV_MIN / 60)
        return r / self.lg_ev

    def opp_pk_adj(self, opp):
        T = self.t[opp]
        r = (T["sh_ga"] + self.lg_pk * K_TEAM_PK_MIN / 60) / (T["sh_sec"] / 3600 + K_TEAM_PK_MIN / 60)
        return r / self.lg_pk

    def find_goalie(self, name, team=None):
        if name is None:
            return None
        if isinstance(name, int) or str(name).isdigit():
            return int(name)
        n = _norm(name)
        for test in (lambda f: f == n, lambda f: f.split(" ", 1)[-1] == n, lambda f: f.endswith(" " + n)):
            hits = [g for g, f in self.gname.items() if test(_norm(f))
                    and (team is None or self.gteam_of.get(g) == team)]
            if len(hits) == 1:
                return hits[0]
        return None

    def goalie_adj(self, opp, goalie):
        """Scoring factor for facing `goalie` (id or name) instead of `opp`'s usual goaltending."""
        gid = self.find_goalie(goalie, opp)
        if gid is None or not self.lg_gps:
            return 1.0
        lg, k = self.lg_gps, self.goalie_k
        sh, ga = self.gs.get(gid, (0.0, 0.0))
        tsh, tga = self.gteam.get(opp, (0.0, 0.0))
        g_rate = (ga + k * lg) / (sh + k)
        t_rate = (tga + TEAM_GOALIE_K * lg) / (tsh + TEAM_GOALIE_K)
        return g_rate / t_rate

    def team_goals(self, team, opp, goalie=None, home=None, b2b=None):
        """Model's expected goals for `team` vs `opp` (5v5 + PP + league-average other goals),
        including home ice and back-to-back."""
        T = self.t[team]
        ev = (T["ev_gf"] + self.lg_ev * K_TEAM_EV_MIN / 60) / (T["ev_sec"] / 3600 + K_TEAM_EV_MIN / 60)
        pp = (T["pp_gf"] + self.lg_pp * K_TEAM_PK_MIN / 60) / (T["pp_sec"] / 3600 + K_TEAM_PK_MIN / 60)
        g = self.goalie_adj(opp, goalie)
        oth = sum(X["sh_gf"] + X["oth_gf"] for X in self.t.values()) / sum(X["w"] for X in self.t.values())
        return ((self.team_ev_pg(team) / 3600 * ev * self.opp_ev_adj(opp)
                 + self.exp_pp(team, opp) / 3600 * pp * self.opp_pk_adj(opp)) * g + oth) * context_adj(home, b2b)

    # ---------- projection ----------
    def project(self, pid, opp, ev_toi=None, pp_toi=None, ev_line=None, pp_line=None, g_adj=1.0, post=1.0):
        r = self.rates(pid)
        ev_toi = r["ev_toi"] if ev_toi is None else ev_toi
        pp_toi = r["pp_toi"] if pp_toi is None else pp_toi
        lam_ev = ev_toi / 3600 * (ev_line or r["ev_gf60"]) * r["ipp_ev"] * self.opp_ev_adj(opp) * g_adj
        lam_pp = pp_toi / 3600 * (pp_line or r["pp_gf60"]) * r["ipp_pp"] * self.opp_pk_adj(opp) * g_adj
        raw = lam_ev + lam_pp + r["oth_pg"]
        lam = (CAL_C * raw ** CAL_K if raw > 0 else 0.0) * post
        s = lam / raw if raw > 0 else 1.0  # keep the EV / PP split, scaled to the calibrated total
        lam_ev, lam_pp = lam_ev * s, lam_pp * s
        return {"lam": lam, "lam_ev": lam_ev, "lam_pp": lam_pp, "ev_toi": ev_toi, "pp_toi": pp_toi,
                "p1": poisson_ge(lam, 1), "p2": poisson_ge(lam, 2)}

    def find(self, name, team=None, pos=None):
        """Player id by name. `pos` ('F' or 'D') breaks ties such as two players with one name."""
        if isinstance(name, int):
            return name
        if str(name).isdigit():
            return int(name)
        n = _norm(name)
        pool = [p for p, i in self.info.items() if team is None or i["team"] == team] or list(self.info)
        if pos:
            pool = [p for p in pool if grp(self.info[p]["pos"]) == pos] or pool
        for test in (lambda full: full == n, lambda full: full.split(" ", 1)[-1] == n,
                     lambda full: full.endswith(" " + n)):
            hits = [p for p in pool if test(_norm(self.info[p]["name"]))]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise KeyError(f"'{name}' is ambiguous: " + ", ".join(self.info[p]["name"] for p in hits))
        raise KeyError(f"player '{name}' not found" + (f" on {team}" if team else ""))

    def project_lineup(self, lineup):
        """lineup: {team, opp, forwards: [[3 names]...], defense: [[2]...], pp1: [5], pp2: [5],
        opp_goalie: opponent's starting goalie (id or name; optional),
        tg_adj: market team-goals factor (optional, see watch.market_factor)}"""
        team, opp = lineup["team"], lineup["opp"]
        g_adj = self.goalie_adj(opp, lineup.get("opp_goalie"))
        ctx = context_adj(lineup.get("home"), lineup.get("b2b"))
        post = (lineup.get("tg_adj") or 1.0) * ctx
        tev, tpp = self.team_ev_pg(team), self.exp_pp(team, opp)
        pp_scale = tpp / max(self.team_pp_pg(team), 1)
        ev_slots = {"F": [("F", i) for i in range(1, 5)], "D": [("D", i) for i in range(1, 4)]}
        pp_slots = ["PP1", "PP2", "PPX"]
        slot_ev = {k: self.team_slot(team, k) * tev for v in ev_slots.values() for k in v}
        slot_pp = {k: self.team_slot(team, k) * tpp for k in pp_slots}

        def usual_key(own, table):  # the slot his recent ice time looks like
            return min(table, key=lambda k: abs(table[k] - own))

        def shifted(own, new_slot_toi, table):
            # Keep the player's own usage; shift it by the gap between his new slot and the
            # slot his recent usage looks like. Staying put -> no change.
            usual = min(table.values(), key=lambda v: abs(v - own))
            return max(own + new_slot_toi - usual, 0.5 * new_slot_toi)

        units = {}
        for key, groups, pref in (("F", lineup.get("forwards", []), "L"), ("D", lineup.get("defense", []), "D")):
            table = {k: slot_ev[k] for k in ev_slots[key]}
            for i, grp_names in enumerate(groups, 1):
                ids = [self.find(n, team) for n in grp_names]
                rate = sum(self.rates(p)["ev_gf60"] for p in ids) / len(ids)
                new = slot_ev.get((key, min(i, len(table))))
                for p in ids:
                    units[p] = {"slot": f"{pref}{i}", "ev_toi": shifted(self.rates(p)["ev_toi"], new, table),
                                "ev_line": rate, "pp": "-", "pp_key": "PPX", "pp_line": None,
                                "usual": f"{pref}{usual_key(self.rates(p)['ev_toi'], table)[1]}"}
        for key in ("pp1", "pp2"):
            ids = [self.find(n, team) for n in lineup.get(key, [])]
            if not ids:
                continue
            rate = sum(self.rates(p)["pp_gf60"] for p in ids) / len(ids)
            for p in ids:
                u = units.setdefault(p, {"slot": "-", "ev_toi": None, "ev_line": None})
                u.update(pp=key.upper(), pp_key=key.upper(), pp_line=rate)
        out = []
        for p, u in units.items():
            r = self.rates(p)
            own_pp = r["pp_toi"] * pp_scale
            u["pp_toi"] = shifted(own_pp, slot_pp[u["pp_key"]], slot_pp)
            base = self.project(p, opp, pp_toi=own_pp, g_adj=g_adj, post=post)
            new = self.project(p, opp, ev_toi=u["ev_toi"], pp_toi=u["pp_toi"],
                               ev_line=u["ev_line"], pp_line=u["pp_line"], g_adj=g_adj, post=post)
            toi_only = self.project(p, opp, ev_toi=u["ev_toi"], pp_toi=u["pp_toi"], g_adj=g_adj, post=post)
            mates_only = self.project(p, opp, pp_toi=own_pp, ev_line=u["ev_line"], pp_line=u["pp_line"],
                                      g_adj=g_adj, post=post)
            parts = {"base": base["lam"], "toi": toi_only["lam"], "mates": mates_only["lam"], "both": new["lam"]}
            new["ev_toi_full"], new["pp_toi_full"] = new["ev_toi"], new["pp_toi"]
            wt = line_weight(u["slot"], u["pp"])
            new["p1_ref"] = poisson_ge(blend(parts["base"], parts["toi"], parts["mates"], parts["both"]), 1)
            lam = blend(parts["base"], parts["toi"], parts["mates"], parts["both"], wt, wt, wt)
            s = lam / new["lam"] if new["lam"] > 0 else 1.0
            new["lam_ev"], new["lam_pp"], new["lam"] = new["lam_ev"] * s, new["lam_pp"] * s, lam
            for k in ("ev_toi", "pp_toi"):
                new[k] = base[k] + wt * (new[k] - base[k])
            new["parts"] = parts
            new["p1"], new["p2"] = poisson_ge(new["lam"], 1), poisson_ge(new["lam"], 2)
            out.append({"id": p, "name": self.info[p]["name"], "slot": u["slot"], "pp": u["pp"],
                        "usual_slot": u.get("usual"), "usual_pp": usual_key(own_pp, slot_pp),
                        "gp": r["gp"], "base": base, "lines": new, "g_adj": g_adj, "tg_adj": lineup.get("tg_adj") or 1.0,
                        "ctx": ctx})
        return out


def _add(d, k, v):
    d[k][0] += v
    d[k][1] += 1


def lineup_from_game(game, team, names=True):
    """Reconstruct lines / pairs / PP units actually used by `team` in a processed game."""
    rs = [r for r in game["players"] if r["team"] == team]
    pos = {r["id"]: r for r in rs}
    pairs = {st: {(a, b): s for a, b, s in game["pairs"][st]} for st in ("ev", "pp")}

    def greedy(ids, size, n, st="ev"):
        ids, groups = set(ids), []
        w = lambda a, b: pairs[st].get((min(a, b), max(a, b)), 0)
        for _ in range(n):
            if len(ids) < size:
                break
            best = max(combinations(sorted(ids), size), key=lambda c: sum(w(x, y) for x, y in combinations(c, 2)))
            groups.append(list(best))
            ids -= set(best)
        groups.sort(key=lambda g: -sum(pos[p][st + "_sec"] for p in g))
        return groups

    fw = [r["id"] for r in rs if grp(r["pos"]) == "F" and r["ev_sec"] > 0]
    dm = [r["id"] for r in rs if r["pos"] == "D" and r["ev_sec"] > 0]
    pp = [r["id"] for r in sorted(rs, key=lambda r: -r["pp_sec"]) if r["pp_sec"] >= 30][:12]
    units = greedy(pp, 5, 2, "pp") if len(pp) >= 5 else [pp]
    lu = {"team": team, "opp": game["away"] if game["home"] == team else game["home"],
          "forwards": greedy(fw, 3, 4), "defense": greedy(dm, 2, 3),
          "pp1": units[0] if units else [], "pp2": units[1] if len(units) > 1 else []}
    if names:
        nm = lambda p: pos[p]["name"]
        for k in ("forwards", "defense"):
            lu[k] = [[nm(p) for p in g] for g in lu[k]]
        for k in ("pp1", "pp2"):
            lu[k] = [nm(p) for p in lu[k]]
    return lu
