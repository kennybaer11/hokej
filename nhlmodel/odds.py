"""The Odds API (v4) client for NHL player props.

Key: environment variable HOKEJ_ODDS_API_KEY, or the file odds_api_key.txt in the project root.
Cost: 1 credit per market per region per event-odds call. Listing events is free.
Every odds response is saved to data/odds/<date>/ (needed later for closing-line value).
"""
import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .api import DATA, UA
from .news import SLUGS

BASE = "https://api.the-odds-api.com/v4"
SPORT = "icehockey_nhl"
ROOT = DATA.parent
ODDS_DIR = DATA / "odds"
_BY_SLUG = {v: k for k, v in SLUGS.items()}


class NoKey(RuntimeError):
    pass


def api_key():
    key = os.environ.get("HOKEJ_ODDS_API_KEY", "").strip()
    f = ROOT / "odds_api_key.txt"
    if not key and f.exists():
        key = f.read_text(encoding="utf-8").strip()
    if not key:
        raise NoKey("No Odds API key: put it in odds_api_key.txt (project root) or set HOKEJ_ODDS_API_KEY.")
    return key


def team_code(full_name):
    s = unicodedata.normalize("NFKD", full_name).encode("ascii", "ignore").decode().lower()
    return _BY_SLUG.get(re.sub(r"[^a-z0-9]+", "-", s.replace(".", "")).strip("-"))


class OddsClient:
    def __init__(self, regions="us", log=print):
        self.key, self.regions, self.log = api_key(), regions, log
        self.remaining = self.used = None

    def _get(self, path, **params):
        params["apiKey"] = self.key
        url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                self.remaining = resp.headers.get("x-requests-remaining", self.remaining)
                self.used = resp.headers.get("x-requests-used", self.used)
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Odds API {e.code}: {body}") from None

    def events(self):
        """Upcoming NHL events (free). Adds NHL team codes."""
        out = []
        for e in self._get(f"/sports/{SPORT}/events"):
            e["home"], e["away"] = team_code(e["home_team"]), team_code(e["away_team"])
            out.append(e)
        return out

    def event_props(self, event, markets="player_points", tag="scan"):
        """Odds for one event (costs markets x regions credits). Snapshot saved to disk."""
        js = self._get(f"/sports/{SPORT}/events/{event['id']}/odds", regions=self.regions,
                       markets=markets, oddsFormat="decimal")
        now = datetime.now(timezone.utc)
        js["_fetched"] = now.isoformat()
        js["_tag"] = tag
        d = ODDS_DIR / event["commence_time"][:10]
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{event['away']}@{event['home']}_{now:%H%M%S}_{tag}.json").write_text(json.dumps(js), encoding="utf-8")
        return js


def offers(js, market="player_points"):
    """{player name: [{book, point, over, under}]} from an event-odds response (decimal prices)."""
    out = {}
    for bk in js.get("bookmakers", []):
        for mk in bk.get("markets", []):
            if mk.get("key") != market:
                continue
            lines = {}
            for o in mk.get("outcomes", []):
                name, point = o.get("description"), o.get("point")
                if not name or point is None:
                    continue
                d = lines.setdefault((name, point), {"book": bk["key"], "point": point, "over": None, "under": None})
                side = o.get("name", "").lower()
                if side in ("over", "under"):
                    d[side] = o.get("price")
            for (name, _), d in lines.items():
                out.setdefault(name, []).append(d)
    return out
