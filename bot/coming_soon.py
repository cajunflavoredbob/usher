"""Coming soon, sent on the same Daily, Weekly and Monthly slots as the Digest.

It lists the titles Requested on this server that are not on it yet, each
with Subscribe. For each Linked user who ticked a slot (Coming soon keeps its
own ticks, apart from the Digest's), the job reads the Requests made from the
slot's previous send up to now (at most the newest 2000, REQUESTS_PAGES_MAX
pages of REQUESTS_PAGE in that span), keeps a Request that is still pending or
approved, and keeps its title only while the title is not available, partly
available, deleted or blocklisted, so a new season of a show already partly on
the server is never listed (a title the request service cannot be asked about
is left out). A user's message leaves out the titles they Requested or
Subscribe to, never says who Requested a title, ranks the rest by TMDb
popularity (highest first, ties by title), lists up to the user's titles per
message and counts the rest as "and N more". A Request made exactly at the
slot's previous send time belongs to the next period, not that one. The
user's first Coming soon opens with an intro and ends with the settings
button, the same as the Digest's. Each slot keeps its own sent mark, set
before the DMs go out, so a restart inside the hour never sends it twice. A
period with nothing to list sends nothing, and nothing sends while the Coming
soon switch or the slot's own switch is off."""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from bot.callback_prefixes import DIGEST_INFO
from bot.digest import (REQUESTS_PAGE, REQUESTS_PAGES_MAX, SLOTS, Title,
                        intro_lines, label, titles_left_out, deliver,
                        run_slots_if_due)
from bot.follows import subscribe_button
from bot.intro import intro_text, settings_button
from bot.shared import zone_of
from local_time import now_local
from seerr import (MEDIA_STATUS_PENDING, MEDIA_STATUS_PROCESSING,
                   MEDIA_STATUS_UNKNOWN, REQUEST_STATUS_APPROVED,
                   REQUEST_STATUS_PENDING)

logger = logging.getLogger("usher")

COMING_SOON_INTERVAL_S = 10 * 60
COMING_SOON_FIRST_DELAY_S = 150
COMING_SOON_INTRO = "coming_soon"
COMING_SOON_MARKS = {"daily": "coming_soon_sent",
                     "weekly": "coming_soon_sent_weekly",
                     "monthly": "coming_soon_sent_monthly"}
# A title is not here yet while Seerr has no record of it or holds it as one
# of these.
_NOT_HERE = (None, MEDIA_STATUS_UNKNOWN, MEDIA_STATUS_PENDING,
             MEDIA_STATUS_PROCESSING)
_LIVE_REQUESTS = (REQUEST_STATUS_PENDING, REQUEST_STATUS_APPROVED)
_INTRO_WHAT = ("Coming soon lists the titles Requested on this server that "
               "are not here yet, so you can Subscribe to the ones you want. "
               "You get it on the schedule below.")


def _created(text: str) -> Optional[datetime]:
    """A Request's creation time as UTC, cut to whole seconds like the sent
    marks, or None when it cannot be read."""
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).replace(microsecond=0)


async def _requests_between(seerr, start: datetime,
                            end: datetime) -> list[tuple]:
    """The live Requests made in [start, end) as (media_type, tmdb_id). Pages
    run newest first and stop once one reaches back before `start`. A failed
    page is logged and the pages already read are used."""
    out: list[tuple] = []
    skip = 0
    try:
        for _ in range(REQUESTS_PAGES_MAX):
            items, total = await seerr.list_requests(
                take=REQUESTS_PAGE, skip=skip)
            oldest = None
            for item in items:
                when = _created(item.created_at)
                if when is None:
                    logger.debug("Coming soon skipped a Request with an "
                                 "unreadable date (%r)", item.created_at)
                    continue
                oldest = when if oldest is None else min(oldest, when)
                if (start <= when < end and item.status in _LIVE_REQUESTS
                        and item.media_type in ("movie", "tv")):
                    out.append((item.media_type, item.tmdb_id))
            skip += len(items)
            if (not items or skip >= total
                    or (oldest is not None and oldest < start)):
                break
        else:
            logger.warning(
                "Coming soon read %d Requests and hit the page cap before "
                "reaching the period start; older Requests in the period "
                "were not read", skip)
    except Exception:
        logger.warning(
            "Coming soon Requests lookup failed after %d read: the "
            "Requests read before the failure are used, so none are "
            "listed when it is 0", skip, exc_info=True)
    return out


async def _coming_titles(app, start: datetime, end: datetime) -> list[Title]:
    """The period's Requested titles that are not on the server yet, most
    popular first, ties by title."""
    seerr = app.bot_data.get("seerr")
    if seerr is None:
        return []
    out = []
    for media_type, tmdb_id in dict.fromkeys(
            await _requests_between(seerr, start, end)):
        try:
            result = await seerr.get_media_result(media_type, tmdb_id)
        except Exception:
            logger.warning("Coming soon title lookup failed (type=%s tmdb=%s)",
                           media_type, tmdb_id, exc_info=True)
            continue
        if result is None or result.status not in _NOT_HERE:
            continue
        out.append(Title(media_type, tmdb_id, result.title,
                         result.popularity))
    return sorted(out, key=lambda t: (-t.popularity, t.title.casefold(),
                                      t.tmdb_id))


def _build(titles: list[Title], cap: int, slot: str,
           intro: Optional[str] = None
           ) -> Optional[tuple[str, InlineKeyboardMarkup]]:
    """The message for one user: the first `cap` of their titles, each with a
    details button and Subscribe; the rest are counted. With `intro` the
    message opens with that text and ends with the settings button."""
    if not titles:
        return None
    shown, extra = titles[:cap], titles[cap:]
    lines = [f"{intro or ''}⏳ <b>Coming soon</b>\n"
             f"{slot.capitalize()}: Requested on this server, not here yet\n"]
    keyboard = []
    for t in shown:
        emoji = "🎬" if t.media_type == "movie" else "📺"
        lines.append(f"{emoji} {html.escape(t.title)}")
        keyboard.append([
            InlineKeyboardButton(
                label("ℹ️", t.title),
                callback_data=f"{DIGEST_INFO}:{t.media_type}:{t.tmdb_id}"),
            subscribe_button(t.media_type, t.tmdb_id, False)])
    if extra:
        lines.append(f"\n…and {len(extra)} more.")
    if intro:
        keyboard.append([settings_button()])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def send_coming_soon(app, slot: str, start: datetime,
                           end: datetime) -> int:
    """Send the Coming soon of the Requests made in [start, end) to every
    Linked user who ticked `slot`. Returns how many DMs went out. The bounds
    are cut to whole seconds, as the sent marks are, so a Request lands in
    exactly one period."""
    store = app.bot_data["store"]
    users = await store.list_coming_soon_users(slot)
    if not users:
        return 0
    start, end = start.replace(microsecond=0), end.replace(microsecond=0)
    titles = await _coming_titles(app, start, end)
    if not titles:
        return 0
    cfg = app.bot_data["settings_store"].settings
    intro = intro_text("This is your Coming soon", _INTRO_WHAT,
                       intro_lines(cfg, zone_of(app.bot_data)))
    sent = 0
    for chat_id in users:
        try:
            left_out = await titles_left_out(app, chat_id)
            mine = [t for t in titles if t.key not in left_out]
            cap = await store.get_title_cap(chat_id)
            if not await deliver(
                    app, chat_id, COMING_SOON_INTRO,
                    lambda first: _build(mine, cap, slot,
                                         intro if first else None)):
                continue
            sent += 1
        except Exception:
            logger.exception("Coming soon to telegram_id=%d failed", chat_id)
        await asyncio.sleep(0.04)
    return sent


async def run_coming_soon_if_due(app, now: Optional[datetime] = None) -> int:
    """Send each Coming soon slot that is due, while the Coming soon switch
    is on."""
    now = now or now_local(zone_of(app.bot_data))
    if not app.bot_data["settings_store"].settings.coming_soon_enabled:
        return 0
    return await run_slots_if_due(app, now, COMING_SOON_MARKS,
                                  send_coming_soon, "Coming soon")


async def coming_soon_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await run_coming_soon_if_due(ctx.application)
    except Exception:
        logger.exception("Coming soon job failed")
