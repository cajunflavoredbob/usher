"""The Digest ("New on the server"), sent on the Admin's Daily, Weekly and
Monthly slots.

A job wakes every few minutes. In a slot's hour (in the Admin's time zone,
on its day for Weekly and Monthly) it sends each Linked user who ticked that
slot the rows from the new_content table (the same table the Follow pings
read, filled by bot.new_content) since the slot's previous send, grouped as
movies, then shows with their new episode count. A slot's first send covers
its natural length: 1 day, 7 days, or one calendar month back from now. A
period with nothing new sends nothing, and a slot sends nothing while the
Digest switch or its own switch is off. Each slot keeps its own sent mark, set
to the send time before the DMs go out, so a restart inside the hour never
sends a slot twice (a crash mid-way can drop the rest of that send's DMs
rather than repeat them). The next period starts at that mark, so no hours
are sent twice and none are skipped, whatever the Admin changes in between.
The Daily mark of an older version (a date, a UTC time, or "covered " and a
UTC time) is read as the end of what that Digest covered, in the current zone,
which can be off by hours; one at today's local midnight counts as today's send.
"""
from __future__ import annotations

import asyncio
import calendar
import html
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.callback_prefixes import DIGEST_INFO
from bot.media_card import send_detail_card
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
# Entries listed (and given a button) in one Digest; the rest are counted.
DIGEST_ENTRIES_MAX = 30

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


def schedule_line(cfg, slot: str, zone=None) -> str:
    """A slot's schedule in plain words, in the server's local time with the
    zone's short name, such as "Weekly: Sundays at 6:00 PM CST"."""
    name = now_local(zone).tzname() or "UTC"
    if slot == "daily":
        when, hour = "every day", cfg.daily_hour
    elif slot == "weekly":
        when, hour = _WEEKDAYS[cfg.weekly_day], cfg.weekly_hour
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
    version's mark for today (`bare_date`: a bare date or a "covered " mark,
    which hold that day's local midnight), so a restart inside the send hour
    does not send again. A new-style timestamp mark is judged by its hour."""
    if sent is None:
        return False
    local = sent.astimezone(now.tzinfo)
    if local.date() != now.date():
        return False
    return local.hour == now.hour or bare_date


def _group(rows: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    """([(tmdb_id, title)] movies, [(tmdb_id, title, episode_count)] shows),
    each in first-seen order, one entry per title."""
    movies: dict[int, str] = {}
    shows: dict[int, list] = {}
    for media_type, tmdb_id, title, _season, _episode in rows:
        if media_type == "movie":
            movies.setdefault(tmdb_id, title)
        else:
            shows.setdefault(tmdb_id, [title, 0])[1] += 1
    return ([(i, t) for i, t in movies.items()],
            [(i, v[0], v[1]) for i, v in shows.items()])


def _label(prefix: str, title: str) -> str:
    title = title if len(title) <= 40 else title[:39] + "…"
    return f"{prefix} {title}"


async def _build(seerr, rows: list[tuple], slot: str
                 ) -> Optional[tuple[str, InlineKeyboardMarkup]]:
    movies, shows = _group(rows)
    entries = ([("movie", i, t, None) for i, t in movies]
               + [("tv", i, t, n) for i, t, n in shows])
    if not entries:
        return None
    shown, extra = entries[:DIGEST_ENTRIES_MAX], entries[DIGEST_ENTRIES_MAX:]
    lines = [f"🆕 <b>New on the server</b>\n{slot.capitalize()} Digest"]
    section = None
    keyboard = []
    for media_type, tmdb_id, title, count in shown:
        if section != media_type:
            section = media_type
            lines.append("\n🎬 <b>Movies</b>" if media_type == "movie"
                         else "\n📺 <b>Shows</b>")
        if count is None:
            lines.append(f"• {html.escape(title)}")
        else:
            word = "episode" if count == 1 else "episodes"
            lines.append(f"• {html.escape(title)}: {count} new {word}")
        watch = await watch_now_button(seerr, media_type, tmdb_id)
        if watch is not None:
            keyboard.append([InlineKeyboardButton(
                _label("▶️", title), url=watch.url)])
        else:
            keyboard.append([InlineKeyboardButton(
                _label("ℹ️", title),
                callback_data=f"{DIGEST_INFO}:{media_type}:{tmdb_id}")])
    if extra:
        lines.append(f"\n…and {len(extra)} more.")
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


async def send_digest(app, slot: str, start: datetime, end: datetime) -> int:
    """Send the Digest of what was added in [start, end) to every Linked
    user who ticked `slot`. Returns how many DMs went out; an empty period
    sends nothing."""
    store = app.bot_data["store"]
    rows = await store.list_new_content_between(db_time(start), db_time(end))
    if not rows:
        return 0
    users = await store.list_digest_users(slot)
    if not users:
        return 0
    built = await _build(app.bot_data.get("seerr"), rows, slot)
    if built is None:
        return 0
    text, markup = built
    sent = 0
    for chat_id in users:
        try:
            await app.bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=markup)
            sent += 1
        except Exception:
            logger.exception("Digest to telegram_id=%d failed", chat_id)
        await asyncio.sleep(0.04)
    return sent


async def run_digest_if_due(app, now: Optional[datetime] = None) -> int:
    """Send each Digest slot that is due and return how many DMs went out.
    A slot is due when the Digest switch and the slot's switch are on, `now`
    is inside its hour (on its day for Weekly and Monthly), and its sent mark
    is not from this hour. It covers from its previous send (or its natural
    length on a first run) to `now`, and the mark is set to `now` before any
    DM goes out."""
    now = now or now_local(zone_of(app.bot_data))
    cfg = app.bot_data["settings_store"].settings
    if not cfg.digest_enabled:
        return 0
    store = app.bot_data["store"]
    total = 0
    for slot in SLOTS:
        if not slot_on(cfg, slot) or not _is_due(cfg, slot, now):
            continue
        mark = await store.get_poller_mark(SLOT_MARKS[slot])
        sent_end = _sent_end(mark, now)
        old_style = bool(mark) and (mark.startswith(COVERED_PREFIX)
                                    or _mark_date(mark) is not None)
        if _sent_this_hour(sent_end, now, bare_date=old_style):
            continue
        await store.set_poller_mark(SLOT_MARKS[slot], db_time(now))
        start = sent_end or _natural_start(slot, now)
        try:
            total += await send_digest(app, slot, start, now)
        except Exception:
            logger.exception("Digest %s failed", slot)
    return total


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
