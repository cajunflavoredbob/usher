"""Shared HTTP utilities: structured API exceptions, retry-on-transient,
and a user-friendly message helper for surfacing API errors to humans.

Single exception hierarchy across all the API clients so the bot can
handle them uniformly. Retry policy is idempotency-aware: idempotent requests
(GET/HEAD/PUT/DELETE) retry on any transient failure (429/5xx + connection/
timeout), except a file delete (delete_file), which is resent only after a
connect failure or a 429, and not sent again for a while once a delete of
the same file ended still_deleting; non-idempotent requests (POST/PATCH) retry ONLY
when the request provably never reached the server (pre-send connect
errors) or was rejected before processing (429), so a flaky network can't
produce duplicate side effects like a double-posted ticket or comment. Parses Seerr/Arr error body
so user-facing messages carry the real reason instead of "Client error
'422 ...'".
"""
from __future__ import annotations

import asyncio
import functools
import logging
import random
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal, Optional, TypeVar

import httpx

logger = logging.getLogger("usher." + __name__)
T = TypeVar("T")

# HTTP status codes that warrant a retry. 408 Request Timeout, 429 Too Many
# Requests, and the standard 5xx server-side transients EXCEPT 501 Not
# Implemented (a permanent "this endpoint doesn't exist" signal).
RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504}

# Hard total deadline for one request attempt (connect + send + full body).
# The httpx client timeout is per-phase, so without this a drip-fed response
# body has no upper bound. Sized well above the largest per-phase timeout
# (15s) times the phases a healthy request can spend.
ATTEMPT_DEADLINE_S = 60.0

# Methods with no server-side side effect, or whose effect is identical on
# repeat -- safe to retry freely. POST/PATCH are absent on purpose.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE", "TRACE"})

# httpx transport failures raised BEFORE the request could reach the server
# (no connection was ever established). Safe to retry even for a
# non-idempotent request -- the server never saw it.
_PRE_SEND_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Every other transport-level failure (read/write timeouts and errors,
# protocol errors, or an ambiguous bare TimeoutException) may have left the
# request in flight, so retrying a non-idempotent call risks a duplicate.
_TRANSPORT_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class APIError(Exception):
    """Base for all upstream API failures. Carries status_code (if applicable)
    and a user_message safe to show in Telegram (no URLs or headers)."""
    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 service: str = "service"):
        super().__init__(message)
        self.status_code = status_code
        self.service = service
        self.user_message = message


class TransientAPIError(APIError):
    """Service was reachable but returned a retryable response (429/5xx) or
    a connection/timeout error fired. Retried automatically by `with_retry`."""


class PermanentAPIError(APIError):
    """4xx (except retryable). Will not succeed on retry."""


class AmbiguousWriteError(PermanentAPIError):
    """A non-idempotent request (POST/PATCH) failed AFTER it was sent (read or
    write timeout, read error, total deadline), so the server may have acted on
    it. Not a TransientAPIError on purpose: "try again" could duplicate a
    Ticket or comment. Renders through user_friendly_message as "check before
    trying again"."""
    def __init__(self, service: str = "service"):
        super().__init__(
            "that may have gone through; check before trying again.",
            status_code=None, service=service)


class NotFoundAPIError(PermanentAPIError):
    """404 specifically. Used by the autofix poller to give up cleanly when
    Sonarr/Radarr no longer knows about the media."""


def _parse_error_body(r: httpx.Response) -> str:
    """Extract a Seerr/Arr-style {"message": "..."} body. Falls back to
    short text or the HTTP status reason."""
    try:
        data = r.json()
        if isinstance(data, dict):
            msg = data.get("message") or data.get("error") or data.get("detail")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
            # plex.tv's v2 shape: {"errors": [{"code": ..., "message": ...}]}
            errors = data.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0] or {}
                msg = first.get("message") if isinstance(first, dict) else None
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()
    except ValueError as exc:
        logger.debug("error body is not JSON", exc_info=exc)
    text = (r.text or "").strip()
    if text and len(text) < 200:
        return text
    return f"HTTP {r.status_code}"


def classify_response(r: httpx.Response, *, service: str) -> None:
    """Raise the appropriate APIError unless the response is 2xx. The API
    clients don't follow redirects, so a 3xx is an unexpected misconfiguration
    (e.g. an http->https bounce), not success -- it's surfaced as a permanent
    error rather than passed through as if it carried a usable body."""
    if r.status_code < 300:
        return
    detail = _parse_error_body(r)
    if 300 <= r.status_code < 400:
        raise PermanentAPIError(
            f"unexpected redirect (HTTP {r.status_code})",
            status_code=r.status_code, service=service,
        )
    if r.status_code == 404:
        raise NotFoundAPIError(detail, status_code=404, service=service)
    if r.status_code in RETRYABLE_STATUSES:
        raise TransientAPIError(detail, status_code=r.status_code, service=service)
    raise PermanentAPIError(detail, status_code=r.status_code, service=service)


async def with_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    retries: int = 3,
    backoff_base: float = 0.5,
    backoff_cap: float = 5.0,
    service: str = "service",
    idempotent: bool = True,
    post_send_transient: bool = False,
) -> T:
    """Run an async operation, retrying transient failures per `idempotent`.

    Always retries: pre-send connect failures (the server never saw the
    request). When `idempotent` (the default): also retries post-send
    transport errors and any TransientAPIError (429/5xx). When NOT idempotent:
    a post-send transport error raises AmbiguousWriteError and a 5xx/408
    raises immediately (the request may already have taken effect, so a retry
    could duplicate it); only 429
    -- an explicit "rejected, not processed" -- is still retried.

    `post_send_transient` only changes how a non-idempotent call's post-send
    transport failure is classified: TransientAPIError (raised at once, never
    retried) instead of AmbiguousWriteError. For a POST whose repeat is
    harmless but whose 5xx must not be retried (sign-in, PIN request).

    Permanent errors (including NotFoundAPIError) raise immediately. Backoff =
    backoff_base * 2^attempt + 0-25% jitter, capped at backoff_cap.
    """
    last_exc: Optional[BaseException] = None
    for attempt in range(retries + 1):
        try:
            return await fn()
        except _PRE_SEND_ERRORS as exc:
            last_exc = TransientAPIError(
                f"{service} connection error: {type(exc).__name__}",
                service=service,
            )
        except _TRANSPORT_ERRORS as exc:
            if not idempotent:
                if post_send_transient:
                    raise TransientAPIError(
                        f"{service} connection error: {type(exc).__name__}",
                        service=service,
                    ) from exc
                # Sent, outcome unknown: the write may have landed.
                raise AmbiguousWriteError(service) from exc
            last_exc = TransientAPIError(
                f"{service} connection error: {type(exc).__name__}",
                service=service,
            )
        except TransientAPIError as exc:
            if not idempotent and exc.status_code != 429:
                raise
            last_exc = exc
        if attempt >= retries:
            assert last_exc is not None
            raise last_exc
        delay = min(backoff_cap, backoff_base * (2 ** attempt))
        delay += random.uniform(0, delay * 0.25)
        logger.info("%s: %s; retrying in %.1fs (attempt %d/%d)",
                    service, type(last_exc).__name__, delay, attempt + 1, retries)
        await asyncio.sleep(delay)
    raise RuntimeError("with_retry: unreachable")


async def execute(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    service: str,
    retries: int = 3,
    idempotent: Optional[bool] = None,
    post_send_transient: bool = False,
    **kwargs,
) -> httpx.Response:
    """Issue an HTTP request via the given client and return the (guaranteed
    2xx) response, raising APIError on anything else. Retry safety is derived
    from the HTTP method (see IDEMPOTENT_METHODS); pass `idempotent` explicitly
    to override -- e.g. a POST the server treats idempotently, or a GET that
    must not be retried. `post_send_transient` only reclassifies a failure
    after a non-idempotent request was sent (see with_retry); it never adds
    retries."""
    if idempotent is None:
        idempotent = method.upper() in IDEMPOTENT_METHODS

    async def _do() -> httpx.Response:
        # Total per-attempt deadline. The client's httpx timeout is
        # per-phase (connect/read/write each), so a server dripping bytes
        # just under the read timeout could stretch one request unboundedly.
        # Post-send either way: idempotent calls retry the TransientAPIError,
        # non-idempotent ones raise AmbiguousWriteError (it may have landed).
        try:
            async with asyncio.timeout(ATTEMPT_DEADLINE_S):
                r = await client.request(method, url, **kwargs)
        except TimeoutError as exc:
            if not idempotent and not post_send_transient:
                raise AmbiguousWriteError(service) from exc
            raise TransientAPIError(
                f"{service} request exceeded {ATTEMPT_DEADLINE_S:.0f}s total",
                service=service,
            ) from exc
        classify_response(r, service=service)
        return r
    return await with_retry(_do, service=service, retries=retries,
                            idempotent=idempotent,
                            post_send_transient=post_send_transient)


# A file delete in Radarr or Sonarr answers only after the file is in the
# Recycle Bin, a full copy when the bin is on another mount. The DELETE is
# resent only after a connect failure or a 429; after a timeout the file is
# checked every DELETE_POLL_S until it is gone or DELETE_WAIT_S has passed on
# the clock (5 minutes: a 30 GB copy at 100 MB/s).
DELETE_WAIT_S = 300.0
DELETE_POLL_S = 5.0
# How long a Mark Failed whose answer was lost is looked for in history.
BLOCKLIST_WAIT_S = 60.0
# Statuses a proxy in front of the app sends while the app may still act.
_DELETE_UNSURE_STATUSES = {408, 502, 504}

_now = time.monotonic

# A file DELETE whose answer was lost or a 408, 502 or 504 may still be
# running in the app: (app base URL, file URL) -> when its answer was lost or
# its 408, 502 or 504 came back. Until the
# file is seen gone, for STILL_REMOVING_KEEP_S, a later delete_file of that
# file sends no DELETE and only checks for it. Memory only.
STILL_REMOVING_KEEP_S = 30 * 60.0
_still_removing: dict[tuple[str, str], float] = {}

DeleteStatus = Literal["deleted", "refused", "still_deleting"]


@dataclass
class DeleteOutcome:
    """How a file delete ended. `deleted`: the DELETE succeeded, or a check
    saw the file gone. `refused`: the DELETE got an error other than a lost
    answer or a 408, 502 or 504, and the one check after it did not see the
    file gone. `still_deleting`: no check saw the file gone before the wait
    limit passed, after a lost answer or a 408, 502 or 504, or with no
    DELETE sent because an earlier one of the same file may still be
    running. `error` is the DELETE's own error; None when deleted or when no
    DELETE was sent."""
    status: DeleteStatus
    error: Optional[APIError] = None


async def poll_until(check: Callable[[], Awaitable[bool]], *, wait_s: float,
                     poll_s: float, service: str, what: str) -> bool:
    """Run `check` every `poll_s`, at least once, until it returns True or
    `wait_s` has passed on the monotonic clock. A check still running at the
    limit is cut off there (it gets at least `poll_s`); a check that raises
    APIError or is cut off counts as False."""
    deadline = _now() + wait_s
    while True:
        await asyncio.sleep(max(0.0, min(poll_s, deadline - _now())))
        try:
            if await asyncio.wait_for(check(),
                                      max(poll_s, deadline - _now())):
                return True
        except APIError as exc:
            logger.info("%s: couldn't check %s: %s", service, what,
                        exc.user_message)
        except asyncio.TimeoutError:
            logger.info("%s: couldn't check %s: no answer in time", service,
                        what)
        if _now() >= deadline:
            return False


async def delete_file(
    client: httpx.AsyncClient,
    url: str,
    *,
    service: str,
    has_file: Callable[[], Awaitable[bool]],
    wait_s: Optional[float] = None,
    poll_s: Optional[float] = None,
) -> DeleteOutcome:
    """Send a file DELETE. The DELETE is resent only after a connect
    failure or a 429. Within STILL_REMOVING_KEEP_S of a DELETE of the same
    file on the same app failing with a lost answer or a 408, 502 or 504,
    no DELETE is sent unless a delete_file check has since seen the file
    gone: the file is only checked for, as after a lost answer.
    A refusal is followed by one `has_file` check; a lost or proxy-timed-out
    answer by a `has_file` check every `poll_s` (DELETE_POLL_S) until the
    file is gone or `wait_s` (DELETE_WAIT_S) has passed (see poll_until).
    A check that raises APIError or is cut off is read as the file still
    being there."""
    wait_s = DELETE_WAIT_S if wait_s is None else wait_s
    poll_s = DELETE_POLL_S if poll_s is None else poll_s
    key = (str(client.base_url), url)
    for old, sent in list(_still_removing.items()):
        if _now() - sent >= STILL_REMOVING_KEEP_S:
            del _still_removing[old]
    error: Optional[APIError] = None
    if key in _still_removing:
        logger.info("%s: an earlier delete of %s may still be running; "
                    "checking for the file instead of sending another",
                    service, url)
    else:
        try:
            await execute(client, "DELETE", url, service=service,
                          idempotent=False)
            return DeleteOutcome("deleted")
        except AmbiguousWriteError as exc:
            error = exc
        except TransientAPIError as exc:
            if exc.status_code not in _DELETE_UNSURE_STATUSES:
                return await _after_refusal(exc, has_file, service)
            error = exc
        except APIError as exc:
            return await _after_refusal(exc, has_file, service)
        _still_removing[key] = _now()

    async def gone() -> bool:
        return not await has_file()

    if await poll_until(gone, wait_s=wait_s, poll_s=poll_s, service=service,
                        what="the file after a delete"):
        _still_removing.pop(key, None)
        return DeleteOutcome("deleted")
    logger.warning("%s: file not seen gone after %.0fs of checks for a delete "
                   "whose answer was lost or a 408, 502 or 504",
                   service, wait_s)
    return DeleteOutcome("still_deleting", error)


async def _after_refusal(exc: APIError, has_file, service: str) -> DeleteOutcome:
    try:
        gone = not await has_file()
    except APIError as check_exc:
        logger.info("%s: couldn't check the file after a delete: %s",
                    service, check_exc.user_message)
        gone = False
    return DeleteOutcome("deleted") if gone else DeleteOutcome("refused", exc)


async def mark_grab_failed(client: httpx.AsyncClient, grab_id: int, *,
                           service: str,
                           landed: Callable[[], Awaitable[bool]]) -> None:
    """POST /history/failed for one grab. When its answer is lost, `landed`
    (whether history shows the grab marked failed) is checked every
    DELETE_POLL_S for up to BLOCKLIST_WAIT_S; the POST's error is raised
    unless it shows."""
    try:
        await execute(client, "POST", f"/history/failed/{grab_id}",
                      service=service)
    except (AmbiguousWriteError, TransientAPIError) as exc:
        if not await poll_until(landed, wait_s=BLOCKLIST_WAIT_S,
                                poll_s=DELETE_POLL_S, service=service,
                                what="history after a lost blocklist answer"):
            logger.warning("%s: blocklist answer lost (%s) and history does "
                           "not show it", service, exc.user_message)
            raise


# Service clients a Fix is using, so a settings save closes them only after
# the Fix ends (a delete wait can outlast CLIENT_CLOSE_GRACE_S).
_in_use: dict[int, tuple[int, asyncio.Event]] = {}


@asynccontextmanager
async def in_use(owner: object):
    """Mark `owner` in use for the block; see wait_until_free."""
    key = id(owner)
    count, free = _in_use.get(key, (0, asyncio.Event()))
    free.clear()
    _in_use[key] = (count + 1, free)
    try:
        yield
    finally:
        count, free = _in_use[key]
        if count == 1:
            del _in_use[key]
            free.set()
        else:
            _in_use[key] = (count - 1, free)


async def wait_until_free(owner: object) -> None:
    """Return once no `in_use` block holds `owner`."""
    entry = _in_use.get(id(owner))
    if entry is not None:
        await entry[1].wait()


def keeps_client_open(method):
    """Decorator for a client method: the client stays in use while it runs."""
    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        async with in_use(self):
            return await method(self, *args, **kwargs)
    return wrapper


def json_or_raise(r: httpx.Response, *, service: str, what: str,
                  expect: Optional[type] = dict, exc_factory=None):
    """Parse a 2xx body; raise a clean error instead of a bare
    ValueError/AttributeError when the body isn't JSON (e.g. a reverse proxy
    serving an HTML error page with status 200) or isn't the expected shape.
    execute() only guarantees the status code, not the body.

    exc_factory(message) builds the raised exception; defaults to
    PermanentAPIError. Callers whose endpoint has a side effect pass a
    factory for an error that signals "may have landed, don't blind-retry"
    (e.g. seerr's AmbiguousResponseError)."""
    def _raise(message: str, cause=None):
        if exc_factory is not None:
            exc = exc_factory(message)
        else:
            exc = PermanentAPIError(message, service=service)
        raise exc from cause
    try:
        data = r.json()
    except Exception as exc:
        _raise(f"returned an unreadable response for {what}", exc)
    if expect is not None and not isinstance(data, expect):
        _raise(f"returned an unexpected response shape for {what}")
    return data


# What a User reads in place of each backend service's name. Longest names
# first, so "Sonarr/Radarr" becomes one phrase rather than two.
_NEUTRAL_NAMES = (
    (r"Overseerr|Jellyseerr|Seerr", "the request system"),
    (r"Bazarr", "the subtitle service"),
    (r"Sonarr|Radarr|Lidarr|Readarr|Prowlarr|\barrs?\b",
     "the download system"),
    (r"SABnzbd|NZBGet", "the downloader"),
    (r"Tautulli", "watch history"),
)
# Any case, and a "the" in front is swallowed: the words carry their own.
_NEUTRAL_RE = [(re.compile(r"(?:\bthe\s+)?(?:" + p + ")", re.I), word)
               for p, word in _NEUTRAL_NAMES]
_NEUTRAL_WORDS = ("the request system|the download system|the downloader"
                  "|the subtitle service|watch history")
# "Sonarr/Radarr", "Sonarr, Radarr or Lidarr": one phrase, not a list of
# the same words.
_REPEATS = re.compile(
    r"\b(" + _NEUTRAL_WORDS + r")((?:\s*(?:,|/|\bor\b|\band\b)\s*\1)+)\b")
_SENTENCE_START = re.compile(r"(^|[.!?]\s+|\n\s*)(" + _NEUTRAL_WORDS + ")")


def neutral_service_names(text: str) -> str:
    """Replace backend service names (Seerr, Sonarr, Radarr, Tautulli,
    SABnzbd...), in any case, with the plain words Users see. A name that
    opens the text, a sentence or a line gets a capital. Plex is left alone:
    Users know it."""
    for pattern, word in _NEUTRAL_RE:
        text = pattern.sub(word, text)
    text = _REPEATS.sub(r"\1", text)
    return _SENTENCE_START.sub(
        lambda m: m.group(1) + m.group(2)[0].upper() + m.group(2)[1:], text)


def user_friendly_message(exc: BaseException, *, admin: bool = False) -> str:
    """Format an exception as a short user-facing message. Safe for Telegram.
    Falls back to a generic message for unknown exceptions to avoid leaking
    URLs, headers, or stack traces. Users never see a backend service's name
    (see neutral_service_names); admin=True keeps it, for text only the Admin
    reads."""
    name = getattr(exc, "service", "")
    detail = getattr(exc, "user_message", "")
    if not admin:
        neutral = neutral_service_names(name)
        if neutral != name:
            name = neutral[0].upper() + neutral[1:]
        detail = neutral_service_names(detail)
    if isinstance(exc, TransientAPIError):
        return f"({name} isn't responding right now; try again in a minute.)"
    if isinstance(exc, NotFoundAPIError):
        return f"({name} doesn't know about this item. It may have been deleted.)"
    if isinstance(exc, PermanentAPIError):
        return f"({name}: {detail})"
    if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException,
                        httpx.RemoteProtocolError)):
        return "(connection problem. Try again in a moment.)"
    # Regular users can't read the logs, so keep the advice actionable for
    # them; the full exception is already in the logs for the admin.
    if admin:
        return "(unexpected error. Try again in a moment. If it keeps happening, check the logs.)"
    return "(unexpected error. Try again in a moment. If it keeps happening, tell the admin.)"
