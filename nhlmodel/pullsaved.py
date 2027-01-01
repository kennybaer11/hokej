"""DEL2 games from pages the user has saved in their own browser:  python -m nhlmodel pulls-add [folder] [--publish]

del-2.org has refused this program since 30 Dec 2026, so nothing here asks the site for anything. The user opens a
finished game, saves its "Spielbericht" and its "Spielerstats" (Ctrl+S, any of the browser's formats), and this reads
the files whose name starts with "DEL2" from the Downloads folder. A third page, "Lineup", is welcome but not needed: the
coach is taken from the team's other games (pullcoach.assign). The files stay where they are.

The official game sheet (gamesheet_<id>.pdf) has all of it on one page, but as a picture. Claude reads it and writes it
down as data/pulls/sheets/<id>.json (see sheet()); it is taken only if it agrees with the sheet's own totals.
Read by the same code as the downloaded reports (pullfeeds.d2), kept in the same files, so the server gets the games too.
"""
import base64
import email
import email.policy
import gzip
import html
import json
import re
from pathlib import Path

from . import pullfeeds as F

KIND = {"timelinerow": 0, "tabelle--goalies": 1, "(Coach)": 2}  # what only that page has: report, box score, line-up
NAME = ("Spielbericht", "Spielerstats", "Lineup")


def _logo(m):
    """Saved "complete", a picture's address is a file beside the page; the club's number is in its name."""
    x = re.sub(r"\.\w+$", "", m[1])
    x = re.sub(r"\(\d+\)$", "", x)
    try:
        ok = re.fullmatch(rb"\d+_\d+_\w+", base64.b32decode(x + "=" * (-len(x) % 8)))
    except ValueError:
        ok = False
    return f'src="/logo/{x}"' if ok else m[0]


def page(path):
    """The page as the site sent it, from .html (only the page, or complete) or .mhtml."""
    b = path.read_bytes()
    if path.suffix.lower() in (".mhtml", ".mht"):
        part = next((p for p in email.message_from_bytes(b, policy=email.policy.default).walk() if p.get_content_type() == "text/html"), None)
        b = part.get_payload(decode=True) if part else b""
    s = b.decode("utf-8", "replace")
    s = re.sub(r'src="(?!https?:)[^"]*/([^"/]+)"', _logo, s)
    return s.replace(f'href="{F.D2}/', 'href="/')


def about(s):
    """The game a page belongs to, as in pullfeeds.d2_list; a text says what is wrong with the page."""
    t = re.search(r"<title>\s*DEL2 \| (.*?) vs\. (.*?) - (\d\d)\.(\d\d)\.(\d\d) \d\d:\d\d", s)
    link = re.search(r'href="(/spiel/[^"/]+_(\d+))/(?:lineup|boxscore|timeline)"', s)
    kind = next((i for x, i in KIND.items() if x in s), None)
    if not t or not link:
        return "not a page of one game"
    if kind is None:
        return "neither Spielbericht nor Spielerstats"
    hero = s[s.find("game-hero-score"):][:3000]
    score = re.search(r'game-hero-score">\s*(\d+)\s*<span>:</span>\s*(\d+)', hero)
    if not score or not re.search(r'game-hero-status[^>]*>\s*(Spiel )?beendet', hero, re.I):
        return "the game was not over when the page was saved"
    extra = set(re.findall(r"<small>(OT|SO)</small>", hero))
    return kind, {"id": link[2], "date": f"20{t[5]}-{t[4]}-{t[3]}", "home": html.unescape(t[1]), "away": html.unescape(t[2]),
                  "score": [int(score[1]), int(score[2])], "so": "SO" in extra, "ot": bool(extra),
                  "urls": [f"{F.D2}{link[1]}/{x}" for x in ("spielbericht", "boxscore", "lineup")]}


def sheet(x):
    """A game sheet written down:
    {"id", "date", "home", "away", "periods": [[1, 1], [1, 2], [1, 0]] (and overtime), "so": false, "coach": [home, away],
     "goals": {"h": [["06:13", "PP2"], ...], "a": [...]}, "pens": {"h": [["11:55", 10, 2], ...], "a": [...]}  (time, number, minutes),
     "toi": {"h": "60:52", "a": "60:52"}  (all goalies together), "ga": {"h": 4, "a": 3}  (goals charged to them)}
    Returns (game as in about(), what does not agree or '')."""
    score = [sum(p[i] for p in x["periods"]) for i in (0, 1)]
    ot = len(x["periods"]) > 3
    g = {"id": x["id"], "date": x["date"], "home": x["home"], "away": x["away"], "score": score, "so": x["so"], "ot": ot,
         "urls": [f"{F.D2}/spiel/x_{x['id']}/{k}" for k in ("spielbericht", "boxscore", "lineup")]}
    for i, w in enumerate("ha"):
        n = [0] * len(x["periods"])
        for t, _ in x["goals"][w]:
            n[min((F.sec(t) - 1) // 1200, len(n) - 1)] += 1
        if n != [p[i] for p in x["periods"]][:3] + ([0] if x["so"] else [p[i] for p in x["periods"]][3:]):
            return g, f"goals per period of {g[('home', 'away')[i]]}"
        bare = sum("EN" in how for _, how in x["goals"]["ah"[i]])
        if x["ga"][w] + bare != len(x["goals"]["ah"[i]]):
            return g, f"goals charged to the goalies of {g[('home', 'away')[i]]}"
    return g, ""


def _write(p, x):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(x, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def add(folder, season, log=print):
    """Put the saved games with the others. Returns those that are new or read differently than before."""
    from .pulls import situations
    out, index = F.ROOT / f"d2_{season}.json", F.ROOT / f"d2_{season}_list.json"
    have = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    games = {g["id"]: g for g in json.loads(index.read_text(encoding="utf-8"))} if index.exists() else {}
    teams = {t for g in have.values() for t in (g["home"], g["away"])}
    found = {}  # game -> (what, {kind: page}), a page saved twice: the later one counts
    files = sorted((p for p in Path(folder).iterdir() if p.is_file() and p.name.startswith("DEL2")
                    and p.suffix.lower() in (".html", ".htm", ".mhtml", ".mht")), key=lambda p: p.stat().st_mtime)
    for p in files:
        s = page(p)
        a = about(s)
        if isinstance(a, str):
            log(f"left out: {p.name}: {a}")
            continue
        g, pages = found.setdefault(a[1]["id"], (a[1], {}))
        g.update(a[1])
        pages[a[0]] = s
    for p in sorted((F.ROOT / "sheets").glob("*.json")):
        x = json.loads(p.read_text(encoding="utf-8"))
        g, wrong = sheet(x)
        if wrong:
            log(f"left out: {p.name}: {wrong} do not agree")
        elif g["id"] not in found:  # the saved pages are the better source
            found[g["id"]] = g, x
    new = []
    for g, pages in sorted(found.values(), key=lambda x: (x[0]["date"], x[0]["id"])):
        name = f"{g['date']} {g['home']} - {g['away']} {g['score'][0]}:{g['score'][1]}"
        y = int(g["date"][:4]) - (int(g["date"][5:7]) < 8)
        if y != season or teams and not {g["home"], g["away"]} <= teams:
            log(f"left out: {name}: not a DEL2 league game of {season}/{(season + 1) % 100:02d}")
            continue
        typed = "toi" in pages
        if lack := [NAME[i] for i in (0, 1) if i not in pages and not typed]:
            if g["id"] not in have:
                log(f"missing: {name}: save its {' and '.join(lack)} page too")
            continue
        raw = pages if typed else [pages.get(i) for i in range(3)]
        r = F.d2({**g, "league": "d2", "season": season}, raw)
        if not r["ok"] or not typed and None in F.d2_gone(raw[1], r["end"]).values():
            log(f"left out: {name}: the page is incomplete, save it again")
            continue
        old = have.get(g["id"])
        if old:
            r["coach"] = {s: r["coach"][s] or old["coach"][s] for s in "ha"}
        if old == r:
            continue
        have[g["id"]], games[g["id"]] = r, g
        (F.ROOT / "raw" / "d2").mkdir(parents=True, exist_ok=True)
        (F.ROOT / "raw" / "d2" / f"{g['id']}.gz").write_bytes(gzip.compress(json.dumps(raw, ensure_ascii=False).encode("utf-8")))
        new.append(r)
        log(f"{'again' if old else 'added'}: {name}: " + ("; ".join(
            f"{x['team']} three down, " + ("pulled" if x["pulled"] else "did not pull") for x in situations(r) if not x["late"]) or "nobody three down late on, changes nothing"))
    if new:
        _write(out, have)
        _write(index, list(games.values()))
    log(f"DEL2: {len(files)} saved pages, {sum('toi' in x for _, x in found.values())} game sheets, {len(new)} games new or changed, {len(have)} in all")
    return new


def main(folder=None, publish=False, log=print):
    from . import pulls
    folder = Path(folder) if folder else Path.home() / "Downloads"
    new = add(folder, pulls.seasons()[-1], log)
    if new and publish:
        pulls.run(fetch=False, publish=True, log=lambda m="": log(m) if str(m).startswith(("pulls", "share")) else None)
    return new
