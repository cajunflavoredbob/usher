"""Automatic retry of failed Requests.

The MEDIA_FAILED webhook adds a row to the failed_retries table (see
`enqueue_failed_request`) when the switch is on. A job every 10 minutes reads
each due row that is not told in Seerr first: any state but failed deletes the row
quietly (settled, retried by the Admin, or gone). A Request still failed gets
Seerr's own retry; a 409 from it also deletes the row. The schedule is 1 hour,
6 hours, then 24 hours for every try after. The try is written to the row before
Seerr is asked, so a fast failure webhook sees the right count. After the last
try has been made, the failure that follows (the webhook finds the tries used
up) says no more automatic tries will be made and marks the row told; the row
stays, so a repeat webhook is final too, and the job ends a told row without a
word when it comes due. When that failure's webhook never came, the next
check that still finds the Request failed says it instead, then deletes the
row. Who hears it, per the "Request updates to requesters" and
"Failed-download alarm to the admin" switches, is decided by
`final_failure_texts` for both.

A failure caused by one of our own retries sends MEDIA_FAILED again; the row
is refreshed, not restarted, so the schedule keeps going."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

from telegram.ext import ContextTypes

from bot.request_admin import admin_request_kb, seerr_link
from bot.shared import format_media_title_line, record_btn
from const import db_time as _db_time, parse_db_time as _parse_db_time
from http_util import APIError, NotFoundAPIError
from seerr import REQUEST_STATUS_FAILED
from store import FailedRetry

logger = logging.getLogger("usher")

AUTO_RETRY_INTERVAL_S = 10 * 60
AUTO_RETRY_FIRST_DELAY_S = 180
# Seconds to wait before try 1, 2 and 3; every later try waits as long as the
# last entry.
RETRY_SCHEDULE_S = (3600, 6 * 3600, 24 * 3600)
MAX_TRIES_LIMIT = 5
NO_MORE_TRIES = "No more automatic tries will be made."


class Queued(NamedTuple):
    """What enqueue_failed_request did: `wait_s` seconds until the next
    try, or None for the final failure (no try follows; the row is kept,
    told or not, until the job ends it)."""
    wait_s: Optional[float]

    @property
    def final(self) -> bool:
        return self.wait_s is None


class FinalTexts(NamedTuple):
    """The final-failure messages; None where a switch is off."""
    requester: Optional[str]
    admin: Optional[str]


def is_admin_chat(admin_id: Optional[int], chat_id: Optional[int]) -> bool:
    """Whether `chat_id` is the Admin's: the one rule for "the Admin is the
    Requester", used by the webhook's final-failure branch and
    the job's give-up."""
    return bool(admin_id) and chat_id == admin_id


def final_failure_texts(cfg, *, admin_is_requester: bool, requester_head: str,
                        admin_head: str) -> FinalTexts:
    """The final-failure messages, switches applied. A Requester who is not
    the Admin gets theirs with "Request updates to requesters" on, and is
    told it needs the Admin only with "Failed-download alarm to the admin"
    on. The Admin gets theirs with that switch on; with the Admin being the
    Requester, one message (in `admin`, saying "Your request ...") when
    either switch is on. The heads are each path's opening line."""
    admin_on = bool(getattr(cfg, "tg_notify_admin_failed", True))
    req_on = bool(getattr(cfg, "tg_notify_requester", True))
    tail = f"Auto-retry gave up. {NO_MORE_TRIES}"
    if admin_is_requester:
        return FinalTexts(
            None, f"{requester_head} {tail}" if admin_on or req_on else None)
    requester = None
    if req_on:
        requester = f"{requester_head} {NO_MORE_TRIES}"
        if admin_on:
            requester += " It needs the Admin now."
    return FinalTexts(requester, f"{admin_head}\n{tail}" if admin_on else None)


def delay_before_try(tries_made: int) -> int:
    """Seconds to wait after `tries_made` retries before the next one."""
    return RETRY_SCHEDULE_S[min(tries_made, len(RETRY_SCHEDULE_S) - 1)]


def max_tries(cfg) -> int:
    try:
        n = int(getattr(cfg, "auto_retry_tries", 3))
    except (TypeError, ValueError):
        return 3
    return min(max(n, 1), MAX_TRIES_LIMIT)


def wait_words(seconds: float) -> str:
    """"in about 1 hour" style wording for a wait."""
    if seconds < 55 * 60:
        minutes = max(1, round(seconds / 60))
        return f"in about {minutes} minute{'s' if minutes != 1 else ''}"
    hours = round(seconds / 3600)
    return f"in about {hours} hour{'s' if hours != 1 else ''}"


async def enqueue_failed_request(
    app, request_id: Optional[int], tmdb_id: Optional[int],
    media_type: Optional[str], requester_chat_id: Optional[int],
    requester_seerr_id: Optional[int], now: Optional[datetime] = None,
) -> Optional[Queued]:
    """Add (or refresh) the failed Request's row when auto-retry is on.
    Returns a Queued whose wait_s is the seconds until its next try; or a
    final Queued (wait_s None)
    when the tries allowed are used up or the webhook already handled the final failure
    (the row stays, so a repeat webhook is final too); or None when nothing
    was queued (switch off, no request id, or the store failed)."""
    cfg = app.bot_data["settings_store"].settings
    if not getattr(cfg, "auto_retry_failed", False) or request_id is None:
        return None
    now = now or datetime.now(timezone.utc)
    store = app.bot_data["store"]
    try:
        next_try = await store.upsert_failed_retry(
            request_id, tmdb_id or 0, media_type or "", requester_chat_id,
            requester_seerr_id, _db_time(now + timedelta(
                seconds=delay_before_try(0))))
        row = await store.get_failed_retry(request_id)
        if row is not None and (row.told or row.tries >= max_tries(cfg)):
            return Queued(None)
    except Exception:
        logger.exception("Couldn't queue failed Request #%s for retry", request_id)
        return None
    return Queued(max(0.0, (_parse_db_time(next_try) - now).total_seconds()))


async def _send(app, chat_id: Optional[int], request_id: int, text: str,
                reply_markup=None) -> None:
    if not chat_id:
        return
    try:
        sent = await app.bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML",
            disable_web_page_preview=True, reply_markup=reply_markup)
        if reply_markup is not None:
            record_btn(app, chat_id, sent)
    except Exception:
        logger.exception("Couldn't DM telegram_id=%s about Request #%d",
                         chat_id, request_id)


async def _title_for(app, row: FailedRetry) -> str:
    if not row.tmdb_id or row.media_type not in ("movie", "tv"):
        return ""
    seerr = app.bot_data.get("seerr")
    try:
        return await format_media_title_line(
            seerr, {"media_type": row.media_type, "tmdbId": row.tmdb_id}) or ""
    except Exception:
        logger.debug("title lookup for Request #%d failed", row.request_id,
                     exc_info=True)
        return ""


async def _give_up(app, row: FailedRetry) -> None:
    """Say auto-retry stopped, when the last failure's webhook did not.
    The switches (read now) are applied by `final_failure_texts`."""
    cfg = app.bot_data["settings_store"].settings
    admin_id = app.bot_data.get("admin_id")
    title = await _title_for(app, row)
    subject = f"<b>{html.escape(title)}</b>" if title else "A request"
    n = f"{row.tries} automatic {'retry' if row.tries == 1 else 'retries'}"
    media = {"media_type": row.media_type, "tmdbId": row.tmdb_id}
    own = is_admin_chat(admin_id, row.requester_chat_id)
    your = "⚠️ Your request still failed after"
    texts = final_failure_texts(
        cfg, admin_is_requester=own,
        requester_head=(f"⚠️ {subject} still failed after {n}."
                        if title and not own else f"{your} {n}."),
        admin_head=f"⚠️ {subject} still failed after {n}.")
    if texts.admin:
        kb = admin_request_kb("MEDIA_FAILED", row.request_id,
                              seerr_link(getattr(cfg, "seerr_public_url", ""),
                                         media))
        await _send(app, admin_id, row.request_id, texts.admin, kb)
    if texts.requester:
        await _send(app, row.requester_chat_id, row.request_id,
                    texts.requester)


async def _process(app, row: FailedRetry, tries_allowed: int,
                   now: datetime) -> None:
    seerr = app.bot_data["seerr"]
    store = app.bot_data["store"]
    if row.told:
        # The webhook handled the final failure; nothing left to do.
        await store.delete_failed_retry(row.request_id)
        logger.info("Auto-retry: Request #%d already told; row removed",
                    row.request_id)
        return
    try:
        current = await seerr.get_request(row.request_id)
    except NotFoundAPIError:
        await store.delete_failed_retry(row.request_id)
        logger.info("Auto-retry: Request #%d is gone; row removed", row.request_id)
        return
    if current.status != REQUEST_STATUS_FAILED:
        await store.delete_failed_retry(row.request_id)
        logger.info("Auto-retry: Request #%d is no longer failed; row removed",
                    row.request_id)
        return
    if row.tries >= tries_allowed:
        await _give_up(app, row)
        await store.delete_failed_retry(row.request_id)
        logger.info("Auto-retry: Request #%d out of tries; row removed",
                    row.request_id)
        return
    # Record the try before asking Seerr, so a failure webhook that lands
    # while the call is still open sees the new count.
    tries = row.tries + 1
    await store.schedule_failed_retry(
        row.request_id, tries,
        _db_time(now + timedelta(seconds=delay_before_try(tries))))
    try:
        await seerr.retry_request(row.request_id)
    except APIError as exc:
        if exc.status_code == 409:
            await store.delete_failed_retry(row.request_id)
            logger.info("Auto-retry: Request #%d answered 409; row removed",
                        row.request_id)
            return
        # Any other refusal counts as a try, so a broken Seerr is not hit
        # every pass; the next check still finds out whether it is failed.
        logger.warning("Auto-retry: retry of Request #%d refused: %s",
                       row.request_id, exc)
    logger.info("Auto-retry: retried Request #%d (try %d of %d)",
                row.request_id, tries, tries_allowed)


async def run_auto_retry(app, now: Optional[datetime] = None) -> None:
    """One pass over the due rows. A row that fails to process is logged and
    left for the next pass; the others still run."""
    cfg = app.bot_data["settings_store"].settings
    if not getattr(cfg, "auto_retry_failed", False):
        return
    if app.bot_data.get("seerr") is None:
        return
    store = app.bot_data["store"]
    now = now or datetime.now(timezone.utc)
    for row in await store.list_due_failed_retries(_db_time(now)):
        try:
            await _process(app, row, max_tries(cfg), now)
        except Exception:
            logger.exception("Auto-retry of Request #%d failed (will try "
                             "again next pass)", row.request_id)


async def auto_retry_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await run_auto_retry(ctx.application)
    except Exception:
        logger.exception("Auto-retry job failed")
