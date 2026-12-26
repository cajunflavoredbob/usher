"""The Digest ("New on the server"), sent on the Admin's Daily, Weekly and
Monthly slots.

A job wakes every few minutes. In a slot's hour (in the Admin's time zone,
on its day for Weekly and Monthly) it sends each Linked user who ticked that
slot the new titles from the new_content table (the same table the Follow
pings read, filled by bot.new_content) since the slot's previous send. A movie
is listed when its first import falls in the period. A show is listed only
when its earliest row still in new_content falls in the period and every
episode file Sonarr holds for it was added no more than IMPORT_GRACE before
the show's earliest import on record (or before that row, when the import is
more than FIRST_RECORD_LAG older than it) and before the period ends, so a
show with an episode file added more than IMPORT_GRACE before its anchor is
never listed (a show Sonarr cannot be asked about is left out). A row's
period is set by when the poller recorded it, never by its import time, so
no row lands in a period already sent. Each user's message leaves out the
titles they Subscribe to (a title already pinged on arrival too) or
Requested themselves, ranks the rest by TMDb popularity
(highest first, ties by title), lists up to the user's titles per message and
counts the rest as "and N more". A user's first Digest that goes out opens
with an intro (what it is, the schedule lines of the slots the Admin offers,
where to change it) and ends with one settings button; the user's intro mark
is set once that message was sent, so an empty Digest or a failed send leaves
it for the next one, and a user with several slots ticked sees it once. A
slot's first send covers its natural length: 1 day, 7 days, or one calendar
month back from now. A period with nothing new sends nothing, and a slot
sends nothing while the Digest switch or its own switch is off. Each slot
keeps its own sent mark, set to the send time before the DMs go out, so a
restart inside the hour never sends a slot twice (a crash mid-way can drop
the rest of that send's DMs rather than repeat them). The next period starts
at that mark, so no hours are sent twice and none are skipped, whatever the
Admin changes in between.
The Daily mark of an older version (a date, a UTC time, or "covered " and a
UTC time) is read as the end of what that Digest covered, in the current zone,
which can be off by hours; one that is a date or has the "covered " prefix,
and falls today, counts as today's send.
"""
from __future__ import annotations

import asyncio
import calendar
import html
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.callback_prefixes import DIGEST_INFO
from bot.follows import follow_button
from bot.intro import intro_text, settings_button
from bot.media_card import send_detail_card
from bot.new_content import FIRST_RECORD_LAG
from bot.shared import NOT_LINKED_MSG, watch_now_button, zone_of
from const import db_time, parse_db_time
from local_time import now_local
from settings import monthly_send_day

logger = logging.getLogger("usher")

DIGEST_INTERVAL_S = 10 * 60
DIGEST_FIRST_DELAY_S = 120
# The Daily slot keeps the mark name earlier versions used.
DIGEST_SENT_MARK = "digest_sent"
SLOTS = ("daily", "weekly", "monthly")
SLOT_MARKS = {"daily": DIGEST_SENT_MARK, "weekly": "digest_sent_weekly",
              "monthly": "digest_sent_monthly"}
# An older Daily mark is COVERED_PREFIX plus a UTC time, a bare UTC time, or a
# bare date.
COVERED_PREFIX = "covered "
# A user's own Requests are read this many at a time, at most this many pages.
REQUESTS_PAGE = 100
REQUESTS_PAGES_MAX = 20
# A file may be this much older than the show's anchor (see _new_titles) and
# still count as added with it.
IMPORT_GRACE = timedelta(minutes=10)

_WEEKDAYS = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays",
             "Saturdays", "Sundays")
_MONTHLY_WORDS = {"start": "the 1st", "middle": "the 15th",
                  "end": "the last day of the month"}


def slot_on(cfg, slot: str) -> bool:
    """Whether the Admin offers `slot`: its own switch is on."""
    return bool(getattr(cfg, f"{slot}_on"))


def hour_text(hour: int) -> str:
    """6 as "6:00 AM", 18 as "6:00 PM"."""
    return f"{hour % 12 or 12}:00 {'AM' if hour < 12 else 'PM'}"


def weekday_words(day: int) -> str:
    """0 as "Mondays", 6 as "Sundays"."""
    return _WEEKDAYS[day]


def zone_label(zone=None) -> str:
    """The short zone name the jobs' times are shown with: the chosen zone's
    own (such as "CST"), or the system's when none applies (no zone chosen and
    TZ not set, or TZ not a known zone), "UTC" when it has no name. The one
    rule behind both the schedule lines and the card's UTC note."""
    return now_local(zone).tzname() or "UTC"


def schedule_line(cfg, slot: str, zone=None) -> str:
    """A slot's schedule in plain words, in the server's local time with the
    zone's short name, such as "Weekly: Sundays at 6:00 PM CST"."""
    name = zone_label(zone)
    if slot == "daily":
        when, hour = "every day", cfg.daily_hour
    elif slot == "weekly":
        when, hour = weekday_words(cfg.weekly_day), cfg.weekly_hour
    else:
        when, hour = _MONTHLY_WORDS[cfg.monthly_when], cfg.monthly_hour
    return f"{slot.capitalize()}: {when} at {hour_text(hour)} {name}"


def _is_due(cfg, slot: str, now: datetime) -> bool:
    """Whether `now` is inside the slot's send hour (on its day for Weekly
    and Monthly)."""
    if slot == "daily":
        return now.hour == cfg.daily_hour
    if slot == "weekly":
        return now.weekday() == cfg.weekly_day and now.hour == cfg.weekly_hour
    return (now.hour == cfg.monthly_hour
            and now.day == monthly_send_day(cfg.monthly_when, now.year,
                                            now.month))


def _natural_start(slot: str, now: datetime) -> datetime:
    """Where a slot's first period starts: 1 day or 7 days back, or the same
    day and time one calendar month back (the month's last day when it is
    shorter)."""
    if slot == "daily":
        return now - timedelta(days=1)
    if slot == "weekly":
        return now - timedelta(days=7)
    year, month = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    day = min(now.day, calendar.monthrange(year, month)[1])
    return now.replace(year=year, month=month, day=day)


def _mark_date(mark: str) -> Optional[date]:
    """The date an older version's bare-date mark holds, or None."""
    try:
        return date.fromisoformat(mark)
    except ValueError:
        return None


def _sent_end(mark: Optional[str], now: datetime) -> Optional[datetime]:
    """The UTC time a mark says the slot's last period ended, or None when
    there is no usable mark. A bare-date mark (older Daily) is read as local
    midnight of that date in `now`'s zone. A UTC time, with or without
    "covered ", is itself the end."""
    if not mark:
        return None
    if mark.startswith(COVERED_PREFIX):
        try:
            return parse_db_time(mark[len(COVERED_PREFIX):])
        except ValueError:
            return None
    try:
        return parse_db_time(mark)
    except ValueError:
        day = _mark_date(mark)
    if day is None:
        return None
    midnight = now.replace(year=day.year, month=day.month, day=day.day,
                           hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc)


def _sent_this_hour(sent: Optional[datetime], now: datetime,
                    bare_date: bool = False) -> bool:
    """Whether the mark falls in the same local hour as `now`, or is an older
    version's mark for today (`bare_date`: a bare date or a "covered " mark),
    so a restart inside the send hour does not send again. A new-style
    timestamp mark is judged by its hour."""
    if sent is None:
        return False
    local = sent.astimezone(now.tzinfo)
    if local.date() != now.date():
        return False
    return local.hour == now.hour or bare_date


@dataclass(frozen=True)
class Title:
    media_type: str   # "movie" or "tv"
    tmdb_id: int
    title: str
    popularity: float = 0.0

    @property
    def key(self) -> tuple:
        return (self.media_type, self.tmdb_id)


def label(prefix: str, title: str) -> str:
    title = title if len(title) <= 40 else title[:39] + "…"
    return f"{prefix} {title}"


async def _show_is_new(sonarr, tvdb_id: int, anchor: datetime,
                       end: datetime) -> bool:
    """True when every episode file Sonarr holds for the show was added from
    IMPORT_GRACE before `anchor` up to `end`. False when there is no such
    file, a file's date is missing, Sonarr is not linked, the show has no TVDb
    id on record, Sonarr does not know it, or any lookup fails."""
    if sonarr is None or not tvdb_id:
        return False
    try:
        series = await sonarr.get_series_by_tvdb(tvdb_id)
        if series is None:
            return False
        dates = await sonarr.get_episode_file_dates(series.id)
    except Exception:
        logger.warning("Digest show check failed (tvdb=%s)", tvdb_id,
                       exc_info=True)
        return False
    earliest = anchor - IMPORT_GRACE
    return bool(dates) and all(d is not None and earliest <= d < end
                               for d in dates)


async def _popularity(seerr, media_type: str, tmdb_id: int) -> float:
    """The title's TMDb popularity number, 0 when it cannot be read."""
    if seerr is None:
        return 0.0
    try:
        result = await seerr.get_media_result(media_type, tmdb_id)
    except Exception:
        logger.warning("Digest popularity lookup failed (type=%s tmdb=%s)",
                       media_type, tmdb_id, exc_info=True)
        return 0.0
    return result.popularity if result is not None else 0.0


async def _new_titles(app, rows: list[tuple], start: datetime,
                      end: datetime) -> list[Title]:
    """The period's new titles, most popular first, ties by title: each
    movie with a first import in the rows, and each show whose earliest row
    still in new_content falls in the period and whose every episode file
    was added no more than IMPORT_GRACE before its anchor and before the
    period ends. The anchor is the show's earliest import on record when
    that is at most FIRST_RECORD_LAG before its earliest row, else that
    row's time."""
    sonarr = app.bot_data.get("sonarr")
    seerr = app.bot_data.get("seerr")
    store = app.bot_data["store"]
    movies: dict[int, str] = {}
    shows: dict[int, tuple[str, int]] = {}
    for media_type, tmdb_id, title, _season, _episode, tvdb_id in rows:
        if media_type == "movie":
            movies.setdefault(tmdb_id, title)
        else:
            name, seen = shows.get(tmdb_id, (title, 0))
            shows[tmdb_id] = (name, seen or tvdb_id or 0)
    found = [("movie", i, t) for i, t in movies.items()]
    for tmdb_id, (title, tvdb_id) in shows.items():
        times = await store.first_episode_times(tmdb_id)
        if times is None:
            continue
        first_row = parse_db_time(times.recorded)
        imported = parse_db_time(times.imported)
        anchor = (imported if first_row - imported <= FIRST_RECORD_LAG
                  else first_row)
        if start <= first_row < end and await _show_is_new(
                sonarr, tvdb_id, anchor, end):
            found.append(("tv", tmdb_id, title))
    out = [Title(media_type, tmdb_id, title,
                 await _popularity(seerr, media_type, tmdb_id))
           for media_type, tmdb_id, title in found]
    return sorted(out, key=lambda t: (-t.popularity, t.title.casefold(),
                                      t.tmdb_id))


async def _requested_titles(seerr, seerr_id: int) -> set[tuple]:
    """The titles the user Requested themselves, {(media_type, tmdb_id)}.
    A failed page is logged and the pages already read are returned."""
    out: set[tuple] = set()
    skip = 0
    try:
        for _ in range(REQUESTS_PAGES_MAX):
            items, total = await seerr.list_requests(
                take=REQUESTS_PAGE, skip=skip, requested_by=seerr_id)
            out |= {(i.media_type, i.tmdb_id) for i in items}
            skip += len(items)
            if not items or skip >= total:
                break
    except Exception:
        logger.warning("Digest Requests lookup failed after %d read "
                       "(seerr_id=%s)", skip, seerr_id, exc_info=True)
    return out


async def titles_left_out(app, telegram_id: int) -> set[tuple]:
    """The titles this user's Digest leaves out: what they Subscribe to and
    what they Requested themselves. A failed Request lookup is logged and
    only the Subscriptions are left out."""
    store = app.bot_data["store"]
    out = await store.list_subscribed_titles(telegram_id)
    seerr = app.bot_data.get("seerr")
    link = await store.get(telegram_id)
    if seerr is not None and link is not None and link.seerr_id:
        out |= await _requested_titles(seerr, link.seerr_id)
    return out


DIGEST_INTRO = "digest"
_INTRO_WHAT = ("The Digest lists the new movies and shows added to the "
               "server. You get it on the schedule below.")


def intro_lines(cfg, zone) -> list[str]:
    """The schedule lines for the slots the Admin offers."""
    return [schedule_line(cfg, s, zone) for s in SLOTS if slot_on(cfg, s)]


def _build(titles: list[Title], cap: int, slot: str, watch,
           intro: Optional[str] = None
           ) -> Optional[tuple[str, InlineKeyboardMarkup]]:
    """The message for one user: the first `cap` of their titles, each with
    Watch now (or a details button) and, for a show, Subscribe; the rest are
    counted. `watch` maps (media_type, tmdb_id) to a Watch now button or
    None. With `intro` the message opens with that text and ends with the
    settings button; without it the message has no settings button."""
    if not titles:
        return None
    shown, extra = titles[:cap], titles[cap:]
    lines = [f"{intro or ''}🆕 <b>New on the server</b>\n"
             f"{slot.capitalize()} Digest\n"]
    keyboard = []
    for t in shown:
        emoji = "🎬" if t.media_type == "movie" else "📺"
        lines.append(f"{emoji} {html.escape(t.title)}")
        button = watch.get(t.key)
        if button is not None:
            row = [InlineKeyboardButton(label("▶️", t.title), url=button.url)]
        else:
            row = [InlineKeyboardButton(
                label("ℹ️", t.title),
                callback_data=f"{DIGEST_INFO}:{t.media_type}:{t.tmdb_id}")]
        if t.media_type == "tv":
            row.append(follow_button(t.tmdb_id, False))
        keyboard.append(row)
    if extra:
        lines.append(f"\n…and {len(extra)} more.")
    if intro:
        keyboard.append([settings_button()])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def send_digest(app, slot: str, start: datetime, end: datetime) -> int:
    """Send the Digest of what was added in [start, end) to every Linked
    user who ticked `slot`. Returns how many DMs went out; an empty period,
    or a user with nothing left after their own Subscriptions and Requests,
    sends nothing."""
    store = app.bot_data["store"]
    rows = await store.list_new_content_between(db_time(start), db_time(end))
    if not rows:
        return 0
    users = await store.list_digest_users(slot)
    if not users:
        return 0
    titles = await _new_titles(app, rows, start, end)
    if not titles:
        return 0
    seerr = app.bot_data.get("seerr")
    watch: dict[tuple, Optional[InlineKeyboardButton]] = {}
    cfg = app.bot_data["settings_store"].settings
    intro = intro_text("This is your Digest", _INTRO_WHAT,
                       intro_lines(cfg, zone_of(app.bot_data)))
    sent = 0
    for chat_id in users:
        try:
            left_out = await titles_left_out(app, chat_id)
            mine = [t for t in titles if t.key not in left_out]
            cap = await store.get_title_cap(chat_id)
            for t in mine[:cap]:
                if t.key not in watch:
                    watch[t.key] = await watch_now_button(
                        seerr, t.media_type, t.tmdb_id)
            if not await deliver(
                    app, chat_id, DIGEST_INTRO,
                    lambda first: _build(mine, cap, slot, watch,
                                         intro if first else None)):
                continue
            sent += 1
        except Exception:
            logger.exception("Digest to telegram_id=%d failed", chat_id)
        await asyncio.sleep(0.04)
    return sent


async def deliver(app, chat_id: int, feature: str, build) -> bool:
    """Send one user their message and return whether it went out. `build`
    takes whether this is the user's first message of `feature` (so it
    carries the intro) and returns (text, markup), or None for nothing to
    send. The user's intro mark is set after a good send, and a failed mark
    is logged on its own, so the send still counts and the intro shows
    again next time."""
    store = app.bot_data["store"]
    first = not await store.intro_seen(chat_id, feature)
    built = build(first)
    if built is None:
        return False
    text, markup = built
    await app.bot.send_message(
        chat_id=chat_id, text=text, parse_mode="HTML",
        disable_web_page_preview=True, reply_markup=markup)
    if first:
        try:
            await store.mark_intro_seen(chat_id, feature)
        except Exception:
            logger.exception(
                "%s intro mark for telegram_id=%d failed", feature, chat_id)
    return True


async def run_slots_if_due(app, now: datetime, marks: dict, send,
                           name: str) -> int:
    """Send each slot that is due and return how many DMs went out. A slot is
    due when `now` is inside its hour (on its day for Weekly and Monthly) and
    its sent mark (from `marks`, by slot) is not from this hour (an older
    version's date-only mark counts for the whole day). It covers
    from its previous send (or its natural length on a first run) to `now`,
    the mark is set to `now` before any DM goes out, and `send(app, slot,
    start, end)` does the sending. A slot whose switch is off is skipped; the
    caller's own switch is checked before this runs."""
    cfg = app.bot_data["settings_store"].settings
    store = app.bot_data["store"]
    total = 0
    for slot in SLOTS:
        if not slot_on(cfg, slot) or not _is_due(cfg, slot, now):
            continue
        mark = await store.get_poller_mark(marks[slot])
        sent_end = _sent_end(mark, now)
        old_style = bool(mark) and (mark.startswith(COVERED_PREFIX)
                                    or _mark_date(mark) is not None)
        if _sent_this_hour(sent_end, now, bare_date=old_style):
            continue
        await store.set_poller_mark(marks[slot], db_time(now))
        start = sent_end or _natural_start(slot, now)
        try:
            total += await send(app, slot, start, now)
        except Exception:
            logger.exception("%s %s failed", name, slot)
    return total


async def run_digest_if_due(app, now: Optional[datetime] = None) -> int:
    """Send each Digest slot that is due, while the Digest switch is on."""
    now = now or now_local(zone_of(app.bot_data))
    if not app.bot_data["settings_store"].settings.digest_enabled:
        return 0
    return await run_slots_if_due(app, now, SLOT_MARKS, send_digest, "Digest")


async def digest_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await run_digest_if_due(ctx.application)
    except Exception:
        logger.exception("Digest job failed")


async def is_linked(ctx, telegram_id: int) -> bool:
    link = await ctx.bot_data["store"].get(telegram_id)
    return link is not None and bool(link.plex_token)


async def digest_info(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A Digest entry's detail-card button. Like browsing, it is for the Admin
    and Linked users: a stranger holding a forwarded button gets nothing."""
    q = update.callback_query
    uid = update.effective_user.id
    if uid != ctx.bot_data.get("admin_id") and not await is_linked(ctx, uid):
        await q.answer(NOT_LINKED_MSG, show_alert=True)
        return
    await q.answer()
    try:
        _, media_type, tmdb_id_s = q.data.split(":")
        tmdb_id = int(tmdb_id_s)
    except ValueError:
        return
    if media_type not in ("movie", "tv"):
        return
    seerr = ctx.bot_data.get("seerr")
    try:
        r = await seerr.get_media_result(media_type, tmdb_id) if seerr else None
    except Exception:
        logger.warning("Digest detail lookup failed", exc_info=True)
        r = None
    if r is None:
        await ctx.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Couldn't load that title right now.")
        return
    await send_detail_card(ctx, update.effective_chat.id, r,
                           update.effective_user.id)
