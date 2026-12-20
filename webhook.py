"""HTTP routes that receive Seerr webhook events.

Seerr -> Settings -> Notifications -> Webhook delivers JSON POSTs to
/webhook/seerr. The default Seerr JSON template is what this handler
expects; no customization needed by the user.

The webhook secret is read from app state on every request so that
runtime updates via the webui take effect without a restart.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import OrderedDict
from typing import Awaitable, Callable, Optional

from aiohttp import web

from auth_util import client_ip, safe_compare

logger = logging.getLogger("usher.webhook")

CommentHandler = Callable[[dict], Awaitable[None]]
ResolvedHandler = Callable[[dict], Awaitable[None]]
ReportedHandler = Callable[[dict], Awaitable[None]]
MediaHandler = Callable[[dict], Awaitable[None]]
ReopenedHandler = Callable[[dict], Awaitable[None]]
SecretProvider = Callable[[], str]

# Request-lifecycle notification types, all routed to one handler that
# branches on notification_type. MEDIA_AUTO_REQUESTED (watchlist
# auto-requests) is included so it doesn't log as "unhandled" noise; the
# handler decides what, if anything, to send.
MEDIA_NOTIFICATION_TYPES = frozenset({
    "MEDIA_PENDING", "MEDIA_APPROVED", "MEDIA_AUTO_APPROVED",
    "MEDIA_AVAILABLE", "MEDIA_DECLINED", "MEDIA_FAILED",
    "MEDIA_AUTO_REQUESTED",
})

# Bounded dedupe cache: SHA-256 of the request body -> insert timestamp.
# Seerr's default retry window is short; 60s covers all realistic retries.
DEDUPE_TTL_S = 60
DEDUPE_MAX = 256

# Seerr's JSON payloads are well under 8KB. The parent aiohttp app has
# client_max_size=ADMIN_UPLOAD_MAX_BYTES (32MB) for admin backup restores;
# we enforce a tighter limit here so unauthenticated clients can't
# allocate 32MB per request. This is the single definition -- the unused
# const.py duplicate was removed in 0.12.0.
MAX_BODY_BYTES = 128 * 1024


def attach_webhook(
    app: web.Application,
    *,
    on_comment: CommentHandler,
    on_resolved: ResolvedHandler,
    on_reported: ReportedHandler,
    on_media: MediaHandler,
    secret_provider: SecretProvider,
    on_reopened: Optional[ReopenedHandler] = None,
) -> None:
    """Register POST /webhook/seerr and GET /healthz on the given app.

    secret_provider() is called on every request so the secret can be
    rotated without restarting the server. An empty/missing secret causes
    all POSTs to be rejected (defense in depth; SettingsStore auto-
    generates a secret at startup so this should not happen in practice).
    """
    recent: "OrderedDict[str, float]" = OrderedDict()
    # Per-IP rejection counters for the 401 path. Botnets that probe
    # /webhook/seerr without the right header would otherwise generate one
    # WARN line per request indefinitely. We log the first
    # rejection from each IP at WARN, then drop to DEBUG and only re-log
    # once per UNAUTH_LOG_INTERVAL_S window per IP.
    unauth_seen: dict[str, float] = {}
    UNAUTH_LOG_INTERVAL_S = 300.0  # 5 min
    UNAUTH_SEEN_MAX = 1024  # hard cap on tracked sources

    def _seen_recently(body_hash: str) -> bool:
        now = time.monotonic()
        # Evict expired entries opportunistically.
        while recent:
            oldest_key = next(iter(recent))
            if now - recent[oldest_key] > DEDUPE_TTL_S:
                recent.popitem(last=False)
            else:
                break
        if body_hash in recent:
            recent.move_to_end(body_hash)
            return True
        recent[body_hash] = now
        while len(recent) > DEDUPE_MAX:
            recent.popitem(last=False)
        return False

    async def handle(request: web.Request) -> web.Response:
        secret = secret_provider() or ""
        if not secret:
            logger.warning("Webhook rejected: webhook_secret is unset")
            return web.Response(status=503, text="webhook secret unset")

        auth = request.headers.get("Authorization", "")
        if not safe_compare(auth, secret):
            # Sample WARN per IP+window; otherwise DEBUG. Botnet probes don't
            # fill the operational log; first probe from a new IP still surfaces.
            # client_ip() keys on the socket peer unless a trusted proxy is
            # configured -- a spoofed X-Forwarded-For must not mint unbounded
            # fresh log buckets.
            ip = client_ip(request)
            now = time.monotonic()
            # Bound the sampling map: sweep expired entries,
            # then evict the oldest if a flood of distinct sources still
            # fills it. Worst case a noisy source logs at WARN again early.
            expired = [k for k, t in unauth_seen.items()
                       if now - t > UNAUTH_LOG_INTERVAL_S]
            for k in expired:
                unauth_seen.pop(k, None)
            if ip not in unauth_seen and len(unauth_seen) >= UNAUTH_SEEN_MAX:
                unauth_seen.pop(next(iter(unauth_seen)), None)
            last = unauth_seen.get(ip)
            if last is None or (now - last) > UNAUTH_LOG_INTERVAL_S:
                unauth_seen[ip] = now
                logger.warning("Webhook rejected: bad/missing Authorization (ip=%s)", ip)
            else:
                logger.debug("Webhook rejected: bad/missing Authorization (ip=%s, sampled)", ip)
            return web.Response(status=401, text="unauthorized")

        try:
            content_length = int(request.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length > MAX_BODY_BYTES:
            logger.warning("Webhook rejected: Content-Length %d > %d", content_length, MAX_BODY_BYTES)
            return web.Response(status=413, text="payload too large")

        try:
            body = await request.read()
        except Exception:
            logger.warning("Webhook rejected: failed to read body")
            return web.Response(status=400, text="bad body")
        if len(body) > MAX_BODY_BYTES:
            logger.warning("Webhook rejected: body %d bytes > %d after read", len(body), MAX_BODY_BYTES)
            return web.Response(status=413, text="payload too large")

        # Dedupe on the raw body hash. Known tradeoff: Seerr's payload
        # carries no comment id or timestamp, so two byte-identical events
        # inside the TTL (a user posting the same comment text twice within
        # a minute) collapse into one DM. Accepted: Seerr's retry storms are
        # the common case and far more harmful than the rare identical
        # double-comment.
        body_hash = hashlib.sha256(body).hexdigest()
        if _seen_recently(body_hash):
            logger.info("Webhook deduped: identical body within %ds window", DEDUPE_TTL_S)
            return web.Response(status=200, text="duplicate")

        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            logger.warning("Webhook rejected: invalid JSON")
            return web.Response(status=400, text="bad json")

        # Valid JSON that is not an object, or a non-string type, is a bad
        # request, not a crash.
        if not isinstance(payload, dict):
            logger.warning("Webhook rejected: JSON body is not an object")
            return web.Response(status=400, text="bad json")
        nt = payload.get("notification_type") or ""
        if not isinstance(nt, str):
            logger.warning("Webhook rejected: notification_type is not a string")
            return web.Response(status=400, text="bad notification_type")
        nt = nt.upper()
        if nt == "TEST_NOTIFICATION":
            logger.info("Webhook test notification received from Seerr")
            return web.Response(status=200, text="ok")

        # Handler-internal exceptions are logged and answered with 200.
        # Seerr retries 5xx on backoff, which produces duplicate admin DMs
        # once the underlying issue (e.g., Telegram 429) clears -- we'd
        # rather lose one notification than spam the admin with five.
        if nt == "ISSUE_COMMENT":
            try:
                await on_comment(payload)
            except Exception:
                logger.exception("on_comment handler failed (returning 200 to suppress Seerr retry)")
            return web.Response(status=200, text="ok")
        if nt == "ISSUE_RESOLVED":
            try:
                await on_resolved(payload)
            except Exception:
                logger.exception("on_resolved handler failed (returning 200 to suppress Seerr retry)")
            return web.Response(status=200, text="ok")
        # Seerr's enum names the event ISSUE_CREATED in the payload (despite
        # the UI labeling it "Issue Reported"). Accept both spellings just in
        # case a fork or future version uses ISSUE_REPORTED.
        if nt in ("ISSUE_CREATED", "ISSUE_REPORTED"):
            try:
                await on_reported(payload)
            except Exception:
                logger.exception("on_reported handler failed (returning 200 to suppress Seerr retry)")
            return web.Response(status=200, text="ok")
        if nt in MEDIA_NOTIFICATION_TYPES:
            try:
                await on_media(payload)
            except Exception:
                logger.exception("on_media handler failed (returning 200 to suppress Seerr retry)")
            return web.Response(status=200, text="ok")
        # ISSUE_REOPENED only re-opens the Ticket's follow-up record (no DM:
        # notifying anyone on reopen is a product decision, not an oversight).
        if nt == "ISSUE_REOPENED" and on_reopened is not None:
            try:
                await on_reopened(payload)
            except Exception:
                logger.exception("on_reopened handler failed (returning 200 to suppress Seerr retry)")
            return web.Response(status=200, text="ok")
        logger.info("Webhook received notification_type=%s (unhandled)", nt)
        return web.Response(status=200, text="ok")

    async def health(_request: web.Request) -> web.Response:
        return web.Response(status=200, text="ok")

    app.router.add_post("/webhook/seerr", handle)
    app.router.add_get("/healthz", health)


async def start_http_server(
    app: web.Application,
    *,
    host: str,
    port: int,
) -> web.AppRunner:
    """Start the shared aiohttp server. Caller must `await runner.cleanup()`."""
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    logger.info("HTTP server listening on %s:%d", host, port)
    if host not in ("127.0.0.1", "::1", "localhost") and not app.get("trusted_proxies"):
        logger.warning(
            "Admin UI is served over PLAIN HTTP on %s:%d with no trusted proxy "
            "configured. The admin password and session cookies are visible to "
            "anyone on this network segment. Put a TLS reverse proxy in front "
            "and add its address/CIDR to Trusted Proxies on the admin panel's "
            "Password page, or bind to 127.0.0.1 (WEBHOOK_BIND).", host, port,
        )
    return runner
