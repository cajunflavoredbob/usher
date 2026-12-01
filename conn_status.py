"""Remembered connection Test results.

Each connection's last Test is kept in settings.json (so it survives a restart
and rides along in backups): pass or fail, a detail line, the time, who ran it
("admin" for a Test the Admin pressed or a save, "daily" for the daily check)
and a fingerprint of the URL and key it tested. A result whose fingerprint no
longer matches the saved URL and key is stale: the panel then reads "Not
tested since the change" instead of vouching for settings it never tested.

The fingerprint is a hash, and the detail line has the key (4 or more
characters), web addresses and host:port strings taken out before it is stored.
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from typing import Optional
from urllib.parse import quote, quote_plus

CONNECTIONS = ("seerr", "plex", "radarr", "sonarr", "tautulli", "sabnzbd")
SOURCES = ("admin", "daily")
DETAIL_MAX = 200

_URL = re.compile(r"https?://\S+")
# A host with a port and no scheme ("radarr.lan:7878/api?k=...").
_HOST_PORT = re.compile(r"[\w.-]+:\d{2,5}\S*")
# A shorter secret would make a replace mangle ordinary words.
_MIN_SECRET = 4


def fingerprint(url: str, secret: str) -> str:
    """A hash of the URL and key a Test used, so a later change to either is
    noticed without storing the key."""
    raw = f"{(url or '').strip()}\n{secret or ''}".encode()
    return hashlib.sha256(raw).hexdigest()


def redact(detail: str, secret: str = "") -> str:
    """The detail line with the key (4 or more characters), web addresses and host:port strings taken out, capped."""
    text = str(detail or "")
    if len(secret) >= _MIN_SECRET:
        for form in (secret, quote(secret, safe=""), quote_plus(secret)):
            text = text.replace(form, "***")
    text = _URL.sub("[address]", text)
    text = _HOST_PORT.sub("[address]", text)
    return text[:DETAIL_MAX]


def record(results: dict, key: str, *, url: str, secret: str, ok: bool,
           detail: str, source: str = "admin",
           now: Optional[float] = None) -> bool:
    """Remember a Test. A connection with no URL or no key is not set up, so
    nothing is recorded for it (a failed Test of nothing is not a failure of
    the service). Returns whether it was recorded."""
    if key not in CONNECTIONS or source not in SOURCES:
        return False
    if not (url or "").strip() or not secret:
        return False
    results[key] = {
        "ok": bool(ok),
        "detail": redact(detail, secret),
        "at": int(time.time() if now is None else now),
        "source": source,
        "fingerprint": fingerprint(url, secret),
    }
    return True


def clean(raw) -> dict:
    """Results as loaded from settings.json: unknown services and malformed
    entries are dropped, so an install with none (or a hand-edited file)
    loads cleanly."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for key, item in raw.items():
        if key not in CONNECTIONS or not isinstance(item, dict):
            continue
        at, fp = item.get("at"), item.get("fingerprint")
        if (not isinstance(item.get("ok"), bool) or not isinstance(at, int)
                or isinstance(at, bool) or not isinstance(fp, str)):
            continue
        source = item.get("source")
        out[key] = {
            "ok": item["ok"],
            "detail": redact(item.get("detail") or ""),
            "at": at,
            "source": source if source in SOURCES else "admin",
            "fingerprint": fp,
        }
    return out


def current(results: dict, key: str, url: str, secret: str) -> Optional[dict]:
    """The remembered result for what is saved now, or None when there is
    none or it tested a different URL or key."""
    item = results.get(key)
    if not item or item.get("fingerprint") != fingerprint(url, secret):
        return None
    return item


def when_text(item: dict, now: Optional[float] = None) -> str:
    """"tested today 08:12", "tested yesterday" or "tested 3 days ago", worded
    as "tested by Usher ..." when Usher's daily check ran it."""
    now = time.time() if now is None else now
    then = datetime.fromtimestamp(item["at"])
    today = datetime.fromtimestamp(now).date()
    days = (today - then.date()).days
    if days <= 0:
        stamp = f"today {then:%H:%M}"
    elif days == 1:
        stamp = f"yesterday {then:%H:%M}"
    else:
        stamp = f"{days} days ago"
    return f"tested by Usher {stamp}" if item.get("source") == "daily" else f"tested {stamp}"
