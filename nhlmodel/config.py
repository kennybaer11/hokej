"""Shared credentials: the same database and Telegram bot as the other betken.cz projects.

Values come from environment variables first, else from the posession scraper's .env (as in
aces/betano_local.py and vb/tracker/push_db.py). Nothing here is ever logged or copied.
"""
import os
from pathlib import Path

ENV_FILE = Path(r"C:\Users\kenny\posession\scraper\.env")
_cache = None


def _file_values():
    global _cache
    if _cache is None:
        _cache = {}
        if ENV_FILE.exists():
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    _cache[k.strip()] = v.strip().strip('"').strip("'")
    return _cache


def get(key):
    return os.environ.get(key) or _file_values().get(key) or None
