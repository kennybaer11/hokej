"""Czech bookmaker player-points prices.

- Fortuna: read automatically with a headless browser (public pages, no login). robots.txt asks
  for a 20 s crawl delay, which the reader keeps between page loads.
- Sazkabet (Allwyn) and Betano block automated browsers, so their prices come from the clipboard:
  copy the points market on the match page, then run `py -m nhlmodel paste` (or leave
  `py -m nhlmodel paste --watch` running: every copy is evaluated automatically).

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


def clipboard_seq():
    """Windows clipboard change counter (cheap to poll); None off Windows."""
    try:
        import ctypes
        return ctypes.windll.user32.GetClipboardSequenceNumber()
    except Exception:
        return None


def clipboard_text():
    """Clipboard text via the Win32 API (no PowerShell start-up); falls back to clipboard()."""
    try:
        import ctypes
        from ctypes import wintypes
        u, k = ctypes.windll.user32, ctypes.windll.kernel32
        u.GetClipboardData.restype = wintypes.HANDLE
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalLock.argtypes = k.GlobalUnlock.argtypes = [wintypes.HANDLE]
        for _ in range(10):  # the copying app may still hold the clipboard
            if u.OpenClipboard(None):
                break
            time.sleep(0.05)
        else:
            return ""
        try:
            h = u.GetClipboardData(13)  # CF_UNICODETEXT
            if not h:
                return ""
            ptr = k.GlobalLock(h)
            try:
                return ctypes.wstring_at(ptr) if ptr else ""
            finally:
                k.GlobalUnlock(h)
        finally:
            u.CloseClipboard()
    except Exception:
        return clipboard()


def clipboard():
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
                       capture_output=True, timeout=20)
    return r.stdout.decode("utf-8", errors="replace")


LINKS = ODDS_DIR / "links.json"
LEAGUE_URL = {  # used when the match page itself is unknown (clipboard books)
    "fortuna": "https://www.ifortuna.cz/sazeni/hokej/usa-3/nhl",
    "betano": "https://www.betano.cz/sport/ledni-hokej/usa/nhl/10118/",
    "sazka": "https://www.allwyn.cz/kurzove-sazky/kurzy/8/292",
    "chance": "https://www.chance.cz/kurzy/ledni-hokej-nhl-23",
}


def _link_key(book, a, b):
    return "|".join([book, *sorted([a, b])])


def remember_link(book, home, away, url):
    """Keep the latest match-page URL per book and team pair (data/odds/links.json)."""
    try:
        js = json.loads(LINKS.read_text(encoding="utf-8")) if LINKS.exists() else {}
        js[_link_key(book, home, away)] = {"url": url, "at": datetime.now(timezone.utc).isoformat()}
        LINKS.parent.mkdir(parents=True, exist_ok=True)
        LINKS.write_text(json.dumps(js, indent=0), encoding="utf-8")
    except (OSError, ValueError):
        pass


def match_link(book, team, opp, max_age_h=36):
    """Match page on the book if it was read in the last day and a half (so a link from an
    earlier meeting of the same teams is never reused), else the book's NHL page (or None)."""
    try:
        js = json.loads(LINKS.read_text(encoding="utf-8")) if LINKS.exists() else {}
        e = js.get(_link_key(book, team, opp))
        if e and (datetime.now(timezone.utc) - datetime.fromisoformat(e["at"])).total_seconds() < max_age_h * 3600:
            return e["url"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return LEAGUE_URL.get(book)


def save_snapshot(book, home, away, offers, tag, raw=None, team_goals=None):
    now = datetime.now(timezone.utc)
    d = ODDS_DIR / datetime.now().date().isoformat()
    d.mkdir(parents=True, exist_ok=True)
    js = {"book": book, "fetched": now.isoformat(), "tag": tag, "offers": offers,
          "raw": raw[:200000] if raw else None}
    if team_goals:
        js["team_goals"] = team_goals
    (d / f"{away}@{home}_{now:%H%M%S}_{book}_{tag}.json").write_text(
        json.dumps(js, ensure_ascii=False), encoding="utf-8")


def latest_offers(team, opp, max_age_h=12):
    """{book: offer_map} - the newest saved snapshot per book for this game (either home/away order, any
    tag: watcher reads, refreshes and on-request Chance / Sazkabet reads), from the last max_age_h hours."""
    now = datetime.now(timezone.utc)
    best = {}
    for pat in (f"*/{opp}@{team}_*.json", f"*/{team}@{opp}_*.json"):
        for f in ODDS_DIR.glob(pat):
            try:
                js = json.loads(f.read_text(encoding="utf-8"))
                fetched = datetime.fromisoformat(js["fetched"])
            except (OSError, ValueError, KeyError):
                continue
            if (now - fetched).total_seconds() / 3600 > max_age_h or not js.get("offers"):
                continue
            if js["book"] not in best or fetched > best[js["book"]][0]:
                best[js["book"]] = (fetched, js["offers"])
    return {b: v[1] for b, v in best.items()}


def name_key(name):
    """Order- and accent-free player key: 'Nemec Šimon' == 'Simon Nemec', 'Aho Sebastian (1997)' == 'Sebastian Aho'."""
    return frozenset(re.findall(r"[a-z]+", _norm(re.sub(r"\(.*?\)", "", name))))


def latest_team_goals(home, away, max_age_h=18):
    """Most recent market team-goals estimate saved for this game (any book), or None."""
    now = datetime.now(timezone.utc)
    best = None
    for f in sorted(ODDS_DIR.glob(f"*/{away}@{home}_*.json")):
        try:
            js = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tg = js.get("team_goals")
        if not tg:
            continue
        age = (now - datetime.fromisoformat(js["fetched"])).total_seconds() / 3600
        if age <= max_age_h and (best is None or js["fetched"] > best[0]):
            best = (js["fetched"], tg)
    return best[1] if best else None


def _poisson_cdf(k, mu):
    import math
    return sum(math.exp(-mu) * mu ** i / math.factorial(i) for i in range(int(k) + 1))


def fit_mu(lines):
    """Poisson mean that best fits no-vig P(over L) for lines [(L, p_over)] (least squares)."""
    if not lines:
        return None
    best = None
    for i in range(50, 600):
        mu = i / 100
        err = sum((1 - _poisson_cdf(L, mu) - p) ** 2 for L, p in lines)
        if best is None or err < best[0]:
            best = (err, mu)
    return best[1]


def parse_betano_team_goals(data):
    """Market expected regulation goals per team from Betano's team-total markets
    (HGTO home / AGTO away: 'Více než / Méně než' at 1.5, 2.5, 3.5)."""
    markets = (data.get("event") or {}).get("markets") or data.get("markets") or []
    out = {}
    for mk in markets:
        side = {"HGTO": "home", "AGTO": "away"}.get(str(mk.get("type")))
        if not side:
            continue
        by_line = {}
        for s in mk.get("selections", []):
            L, name, price = s.get("handicap"), s.get("name", ""), s.get("price")
            if L is None or not price:
                continue
            k = "over" if name.startswith("Více") else "under" if name.startswith("Méně") else None
            if k:
                by_line.setdefault(float(L), {})[k] = float(price)
        lines = [(L, (1 / d["over"]) / (1 / d["over"] + 1 / d["under"]))
                 for L, d in sorted(by_line.items()) if "over" in d and "under" in d]
        mu = fit_mu(lines)
        if mu:
            out[side] = mu
    return out if len(out) == 2 else None


# ---------------- Betano reader ----------------
class Blocked(RuntimeError):
    """Betano answered with something other than its JSON (block or challenge page)."""


def parse_betano_json(data):
    """'Body více než/méně než' (market type 5708) from a /api/zapas-sance/... response."""
    m = {}
    markets = (data.get("event") or {}).get("markets") or data.get("markets") or []
    for mk in markets:
        t = mk.get("tableLayout") or {}
        if str(mk.get("type")) != "5708" or not t.get("rows"):
            continue
        for row in t["rows"]:
            for gs in row.get("groupSelections", []):
                point = float(gs["line"])
                for s in gs.get("selections", []):
                    side = "over" if s.get("name", "").startswith("Více") else "under" if s.get("name", "").startswith("Méně") else None
                    if side and s.get("price"):
                        _add(m, "betano", row["title"], point, side, float(s["price"]))
    return m


class Betano:
    """Betano's own JSON feed (the one behind its pages), read the way the aces project reads it:
    plain requests from this PC, one per game, a few seconds apart. If Betano ever answers with
    anything but JSON (a block or a challenge), the reader switches itself off for the rest of the
    day and says so - it never tries to get past it."""
    BASE = "https://www.betano.cz"
    LEAGUE = "/api/sport/ledni-hokej/usa/nhl/10118/"
    UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128 Safari/537.36"
    GAP = 3.0

    def __init__(self, log=print):
        self.log, self._last, self._events, self.blocked = log, 0.0, None, None

    def _get(self, path):
        import urllib.error
        import urllib.request
        if self.blocked:
            raise Blocked(self.blocked)
        wait = self.GAP - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        req = urllib.request.Request(self.BASE + path, headers={"User-Agent": self.UA, "Accept": "application/json"})
        try:
            r = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                self.blocked = f"Betano answered HTTP {e.code} - reader off for today"
                self.log(self.blocked)
                raise Blocked(self.blocked)
            raise
        ct = r.headers.get("content-type", "")
        body = r.read()
        if "json" not in ct:
            self.blocked = f"Betano answered {ct or 'no content type'} instead of JSON - reader off for today"
            self.log(self.blocked)
            raise Blocked(self.blocked)
        return json.loads(body)["data"]

    def match_path(self, home, away):
        if self._events is None:
            lg = self._get(self.LEAGUE)
            self._events = [e for b in lg.get("blocks", []) for e in b.get("events", [])]
        for e in self._events:
            slug = e.get("url", "")
            if NICK[home] in slug and NICK[away] in slug:
                remember_link("betano", home, away, self.BASE + slug)
                return "/api" + slug
        return None

    def prices(self, home, away, tag="scan"):
        path = self.match_path(home, away)
        if not path:
            return {}
        data = self._get(path)
        offers = parse_betano_json(data)
        tg = parse_betano_team_goals(data)
        if tg:
            tg = {home: tg["home"], away: tg["away"]}
        if offers or tg:
            save_snapshot("betano", home, away, offers, tag, team_goals=tg)
        return offers

    def close(self):
        pass


def _kill_playwright_driver():
    """Kill this process's Playwright driver (node child) and its browsers."""
    import os
    if os.name != "nt":
        import signal
        try:
            ps = subprocess.run(["ps", "-eo", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=30).stdout
            procs = [(int(a), int(b), c) for a, b, c in (x.split(None, 2) for x in ps.splitlines())]
            tree = [p for p, pp, c in procs if pp == os.getpid() and "node" in c.lower()]
            for t in tree:  # grows while it is read: children of children too
                tree += [p for p, pp, _ in procs if pp == t]
            for t in reversed(tree):
                try:
                    os.kill(t, signal.SIGKILL)
                except OSError:
                    pass
        except Exception:
            pass
        return
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter \"ParentProcessId={os.getpid()} AND Name='node.exe'\").ProcessId"],
            capture_output=True, text=True, timeout=60, creationflags=flags).stdout
        for pid in out.split():
            subprocess.run(["taskkill", "/F", "/T", "/PID", pid], capture_output=True, timeout=30, creationflags=flags)
    except Exception:
        pass


# ---------------- Fortuna reader ----------------
class Fortuna:
    LIST = "https://www.ifortuna.cz/sazeni/hokej/usa-3/nhl"
    HEADS = ("Hráč získá kanadský bod včetně prodloužení", "Hráč získá 2 a více kanadských bodů včetně prodloužení")
    CRAWL_DELAY = 20.0
    MAX_READ = 300  # seconds for one game (usually about 60); a page stuck longer than that is killed

    def __init__(self, log=print):
        self.blocked = None  # why Fortuna refused this machine; the reader then stays off for the day
        self.dead = False  # the browser was killed: the watcher starts a new one
        from playwright.sync_api import sync_playwright  # imported lazily: optional dependency
        self.log = log
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._ctx = self._browser.new_context(locale="cs-CZ", viewport={"width": 1280, "height": 2200})
        self._last = 0.0
        self._links = {}

    def close(self, timeout=60):
        """Close the browser. If that hangs (it did once after a network drop, and blocked the
        night's settlement), a watchdog kills the Playwright driver so the call returns."""
        import threading
        dog = threading.Timer(timeout, _kill_playwright_driver)
        dog.daemon = True
        dog.start()
        try:
            self._browser.close()
            self._pw.stop()
        except Exception:
            pass
        finally:
            dog.cancel()

    def _goto(self, page, url):
        # the NHL watcher and the World Juniors reader share one crawl delay through this file's time stamp
        stamp = DATA / "fortuna_last_visit"
        while True:
            since = time.time() - stamp.stat().st_mtime if stamp.exists() else 1e9
            wait = self.CRAWL_DELAY - min(time.monotonic() - self._last if self._last else 1e9, max(since, 0))
            if wait <= 0:
                break
            time.sleep(wait)
        stamp.write_text("")
        resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        self._last = time.monotonic()
        if resp is not None and resp.status in (403, 429, 451) or "geoblock" in page.title().lower():
            self.blocked = f"Fortuna refused this machine (HTTP {resp.status if resp else '?'}) - reader off for today"
            self.log(self.blocked)
            raise Blocked(self.blocked)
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
            hrefs = []
            for _ in range(3):  # the list renders late some evenings (19 Dec 2026)
                hrefs = page.evaluate("() => [...document.querySelectorAll('a')].map(a => a.getAttribute('href'))"
                                      ".filter(h => h && h.startsWith('/sazeni/hokej/'))")
                if any(NICK[home] in h and NICK[away] in h for h in hrefs):
                    break
                page.wait_for_timeout(3000)
            for h in hrefs:
                slug = h.rstrip("/").rsplit("/", 1)[-1]
                for (hh, aa) in [(home, away)]:
                    if NICK[hh] in slug and NICK[aa] in slug:
                        self._links[key] = "https://www.ifortuna.cz" + h.split("?")[0]
            if key in self._links:
                remember_link("fortuna", home, away, self._links[key])
        return self._links.get(key)

    def prices(self, home, away, tag="scan"):
        """_prices with a time limit: a page that never answers must not hold up the night."""
        import threading
        if self.blocked:
            raise Blocked(self.blocked)

        def kill():
            self.dead = True
            _kill_playwright_driver()
        dog = threading.Timer(self.MAX_READ, kill)
        dog.daemon = True
        dog.start()
        try:
            return self._prices(home, away, tag)
        except Exception:
            if self.dead:
                raise RuntimeError(f"page stuck for {self.MAX_READ} s - browser restarted") from None
            raise
        finally:
            dog.cancel()

    def _prices(self, home, away, tag):
        """{player: [...]} for one game, or {} if Fortuna has no points market yet."""
        page = self._ctx.new_page()
        try:
            url = self.match_url(page, home, away)
            if not url:
                return {}
            self._goto(page, url)
            self._cookies(page)
            try:  # the markets render after domcontentloaded; late evenings too slowly (19 Dec 2026)
                page.get_by_text(self.HEADS[0], exact=True).first.wait_for(timeout=15000)
            except Exception:
                pass  # no points market (yet)
            for head in self.HEADS:
                loc = page.get_by_text(head, exact=True)
                if loc.count():
                    loc.first.scroll_into_view_if_needed()
                    loc.first.click()
                    page.wait_for_timeout(1200)
            text = page.inner_text("body")
            offers = parse_fortuna(text)
            if offers:
                self._save(home, away, offers, tag)
            return offers
        finally:
            page.close()

    def _save(self, home, away, offers, tag):
        save_snapshot("fortuna", home, away, offers, tag)
