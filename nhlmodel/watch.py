"""Game-day watcher: poll reported lines for today's teams, alert on changes with re-projections,
and (with an Odds API key) price-check the changed game against bookmaker props.

Reference lineup for a team's first observation of the day = the lines it actually used in its
last game (what morning prop prices are typically built on). After that, each new report is
compared with the previous one. Polling of a team stops when its game starts; a final 'closing'
odds snapshot is taken shortly before faceoff (for closing-line value in step 4).
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone

from . import api, books, edges, ingest, news, odds, sync, toicheck
from .model import Model, lineup_from_game
from .report import SITE, notify, table

LINES = api.DATA / "lines"
ALERTS = api.DATA / "alerts.log"
WATCH_LOG = api.DATA / "watch.log"
TEAM_GOALS = api.DATA / "team_goals.csv"
# How much of the market's view of a team's goals (Betano team totals) to take, after removing the
# average market/model level gap. 0 = ignore the market, 1 = take it fully. Not backtestable yet
# (no historical totals); `py -m nhlmodel teamgoals` tests it on the games logged since 2026-12-15.
TG_WEIGHT = 0.5


def nhl_today():
    """The NHL schedule date (US Eastern, UTC-5). Tonight's 01:00-04:00 CET games still belong to
    yesterday's local date, so the local date would be wrong after midnight."""
    return (datetime.now(timezone.utc) - timedelta(hours=5)).date().isoformat()


def todays_games(day):
    sched = api.schedule(day)
    out = []
    for wk in sched.get("gameWeek", []):
        if wk["date"] != day:
            continue
        for g in wk["games"]:
            if g.get("gameType") == 2:
                out.append({"id": g["id"], "start": g["startTimeUTC"], "state": g["gameState"],
                            "home": g["homeTeam"]["abbrev"], "away": g["awayTeam"]["abbrev"]})
    return out


def _utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _local(s):
    return _utc(s).astimezone().strftime("%H:%M") if s else "?"


class Watcher:
    def __init__(self, day=None, threshold=0.05, update=True, min_ev=edges.MIN_EV, regions="us", fortuna=True, betano=True, log=print):
        self.day = day or nhl_today()
        self.threshold, self.min_ev, self.log = threshold, min_ev, log
        if update:
            fixed = ingest.update([ingest.current_season()], log=lambda *a: None)
            if fixed:
                log("The NHL changed points after the game: " + "; ".join(fixed))
                from . import publish
                publish.safe_push(log=log)  # settles all picks again, says which of them changed
        self.games = ingest.load_games()
        self.model = Model(self.games)
        self.dir = LINES / self.day
        self.dir.mkdir(parents=True, exist_ok=True)
        self.slate = todays_games(self.day)
        self.teams = {}
        for g in self.slate:
            self.teams[g["home"]] = (g["away"], g)
            self.teams[g["away"]] = (g["home"], g)
        self.latest = {}  # team -> latest reported lineup (ids)
        self.closed = set()
        self._last_refresh = 0.0
        self._refreshed = {}  # game id -> monotonic time of its last price re-read
        self.anchored = set()  # game ids whose morning (pre-news) prices were read
        self._events = None
        try:
            self.odds = odds.OddsClient(regions=regions, log=log)
        except odds.NoKey as e:
            self.odds = None
            self.odds_note = str(e)
        self.use_fortuna, self._fortuna = fortuna, None
        self.betano = books.Betano(log=log) if betano else None

    @property
    def fortuna(self):
        if self._fortuna is not None and self._fortuna.dead:
            self._fortuna.close(timeout=20)
            self._fortuna = None
        if self.use_fortuna and self._fortuna is None:
            try:
                self._fortuna = books.Fortuna(log=self.log)
            except Exception as e:  # playwright missing / browser failed: keep watching without it
                self.log(f"Fortuna reader unavailable: {e}")
                self.use_fortuna = False
        return self._fortuna

    def fortuna_blocked(self):
        return bool(self._fortuna is not None and self._fortuna.blocked)

    def has_prices(self):
        return self.odds is not None or self.use_fortuna or self.betano is not None

    def close(self):
        if self._fortuna:
            self._fortuna.close()

    # ---------- lineups ----------
    def name(self, pid):
        return self.model.info[pid]["name"] if pid in self.model.info else str(pid)

    def last_game_lineup(self, team):
        past = [g for g in self.games if team in (g["home"], g["away"]) and g["date"] < self.day]
        return lineup_from_game(past[-1], team, names=False) if past else None

    def current_lineup(self, team):
        """Latest reported lines (fetched now if this watcher hasn't seen the team yet)."""
        if team not in self.latest:
            f = self.dir / f"{team}.json"
            if f.exists():
                st = json.loads(f.read_text(encoding="utf-8"))
                self.latest[team] = st["lineup"]
                self.latest[team].setdefault("goalie", st.get("meta", {}).get("goalie"))
            else:
                lu, _ = news.to_lineup(news.fetch(team), team, self.teams[team][0], self.model)
                self.latest[team] = news.order_by_toi(lu, self.model)
        lu = dict(self.latest[team])
        lu["opp"] = self.teams[team][0]
        return lu

    def prepare(self, team, lu=None):
        """Lineup plus tonight's game context: opponent's starting goalie and the market factor."""
        lu = dict(lu or self.current_lineup(team))
        opp, game = self.teams[team]
        try:
            lu["opp_goalie"] = self.current_lineup(opp).get("goalie")
        except Exception:
            lu["opp_goalie"] = None
        lu["home"] = team == game["home"]
        lu["b2b"] = self.back_to_back(team)
        lu["tg_adj"], lu["tg_note"] = self.market_factor(team, opp, game, lu)
        return lu

    def for_tonight(self, team, updated, stale=False):
        """A lineup report counts as tonight's news only if it is not the 'Last Game' page and was
        posted after the team's previous game (US date). 20 Dec 2026: the day's first check compared
        last night's reports (and one from 18 Dec) with the watcher's own copy of the last game and
        logged 12 'line change' picks that were no news at all."""
        if stale or not updated:
            return False
        prev = max((g["date"] for g in self.games if team in (g["home"], g["away"]) and g["date"] < self.day),
                   default="")
        if self.back_to_back(team):
            prev = max(prev, (datetime.fromisoformat(self.day) - timedelta(days=1)).date().isoformat())
        return (_utc(updated) - timedelta(hours=5)).date().isoformat() > prev

    def back_to_back(self, team):
        """True if `team` played on the previous NHL day (None if the schedule can't be read)."""
        if not hasattr(self, "_yesterday"):
            prev = (datetime.fromisoformat(self.day) - timedelta(days=1)).date().isoformat()
            try:
                self._yesterday = {t for g in todays_games(prev) for t in (g["home"], g["away"])}
            except Exception:
                self._yesterday = None
        return None if self._yesterday is None else team in self._yesterday

    def market_factor(self, team, opp, game, lu):
        """Scale a team's players by how the market's expected team goals differ from the model's.
        The average market/model ratio (recent logged games) is divided out first, so this only
        moves teams relative to each other and keeps the backtested overall level."""
        import csv, math
        tg = books.latest_team_goals(game["home"], game["away"])
        if not tg or team not in tg:
            return 1.0, None
        model_mu = self.model.team_goals(team, opp, lu.get("opp_goalie"), lu.get("home"), lu.get("b2b"))
        mkt = tg[team]
        key = (self.day, team)
        rows = []
        if TEAM_GOALS.exists():
            with open(TEAM_GOALS, encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
        last = {(r["day"], r["team"]): r for r in rows}
        if key not in last or abs(float(last[key]["market"]) - mkt) > 1e-6 \
                or abs(float(last[key]["model"]) - model_mu) > 0.005:
            new = not TEAM_GOALS.exists()
            with open(TEAM_GOALS, "a", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["day", "game_id", "team", "opp", "market", "model", "logged"])
                w.writerow([self.day, game.get("id", ""), team, opp, f"{mkt:.3f}", f"{model_mu:.3f}",
                            datetime.now().isoformat(timespec="seconds")])
            last[key] = {"market": mkt, "model": model_mu}
        recent = [float(r["market"]) / float(r["model"]) for r in last.values()
                  if float(r["model"]) > 0] or [mkt / model_mu]
        norm = math.exp(sum(math.log(x) for x in recent) / len(recent))
        f = min(max((mkt / model_mu) / norm, 0.8), 1.25) ** TG_WEIGHT
        return f, f"team goals: market {mkt:.2f} vs model {model_mu:.2f} -> x{f:.3f}"

    # ---------- odds ----------
    def event_for(self, game):
        if self._events is None or not any(e["home"] == game["home"] and e["away"] == game["away"]
                                           for e in self._events):
            self._events = self.odds.events()
        for e in self._events:
            if e["home"] == game["home"] and e["away"] == game["away"] and e["commence_time"][:10] >= self.day:
                return e
        return None

    def game_offers(self, game, tag):
        """Player-points prices for a game from every available source, merged."""
        merged, notes = {}, []
        sync.progress()
        if self.fortuna_blocked():
            notes.append("fortuna: off - " + self._fortuna.blocked)
        elif self.fortuna is not None:
            try:
                m = self.fortuna.prices(game["home"], game["away"], tag=tag)
                notes.append(f"fortuna {len(m)} players" if m else "fortuna: no points market yet")
                _merge(merged, m)
            except Exception as e:
                notes.append(f"fortuna error: {e}")
        if self.betano is not None and self.betano.blocked:
            notes.append("betano: off - " + self.betano.blocked)
        elif self.betano is not None and not self.betano.blocked:
            try:
                m = self.betano.prices(game["home"], game["away"], tag=tag)
                notes.append(f"betano {len(m)} players" if m else "betano: no points market yet")
                _merge(merged, m)
            except Exception as e:
                notes.append(f"betano error: {e}")
        if self.odds is not None:
            try:
                ev = self.event_for(game)
                if ev:
                    m = odds.offers(self.odds.event_props(ev, tag=tag))
                    notes.append(f"odds-api {len(m)} players (credits left {self.odds.remaining})")
                    _merge(merged, m)
            except Exception as e:
                notes.append(f"odds-api error: {e}")
        return merged, notes

    def news_time(self, team):
        """UTC time of the team's first lineup report today (not just last game's lines), or None."""
        f = self.dir / f"{team}.json"
        if not f.exists():
            return None
        js = json.loads(f.read_text(encoding="utf-8"))
        if js.get("first") and self.for_tonight(team, js["first"]):
            return js["first"]
        if "first" in js:
            return None
        stale = (js.get("meta", {}).get("source_name") or "").lower().startswith("last game")
        return js.get("updated") if self.for_tonight(team, js.get("updated"), stale) else None

    def anchors(self, game):
        """{player_id: market no-vig 1+ chance} from the latest read of each book before the team's
        first lineup report today (data/model_market.csv). Teams with no report yet: the latest read
        overall - nothing has moved them yet."""
        import csv
        from statistics import median
        if not MODEL_MARKET.exists():
            return {}
        eid = _event(game)["id"]
        cut = {t: self.news_time(t) for t in (game["home"], game["away"])}
        latest = {}  # (pid, book) -> (logged_at, p)
        with open(MODEL_MARKET, encoding="utf-8", newline="") as f:
            for x in csv.DictReader(f):
                if x["event_id"] != eid or float(x["point"]) != 0.5 or x["tag"] == "closing":
                    continue
                c = cut.get(x["team"])
                if c and _utc(x["logged_at"]) >= _utc(c):
                    continue
                k = (x["player_id"], x["book"])
                if k not in latest or x["logged_at"] > latest[k][0]:
                    latest[k] = (x["logged_at"], float(x["market_p"]))
        by = {}
        for (pid, _), (_, pm) in latest.items():
            by.setdefault(int(pid), []).append(pm)
        return {pid: median(v) for pid, v in by.items()}

    def evaluate_game(self, game, offer_map):
        proj = []
        for t in (game["home"], game["away"]):
            proj += self.model.project_lineup(self.prepare(t))
        return edges.evaluate(self.model, proj, offer_map, (game["home"], game["away"]), self.anchors(game))

    def game_edges(self, game, tag):
        """Fetch prices for a game and evaluate both teams. Returns (notes, rows)."""
        offer_map, notes = self.game_offers(game, tag)
        rows = self.evaluate_game(game, offer_map) if offer_map else []
        log_model_market(rows, game, tag)
        return notes + self.context_notes(game), rows

    def context_notes(self, game):
        out = []
        for t in (game["away"], game["home"]):
            lu = self.prepare(t)
            if lu.get("b2b"):
                out.append(f"{t} back-to-back")
            g = lu.get("opp_goalie")
            if g:
                adj = self.model.goalie_adj(lu["opp"], g)
                out.append(f"{t} faces G {g.split(' ', 1)[-1]} x{adj:.3f}")
            if lu.get("tg_note"):
                out.append(f"{t} {lu['tg_note']}")
        return out

    # ---------- polling ----------
    def check(self, team, force=False, manual=False):
        """Poll one team; returns an alert string or None.
        manual=True: one-off look vs the last game; does not touch watcher state, alerts or odds."""
        opp, game = self.teams[team]
        comb = news.fetch(team)
        sync.progress()
        state_file = self.dir / f"{team}.json"
        prev = None
        if not manual and state_file.exists():
            prev = json.loads(state_file.read_text(encoding="utf-8"))
        if prev and prev["updated"] == comb.get("updatedAt") and not force:
            return None

        m = self.model
        lineup, meta = news.to_lineup(comb, team, opp, m)
        lineup = news.order_by_toi(lineup, m)
        if prev:
            ref, ref_label = prev["lineup"], f"previous report ({_local(prev['updated'])})"
        else:
            ref, ref_label = self.last_game_lineup(team), "last game"
        ref = news.order_by_toi(ref, m) if ref else None
        changes = news.diff(ref, lineup, self.name) if ref else []
        rows = m.project_lineup(self.prepare(team, lineup))
        old_p = prev.get("p1", {}) if prev else {}
        self.latest[team] = lineup
        stale = (meta.get("source_name") or "").lower().startswith("last game")
        tonight = self.for_tonight(team, meta["updated"], stale)
        if not manual:  # 'first': the first report of tonight's lines - prices read before it are pre-news
            first = (prev or {}).get("first") or (meta["updated"] if tonight else None)
            state_file.write_text(json.dumps({"updated": meta["updated"], "first": first, "lineup": lineup,
                                              "meta": meta, "p1": {str(r["id"]): r["lines"]["p1"] for r in rows}}),
                                  encoding="utf-8")
            if tonight:  # for the after-game check: did the minutes follow the lines? (toicheck)
                try:
                    toicheck.record(self.day, team, opp, rows, meta["updated"])
                except OSError:
                    pass

        moved = {c[5:].split(":")[0] for c in changes}
        flagged = [r for r in rows if r["name"] in moved
                   or abs(edges.role_change(r)) >= self.threshold]
        if not changes and not force:
            return None

        head = (f"[{datetime.now():%H:%M:%S}] {team} vs {opp} (faceoff {_local(game['start'])}) - "
                f"lines updated {_local(meta['updated'])} by {meta['source_name']}"
                + ("  [still last game's lines]" if stale else ""))
        lines = [head, f"source: {meta['source'] or '-'}", f"starting G: {meta['goalie']}"]
        if meta["unmatched"]:
            lines.append("not in NHL data (ignored): " + ", ".join(meta["unmatched"]))
        lines.append(f"changes vs {ref_label}:" if changes else f"no changes vs {ref_label}")
        lines += [f"  {c}" for c in changes]
        if flagged:
            lines.append("players to price-check (diff = vs own recent role):")
            body = table(flagged, self.threshold).splitlines()
            lines += ["  " + body[0]] + [
                "  " + b + (f"   (prev report {old_p[str(r['id'])]:.3f})" if str(r["id"]) in old_p else "")
                for b, r in zip(body[1:], sorted(flagged, key=lambda r: -r["lines"]["p1"]))]

        best = []
        if changes and not tonight:
            lines.append("  (not tonight's lines yet - no prices checked, no picks)")
        if changes and tonight and not manual:
            try:  # before the prices are read: a tip whose reason is gone can't wait for them
                call_off(rows, game, team, changes, meta["unmatched"], lines.append)
            except Exception as e:
                lines.append(f"  tip check failed: {e!r}")
        if changes and tonight and not manual and self.has_prices():
            try:
                notes, erows = self.game_edges(game, "change")
                team_rows = [r for r in erows if r["team"] == team]
                lines.append("book prices (" + "; ".join(notes) + "):")
                if not team_rows:
                    lines.append("  no player-points prices for this team yet")
                else:
                    lines += ["  " + x for x in edges.format_rows(team_rows, limit=8).splitlines()]
                    new = edges.log_paper(team_rows, _event(game), team, opp,
                                          "lines changed: " + " | ".join(changes), meta["updated"], self.min_ev,
                                          log=lines.append)
                    best = [r for r in team_rows if edges.is_pick(r, self.min_ev)]
                    n = len(new)
                    if n:
                        self.closed.discard(game["id"])  # a pick after the T-15 read gets a closing read too
                        send_picks(new, game, self.min_ev, self.log)
                        lines.append(f"  -> {n} pick(s) with EV >= {self.min_ev:.0%} logged to {edges.PAPER.name}")
                        from . import publish
                        publish.safe_push(log=lambda m: lines.append("  " + m))
            except Exception as e:
                lines.append(f"  odds error: {e}")

        text = "\n".join(lines)
        if changes and not manual:
            with open(ALERTS, "a", encoding="utf-8") as f:
                f.write(text + "\n\n")
            # Telegram gets only the picks (send_picks above); the full alert stays here.
        return text

    def pending(self):
        now = datetime.now(timezone.utc)
        return [t for t, (_, g) in self.teams.items() if _utc(g["start"]) > now and g["state"] in ("FUT", "PRE")]

    def closing_snapshots(self, minutes=15):
        """Save prices once per game in the last `minutes` before faceoff (closing line for CLV).
        A game counts as done only when some book answered, so a network drop is retried until
        faceoff. Called between team checks too, so a slow round can't skip the window."""
        if not self.has_prices():
            return
        now = datetime.now(timezone.utc)
        for g in self.slate:
            start = _utc(g["start"])
            if g["id"] in self.closed or not (now < start <= now + timedelta(minutes=minutes)):
                continue
            try:
                offers, notes = self.game_offers(g, "closing")
                if offers:  # model next to the closing prices: the best-informed market
                    try:
                        log_model_market(self.evaluate_game(g, offers), g, "closing")
                    except Exception as e:
                        notes.append(f"model-vs-market log failed: {e}")
            except Exception as e:
                offers, notes = None, [f"error {e}"]
            if offers:
                self.closed.add(g["id"])
            self.log(f"[{datetime.now():%H:%M:%S}] closing prices {g['away']} @ {g['home']}: " + "; ".join(notes)
                     + ("" if offers else " - will retry"))

    REFRESH_EVERY = 45 * 60  # seconds between price re-reads of games with open picks
    LAST_HOUR_EVERY = 20 * 60  # ...and in the last hour before faceoff (about T-60, T-40, T-20, then the T-15 close)

    def open_pick_games(self):
        """Games on this slate, not started yet, with an open paper pick."""
        import csv
        if not edges.PAPER.exists():
            return []
        from .settle import _voided, is_voided
        void = _voided()
        with open(edges.PAPER, encoding="utf-8", newline="") as f:
            ids = {r["event_id"] for r in csv.DictReader(f) if not is_voided(r, void)}
        now = datetime.now(timezone.utc)
        return [g for g in self.slate if _event(g)["id"] in ids and _utc(g["start"]) > now]

    def refresh_open_picks(self):
        """Re-read Fortuna / Betano for games with open picks every REFRESH_EVERY. If the PC is shut
        down before faceoff, the last refresh is the best closing price there is (settle uses it
        and records how many minutes before faceoff it was taken)."""
        if not self.has_prices():
            return
        now, mono = datetime.now(timezone.utc), time.monotonic()
        for g in self.open_pick_games():
            if g["id"] in self.closed:
                continue
            since = mono - self._refreshed.get(g["id"], -1e9)
            near = _utc(g["start"]) - now <= timedelta(minutes=60)
            if since < (self.LAST_HOUR_EVERY if near else self.REFRESH_EVERY):
                continue
            self._refreshed[g["id"]] = mono
            try:
                notes, _ = self.game_edges(g, "refresh")
                self.log(f"[{datetime.now():%H:%M:%S}] refreshed prices {g['away']} @ {g['home']}: "
                         + "; ".join(n for n in notes if "players" in n or "error" in n or "market" in n))
            except Exception as e:
                self.log(f"[{datetime.now():%H:%M:%S}] refresh {g['away']} @ {g['home']} failed: {e}")

    def anchor_snapshots(self):
        """Once a day per game, before either team reports its lines: read Fortuna / Betano so a
        pre-news price exists to anchor the fair chance on (edges module doc). Skipped within the
        last 90 minutes (the news is due) and for games already anchored."""
        if not self.has_prices():
            return
        now = datetime.now(timezone.utc)
        for g in self.slate:
            if g["id"] in self.anchored or _utc(g["start"]) - now < timedelta(minutes=90):
                continue
            self.anchored.add(g["id"])
            if self.news_time(g["home"]) and self.news_time(g["away"]):
                continue
            try:
                notes, _ = self.game_edges(g, "anchor")
                self.log(f"[{datetime.now():%H:%M:%S}] morning prices {g['away']} @ {g['home']}: "
                         + "; ".join(n for n in notes if "players" in n or "error" in n or "market" in n))
            except Exception as e:
                self.log(f"[{datetime.now():%H:%M:%S}] morning prices {g['away']} @ {g['home']} failed: {e}")

    HEARTBEAT_EVERY = 60 * 60

    def heartbeat(self, teams, errors):
        """One log line an hour while nothing else is logged, so a quiet log can be told from a
        stuck watcher: what was checked, which teams have tonight's lines, what is still missing."""
        mono = time.monotonic()
        if mono - max(getattr(self, "_last_beat", 0.0), getattr(self, "_last_news", 0.0)) < self.HEARTBEAT_EVERY:
            return
        self._last_beat = mono
        have = [t for t in teams if self.news_time(t)]
        missing = [t for t in teams if t not in have]
        nxt = min((g for g in self.slate if _utc(g["start"]) > datetime.now(timezone.utc)),
                  key=lambda g: g["start"], default=None)
        self.log(f"[{datetime.now():%H:%M:%S}] still watching: {len(teams)} teams checked"
                 + (f" ({errors} errors)" if errors else "")
                 + f"; tonight's lines in: {', '.join(have) or 'none'}"
                 + f"; waiting for: {', '.join(missing) or 'none'}"
                 + (f"; next faceoff {nxt['away']} @ {nxt['home']} {_local(nxt['start'])}" if nxt else ""))

    def run(self, interval=120, once=False, gap=1.5, tick=None, stop=None):
        """tick: called once per round (the watcher settles finished picks with it).
        stop: asked before every team check and while waiting; True ends the run (backup.py)."""
        self.log(f"Watching {self.day}: {len(self.slate)} games. Model fit through {self.model.ref}. "
                 f"Alerts -> {ALERTS}")
        self.log(f"Prices: Fortuna {'on' if self.use_fortuna else 'off'}; Betano {'on' if self.betano else 'off'}; Odds API "
                 + (f"on ({self.odds.regions})" if self.odds else "off")
                 + f"; picks with EV >= {self.min_ev:.0%} go to {edges.PAPER.name}")
        for g in self.slate:
            self.log(f"  {g['away']} @ {g['home']}  {_local(g['start'])}  ({g['state']})")
        while True:
            teams = self.pending()
            if not teams:
                self.log("All games have started - done for today.")
                return
            errors = 0
            sync.round_start(self)
            for team in teams:
                if stop and (stop() or self.fortuna_blocked()):
                    return
                try:
                    out = self.check(team)
                except Exception as e:  # network hiccup / page change: log and keep watching
                    out = f"[{datetime.now():%H:%M:%S}] {team}: error {e}"
                    errors += 1
                if out:
                    self.log(out + "\n")
                    self._last_news = time.monotonic()
                self.closing_snapshots()
                time.sleep(gap)
            self.closing_snapshots()
            self.refresh_open_picks()
            self.anchor_snapshots()
            self.heartbeat(teams, errors)
            if tick:
                tick()
            sync.share()
            if once:
                return
            time.sleep(interval)


BOOK_NAMES = {"sazka": "Sazkabet", "fortuna": "Fortuna", "betano": "Betano", "chance": "Chance"}


MODEL_MARKET = edges.PAPER.parent / "model_market.csv"
MM_FIELDS = ["logged_at", "event_id", "commence", "tag", "team", "player", "player_id", "slot", "pp", "point",
             "book", "over", "under", "market_p", "model_p", "lam", "lam_base", "role_diff"]


def log_model_market(rows, game, tag):
    """One row per player, line and two-way book (over AND under quoted, so a no-vig chance exists):
    the model's chance next to the market's. `py -m nhlmodel compare` scores them on finished games.
    lam / lam_base (with / without the reported lines) let it replay other line weights."""
    import csv
    out = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for r in rows:
        if r["side"] != "over":
            continue
        for book, o, u in r.get("two_way", []):
            out.append({"logged_at": now, "event_id": _event(game)["id"], "commence": game["start"], "tag": tag,
                        "team": r["team"], "player": r["player"], "player_id": r["player_id"], "slot": r["slot"],
                        "pp": r["pp"], "point": r["point"], "book": book, "over": o, "under": u,
                        "market_p": round((1 / o) / (1 / o + 1 / u), 4),
                        "model_p": round(r.get("model_raw", r["model_p"]), 4),
                        "lam": round(r["lam"], 4), "lam_base": round(r["lam_base"], 4),
                        "role_diff": round(r["role_diff"], 4)})
    if not out:
        return
    new = not MODEL_MARKET.exists()
    with _mm_lock, open(MODEL_MARKET, "a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, MM_FIELDS)
        if new:
            w.writeheader()
        w.writerows(out)


import threading as _threading  # noqa: E402
_mm_lock = _threading.Lock()  # the clipboard thread logs too


def bet_text(side, point):
    n = int(float(point) + 0.5)
    if side == "over":
        return f"{n}+ bod" if n == 1 else f"{n}+ body"
    return "bez bodu" if n == 1 else f"max {n - 1} bod" if n == 2 else f"max {n - 1} body"


def cancel_text(tips, game, changes):
    """Short Telegram message: one block per tip that the new lineup called off."""
    import html
    e, out = html.escape, []
    for t in tips:
        own = next((c.split(": ", 1)[1] for c in changes if c.startswith(f"MOVE {t['player']}: ")), "")
        own = re.sub(r" \(with [^)]*\)", "", own).replace("->", "→")
        own = own.replace("→ -", "→ bez PP")
        moved = [x for x in own.split("; ") if x and x.split(" → ")[0] != x.split(" → ")[-1]]
        why = ("není v sestavě" if t["why"] == "out" else
               "nová sestava " + ", ".join(moved) if moved else "změna sestavy, důvod tipu zmizel")
        out.append(f"❌ <b>{e(t['player'])}</b> {e(bet_text(t['side'], t['point']))} – tip už neplatí\n{e(why)}\n"
                   f"{e(game['home'])} - {e(game['away'])} {_local(game['start'])}")
    return "\n\n".join(out)


def call_off(rows, game, team, changes, unmatched, log=print):
    """Telegram message for logged tips the team's new lineup no longer supports (edges.lost_reason), once per tip.
    The tip itself stays logged and counts in the results."""
    if _utc(game["start"]) <= datetime.now(timezone.utc):
        return []
    tips = edges.lost_reason(rows, _event(game)["id"], team, unmatched)
    key = lambda t: "cancel|" + "|".join(t[k] for k in ("event_id", "player_id", "side", "point", "logged_at"))  # noqa: E731
    mine = sync.claim([key(t) for t in tips])
    tips = [t for t in tips if key(t) in mine]
    if not tips:
        return []
    from .report import telegram
    log("  tip no longer valid: " + ", ".join(f"{t['player']} {t['side']} {t['point']} ({t['why']})" for t in tips))
    if telegram(cancel_text(tips, game, changes), log):
        edges.mark_cancelled(tips)
    return tips


def picks_text(rows, game, min_ev=edges.MIN_EV):
    """Short Telegram message: one block per new paper pick."""
    import html
    e = html.escape
    out = []
    for r in rows:
        bet = bet_text(r["side"], r["point"])
        name = e(BOOK_NAMES.get(r["book"], r["book"]))
        url = books.match_link(r["book"], game["home"], game["away"])
        book = f'<a href="{e(url)}">{name}</a>' if url else name
        out.append(f"🏒 <b>{e(r['player'])}</b> {e(bet)} @ <b>{r['price']:.2f}</b> {book}\n"
                   f"Vklad <b>{r.get('stake', 1)}/10</b> · EV {r['ev']:+.0%} · min {(1 + min_ev) / r['model_p']:.2f}\n"
                   f"{e(game['home'])} - {e(game['away'])} {_local(game['start'])}")
    return "\n\n".join(out)


def send_picks(rows, game, min_ev=edges.MIN_EV, log=print):
    from .report import telegram
    try:
        telegram(picks_text(rows, game, min_ev), log)
    except Exception as e:  # never let the message stop the pick being published
        log(f"Telegram pick message failed: {e!r}")


def telegram_text(team, opp, game, changes, flagged, best, min_ev=edges.MIN_EV):
    """Phone message for a line change, or None when nothing in it is worth a look.
    For each player whose role moved, 'worth it from' is the lowest decimal price with EV >= min_ev
    on the side the move favours - compare it with Sazkabet / Betano on the phone."""
    import html
    e = html.escape
    movers = sorted((r for r in flagged if abs(edges.role_change(r)) >= edges.MIN_ROLE),
                    key=lambda r: -abs(r["lines"]["p1"] - r["base"]["p1"]))[:5]
    if not movers and not best:
        return None
    out = [f"🏒 <b>{e(team)} lines changed</b> · vs {e(opp)} · {_local(game['start'])}"]
    out += [f"• {e(c)}" for c in changes[:5]] + (["• …"] if len(changes) > 5 else [])
    if movers:
        out.append("")
        for r in movers:
            p, d = r["lines"]["p1"], r["lines"]["p1"] - r["base"]["p1"]
            side, pw = ("1+ point", p) if d > 0 else ("no point", 1 - p)
            out.append(f"<b>{e(r['name'])}</b> {e(r['slot'])}/{e(r['pp'] or '-')} · 1+ pt {p:.0%} ({d:+.0%})"
                       f" → <b>{side}</b> worth it from {(1 + min_ev) / pw:.2f}")
    if best:
        out.append("")
        for r in best[:4]:
            bet = f"{int(r['point'] + 0.5)}+ point" + ("s" if r["point"] > 1 else "") if r["side"] == "over" else "no point"
            out.append(f"✅ paper pick: <b>{e(r['player'])}</b> {bet} @ {r['price']:.2f} "
                       f"{BOOK_NAMES.get(r['book'], r['book'])} (EV {r['ev']:+.0%})")
    out.append(f"\n<i>Check Sazkabet / Betano: a price at or above \"worth it from\" is value - then "
               f"paste the market on the PC.</i>\n<a href=\"{SITE}\">Hockey tips</a>")
    return "\n".join(out)


def _merge(into, offer_map):
    for name, lst in offer_map.items():
        into.setdefault(name, []).extend(lst)


def _event(game):
    return {"id": f"nhl-{game['id']}", "commence_time": game["start"]}


def scan(w, min_ev=0.0, limit=15, teams=None, log=print):
    """Price-check every upcoming game today from all sources; prints as it goes."""
    if not w.has_prices():
        log("No price source: Fortuna reader off and no Odds API key.")
        return
    now = datetime.now(timezone.utc)
    for g in w.slate:
        if _utc(g["start"]) <= now or (teams and not {g["home"], g["away"]} & set(teams)):
            continue
        notes, rows = w.game_edges(g, "scan")
        log(f"\n{g['away']} @ {g['home']}  faceoff {_local(g['start'])}   [" + "; ".join(notes) + "]")
        if rows:
            log("\n".join("  " + x for x in edges.format_rows(rows, min_ev=min_ev, limit=limit).splitlines()))


def detect_game(w, offer_map):
    """Which of today's games the copied players belong to (most names matched). None if unclear."""
    best, best_n = None, 0
    for g in w.slate:
        n = sum(1 for name in offer_map if edges._match(w.model, name, (g["home"], g["away"])))
        if n > best_n:
            best, best_n = g, n
    return best if best_n >= 3 else None


def paste(w, team, text, min_ev=edges.MIN_EV, log_picks=True, log=print):
    """Evaluate prices copied from a bookmaker page (Chance / Sazkabet / Betano / Fortuna).
    team=None: find the game from the player names."""
    book, offer_map = books.parse_any(text)
    if not offer_map:
        return ("Could not find a points market in the clipboard. Copy the whole market section: Chance "
                "game page, Sazkabet 'Kanadské body' tab, Betano 'Body více než/méně než' (after ZOBRAZIT "
                "VŠE), or Fortuna 'Hráč získá kanadský bod'.")
    if team:
        if team not in w.teams:
            return f"{team} has no game on {w.day}"
        _, game = w.teams[team]
    else:
        game = detect_game(w, offer_map)
        if not game:
            return f"{book}: {len(offer_map)} players read, but they don't match any game on {w.day}"
    if _utc(game["start"]) <= datetime.now(timezone.utc):
        log(f"(note: {game['away']} @ {game['home']} has already started - prices are live, picks not logged)")
        log_picks = False
    books.save_snapshot(book, game["home"], game["away"], offer_map, "paste", raw=text)
    rows = w.evaluate_game(game, offer_map)
    if log_picks:  # only pre-game prices belong in the model-vs-market record
        log_model_market(rows, game, "paste")
    out = [f"{book}: {len(offer_map)} players read  ({game['away']} @ {game['home']}, faceoff {_local(game['start'])})",
           edges.format_rows(rows, min_ev=None, limit=25)]
    if log_picks:
        n = 0
        for t in (game["home"], game["away"]):
            news = w.news_time(t)
            if not news:  # morning reads only anchor the price; picks wait for tonight's lines (20 Dec 2026:
                # morning picks went 3 of 11, -3.4u, and could not be judged - no close at those books)
                if any(r["team"] == t for r in rows):
                    out.append(f"   {t}: no picks - tonight's lines not reported yet (prices saved as the pre-news anchor)")
                continue
            new = edges.log_paper([r for r in rows if r["team"] == t], _event(game), t, w.teams[t][0],
                                  lambda r, at=_local(news): f"{edges.role_note(r)} | price read from "
                                  f"{BOOK_NAMES.get(book, book)}, lineup from {at}", news, min_ev, log=out.append)
            n += len(new)
            if new:
                send_picks(new, game, min_ev, log)
        out.append(f"-> {n} pick(s) with EV >= {min_ev:.0%} logged to {edges.PAPER.name}")
        if n:
            from . import publish
            publish.safe_push(log=out.append)
    return "\n".join(out)


def clip_watch(min_ev=edges.MIN_EV, log_picks=True, poll=0.5, log=print, quiet=False):
    """Evaluate every bookmaker points market that gets copied to the clipboard, until Ctrl+C.
    Other clipboard content is ignored. The same text copied twice is evaluated once.
    quiet=True (inside the background watcher): one summary line per copy instead of the table;
    picks still go to paper_bets.csv and Telegram."""
    w, seen = None, set()
    seq = books.clipboard_seq()
    if not quiet:
        log("Watching the clipboard. On the bookmaker page press Ctrl+A, Ctrl+C - results appear here. "
            "Ctrl+C in this window stops.")
    while True:
        try:
            seq, w = _clip_round(seq, w, seen, min_ev, log_picks, log, quiet)
        except Exception as e:  # never let one bad copy stop the clipboard watch
            log(f"[{datetime.now():%H:%M:%S}] clipboard: error {e!r}")
        time.sleep(poll)


def _clip_round(seq, w, seen, min_ev, log_picks, log, quiet):
    """One look at the clipboard. Returns the updated (sequence number, Watcher)."""
    import hashlib
    now_seq = books.clipboard_seq()
    if now_seq is not None and now_seq == seq:
        return seq, w
    seq = now_seq
    text = books.clipboard_text()
    h = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()
    if h in seen or not text.strip():
        return seq, w
    seen.add(h)
    book, offer_map = books.parse_any(text)
    if not offer_map:
        return seq, w
    if w is None or w.day != nhl_today():
        if not quiet:
            log("Loading the model ...")
        w = Watcher(update=False, fortuna=False, betano=False, log=(lambda *a: None) if quiet else log)
    out = paste(w, None, text, min_ev=min_ev, log_picks=log_picks, log=log)
    picks = [l[:22].strip() for l in out.splitlines() if l.endswith("PICK")]
    summary = f"=> {len(picks)} PICK(s): " + "; ".join(picks) if picks else "=> no PICK"
    if quiet:
        log(f"[{datetime.now():%H:%M:%S}] clipboard: {out.splitlines()[0]} {summary}")
    else:
        log(f"\n[{datetime.now():%H:%M:%S}] {book} market copied")
        log(out)
        log(summary)
    return seq, w


def file_logger(path=WATCH_LOG):
    def log(msg=""):
        line = str(msg)
        try:
            print(line, flush=True)
        except Exception:  # no console (pythonw)
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return log


def keep_awake(log=print):
    """Ask Windows not to sleep while the watcher runs (also on battery). The request lives as
    long as this process; the screen may still turn off. Lid close / power button set to Sleep
    still win, so lid action should be 'Do nothing'."""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
            log("Keep-awake: Windows will not sleep while the watcher runs")
    except Exception as e:
        log(f"Keep-awake failed: {e}")


SETTLE_AFTER_H = 3.5  # a game is usually final ~2.5 h after faceoff; shift data follows soon after


def _pick_key(r):
    return r.get("key") or f"{r['event_id']}|{r['player_id']}|{r['side']}|{r['point']}"


def _already_settled():
    import csv
    from . import settle
    try:
        with open(settle.RESULTS, encoding="utf-8", newline="") as f:
            return {_pick_key(r) for r in csv.DictReader(f) if r.get("status") in ("win", "loss", "void")}
    except (OSError, KeyError):
        return set()


def settle_due(settled, log=print):
    """Settle paper picks whose faceoff was SETTLE_AFTER_H+ hours ago and are not settled yet:
    download newly finished games, re-settle, publish to betken.cz. `settled` (a set of pick keys)
    remembers what is done, so a quiet call costs one small CSV read. Never raises."""
    import csv
    from . import publish, settle
    try:
        if not settle.PAPER.exists():
            return
        with open(settle.PAPER, encoding="utf-8", newline="") as f:
            rows = settle.pick_keys(list(csv.DictReader(f)))
        cut = datetime.now(timezone.utc) - timedelta(hours=SETTLE_AFTER_H)
        due = [r for r in rows if _pick_key(r) not in settled
               and datetime.fromisoformat(r["commence"].replace("Z", "+00:00")) < cut]
        if not due:
            return
        ingest.update([ingest.current_season()], log=lambda *a: None,
                      again=sync.ROLE == "backup")  # the server's saved games can be days old: no older points over the laptop's
        out = settle.settle(log)
        new = [r for r in out if r["status"] in ("win", "loss", "void") and _pick_key(r) not in settled]
        settled.update(_pick_key(r) for r in out if r["status"] in ("win", "loss", "void"))
        if not new:
            return
        log(f"[{datetime.now():%H:%M}] settled {len(new)} pick(s):")
        for r in new:
            pnl = f"{float(r['profit']):+.2f}u" if r["profit"] != "" else ""
            log(f"  {r['player']:<22} {r['side']} {r['point']} @ {r['price']}  {r['status']:<4} "
                f"pts={r['pts']}  {pnl}" + (f"  CLV {float(r['clv']):+.1%}" if r["clv"] != "" else ""))
        done = [r for r in out if r["status"] in ("win", "loss")]
        clv = [float(r["clv"]) for r in done if r["clv"] != ""]
        log(f"paper so far: {len(done)} settled, profit {sum(float(r['profit']) for r in done):+.2f}u"
            + (f", mean CLV {sum(clv) / len(clv):+.1%} (n={len(clv)})" if clv else ""))
        publish.safe_push(log=log)
    except Exception as e:
        log(f"[{datetime.now():%H:%M}] settle error: {e!r}")


def forever(interval=120, min_ev=edges.MIN_EV, fortuna=True, betano=True, wake_hour_et=6, log=print, clipboard=True):
    """Watch every NHL day, one after another, until stopped. After the last faceoff of a day it
    sleeps until wake_hour_et (US Eastern) of the next day - lines news usually appears around
    morning skates, ~11:00-13:00 ET (17:00-19:00 CET). Paper picks are settled as their games
    finish (settle_due, every 30 minutes while sleeping and at each new day)."""
    import socket
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47613))  # one watcher at a time
    except OSError:
        log(f"[{datetime.now():%Y-%m-%d %H:%M}] another watcher is already running - exiting")
        return
    keep_awake(log)
    settled = _already_settled()  # after a restart (PC shut down overnight) don't re-report old picks
    if clipboard:  # Sazkabet / Chance markets copied on this PC: picks go to Telegram
        import threading
        threading.Thread(target=clip_watch, kwargs={"min_ev": min_ev, "log": log, "quiet": True},
                         daemon=True, name="clipboard").start()
        log("Clipboard: copied Sazkabet / Chance / Betano / Fortuna markets are checked too")
    if sync.ROLE == "laptop":  # goalie pulls in the European leagues, once a day
        from . import pulllive, pulls
        pulls.start_daily(log)
        pulllive.start(log)  # and the games being played now
    if sync.enable(log):
        sync.start_beating()  # tells the server's backup that this PC is watching
    while True:
        day = nhl_today()
        try:
            log(f"\n===== {datetime.now():%Y-%m-%d %H:%M} new day {day} =====")
            sync.catch_up()
            settle_due(settled, log)
            w = Watcher(day=day, min_ev=min_ev, fortuna=fortuna, betano=betano, log=log)
            try:
                last_settle = [time.monotonic()]

                def tick():  # settle last night's picks during the day too (PC may have been off)
                    if time.monotonic() - last_settle[0] > 1800:
                        last_settle[0] = time.monotonic()
                        settle_due(settled, log)
                w.run(interval=interval, tick=tick)
            finally:
                w.close()
        except Exception as e:  # network down at startup etc.: retry in 10 minutes
            log(f"[{datetime.now():%H:%M:%S}] watcher error: {e!r} - retrying in 10 min")
            time.sleep(600)
            continue
        # sleep until the next NHL day's wake hour
        now = datetime.now(timezone.utc)
        et = now - timedelta(hours=5)
        # the next wake hour still ahead: today's if it is early morning in the US (the watcher
        # finished late, e.g. after the PC slept), else tomorrow's - never skip a slate
        nxt = et.replace(hour=wake_hour_et, minute=0, second=0, microsecond=0)
        if nxt <= et:
            nxt += timedelta(days=1)
        secs = (nxt - et).total_seconds()
        log(f"[{datetime.now():%H:%M}] done for {day}; next check {datetime.now() + timedelta(seconds=secs):%a %H:%M}")
        last = 0.0
        while secs > 0:  # short naps so a sleep/hibernate of the PC doesn't push the wake-up late
            if time.monotonic() - last > 1800:
                last = time.monotonic()
                sync.round_start(w)
                settle_due(settled, log)
                sync.share()
            sync.progress()
            time.sleep(min(secs, 300))
            secs = (nxt - (datetime.now(timezone.utc) - timedelta(hours=5))).total_seconds()

