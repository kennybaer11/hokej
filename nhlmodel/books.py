"""Czech bookmaker player-points prices.

- Fortuna: read automatically with a headless browser (public pages, no login). robots.txt asks
  for a 20 s crawl delay, which the reader keeps between page loads.
- Sazkabet (Allwyn) and Betano block automated browsers, so their prices come from the clipboard:
  copy the points market on the match page, then run `py -m nhlmodel paste <TEAM>`.

All parsers return {player name: [{book, point, over, under}]} - the same shape as odds.offers(),
so edges.evaluate() works on any mix of sources. 'over 0.5' = 1+ point, 'over 1.5' = 2+ points.
"""
import json
import re
import subprocess
import time
import unicodedata
from datetime import datetime, timezone

from .api import DATA
from .news import SLUGS

ODDS_DIR = DATA / "odds"
NICK = {ab: slug.rsplit("-", 1)[-1] for ab, slug in SLUGS.items()}  # 'oilers', 'knights', ...
_FLOAT = re.compile(r"^\d{1,3}(?:[.,]\d{1,2})?$")


def _norm(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()


def _isf(s):
    return bool(_FLOAT.match(s.strip()))


def _f(s):
    return float(s.strip().replace(",", "."))


def _swap(name):
    """'Nugent-Hopkins Ryan' -> 'Ryan Nugent-Hopkins' (Fortuna / Sazkabet list surname first)."""
    t = name.split()
    return " ".join([t[-1]] + t[:-1]) if len(t) > 1 else name


def _pairs(lines, i, stop=lambda s: False):
    """Read 'name, price' pairs from line i; single header lines (team names) are skipped.
    Stops at a line where stop(line) is true (next market heading), or at the first line that
    is neither a pair nor a header followed by a pair."""
    out = []
    while i < len(lines) - 1:
        if stop(lines[i]):
            break
        if _isf(lines[i + 1]) and not _isf(lines[i]):
            out.append((lines[i], _f(lines[i + 1])))
            i += 2
        elif i + 2 < len(lines) and _isf(lines[i + 2]) and not _isf(lines[i + 1]):
            i += 1  # header such as 'Montreal Canadiens'
        else:
            break
    return out


def _add(m, book, name, point, side, price):
    lst = m.setdefault(name, [])
    for d in lst:
        if d["point"] == point and d["book"] == book:
            d[side] = price
            return
    lst.append({"book": book, "point": point, "over": price if side == "over" else None,
                "under": price if side == "under" else None})


def _lines(text):
    return [s.strip() for s in text.replace("\r", "").split("\n") if s.strip()]


# ---------------- parsers ----------------
def parse_fortuna(text):
    L, m = _lines(text), {}
    for head, point in (("Hráč získá kanadský bod včetně prodloužení", 0.5),
                        ("Hráč získá 2 a více kanadských bodů včetně prodloužení", 1.5)):
        for i, s in enumerate(L):
            if s == head:
                for name, price in _pairs(L, i + 1, stop=lambda x: x.startswith("Hráč")):
                    _add(m, "fortuna", _swap(name), point, "over", price)
    return m


def parse_sazka(text):
    L, m = _lines(text), {}
    kinds = (("Získá kanadský bod - ", 0.5, "over"), ("Získá 2+ kanadských bodů - ", 1.5, "over"),
             ("Nezíská kanadský bod - ", 0.5, "under"))
    is_head = lambda x: any(x.startswith(p) for p, _, _ in kinds)
    for i, s in enumerate(L):
        for prefix, point, side in kinds:
            if s.startswith(prefix):
                for name, price in _pairs(L, i + 1, stop=is_head):
                    _add(m, "sazka", _swap(name), point, side, price)
    return m


def parse_betano(text):
    L, m = _lines(text), {}
    for i, s in enumerate(L):
        if s != "Body více než/méně než":
            continue
        j = i + 1
        while j < len(L) and L[j] in ("Hranice", "Více než", "Méně než"):
            j += 1
        while j + 3 < len(L) and not _isf(L[j]) and _isf(L[j + 1]) and _isf(L[j + 2]) and _isf(L[j + 3]):
            name, point = L[j], _f(L[j + 1])
            _add(m, "betano", name, point, "over", _f(L[j + 2]))
            _add(m, "betano", name, point, "under", _f(L[j + 3]))
            j += 4
    return m


CHANCE_HEAD = "Počet kanadských bodů hráče v zápasu včetně prodloužení"
CHANCE_LABELS = {"Získá bod": (0.5, "over"), "Nezíská bod": (0.5, "under"),
                 "Získá 2 a více bodů": (1.5, "over"), "Získá 3 a více bodů": (2.5, "over")}


def parse_chance(text):
    """Chance: per player 'Získá bod' / 'Nezíská bod' / 'Získá 2 a více bodů' / 'Získá 3 a více bodů'."""
    L, m = _lines(text), {}
    for i, s in enumerate(L):
        if s != CHANCE_HEAD:
            continue
        j, name = i + 1, None
        while j < len(L):
            x = L[j]
            if x in CHANCE_LABELS and j + 1 < len(L) and _isf(L[j + 1]) and name:
                point, side = CHANCE_LABELS[x]
                _add(m, "chance", _swap(name), point, side, _f(L[j + 1]))
                j += 2
            elif j + 1 < len(L) and L[j + 1] in CHANCE_LABELS and not _isf(x):
                name = x
                j += 1
            else:
                break  # end of the market
    return m


def parse_any(text):
    """Detect the bookmaker from the copied text."""
    if CHANCE_HEAD in text:
        return "chance", parse_chance(text)
    if "kanadských bodů - " in text or "Nezíská kanadský bod" in text:
        return "sazka", parse_sazka(text)
    if "Body více než/méně než" in text:
        return "betano", parse_betano(text)
    if "Hráč získá kanadský bod" in text:
        return "fortuna", parse_fortuna(text)
    return None, {}


def clipboard():
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
                       capture_output=True, timeout=20)
    return r.stdout.decode("utf-8", errors="replace")


def save_snapshot(book, home, away, offers, tag, raw=None):
    now = datetime.now(timezone.utc)
    d = ODDS_DIR / datetime.now().date().isoformat()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{away}@{home}_{now:%H%M%S}_{book}_{tag}.json").write_text(
        json.dumps({"book": book, "fetched": now.isoformat(), "tag": tag, "offers": offers,
                    "raw": raw[:200000] if raw else None}, ensure_ascii=False), encoding="utf-8")


# ---------------- Fortuna reader ----------------
class Fortuna:
    LIST = "https://www.ifortuna.cz/sazeni/hokej/usa-3/nhl"
    HEADS = ("Hráč získá kanadský bod včetně prodloužení", "Hráč získá 2 a více kanadských bodů včetně prodloužení")
    CRAWL_DELAY = 20.0

    def __init__(self, log=print):
        from playwright.sync_api import sync_playwright  # imported lazily: optional dependency
        self.log = log
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._ctx = self._browser.new_context(locale="cs-CZ", viewport={"width": 1280, "height": 2200})
        self._last = 0.0
        self._links = {}

    def close(self):
        try:
            self._browser.close()
            self._pw.stop()
        except Exception:
            pass

    def _goto(self, page, url):
        wait = self.CRAWL_DELAY - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        self._last = time.monotonic()
        if resp is not None and resp.status >= 400:
            raise RuntimeError(f"Fortuna returned HTTP {resp.status} for {url}")
        page.wait_for_timeout(4000)

    @staticmethod
    def _cookies(page):
        for label in ("Jen nezbytné", "JEN NEZBYTNÉ"):
            btn = page.get_by_role("button", name=label)
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                page.wait_for_timeout(800)
                return

    def match_url(self, page, home, away):
        key = (home, away)
        if key not in self._links:
            self._goto(page, self.LIST)
            hrefs = page.evaluate("() => [...document.querySelectorAll('a')].map(a => a.getAttribute('href'))"
                                  ".filter(h => h && h.startsWith('/sazeni/hokej/'))")
            for h in hrefs:
                slug = h.rstrip("/").rsplit("/", 1)[-1]
                for (hh, aa) in [(home, away)]:
                    if NICK[hh] in slug and NICK[aa] in slug:
                        self._links[key] = "https://www.ifortuna.cz" + h.split("?")[0]
        return self._links.get(key)

    def prices(self, home, away, tag="scan"):
        """{player: [...]} for one game, or {} if Fortuna has no points market yet."""
        page = self._ctx.new_page()
        try:
            url = self.match_url(page, home, away)
            if not url:
                return {}
            self._goto(page, url)
            self._cookies(page)
            for head in self.HEADS:
                loc = page.get_by_text(head, exact=True)
                if loc.count():
                    loc.first.scroll_into_view_if_needed()
                    loc.first.click()
                    page.wait_for_timeout(1200)
            text = page.inner_text("body")
            offers = parse_fortuna(text)
            if offers:
                save_snapshot("fortuna", home, away, offers, tag)
            return offers
        finally:
            page.close()
