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
