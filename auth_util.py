"""Admin auth hardening primitives: CSRF tokens, login throttling,
first-run setup token, audit logging, and Secure-cookie detection.

Single-process in-memory state for throttle counters. Persisted state
(setup token file) lives under data_dir. Audit lines go to the
`usher.audit` logger so they can be filtered separately from
operational logs.
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import re
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Optional

from fsutil import atomic_write_text

logger = logging.getLogger("usher.auth")
audit_logger = logging.getLogger("usher.audit")

# Sliding-window failure counter. A given IP gets at most THROTTLE_MAX_FAILURES
# failed logins inside THROTTLE_WINDOW_S seconds; further attempts return 429
# until the oldest failure ages out.
THROTTLE_MAX_FAILURES = 5
THROTTLE_WINDOW_S = 300
# Per-IP aggregate cap, checked BEFORE any password hashing. Keyed on the
# source IP alone so rotating the username field can't mint fresh unlocked
# buckets and drive unbounded PBKDF2 work (a login-flood DoS + guess-reset).
# Higher than the per-(ip,username) cap so a single fat-fingering admin
# isn't blocked by it in normal use.
THROTTLE_IP_MAX_FAILURES = 20
# Global cap on failed logins from every address together, for logins without
# a valid known-device cookie. Address keys are cheap for an attacker who owns
# an IPv6 /48 or more (each /64 is a fresh bucket), so the per-address limits
# alone do not bound guessing; this one does. A browser that signed in before
# carries the cookie and is exempt (it has its own per-device lockout).
THROTTLE_GLOBAL_MAX_FAILURES = 100
# Hard cap on tracked keys: a botnet spraying unique source
# addresses must not grow the map toward OOM. Far above any legitimate
# concurrent-attacker count for a single-admin LAN app.
THROTTLE_MAX_KEYS = 4096


class LoginThrottle:
    """Per-key sliding-window failure counter (key is typically an IP).
    Bounded: empty buckets are dropped, is_locked never inserts (the old
    defaultdict minted a bucket for every key it merely checked), and the
    key count is capped with expired-then-oldest eviction. max_failures
    defaults to THROTTLE_MAX_FAILURES; pass a higher value for a coarser
    aggregate (per-IP) throttle."""

    def __init__(self, max_failures: int = THROTTLE_MAX_FAILURES) -> None:
        self._failures: dict[str, deque[float]] = {}
        self._max_failures = max_failures

    def _prune(self, key: str, now: float) -> None:
        bucket = self._failures.get(key)
        if bucket is None:
            return
        while bucket and now - bucket[0] > THROTTLE_WINDOW_S:
            bucket.popleft()
        if not bucket:
            self._failures.pop(key, None)

    def is_locked(self, key: str) -> Optional[float]:
        """Return seconds-until-unlock if locked, else None."""
        now = time.monotonic()
        self._prune(key, now)
        bucket = self._failures.get(key)
        if bucket and len(bucket) >= self._max_failures:
            return max(0.0, THROTTLE_WINDOW_S - (now - bucket[0]))
        return None

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        self._prune(key, now)
        if key not in self._failures and len(self._failures) >= THROTTLE_MAX_KEYS:
            self._evict_one(now)
        self._failures.setdefault(key, deque()).append(now)

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)

    def _evict_one(self, now: float) -> None:
        """Free a slot: sweep out expired buckets first; then evict the
        oldest NON-LOCKED bucket so a flood of filler keys can't evict a
        locked bucket and hand the attacker fresh guesses. Only if every
        bucket is locked do we drop the oldest outright."""
        for k in list(self._failures):
            self._prune(k, now)
            if len(self._failures) < THROTTLE_MAX_KEYS:
                return
        for k in list(self._failures):
            if len(self._failures[k]) < self._max_failures:
                self._failures.pop(k, None)
                return
        if self._failures:
            # Every bucket is locked: drop the one that unlocks soonest (the
            # oldest first failure), which hands the least to an attacker.
            self._failures.pop(min(self._failures,
                                   key=lambda k: self._failures[k][0]))


def safe_compare(a: str, b: str) -> bool:
    """Constant-time string compare that never raises. hmac.compare_digest
    raises TypeError on non-ASCII str, and aiohttp hands headers and cookies
    over with undecodable bytes as surrogates, so a crafted value would
    otherwise turn a rejection into a 500 with a logged traceback."""
    return hmac.compare_digest(_utf8_bytes(a), _utf8_bytes(b))


def _utf8_bytes(value: str) -> bytes:
    """Bytes for a str that may hold surrogates: surrogateescape covers
    undecodable input bytes, surrogatepass covers the lone surrogates a
    declared charset such as utf-7 can produce."""
    try:
        return value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return value.encode("utf-8", "surrogatepass")


def is_utf8_encodable(value: str) -> bool:
    """False for a str holding a lone surrogate (it cannot be hashed)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# Longest username the login and setup forms accept (after strip), and the
# longest one an audit line carries.
MAX_USERNAME_CHARS = 128


# --- CSRF tokens ---

CSRF_COOKIE = "usher_csrf"
CSRF_FORM_FIELD = "csrf_token"
# Must match webui.SESSION_COOKIE. Used only to bind CSRF tokens to the
# session that minted them (see _session_binding); a divergence would just
# make every authenticated CSRF token look session-less, forcing a re-mint.
SESSION_COOKIE_NAME = "usher_session"


def _session_binding(request) -> str:
    """A per-session binding value for CSRF tokens: the signature of the
    session cookie, or '' when unauthenticated (login/setup). Binding the
    CSRF HMAC to this stops a token minted for one session (or for no
    session, fetched from the public login page) being replayed against a
    different authenticated session -- the cookie-planting attack a bare
    signed double-submit still allows."""
    cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
    return cookie.rsplit(".", 1)[-1] if cookie else ""


def generate_csrf_token(secret: bytes, binding: str = "") -> str:
    """Mint a CSRF token signed with the session secret AND the session
    binding. Signing defeats a cookie-planting attacker who can't produce the
    HMAC; binding defeats one who lifts a validly-signed token from the
    public login page and plants it against a logged-in session."""
    rand = secrets.token_urlsafe(32)
    sig = hmac.new(secret, f"{rand}.{binding}".encode("utf-8", "surrogateescape"),
                   "sha256").hexdigest()[:32]
    return f"{rand}.{sig}"


def _csrf_token_signed(secret: bytes, token: str, binding: str = "") -> bool:
    try:
        rand, sig = token.split(".")
    except (ValueError, AttributeError):
        return False
    expected = hmac.new(secret, f"{rand}.{binding}".encode("utf-8", "surrogateescape"),
                        "sha256").hexdigest()[:32]
    return safe_compare(sig, expected)


def csrf_for_request(request) -> str:
    """Return the current CSRF token from the cookie, generating one if the
    cookie is missing, unsigned, or not bound to this session (pre-0.13 and
    cross-session cookies rotate transparently). Callers must call
    attach_csrf_cookie(resp, token, secure=...) on the outgoing response when
    the value is new."""
    secret: bytes = request.app["session_secret"]
    binding = _session_binding(request)
    token = request.cookies.get(CSRF_COOKIE)
    if token and _csrf_token_signed(secret, token, binding):
        return token
    return generate_csrf_token(secret, binding)


def attach_csrf_cookie(resp, token: str, *, secure: bool) -> None:
    """Set the CSRF cookie on the response. SameSite=Strict because there's
    no cross-site flow that legitimately submits to /admin/*."""
    resp.set_cookie(
        CSRF_COOKIE, token,
        max_age=24 * 3600,
        # Nothing reads it from script (the form carries the token in a
        # hidden field), and a readable cookie hands a live, session-bound
        # token to script on any other port of the same host.
        httponly=True,
        samesite="Strict",
        secure=secure,
    )


def validate_csrf(request, form_value: Optional[str]) -> bool:
    """Double-submit validation plus signed+bound check: the cookie value
    must match the form field AND carry a valid HMAC from this install's
    secret for THIS session's binding."""
    cookie = request.cookies.get(CSRF_COOKIE)
    if not cookie or not form_value:
        return False
    if not safe_compare(cookie, form_value):
        return False
    return _csrf_token_signed(request.app["session_secret"], cookie,
                              _session_binding(request))


# --- Setup token ---

SETUP_TOKEN_FILE = "setup_token"

# Sentinel returned when the token file exists but can't be read: the setup
# endpoint treats it as "check impossible, refuse" rather than "no token".
_SETUP_TOKEN_UNREADABLE = "\x00unreadable\x00"


def load_or_create_setup_token(data_dir: Path) -> Optional[str]:
    """Return the active setup token, or None once setup is complete (file
    removed). Returns the _SETUP_TOKEN_UNREADABLE sentinel when the file
    exists but can't be read (the caller must refuse setup, never skip the
    check). An EMPTY file (e.g. a torn pre-fsutil write) regenerates a token
    rather than disabling the check."""
    p = Path(data_dir) / SETUP_TOKEN_FILE
    if p.exists():
        try:
            existing = p.read_text().strip()
        except OSError:
            # Fail CLOSED: a sentinel the setup endpoint refuses on, rather
            # than None (which historically skipped the token check and
            # opened admin creation on an IO fault).
            logger.error("setup_token exists but is unreadable; refusing setup "
                         "until it can be read.")
            return _SETUP_TOKEN_UNREADABLE
        if existing:
            return existing
        logger.warning("Empty setup_token file found; regenerating a token "
                       "rather than skipping the setup-token check.")
        p.unlink(missing_ok=True)
    token = secrets.token_urlsafe(24)
    # Atomic + durable (fsutil): consistent with the other first-boot writes.
    atomic_write_text(p, token)
    logger.warning(
        "First-run setup token generated. Required to submit the /admin/setup form. "
        "Token: %s (stored at %s; delete the file to invalidate)",
        token, p,
    )
    return token


def clear_setup_token(data_dir: Path) -> None:
    (Path(data_dir) / SETUP_TOKEN_FILE).unlink(missing_ok=True)


# --- Audit log ---

_AUDIT_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


def _audit_safe(value) -> str:
    """Neutralize control characters (newlines above all) in values that can
    be attacker-controlled, so one login attempt can't forge audit lines."""
    text = str(value).encode("utf-8", "replace").decode("utf-8")
    return _AUDIT_UNSAFE.sub("?", text)


def audit(event: str, *, user: str = "-", ip: str = "-", **extra) -> None:
    """Structured audit log entry. Filter with `grep usher.audit` in logs."""
    fields = (" ".join(f"{k}={_audit_safe(v)}" for k, v in extra.items())
              if extra else "")
    audit_logger.warning("event=%s user=%s ip=%s %s",
                         event, _audit_safe(str(user)[:MAX_USERNAME_CHARS]),
                         _audit_safe(ip), fields)


# --- Secure-cookie + IP detection ---

def split_trusted_proxies(raw: str) -> tuple[list[str], list[str]]:
    """Split a comma-separated list of CIDRs (or bare IPs) into (valid
    entries, invalid entries), each as typed and in order."""
    valid: list[str] = []
    invalid: list[str] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ipaddress.ip_network(part, strict=False)
        except ValueError:
            invalid.append(part)
        else:
            valid.append(part)
    return valid, invalid


def parse_trusted_proxies(raw: str, *, warn: bool = False) -> tuple:
    """Parse a comma-separated list of CIDRs (or bare IPs) into networks.
    Invalid entries are skipped, and logged when warn is set (the
    TRUSTED_PROXIES environment value), never failing startup."""
    valid, invalid = split_trusted_proxies(raw)
    if warn:
        for part in invalid:
            logger.warning(
                "TRUSTED_PROXIES entry %r is not a valid IP/CIDR; ignored", part)
    return tuple(ipaddress.ip_network(part, strict=False) for part in valid)


def _trusted_networks(request) -> tuple:
    """Trusted-proxy networks from app state; empty when unset or when the
    request object has no app (unit-test fakes)."""
    app = getattr(request, "app", None)
    if app is None:
        return ()
    try:
        return app.get("trusted_proxies") or ()
    except AttributeError:
        return ()


def _in_networks(ip_str: str, networks) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def request_is_secure(request) -> bool:
    """True if the request came in over HTTPS, or a TRUSTED proxy reports
    https via X-Forwarded-Proto. The header is attacker-supplied on a
    direct connection, so it is honored only from configured proxies."""
    if request.scheme == "https":
        return True
    networks = _trusted_networks(request)
    if not (networks and request.remote and _in_networks(request.remote, networks)):
        return False
    # The last value is the one the trusted proxy in front of us set (it
    # appends its own line or entry after anything the client sent).
    values = _header_values(request, "X-Forwarded-Proto")
    return bool(values) and values[-1].lower() == "https"


def _header_values(request, name: str) -> list[str]:
    """Every comma-separated value of header `name`, across all its lines in
    order: a proxy may append its own line instead of extending the
    client's, and reading only the first line would take the client's."""
    headers = request.headers
    getall = getattr(headers, "getall", None)
    lines = getall(name, []) if getall is not None else [headers.get(name, "")]
    return [v.strip() for line in lines for v in line.split(",") if v.strip()]


_warned_untrusted_forwarded = False


def _warn_untrusted_forwarded(request, peer: str) -> None:
    """Log once per process when a peer that is not a trusted proxy sends
    X-Forwarded-For: the usual sign of a reverse proxy with Trusted Proxies
    unset, where every client then shares the proxy's address."""
    global _warned_untrusted_forwarded
    if _warned_untrusted_forwarded:
        return
    headers = getattr(request, "headers", None)
    if headers is None or not headers.get("X-Forwarded-For"):
        return
    _warned_untrusted_forwarded = True
    logger.warning(
        "Request from %s carries X-Forwarded-For but that address is not in "
        "Trusted Proxies, so the header is ignored and every client behind it "
        "shares one login-throttle address. If %s is your reverse proxy, add "
        "its IP or CIDR to Trusted Proxies on the admin panel's Password page.",
        peer, peer)


def throttle_address(ip: str) -> str:
    """Key for the login throttles: an IPv6 client is keyed by its /64 (one
    subscriber normally owns a whole /64, so rotating addresses inside it
    must not mint fresh guesses), an IPv4-mapped IPv6 address by its IPv4
    address, IPv4 and anything unparseable unchanged. Audit lines keep the
    full address."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False))
    return ip


def client_ip(request) -> str:
    """Client IP for throttling/audit. The socket peer is the only value an
    attacker can't choose, so X-Forwarded-For is honored ONLY when the peer
    is a configured trusted proxy (the Trusted Proxies setting, CIDR list) -- and
    then by walking the chain right-to-left past trusted hops, so a spoofed
    value prepended by the client can never win. With no trusted proxies
    the header is ignored entirely (it previously keyed the login throttle,
    letting an attacker rotate headers into fresh buckets)."""
    peer = request.remote or "-"
    networks = _trusted_networks(request)
    if not (networks and peer != "-" and _in_networks(peer, networks)):
        _warn_untrusted_forwarded(request, peer)
        return peer
    hops = _header_values(request, "X-Forwarded-For")
    for hop in reversed(hops):
        if not _in_networks(hop, networks):
            # Behind a trusted proxy the hop text is still client-supplied;
            # only ever return something that parses as an IP so garbage
            # can't flow into throttle keys and audit lines.
            try:
                ipaddress.ip_address(hop)
            except ValueError:
                return peer
            return hop
    return peer
