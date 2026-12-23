"""Extraliga lineups from hokej.cz's live commentary ("Úvodní sestavy"), in the shape of the onlajny
lineup file. The file is the main source, but for 22 Dec 2026 it was never published; the text is there
for 193 of the season's first 197 games and is sometimes out half an hour earlier.

"<b>Team:</b> Goalie (Backup) – D, D, D, D, D, D, D – F, F, F – F, F, F – F, F, F – F, F, F – F."
Defencemen come in pairs, forwards in threes, extras at the end. Names are surnames, with an initial or
first name only where a team has two of them, so they are matched to players seen in earlier lineup files.
"""
import html
import re
import unicodedata
from collections import defaultdict

KNOWN = defaultdict(dict)  # team -> {player id: (first name, surname, 'BK' | 'UT'...)}


def norm(s):
    s = unicodedata.normalize("NFKD", html.unescape(s)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z. ]+", " ", s).strip()


def remember(team, side_roster):
    for p in (side_roster or {}).values():
        if p.get("id") and p.get("position") != "GK":
            KNOWN[team][p["id"]] = (p.get("name") or "", p.get("surname") or "", p.get("position"))


def message(commentary):
    """The latest lineup message in a commentary file, or None."""
    items = next(iter((commentary.get("comments") or {}).values()), [])
    hit = [it["message"] for it in items if isinstance(it.get("message"), str)
           and re.search(r"vodní sestavy", it["message"], re.I)]
    return hit[0] if hit else None


def _find(team, text, taken):
    n = norm(re.sub(r"\((?:A|C)\)", "", text))
    m = re.match(r"([a-z]{1,2})\. ?(.+)$", n)
    first, sur = (m.group(1), m.group(2)) if m else ("", n)
    cand = [(pid, norm(f), norm(s)) for pid, (f, s, _) in KNOWN[team].items() if pid not in taken]
    hit = [c for c in cand if c[2] == sur and c[1].startswith(first)]
    if not hit and not m:  # "David Moravec", or a double surname given in part
        hit = [c for c in cand if f"{c[1]} {c[2]}" == sur or f"{c[1].split(' ')[0]} {c[2]}" == sur]
    return hit[0][0] if len(hit) == 1 else None


def _team(team, block):
    """({slot: player}, names not matched) for one team's part of the message."""
    groups = [[x.strip(" .") for x in re.split(r",", g) if x.strip(" .")]
              for g in re.split(r"\s+[–—-]\s+", block.strip())]
    out, miss, taken = {}, [], set()
    if len(groups) < 5 or not 4 <= len(groups[1]) <= 10:
        return {}, ["unreadable"]
    todo = [(f"2{i // 2 + 1}{i % 2 + 1}", x) for i, x in enumerate(groups[1])]
    line = 0
    for g in groups[2:]:
        line += 1
        todo += [(f"3{line}{i + 1}", x) for i, x in enumerate(g)]
    for slot, x in todo:
        pid = _find(team, x, taken)
        if pid is None:
            miss.append(x)
            continue
        taken.add(pid)
        f, s, pos = KNOWN[team][pid]
        if (pos == "BK") != (slot[0] == "2"):  # a forward among the defencemen (OLO 22 Dec) says nothing about his line
            miss.append(f"{x} (out of position)")
            continue
        out[slot] = {"id": pid, "name": f, "surname": s, "position": pos}
    return out, miss


def rosters(commentary, home, away):
    """({'home': {...}, 'guest': {...}}, unmatched names) or (None, reason) when there is no usable text."""
    msg = message(commentary)
    if not msg:
        return None, ["no lineup text yet"]
    text = re.sub(r"\s*<br\s*/?>\s*", "\n", msg)
    blocks = re.findall(r"<b>([^<]+?):?\s*</b>:?[ \t]*([^\n]+)", text)
    blocks = [(t, b) for t, b in blocks if not re.search(r"sestav|rozhod|trenér", t, re.I) and len(b) > 80]
    if len(blocks) != 2:
        return None, [f"{len(blocks)} teams in the text"]
    h, m1 = _team(home, blocks[0][1])
    a, m2 = _team(away, blocks[1][1])
    if min(len(h), len(a)) < 14:  # wrong team order or an unknown layout
        return None, [f"only {len(h)} + {len(a)} players matched"]
    return {"home": h, "guest": a}, m1 + m2
