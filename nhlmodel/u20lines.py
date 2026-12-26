"""World Juniors lines from more than one place, and what they are worth.  Used by nhlmodel/u20.py.

- Inside the Rink previews (read in u20.py): every team, a writer's projection. On 26 Dec 2026 it was wrong
  for Czechia (its 13th forward played on a scoring line) and for the USA.
- FloHockey "projected lines" articles: Canada and the USA, taken from practices and the last game.
- hokej.cz: the OFFICIAL lines of both teams in Czechia's games, about 45 min before faceoff.
merge() turns them into one line-up with a tag per player: official / agreed / single / disputed.
A disputed player (the sources put him in different roles) never becomes a pick.
"""
import html
import re
from datetime import datetime, timedelta

FLO_LIST = "https://www.flohockey.tv/articles"
HOKEJ_LIST = "https://www.hokej.cz/mladez"
CZECH = {"Česko": "CZE", "Norsko": "NOR", "Švédsko": "SWE", "Finsko": "FIN", "Kanada": "CAN", "Švýcarsko": "SUI",
         "USA": "USA", "Německo": "GER", "Slovensko": "SVK", "Lotyšsko": "LAT"}


def _text(x):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).strip()


def parse_flo(s, english):
    """(team, opponent, published, {player: slot}) of one article, or None."""
    head = " ".join(_text(x) for x in re.findall(r"(?s)<title>.*?</title>|<h1.*?</h1>|<p class=\"[^\"]*standfirst.*?</p>", s)).lower()
    found = sorted((m.start(), c) for n, c in english.items() for m in [re.search(rf"\b{re.escape(n)}\b", head)] if m)
    teams = list(dict.fromkeys(c for _, c in found))
    pub = re.search(r'"datePublished"\s*:\s*"([^"]+)"', s)
    if len(teams) != 2 or not pub:
        return None
    sec = dict(re.findall(r"(?s)<h3[^>]*>\s*(Forwards|Defense)\s*</h3>(.*?)(?=<h3|<h2)", s))
    slots = {}
    for key, tag, size, last in (("Forwards", "F", 3, 5), ("Defense", "D", 2, 4)):
        n = 0
        for li in re.findall(r"(?s)<li[^>]*>(.*?)</li>", sec.get(key, "")):
            who = [re.sub(r"\s*\([^)]*\)", "", w).strip() for w in re.split(r"\s+[–—-]\s+", _text(li))]
            n += len(who) == size
            slots.update({w: f"{tag}{min(n, last) if len(who) == size else last}" for w in who if w})
    if sum(v[0] == "F" for v in slots.values()) < 9:
        return None
    return teams[0], teams[1], datetime.fromisoformat(pub[1].replace("Z", "+00:00")), slots


def flo(get, english, seen, log):
    """Every readable projected-lines article on the front list; `seen` keeps parsed articles by address."""
    links = {x for x in re.findall(r"/articles/\d+-[a-z0-9-]+", get(FLO_LIST))
             if re.search(r"lines|lineup", x) and re.search(r"world-junior|wjc", x) and "rosters" not in x}
    for x in sorted(links - set(seen)):
        try:
            seen[x] = parse_flo(get("https://www.flohockey.tv" + x), english)
        except Exception as e:
            log(f"flohockey {x} failed: {e!r}")
    return [v for v in seen.values() if v]


def full_name(surname, pools, tokens):
    """'Lev' -> 'Jakub Lev' when exactly one known player fits; otherwise the surname as printed.
    The first pool (official line-ups) decides before the second (previews, which have typos)."""
    t = {w for w in tokens(surname) if len(w) > 1}
    first = [w for w in tokens(surname) if len(w) == 1]
    for pool in pools:
        hit = [n for n in pool if t and t <= tokens(n) and (not first or any(w[0] == first[0] for w in tokens(n) - t))]
        hit = sorted(hit, key=lambda n: len(tokens(n)))
        if hit:
            return hit[0] if all(tokens(hit[0]) <= tokens(n) for n in hit) else surname
    return surname


def parse_hokej(s, pools, tokens):
    """({team: {player: slot}}, day, month) from the text 'Česko: goalie (goalie) – D, D, ... – F, F, F – ... Trenér'."""
    t = _text(re.sub(r"(?s)<(script|style).*?</\1>", "", s))
    d = re.search(r"\b(\d{1,2})\. (prosince|ledna) \d{1,2}:\d\d", t)
    out = {}
    for cz, body in re.findall(rf"\b({'|'.join(CZECH)}): ([^:]{{80,900}}?)\.? Trenér", t):
        groups = [[w.strip() for w in g.split(",") if w.strip()] for g in body.split(" – ")]
        slots, f = {}, 0
        for i, g in enumerate(groups[1:]):
            if i == 0 and len(g) >= 5:
                slots.update({w: f"D{min(k // 2 + 1, 4)}" for k, w in enumerate(g)})
            elif len(g) == 3:
                f += 1
                slots.update({w: f"F{min(f, 5)}" for w in g})
            else:
                slots.update({w: "F5" for w in g})
        if f >= 3 and any(v[0] == "D" for v in slots.values()):
            out[CZECH[cz]] = {full_name(w, pools, tokens): v for w, v in slots.items()}
    return out, (int(d[1]), 12 if d[2] == "prosince" else 1) if d else None


def hokej(get, start, pools, tokens):
    """Official lines of the Czech game starting at `start`, or {}."""
    links = [x.split("?")[0] for x in re.findall(r'href="(/mladez-clanek/[^"]+)"', get(HOKEJ_LIST))
             if re.search(r"online|sestav", x) and re.search(r"msj|ms-20|u20|dvacit", x)]
    for x in list(dict.fromkeys(links))[:3]:
        lines, day = parse_hokej(get("https://www.hokej.cz" + x), pools, tokens)
        if len(lines) == 2 and day in {(d.day, d.month) for d in (start, start - timedelta(hours=8))}:
            return lines
    return {}


def merge(sources, share, match):
    """[(name, official, {player: slot})] -> {player: (slot, tag, share)}. The last official source wins."""
    official = [x for _, o, x in sources if o]
    if official:
        return {p: (s, "official", share[s]) for p, s in official[-1].items()}
    sources = [x for _, _, x in sources]
    if not sources:
        return {}
    if len(sources) == 1:
        return {p: (s, "single", share[s]) for p, s in sources[0].items()}
    a, b = sources[0], sources[-1]
    out, used = {}, set()
    for p, s in b.items():
        q = match(p, list(a))
        used.add(q)
        if q is None:
            out[p] = (s, "disputed", share[s] / 2)
        else:
            same = a[q] == s or s[0] == a[q][0] and share[s] == share[a[q]]
            out[p] = (s, "agreed" if same else "disputed", (share[s] + share[a[q]]) / 2)
    out.update({p: (s, "disputed", share[s] / 2) for p, s in a.items() if p not in used})
    return out
