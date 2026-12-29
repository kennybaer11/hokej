"""Thin NHL API client with an on-disk JSON cache (stdlib only)."""
import json
import re
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

UA = "hokej-model/0.1"
WEB = "https://api-web.nhle.com/v1"
STATS = "https://api.nhle.com/stats/rest/en"
DATA = Path(__file__).resolve().parent.parent / "data"
RAW = DATA / "raw"
PROCESSED = DATA / "processed"
WEEK = DATA / "nhl_week.json"  # the current week of games, for pullgames.py


def get_json(url, cache=None, retries=4):
    """GET a JSON document; if `cache` is given, read/write it there."""
    if cache is not None and cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                raise
            time.sleep(2 ** attempt)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last = e
            time.sleep(2 ** attempt)
    else:
        raise RuntimeError(f"failed to fetch {url}: {last}")
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(data), encoding="utf-8")
    return data


def schedule(day):
    data = get_json(f"{WEB}/schedule/{day}")
    if abs(date.fromisoformat(str(day)) - date.today()) <= timedelta(1) and data.get("gameWeek"):
        WEEK.write_text(json.dumps({"gameWeek": data["gameWeek"]}), encoding="utf-8")
    return data


def play_by_play(game_id):
    return get_json(f"{WEB}/gamecenter/{game_id}/play-by-play", RAW / "pbp" / f"{game_id}.json")


def play_by_play_again(game_id):
    """The play-by-play once more: the NHL sometimes changes who scored or assisted after the game. The new one is kept
    only when it is whole (final, its goals add up to the score); else, and when nothing changed, the old one stays."""
    path = RAW / "pbp" / f"{game_id}.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    new = get_json(f"{WEB}/gamecenter/{game_id}/play-by-play")
    goals = sum(p.get("typeDescKey") == "goal" and p["periodDescriptor"]["periodType"] != "SO" for p in new.get("plays", []))
    shootout = (new.get("gameOutcome") or {}).get("lastPeriodType") == "SO"
    if new.get("gameState") not in ("OFF", "FINAL") or goals + shootout != new["homeTeam"]["score"] + new["awayTeam"]["score"]:
        return old or play_by_play(game_id)
    if new != old:
        write_json(path, new)
    return new


def shifts(game_id, pbp=None):
    """Shift chart in the stats-API shape. Falls back to the HTML TOI reports, because the
    JSON endpoint is empty for a large share of games."""
    cache = RAW / "shifts" / f"{game_id}.json"
    data = get_json(f"{STATS}/shiftcharts?cayenneExp=gameId={game_id}", cache)
    if data.get("data"):
        return data
    cache.unlink(missing_ok=True)
    if pbp is None:
        return data
    hcache = RAW / "shifts_html" / f"{game_id}.json"
    if hcache.exists():
        return json.loads(hcache.read_text(encoding="utf-8"))
    data = {"data": _html_shifts(game_id, pbp)}
    if data["data"]:
        hcache.parent.mkdir(parents=True, exist_ok=True)
        hcache.write_text(json.dumps(data), encoding="utf-8")
    return data


FULL = 11.4  # players on the ice on average in regulation, goalies included; whole lists are at 11.4-12


def on_ice(data):
    """Average number of players on the ice in periods 1-3 by this shift list; a doubled shift counts once."""
    sec = lambda s: int(s.split(":")[0]) * 60 + int(s.split(":")[1])
    seen = {}
    for x in data.get("data") or []:
        if x.get("typeCode") == 517 and x["period"] <= 3 and x.get("startTime") and x.get("endTime"):
            seen.setdefault((x["playerId"], x["period"]), set()).update(range(sec(x["startTime"]), sec(x["endTime"])))
    return sum(map(len, seen.values())) / 3600


def shifts_again(game_id, pbp):
    """The shifts once more, some hours after the game: right after it the NHL's list is often cut short. Later the
    same address can also turn empty, so the fullest of the old list, the new one and the HTML reports is kept."""
    cache = RAW / "shifts" / f"{game_id}.json"
    hcache = RAW / "shifts_html" / f"{game_id}.json"
    old = next((json.loads(p.read_text(encoding="utf-8")) for p in (cache, hcache) if p.exists()), {"data": []})
    best = max(old, get_json(f"{STATS}/shiftcharts?cayenneExp=gameId={game_id}"), key=on_ice)
    if on_ice(best) < FULL:
        best = max(best, {"data": _html_shifts(game_id, pbp)}, key=on_ice)
    if best is not old:
        write_json(cache, best)
    return best


def write_json(path, data):
    """Write in one step, so that another program never reads half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


_PLAYER_RE = re.compile(r'class="playerHeading[^"]*"[^>]*>\s*(\d+)\s+([^<]*)</td>(.*?)(?=class="playerHeading|$)', re.S)
_ROW_RE = re.compile(r'<tr class="\s*(?:odd|even)Color">(.*?)</tr>', re.S)
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def _html_shifts(game_id, pbp):
    gid = str(game_id)
    season = f"{gid[:4]}{int(gid[:4]) + 1}"
    out = []
    for prefix, side in (("TH", "homeTeam"), ("TV", "awayTeam")):
        team_id = pbp[side]["id"]
        by_num = {r["sweaterNumber"]: r["playerId"] for r in pbp.get("rosterSpots", []) if r["teamId"] == team_id}
        url = f"https://www.nhl.com/scores/htmlreports/{season}/{prefix}{gid[4:]}.HTM"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                html = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError):
            return []
        for num, _name, body in _PLAYER_RE.findall(html):
            pid = by_num.get(int(num))
            if pid is None:
                continue
            for row in _ROW_RE.findall(body):
                tds = [re.sub(r"<[^>]+>|&nbsp;", "", c).strip() for c in _TD_RE.findall(row)]
                if len(tds) < 5 or "/" not in tds[2] or "/" not in tds[3]:
                    continue
                per = 4 if tds[1].upper() == "OT" else int(tds[1]) if tds[1].isdigit() else 99
                out.append({"typeCode": 517, "period": per, "playerId": pid, "teamId": team_id,
                            "startTime": tds[2].split("/")[0].strip(), "endTime": tds[3].split("/")[0].strip()})
    return out
