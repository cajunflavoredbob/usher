"""Slim aiohttp admin webui.

Routes (auth middleware covers everything except setup/login):
  GET/POST /admin/setup      -- first-run admin account creation
  GET/POST /admin/login      -- session login
  POST     /admin/logout
  GET      /admin            -- Settings overview (old ?tab= links redirect)
  GET      /admin/{seerr|plex|radarr|sonarr|bazarr|tautulli|sabnzbd|telegram|autofix
           |messages|alarms|retries|tickets|password|backup}
                             -- one page per topic
  POST     /admin/telegram | /admin/messages | /admin/alarms
           | /admin/retries | /admin/seerr | /admin/radarr | /admin/sonarr
           | /admin/autofix | /admin/tickets | /admin/sabnzbd
           | /admin/tautulli | /admin/plex | /admin/bazarr
                             -- save one topic page each (the webhook secret
                                saves with Seerr)
  POST     /admin/bazarr/languages
                             -- enable or disable one Bazarr subtitle language
  POST     /admin/bazarr/defaults
                             -- Always get languages and Default for users
  POST     /admin/test/{telegram|seerr|radarr|sonarr|bazarr|sabnzbd|tautulli|plex
           |webhook}
                             -- connection tests (JSON)
  POST     /admin/test/all   -- Test every set-up connection at once (JSON)
  GET      /admin/seerr/newplex-warning          -- banner state (JSON)
  POST     /admin/seerr/newplex-warning/dismiss
  POST     /admin/password   -- change admin password
  POST     /admin/trusted-proxies
                             -- save the Trusted Proxies setting
  POST     /admin/backup     -- download backup ZIP
  POST     /admin/restore    -- upload backup ZIP and exit (container restarts)

Inline HTML, no template engine. Session cookie is signed with HMAC-SHA256
using a per-install secret persisted under /data.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hmac
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Awaitable, Callable, NamedTuple, Optional
from urllib.parse import quote

import httpx
from aiohttp import web

import conn_status
from auth_util import (
    CSRF_FORM_FIELD,
    MAX_USERNAME_CHARS,
    THROTTLE_GLOBAL_MAX_FAILURES,
    THROTTLE_IP_MAX_FAILURES,
    _SETUP_TOKEN_UNREADABLE,
    LoginThrottle,
    attach_csrf_cookie,
    audit,
    client_ip,
    throttle_address,
    safe_compare,
    clear_setup_token,
    csrf_for_request,
    generate_csrf_token,
    is_utf8_encodable,
    load_or_create_setup_token,
    parse_trusted_proxies,
    split_trusted_proxies,
    request_is_secure,
    validate_csrf,
)
from const import (ADMIN_PASSWORD_MIN_CHARS, ADMIN_UPLOAD_MAX_BYTES,
                   MIN_BACKUP_PASSPHRASE_CHARS, RESTORE_MEMBER_MAX_BYTES)
from former_name import LEGACY_BACKUP_EXT
from fsutil import atomic_write_bytes
from procutil import restart_pending, schedule_clean_exit
from backup_crypto import is_wrapped, unwrap, wrap
from local_time import (canonical_zone, container_zone_label, zone_for,
                        zone_names, zone_note)
from settings import (
    DEFAULT_AUTOCLOSE_DAYS,
    DEFAULT_BAZARR_SEARCHES_PER_PASS,
    DEFAULT_DAILY_AUTOFIX_LIMIT,
    DEFAULT_FOLLOWUP_DELAY_DAYS,
    FOLLOWUP_REMINDER_MAX,
    MONTHLY_WHEN,
    PBKDF2_ITERATIONS,
    SABNZBD_BOOST_CHOICES,
    Settings,
    SettingsStore,
    WHOLE_NUMBER_LIMITS,
    hash_password,
    public_base_url,
    reminder_text_or_default,
    iterations_of,
    linked_user_label,
    parse_id_list,
    ticket_ages_error,
    validate_bot_token,
    validate_public_url,
    verify_password,
    whole_number_in_range,
)
from bot.callback_prefixes import SUBTITLE_CODE_PATTERN
from http_util import TransientAPIError, user_friendly_message
from bazarr import (BazarrClient, collect_warnings as bazarr_warnings,
                    failure_text as bazarr_failure, SettingsBusy,
                    settings_write_lock_within)
from radarr import RadarrClient
from seerr import SeerrClient
from sonarr import SonarrClient
from _version import __version__ as USHER_VERSION

logger = logging.getLogger("usher.webui")

SESSION_COOKIE = "usher_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
DEVICE_COOKIE = "usher_device"
DEVICE_TTL_SECONDS = 180 * 24 * 3600

ReloadCallback = Callable[[], Awaitable[None]]

# Single in-memory throttle shared by all login_post invocations in this process.
_throttle = LoginThrottle()
# Coarser per-IP throttle checked before any PBKDF2, so a username-rotating
# flood can't drive unbounded password hashing on the event loop.
_ip_throttle = LoginThrottle(max_failures=THROTTLE_IP_MAX_FAILURES)
# Per-device lockout for logins that carry a valid known-device cookie. Those
# logins skip the two address-keyed throttles above, so strangers sharing the
# peer address cannot lock a browser that has signed in before out.
_device_throttle = LoginThrottle()
# Failed logins from every address together (no known-device cookie only), so
# a client owning many IPv6 /64s cannot guess freely. Under one fixed key.
_GLOBAL_KEY = "all"
_global_throttle = LoginThrottle(max_failures=THROTTLE_GLOBAL_MAX_FAILURES)
# Wrong "current password" answers on the change-password form, per session
# (the cookie's signature), so a stolen session cookie cannot be used to guess
# the password at full speed.
_password_change_throttle = LoginThrottle()

# Verified against instead of the real hash when the username doesn't match,
# so wrong-username and wrong-password attempts cost the same PBKDF2 work
# (no timing oracle on the admin username). Computed once at import.
_TIMING_EQUALIZER_HASH = hash_password("timing-equalizer-not-a-real-password")

# Two app-scoped locks (created in attach_webui, so each belongs to the
# event loop that serves the panel):
# - "login_lock" serializes the lockout check and the password hash across
#   login attempts. Without it a burst of parallel POSTs all pass the lockout
#   check before the first hash finishes, so every guess is evaluated. The
#   body is read before taking it, so a client that stalls its body cannot
#   hold up anyone else's login. A password change takes it too for its
#   write, so the hash a login verified cannot change before its cookie is
#   issued.
# - "restore_lock" allows one restore at a time: a double-submitted Restore
#   would otherwise copy the restored files over the pre-restore snapshot.

# Unauthenticated form posts (login, first-run setup) are tiny. The app's
# client_max_size is raised to 32MB for backup restores, so these routes cap
# the body themselves before aiohttp buffers it.
UNAUTH_FORM_MAX_BYTES = 64 * 1024


def _unauth_form_rejection(request: web.Request) -> Optional[web.Response]:
    """Refuse an unauthenticated form body that is large, has no declared
    length, or declares any Content-Encoding (a small gzip body can expand
    to the full 32MB limit, and aiohttp decodes by the LAST of repeated
    headers). Browsers send none of these for a login form."""
    length = request.content_length
    if length is None or length > UNAUTH_FORM_MAX_BYTES:
        return web.Response(text="Form too large.", status=413)
    if "Content-Encoding" in request.headers:
        return web.Response(text="Compressed form bodies are not accepted.",
                            status=415)
    return None


async def _read_unauth_form(request: web.Request):
    """(form, None) or (None, error response) for an unauthenticated POST."""
    rejection = _unauth_form_rejection(request)
    if rejection is not None:
        return None, rejection
    try:
        return await request.post(), None
    except web.HTTPException:
        raise
    except Exception:
        # Undecodable bytes, an unknown charset, a malformed multipart part:
        # an unauthenticated client's bad body is a 400, never a 500.
        return None, web.Response(text="Form could not be read.", status=400)


def _form_str(form, key: str) -> str:
    """A text form value, or "" when it is absent or not text (a multipart
    file part arrives as a FileField, which has no str methods)."""
    value = form.get(key)
    return value if isinstance(value, str) else ""


def _form_has_non_text(form, *keys: str) -> bool:
    """True when any named field was sent as something other than text."""
    return any(form.get(k) is not None and not isinstance(form.get(k), str)
               for k in keys)


def _set_session_cookie(resp, cookie_value: str, *, secure: bool) -> None:
    resp.set_cookie(
        SESSION_COOKIE, cookie_value,
        max_age=SESSION_TTL_SECONDS,
        httponly=True, samesite="Lax", secure=secure,
    )


def _set_device_cookie(resp, cookie_value: str, *, secure: bool) -> None:
    resp.set_cookie(
        DEVICE_COOKIE, cookie_value,
        max_age=DEVICE_TTL_SECONDS,
        httponly=True, samesite="Strict", secure=secure,
    )


# _schedule_clean_exit moved to procutil.schedule_clean_exit (it was a
# verbatim copy between here and bot/shared.py).


def _csrf_input(token: str) -> str:
    """HTML hidden field for double-submit CSRF validation."""
    return f'<input type="hidden" name="{CSRF_FORM_FIELD}" value="{_esc(token)}">'


# Session helpers

def _sign(secret: bytes, data: bytes) -> bytes:
    return hmac.new(secret, data, sha256).digest()


# The device cookie's MAC covers this label plus the body, so it can never
# verify as a session cookie (same key, same body.sig shape) and vice versa.
_DEVICE_SIGN_LABEL = b"usher-device-v1|"


def _sign_device(secret: bytes, body: bytes) -> bytes:
    return _sign(secret, _DEVICE_SIGN_LABEL + body)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _make_session_cookie(secret: bytes, username: str, pwd_ver: int = 0) -> str:
    payload = json.dumps({"u": username, "v": pwd_ver,
                          "exp": int(time.time()) + SESSION_TTL_SECONDS}).encode()
    body = _b64(payload)
    sig = _b64(_sign(secret, body.encode()))
    return f"{body}.{sig}"


def _make_device_cookie(secret: bytes, username: str, pwd_ver: int,
                        device_id: Optional[str] = None) -> str:
    """Signed known-device marker: random device id, admin username and
    password_version. Marks the browser, not the session. It carries no
    login: signed over its own label, so it never verifies as a session."""
    payload = json.dumps({
        "d": device_id or uuid.uuid4().hex, "u": username, "v": pwd_ver,
        "exp": int(time.time()) + DEVICE_TTL_SECONDS}).encode()
    body = _b64(payload)
    return f"{body}.{_b64(_sign_device(secret, body.encode()))}"


def _verify_device_cookie(secret: bytes, cookie: Optional[str],
                          username: str, pwd_ver: int) -> Optional[str]:
    """Return the device id when the cookie is signed, unexpired and bound to
    this admin username and password_version; None counts as absent."""
    if not cookie or not username:
        return None
    try:
        body, sig = cookie.split(".")
    except ValueError:
        return None
    expected = _b64(_sign_device(
        secret, body.encode("utf-8", "surrogateescape")))
    if not safe_compare(sig, expected):
        return None
    try:
        payload = json.loads(_b64d(body))
        device_id = payload.get("d")
        if (not isinstance(device_id, str) or not device_id
                or payload.get("u") != username
                or payload.get("v") != pwd_ver
                or float(payload.get("exp", 0)) < time.time()):
            return None
    except Exception:
        return None
    return device_id


def _verify_session_cookie(secret: bytes, cookie: str,
                           expected_pwd_ver: int = 0) -> Optional[str]:
    try:
        body, sig = cookie.split(".")
    except ValueError:
        return None
    expected_sig = _b64(_sign(secret, body.encode("utf-8", "surrogateescape")))
    if not safe_compare(sig, expected_sig):
        return None
    try:
        payload = json.loads(_b64d(body))
    except Exception:
        return None
    if not isinstance(payload, dict) or "d" in payload:
        return None  # a device-cookie payload is never a session
    if payload.get("exp", 0) < time.time():
        return None
    # Sessions minted before a password change carry an older version and
    # die here. Cookies from pre-0.12.0 have no "v" and
    # default to 0, matching installs that never changed the password.
    if payload.get("v", 0) != expected_pwd_ver:
        return None
    return payload.get("u")


# Sessions are stateless HMAC cookies, so logout needs a server-side
# denylist or the cookie stays valid for its full TTL after "logging out".
# Keyed by cookie signature -> expiry epoch; entries drop once the cookie
# would have expired anyway. In-memory: a restart forgets revocations, but
# also invalidates nothing else -- acceptable for a single-admin app, and
# strictly better than no revocation at all.
_revoked_sessions: dict[str, float] = {}


def _revoke_session(cookie: str) -> None:
    try:
        body, sig = cookie.split(".")
        exp = json.loads(_b64d(body)).get("exp", 0)
    except Exception:
        return
    now = time.time()
    for k, e in list(_revoked_sessions.items()):
        if e < now:
            _revoked_sessions.pop(k, None)
    _revoked_sessions[sig] = exp


def _session_revoked(cookie: str) -> bool:
    try:
        sig = cookie.split(".")[1]
    except IndexError:
        return False
    exp = _revoked_sessions.get(sig)
    return exp is not None and exp >= time.time()


def _current_user(request: web.Request) -> Optional[str]:
    cookie = request.cookies.get(SESSION_COOKIE)
    if not cookie:
        return None
    if _session_revoked(cookie):
        return None
    store: SettingsStore = request.app["settings_store"]
    return _verify_session_cookie(request.app["session_secret"], cookie,
                                  store.settings.admin.password_version)


# HTML rendering

SECRET_KEEP_NOTE = '<div class="note">Already set. Leave blank to keep it.</div>'


def _form_secret(form, name: str, stored: str, *,
                 clearable: bool = False) -> str:
    """A secret posted from the Settings page: the typed value; else, on a
    clearable (optional) key with "Remove the saved key" ticked, empty; else
    the stored one."""
    typed = _typed_secret(form, name)
    if typed:
        return typed
    if _removes_secret(form, name, clearable=clearable):
        return ""
    return stored


def _typed_secret(form, name: str) -> str:
    return (form.get(name) or "").strip()


def _removes_secret(form, name: str, *, clearable: bool) -> bool:
    """Whether the Save removes this key: a clearable key, its "Remove the
    saved key" box ticked and nothing typed (a typed key wins)."""
    return (clearable and form.get(f"clear_{name}") is not None
            and not _typed_secret(form, name))


# Secret fields whose page calls _secret_field with clearable=True (a "Remove
# the saved key" box shows when a key is stored).
_CLEARABLE_SECRETS = frozenset({
    "plex_server_token", "tautulli_api_key", "sabnzbd_api_key",
    "radarr_api_key", "sonarr_api_key", "bazarr_api_key",
})


# Secret fields of the settings pages, with their labels.
_SECRET_LABELS = {
    "telegram_bot_token": "Bot Token",
    "seerr_api_key": "Seerr API Key",
    "webhook_secret": "Webhook Secret",
    "plex_server_token": "Plex token",
    "tautulli_api_key": "Tautulli API Key",
    "sabnzbd_api_key": "SABnzbd API Key",
    "radarr_api_key": "Radarr API Key",
    "sonarr_api_key": "Sonarr API Key",
    "bazarr_api_key": "Bazarr API Key",
}


def _and_list(items: list[str]) -> str:
    return items[0] if len(items) == 1 else (
        f"{', '.join(items[:-1])} and {items[-1]}")


def _unsaved_secrets_note(form, refused: tuple[str, ...] = ()) -> str:
    """The text a refused Save adds: the labels of the secret fields in
    refused that hold typed text, then of the others that do, then of the
    other fields in _CLEARABLE_SECRETS whose clear_ box was posted with
    nothing typed. Empty when there are none."""
    named = [(name, label) for name, label in _SECRET_LABELS.items()
             if name not in refused]
    rejected = [label for name, label in _SECRET_LABELS.items()
                if name in refused and _typed_secret(form, name)]
    typed = [label for name, label in named if _typed_secret(form, name)]
    ticked = [label for name, label in named if _removes_secret(
        form, name, clearable=name in _CLEARABLE_SECRETS)]
    parts = []
    if rejected:
        parts.append(f"Refused, not saved: {_and_list(rejected)}.")
    if typed:
        parts.append(f"Not saved, type again: {_and_list(typed)}.")
    if ticked:
        parts.append("Not saved, tick again: Remove the saved key for "
                     f"{_and_list(ticked)}.")
    return " ".join(parts)


def _same_url(a: str, b: str) -> bool:
    """Whether two service URLs match after the Save path's strip, ignoring a
    trailing slash."""
    return (a or "").strip().rstrip("/") == (b or "").strip().rstrip("/")


def _reuses_stored_key_for_new_url(form, key_name: str, stored_key: str,
                                   typed_url: str, stored_url: str) -> bool:
    """True when a Test would send the stored key to a URL other than the
    stored one: the key field is blank, a key is stored, the URL differs."""
    typed = (form.get(key_name) or "").strip()
    return bool(not typed and stored_key
                and not _same_url(typed_url, stored_url))


def _key_retype_message(label: str) -> str:
    return (f"{label} URL changed. Type the key again to test the new URL; "
            f"the saved key is only sent to the saved URL.")


def _secret_field(name: str, stored: str, *, required: bool = False,
                  field_id: str = "", clearable: bool = False,
                  attrs: str = "") -> str:
    """Password input plus the keep-note. The stored value is never rendered:
    a blank POST (or blank Test) falls back to it server-side."""
    id_attr = f' id="{field_id}"' if field_id else ""
    req = " required" if required and not stored else ""
    note = SECRET_KEEP_NOTE if stored else ""
    clear = ""
    if clearable and stored:
        clear = (f'\n  <label class="inline-check">'
                 f'<input type="checkbox" name="clear_{name}"> '
                 f'Remove the saved key</label>')
    return (f'<input type="password"{id_attr} name="{name}" '
            f'autocomplete="off"{req}{attrs}>\n  {note}{clear}')


# Panel URLs are relative to the page the browser is on, so the panel works
# behind a reverse proxy that serves it under a path prefix (and strips it)
# as well as on its own host. The root is the way back from the request path
# Usher sees to the server root: "./" for /admin, "../" for /admin/seerr. The
# middleware sets it per request; outside a request it is "/" (absolute).
_panel_root: contextvars.ContextVar[str] = contextvars.ContextVar(
    "panel_root", default="/")


def _root_for(path: str) -> str:
    """The relative root of a page at this request path."""
    depth = path.count("/") - 1
    return "../" * depth if depth > 0 else "./"


def _u(path: str) -> str:
    """A panel path ("/admin/seerr") as a URL relative to the current page."""
    return _panel_root.get() + path.lstrip("/")


@contextlib.contextmanager
def _page_root(path: str):
    """Build HTML for the page at path, not the one being answered (Test all
    sends the overview its banners)."""
    token = _panel_root.set(_root_for(path))
    try:
        yield
    finally:
        _panel_root.reset(token)


def _esc(s) -> str:
    if not s:
        return ""
    return (str(s).replace("&", "&amp;")
                  .replace("<", "&lt;")
                  .replace(">", "&gt;")
                  .replace('"', "&quot;"))


CSS = """
/* Two palettes taken from the Usher logo, all behind tokens: dark (navy,
   the default) on :root and light (pale lavender) via data-theme="light" on
   <html>, persisted by JS. Gold (--accent) marks only the main action; links
   use --link. --green, --red and --warning are the status colours. */
:root {
  color-scheme: dark;
  --bg: #0d1424;
  --fg: #f4f2fb;
  --surface: #16213e;
  --surface-2: #1c2a4e;
  --border: #2d3c66;
  --muted: #a7b0cc;
  --label: #c9c2ec;
  --accent: #f5b83d;
  --accent-hover: #ffe08a;
  --on-accent: #16213e;
  --btn-2: #24325a;
  --btn-2-hover: #2f3f6d;
  --btn-2-fg: #f4f2fb;
  --input-bg: #0d1424;
  --input-locked-bg: var(--surface-2);
  --code-bg: var(--surface-2);
  --green: #7fe3a4;
  --red: #ff8a80;
  --warning: #ffb36b;
  --on-status: #0d1424;
  --warn-bg: #2b2420;
  --bad-bg: #2c1c26;
  --link: #ffd27a;
  --glow: rgba(255, 224, 138, 0.10);
}
:root[data-theme="light"] {
  color-scheme: light;
  --bg: #f3f2f9;
  --fg: #16213e;
  --surface: #ffffff;
  --surface-2: #ecebf6;
  --border: #d8d5ea;
  --muted: #566079;
  --label: #5446a6;
  --accent: #f5b83d;
  --accent-hover: #ffcd63;
  --on-accent: #16213e;
  --btn-2: #e9e4f7;
  --btn-2-hover: #ddd6f2;
  --btn-2-fg: #16213e;
  --input-bg: #ffffff;
  --input-locked-bg: var(--surface-2);
  --code-bg: var(--surface-2);
  --green: #1d7445;
  --red: #b3261e;
  --warning: #8f4f00;
  --on-status: #ffffff;
  --warn-bg: #fdf1dc;
  --bad-bg: #fbe9e7;
  --link: #5446a6;
  --glow: rgba(201, 194, 236, 0.45);
}
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
       background: radial-gradient(circle at 0 0, var(--glow), transparent 55%) var(--bg);
       background-repeat: no-repeat; min-height: 100vh; box-sizing: border-box;
       color: var(--fg); margin: 0; padding: 20px; line-height: 1.5; }
.container { max-width: 760px; margin: 0 auto; }
h1, h2 { color: var(--fg); }
h2 { margin-top: 0; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
form h2 { margin-top: 26px; }
form input[type="hidden"] + h2 { margin-top: 0; }
form { background: var(--surface); padding: 20px; border-radius: 8px; margin-bottom: 20px; }
label { display: block; margin: 12px 0 4px; font-weight: 600; color: var(--label); }
label[hidden] { display: none; }
input[type="text"], input[type="password"], input[type="file"], textarea, select {
  width: 100%; box-sizing: border-box; padding: 8px;
  border: 1px solid var(--border); border-radius: 4px;
  background: var(--input-bg); color: var(--fg); font-size: 14px; }
button {
  background: var(--accent); color: var(--on-accent); border: none;
  padding: 10px 20px; border-radius: 4px; cursor: pointer;
  font-weight: 600; margin-top: 16px; font-size: 14px; }
button:hover { background: var(--accent-hover); }
button.danger { background: var(--red); color: var(--on-status); }
button.danger:hover { background: var(--red); opacity: 0.85; }
.error { background: var(--red); color: var(--on-status); padding: 10px 14px; border-radius: 4px; margin-bottom: 14px; }
.success { background: var(--green); color: var(--on-status); padding: 10px 14px; border-radius: 4px; margin-bottom: 14px; }
.note { color: var(--muted); font-size: 13px; margin-top: 4px; }
.banner-warn { background: var(--warn-bg); border: 1px solid var(--warning); color: var(--warning);
               padding: 12px 14px; border-radius: 6px; margin-bottom: 14px;
               font-size: 14px; line-height: 1.5; }
.banner-warn button { background: var(--warning); color: var(--on-status); border: none;
                      padding: 4px 12px; border-radius: 4px; font-weight: 600;
                      cursor: pointer; margin-left: 8px; }
a { color: var(--link); }
code { background: var(--code-bg); padding: 2px 6px; border-radius: 3px; font-size: 13px; }

.page-head { display: flex; justify-content: space-between; align-items: center;
             gap: 14px; margin-bottom: 14px; flex-wrap: wrap; }
.brand { display: flex; align-items: center; gap: 10px; font-size: 22px;
         font-weight: 700; color: var(--fg); }
.brand-logo { width: 34px; height: 34px; flex: none; }
.topbar { display: flex; justify-content: flex-end; align-items: center;
          gap: 14px; }
.topbar .version { color: var(--muted); font-size: 13px;
                   font-family: ui-monospace, Menlo, monospace; }
.topbar .logout-form { background: none; padding: 0; margin: 0; display: inline; }
.topbar .logout {
  background: var(--btn-2); color: var(--btn-2-fg); text-decoration: none; border: none;
  cursor: pointer; font-family: inherit; width: auto; margin-top: 0;
  padding: 6px 14px; border-radius: 4px; font-size: 13px; font-weight: 600;
}
.topbar .logout:hover { background: var(--btn-2-hover); }
.topbar .theme-toggle {
  background: var(--btn-2); color: var(--btn-2-fg); border: none; cursor: pointer;
  width: auto; min-width: 34px; padding: 6px 10px; border-radius: 4px;
  font-size: 13px; margin-top: 0; line-height: 1.5;
}
.topbar .theme-toggle:hover { background: var(--btn-2-hover); }
.saved-marker {
  display: inline-block; margin-left: 12px; font-weight: 600; font-size: 13px;
  vertical-align: middle;
}
.saved-marker.ok {
  color: var(--green);
  animation: fade-out 1s ease-in-out 3s forwards;
}
.saved-marker.err { color: var(--red); }
@keyframes fade-out {
  to { opacity: 0; visibility: hidden; }
}

/* Settings overview: three lists, one full-width link per topic. */
.lede { color: var(--muted); margin: 0 0 18px 0; font-size: 14px; }
.group-label { color: var(--label); font-size: 13px; font-weight: 700;
               text-transform: uppercase; letter-spacing: .06em;
               border: 0; margin: 22px 0 8px 2px; padding: 0; }
.list { background: var(--surface); border: 1px solid var(--border);
        border-radius: 8px; overflow: hidden; }
.row { display: flex; align-items: center; gap: 14px; min-height: 60px;
       box-sizing: border-box; padding: 10px 16px; color: var(--fg);
       text-decoration: none; }
.row + .row { border-top: 1px solid var(--border); }
.row:hover { background: var(--surface-2); }
.row:focus-visible, .back:focus-visible {
  outline: 3px solid var(--link); outline-offset: -3px; }
.row-main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.row-name { font-size: 17px; font-weight: 600; }
.row-desc { color: var(--muted); font-size: 13px; }
.req { margin-left: 8px; padding: 1px 7px; border: 1px solid var(--warning);
       border-radius: 10px; color: var(--warning); font-size: 11px;
       font-weight: 600; vertical-align: middle; }
/* Row status: a column just before the chevron. Each line is right-aligned
   in it, so every row's status ends at the same x by the chevron. Line 1 is
   the dot then the word, the dot right beside the word; the when line sits
   under them. Where subgrid works, each list's rows share one grid and the
   column is as wide as that list's widest status, so it hugs the chevron;
   elsewhere it is a fixed width. */
.row-status { flex: none; width: 216px; display: flex; flex-direction: column;
              align-items: flex-end;
              font-size: 14px; line-height: var(--st-line); text-align: right;
              color: var(--muted); overflow-wrap: anywhere;
              --st-line: 20px; --dot: 9px; --dot-gap: 7px; }
@supports (grid-template-columns: subgrid) {
  .list { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; }
  .row { grid-column: 1 / -1; display: grid; grid-template-columns: subgrid;
         column-gap: 14px; }
  .row-status { width: auto; max-width: 216px; }
}
.row-st-line { display: flex; align-items: flex-start; gap: var(--dot-gap); }
.row-st-word { min-width: 0; }
.row-when { color: var(--muted); font-size: 12px; line-height: 17px; }
/* The dot is centred on the word's first line, so a word that wraps keeps
   its dot beside the first line. */
.row-status .dot { width: var(--dot); height: var(--dot); border-radius: 50%;
                   flex: none; box-sizing: border-box; background: currentColor;
                   margin-top: calc((var(--st-line) - var(--dot)) / 2); }
.st-plain .dot { visibility: hidden; }
.st-set { color: var(--fg); }
.st-notset .dot { background: none; border: 2px solid currentColor; }
.st-warning { color: var(--warning); }
.st-ok { color: var(--green); }
.st-failed { color: var(--red); }
/* Failure banner (under the lede) and the Relies on labels. */
.banner-bad { display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
              background: var(--bad-bg); border: 1px solid var(--red);
              color: var(--fg); padding: 12px 14px; border-radius: 6px;
              margin-bottom: 12px; font-size: 14px; line-height: 1.5; }
.banner-text { flex: 1; min-width: 220px; }
.banner-lead { color: var(--red); }
.btn-bad { background: var(--red); color: var(--on-status); font-weight: 600;
           text-decoration: none; padding: 8px 16px; border-radius: 4px;
           text-align: center; }
.btn-bad:hover { opacity: 0.85; }
.btn-bad:focus-visible { outline: 3px solid var(--link); outline-offset: 2px; }
.relies { display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
          margin: 0 0 12px 0; }
.relies-label { color: var(--label); font-size: 13px; font-weight: 700; }
.pill { display: inline-flex; align-items: center; gap: 6px; color: var(--fg);
        border: 1px solid var(--border); background: var(--surface);
        border-radius: 999px; padding: 3px 12px; font-size: 13px;
        text-decoration: none; }
.pill:hover { background: var(--surface-2); }
.pill:focus-visible { outline: 3px solid var(--link); outline-offset: 2px; }
.pill-dot { width: 9px; height: 9px; border-radius: 50%; flex: none;
            box-sizing: border-box; background: currentColor; }
.pill-dot.st-notset { background: none; border: 2px solid currentColor; }
.relies-note { border-left: 3px solid var(--red); background: var(--bad-bg);
               padding: 8px 12px; margin: 0 0 12px 0; border-radius: 0 4px 4px 0;
               font-size: 14px; }
.chev { width: 8px; height: 8px; flex: none; box-sizing: border-box;
        border-top: 2px solid var(--muted); border-right: 2px solid var(--muted);
        transform: rotate(45deg); margin-left: 2px; }
.back { display: inline-block; padding: 8px 0; margin-bottom: 4px; }
.url-box {
  background: var(--input-bg); border: 1px solid var(--border); border-radius: 4px;
  padding: 10px 12px; font-family: ui-monospace, Menlo, monospace; font-size: 13px;
  color: var(--green); word-break: break-all;
}

/* Test buttons + generate/copy row */
.btn-row { display: flex; align-items: center; gap: 10px;
           margin-top: 16px; flex-wrap: wrap; }
.btn-row button { margin-top: 0; }
.btn-row.divided { border-top: 1px solid var(--border);
                   margin-top: 20px; padding-top: 20px; }
.lang-list { list-style: none; margin: 8px 0 0 0; padding: 0;
             border: 1px solid var(--border); border-radius: 4px; }
.lang-list li { display: flex; align-items: center; gap: 10px;
                padding: 6px 12px; border-top: 1px solid var(--border); }
.lang-list li:first-child { border-top: 0; }
.lang-list .lang-name { flex: 1; min-width: 0; }
.lang-list form { background: none; padding: 0; margin: 0; }
.lang-list button { margin-top: 0; padding: 4px 12px; }
.lang-add { display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
            background: none; padding: 0; margin: 12px 0 0 0; }
.lang-add select { flex: 1; min-width: 12em; width: auto; }
.lang-add button { margin-top: 0; }
button.secondary { background: var(--btn-2); color: var(--btn-2-fg); }
button.secondary:hover { background: var(--btn-2-hover); }
.test-btn { position: relative; overflow: hidden;
            background: var(--btn-2); color: var(--btn-2-fg); }
.test-btn:hover { background: var(--btn-2-hover); }
.test-btn:disabled { cursor: default; opacity: 0.9; }
.test-overlay {
  position: absolute; inset: 0; display: flex; align-items: center;
  justify-content: center; gap: 6px; font-weight: 700; pointer-events: none;
  background: var(--btn-2); color: var(--btn-2-fg); border-radius: 4px;
}
.test-overlay.pass { background: var(--green); color: var(--on-status); }
.test-overlay.fail { background: var(--red); color: var(--on-status); }
.test-overlay.show { animation: test-fade 5s ease-out forwards; }
@keyframes test-fade { 0%, 80% { opacity: 1; } 100% { opacity: 0; visibility: hidden; } }
.test-detail { font-size: 13px; color: var(--muted); }
.test-all { display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
            margin: 8px 0 16px; }
.test-all button { margin-top: 0; }
.test-all-results { list-style: none; padding: 0; margin: 0 0 20px;
                    font-size: 14px; }
.test-all-results li { padding: 4px 0; overflow-wrap: anywhere; }
.test-all-results b::before { content: ""; display: inline-block; width: 9px;
  height: 9px; border-radius: 50%; background: currentColor;
  margin-right: 7px; vertical-align: 1px; }
.test-all-pass { color: var(--green); }
.test-all-fail { color: var(--red); }
.test-all-skip { color: var(--muted); }
.copied-note { font-size: 13px; color: var(--green); opacity: 0; transition: opacity .2s; }
.copied-note.show { opacity: 1; }

/* Setup wizard: without script every step shows; the script adds wiz-on. */
.wizard .wiz-ui { display: none; }
.wizard.wiz-on .wiz-ui { display: block; }
.wizard.wiz-on .wiz-progress { display: flex; gap: 6px; }
.wizard.wiz-on button.wiz-ui { display: inline-block; }
.wizard.wiz-on .wiz-ui[hidden] { display: none; }
.wiz-seg { flex: 1; height: 8px; border-radius: 4px; background: var(--btn-2); }
.wiz-seg.on { background: var(--accent); }
.wiz-label { color: var(--muted); font-size: 14px; margin: 8px 0 0 0; }
.wizard.wiz-on .wiz-intro { display: none; }
.wizard.wiz-on .wiz-step { display: none; }
.wizard.wiz-on .wiz-step.active { display: block; }
.wizard.wiz-on .wiz-step h2 { margin-top: 18px; }
.wiz-result { align-items: center; gap: 8px; margin-top: 16px; font-size: 14px;
              color: var(--fg); }
.wizard.wiz-on .wiz-result:not([hidden]) { display: flex; }
.wiz-result .dot { width: 10px; height: 10px; border-radius: 50%; flex: none;
                   background: var(--muted); }
.wiz-result.pass .dot { background: var(--green); }
.wiz-result.fail .dot { background: var(--red); }
.wiz-actions { display: flex; align-items: center; gap: 10px; margin-top: 16px;
               flex-wrap: wrap; }
.wiz-actions button { margin-top: 0; }
.wiz-actions .wiz-primary { margin-left: auto; }

/* Inline checkbox toggles (allow-all / unlimited) */
.inline-check { display: flex; align-items: center; gap: 8px;
                margin: 12px 0 4px; font-weight: 400; color: var(--fg);
                cursor: pointer; }
.inline-check input[type="checkbox"] { width: auto; margin: 0; cursor: pointer; }
input.locked { opacity: 0.5; background: var(--input-locked-bg); cursor: not-allowed; }

/* Narrow screens: tighten chrome, hide the row descriptions, and bump inputs to 16px (below that iOS Safari zooms the page on focus). */
@media (max-width: 640px) {
  body { padding: 10px; }
  form { padding: 16px; }
  .page-head { margin-bottom: 10px; }
  .topbar { gap: 10px; }
  /* No shared column: each status ends at its chevron and leaves the name
     the most room, as the when line it would align is hidden anyway. */
  .list { display: block; }
  .row { display: flex; gap: 10px; padding: 10px 12px; }
  .row-desc { display: none; }
  .row-status { flex: 0 1 auto; width: auto; max-width: 60%; min-width: 0;
                font-size: 13px; }
  .row-when { display: none; }
  .st-plain .dot { display: none; }
  .btn-bad { width: 100%; box-sizing: border-box; }
  input[type="text"], input[type="password"], input[type="file"], textarea {
    font-size: 16px; }
  .btn-row { gap: 8px; }
  .wiz-actions .wiz-primary { order: 3; width: 100%; margin-left: 0; }
}
"""


# Vanilla JS for the settings page: connection-test buttons (POST each form's
# values to /admin/test/<which>, render a PASS/FAIL overlay that fades after
# 5s) and the webhook Generate/Copy helpers. Guards on element existence so it
# is harmless on the login/setup/restore pages that reuse _page().
SCRIPT = """
<script>
(function () {
  // Every request is relative to this page (data-root on the body), so the
  // panel works under a reverse proxy's path prefix.
  var ROOT = (document.body && document.body.dataset.root) || '';
  function showResult(btn, ok, fade) {
    var old = btn.querySelector('.test-overlay');
    if (old) old.remove();
    var ov = document.createElement('span');
    var neutral = ok === null || ok === 'none';
    ov.className = 'test-overlay' + (neutral ? '' : (ok ? ' pass' : ' fail'))
                 + (fade ? ' show' : '');
    ov.textContent = ok === null ? 'Testing\\u2026' : ok === 'none'
      ? 'Nothing tested' : (ok ? 'PASS \\u2713' : 'FAIL \\u2717');
    btn.appendChild(ov);
    if (fade) setTimeout(function () { if (ov.parentNode) ov.remove(); }, 5000);
  }
  document.querySelectorAll('.test-btn[data-test]').forEach(function (btn) {
    btn.addEventListener('click', async function () {
      var which = btn.dataset.test;
      var form = document.getElementById(btn.dataset.form);
      var detail = document.querySelector('[data-detail="' + which + '"]');
      if (detail) detail.textContent = '';
      btn.disabled = true;
      showResult(btn, null, false);
      try {
        var resp = await fetch(ROOT + 'admin/test/' + which,
                               { method: 'POST', body: new FormData(form) });
        var data = await resp.json();
        showResult(btn, !!data.ok, true);
        if (detail) detail.textContent = data.detail || '';
      } catch (e) {
        showResult(btn, false, true);
        if (detail) detail.textContent = 'Request failed.';
      } finally {
        btn.disabled = false;
      }
    });
  });
  // Test all (overview): one POST runs every set-up connection's Test at
  // once; list each result and refresh each Connections row's status.
  var testAll = document.getElementById('test-all');
  if (testAll) testAll.addEventListener('click', async function () {
    var list = document.getElementById('test-all-results');
    testAll.disabled = true;
    showResult(testAll, null, false);
    list.hidden = true;
    list.textContent = '';
    try {
      var resp = await fetch(ROOT + 'admin/test/all', { method: 'POST',
        body: new FormData(document.getElementById('test-all-form')) });
      var data = await resp.json();
      if (!data.results) {
        var err = new Error('no results');
        err.reason = data.detail;
        throw err;
      }
      var allOk = true, tested = 0;
      data.results.forEach(function (r) {
        var li = document.createElement('li');
        var word = document.createElement('b');
        word.className = r.ok === null ? 'test-all-skip' : (r.ok ? 'test-all-pass' : 'test-all-fail');
        word.textContent = r.ok === null ? 'Skipped' : (r.ok ? 'PASS' : 'FAIL');
        li.appendChild(word);
        li.appendChild(document.createTextNode(' ' + r.title + ': ' + r.detail));
        list.appendChild(li);
        if (r.ok === false) allOk = false;
        if (r.ok !== null) tested++;
        var row = document.querySelector('a.row[data-key="' + r.key + '"] .row-status');
        if (row && r.status_html) row.outerHTML = r.status_html;
      });
      var banners = document.getElementById('failure-banners');
      if (banners && typeof data.banners_html === 'string')
        banners.innerHTML = data.banners_html;
      list.hidden = false;
      showResult(testAll, tested ? allOk : 'none', true);
    } catch (e) {
      showResult(testAll, false, true);
      var li = document.createElement('li');
      li.textContent = (e && e.reason) || 'Request failed.';
      list.appendChild(li);
      list.hidden = false;
    } finally {
      testAll.disabled = false;
    }
  });
  var show = document.getElementById('wh-show');
  if (show) show.addEventListener('click', function () {
    var inp = document.getElementById('webhook_secret');
    var hidden = inp.type === 'password';
    inp.type = hidden ? 'text' : 'password';
    show.textContent = hidden ? 'Hide' : 'Show';
  });
  var gen = document.getElementById('wh-generate');
  if (gen) gen.addEventListener('click', function () {
    var inp = document.getElementById('webhook_secret');
    var bytes = new Uint8Array(32);
    crypto.getRandomValues(bytes);
    var b64 = btoa(String.fromCharCode.apply(null, bytes))
                .replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
    inp.value = b64;
    inp.type = 'text';
    if (show) show.textContent = 'Hide';
  });
  // Unlimited toggle: a checked box makes its paired input
  // readonly + dimmed (value retained, still submitted) and back on un-check.
  function bindLock(cbId, inputId) {
    var cb = document.getElementById(cbId);
    var inp = document.getElementById(inputId);
    if (!cb || !inp) return;
    function sync() {
      inp.readOnly = cb.checked;
      inp.classList.toggle('locked', cb.checked);
    }
    cb.addEventListener('change', sync);
    sync();
  }
  bindLock('daily-unlimited', 'daily-limit');
  // Theme toggle: swaps dark <-> light on <html> and persists the choice;
  // THEME_BOOT reads it back before paint on every page.
  var themeBtn = document.getElementById('theme-toggle');
  function themeSync() {
    var dark = document.documentElement.getAttribute('data-theme') !== 'light';
    themeBtn.textContent = dark ? '\\u2600' : '\\u263D';
    themeBtn.title = dark ? 'Switch to the light theme' : 'Switch to the dark theme';
  }
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      var next = document.documentElement.getAttribute('data-theme') === 'light'
        ? 'dark' : 'light';
      document.documentElement.setAttribute('data-theme', next);
      try { localStorage.setItem('usher-theme', next); } catch (e) {}
      themeSync();
    });
    themeSync();
  }
  var copy = document.getElementById('wh-copy');
  if (copy) copy.addEventListener('click', async function () {
    var inp = document.getElementById('webhook_secret');
    if (!inp.value) return;
    try {
      await navigator.clipboard.writeText(inp.value);
    } catch (e) {
      inp.type = 'text'; inp.select();
      try { document.execCommand('copy'); } catch (e2) {}
    }
    var note = document.getElementById('wh-copied');
    if (note) {
      note.classList.add('show');
      setTimeout(function () { note.classList.remove('show'); }, 2000);
    }
  });

  // Telegram bot page: while the bot token or Admin Telegram user ID differs
  // from the loaded value, show the restart warning and relabel Save. The
  // token field loads blank (the stored one is never rendered), so a typed
  // token always counts as a change.
  document.querySelectorAll('form[data-restart-form]').forEach(function (form) {
    var fields = form.querySelectorAll('[data-restart-label]');
    var box = form.querySelector('[data-restart-box]');
    var what = form.querySelector('[data-restart-what]');
    var save = form.querySelector('[data-restart-save]');
    if (!box || !what || !save) return;
    var plain = save.textContent;
    function restartSync() {
      var changed = [];
      for (var i = 0; i < fields.length; i++) {
        var f = fields[i];
        if (f.value.trim() !== f.dataset.restartLoaded.trim()) {
          changed.push(f.dataset.restartLabel);
        }
      }
      what.textContent = changed.join(' and ');
      box.hidden = changed.length === 0;
      save.textContent = changed.length ? save.dataset.restartSaveLabel : plain;
    }
    form.addEventListener('input', restartSync);
    window.addEventListener('pageshow', restartSync);
    restartSync();
  });

  // New-Plex-Sign-In warning banner (Seerr page). Fetched async after page
  // load so a slow or down Seerr never delays panel render; errors keep the
  // banner hidden.
  (async function () {
    var banner = document.getElementById('newplex-banner');
    if (!banner) return;
    try {
      var resp = await fetch(ROOT + 'admin/seerr/newplex-warning');
      var data = await resp.json();
      if (data.show) banner.hidden = false;
    } catch (e) {}
    var dismiss = document.getElementById('newplex-dismiss');
    if (dismiss) dismiss.addEventListener('click', async function () {
      banner.hidden = true;
      var fd = new FormData();
      var tok = document.querySelector('#seerr-form input[name="csrf_token"]');
      if (tok) fd.append('csrf_token', tok.value);
      var failed = '';
      try {
        var r = await fetch(ROOT + 'admin/seerr/newplex-warning/dismiss',
                            { method: 'POST', body: fd });
        if (!r.ok) {
          var why = '';
          try {
            var raw = await r.text();
            try { why = JSON.parse(raw).reason || ''; } catch (e) { why = raw.slice(0, 200); }
          } catch (e) {}
          failed = why || 'Could not save the dismissal (' + r.status + ').';
        }
      } catch (e) { failed = 'Could not reach Usher to save the dismissal.'; }
      if (failed) {
        banner.hidden = false;
        var note = document.getElementById('newplex-dismiss-error');
        if (note) note.textContent = failed;
      }
    });
  })();
  // Pop-up warnings (Backup page): a form with data-confirm asks first. With
  // data-confirm-when-empty, only when that field is empty. OK ticks the
  // form's confirm box and submits; Cancel leaves the page as it was. The
  // box is hidden here because the pop-up replaces it; without this script
  // the box stays and the server still requires it.
  document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    var box = form.querySelector('[data-confirm-box] input[type=checkbox]');
    var boxLabel = form.querySelector('[data-confirm-box]');
    var field = form.dataset.confirmWhenEmpty
      ? form.elements[form.dataset.confirmWhenEmpty] : null;
    if (boxLabel) boxLabel.hidden = true;
    if (box) box.required = false;
    form.addEventListener('submit', function (ev) {
      if (field && field.value) return;
      if (!window.confirm(form.dataset.confirm)) { ev.preventDefault(); return; }
      if (box) box.checked = true;
    });
    if (field) {
      var warning = document.getElementById('plain-text-warning');
      var sync = function () { if (warning) warning.hidden = !!field.value; };
      field.addEventListener('input', sync);
      sync();
    }
  });
})();
</script>
"""


# Runs before the stylesheet so the saved theme applies pre-paint (no wrong
# theme flash). "alucard" is the light value saved by earlier versions; any
# other saved value (except "light", which this version saves), or none, is dark.
THEME_BOOT = """
<script>(function () {
  var t; try { t = localStorage.getItem('usher-theme'); } catch (e) {}
  document.documentElement.setAttribute(
    'data-theme', (t === 'alucard' || t === 'light') ? 'light' : 'dark');
})();</script>
"""

# The Usher logo (icon.svg at the repo root), inlined in every page's header
# and used as the favicon. Its brand colours are art, not theme tokens.
LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<defs><linearGradient id="usher-logo-g" x1="190" y1="185" x2="300" y2="372"'
    ' gradientUnits="userSpaceOnUse">'
    '<stop offset="0" stop-color="#FFE08A" stop-opacity="0.9"/>'
    '<stop offset="1" stop-color="#FFE08A" stop-opacity="0.4"/></linearGradient></defs>'
    '<rect width="512" height="512" rx="112" fill="#16213E"/>'
    '<path d="M223 163 L440 372 L160 372 L156 207 Z" fill="url(#usher-logo-g)"/>'
    '<ellipse cx="300" cy="372" rx="140" ry="70" fill="#F5B83D"/>'
    '<g transform="rotate(57 190 185)">'
    '<path d="M154 159 L190 145 L190 225 L154 211 Z" fill="#C9C2EC" stroke="#C9C2EC"'
    ' stroke-width="8" stroke-linejoin="round"/>'
    '<rect x="70" y="161" width="92" height="48" rx="12" fill="#EDE9FF"/>'
    '<rect x="90" y="161" width="8" height="48" fill="#C9C2EC"/>'
    '<rect x="106" y="161" width="8" height="48" fill="#C9C2EC"/></g>'
    '<path d="M262 338 L262 406 L348 372 Z" fill="none" stroke="#16213E"'
    ' stroke-width="11" stroke-linejoin="round"/></svg>'
)
_FAVICON = ('<link rel="icon" type="image/svg+xml" '
            f'href="data:image/svg+xml,{quote(LOGO_SVG)}">')


def _page(title: str, body: str, header_actions: str = "") -> str:
    """Every panel page goes through here, so each gets the logo header.
    header_actions sits at the right of the header (the Settings pages'
    version, theme toggle and log-out)."""
    brand = LOGO_SVG.replace(
        "<svg ", '<svg class="brand-logo" aria-hidden="true" ', 1)
    return (
        "<!doctype html>\n"
        f"<html><head><meta charset=\"utf-8\"><title>{_esc(title)} - Usher</title>"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"{_FAVICON}{THEME_BOOT}<style>{CSS}</style></head>"
        f"<body data-root=\"{_esc(_panel_root.get())}\"><div class=\"container\">"
        f"<header class=\"page-head\"><div class=\"brand\">{brand}"
        f"<span>Usher</span></div>{header_actions}</header>{body}"
        f"</div>{SCRIPT}</body></html>"
    )


def _flash(message: str = "", error: str = "") -> str:
    out = ""
    if message:
        out += f'<div class="success">{_esc(message)}</div>'
    if error:
        out += f'<div class="error">{_esc(error)}</div>'
    return out


# Set by bot/app.py when Telegram rejected the bot token at startup: the
# Telegram bot page then says so, above the form that fixes it.
_token_rejected = False


def set_token_rejected(value: bool) -> None:
    global _token_rejected
    _token_rejected = value


# The Settings overview and its pages. One row per topic on the overview, one
# page per topic at /admin/<key>. blurb is the row's one-line description (it
# hides on phones); lede is the muted line under the page's heading.
@dataclass(frozen=True)
class _Topic:
    key: str
    title: str
    group: str
    blurb: str
    lede: str
    required: bool = False
    # What stops working when this connection fails, for the overview banner.
    affects: str = ""


GROUPS = (
    ("connections", "Connections"),
    ("features", "What Usher does"),
    ("account", "Account"),
)

TOPICS = (
    _Topic("telegram", "Telegram bot", "connections",
           "Bot token, Admin Telegram user ID, admin page address",
           "The bot's identity: who it is and who runs it.", required=True,
           affects="The bot may not answer Users or send you messages."),
    _Topic("seerr", "Seerr", "connections",
           "Takes requests, sends Usher events",
           "Where Usher sends requests, and where Seerr sends events back to "
           "Usher.", required=True,
           affects="Requests, Tickets and Seerr's events to Usher may not "
                   "work."),
    _Topic("plex", "Plex server", "connections",
           "Finds a title's files and asks Plex to scan",
           "Optional. Connects Usher to your Plex server itself, so it can "
           "look up a title's files and ask Plex to scan. Leave both fields "
           "empty and Usher works as before.",
           affects="Usher cannot look up a title's files or ask Plex to "
                   "scan."),
    _Topic("radarr", "Radarr", "connections",
           "Deletes a movie's bad file and searches again",
           "Optional. Lets Auto-fix delete a movie's file and search for a "
           "replacement.",
           affects="Auto-fix cannot fix movies."),
    _Topic("sonarr", "Sonarr", "connections",
           "Deletes an episode's bad file and searches again",
           "Optional. Lets Auto-fix delete an episode's file and search for a "
           "replacement.",
           affects="Auto-fix cannot fix episodes."),
    _Topic("bazarr", "Bazarr", "connections",
           "Fetches and fixes subtitles",
           "Optional. Lets Usher ask Bazarr for subtitles, and turns its "
           "subtitle languages on or off. Press Test to see what Bazarr is "
           "missing.",
           affects="Subtitles will not be fetched or fixed through Bazarr."),
    _Topic("tautulli", "Tautulli", "connections",
           "Watch stats and playback details",
           "Optional. Lets Usher show watch stats and playback details. Every "
           "Tautulli feature stays hidden until it is linked.",
           affects="Watch stats and playback details may be missing."),
    _Topic("sabnzbd", "SABnzbd", "connections",
           "Moves downloads Usher starts up the queue",
           "Optional. Bumps downloads this bot triggers up SABnzbd's queue.",
           affects="Downloads Usher starts will not be moved up the queue."),
    _Topic("messages", "Messages to Users", "features",
           "User notifications and the Daily, Weekly and Monthly Digests",
           "What Usher sends to Users, and the Daily, Weekly and Monthly Digests."),
    _Topic("alarms", "Alarms", "features",
           "What Usher tells you when something needs attention",
           "Every alarm Usher sends you, and the low disk limits."),
    _Topic("retries", "Failed requests", "features",
           "Automatic retry and number of tries",
           "What Usher does when a Request fails to download."),
    _Topic("autofix", "Auto-fix", "features",
           "Who can use it, the daily limit, repeats",
           "On a Video or Audio Ticket, Radarr or Sonarr deletes the file and "
           "searches for a replacement; an Audio Ticket also blocklists the "
           "release it can identify. With Bazarr set up, a Subtitles Ticket "
           "for one episode or a movie gets a subtitle fix that leaves the "
           "video alone. A Subtitles Ticket for one episode or a movie, "
           "without Bazarr, still gets the delete-and-search. The Radarr "
           "and Sonarr connections have their own "
           "pages."),
    _Topic("tickets", "Tickets", "features",
           "Follow-ups and auto-close",
           "What Usher does with Tickets that stay open."),
    _Topic("password", "Password", "account",
           "Change the password you sign in with, and set Trusted Proxies",
           "Change the password you sign in to this panel with, and say which "
           "reverse proxies Usher trusts."),
    _Topic("backup", "Backup and restore", "account",
           "Download a backup, or restore one",
           "Download a backup of Usher's settings and data, or restore one."),
)
TOPIC_BY_KEY = {t.key: t for t in TOPICS}

# Old ?tab= links keep working: each opens the page that now holds its form.
OLD_TAB_PAGES = {
    "telegram": "telegram", "seerr": "seerr", "webhook": "seerr",
    "autofix": "autofix", "sabnzbd": "sabnzbd", "tautulli": "tautulli",
    "plex": "plex", "account": "password",
}

_NOTIFY_FLAGS = (
    "tg_notify_requester", "tg_notify_admin_requests",
    "tg_notify_admin_failed", "tg_notify_issues", "tg_notify_subscriptions",
    "tg_notify_follows",
)
# The Digest and Coming soon switches and the three schedule slots' switches.
_DIGEST_FLAGS = ("digest_enabled", "coming_soon_enabled", "daily_on",
                 "weekly_on", "monthly_on")
_DIGEST_HOURS = (("daily_hour", "Daily hour"), ("weekly_hour", "Weekly hour"),
                 ("monthly_hour", "Monthly hour"))
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday")
_MONTHLY_LABELS = {"start": "Start (the 1st)", "middle": "Middle (the 15th)",
                   "end": "End (the last day)"}
_ALARM_FLAGS = ("alarm_health", "alarm_disk", "alarm_plex", "alarm_stuck")


# Row status. Each topic has one function returning a _Status: a short text, a
# level and, for a connection with a remembered Test, a muted "when" line.
# Levels are "ok", "failed", "warning", "set" (a dot, nothing to report),
# "notset" (a ring) and "plain" (a summary, no dot). The overview, its failure
# banner and the Relies on labels all read these functions, so a fact never
# reads two ways. None of them runs a Test: they read what was remembered.
@dataclass(frozen=True)
class _Status:
    text: str
    level: str
    when: str = ""


# The settings fields holding each connection's URL and key.
_CONN_FIELDS = {
    "seerr": ("seerr_url", "seerr_api_key"),
    "plex": ("plex_server_url", "plex_server_token"),
    "radarr": ("radarr_url", "radarr_api_key"),
    "sonarr": ("sonarr_url", "sonarr_api_key"),
    "bazarr": ("bazarr_url", "bazarr_api_key"),
    "tautulli": ("tautulli_url", "tautulli_api_key"),
    "sabnzbd": ("sabnzbd_url", "sabnzbd_api_key"),
}


# The Telegram bot's "URL" is fixed; its key is the saved bot token.
TELEGRAM_API_URL = "https://api.telegram.org"


def _connection_pair(s: Settings, key: str) -> tuple[str, str]:
    """The saved URL and key of a connection."""
    if key == "telegram":
        return TELEGRAM_API_URL, s.telegram_bot_token
    url_field, key_field = _CONN_FIELDS[key]
    return getattr(s, url_field), getattr(s, key_field)


def _connection_status(s: Settings, key: str, *,
                       required: bool = False) -> _Status:
    url, secret = _connection_pair(s, key)
    # No URL or no key is "Not set up", whatever was remembered: a connection
    # that is not set up never reads as failed.
    if not (url and secret):
        return _Status("Not set up", "warning" if required else "notset")
    item = conn_status.current(s.test_results, key, url, secret)
    if item is None:
        if key in s.test_results:
            return _Status("Not tested since the change", "warning")
        return _Status("Not tested yet", "set")
    when = conn_status.when_text(item, zone=zone_for(s))
    if item["ok"]:
        return _Status("OK", "ok", when)
    return _Status("Failed", "failed", when)


def _status_seerr(s: Settings) -> _Status:
    st = _connection_status(s, "seerr", required=True)
    # A missing or failed Seerr says so alone; otherwise a webhook still to
    # paste into Seerr is added to what the Test said.
    url, secret = _connection_pair(s, "seerr")
    if not (s.webhook_pending and url and secret) or st.level == "failed":
        return st
    return _Status(f"{st.text}, webhook not set up", "warning", st.when)


def _status_plex(s: Settings) -> _Status:
    return _connection_status(s, "plex")


def _status_radarr(s: Settings) -> _Status:
    return _connection_status(s, "radarr")


def _status_sonarr(s: Settings) -> _Status:
    return _connection_status(s, "sonarr")


def _status_bazarr(s: Settings) -> _Status:
    return _connection_status(s, "bazarr")


def _status_tautulli(s: Settings) -> _Status:
    return _connection_status(s, "tautulli")


def _status_sabnzbd(s: Settings) -> _Status:
    return _connection_status(s, "sabnzbd")


def _status_telegram(s: Settings) -> _Status:
    if not s.telegram_bot_token:
        return _Status("Bot token needed", "warning")
    if not s.admin_telegram_id:
        return _Status("Admin Telegram User ID needed", "warning")
    return _connection_status(s, "telegram", required=True)


def _count_on(s: Settings, flags) -> int:
    """How many of these boolean settings are on."""
    return sum(1 for flag in flags if getattr(s, flag))


def _status_messages(s: Settings) -> _Status:
    # Every switch on the page counts: the six notification classes, the
    # Digest and Coming soon switches and the three schedule slots' switches.
    flags = (*_NOTIFY_FLAGS, *_DIGEST_FLAGS)
    return _Status(f"{_count_on(s, flags)} of {len(flags)} on", "plain")


def _status_alarms(s: Settings) -> _Status:
    on = _count_on(s, _ALARM_FLAGS)
    return _Status(f"{on} of {len(_ALARM_FLAGS)} on", "plain")


def _status_retries(s: Settings) -> _Status:
    if not s.auto_retry_failed:
        return _Status("Retries off", "plain")
    n = s.auto_retry_tries
    return _Status(f"Up to {n} {'try' if n == 1 else 'tries'}", "plain")


def _status_autofix(s: Settings) -> _Status:
    """What Auto-fix can reach: Radarr fixes movies and Sonarr fixes episodes.
    A connection whose last Test failed does not count, and is named."""
    names = (("Radarr", "movies", _status_radarr(s)),
             ("Sonarr", "episodes", _status_sonarr(s)))
    usable = [w for _, w, st in names if st.level not in ("notset", "failed")]
    failed = [n for n, _, st in names if st.level == "failed"]
    if not usable and not failed:
        return _Status("Radarr and Sonarr not set up", "notset")
    if not usable:
        return _Status(" and ".join(failed) + " failed", "failed")
    reach = " and ".join(usable)
    text = reach[0].upper() + reach[1:] + ("" if len(usable) == 2 else " only")
    if failed:
        return _Status(f"{text}, {failed[0]} failed", "warning")
    return _Status(text, "plain")


def _status_tickets(s: Settings) -> _Status:
    if not s.ticket_followups_enabled:
        return _Status("Follow-ups off", "plain")
    return _Status(f"Follow up after {s.followup_delay_days} days", "plain")


def _status_password(s: Settings) -> _Status:
    return _Status(f"Signed in as {s.admin.username}", "plain")


def _status_backup(s: Settings) -> _Status:
    return _Status("Download or restore", "plain")


_STATUS = {
    "seerr": _status_seerr, "plex": _status_plex,
    "radarr": _status_radarr, "sonarr": _status_sonarr,
    "bazarr": _status_bazarr,
    "tautulli": _status_tautulli, "sabnzbd": _status_sabnzbd,
    "telegram": _status_telegram, "messages": _status_messages,
    "alarms": _status_alarms, "retries": _status_retries,
    "autofix": _status_autofix, "tickets": _status_tickets,
    "password": _status_password, "backup": _status_backup,
}


def _topic_status(key: str, s: Settings) -> _Status:
    return _STATUS[key](s)


class _Vals:
    """Field values for a form: the posted ones when a save failed (so a
    validation error keeps what the Admin typed), otherwise the saved
    settings. Secret fields never come through here: they are never echoed."""

    def __init__(self, s: Settings, form=None) -> None:
        self.s = s
        self.form = form

    def text(self, name: str, saved=None) -> str:
        if self.form is not None and self.form.get(name) is not None:
            return str(self.form.get(name))
        return str(getattr(self.s, name) if saved is None else saved)

    def checked(self, name: str) -> str:
        if self.form is not None:
            on = name in self.form
        else:
            on = bool(getattr(self.s, name))
        return " checked" if on else ""


@dataclass
class _Ctx:
    s: Settings
    v: _Vals
    csrf: str
    marker: Callable[[str], str]
    webhook_url: str
    # Bazarr page only: what the Subtitle languages section shows.
    languages: Optional[_LanguagesView] = None
    # Auto-fix page only: the Linked users the list is picked from.
    people: Optional[_PeopleView] = None


def _form_seerr(c: _Ctx) -> str:
    s, v = c.s, c.v
    return f"""
<form id="seerr-form" method="POST" action="{_u('/admin/seerr')}">
  {c.csrf}
  <div id="newplex-banner" class="banner-warn" hidden>
    <b>⚠️ Seerr's "Enable New Plex Sign-In" is on.</b>
    Anyone with access to your Plex server becomes a Seerr user on first
    sign-in, including through /link. Disable it in Seerr under Settings
    &rarr; Users if unwanted; Usher works either way.
    <button type="button" id="newplex-dismiss">Dismiss</button>
    <div id="newplex-dismiss-error" role="alert"></div>
  </div>
  <label>Seerr URL</label>
  <input type="text" name="seerr_url" value="{_esc(v.text("seerr_url"))}" placeholder="http://192.0.2.10:5056" required>
  <label>Seerr API Key</label>
  {_secret_field("seerr_api_key", s.seerr_api_key, required=True)}
  <label>Seerr Public URL <span class="note">optional; used in user-facing links</span></label>
  <input type="text" name="seerr_public_url" value="{_esc(v.text("seerr_public_url"))}" placeholder="https://seerr.example.com">

  <h2>Webhook</h2>
  {'<div class="banner-warn">The Seerr webhook is not set up yet. Copy the URL below into Seerr first, then Generate a secret, Copy it, paste it into Seerr and Save here.</div>' if s.webhook_pending else ""}
  <p>Seerr sends events to:</p>
  <div class="url-box">{_esc(c.webhook_url)}</div>
  <div class="note">In Seerr: Settings → Notifications → Webhook. Set this URL and enable every issue and request event.</div>

  <label>Webhook Secret</label>
  {_secret_field("webhook_secret", s.webhook_secret, field_id="webhook_secret")}
  <div class="note">Paste the same value into Seerr's <code>Authorization Header</code> field. The saved secret is never shown again, so Generate a new one, Copy it, paste it into Seerr, then Save here. If the page refuses the Save with an error line, paste the secret back in (or Generate a new one and paste that into Seerr too), fix what the error names and Save again. Test webhook uses the saved secret.</div>
  <div class="btn-row">
    <button type="button" class="secondary" id="wh-show">Show</button>
    <button type="button" class="secondary" id="wh-generate">Generate</button>
    <button type="button" class="secondary" id="wh-copy">Copy</button>
    <span class="copied-note" id="wh-copied">Copied &#10003;</span>
  </div>

  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="seerr" data-form="seerr-form">Test Seerr</button>
    <button type="button" class="test-btn" data-test="webhook" data-form="seerr-form">Test webhook</button>
    <button type="submit">Save</button>{c.marker("seerr")}
    <span class="test-detail" data-detail="seerr"></span>
    <span class="test-detail" data-detail="webhook"></span>
  </div>
</form>
"""


def _form_plex(c: _Ctx) -> str:
    s, v = c.s, c.v
    return f"""
<form id="plex-form" method="POST" action="{_u('/admin/plex')}">
  {c.csrf}
  <label>Plex server address <span class="note">optional</span></label>
  <input type="text" name="plex_server_url" value="{_esc(v.text("plex_server_url"))}" placeholder="http://192.0.2.10:32400">
  <label>Plex token</label>
  {_secret_field("plex_server_token", s.plex_server_token, clearable=True)}
  <div class="note">Your Plex account's X-Plex-Token. Plex's support article "Finding an authentication token" shows where to read it.</div>
  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="plex" data-form="plex-form">Test</button>
    <button type="submit">Save</button>{c.marker("plex")}
    <span class="test-detail" data-detail="plex"></span>
  </div>
</form>
"""


def _form_tautulli(c: _Ctx) -> str:
    s, v = c.s, c.v
    return f"""
<form id="tautulli-form" method="POST" action="{_u('/admin/tautulli')}">
  {c.csrf}
  <label>Tautulli URL <span class="note">optional</span></label>
  <input type="text" name="tautulli_url" value="{_esc(v.text("tautulli_url"))}" placeholder="http://192.0.2.10:8181">
  <label>Tautulli API Key</label>
  {_secret_field("tautulli_api_key", s.tautulli_api_key, clearable=True)}
  <div class="note">In Tautulli: Settings → Web Interface → API Key.</div>
  <label>Inactive Share after (days)</label>
  <input type="text" name="inactive_share_days" value="{_esc(v.text("inactive_share_days"))}" inputmode="numeric" pattern="[0-9]+" required>
  <div class="note">A Share whose person has not watched for this many days, or never, is listed as inactive.</div>
  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="tautulli" data-form="tautulli-form">Test</button>
    <button type="submit">Save</button>{c.marker("tautulli")}
    <span class="test-detail" data-detail="tautulli"></span>
  </div>
</form>
"""


def _form_sabnzbd(c: _Ctx) -> str:
    s, v = c.s, c.v
    boost = v.text("sabnzbd_boost")
    boost_options = "".join(
        f'<option value="{val}"{" selected" if boost == val else ""}>{label}</option>'
        for val, label in zip(SABNZBD_BOOST_CHOICES,
                              ("Off", "High priority", "Force")))
    return f"""
<form id="sabnzbd-form" method="POST" action="{_u('/admin/sabnzbd')}">
  {c.csrf}
  <label>SABnzbd URL <span class="note">optional</span></label>
  <input type="text" name="sabnzbd_url" value="{_esc(v.text("sabnzbd_url"))}" placeholder="http://192.0.2.10:8080">
  <label>SABnzbd API Key</label>
  {_secret_field("sabnzbd_api_key", s.sabnzbd_api_key, clearable=True)}
  <label>Auto-bump priority</label>
  <select name="sabnzbd_boost">{boost_options}</select>
  <div class="note">Applied once per download. Force starts the job even if the queue is paused.</div>
  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="sabnzbd" data-form="sabnzbd-form">Test</button>
    <button type="submit">Save</button>{c.marker("sabnzbd")}
    <span class="test-detail" data-detail="sabnzbd"></span>
  </div>
</form>
"""


def _form_telegram(c: _Ctx) -> str:
    s, v = c.s, c.v
    admin_tg_val = str(s.admin_telegram_id) if s.admin_telegram_id else ""
    token_rejected_note = (
        '<div class="error">Telegram rejected the bot token, so the bot is not running. '
        'Enter a valid token below and Save; Usher then restarts.</div>'
        if _token_rejected else "")
    return f"""
<form id="telegram-form" method="POST" action="{_u('/admin/telegram')}" data-restart-form>
  {c.csrf}
  {token_rejected_note}
  <noscript><div class="note">Changing the bot token or the Admin Telegram user ID restarts Usher when you save.</div></noscript>
  <label>Bot Token <span class="note">from @BotFather</span></label>
  {_secret_field("telegram_bot_token", s.telegram_bot_token, required=True,
                 attrs=' data-restart-label="the bot token" data-restart-loaded=""')}
  <label>Admin Telegram User ID <span class="note">DM @userinfobot</span></label>
  <input type="text" name="admin_telegram_id" value="{_esc(v.text("admin_telegram_id", admin_tg_val))}" inputmode="numeric" pattern="[0-9]+" required data-restart-label="the Admin Telegram user ID" data-restart-loaded="{_esc(admin_tg_val)}">
  <label>Usher Admin UI URL <span class="note">optional</span></label>
  <input type="text" name="usher_public_url" value="{_esc(v.text("usher_public_url"))}" placeholder="https://usher.example.com or https://example.com/usher">
  <div class="note">Linked in the bot's startup DM, and the start of the Seerr webhook URL. A path is allowed, for a reverse proxy that serves Usher under that path and strips it before passing requests on.</div>

  <div role="status" data-restart-status>
    <div class="banner-warn" data-restart-box hidden><strong>Saving restarts Usher.</strong> You changed <span data-restart-what></span>. The bot will be offline for about 10 seconds.</div>
  </div>
  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="telegram" data-form="telegram-form">Test</button>
    <button type="submit" data-restart-save data-restart-save-label="Save and restart">Save</button>{c.marker("telegram")}
    <span class="test-detail" data-detail="telegram"></span>
  </div>
</form>
"""


def _zone_options(selected: str) -> str:
    """Dropdown options: the container's zone first (saved as empty), then
    every named zone."""
    selected = canonical_zone(selected) or ""
    rows = [f'<option value=""{"" if selected else " selected"}>'
            f"Same as the container ({_esc(container_zone_label())})</option>"]
    for name in zone_names():
        mark = " selected" if name == selected else ""
        rows.append(f'<option value="{_esc(name)}"{mark}>{_esc(name)}</option>')
    return "".join(rows)


def _weekday_options(selected: str) -> str:
    return "".join(
        f'<option value="{i}"{" selected" if str(i) == str(selected) else ""}>'
        f"{name}</option>" for i, name in enumerate(_WEEKDAYS))


def _monthly_options(selected: str) -> str:
    return "".join(
        f'<option value="{key}"{" selected" if key == selected else ""}>'
        f"{_MONTHLY_LABELS[key]}</option>" for key in MONTHLY_WHEN)


def _form_messages(c: _Ctx) -> str:
    v = c.v
    return f"""
<form id="messages-form" method="POST" action="{_u('/admin/messages')}">
  {c.csrf}
  <h2>Notifications</h2>
  <div class="note">Off silences that class for everyone. Missed events are not replayed.</div>
  <label class="inline-check"><input type="checkbox" name="tg_notify_requester"{v.checked("tg_notify_requester")}> Request updates to requesters</label>
  <label class="inline-check"><input type="checkbox" name="tg_notify_admin_requests"{v.checked("tg_notify_admin_requests")}> New-request notices to the admin</label>
  <label class="inline-check"><input type="checkbox" name="tg_notify_admin_failed"{v.checked("tg_notify_admin_failed")}> Failed-download alarm to the admin</label>
  <label class="inline-check"><input type="checkbox" name="tg_notify_issues"{v.checked("tg_notify_issues")}> Ticket DMs</label>
  <label class="inline-check"><input type="checkbox" name="tg_notify_subscriptions"{v.checked("tg_notify_subscriptions")}> Subscription DMs</label>
  <label class="inline-check"><input type="checkbox" name="tg_notify_follows"{v.checked("tg_notify_follows")}> Follow pings (new episodes)</label>

  <h2>Time zone</h2>
  <label>Time zone <span class="note">{_esc(zone_note(v.s.time_zone))}</span></label>
  <select name="time_zone">{_zone_options(v.text("time_zone"))}</select>
  <div class="note">The Digest hour, the days in Coming this week, the dates on older Tickets and Requests, and the times shown on this panel use this zone. A change applies right away.</div>

  <h2>Digest and Coming soon</h2>
  <div class="note">The Digest lists what was added to the server and goes to the Linked Users who ticked it, on each slot's own schedule while the Digest and that slot's switch are on. Coming soon lists the titles Requested on this server that are not here yet, and goes to the Linked Users who ticked it, on the same slots while the Coming soon and that slot's switch are on. A period with nothing new sends nothing.</div>
  <label class="inline-check"><input type="checkbox" name="digest_enabled"{v.checked("digest_enabled")}> Send the Digest</label>
  <label class="inline-check"><input type="checkbox" name="coming_soon_enabled"{v.checked("coming_soon_enabled")}> Send Coming soon</label>
  <div class="note">Hours are 0 to 23, in the time zone above.</div>
  <label class="inline-check"><input type="checkbox" name="daily_on"{v.checked("daily_on")}> Daily</label>
  <label>Daily hour</label>
  <input type="text" name="daily_hour" value="{_esc(v.text("daily_hour"))}" inputmode="numeric" pattern="[0-9]+" required>
  <label class="inline-check"><input type="checkbox" name="weekly_on"{v.checked("weekly_on")}> Weekly</label>
  <label>Weekly day</label>
  <select name="weekly_day">{_weekday_options(v.text("weekly_day"))}</select>
  <label>Weekly hour</label>
  <input type="text" name="weekly_hour" value="{_esc(v.text("weekly_hour"))}" inputmode="numeric" pattern="[0-9]+" required>
  <label class="inline-check"><input type="checkbox" name="monthly_on"{v.checked("monthly_on")}> Monthly</label>
  <label>Monthly day</label>
  <select name="monthly_when">{_monthly_options(v.text("monthly_when"))}</select>
  <label>Monthly hour</label>
  <input type="text" name="monthly_hour" value="{_esc(v.text("monthly_hour"))}" inputmode="numeric" pattern="[0-9]+" required>

  <div class="btn-row divided">
    <button type="submit">Save</button>{c.marker("messages")}
  </div>
</form>
"""


def _form_alarms(c: _Ctx) -> str:
    v = c.v
    return f"""
<form id="alarms-form" method="POST" action="{_u('/admin/alarms')}">
  {c.csrf}
  <div class="note">DMs to the admin when something needs attention, checked every 5 minutes, once for each new problem and once when it clears.</div>
  <label class="inline-check"><input type="checkbox" name="alarm_health"{v.checked("alarm_health")}> Radarr and Sonarr health warnings and errors</label>
  <label class="inline-check"><input type="checkbox" name="alarm_disk"{v.checked("alarm_disk")}> Low disk space</label>
  <label class="inline-check"><input type="checkbox" name="alarm_plex"{v.checked("alarm_plex")}> Plex server offline (after two failed checks in a row)</label>
  <label class="inline-check"><input type="checkbox" name="alarm_stuck"{v.checked("alarm_stuck")}> Downloads from a Fix or a Request that need your help to finish (stuck for 15 minutes)</label>
  <label>Alarm when a disk has less free space than <span class="note">percent, whichever is hit first</span></label>
  <input type="text" name="low_disk_percent" value="{_esc(v.text("low_disk_percent"))}" inputmode="numeric" pattern="[0-9]+" required>
  <label>or less than <span class="note">GB, 0 turns the GB limit off</span></label>
  <input type="text" name="low_disk_gb" value="{_esc(v.text("low_disk_gb"))}" inputmode="numeric" pattern="[0-9]+" required>

  <div class="btn-row divided">
    <button type="submit">Save</button>{c.marker("alarms")}
  </div>
</form>
"""


def _form_retries(c: _Ctx) -> str:
    v = c.v
    return f"""
<form id="retries-form" method="POST" action="{_u('/admin/retries')}">
  {c.csrf}
  <div class="note">When a Request fails to download, Usher retries it in Seerr by itself after 1 hour, then 6 hours, then every 24 hours, and stops as soon as it is no longer failed. The Requester is told when the next try is, and again if every try failed.</div>
  <label class="inline-check"><input type="checkbox" name="auto_retry_failed"{v.checked("auto_retry_failed")}> Retry failed Requests automatically</label>
  <label>Number of tries <span class="note">1 to 5</span></label>
  <input type="text" name="auto_retry_tries" value="{_esc(v.text("auto_retry_tries"))}" inputmode="numeric" pattern="[0-9]+" required>

  <div class="btn-row divided">
    <button type="submit">Save</button>{c.marker("retries")}
  </div>
</form>
"""


def _form_arr(c: _Ctx, label: str, key: str, port: str) -> str:
    """Radarr and Sonarr share one shape: a URL, an API key, Test and Save."""
    s, v = c.s, c.v
    return f"""
<form id="{key}-form" method="POST" action="{_u('/admin/' + key)}">
  {c.csrf}
  <label>{label} URL <span class="note">optional</span></label>
  <input type="text" name="{key}_url" value="{_esc(v.text(f"{key}_url"))}" placeholder="http://192.0.2.10:{port}">
  <label>{label} API Key</label>
  {_secret_field(f"{key}_api_key", getattr(s, f"{key}_api_key"), clearable=True)}
  <div class="note">In {label}: Settings → General → API Key.</div>
  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="{key}" data-form="{key}-form">Test</button>
    <button type="submit">Save</button>{c.marker(key)}
    <span class="test-detail" data-detail="{key}"></span>
  </div>
</form>
"""


def _form_radarr(c: _Ctx) -> str:
    return _form_arr(c, "Radarr", "radarr", "7878")


def _form_sonarr(c: _Ctx) -> str:
    return _form_arr(c, "Sonarr", "sonarr", "8989")


# The marker and the error target of the Subtitle languages section.
_LANGUAGES_TARGET = "bazarr-languages"
_DEFAULTS_TARGET = "bazarr-defaults"


@dataclass
class _PeopleView:
    """What the Auto-fix page's list of people shows. `problem` says why the
    Linked users are not shown (they could not be read); otherwise `users`
    holds (telegram id, Seerr id, display name) for every Linked user, in the
    bot picker's order."""
    problem: str = ""
    users: list[tuple[int, int, str]] = field(default_factory=list)


@dataclass
class _LanguagesView:
    """What the Bazarr page's Subtitle languages section shows. `problem`
    says why the list is not shown (Bazarr not connected, or not answering);
    otherwise `enabled` and `available` hold (code2, name) pairs and `chosen`
    the codes at least one User picked, or None when that cannot be checked
    right now (then no Disable button shows)."""
    problem: str = ""
    enabled: list[tuple[str, str]] = field(default_factory=list)
    available: list[tuple[str, str]] = field(default_factory=list)
    chosen: Optional[frozenset[str]] = frozenset()
    # The saved Always get languages and Default for users ("" for none).
    always: tuple[str, ...] = ()
    default: str = ""


def _languages_section(c: _Ctx) -> str:
    """The Subtitle languages section of the Bazarr page: the languages Bazarr
    has enabled (each one a Disable button unless a User chose it) and a
    select of the others with an Add button. Its two actions post to
    /admin/bazarr/languages, apart from the connection form above."""
    view = c.languages
    if view is None:
        return ""
    head = '<h2>Subtitle languages</h2>'
    marker = c.marker(_LANGUAGES_TARGET)
    if view.problem:
        return f'{head}<div class="note">{_esc(view.problem)}</div>{marker}'
    action = _u("/admin/bazarr/languages")
    rows = []
    for code, name in view.enabled:
        if view.chosen is None:
            control = ""
        elif code in view.chosen:
            control = '<span class="note">In use by a User</span>'
        elif code in view.always or code == view.default:
            control = ('<span class="note">Set as Always get or Default for '
                       'users</span>')
        else:
            control = (
                f'<form method="POST" action="{action}">{c.csrf}'
                f'<input type="hidden" name="action" value="disable">'
                f'<input type="hidden" name="code" value="{_esc(code)}">'
                f'<button type="submit" class="secondary" '
                f'aria-label="Disable {_esc(name)}">Disable</button></form>')
        rows.append(f'<li><span class="lang-name">{_esc(name)} '
                    f'<span class="note">{_esc(code)}</span></span>'
                    f'{control}</li>')
    listing = (f'<ul class="lang-list">{"".join(rows)}</ul>' if rows else
               '<div class="note">Bazarr has no language enabled.</div>')
    if view.chosen is None:
        listing += ('<div class="note">The languages Users chose cannot be '
                    'checked right now, so Disable is not shown.</div>')
    options = "".join(f'<option value="{_esc(code)}">{_esc(name)}</option>'
                      for code, name in view.available)
    if options:
        add = (f'<form class="lang-add" method="POST" action="{action}">'
               f'{c.csrf}<input type="hidden" name="action" value="add">'
               f'<select name="code" aria-label="Language to enable">'
               f'{options}</select><button type="submit">Add</button>'
               f'{marker}</form>')
    else:
        add = (f'<div class="note">There are no more languages to add.'
               f'</div>{marker}')
    return (f'{head}<div class="note">The languages Users can pick on their '
            f"Subtitles card. A language added here shows on every User's "
            f'card on their next tap. A language a User chose cannot be '
            f'disabled.</div>{listing}{add}')


def _defaults_section(c: _Ctx) -> str:
    """Always get and Default for users, on the Bazarr page under the
    languages: one form of its own, posted to /admin/bazarr/defaults. Shown
    only while the languages can be listed (the section above says why when
    they cannot). A saved code that is no longer enabled is still listed, so
    the Admin can see and clear it."""
    view = c.languages
    if view is None or view.problem:
        return ""
    names = dict(view.enabled)
    saved = [*view.always, *([view.default] if view.default else [])]
    other_names = dict(view.available)
    for code in saved:
        names.setdefault(code, other_names.get(code, code))
    enabled = {code for code, _ in view.enabled}
    ordered = sorted(names.items(), key=lambda item: item[1].lower())

    def label(code: str, name: str) -> str:
        return name if code in enabled else f"{name} (not enabled in Bazarr)"

    boxes = "".join(
        f'<label class="inline-check"><input type="checkbox" name="always" '
        f'value="{_esc(code)}"{" checked" if code in view.always else ""}> '
        f'{_esc(label(code, name))}</label>' for code, name in ordered)
    options = "".join(
        f'<option value="{_esc(code)}"'
        f'{" selected" if code == view.default else ""}>'
        f'{_esc(label(code, name))}</option>' for code, name in ordered)
    return f"""
<h2>Languages for every title</h2>
<form id="bazarr-defaults-form" method="POST" action="{_u('/admin/bazarr/defaults')}">
  {c.csrf}
  <div class="note">When a User Requests or Subscribes to a title, Usher adds their subtitle languages to the title's language profile in Bazarr, and never removes one. It reuses a profile with the title's current languages plus the new ones and the same original-format and must-contain filters, or creates one named like "Usher: English + Spanish". A profile it makes or reuses for added languages has no cutoff, so Bazarr looks for every language added. Usher keeps each title's languages, and every 6 hours a pass tries up to 100 saved titles, least recently tried first, and adds any language a title's profile lacks, so a language you remove by hand in Bazarr comes back when its title's turn comes in a pass. Changing a User's languages later does not change titles they already Requested or Subscribed to.</div>
  <fieldset>
    <legend>Always get</legend>
    <div class="note">Added to every title, whoever asked. About every 6 hours Usher also works through the titles that have no language profile, up to 200 of each kind a time, and gives them these languages. With none ticked, it changes nothing.</div>
    {boxes or '<div class="note">Bazarr has no language enabled.</div>'}
  </fieldset>
  <label for="bazarr-default-language">Default for users</label>
  <select id="bazarr-default-language" name="default"><option value="">None</option>{options}</select>
  <div class="note">The subtitle language every User has until they tap a language or None on their Subtitles card. A User who picks None keeps None.</div>
  <div class="btn-row divided">
    <button type="submit">Save</button>{c.marker(_DEFAULTS_TARGET)}
  </div>
</form>"""


def _form_bazarr(c: _Ctx) -> str:
    s, v = c.s, c.v
    return f"""
<form id="bazarr-form" method="POST" action="{_u('/admin/bazarr')}">
  {c.csrf}
  <label>Bazarr URL <span class="note">optional</span></label>
  <input type="text" name="bazarr_url" value="{_esc(v.text("bazarr_url"))}" placeholder="http://192.0.2.10:6767">
  <label>Bazarr API Key</label>
  {_secret_field("bazarr_api_key", s.bazarr_api_key, clearable=True)}
  <div class="note">In Bazarr: Settings → General → Security → API Key.</div>

  <label class="inline-check" for="bazarr-fetch">
    <input type="checkbox" id="bazarr-fetch" name="bazarr_fetch_subtitles"{v.checked("bazarr_fetch_subtitles")}>
    Fetch subtitles for tracked titles
  </label>
  <div class="note">Usher asks Bazarr ahead of time for the subtitle languages Users picked, for every title they Request, Follow or Subscribe to. Does nothing until Bazarr is connected.</div>

  <label>Searches per pass <span class="note">1 to {BAZARR_SEARCHES_MAX}</span></label>
  <input type="text" name="bazarr_searches_per_pass" value="{_esc(v.text("bazarr_searches_per_pass"))}" inputmode="numeric" pattern="[0-9]+" required>
  <div class="note">The most subtitle searches Usher asks Bazarr for in one pass. Default {DEFAULT_BAZARR_SEARCHES_PER_PASS}.</div>

  <div class="btn-row divided">
    <button type="button" class="test-btn" data-test="bazarr" data-form="bazarr-form">Test</button>
    <button type="submit">Save</button>{c.marker("bazarr")}
    <span class="test-detail" data-detail="bazarr"></span>
  </div>
</form>
{_languages_section(c)}{_defaults_section(c)}
"""


def _relies_on_html(s: Settings, keys) -> str:
    """"Relies on" pills (a dot or ring plus the service and its status) for
    the connections a feature really depends on, and a note with a link for
    each one whose last Test failed. Reads the same status functions as the
    overview."""
    pills, notes = [], []
    for key in keys:
        t, st = TOPIC_BY_KEY[key], _topic_status(key, s)
        pills.append(
            f'<a class="pill" href="{_u("/admin/" + key)}"><span class="pill-dot '
            f'st-{st.level}" aria-hidden="true"></span>{_esc(t.title)}: '
            f'{_esc(st.text)}</a>')
        if st.level == "failed":
            notes.append(
                f'<div class="relies-note">{_esc(t.title)} failed its last '
                f'test. {_esc(t.affects)} <a href="{_u("/admin/" + key)}">Open '
                f'{_esc(t.title)}</a></div>')
    return (f'<div class="relies"><span class="relies-label">Relies on</span>'
            f'{"".join(pills)}</div>{"".join(notes)}')


def _autofix_people_html(c: _Ctx) -> str:
    """The Auto-fix list: each Linked user by name with a box that puts them
    on or off it, then each listed ID that is no longer a Linked user. Every
    row also posts its id as `autofix_shown`. A save removes only people the
    Admin was shown, and adds a name only if it is a Linked user."""
    s, v = c.s, c.v
    people = c.people or _PeopleView()
    if people.problem:
        return f'<div class="note">{_esc(people.problem)}</div>'
    on = set(s.allowed_autofix_telegram_ids)
    if v.form is not None:
        posted = _posted_ints(v.form, "autofix_ids")
        on = set(posted)

    def row(tg: int, text: str) -> str:
        box = " checked" if tg in on else ""
        return (f'<label class="inline-check">'
                f'<input type="hidden" name="autofix_shown" value="{tg}">'
                f'<input type="checkbox" name="autofix_ids" value="{tg}"{box}> '
                f'{_esc(text)}</label>')

    # The Admin is always allowed: no row, neither as a Linked user nor as
    # "no longer Linked". A stored Admin id is left as it is.
    admin = s.admin_telegram_id
    users = [u for u in people.users if u[0] != admin]
    rows = [row(tg, linked_user_label(seerr_id, name))
            for tg, seerr_id, name in users]
    linked = {tg for tg, _seerr, _name in people.users}
    rows += [row(tg, f"{tg} (no longer Linked)")
             for tg in s.allowed_autofix_telegram_ids
             if tg not in linked and tg != admin]
    if not users:
        rows.insert(0, '<div class="note">No one has linked their Plex '
                       'account yet.</div>')
    return "".join(rows)


def _form_autofix(c: _Ctx) -> str:
    s, v = c.s, c.v
    allow_all = v.checked("autofix_allow_all")
    unlimited = v.checked("daily_autofix_unlimited")
    # The checkbox reflects the flag; the paired input is rendered
    # readonly+dimmed while it is set (JS keeps it in sync on toggle).
    # readonly, not disabled, so the retained number still posts and
    # survives a later un-check.
    limit_lock = ' readonly class="locked"' if unlimited else ""
    return f"""
{_relies_on_html(s, ("radarr", "sonarr"))}
<form id="autofix-form" method="POST" action="{_u('/admin/autofix')}">
  {c.csrf}
  <label>Auto-fix list</label>
  <label class="inline-check" for="autofix-allow-all">
    <input type="checkbox" id="autofix-allow-all" name="autofix_allow_all"{allow_all}>
    Allow all users
  </label>
  {_autofix_people_html(c)}
  <div class="note">Tick the Linked users who can use Auto-fix. Nobody ticked means nobody can use it. Allow all users lets everyone use it and keeps the list as it is. A name marked no longer Linked stays on the list until you untick it.</div>
  <label class="inline-check" for="autofix-add-new-linked">
    <input type="checkbox" id="autofix-add-new-linked" name="autofix_add_new_linked"{v.checked("autofix_add_new_linked")}>
    Add new Linked users to the Auto-fix list
  </label>
  <div class="note">When someone links their Plex account, Usher puts them on the Auto-fix list, and you can still untick anyone later. People who linked before it was turned on are not added, and someone who unlinks and links again is added again. Allow all users is different: it lets everyone use Auto-fix with no one left out.</div>

  <label>Per-user daily limit</label>
  <label class="inline-check" for="daily-unlimited">
    <input type="checkbox" id="daily-unlimited" name="daily_autofix_unlimited"{unlimited}>
    Unlimited
  </label>
  <input type="text" id="daily-limit" name="daily_autofix_limit" value="{_esc(v.text("daily_autofix_limit"))}" inputmode="numeric" pattern="[0-9]+" required{limit_lock}>
  <div class="note">Per non-admin user per 24 hours. Default {DEFAULT_DAILY_AUTOFIX_LIMIT}. The Admin has no Auto-fix.</div>

  <label>Repeats</label>
  <label class="inline-check" for="autofix-blocklist-on-repeat">
    <input type="checkbox" id="autofix-blocklist-on-repeat" name="autofix_blocklist_on_repeat"{v.checked("autofix_blocklist_on_repeat")}>
    Auto-fix blocklists on a repeat
  </label>
  <div class="note">When a Reporter's Auto-fix brings back what looks like the same release, or an Audio Ticket's file that still lacks the original language, Usher runs Mark Failed once by itself: it blocklists the release it can identify, deletes the file and searches again. A missing Subtitles language never triggers it, because the subtitle service may not have fetched yet. Off by default. Risks: a good release can be blocklisted when the download client was at fault; the only available release can be removed; and the blocklist grows. Admin Fixes never trigger it.</div>

  <div class="btn-row divided">
    <button type="submit">Save</button>{c.marker("autofix")}
  </div>
</form>
"""


def _form_tickets(c: _Ctx) -> str:
    v = c.v
    return f"""
<form id="tickets-form" method="POST" action="{_u('/admin/tickets')}">
  {c.csrf}
  <label class="inline-check" for="ticket-followups">
    <input type="checkbox" id="ticket-followups" name="ticket_followups_enabled"{v.checked("ticket_followups_enabled")}>
    Follow up on open Tickets
  </label>
  <div class="note">Applies to Tickets filed through Usher. When no Auto-fix ran, a reminder goes once at the Follow-up delay and once at the Auto-close age (only one if the Ticket is already past both) to whoever owes the next reply: you, when the Reporter (or anyone else) commented last or no one has replied since the report, or the Reporter, when you commented last. The Reporter gets the reminder text below as a comment on the Ticket made as you, and as a message too when they are linked to Usher. Usher never closes those Tickets. When an Auto-fix ran, the Reporter is asked once at the Follow-up delay (after the fix ends), and Usher closes the Ticket if there is no reply by the Auto-close age.</div>

  <label>Follow-up delay (days)</label>
  <input type="text" name="followup_delay_days" value="{_esc(v.text("followup_delay_days"))}" inputmode="numeric" pattern="[0-9]+" required>
  <div class="note">At least 1. Default {DEFAULT_FOLLOWUP_DELAY_DAYS}.</div>

  <label>Auto-close age (days)</label>
  <input type="text" name="autoclose_days" value="{_esc(v.text("autoclose_days"))}" inputmode="numeric" pattern="[0-9]+" required>
  <div class="note">Must be greater than the Follow-up delay. Default {DEFAULT_AUTOCLOSE_DAYS}.</div>

  <label for="followup-reminder-text">Reminder text for the Reporter</label>
  <textarea id="followup-reminder-text" name="followup_reminder_text" rows="3" maxlength="{FOLLOWUP_REMINDER_MAX}">{_esc(v.text("followup_reminder_text"))}</textarea>
  <div class="note">Used when you commented last: posted on the Ticket as you, and sent to the Reporter as a message when they are linked. {{title}} becomes the Ticket's title. Up to {FOLLOWUP_REMINDER_MAX} characters. Leave it empty for the default.</div>

  <div class="btn-row divided">
    <button type="submit">Save</button>{c.marker("tickets")}
  </div>
</form>
"""


def _form_password(c: _Ctx) -> str:
    return f"""
<form method="POST" action="{_u('/admin/password')}">
  {c.csrf}
  <label>Current password</label>
  <input type="password" name="current" required>
  <label>New password</label>
  <input type="password" name="new" required minlength="{ADMIN_PASSWORD_MIN_CHARS}">
  <label>Confirm new password</label>
  <input type="password" name="confirm" required minlength="{ADMIN_PASSWORD_MIN_CHARS}">
  <button type="submit">Change Password</button>{c.marker("password")}
</form>

<form method="POST" action="{_u('/admin/trusted-proxies')}">
  {c.csrf}
  <h2>Trusted Proxies</h2>
  <label for="trusted-proxies">Trusted Proxies <span class="note">optional</span></label>
  <input type="text" id="trusted-proxies" name="trusted_proxies" value="{_esc(c.v.text("trusted_proxies"))}" placeholder="192.0.2.10, 198.51.100.0/24">
  <div class="note">Fill this in when Usher sits behind a TLS reverse proxy: the IPs or CIDRs of the proxy, separated by commas. Usher then believes the proxy's forwarded headers, so sign-in cookies are marked Secure and each client address gets its own sign-in limit. Blank means forwarded headers are ignored. Applies at once; no restart.</div>
  <button type="submit">Save Trusted Proxies</button>{c.marker("trusted_proxies")}
</form>
"""


def _form_backup(c: _Ctx) -> str:
    return f"""
<form method="POST" action="{_u('/admin/backup')}" data-confirm="This backup has no passphrase, so it holds every key and token in plain text. Download anyway?" data-confirm-when-empty="passphrase">
  {c.csrf}
  <h2>Download Backup</h2>
  <div class="note">ZIP of settings, the database, and the encryption key.</div>
  <div class="note" id="plain-text-warning">⚠️ A backup without a passphrase holds every key and token in plain text.</div>
  <label>Passphrase <span class="note">recommended</span></label>
  <input type="password" name="passphrase" placeholder="Encrypts the backup">
  <label data-confirm-box><input type="checkbox" name="unencrypted_ok" value="1"> I understand a backup without a passphrase holds every key and token in plain text</label>
  <button type="submit" class="secondary">Download Backup</button>{c.marker("backup")}
</form>

<form method="POST" action="{_u('/admin/restore')}" enctype="multipart/form-data" data-confirm="Restore overwrites your current settings and data. Continue?">
  {c.csrf}
  <h2>Restore from Backup</h2>
  <input type="file" name="backup" accept=".zip,.usher-backup,{LEGACY_BACKUP_EXT}" required>
  <label>Passphrase <span class="note">if encrypted</span></label>
  <input type="password" name="passphrase" placeholder="Leave blank for plain ZIP">
  <div class="note">Restore overwrites your current settings, the database, and the encryption key. A snapshot is saved first.</div>
  <label data-confirm-box><input type="checkbox" name="confirm_restore" value="1" required> I understand and want to restore</label>
  <button type="submit" class="danger">Restore</button>{c.marker("restore")}
</form>
"""


_FORMS = {
    "seerr": _form_seerr, "plex": _form_plex, "radarr": _form_radarr,
    "sonarr": _form_sonarr, "bazarr": _form_bazarr,
    "tautulli": _form_tautulli,
    "sabnzbd": _form_sabnzbd, "telegram": _form_telegram,
    "messages": _form_messages, "alarms": _form_alarms,
    "retries": _form_retries,
    "autofix": _form_autofix, "tickets": _form_tickets,
    "password": _form_password,
    "backup": _form_backup,
}


def _topbar(csrf: str) -> str:
    return f"""<div class="topbar">
  <span class="version">Usher v{_esc(USHER_VERSION)}</span>
  <button type="button" id="theme-toggle" class="theme-toggle" aria-label="Switch theme"></button>
  <form method="POST" action="{_u('/admin/logout')}" class="logout-form">{csrf}
    <button type="submit" class="logout">Log out</button>
  </form>
</div>"""


def _status_html(st: _Status) -> str:
    """A status as a dot (or ring) plus a word on one line, and the muted
    "when" line under the word (hidden on phones). Never colour alone. Test
    all swaps a row's status for this same markup."""
    when = f'<span class="row-when">{_esc(st.when)}</span>' if st.when else ""
    return (f'<span class="row-status st-{st.level}"><span class="row-st-line">'
            f'<span class="dot" aria-hidden="true"></span>'
            f'<span class="row-st-word">{_esc(st.text)}</span></span>'
            f'{when}</span>')


def _failure_banners(s: Settings) -> str:
    """One banner per connection whose last Test failed (and only then): it
    names the service, the failure and what it affects, with a button to the
    service's page."""
    out = []
    for t in TOPICS:
        if t.group != "connections" or _topic_status(t.key, s).level != "failed":
            continue
        item = conn_status.current(
            s.test_results, t.key, *_connection_pair(s, t.key))
        detail = (item or {}).get("detail", "")
        out.append(
            f'<div class="banner-bad" role="group" aria-label="{_esc(t.title)} failed">'
            f'<div class="banner-text"><b class="banner-lead">{_esc(t.title)} '
            f'failed its last test.</b> {_esc(detail)} {_esc(t.affects)}</div>'
            f'<a class="btn-bad" href="{_u("/admin/" + t.key)}">Fix {_esc(t.title)}</a>'
            f'</div>')
    return "".join(out)


def _overview_page(s: Settings, *, csrf_token: str = "") -> str:
    """The panel's home: three lists, one row per topic, each row a link."""
    sections = []
    for group, label in GROUPS:
        rows = []
        for t in TOPICS:
            if t.group != group:
                continue
            req = '<span class="req">Required</span>' if t.required else ""
            rows.append(
                f'<a class="row" data-key="{t.key}" href="{_u("/admin/" + t.key)}">'
                f'<span class="row-main"><span class="row-name">{_esc(t.title)}'
                f'{req}</span><span class="row-desc">{_esc(t.blurb)}</span></span>'
                f'{_status_html(_topic_status(t.key, s))}'
                f'<span class="chev" aria-hidden="true"></span></a>')
        sections.append(
            f'<section><h2 class="group-label">{_esc(label)}</h2>'
            f'<div class="list">{"".join(rows)}</div></section>')
    return _page("Settings", f"""
<h1>Settings</h1>
<p class="lede">Choose anything to change it. Each page has its own Test and Save.</p>
<div id="failure-banners">{_failure_banners(s)}</div>
<form id="test-all-form" class="test-all">{_csrf_input(csrf_token)}
  <button type="button" id="test-all" class="test-btn">Test all</button>
  <span class="test-detail">Tests every connection that is set up, at the same time.</span>
</form>
<ul id="test-all-results" class="test-all-results" aria-live="polite" hidden></ul>
{"".join(sections)}
""", header_actions=_topbar(_csrf_input(csrf_token)))


def _posted_ints(form, name: str) -> list[int]:
    """The ids posted under `name` (a MultiDict), in order, read by settings
    `parse_id_list`: ASCII digits with an optional leading '-', surrounding
    whitespace ignored. Anything else is left out."""
    return parse_id_list(form.getall(name, []))


def _topic_page(
    topic: str,
    s: Settings,
    *,
    message: str = "",
    error: str = "",
    webhook_url: str = "",
    marker_target: str = "",
    csrf_token: str = "",
    form=None,
    languages: Optional[_LanguagesView] = None,
    people: Optional[_PeopleView] = None,
) -> str:
    """One topic's page: a Back link, the heading, a lede and the form card.
    The saved or error marker sits beside the Save button of marker_target
    (the topic itself unless a page holds two forms)."""
    t = TOPIC_BY_KEY[topic]
    target = marker_target or topic
    csrf = _csrf_input(csrf_token)

    def marker(name: str) -> str:
        if target != name:
            return ""
        if error:
            return f'<span class="saved-marker err">✗ {_esc(error)}</span>'
        if message:
            return f'<span class="saved-marker ok">✓ {_esc(message)}</span>'
        return ""

    card = _FORMS[topic](_Ctx(s, _Vals(s, form), csrf, marker, webhook_url,
                                  languages, people))
    return _page(t.title, f"""
<a class="back" href="{_u('/admin')}">&larr; Back to Settings</a>
<h1>{_esc(t.title)}</h1>
<p class="lede">{_esc(t.lede)}</p>
{card}
""", header_actions=_topbar(csrf))


def _webhook_url_from_request(request: web.Request) -> str:
    """Construct the webhook URL the admin is told to paste into Seerr.
    Prefers the configured public URL; otherwise falls back to the request's
    Host header so users see the host:port they hit. X-Forwarded-Proto is
    honored only via request_is_secure (trusted proxies), never raw -- this
    URL receives secret-bearing webhooks, so a spoofable header must not
    shape it."""
    s = request.app["settings_store"].settings
    base = public_base_url(s.usher_public_url)
    if base:
        return f"{base}/webhook/seerr"
    scheme = "https" if request_is_secure(request) else (request.scheme or "http")
    return f"{scheme}://{request.host}/webhook/seerr"


# Route handlers

# The wizard script. Without it every step shows on the one form (the CSS only
# hides steps once this adds wiz-on), and the form still posts once, to
# /admin/setup. The Test posts the same fields to the setup Test route.
SETUP_WIZARD_JS = """
<script>
(function () {
  var form = document.getElementById('setup-form');
  if (!form) return;
  var steps = Array.prototype.slice.call(form.querySelectorAll('.wiz-step'));
  var segs = form.querySelectorAll('.wiz-seg');
  var bar = document.getElementById('wiz-bar');
  var label = document.getElementById('wiz-label');
  var back = document.getElementById('wiz-back');
  var next = document.getElementById('wiz-next');
  var test = document.getElementById('wiz-test');
  var finish = document.getElementById('wiz-finish');
  var result = document.getElementById('wiz-result');
  var resultText = document.getElementById('wiz-result-text');
  var last = steps.length - 1;
  var cur = 0;
  form.classList.add('wiz-on');

  var testSeq = 0;
  function clearResult() { testSeq++; result.hidden = true; result.className = 'wiz-ui wiz-result'; }
  function show(i, focus) {
    cur = i;
    steps.forEach(function (s, j) { s.classList.toggle('active', j === i); });
    Array.prototype.forEach.call(segs, function (g, j) { g.classList.toggle('on', j <= i); });
    bar.setAttribute('aria-valuenow', String(i + 1));
    label.textContent = 'Step ' + (i + 1) + ' of ' + steps.length + ': ' + steps[i].dataset.name;
    back.hidden = i === 0;
    next.hidden = i === last;
    test.hidden = i !== last;
    finish.hidden = i !== last;
    clearResult();
    if (focus) {
      var f = steps[i].querySelector('input');
      if (f) f.focus();
    }
  }
  function validStep(i) {
    form.elements.confirm.setCustomValidity('');
    var inputs = steps[i].querySelectorAll('input');
    for (var k = 0; k < inputs.length; k++) {
      if (!inputs[k].checkValidity()) { show(i); inputs[k].reportValidity(); return false; }
    }
    if (i === 0) {
      var cf = form.elements.confirm;
      if (form.elements.password.value !== cf.value) {
        show(i);
        cf.setCustomValidity('Passwords do not match.');
        cf.reportValidity();
        cf.addEventListener('input', function () { cf.setCustomValidity(''); }, { once: true });
        return false;
      }
    }
    return true;
  }
  next.addEventListener('click', function () { if (validStep(cur)) show(cur + 1, true); });
  back.addEventListener('click', function () { if (cur > 0) show(cur - 1, true); });
  form.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && e.target.tagName === 'INPUT' && cur < last) {
      e.preventDefault();
      next.click();
    }
  });
  finish.addEventListener('click', function (e) {
    for (var i = 0; i <= last; i++) {
      if (!validStep(i)) { e.preventDefault(); return; }
    }
  });
  form.elements.seerr_url.addEventListener('input', clearResult);
  form.elements.seerr_api_key.addEventListener('input', clearResult);
  test.addEventListener('click', async function () {
    if (!validStep(cur)) return;
    test.disabled = true;
    var mine = ++testSeq;
    result.className = 'wiz-ui wiz-result';
    resultText.textContent = 'Testing\u2026';
    result.hidden = false;
    var ok = false, text = 'Request failed.';
    try {
      var resp = await fetch(test.dataset.url, { method: 'POST', body: new FormData(form) });
      var data = await resp.json();
      ok = !!data.ok;
      text = data.detail || '';
    } catch (e) {}
    test.disabled = false;
    if (mine !== testSeq) return;
    result.className = 'wiz-ui wiz-result ' + (ok ? 'pass' : 'fail');
    resultText.textContent = (ok ? 'Test passed. ' : 'Test failed. ') + text;
  });
  show(0, false);
})();
</script>
"""


async def setup_get(request: web.Request) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    if store.settings.admin.is_set():
        raise web.HTTPFound("/admin/login")
    setup_token = load_or_create_setup_token(request.app["data_dir"])
    if setup_token == _SETUP_TOKEN_UNREADABLE:
        return web.Response(
            text="Setup token file is unreadable; fix its permissions and retry.",
            status=503)
    csrf = csrf_for_request(request)
    s = store.settings
    # This page is public until an Admin account exists, so a stored secret or
    # the Admin's Telegram id is never echoed into it; a note says it is kept.
    keep_note = SECRET_KEEP_NOTE
    tok_set = bool(s.telegram_bot_token)
    admin_set = bool(s.admin_telegram_id)
    key_set = bool(s.seerr_api_key)
    tok_req = "" if tok_set else " required"
    admin_req = "" if admin_set else " required"
    key_req = "" if key_set else " required"

    token_field = ""
    if setup_token:
        token_field = """
  <h2>Setup Token</h2>
  <p class="note">Paste the one-time token from the container logs:
  <code>docker logs usher | grep "setup token"</code>
  (it is also in <code>setup_token</code> in the data folder).</p>
  <label>Setup token</label>
  <input type="text" name="setup_token" required autocomplete="off">
"""

    body = _page("Setup", f"""
<h1>Set up Usher</h1>
<form id="setup-form" class="wizard" method="POST" action="{_u('/admin/setup')}">
  {_csrf_input(csrf)}
  <div class="wiz-ui wiz-progress" id="wiz-bar" role="progressbar"
       aria-label="Setup progress" aria-valuemin="1" aria-valuemax="3" aria-valuenow="1">
    <span class="wiz-seg on"></span><span class="wiz-seg"></span><span class="wiz-seg"></span>
  </div>
  <p class="wiz-ui wiz-label" id="wiz-label" aria-live="polite">Step 1 of 3: Panel account</p>
  <p class="note wiz-intro">The minimum to bring the bot online. Everything can be changed later.</p>

  <section class="wiz-step active" data-step="1" data-name="Panel account">
  <h2>Panel account</h2>
  {token_field}
  <label>Username</label>
  <input type="text" name="username" required autofocus>
  <label>Password <span class="note">min {ADMIN_PASSWORD_MIN_CHARS} characters</span></label>
  <input type="password" name="password" required minlength="{ADMIN_PASSWORD_MIN_CHARS}">
  <label>Confirm password</label>
  <input type="password" name="confirm" required minlength="{ADMIN_PASSWORD_MIN_CHARS}">
  </section>

  <section class="wiz-step" data-step="2" data-name="Telegram bot">
  <h2>Telegram bot</h2>
  <label>Telegram Bot Token <span class="note">from @BotFather</span></label>
  <input type="password" name="telegram_bot_token" autocomplete="off"{tok_req}>
  {keep_note if tok_set else ""}
  <label>Admin Telegram User ID <span class="note">DM @userinfobot</span></label>
  <input type="text" name="admin_telegram_id" inputmode="numeric" pattern="[0-9]+"{admin_req}>
  {keep_note if admin_set else ""}
  </section>

  <section class="wiz-step" data-step="3" data-name="Seerr">
  <h2>Seerr</h2>
  <label>Seerr URL</label>
  <input type="text" name="seerr_url" value="{_esc(s.seerr_url)}" placeholder="http://192.0.2.10:5056" required>
  <label>Seerr API Key</label>
  <input type="password" name="seerr_api_key" autocomplete="off"{key_req}>
  {keep_note if key_set else ""}
  </section>

  <div class="wiz-ui wiz-result" id="wiz-result" role="status" hidden>
    <span class="dot"></span><span id="wiz-result-text"></span>
  </div>
  <div class="wiz-actions">
    <button type="button" class="secondary wiz-ui" id="wiz-back" hidden>Back</button>
    <button type="button" class="secondary wiz-ui" id="wiz-test" hidden
            data-url="{_u(SETUP_TEST_SEERR_PATH)}">Test</button>
    <button type="button" class="wiz-ui wiz-primary" id="wiz-next">Save and continue</button>
    <button type="submit" class="wiz-primary" id="wiz-finish">Save &amp; Start Usher</button>
  </div>
  <div class="note">Saving restarts the container.</div>
</form>
""" + SETUP_WIZARD_JS)
    resp = web.Response(text=body, content_type="text/html")
    attach_csrf_cookie(resp, csrf, secure=request_is_secure(request))
    return resp


async def setup_post(request: web.Request) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    if store.settings.admin.is_set():
        raise web.HTTPFound("/admin/login")
    form, rejection = await _read_unauth_form(request)
    if rejection is not None:
        return rejection
    if not validate_csrf(request, _form_str(form, CSRF_FORM_FIELD)):
        audit("setup_csrf_fail", ip=client_ip(request))
        return web.Response(text="CSRF token mismatch.", status=403)
    if _form_has_non_text(form, "username", "password", "confirm",
                          "telegram_bot_token", "admin_telegram_id",
                          "seerr_url", "seerr_api_key", "setup_token"):
        return web.Response(text="Form fields must be text.", status=400)

    setup_token = load_or_create_setup_token(request.app["data_dir"])
    if setup_token == _SETUP_TOKEN_UNREADABLE:
        return web.Response(
            text="Setup token file is unreadable; fix its permissions and retry.",
            status=503)
    if setup_token:
        submitted = _form_str(form, "setup_token").strip()
        if not submitted or not safe_compare(submitted, setup_token):
            audit("setup_token_fail", ip=client_ip(request))
            body = _page("Setup", _flash(error="Invalid setup token.") +
                         f'<p><a href="{_u("/admin/setup")}">Try again</a></p>')
            return web.Response(text=body, content_type="text/html", status=403)

    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    confirm = form.get("confirm") or ""
    bot_token = (form.get("telegram_bot_token") or "").strip()
    admin_tg_raw = (form.get("admin_telegram_id") or "").strip()
    seerr_url = (form.get("seerr_url") or "").strip()
    seerr_api_key = (form.get("seerr_api_key") or "").strip()

    # A blank secret keeps the stored value (the form never shows it back).
    stored = store.settings
    if not bot_token:
        bot_token = stored.telegram_bot_token
    if not seerr_api_key:
        seerr_api_key = stored.seerr_api_key
    if not admin_tg_raw and stored.admin_telegram_id:
        admin_tg_raw = str(stored.admin_telegram_id)

    errors: list[str] = []
    if not username:
        errors.append("Username required.")
    elif len(username) > MAX_USERNAME_CHARS:
        errors.append(f"Username must be {MAX_USERNAME_CHARS} characters or fewer.")
    elif not is_utf8_encodable(username):
        errors.append("Username has characters that cannot be stored.")
    if not is_utf8_encodable(password):
        errors.append("Password has characters that cannot be stored.")
    elif len(password) < ADMIN_PASSWORD_MIN_CHARS or password != confirm:
        errors.append(f"Password must be at least {ADMIN_PASSWORD_MIN_CHARS} chars and match confirm.")
    if not bot_token:
        errors.append("Telegram bot token required.")
    elif (token_err := validate_bot_token(bot_token)):
        errors.append(token_err)
    try:
        admin_tg = int(admin_tg_raw)
        if admin_tg <= 0:
            raise ValueError
    except ValueError:
        errors.append("Admin Telegram User ID must be a positive integer.")
        admin_tg = 0
    if not seerr_url:
        errors.append("Seerr URL required.")
    elif (url_err := validate_public_url(seerr_url)):
        errors.append(f"Seerr URL: {url_err}")
    if not seerr_api_key:
        errors.append("Seerr API Key required.")

    if errors:
        body = _page("Setup", _flash(error=" ".join(errors)) + f'<p><a href="{_u("/admin/setup")}">Try again</a></p>')
        return web.Response(text=body, content_type="text/html", status=400)

    s = store.settings
    s.admin.username = username
    s.admin.password_hash = hash_password(password)
    s.telegram_bot_token = bot_token
    s.admin_telegram_id = admin_tg
    s.seerr_url = seerr_url
    s.seerr_api_key = seerr_api_key
    s.webhook_pending = True
    await store.save_async()
    clear_setup_token(request.app["data_dir"])
    audit("setup_complete", user=username, ip=client_ip(request))
    logger.info("Setup complete; admin '%s' created, bot token + seerr configured", username)

    # Tell the surrounding app (setup-only mode) that we're done -- it will exit
    # so the container restarts into configured mode.
    reload_cb: Optional[ReloadCallback] = request.app.get("on_settings_changed")
    if reload_cb:
        try:
            await reload_cb()
        except Exception as exc:
            logger.exception("on_settings_changed failed during setup", exc_info=exc)

    body = _page("Setup", f"""
<h1>Setup Complete</h1>
<p>Usher is restarting. In about 10 seconds, <a href="{_u('/admin')}">open the panel</a> and log in.</p>
""")
    return web.Response(text=body, content_type="text/html")


async def login_get(request: web.Request) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    if not store.settings.admin.is_set():
        raise web.HTTPFound("/admin/setup")
    if _current_user(request):
        raise web.HTTPFound("/admin")
    csrf = csrf_for_request(request)
    body = _page("Login", f"""
<h1>Usher Admin</h1>
<form method="POST" action="{_u('/admin/login')}">
  {_csrf_input(csrf)}
  <label>Username</label>
  <input type="text" name="username" required autofocus>
  <label>Password</label>
  <input type="password" name="password" required>
  <button type="submit">Log in</button>
</form>
""")
    resp = web.Response(text=body, content_type="text/html")
    attach_csrf_cookie(resp, csrf, secure=request_is_secure(request))
    return resp


async def login_post(request: web.Request) -> web.Response:
    form, rejection = await _read_unauth_form(request)
    if rejection is not None:
        return rejection
    if not validate_csrf(request, _form_str(form, CSRF_FORM_FIELD)):
        audit("login_csrf_fail", ip=client_ip(request))
        return web.Response(text="CSRF token mismatch.", status=403)
    async with request.app["login_lock"]:
        return await _login_attempt(request, form)


async def _login_attempt(request: web.Request, form) -> web.Response:
    store: SettingsStore = request.app["settings_store"]

    ip = client_ip(request)
    # Throttles key IPv6 by its /64; audit lines keep the full address.
    tip = throttle_address(ip)
    username = _form_str(form, "username").strip()
    password = _form_str(form, "password")

    def _locked_response(locked: float) -> web.Response:
        body = _page("Login", _flash(
            error=f"Too many failed attempts. Try again in {int(locked)}s."
        ) + f'<p><a href="{_u("/admin/login")}">Back</a></p>')
        return web.Response(text=body, content_type="text/html", status=429,
                            headers={"Retry-After": str(int(locked))})

    admin = store.settings.admin
    # Read together, before any await: the verified hash and the version the
    # cookies carry must belong to the same password.
    stored_hash = admin.password_hash
    stored_version = admin.password_version
    secret = request.app["session_secret"]
    # A valid known-device cookie (set on an earlier successful login for
    # this admin username and password_version) moves the attempt from the
    # address-keyed limits to a per-device lockout, so a flood from other
    # clients sharing the peer address (a reverse proxy without
    # Trusted Proxies, CGNAT) cannot lock that browser out. An invalid,
    # expired or mismatched cookie counts as absent.
    device_id = (_verify_device_cookie(
        secret, request.cookies.get(DEVICE_COOKIE),
        admin.username, stored_version) if admin.is_set() else None)

    # An over-long or unencodable username, or an unencodable password, is a
    # failed login that never reaches the per-(ip, username) map or PBKDF2.
    # The length cap spares the stored admin username itself: one saved
    # before the cap existed must still be able to log in.
    bad_input = ((len(username) > MAX_USERNAME_CHARS
                  and not (admin.is_set() and username == admin.username))
                 or _form_has_non_text(form, "username", "password")
                 or not is_utf8_encodable(username)
                 or not is_utf8_encodable(password))

    throttle_key = None
    if device_id is not None:
        dev_locked = _device_throttle.is_locked(device_id)
        if dev_locked is not None:
            audit("login_throttled_device", ip=ip, seconds_left=int(dev_locked))
            return _locked_response(dev_locked)
    else:
        # Global gate first: past the cap every login without a known-device
        # cookie waits, whatever its address.
        glob_locked = _global_throttle.is_locked(_GLOBAL_KEY)
        if glob_locked is not None:
            audit("login_throttled_global", ip=ip,
                  seconds_left=int(glob_locked))
            return _locked_response(glob_locked)
        # Per-IP aggregate gate next, before any password hashing: a
        # username-rotating flood would otherwise dodge the per-(ip,username)
        # lockout and drive unbounded PBKDF2 work on the event loop. Every
        # username goes through it, so there is no username oracle.
        ip_locked = _ip_throttle.is_locked(tip)
        if ip_locked is not None:
            audit("login_throttled_ip", ip=ip, seconds_left=int(ip_locked))
            return _locked_response(ip_locked)

        # Then the tighter per-(ip, username) lockout.
        throttle_key = None if bad_input else f"{tip}|{username.lower()}"
        locked = (_throttle.is_locked(throttle_key)
                  if throttle_key is not None else None)
        if locked is not None:
            audit("login_throttled", user=username or "-", ip=ip,
                  seconds_left=int(locked))
            return _locked_response(locked)

    username_ok = (not bad_input and admin.is_set()
                   and username == admin.username)
    # Constant-work verification: run PBKDF2 even on a wrong username so
    # response timing can't enumerate the admin username. Off the event loop
    # (600k iterations) so it can't stall the webhook receiver / bot HTTP.
    stored = stored_hash if username_ok else _TIMING_EQUALIZER_HASH
    password_ok = (False if bad_input else
                   await asyncio.to_thread(verify_password, password, stored))
    if not (username_ok and password_ok):
        if device_id is not None:
            _device_throttle.record_failure(device_id)
        else:
            if throttle_key is not None:
                _throttle.record_failure(throttle_key)
            _ip_throttle.record_failure(tip)
            # Only an attempt that ran PBKDF2 counts toward the global cap:
            # bad input costs the server nothing, so a few addresses sending
            # it could otherwise hold every new browser at 429.
            if not bad_input:
                _global_throttle.record_failure(_GLOBAL_KEY)
        audit("login_fail", user=username or "-", ip=ip)
        body = _page("Login", _flash(error="Invalid credentials.") +
                     f'<p><a href="{_u("/admin/login")}">Try again</a></p>')
        return web.Response(text=body, content_type="text/html", status=401)

    if device_id is not None:
        _device_throttle.record_success(device_id)
    else:
        _throttle.record_success(throttle_key)
        _ip_throttle.record_success(tip)
    audit("login_success", user=username, ip=ip)

    # PBKDF2 auto-upgrade: if the stored hash uses a stale
    # iteration count, rehash with the current count and persist.
    stored_iters = iterations_of(stored_hash)
    if stored_iters and stored_iters < PBKDF2_ITERATIONS and not restart_pending():
        try:
            # PBKDF2 off the event loop, as the verify above.
            admin.password_hash = await asyncio.to_thread(hash_password, password)
            if await store.save_async():
                audit("password_rehashed",
                      user=username, ip=ip,
                      from_iters=stored_iters, to_iters=PBKDF2_ITERATIONS)
        except Exception:
            # Login itself already succeeded; rehash failure is non-fatal.
            logger.exception("PBKDF2 auto-upgrade rehash failed for %s", username)

    secure = request_is_secure(request)
    cookie = _make_session_cookie(request.app["session_secret"], username,
                                  stored_version)
    resp = web.HTTPFound("/admin")
    _set_session_cookie(resp, cookie, secure=secure)
    # Known-device marker: kept across logout (it marks the browser, not the
    # session), refreshed on every successful login. A password change retires
    # it everywhere (the password_version it carries no longer matches) except
    # in the browser that made the change, which is re-issued one.
    _set_device_cookie(resp, _make_device_cookie(
        request.app["session_secret"], username,
        stored_version, device_id), secure=secure)
    # Rotate CSRF cookie after privilege change, bound to the NEW session
    # cookie's signature so it validates on the first authenticated POST.
    new_binding = cookie.rsplit(".", 1)[-1]
    attach_csrf_cookie(
        resp, generate_csrf_token(request.app["session_secret"], new_binding),
        secure=secure)
    raise resp


async def logout(request: web.Request) -> web.Response:
    user = _current_user(request)
    form = await request.post()
    if not validate_csrf(request, form.get(CSRF_FORM_FIELD)):
        audit("logout_csrf_fail", ip=client_ip(request))
        return web.Response(text="CSRF token mismatch.", status=403)
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie and user:
        # Only revoke cookies that verified: recording arbitrary submitted
        # strings would let an unauthenticated client grow the denylist.
        _revoke_session(cookie)
    audit("logout", user=user or "-", ip=client_ip(request))
    resp = web.HTTPFound("/admin/login")
    resp.del_cookie(SESSION_COOKIE)
    raise resp


def _topic_response(
    request: web.Request,
    topic: str,
    *,
    message: str = "",
    error: str = "",
    status: int = 200,
    form=None,
    marker_target: str = "",
    csrf_token: Optional[str] = None,
    headers: Optional[dict] = None,
    languages: Optional[_LanguagesView] = None,
    people: Optional[_PeopleView] = None,
) -> web.Response:
    """Render one topic page. form is the posted form after a failed save, so
    the page keeps what the Admin typed."""
    s = request.app["settings_store"].settings
    return web.Response(
        text=_topic_page(
            topic, s, message=message, error=error,
            webhook_url=_webhook_url_from_request(request),
            marker_target=marker_target, form=form, languages=languages,
            people=people,
            csrf_token=csrf_token or csrf_for_request(request)),
        content_type="text/html", status=status, headers=headers)


async def _topic_error_async(request: web.Request, topic: str, error: str,
                             form=None, status: int = 400,
                             marker_target: str = "") -> web.Response:
    """_topic_error for a page whose render reads something first."""
    return _topic_response(
        request, topic, error=_refused_error(error, form), form=form,
        status=status,
        marker_target=marker_target,
        languages=await _languages_for(request, topic),
        people=await _people_for(request, topic))


def _topic_error(request: web.Request, topic: str, error: str, form=None,
                 status: int = 400, marker_target: str = "",
                 refused: tuple[str, ...] = ()) -> web.Response:
    """refused names the secret fields the error itself refused."""
    return _topic_response(request, topic,
                           error=_refused_error(error, form, refused),
                           form=form, status=status,
                           marker_target=marker_target)


def _refused_error(error: str, form, refused: tuple[str, ...] = ()) -> str:
    """A refused Save's error line, plus _unsaved_secrets_note's text."""
    note = _unsaved_secrets_note(form, refused) if form is not None else ""
    return f"{error} {note}" if note else error


async def admin_get(request: web.Request) -> web.Response:
    # Old tab links open the page that now holds the tab's form.
    old_page = OLD_TAB_PAGES.get(request.query.get("tab", ""))
    if old_page:
        raise web.HTTPFound(f"/admin/{old_page}")
    store: SettingsStore = request.app["settings_store"]
    csrf = csrf_for_request(request)
    resp = web.Response(
        text=_overview_page(store.settings, csrf_token=csrf),
        content_type="text/html")
    attach_csrf_cookie(resp, csrf, secure=request_is_secure(request))
    return resp


def _make_topic_get(topic: str):
    async def topic_get(request: web.Request) -> web.Response:
        csrf = csrf_for_request(request)
        resp = _topic_response(request, topic, csrf_token=csrf,
                               languages=await _languages_for(request, topic),
                               people=await _people_for(request, topic))
        attach_csrf_cookie(resp, csrf, secure=request_is_secure(request))
        return resp
    return topic_get


async def _test_saved(store: SettingsStore, key: str):
    """Test a connection with the values now in the settings and remember the
    result (in memory: the caller's save writes it). None, and nothing run,
    for a connection that is not set up: it is never Tested, and a result
    left from before it was cleared is dropped."""
    s = store.settings
    url, secret = _connection_pair(s, key)
    if not (url and secret):
        s.test_results = {k: v for k, v in s.test_results.items() if k != key}
        return None
    ok, detail = await _ping_connection(key, url, secret)
    await _record_test(store, key, url, secret, ok, detail, persist=False)
    return ok, detail


# A connection's name and the label of its address field on its page.
_CONN_URL_LABELS = {
    "seerr": ("Seerr", "Seerr URL"),
    "plex": ("Plex", "Plex server address"),
    "radarr": ("Radarr", "Radarr URL"),
    "sonarr": ("Sonarr", "Sonarr URL"),
    "bazarr": ("Bazarr", "Bazarr URL"),
    "tautulli": ("Tautulli", "Tautulli URL"),
    "sabnzbd": ("SABnzbd", "SABnzbd URL"),
}


def _not_set_up_saved(key: str) -> str:
    """The text a Save adds when connection key is left Not set up."""
    if key == "telegram":
        return ("Not set up: the Telegram connection needs a Bot Token, "
                "so nothing was Tested.")
    name, url_label = _CONN_URL_LABELS[key]
    key_label = _SECRET_LABELS[_CONN_FIELDS[key][1]]
    return (f"Not set up: the {name} connection needs both a {url_label} "
            f"and a {key_label}, so nothing was Tested.")


async def _save_and_render(
    request: web.Request,
    *,
    topic: str,
    success_msg: str = "Saved.",
    error: str = "",
    skip_hot_reload: bool = False,
    test_key: str = "",
    restart_note: str = "",
    marker_target: str = "",
) -> web.Response:
    """Common epilogue: persist, trigger hot reload, render the topic page.
    test_key names a connection to Test with what was just set and remember
    the result of, in the same write. restart_note says the save restarts
    Usher, after the success line or the Test's failure."""
    store: SettingsStore = request.app["settings_store"]
    if restart_note:
        success_msg = f"{success_msg} {restart_note}"
    if test_key:
        outcome = await _test_saved(store, test_key)
        if outcome is None:
            success_msg = f"{success_msg} {_not_set_up_saved(test_key)}"
        else:
            ok, detail = outcome
            if ok:
                success_msg = f"{success_msg} Test passed."
            else:
                failure = f"Saved, but the Test failed: {detail}"
                # The error replaces the success line, so the restart is
                # said here too.
                if restart_note:
                    failure = f"{failure.rstrip('.')}. {restart_note}"
                error = f"{error} {failure}" if error else failure
    if not await store.save_async():
        # A restore froze saves between the restart-pending check and now:
        # nothing was written, so say so, and do not hot-reload values that
        # were never saved.
        return web.Response(text=SAVE_SKIPPED_MSG, status=503)
    msg = success_msg
    err = error
    if not skip_hot_reload:
        reload_cb: Optional[ReloadCallback] = request.app.get("on_settings_changed")
        if reload_cb:
            try:
                await reload_cb()
            except Exception as exc:
                logger.exception("Hot reload failed")
                reload_err = (f"Saved, but hot reload failed: {exc}. "
                              "Restart the container.")
                err = f"{err} {reload_err}" if err else reload_err
    csrf = csrf_for_request(request)
    resp = _topic_response(request, topic, message=msg, error=err,
                           csrf_token=csrf, marker_target=marker_target,
                           languages=await _languages_for(request, topic),
                           people=await _people_for(request, topic))
    attach_csrf_cookie(resp, csrf, secure=request_is_secure(request))
    return resp


def _csrf_check_or_403(request: web.Request, form) -> Optional[web.Response]:
    """Reusable CSRF gate for admin POST handlers. Returns the rejection
    response (caller should `return` it) or None to proceed."""
    if not validate_csrf(request, form.get(CSRF_FORM_FIELD)):
        audit("admin_csrf_fail", user=_current_user(request) or "-",
              ip=client_ip(request), path=request.path)
        return web.Response(text="CSRF token mismatch.", status=403)
    return None


def _whole_number(form, s: Settings, name: str, label: str,
                  low: int, high: Optional[int]):
    """(value, error). A field that was not sent keeps its saved value."""
    if form.get(name) is None:
        return getattr(s, name), ""
    return whole_number_in_range(form.get(name), label, low, high)


async def telegram_post(request: web.Request) -> web.Response:
    """The Telegram bot page: the only page whose save can restart Usher."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    _orig_token = s.telegram_bot_token
    _orig_admin = s.admin_telegram_id
    token = _form_secret(form, "telegram_bot_token", s.telegram_bot_token)
    admin_tg_raw = (form.get("admin_telegram_id") or "").strip()
    token_err = validate_bot_token(token) if token else None
    if token_err:
        return _topic_error(request, "telegram", token_err, form,
                            refused=("telegram_bot_token",))
    if not token:
        return _topic_error(request, "telegram", "Bot token is required.", form)
    try:
        admin_tg = int(admin_tg_raw)
        if admin_tg <= 0:
            raise ValueError
    except ValueError:
        return _topic_error(
            request, "telegram",
            "Admin Telegram User ID must be a positive integer.", form)
    public_url = (form.get("usher_public_url") or "").strip()
    url_err = validate_public_url(public_url)
    if url_err:
        return _topic_error(request, "telegram",
                            f"Usher Admin UI URL: {url_err}", form)
    s.telegram_bot_token = token
    s.admin_telegram_id = admin_tg
    s.usher_public_url = public_url
    restart_needed = (token != _orig_token) or (admin_tg != _orig_admin)
    return await _save_and_render(
        request, topic="telegram",
        restart_note=("Container restarting in ~2s to apply the new Telegram identity."
                      if restart_needed else ""),
        # Before the write, like every connection's save: the result goes
        # into the same write, so a restart that follows already has it.
        test_key="telegram",
    )


async def messages_post(request: web.Request) -> web.Response:
    """Messages to Users: the notification switches, the Digest and Coming
    soon switches and the three schedule slots."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    hours = {}
    for name, label in _DIGEST_HOURS:
        hours[name], err = _whole_number(form, s, name, label, 0, 23)
        if err:
            return _topic_error(request, "messages", err, form)
    day, err = _whole_number(form, s, "weekly_day", "Weekly day", 0, 6)
    if err:
        return _topic_error(request, "messages", err, form)
    when = form.get("monthly_when")
    if when is None:
        when = s.monthly_when
    elif when not in MONTHLY_WHEN:
        return _topic_error(request, "messages",
                            "Monthly day must be Start, Middle or End.", form)
    zone = str(form.get("time_zone") or "").strip()
    if zone:
        zone = canonical_zone(zone) or ""
        if not zone:
            return _topic_error(request, "messages",
                                "Pick a time zone from the list.", form)
    for name, value in hours.items():
        setattr(s, name, value)
    s.weekly_day, s.monthly_when = day, when
    s.time_zone = zone
    for flag in _DIGEST_FLAGS:
        setattr(s, flag, form.get(flag) is not None)
    for flag in _NOTIFY_FLAGS:
        setattr(s, flag, form.get(flag) is not None)
    return await _save_and_render(request, topic="messages")


async def alarms_post(request: web.Request) -> web.Response:
    """Alarms: every alarm switch and the low disk limits."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    values = {}
    for name in ("low_disk_percent", "low_disk_gb"):
        label, low, top = WHOLE_NUMBER_LIMITS[name]
        values[name], err = _whole_number(form, s, name, label, low, top)
        if err:
            return _topic_error(request, "alarms", err, form)
    s.low_disk_percent = values["low_disk_percent"]
    s.low_disk_gb = values["low_disk_gb"]
    for flag in _ALARM_FLAGS:
        setattr(s, flag, form.get(flag) is not None)
    return await _save_and_render(request, topic="alarms")


async def retries_post(request: web.Request) -> web.Response:
    """Failed requests: automatic retry on or off and the number of tries."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    label, low, top = WHOLE_NUMBER_LIMITS["auto_retry_tries"]
    tries, err = _whole_number(form, s, "auto_retry_tries", label, low, top)
    if err:
        return _topic_error(request, "retries", err, form)
    s.auto_retry_tries = tries
    s.auto_retry_failed = form.get("auto_retry_failed") is not None
    return await _save_and_render(request, topic="retries")


async def seerr_post(request: web.Request) -> web.Response:
    """The Seerr page: the connection plus the webhook secret, one Save."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    # Same validation as usher_public_url (one field class had two
    # behaviors); non-empty URLs must parse, empty stays allowed where the
    # field is optional.
    for field_name, label in (("seerr_url", "Seerr URL"),
                              ("seerr_public_url", "Seerr Public URL")):
        value = (form.get(field_name) or "").strip()
        url_err = validate_public_url(value) if value else None
        if url_err:
            return _topic_error(request, "seerr", f"{label}: {url_err}", form)
    secret = _form_secret(form, "webhook_secret", s.webhook_secret)
    if not secret:
        return _topic_error(request, "seerr",
                            "Webhook secret cannot be empty.", form)
    s.seerr_url = (form.get("seerr_url") or "").strip()
    s.seerr_api_key = _form_secret(form, "seerr_api_key", s.seerr_api_key)
    s.seerr_public_url = (form.get("seerr_public_url") or "").strip()
    s.webhook_secret = secret
    s.webhook_pending = False
    return await _save_and_render(request, topic="seerr", test_key="seerr")


async def _arr_post(request: web.Request, key: str, label: str) -> web.Response:
    """Save one of the Radarr or Sonarr pages: its URL and API key only."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    url = (form.get(f"{key}_url") or "").strip()
    url_err = validate_public_url(url) if url else None
    if url_err:
        return _topic_error(request, key, f"{label} URL: {url_err}", form)
    setattr(s, f"{key}_url", url)
    setattr(s, f"{key}_api_key", _form_secret(
        form, f"{key}_api_key", getattr(s, f"{key}_api_key"), clearable=True))
    return await _save_and_render(request, topic=key, test_key=key)


async def radarr_post(request: web.Request) -> web.Response:
    return await _arr_post(request, "radarr", "Radarr")


async def sonarr_post(request: web.Request) -> web.Response:
    return await _arr_post(request, "sonarr", "Sonarr")


_, _, BAZARR_SEARCHES_MAX = WHOLE_NUMBER_LIMITS["bazarr_searches_per_pass"]


async def bazarr_post(request: web.Request) -> web.Response:
    """The Bazarr page: its URL and key, whether to fetch subtitles for
    tracked titles, and the searches-per-pass cap."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    url = (form.get("bazarr_url") or "").strip()
    url_err = validate_public_url(url) if url else None
    if url_err:
        return await _topic_error_async(
            request, "bazarr", f"Bazarr URL: {url_err}", form)
    label, low, top = WHOLE_NUMBER_LIMITS["bazarr_searches_per_pass"]
    searches, err = _whole_number(form, s, "bazarr_searches_per_pass",
                                  label, low, top)
    if err:
        return await _topic_error_async(request, "bazarr", err, form)
    s.bazarr_url = url
    s.bazarr_api_key = _form_secret(
        form, "bazarr_api_key", s.bazarr_api_key, clearable=True)
    s.bazarr_fetch_subtitles = form.get("bazarr_fetch_subtitles") is not None
    s.bazarr_searches_per_pass = searches
    return await _save_and_render(request, topic="bazarr", test_key="bazarr")


def _bazarr_client(s: Settings) -> Optional[BazarrClient]:
    """A client for the saved Bazarr connection, or None when it is not set
    up."""
    return (_make_client("bazarr", s.bazarr_url, s.bazarr_api_key)
            if s.bazarr_url and s.bazarr_api_key else None)


def _usable_code(code: object) -> bool:
    """True for a language code the Subtitles card can carry (the same
    pattern its buttons and route use)."""
    return (isinstance(code, str)
            and re.fullmatch(SUBTITLE_CODE_PATTERN, code) is not None)


def _language_pairs(rows: list, enabled: bool) -> list[tuple[str, str]]:
    """[(code2, name)] of the rows with this `enabled` state and a usable
    code2, sorted by name."""
    out = []
    for row in rows:
        if not isinstance(row, dict) or bool(row.get("enabled")) != enabled:
            continue
        code = row.get("code2")
        if _usable_code(code):
            out.append((code, str(row.get("name") or code)))
    return sorted(out, key=lambda item: item[1].lower())


async def _read_languages(client: BazarrClient) -> list:
    """Bazarr's language rows, read within BAZARR_LANGUAGES_DEADLINE_S
    (raises asyncio.TimeoutError past it, or the client's own error)."""
    return await asyncio.wait_for(
        client.get_languages(), BAZARR_LANGUAGES_DEADLINE_S)


async def _chosen_for(request: web.Request) -> Optional[list[str]]:
    """The Subtitle languages Users have (their picks, and Default for users
    for each User who has not tapped a language or None on their card), read from the panel's user
    store, for the Bazarr page and its language changes. None when they cannot
    be read (no user store, or the read fails): callers then treat every
    language as possibly in use."""
    store = request.app.get("user_store")
    if store is None:
        return None
    try:
        default = request.app["settings_store"].settings.bazarr_default_language
        return list(await store.list_chosen_subtitle_languages(default))
    except Exception as exc:
        logger.warning("Bazarr languages: could not read chosen languages "
                       "(%s)", type(exc).__name__)
        return None


async def _people_for(request: web.Request,
                      topic: str) -> Optional[_PeopleView]:
    """The Linked users the Auto-fix page lists (None for any other page),
    read from the same store the bot's picker reads. A read that fails gives
    a `problem` line, never an error: the rest of the page still works."""
    if topic != "autofix":
        return None
    store = request.app.get("user_store")
    if store is None:
        return _PeopleView(problem="Could not read the Linked users.")
    try:
        return _PeopleView(users=list(await store.list_linked_users()))
    except Exception as exc:
        logger.warning("Auto-fix list: could not read Linked users (%s)",
                       type(exc).__name__)
        return _PeopleView(problem="Could not read the Linked users.")


async def _languages_for(request: web.Request,
                         topic: str) -> Optional[_LanguagesView]:
    """What the Bazarr page's Subtitle languages section shows (None for any
    other page). A Bazarr that is not set up or does not answer gives a
    `problem` line, never an error: the rest of the page still works."""
    if topic != "bazarr":
        return None
    s = request.app["settings_store"].settings
    client = _bazarr_client(s)
    if client is None:
        return _LanguagesView(problem="Connect Bazarr above to manage its "
                                      "subtitle languages here.")
    try:
        rows = await _read_languages(client)
    except Exception as exc:
        logger.warning("Bazarr languages: could not read (%s)",
                       type(exc).__name__)
        return _LanguagesView(
            problem="Could not read Bazarr's languages: "
                    + ("it did not answer in time."
                       if isinstance(exc, asyncio.TimeoutError)
                       else user_friendly_message(exc, admin=True)))
    finally:
        await client.close()
    chosen = await _chosen_for(request)
    return _LanguagesView(
        enabled=_language_pairs(rows, True),
        available=_language_pairs(rows, False),
        chosen=None if chosen is None else frozenset(chosen),
        always=tuple(s.bazarr_always_get), default=s.bazarr_default_language)


class _LanguageChange(NamedTuple):
    """The outcome of deciding one language change: the whole list to send
    (`wanted`) with the language's `name` and a `verb` for the message, or a
    `refusal` text with its HTTP `status` (and nothing to send)."""
    wanted: list[str]
    name: str
    verb: str
    refusal: str = ""
    status: int = 400


def _decide_language_change(rows: list[dict], chosen: Optional[list[str]],
                            action: object, code: object,
                            kept: tuple[str, ...] = ()) -> _LanguageChange:
    """Decide one change to Bazarr's enabled languages from its language
    `rows`, the codes Users `chose` (None when that cannot be checked), the
    `action` ("add" or "disable"), the language `code` and the `kept` codes
    (the Admin's Always get and Default for users, which stay enabled too).
    Bazarr's save
    replaces the whole enabled list, so `wanted` holds every enabled language
    with this one added or dropped. A change that would switch off a language
    Usher cannot list (no usable code2) is refused instead."""
    def refused(text: str, status: int = 400) -> _LanguageChange:
        return _LanguageChange([], "", "", text, status)

    if any(isinstance(row, dict) and row.get("enabled")
           and not _usable_code(row.get("code2")) for row in rows):
        return refused("Bazarr has an enabled language Usher cannot list, so "
                       "nothing was changed.")
    enabled = dict(_language_pairs(rows, True))
    available = dict(_language_pairs(rows, False))
    if action == "add":
        if code not in available:
            return refused("Bazarr has no such language to enable.")
        return _LanguageChange([*enabled, code], available[code], "Enabled")
    if action == "disable":
        if code not in enabled:
            return refused("That language is not enabled.")
        if chosen is None:
            return refused("Could not check which languages Users chose, so "
                           "nothing was disabled.", 503)
        if code in chosen:
            return refused(f"{enabled[code]} is chosen by a User, so it "
                           "stays enabled.")
        if code in kept:
            return refused(f"{enabled[code]} is set as Always get or "
                           "Default for users, so it stays enabled.")
        wanted = [c for c in enabled if c != code]
        if not wanted:
            return refused("Bazarr needs at least one enabled language.")
        return _LanguageChange(wanted, enabled[code], "Disabled")
    return refused("Unknown action.")


async def bazarr_languages_post(request: web.Request) -> web.Response:
    """Enable a language Bazarr knows, or disable one no User chose. Bazarr's
    save replaces its whole enabled list, so the list is read fresh, changed
    by this one code and sent whole; no other Bazarr setting is sent. Changes
    through this route run one at a time (a second Admin tab included); one
    that cannot get its turn within BAZARR_LANGUAGES_DEADLINE_S is refused as
    busy.
    Usher sends the whole list it read, so a change made in Bazarr's own UI
    in between is overwritten if Bazarr applies the list as given."""
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp

    async def refuse(text: str, status: int = 400) -> web.Response:
        return await _topic_error_async(request, "bazarr", text,
                                        status=status,
                                        marker_target=_LANGUAGES_TARGET)

    action, code = form.get("action"), form.get("code")
    if action not in ("add", "disable"):
        return await refuse("Unknown action.")
    if not code:
        return await refuse("Choose a language first.")
    s = request.app["settings_store"].settings
    client = _bazarr_client(s)
    if client is None:
        return await refuse("Connect Bazarr first.")
    try:
        async with settings_write_lock_within(BAZARR_LANGUAGES_DEADLINE_S):
            try:
                rows = await _read_languages(client)
            except Exception as exc:
                logger.warning("Bazarr languages: could not read before a "
                               "change (%s)", type(exc).__name__)
                return await refuse("Could not read Bazarr's languages: "
                                    + user_friendly_message(exc, admin=True),
                                    502)
            chosen = (await _chosen_for(request) if action == "disable"
                      else [])
            change = _decide_language_change(
                rows, chosen, action, code,
                (*s.bazarr_always_get, s.bazarr_default_language))
            if change.refusal:
                return await refuse(change.refusal, change.status)
            try:
                await asyncio.wait_for(
                    client.set_enabled_languages(change.wanted),
                    BAZARR_LANGUAGES_DEADLINE_S)
            except Exception as exc:
                logger.warning("Bazarr languages: the write failed (%s)",
                               type(exc).__name__)
                return await refuse(
                    "Bazarr did not answer in time. The list below shows "
                    "what it has now." if isinstance(exc, asyncio.TimeoutError)
                    else "Bazarr did not accept the change, or could not be "
                         "reached: " + user_friendly_message(exc, admin=True),
                    502)
    except SettingsBusy:
        return await refuse("Subtitle settings are being updated. Try again "
                            "in a moment.", 503)
    finally:
        await client.close()
    audit("bazarr_language_" + action, user=_current_user(request) or "-",
          ip=client_ip(request), code=code)
    csrf = csrf_for_request(request)
    resp = _topic_response(
        request, "bazarr", message=f"{change.verb} {change.name}.",
        marker_target=_LANGUAGES_TARGET, csrf_token=csrf,
        languages=await _languages_for(request, "bazarr"))
    attach_csrf_cookie(resp, csrf, secure=request_is_secure(request))
    return resp


class _DefaultsChange(NamedTuple):
    """The outcome of deciding the Always get and Default for users save:
    the codes to store, or a `refusal` text."""
    always: list[str]
    default: str
    refusal: str = ""


def _decide_defaults(rows: list[dict], always: list[str], default: object,
                     saved_always: list[str],
                     saved_default: str) -> _DefaultsChange:
    """Decide the save of Always get (`always`, the submitted codes) and
    Default for users (`default`, "" for none) from Bazarr's language `rows`.
    A code must be enabled in Bazarr or already saved (so a language Bazarr
    has since switched off can still be kept or cleared); anything else is
    refused. Always get keeps Bazarr's name order and holds each code once."""
    enabled = dict(_language_pairs(rows, True))
    allowed = set(enabled) | set(saved_always) | (
        {saved_default} if saved_default else set())
    if not isinstance(default, str):
        return _DefaultsChange([], "", "Unknown default language.")
    for code in [*always, *([default] if default else [])]:
        if not _usable_code(code) or code not in allowed:
            return _DefaultsChange([], "", "Bazarr has no such language "
                                           "enabled.")
    ordered = [c for c in [*enabled, *saved_always] if c in always]
    return _DefaultsChange(list(dict.fromkeys(ordered)), default)


async def bazarr_defaults_post(request: web.Request) -> web.Response:
    """Save Always get and Default for users. Needs Bazarr to answer, to check
    the codes against the languages it has enabled; with it unreachable the
    save is refused and the rest of the page is untouched."""
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp

    async def refuse(text: str, status: int = 400) -> web.Response:
        return await _topic_error_async(request, "bazarr", text,
                                        status=status,
                                        marker_target=_DEFAULTS_TARGET)

    store: SettingsStore = request.app["settings_store"]
    s = store.settings
    client = _bazarr_client(s)
    if client is None:
        return await refuse("Connect Bazarr first.")
    try:
        rows = await _read_languages(client)
    except Exception as exc:
        logger.warning("Bazarr defaults: could not read the languages (%s)",
                       type(exc).__name__)
        return await refuse("Could not read Bazarr's languages: "
                            + user_friendly_message(exc, admin=True), 502)
    finally:
        await client.close()
    change = _decide_defaults(
        rows, [str(v) for v in form.getall("always", [])],
        form.get("default") or "", s.bazarr_always_get,
        s.bazarr_default_language)
    if change.refusal:
        return await refuse(change.refusal)
    s.bazarr_always_get = change.always
    s.bazarr_default_language = change.default
    audit("bazarr_defaults", user=_current_user(request) or "-",
          ip=client_ip(request), always=",".join(change.always),
          default=change.default)
    return await _save_and_render(request, topic="bazarr",
                                  marker_target=_DEFAULTS_TARGET)


async def autofix_post(request: web.Request) -> web.Response:
    """The Auto-fix page: who can use it, the daily limit and repeats."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    unlimited = form.get("daily_autofix_unlimited") is not None
    limit_raw = (form.get("daily_autofix_limit") or "").strip()
    label, low, top = WHOLE_NUMBER_LIMITS["daily_autofix_limit"]
    limit, err = whole_number_in_range(limit_raw, label, low, top)
    if err:
        # When unlimited, the numeric box is readonly and just being retained;
        # a missing/odd value shouldn't block the save -- keep the prior limit
        # (or the default) so it's there if unlimited is turned back off.
        if unlimited:
            limit = s.daily_autofix_limit or DEFAULT_DAILY_AUTOFIX_LIMIT
        else:
            return await _topic_error_async(request, "autofix", err, form)
    # Only the people the page showed can be taken off. A name is added only
    # when it is a Linked user. When the Linked users cannot be read, the list
    # is left as it was.
    people = await _people_for(request, "autofix")
    if not people.problem:
        linked = {tg for tg, _seerr, _name in people.users
                  if tg != s.admin_telegram_id}
        shown = set(_posted_ints(form, "autofix_shown")) - {s.admin_telegram_id}
        picked = _posted_ints(form, "autofix_ids")
        kept = [i for i in s.allowed_autofix_telegram_ids
                if i not in shown or i in picked]
        s.allowed_autofix_telegram_ids = kept + [
            i for i in dict.fromkeys(picked) if i in linked and i not in kept]
    s.autofix_allow_all = form.get("autofix_allow_all") is not None
    s.autofix_add_new_linked = form.get("autofix_add_new_linked") is not None
    s.daily_autofix_unlimited = unlimited
    s.autofix_blocklist_on_repeat = (
        form.get("autofix_blocklist_on_repeat") is not None)
    s.daily_autofix_limit = limit
    return await _save_and_render(request, topic="autofix")


async def tickets_post(request: web.Request) -> web.Response:
    """The Tickets page: follow-ups on or off, the delay, the auto-close age
    and the reminder text."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    # Follow-up ages: a field not sent keeps the saved value.
    ages: dict[str, int] = {}
    for name in ("followup_delay_days", "autoclose_days"):
        label, low, top = WHOLE_NUMBER_LIMITS[name]
        ages[name], err = _whole_number(form, s, name, label, low, top)
        if err:
            return _topic_error(request, "tickets", err, form)
    err = ticket_ages_error(ages["followup_delay_days"], ages["autoclose_days"])
    if err:
        return _topic_error(request, "tickets", err, form)
    # The reminder text: a field not sent keeps the saved text, an empty one
    # means the default.
    if form.get("followup_reminder_text") is not None:
        text = reminder_text_or_default(
            str(form.get("followup_reminder_text")).replace("\r\n", "\n"))
        if len(text) > FOLLOWUP_REMINDER_MAX:
            return _topic_error(
                request, "tickets",
                f"Reminder text must be {FOLLOWUP_REMINDER_MAX} characters "
                "or fewer.", form)
        s.followup_reminder_text = text
    s.followup_delay_days = ages["followup_delay_days"]
    s.autoclose_days = ages["autoclose_days"]
    s.ticket_followups_enabled = form.get("ticket_followups_enabled") is not None
    return await _save_and_render(request, topic="tickets")


async def tautulli_post(request: web.Request) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    value = (form.get("tautulli_url") or "").strip()
    url_err = validate_public_url(value) if value else None
    if url_err:
        return _topic_error(request, "tautulli", f"Tautulli URL: {url_err}", form)
    label, low, high = WHOLE_NUMBER_LIMITS["inactive_share_days"]
    days, days_err = whole_number_in_range(
        form.get("inactive_share_days") or "", label, low, high)
    if days_err:
        return _topic_error(request, "tautulli", days_err, form)
    s.tautulli_url = value
    s.tautulli_api_key = _form_secret(
        form, "tautulli_api_key", s.tautulli_api_key, clearable=True)
    s.inactive_share_days = days
    return await _save_and_render(request, topic="tautulli",
                                  test_key="tautulli")


async def plex_post(request: web.Request) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    value = (form.get("plex_server_url") or "").strip()
    url_err = validate_public_url(value) if value else None
    if url_err:
        return _topic_error(request, "plex",
                            f"Plex server address: {url_err}", form)
    s.plex_server_url = value
    s.plex_server_token = _form_secret(
        form, "plex_server_token", s.plex_server_token, clearable=True)
    return await _save_and_render(request, topic="plex", test_key="plex")


async def sabnzbd_post(request: web.Request) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    s = store.settings
    value = (form.get("sabnzbd_url") or "").strip()
    url_err = validate_public_url(value) if value else None
    if url_err:
        return _topic_error(request, "sabnzbd", f"SABnzbd URL: {url_err}", form)
    s.sabnzbd_url = value
    s.sabnzbd_api_key = _form_secret(
        form, "sabnzbd_api_key", s.sabnzbd_api_key, clearable=True)
    boost = (form.get("sabnzbd_boost") or "off").strip()
    s.sabnzbd_boost = boost if boost in SABNZBD_BOOST_CHOICES else "off"
    return await _save_and_render(request, topic="sabnzbd",
                                  test_key="sabnzbd")


async def trusted_proxies_post(request: web.Request) -> web.Response:
    """Trusted Proxies: the reverse proxies whose forwarded headers are
    believed. Invalid entries are refused and nothing is saved; blank is
    valid. A save applies at once to the list the request checks read."""
    store: SettingsStore = request.app["settings_store"]
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    valid, invalid = split_trusted_proxies(_form_str(form, "trusted_proxies"))
    if invalid:
        listed = ", ".join(invalid)
        return _topic_error(
            request, "password",
            f"Not a valid IP or CIDR: {listed}. Nothing was saved.",
            form, marker_target="trusted_proxies")
    store.settings.trusted_proxies = ", ".join(valid)
    # Live from memory like the other panel settings, even if the write fails.
    request.app["trusted_proxies"][:] = parse_trusted_proxies(
        store.settings.trusted_proxies)
    return await _save_and_render(request, topic="password",
                                  marker_target="trusted_proxies")


async def change_password(request: web.Request) -> web.Response:
    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    # One lock across the throttle check, the verify, the failure record and
    # the write, as login does: parallel guesses would otherwise all pass
    # is_locked before the first failure was recorded, and a right guess
    # inside a burst would change the password. It also makes the write wait
    # for a login in flight (the login holds this lock from its hash read to
    # its cookie), so no login can verify the old password and then stamp the
    # new version.
    async with request.app["login_lock"]:
        return await _change_password_attempt(request, form)


async def _change_password_attempt(request: web.Request, form) -> web.Response:
    store: SettingsStore = request.app["settings_store"]
    current = _form_str(form, "current")
    new = _form_str(form, "new")
    confirm = _form_str(form, "confirm")
    admin = store.settings.admin
    user = _current_user(request) or "-"
    session_key = (request.cookies.get(SESSION_COOKIE) or "-").rsplit(".", 1)[-1]
    locked = _password_change_throttle.is_locked(session_key)
    if locked is not None:
        return _topic_response(
            request, "password",
            error=f"Too many wrong current passwords. Try again in {int(locked)}s.",
            status=429, headers={"Retry-After": str(int(locked))})
    # PBKDF2 off the event loop, as login does: two 600k-iteration runs on
    # the loop would stall the bot and the webhook receiver.
    if not await asyncio.to_thread(verify_password, current, admin.password_hash):
        _password_change_throttle.record_failure(session_key)
        audit("password_change_fail", user=user, ip=client_ip(request))
        return _topic_error(request, "password", "Current password is incorrect.")
    if not is_utf8_encodable(new):
        return _topic_error(
            request, "password",
            "New password has characters that cannot be stored.")
    if len(new) < ADMIN_PASSWORD_MIN_CHARS or new != confirm:
        return _topic_error(
            request, "password",
            f"New password must be >= {ADMIN_PASSWORD_MIN_CHARS} chars and match confirm.")
    _password_change_throttle.record_success(session_key)
    new_hash = await asyncio.to_thread(hash_password, new)
    # A restore can land while the hash runs; saving now would
    # write the old settings back over it.
    if restart_pending():
        return _restarting_response()
    # Read before the bump: the cookie is bound to the old version.
    old_device_id = _verify_device_cookie(
        request.app["session_secret"], request.cookies.get(DEVICE_COOKIE),
        admin.username, admin.password_version)
    admin.password_hash = new_hash
    # Sign out every other session: a stolen cookie must die when the
    # admin rotates the password in response to it. The current session
    # is kept by re-issuing it at the new version below.
    admin.password_version += 1
    if not await store.save_async():
        return web.Response(text=SAVE_SKIPPED_MSG, status=503)
    audit("password_changed", user=user, ip=client_ip(request))
    # Re-issue THIS session at the new version so the admin who changed the
    # password isn't logged out mid-page. The session signature changes, so
    # the browser's CSRF cookie is no longer bound to it: mint ONE new
    # bound token and use it for both the cookie and the rendered form, or
    # the next POST on this page would 403.
    secure = request_is_secure(request)
    cookie = _make_session_cookie(request.app["session_secret"],
                                  admin.username, admin.password_version)
    new_binding = cookie.rsplit(".", 1)[-1]
    new_csrf = generate_csrf_token(request.app["session_secret"], new_binding)
    resp = _topic_response(
        request, "password",
        message="Password changed. All other sessions are signed out.",
        csrf_token=new_csrf)
    _set_session_cookie(resp, cookie, secure=secure)
    attach_csrf_cookie(resp, new_csrf, secure=secure)
    # The password_version bump also retires this browser's known-device
    # cookie; re-issue it at the new version so the browser that made the
    # change keeps its exemption. A browser without a valid cookie gets a
    # fresh device id, as at login.
    _set_device_cookie(resp, _make_device_cookie(
        request.app["session_secret"], admin.username,
        admin.password_version, old_device_id),
        secure=secure)
    return resp


async def backup_download(request: web.Request) -> web.Response:
    data_dir: Path = request.app["data_dir"]
    settings_path: Path = request.app["settings_path"]
    db_path: Path = Path(request.app["db_path"])
    enc_key_path: Path = request.app["enc_key_path"]
    store: SettingsStore = request.app["settings_store"]

    form = await request.post()
    csrf_resp = _csrf_check_or_403(request, form)
    if csrf_resp is not None:
        return csrf_resp
    def _backup_error(message: str, status: int = 400) -> web.Response:
        return _topic_error(request, "backup", message, status=status)

    passphrase = form.get("passphrase") or ""
    # Server-side gate for the unencrypted download: with an
    # empty passphrase the ZIP is a total-compromise artifact (encryption
    # key + the DB it decrypts + every API key/token), so it requires the
    # explicit acknowledgement checkbox.
    if not passphrase and not form.get("unencrypted_ok"):
        return _backup_error("Set a passphrase, or tick the box to confirm that "
                             "a backup without one holds every key and token "
                             "in plain text.")
    # A 1-character passphrase would pass the gate above while wrapping a
    # total-compromise artifact PBKDF2 can't save from a tiny keyspace.
    if passphrase and len(passphrase) < MIN_BACKUP_PASSPHRASE_CHARS:
        return _backup_error(
            f"Backup passphrase must be at least "
            f"{MIN_BACKUP_PASSPHRASE_CHARS} characters.")

    def _build_zip() -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            if settings_path.exists():
                zf.write(settings_path, "settings.json")
            if db_path.exists():
                # The store runs in WAL mode: copying the bare .sqlite file
                # misses uncheckpointed commits (recent links, pending fixes)
                # and a mid-checkpoint copy can be torn.
                # VACUUM INTO produces a complete, consistent snapshot.
                # Unique name per request: a PID-keyed name collides when two
                # backups run concurrently (first one's cleanup deletes the
                # file out from under the second's vacuum).
                snap = db_path.with_name(
                    f".backup-snapshot-{os.getpid()}-{uuid.uuid4().hex}.sqlite")
                try:
                    conn = sqlite3.connect(db_path)
                    try:
                        conn.execute("VACUUM INTO ?", (str(snap),))
                    finally:
                        conn.close()
                    zf.write(snap, "mappings.sqlite")
                finally:
                    snap.unlink(missing_ok=True)
            if enc_key_path.exists():
                zf.write(enc_key_path, "encryption.key")
        return buf.getvalue()

    try:
        # VACUUM INTO can take a while on a big DB and sqlite3 is
        # synchronous: run off the event loop so the webhook receiver and
        # bot keep servicing requests during the backup.
        raw_zip = await asyncio.to_thread(_build_zip)
    except Exception as exc:
        logger.exception("Backup build failed")
        return _backup_error(f"Backup failed: {exc}", status=500)

    if passphrase:
        # 600k-iteration PBKDF2: off the event loop like the ZIP build above.
        blob = await asyncio.to_thread(wrap, raw_zip, passphrase)
        ext = "usher-backup"
        ctype = "application/octet-stream"
    else:
        blob = raw_zip
        ext = "zip"
        ctype = "application/zip"

    ts = datetime.now(zone_for(request.app["settings_store"].settings)).strftime(
        "%Y%m%d-%H%M%S")
    audit("backup_download", user=_current_user(request) or "-",
          ip=client_ip(request), wrapped=bool(passphrase))
    return web.Response(
        body=blob,
        headers={
            "Content-Type": ctype,
            "Content-Disposition": f'attachment; filename="usher-backup-{ts}.{ext}"',
        },
    )


def _restore_error(request: web.Request, message: str, status: int = 400) -> web.Response:
    return _topic_error(request, "backup", message, status=status,
                        marker_target="restore")


async def restore_upload(request: web.Request) -> web.Response:
    lock = request.app["restore_lock"]
    # Refuse rather than wait: nothing awaits between this check and the
    # acquire, so a second Restore never queues behind the first.
    if lock.locked():
        return _restore_error(request, "A restore is already running.", status=409)
    async with lock:
        return await _restore_upload_locked(request)


async def _restore_upload_locked(request: web.Request) -> web.Response:
    data_dir: Path = request.app["data_dir"]
    settings_path: Path = request.app["settings_store"].path
    db_path: Path = Path(request.app["db_path"])
    enc_key_path: Path = request.app["enc_key_path"]

    # Multipart parsing: pull CSRF token, optional passphrase, and the file.
    reader = await request.multipart()
    csrf_form_value: Optional[str] = None
    passphrase = ""
    confirmed = False
    file_bytes: Optional[bytes] = None
    while True:
        field = await reader.next()
        if field is None:
            break
        if field.name == CSRF_FORM_FIELD:
            csrf_form_value = (await field.text()).strip()
        elif field.name == "passphrase":
            passphrase = await field.text()
        elif field.name == "confirm_restore":
            confirmed = bool((await field.text()).strip())
        elif field.name == "backup":
            # multipart()/BodyPartReader don't honor client_max_size, so cap
            # the streamed read ourselves; otherwise a multi-GB body OOMs the
            # container before validation runs.
            chunks: list[bytes] = []
            read_total = 0
            too_big = False
            while True:
                chunk = await field.read_chunk(size=64 * 1024)
                if not chunk:
                    break
                read_total += len(chunk)
                if read_total > ADMIN_UPLOAD_MAX_BYTES:
                    too_big = True
                    break
                chunks.append(chunk)
            if too_big:
                return _restore_error(
                    request,
                    f"Backup upload exceeds the "
                    f"{ADMIN_UPLOAD_MAX_BYTES // (1024 * 1024)}MB limit.",
                    status=413)
            file_bytes = b"".join(chunks)

    if not validate_csrf(request, csrf_form_value):
        audit("admin_csrf_fail", user=_current_user(request) or "-",
              ip=client_ip(request), path=request.path)
        return web.Response(text="CSRF token mismatch.", status=403)

    # Server-side confirm: the form's checkbox is required, but the warning
    # must not depend on the browser enforcing that.
    if not confirmed:
        return _restore_error(
            request, "Tick the box to confirm that Restore overwrites your "
            "current settings and data.")

    if file_bytes is None:
        return _restore_error(request, "No backup file in upload.")

    # Unwrap passphrase-protected backup if needed.
    if is_wrapped(file_bytes):
        if not passphrase:
            return _restore_error(request, "This backup is passphrase-protected. Provide the passphrase.")
        try:
            # 600k-iteration PBKDF2: off the event loop.
            file_bytes = await asyncio.to_thread(unwrap, file_bytes, passphrase)
        except ValueError as exc:
            return _restore_error(request, f"Couldn't decrypt backup: {exc}")

    # Validate ZIP structure + member integrity before touching disk.
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            names = set(zf.namelist())
            if "settings.json" not in names and "mappings.sqlite" not in names:
                raise ValueError("Backup must contain settings.json and/or mappings.sqlite")
            # The upload cap bounds compressed size only; a zip bomb can
            # deflate ~1000:1. Check declared decompressed sizes before any
            # zf.read pulls a member fully into memory.
            for info in zf.infolist():
                if info.file_size > RESTORE_MEMBER_MAX_BYTES:
                    raise ValueError(
                        f"Backup member {info.filename} decompresses to "
                        f"{info.file_size} bytes (limit "
                        f"{RESTORE_MEMBER_MAX_BYTES}).")
            if "settings.json" in names:
                # parse-check: must be valid JSON the Settings dataclass accepts.
                data = json.loads(zf.read("settings.json").decode())
                Settings.from_dict(data)
            if "encryption.key" in names:
                key_bytes = zf.read("encryption.key").strip()
                # Fernet() raises on invalid key shape (length, base64, etc).
                from cryptography.fernet import Fernet
                Fernet(key_bytes)
            if "mappings.sqlite" in names:
                sqlite_bytes = zf.read("mappings.sqlite")
                with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
                    tmp.write(sqlite_bytes)
                    tmp_path = tmp.name
                try:
                    with sqlite3.connect(tmp_path) as c:
                        row = c.execute("PRAGMA integrity_check").fetchone()
                    if not row or row[0] != "ok":
                        raise ValueError(
                            f"SQLite integrity check failed: {row[0] if row else 'unknown'}"
                        )
                finally:
                    try:
                        Path(tmp_path).unlink()
                    except OSError as exc:
                        logger.warning("Could not remove temp file %s: %s", tmp_path, exc)
    except Exception as exc:
        return _restore_error(request, f"Invalid backup: {exc}")

    # Snapshot current files before overwriting so a failed restore is recoverable.
    ts = datetime.now(zone_for(request.app["settings_store"].settings)).strftime(
        "%Y%m%d-%H%M%S")
    backup_dir = data_dir / f"pre-restore-{ts}"
    n = 1
    while backup_dir.exists():
        # Never copy over an earlier snapshot taken in the same second.
        n += 1
        backup_dir = data_dir / f"pre-restore-{ts}-{n}"
    snapshot_ok = True
    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
        for src in (settings_path, db_path, enc_key_path):
            if Path(src).exists():
                shutil.copy2(src, backup_dir / Path(src).name)
    except Exception:
        snapshot_ok = False
        logger.exception("pre-restore snapshot failed; proceeding anyway")

    # Hold the store's maintenance lock (when the bot wired one in) across
    # the DB swap: store writes run in worker threads, and one landing
    # between the rename and the WAL unlink would get its fresh WAL deleted.
    user_store = request.app.get("user_store")
    maintenance_lock = getattr(user_store, "maintenance_lock", None)
    lock_held = False
    wrote_any = False
    try:
        if maintenance_lock is not None:
            await maintenance_lock.acquire()
            lock_held = True
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            # Atomic per-file (temp + rename via fsutil): the bot keeps
            # running until the scheduled exit below, and a bare write_bytes
            # over the live files could be caught mid-write by power loss or
            # a concurrent reader. The rename swaps whole files,
            # so any in-flight reader sees old-or-new, never a torn file.
            # Default 0600 perms throughout: settings.json carries every
            # secret, and chmod=None would land them world-readable on the
            # host-mounted volume.
            if "settings.json" in names:
                # Through the store's write lock: a save thread still in
                # flight must not rename over (or after) the restored file.
                await asyncio.to_thread(
                    request.app["settings_store"].write_restored,
                    zf.read("settings.json"))
                wrote_any = True
            if "mappings.sqlite" in names:
                atomic_write_bytes(db_path, zf.read("mappings.sqlite"))
                wrote_any = True
                # Drop stale WAL/SHM sidecars: SQLite would otherwise pair
                # the restored DB with the OLD database's write-ahead log
                # and replay unrelated frames into it.
                for suffix in ("-wal", "-shm"):
                    Path(str(db_path) + suffix).unlink(missing_ok=True)
            if "encryption.key" in names:
                atomic_write_bytes(enc_key_path, zf.read("encryption.key"))
    except Exception as exc:
        if wrote_any:
            # write_restored froze later settings saves, and a swapped DB or
            # key no longer matches what the running bot holds: only a
            # restart gets back to a consistent state.
            audit("restore_partial", user=_current_user(request) or "-",
                  ip=client_ip(request), backup_dir=str(backup_dir))
            logger.error("Restore failed after writing files; restarting in 2s "
                         "(snapshot at %s, snapshot_ok=%s): %s",
                         backup_dir, snapshot_ok, exc)
            schedule_clean_exit(2.0)
            # No settings form here: the in-memory settings are the pre-restore
            # ones, and a Save from this page would write them over the
            # restored file once the restart lands. The reason and the snapshot
            # path stay in the log.
            body = _page("Restore", f"""
<h1>Restore failed partway</h1>
<p>Usher is restarting. In a few seconds, <a href="{_u('/admin')}">open the panel</a> and check the restored settings.</p>
<p class="note">Some files were already replaced. Details are in the Usher log.</p>
""")
            return web.Response(text=body, content_type="text/html", status=500)
        return _restore_error(request, f"Restore failed: {exc}", status=500)
    finally:
        # Release only if THIS handler acquired it: lock.locked() is true when
        # anyone holds it, so releasing on that condition could drop a lock a
        # concurrent store write owns (e.g. if acquire() was cancelled).
        if lock_held:
            maintenance_lock.release()

    audit("restore_complete", user=_current_user(request) or "-",
          ip=client_ip(request), backup_dir=str(backup_dir))
    logger.info("Restore complete; restarting in 2s (snapshot at %s)", backup_dir)
    schedule_clean_exit(2.0)

    snapshot_note = (
        f'<p class="note">Previous files snapshot to <code>{_esc(backup_dir)}</code>.</p>'
        if snapshot_ok else
        '<p class="note">⚠️ Pre-restore snapshot FAILED (see logs); no rollback copy was saved.</p>'
    )
    body = _page("Restore", f"""
<h1>Restore Complete</h1>
<p>Usher is restarting. In a few seconds, <a href="{_u('/admin')}">open the panel</a>.</p>
{snapshot_note}
""")
    return web.Response(text=body, content_type="text/html")


# Connection tests

def _test_json(ok: bool, detail: str, status: int = 200) -> web.Response:
    return web.json_response({"ok": ok, "detail": detail}, status=status)


async def _test_csrf_guard(request: web.Request, form) -> Optional[web.Response]:
    """CSRF gate for the JSON test endpoints. Returns a JSON 403 or None."""
    if not validate_csrf(request, form.get(CSRF_FORM_FIELD)):
        audit("admin_csrf_fail", user=_current_user(request) or "-",
              ip=client_ip(request), path=request.path)
        return _test_json(False, "CSRF token mismatch.", status=403)
    return None


async def test_telegram(request: web.Request) -> web.Response:
    """Validate the posted bot token against Telegram's getMe. Tests the
    typed (unsaved) value so you can verify before saving; a Test of the
    saved token is remembered."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    store: SettingsStore = request.app["settings_store"]
    token = _form_secret(form, "telegram_bot_token",
                         store.settings.telegram_bot_token)
    if not token:
        return _test_json(False, "No bot token provided.")
    ok, detail = await _ping_connection("telegram", TELEGRAM_API_URL, token)
    await _record_test(store, "telegram", TELEGRAM_API_URL, token, ok, detail)
    return _test_json(ok, detail)


async def _ping_telegram(url: str, token: str) -> tuple[bool, str]:
    """Telegram's getMe with this bot token. The detail never holds the
    token, even when an error quotes the address it asked."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(f"{url}/bot{token}/getMe")
        data = r.json()
        if r.status_code == 200 and data.get("ok"):
            ok = True
            detail = f"Connected as @{data['result'].get('username', '?')}"
        else:
            ok, detail = False, data.get("description") or f"HTTP {r.status_code}"
    except Exception as exc:
        ok, detail = False, user_friendly_message(exc, admin=True)
    return ok, conn_status.redact(detail, token, addresses=False)


_PING_LABEL = {"seerr": "Seerr", "radarr": "Radarr", "sonarr": "Sonarr",
               "bazarr": "Bazarr",
               "tautulli": "Tautulli", "sabnzbd": "SABnzbd"}
# Seerr, Radarr, Sonarr and Bazarr get a v in front of the version they
# return; the others print theirs as returned.
_PING_VERSION_PREFIX = {"seerr": "v", "radarr": "v", "sonarr": "v",
                        "bazarr": "v"}


# One Test's whole budget. The clients retry a failed call (10 seconds a
# phase, with backoff), which for a host that never answers adds up to about
# 40 to 45 seconds; a save waits for its Test, so the Test stops here and says the
# service did not answer.
PING_DEADLINE_S = 20.0
# Bazarr's Test reads its warnings after the ping, each read with a wait of
# its own: a slow read costs its own warning, never the PASS. The whole
# warnings step has BAZARR_WARNINGS_BACKSTOP_S more as a backstop. The daily
# check's backstop (connection_check_job.TEST_TIMEOUT_S) sits above the sum.
BAZARR_WARNINGS_DEADLINE_S = 5.0
BAZARR_WARNINGS_BACKSTOP_S = 2.0
# The longest the Bazarr page waits on the settings lock, or on one read or write of Bazarr's languages.
BAZARR_LANGUAGES_DEADLINE_S = 8.0
# The user store the Bazarr Test reads chosen languages from (set by
# attach_webui; _ping_connection takes no request, and the daily check has
# none to give it). The Bazarr page and its language changes have a request,
# so they read app["user_store"] instead (_chosen_for).
_warning_user_store = None
# The settings store beside it, for Default for users (a User who has not
# tapped a language or None on their Subtitles card has that language).
_warning_settings_store = None


async def _ping_connection(key: str, url: str, secret: str) -> tuple[bool, str]:
    """Reach one connection with this URL and key: (passed, detail line).
    The one place a Test happens, so the Test button, a save and the later
    daily check say the same thing. The detail never holds the key. Stops
    after PING_DEADLINE_S."""
    try:
        budget = PING_DEADLINE_S + (BAZARR_WARNINGS_DEADLINE_S
                                    + BAZARR_WARNINGS_BACKSTOP_S
                                    if key == "bazarr" else 0.0)
        return await asyncio.wait_for(_ping_once(key, url, secret), budget)
    except asyncio.TimeoutError:
        if key == "telegram":
            # Telegram's address is fixed: only the way out can be wrong.
            return False, (f"Telegram did not answer within "
                           f"{PING_DEADLINE_S:g} seconds. Check that Usher "
                           "can reach the internet.")
        name = "The Plex server" if key == "plex" else _PING_LABEL[key]
        return False, (f"{name} did not answer within {PING_DEADLINE_S:g} "
                       "seconds. Check it is running and the address is right.")


async def _chosen_languages() -> list[str]:
    """The Subtitle languages Users chose, for the Bazarr Test's warning (the
    one place with no request; the Bazarr page uses _chosen_for). Empty when the panel has no user store or the read fails: a warning is
    never worth failing a Test."""
    try:
        store = _warning_user_store
        if not store:
            return []
        default = ""
        if _warning_settings_store is not None:
            default = _warning_settings_store.settings.bazarr_default_language
        return await store.list_chosen_subtitle_languages(default)
    except Exception as exc:
        logger.info("Bazarr Test: could not read chosen languages (%s)",
                    type(exc).__name__)
        return []


async def _ping_once(key: str, url: str, secret: str) -> tuple[bool, str]:
    """The Test itself, with no deadline of its own (see _ping_connection)."""
    if key == "plex":
        return await _ping_plex(url, secret)
    if key == "telegram":
        return await _ping_telegram(url, secret)
    client = _make_client(key, url, secret)
    try:
        if key == "bazarr":
            # The ping keeps the whole-Test deadline; only the warnings get
            # the extra wait.
            version = await asyncio.wait_for(client.ping(), PING_DEADLINE_S)
        else:
            version = await client.ping()
        line = (f"Connected ({_PING_LABEL[key]} "
                f"{_PING_VERSION_PREFIX.get(key, '')}{version})")
        if key == "bazarr":
            # Reached and the key works: what Bazarr is missing is a warning,
            # never a FAIL.
            async def read_warnings():
                return await bazarr_warnings(
                    client, await _chosen_languages(),
                    BAZARR_WARNINGS_DEADLINE_S)

            try:
                warnings = await asyncio.wait_for(
                    read_warnings(),
                    BAZARR_WARNINGS_DEADLINE_S + BAZARR_WARNINGS_BACKSTOP_S)
            except asyncio.TimeoutError:
                warnings = ["Could not read all of Bazarr's details in time."]
            if warnings:
                line += ". Warnings: " + " ".join(warnings)
        return True, line
    except asyncio.TimeoutError:
        raise
    except Exception as exc:
        if key == "bazarr":
            return False, bazarr_failure(exc)
        return False, user_friendly_message(exc, admin=True)
    finally:
        await client.close()


def _make_client(key: str, url: str, secret: str):
    if key == "seerr":
        return SeerrClient(url, secret)
    if key == "radarr":
        return RadarrClient(url, secret)
    if key == "sonarr":
        return SonarrClient(url, secret)
    if key == "bazarr":
        return BazarrClient(url, secret)
    if key == "tautulli":
        from tautulli import TautulliClient
        return TautulliClient(url, secret)
    if key == "sabnzbd":
        from sabnzbd import SabnzbdClient
        return SabnzbdClient(url, secret)
    raise ValueError(f"no client for {key}")


async def _ping_plex(url: str, token: str) -> tuple[bool, str]:
    """Reach the Plex server and list its name and Libraries."""
    from plex_server import PlexServerClient
    client = PlexServerClient(url, token)
    try:
        name = await client.get_server_name(retries=1)
        libraries = await client.get_libraries(retries=1)
        titles = ", ".join(str(d.get("title", "")) for d in libraries
                           if d.get("title")) or "none"
        return True, (f"Connected to {name or 'the Plex server'}. "
                      f"Libraries: {titles}")
    except Exception as exc:
        return False, _plex_test_failure(exc)
    finally:
        await client.close()


async def _record_test(store: SettingsStore, key: str, url: str, secret: str,
                       ok: bool, detail: str, *, persist: bool = True,
                       source: str = "admin") -> None:
    """Remember a Test that really ran against the saved URL and key (recorded
    as run by the Admin, or by the daily check when source says so). Nothing
    is recorded for a connection with no URL or no key, nor for typed values that are not saved yet: such a Test says
    nothing about the saved settings and must not replace their result. The
    map is replaced, never changed in place, because a save may be reading it
    in a worker thread."""
    s = store.settings
    if (url, secret) != _connection_pair(s, key):
        return
    results = dict(s.test_results)
    if conn_status.record(results, key, url=url, secret=secret, ok=ok,
                          detail=detail, source=source):
        s.test_results = results
        if persist:
            await store.save_async()


async def test_seerr(request: web.Request) -> web.Response:
    """Ping Seerr with the typed (unsaved) URL + API key."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    return await _seerr_test_result(request, form, record=True)


async def _seerr_test_result(request: web.Request, form, *,
                             record: bool = False) -> web.Response:
    """The Seerr Test. record is False for the setup wizard's Test, which
    runs before any settings exist and saves nothing."""
    url = (form.get("seerr_url") or "").strip()
    store: SettingsStore = request.app["settings_store"]
    saved = store.settings
    if _reuses_stored_key_for_new_url(form, "seerr_api_key",
                                      saved.seerr_api_key, url,
                                      saved.seerr_url):
        return _test_json(False, _key_retype_message("Seerr"))
    key = _form_secret(form, "seerr_api_key", saved.seerr_api_key)
    if not url or not key:
        return _test_json(False, "Seerr URL and API key are required.")
    if (url_err := validate_public_url(url)):
        return _test_json(False, url_err)
    ok, detail = await _ping_connection("seerr", url, key)
    if record:
        await _record_test(store, "seerr", url, key, ok, detail)
    return _test_json(ok, detail)


async def setup_test_seerr(request: web.Request) -> web.Response:
    """The setup wizard's Seerr Test. Public like the setup page, so it keeps
    every setup guard: closed once an Admin exists, the same tiny-body gate,
    CSRF, and the setup token. It only pings; it saves nothing."""
    store: SettingsStore = request.app["settings_store"]
    if store.settings.admin.is_set():
        raise web.HTTPFound("/admin/login")
    form, rejection = await _read_unauth_form(request)
    if rejection is not None:
        return rejection
    if not validate_csrf(request, _form_str(form, CSRF_FORM_FIELD)):
        audit("setup_csrf_fail", ip=client_ip(request))
        return _test_json(False, "CSRF token mismatch.", status=403)
    if _form_has_non_text(form, "seerr_url", "seerr_api_key", "setup_token"):
        return _test_json(False, "Form fields must be text.", status=400)
    setup_token = load_or_create_setup_token(request.app["data_dir"])
    if setup_token == _SETUP_TOKEN_UNREADABLE:
        return _test_json(False, "Setup token file is unreadable; fix its "
                          "permissions and retry.", status=503)
    if setup_token:
        submitted = _form_str(form, "setup_token").strip()
        if not submitted or not safe_compare(submitted, setup_token):
            audit("setup_token_fail", ip=client_ip(request))
            return _test_json(False, "Invalid setup token.", status=403)
    return await _seerr_test_result(request, form)


async def _test_arr(request: web.Request, key: str,
                    label: str) -> web.Response:
    """Ping Radarr or Sonarr with the typed (unsaved) URL + API key."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    store: SettingsStore = request.app["settings_store"]
    saved = store.settings
    url = (form.get(f"{key}_url") or "").strip()
    saved_key = getattr(saved, f"{key}_api_key")
    if _reuses_stored_key_for_new_url(form, f"{key}_api_key", saved_key, url,
                                      getattr(saved, f"{key}_url")):
        return _test_json(False, _key_retype_message(label))
    api_key = _form_secret(form, f"{key}_api_key", saved_key, clearable=True)
    if not url or not api_key:
        return _test_json(False, f"{label} URL and API key are required.")
    if (url_err := validate_public_url(url)):
        return _test_json(False, url_err)
    ok, detail = await _ping_connection(key, url, api_key)
    await _record_test(store, key, url, api_key, ok, detail)
    return _test_json(ok, detail)


async def test_radarr(request: web.Request) -> web.Response:
    return await _test_arr(request, "radarr", "Radarr")


async def test_sonarr(request: web.Request) -> web.Response:
    return await _test_arr(request, "sonarr", "Sonarr")


async def test_bazarr(request: web.Request) -> web.Response:
    return await _test_arr(request, "bazarr", "Bazarr")


async def test_tautulli(request: web.Request) -> web.Response:
    """Ping Tautulli with the typed (unsaved) URL + API key."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    url = (form.get("tautulli_url") or "").strip()
    saved = request.app["settings_store"].settings
    if _reuses_stored_key_for_new_url(form, "tautulli_api_key",
                                      saved.tautulli_api_key, url,
                                      saved.tautulli_url):
        return _test_json(False, _key_retype_message("Tautulli"))
    key = _form_secret(form, "tautulli_api_key", saved.tautulli_api_key)
    if not url or not key:
        return _test_json(False, "Tautulli URL and API key are required.")
    if (url_err := validate_public_url(url)):
        return _test_json(False, url_err)
    ok, detail = await _ping_connection("tautulli", url, key)
    await _record_test(request.app["settings_store"], "tautulli", url, key,
                       ok, detail)
    return _test_json(ok, detail)


async def test_plex(request: web.Request) -> web.Response:
    """Reach the Plex server with the typed (unsaved) address + token and
    list its name and Libraries."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    url = (form.get("plex_server_url") or "").strip()
    saved = request.app["settings_store"].settings
    if _reuses_stored_key_for_new_url(form, "plex_server_token",
                                      saved.plex_server_token, url,
                                      saved.plex_server_url):
        return _test_json(False, _key_retype_message("Plex"))
    token = _form_secret(form, "plex_server_token", saved.plex_server_token)
    if not url or not token:
        return _test_json(False, "Plex server address and token are required.")
    if (url_err := validate_public_url(url)):
        return _test_json(False, url_err)
    ok, detail = await _ping_connection("plex", url, token)
    await _record_test(request.app["settings_store"], "plex", url, token,
                       ok, detail)
    return _test_json(ok, detail)


def _plex_test_failure(exc: BaseException) -> str:
    """A plain reason a Plex server Test failed."""
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return "The Plex server rejected the token."
    if status == 404:
        return ("The Plex server answered, but not at that address. Check "
                "the address and port.")
    reached = (isinstance(exc, TransientAPIError) and status is None
               ) or isinstance(exc, httpx.TransportError)
    if reached:
        return ("Could not reach the Plex server at that address. Check the "
                "address and that the server is running.")
    return user_friendly_message(exc, admin=True)


async def test_sabnzbd(request: web.Request) -> web.Response:
    """Ping SABnzbd with the typed (unsaved) URL + API key."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    url = (form.get("sabnzbd_url") or "").strip()
    saved = request.app["settings_store"].settings
    if _reuses_stored_key_for_new_url(form, "sabnzbd_api_key",
                                      saved.sabnzbd_api_key, url,
                                      saved.sabnzbd_url):
        return _test_json(False, _key_retype_message("SABnzbd"))
    key = _form_secret(form, "sabnzbd_api_key", saved.sabnzbd_api_key)
    if not url or not key:
        return _test_json(False, "SABnzbd URL and API key are required.")
    if (url_err := validate_public_url(url)):
        return _test_json(False, url_err)
    ok, detail = await _ping_connection("sabnzbd", url, key)
    await _record_test(request.app["settings_store"], "sabnzbd", url, key,
                       ok, detail)
    return _test_json(ok, detail)


async def test_webhook(request: web.Request) -> web.Response:
    """Self-POST a synthetic TEST_NOTIFICATION to the live webhook URL using
    the SAVED secret (the receiver only knows the saved value), confirming the
    receiver is reachable and the secret round-trips."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    store: SettingsStore = request.app["settings_store"]
    secret = (store.settings.webhook_secret or "").strip()
    if not secret:
        return _test_json(False, "No saved secret. Generate, Save, then Test.")
    # Self-POST to this server, never a Host-derived URL: the Host
    # header is attacker-influenceable, and this request carries the real
    # webhook secret in Authorization -- a spoofed Host exfiltrated it to an
    # arbitrary target. The receiver runs in this same process/port. Post to
    # the local address this request arrived on (never client-supplied), so
    # a WEBHOOK_BIND set to one specific address still works; loopback is
    # the fallback when the socket address is unknown.
    url = f"http://{_self_test_host(request)}:{request.app['http_port']}/webhook/seerr"
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.post(url, headers={"Authorization": secret},
                             json={"notification_type": "TEST_NOTIFICATION"})
        if r.status_code == 200:
            return _test_json(True, "Receiver accepted the test event.")
        if r.status_code == 401:
            return _test_json(False, "Receiver rejected the secret (401). Save first?")
        return _test_json(False, f"Receiver returned HTTP {r.status_code}.")
    except Exception as exc:
        return _test_json(False, user_friendly_message(exc, admin=True))


async def _ping_guarded(key: str, url: str, secret: str) -> tuple[bool, str]:
    """_ping_connection for Test all: a saved URL that is not valid fails with
    the single Test's words, and it never raises, so one broken Test cannot
    take the others' results with it."""
    if (url_err := validate_public_url(url)):
        return False, url_err
    try:
        return await _ping_connection(key, url, secret)
    except Exception as exc:
        logger.warning("Test all: %s failed: %s", key, type(exc).__name__)
        return False, f"The Test failed ({type(exc).__name__})."


async def test_all(request: web.Request) -> web.Response:
    """The overview's Test all: run the Test of every set-up connection at
    the same time, with the saved URL and key (each stops at its own
    deadline in _ping_connection), remember each result, and answer with one entry per
    connection in the overview's order. A connection with no URL or no key
    is not tested and says so."""
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    store: SettingsStore = request.app["settings_store"]
    pairs = {key: _connection_pair(store.settings, key)
             for key in conn_status.CONNECTIONS}
    # The same "set up" as the overview row (_connection_status).
    ready = [key for key, (url, secret) in pairs.items() if url and secret]
    outcomes = dict(zip(ready, await asyncio.gather(
        *(_ping_guarded(key, *pairs[key]) for key in ready))))
    before = store.settings.test_results
    for key, (ok, detail) in outcomes.items():
        await _record_test(store, key, *pairs[key], ok, detail, persist=False)
    if store.settings.test_results is not before:
        await store.save_async()
    s = store.settings
    results = []
    for key in conn_status.CONNECTIONS:
        st = _topic_status(key, s)
        # One that was not tested says what its row says, so the two agree.
        ok, detail = outcomes.get(key, (None, f"{st.text}."))
        results.append({
            "key": key, "title": TOPIC_BY_KEY[key].title, "ok": ok,
            "detail": detail, "status_html": _status_html(st),
        })
    # The banners go into the overview, so they link from its path.
    with _page_root("/admin"):
        banners_html = _failure_banners(s)
    return web.json_response({"ok": True, "results": results,
                              "banners_html": banners_html})


def _self_test_host(request: web.Request) -> str:
    """The server-side address of this connection, as a URL host."""
    sockname = None
    if request.transport is not None:
        sockname = request.transport.get_extra_info("sockname")
    host = sockname[0] if isinstance(sockname, tuple) and sockname else None
    if not host or host in ("0.0.0.0", "::"):
        return "127.0.0.1"
    return f"[{host}]" if ":" in host else host


# Seerr New-Plex-Sign-In warning

async def newplex_warning_check(request: web.Request) -> web.Response:
    """Report whether the dismissible New-Plex-Sign-In banner should show.
    Session-gated by the auth middleware. Silent on every failure path: the
    panel must render normally with Seerr down, unconfigured, or too old to
    have the setting."""
    store: SettingsStore = request.app["settings_store"]
    s = store.settings
    if not (s.seerr_url and s.seerr_api_key):
        return web.json_response({"show": False})
    try:
        client = SeerrClient(s.seerr_url, s.seerr_api_key)
    except Exception:
        logger.debug("newplex check: Seerr client unusable", exc_info=True)
        return web.json_response({"show": False})
    try:
        main = await client.get_main_settings()
    except Exception:
        logger.debug("newplex check: couldn't read Seerr main settings", exc_info=True)
        return web.json_response({"show": False})
    finally:
        await client.close()
    if restart_pending():  # the Seerr call may have outlasted a restore
        return web.Response(text=RESTARTING_MSG, status=503)
    enabled = main.get("newPlexLogin")
    if enabled is None:
        return web.json_response({"show": False})  # setting absent: unsupported build
    if not enabled:
        # Observed OFF: clear any dismissal so the warning re-arms if the
        # setting is ever flipped back on (off -> on transition semantics).
        # Deliberate state change on a GET: this endpoint is a same-origin
        # JS poll, and the only mutation RE-ARMS a warning (fail-safe
        # direction), so a forged GET can't suppress anything.
        if s.seerr_new_plex_login_ack:
            s.seerr_new_plex_login_ack = False
            await store.save_async()
        return web.json_response({"show": False})
    return web.json_response({"show": not s.seerr_new_plex_login_ack})


async def newplex_warning_dismiss(request: web.Request) -> web.Response:
    form = await request.post()
    guard = await _test_csrf_guard(request, form)
    if guard is not None:
        return guard
    store: SettingsStore = request.app["settings_store"]
    store.settings.seerr_new_plex_login_ack = True
    if not await store.save_async():
        # The save was skipped (a restore is restarting Usher): the ack is
        # not on disk, so do not keep it in memory or say it worked.
        store.settings.seerr_new_plex_login_ack = False
        return web.json_response({"ok": False, "reason": SAVE_SKIPPED_MSG},
                                 status=503)
    audit("newplex_warning_dismissed", user=_current_user(request) or "-",
          ip=client_ip(request))
    return web.json_response({"ok": True})


# Auth middleware

SETUP_TEST_SEERR_PATH = "/admin/setup/test-seerr"
SETUP_PATHS = {"/admin/setup", SETUP_TEST_SEERR_PATH}
PUBLIC_ADMIN_PATHS = SETUP_PATHS | {"/admin/login"}

# POSTs that never write settings, so they stay open during a pending restart.
_READ_ONLY_POSTS = {"/admin/logout", "/admin/backup"}
RESTARTING_MSG = "Usher is restarting. In a moment, open the panel again."
SAVE_SKIPPED_MSG = "Usher is restarting; your change was not saved."


def _restarting_response() -> web.Response:
    """The no-form page served while a restart is pending: the in-memory
    settings are stale after a restore, so no settings page or form is shown."""
    body = _page("Restarting", f"""
<h1>Usher is restarting</h1>
<p>In a moment, <a href="{_u('/admin')}">open the panel</a> again.</p>
""")
    return web.Response(text=body, content_type="text/html", status=503)


def _blocked_by_restart(request: web.Request) -> bool:
    """True when a restart is scheduled and this request would save settings
    or render the stale in-memory ones (after a restore, a save would undo it)."""
    if not restart_pending():
        return False
    path = request.path
    if path == "/admin/seerr/newplex-warning":
        return True  # GET that auto-saves
    if request.method == "GET" and (
            path == "/admin" or path.removeprefix("/admin/") in TOPIC_BY_KEY):
        return True  # the overview and the topic pages, with live forms
    return (request.method == "POST" and path not in _READ_ONLY_POSTS
            and not path.startswith("/admin/test/"))


def _relative_location(resp: web.StreamResponse, request_path: str) -> None:
    """Make a redirect's Location that starts with "/" relative to the
    request path, so the browser stays under the proxy's prefix."""
    loc = resp.headers.get("Location", "")
    if loc.startswith("/") and not loc.startswith("//"):
        resp.headers["Location"] = _root_for(request_path) + loc[1:]


@web.middleware
async def relative_urls_middleware(request: web.Request, handler):
    """Sets the page's relative root for every /admin request, and makes
    every redirect relative, raised or returned, here or in auth_middleware."""
    if not request.path.startswith("/admin"):
        return await handler(request)
    # The path as sent, not decoded: the browser counts /admin/a%2Fb as two
    # segments, and so must the way back to the root.
    path = request.rel_url.raw_path
    with _page_root(path):
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            _relative_location(exc, path)
            raise
    _relative_location(resp, path)
    return resp


@web.middleware
async def auth_middleware(request: web.Request, handler) -> web.Response:
    path = request.path
    if not path.startswith("/admin"):
        return await handler(request)

    def _no_store(resp: web.StreamResponse) -> web.StreamResponse:
        # /admin pages carry the session's CSRF token and the settings in
        # force; an intermediary or disk cache must never persist them.
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    try:
        store: SettingsStore = request.app["settings_store"]
        # First-run: force /admin/setup until admin exists
        if not store.settings.admin.is_set() and path not in SETUP_PATHS:
            raise web.HTTPFound("/admin/setup")
        if _blocked_by_restart(request) and (
                path in PUBLIC_ADMIN_PATHS or _current_user(request)):
            if path.startswith("/admin/seerr/newplex-warning"):
                # Fetched by the panel's script, which shows the text.
                return _no_store(web.Response(text=RESTARTING_MSG, status=503))
            return _no_store(_restarting_response())
        if path in PUBLIC_ADMIN_PATHS:
            return _no_store(await handler(request))
        if _current_user(request):
            return _no_store(await handler(request))
        raise web.HTTPFound("/admin/login")
    except web.HTTPException as exc:
        # Raised responses skip the return path; mark them too.
        _no_store(exc)
        raise


# Attach

def attach_webui(
    app: web.Application,
    *,
    settings_store: SettingsStore,
    session_secret: bytes,
    data_dir: Path,
    settings_path: Path,
    db_path: Path,
    on_settings_changed: Optional[ReloadCallback] = None,
    trusted_proxies: Optional[list] = None,
    http_port: int = 8765,
    user_store=None,
    enc_key_path: Optional[Path] = None,
) -> None:
    app["settings_store"] = settings_store
    app["session_secret"] = session_secret
    app["data_dir"] = data_dir
    app["settings_path"] = settings_path
    app["db_path"] = db_path
    # The key file the bot actually loads (ENCRYPTION_KEY_PATH may move it).
    app["enc_key_path"] = Path(enc_key_path) if enc_key_path else data_dir / "encryption.key"
    # UserStore (optional): restore uses its maintenance lock to serialize
    # the DB-file swap against in-flight store writes, and the Bazarr page
    # reads the languages Users chose from it.
    app["user_store"] = user_store
    global _warning_user_store, _warning_settings_store
    _warning_user_store = user_store
    _warning_settings_store = settings_store
    app["on_settings_changed"] = on_settings_changed
    # Port for the webhook self-test's self-POST URL.
    app["http_port"] = http_port
    app["login_lock"] = asyncio.Lock()
    app["restore_lock"] = asyncio.Lock()
    # Only requests from these CIDRs (the Trusted Proxies setting) may set
    # X-Forwarded-*. One list, updated in place by a save, so the change
    # applies at once without changing app state after start.
    app["trusted_proxies"] = trusted_proxies if trusted_proxies is not None else []
    app.middlewares.append(relative_urls_middleware)
    app.middlewares.append(auth_middleware)
    app.router.add_get("/admin/setup", setup_get)
    app.router.add_post("/admin/setup", setup_post)
    app.router.add_post(SETUP_TEST_SEERR_PATH, setup_test_seerr)
    app.router.add_get("/admin/login", login_get)
    app.router.add_post("/admin/login", login_post)
    app.router.add_post("/admin/logout", logout)
    app.router.add_get("/admin", admin_get)
    for topic in TOPICS:
        app.router.add_get(f"/admin/{topic.key}", _make_topic_get(topic.key))
    app.router.add_post("/admin/telegram", telegram_post)
    app.router.add_post("/admin/messages", messages_post)
    app.router.add_post("/admin/alarms", alarms_post)
    app.router.add_post("/admin/retries", retries_post)
    app.router.add_post("/admin/seerr", seerr_post)
    app.router.add_post("/admin/radarr", radarr_post)
    app.router.add_post("/admin/sonarr", sonarr_post)
    app.router.add_post("/admin/bazarr", bazarr_post)
    app.router.add_post("/admin/bazarr/languages", bazarr_languages_post)
    app.router.add_post("/admin/bazarr/defaults", bazarr_defaults_post)
    app.router.add_post("/admin/autofix", autofix_post)
    app.router.add_post("/admin/tickets", tickets_post)
    app.router.add_post("/admin/sabnzbd", sabnzbd_post)
    app.router.add_post("/admin/tautulli", tautulli_post)
    app.router.add_post("/admin/plex", plex_post)
    app.router.add_post("/admin/test/all", test_all)
    app.router.add_post("/admin/test/telegram", test_telegram)
    app.router.add_post("/admin/test/seerr", test_seerr)
    app.router.add_post("/admin/test/radarr", test_radarr)
    app.router.add_post("/admin/test/sonarr", test_sonarr)
    app.router.add_post("/admin/test/bazarr", test_bazarr)
    app.router.add_post("/admin/test/sabnzbd", test_sabnzbd)
    app.router.add_post("/admin/test/tautulli", test_tautulli)
    app.router.add_post("/admin/test/plex", test_plex)
    app.router.add_post("/admin/test/webhook", test_webhook)
    app.router.add_get("/admin/seerr/newplex-warning", newplex_warning_check)
    app.router.add_post("/admin/seerr/newplex-warning/dismiss", newplex_warning_dismiss)
    app.router.add_post("/admin/password", change_password)
    app.router.add_post("/admin/trusted-proxies", trusted_proxies_post)
    app.router.add_post("/admin/backup", backup_download)
    app.router.add_post("/admin/restore", restore_upload)
