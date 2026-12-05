"""Remembered connection Test results.

Each connection's last Test is kept in settings.json (so it survives a restart
and rides along in backups): pass or fail, a detail line, the time, who ran it
("admin" for a Test the Admin pressed or a save, "daily" for the daily check)
and a fingerprint of the URL and key it tested. A result whose fingerprint no
longer matches the saved URL and key is stale: the panel then reads "Not
tested since the change" instead of vouching for settings it never tested.

The fingerprint is a hash, and the detail line has the key (4 or more
characters) taken out before it is stored, and a failed Test's line also its
addresses (web addresses, host:port strings, IP addresses and dotted host
names).
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, tzinfo
from typing import Optional
from urllib.parse import quote, quote_plus

# In the overview's order. The Telegram bot's URL is Telegram's fixed API
# address and its key is the saved bot token.
CONNECTIONS = ("telegram", "seerr", "plex", "radarr", "sonarr", "bazarr", "tautulli", "sabnzbd")
SOURCES = ("admin", "daily")
DETAIL_MAX = 200

_URL = re.compile(r"https?://\S+")
# A host with a port and no scheme ("radarr.lan:7878/api?k=..."). Only a
# host holding a letter or a dot counts (see _host_port), so a time
# ("08:12:30") is not taken for one. _HOST_PORT, _IPV4, _HOST and the bare
# IPv6 form start only at the start of a token (the look-behinds) and the
# bracketed IPv6 form at a "[", which keeps a long unbroken token from making
# the search slow.
_HOST_PORT = re.compile(r"(?<![\w.-])([\w.-]+):\d{2,5}\S*")
# An IPv6 address in brackets, with or without a port and path
# ("[fd00::1]:8080/api"), or bare with a "::" in it ("fd00::1",
# "::ffff:192.0.2.1"). A bare one with no "::" is left: it cannot be told
# from a time like "08:12:30".
_IPV6 = re.compile(r"\[[0-9A-Fa-f:.%\w]*:[0-9A-Fa-f:.%\w]*\](?::\d{1,5})?\S*"
                   r"|(?<![\w:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4})*::"
                   r"(?:[0-9A-Fa-f:]|\.(?=\d))*(?![\w:])")
# A bare IPv4 address ("192.0.2.10"), also at the end of a sentence.
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\w)")
# A dotted host name whose last part starts with a letter ("radarr.home.lan"),
# so version numbers ("v5.14.0") stay. A one-word host ("radarr") cannot be
# told from a word and is left.
_HOST = re.compile(r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*(?![\w-])")
# A shorter secret would make a replace mangle ordinary words.
_MIN_SECRET = 4


def fingerprint(url: str, secret: str) -> str:
    """A hash of the URL and key a Test used, so a later change to either is
    noticed without storing the key."""
    raw = f"{(url or '').strip()}\n{secret or ''}".encode()
    return hashlib.sha256(raw).hexdigest()


def _host_port(m: re.Match) -> str:
    host = m.group(1)
    if any(c.isalpha() or c == "." for c in host):
        return "[address]"
    return m.group(0)


def redact(detail: str, secret: str = "", *, addresses: bool = True) -> str:
    """The detail line with the key (4 or more characters) taken out, capped.
    With addresses (a failed Test's line, which may quote what it tried to
    reach), web addresses, host:port strings, IPv4 addresses, dotted host
    names and IPv6 addresses (in brackets, or bare with a "::") are taken out
    too. A passed Test's line is Usher's own wording (a version, a server
    name, Library names), so it keeps names like "TV.Shows" whole."""
    text = str(detail or "")
    if len(secret) >= _MIN_SECRET:
        for form in (secret, quote(secret, safe=""), quote_plus(secret)):
            text = text.replace(form, "***")
    if addresses:
        # Order matters: whole URLs first, then IPv6 (its colons would read
        # as host:port), then host:port before the bare IPv4 and host names
        # it would otherwise leave a port behind.
        text = _URL.sub("[address]", text)
        text = _IPV6.sub("[address]", text)
        text = _HOST_PORT.sub(_host_port, text)
        text = _IPV4.sub("[address]", text)
        text = _HOST.sub("[address]", text)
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
        "detail": redact(detail, secret, addresses=not ok),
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
            "detail": redact(item.get("detail") or "",
                             addresses=not item["ok"]),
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


def when_text(item: dict, now: Optional[float] = None,
              zone: Optional[tzinfo] = None) -> str:
    """"tested today 08:12", "tested yesterday" or "tested 3 days ago", worded
    as "tested by Usher ..." when Usher's daily check ran it. Days and clock
    times are in `zone` (the system's own when left out)."""
    now = time.time() if now is None else now
    then = datetime.fromtimestamp(item["at"], zone)
    today = datetime.fromtimestamp(now, zone).date()
    days = (today - then.date()).days
    if days <= 0:
        stamp = f"today {then:%H:%M}"
    elif days == 1:
        stamp = f"yesterday {then:%H:%M}"
    else:
        stamp = f"{days} days ago"
    return f"tested by Usher {stamp}" if item.get("source") == "daily" else f"tested {stamp}"
