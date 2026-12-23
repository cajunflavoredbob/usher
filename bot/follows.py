"""Subscribe and Unsubscribe on a title. Users see one word; inside there are
two stores (ADR 0010).

A Subscribe on a show writes a Follow (a standing ask for each new episode)
and, when the show is not on the server yet, an availability row too (see
bot.subscriptions). A Subscribe on a movie writes only the availability row.
Unsubscribe removes every row Subscribe wrote.

Holds the Subscribe / Unsubscribe buttons, their tap handlers for shows, and
the helper that builds the keyboard of an availability notice (Watch now plus
Subscribe for a show). Strictly per user. Linked users and the Admin only."""
from __future__ import annotations

import logging
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from seerr import (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_BLOCKLISTED,
                   MEDIA_STATUS_PARTIALLY_AVAILABLE)

from bot.callback_prefixes import (FOLLOW_ADD, FOLLOW_DEL, FOLLOW_REMOVE,
                                   SUBSCRIPTION_ADD, SUBSCRIPTION_UNDO)
from bot.remaining import left_buttons, requestable_seasons
from bot.shared import (
    DECRYPT_FAILED_MSG,
    FOLLOW_PINGS_OFF,
    follow_pings_off,
    token_for,
)
from bot.title_languages import schedule_title_languages

logger = logging.getLogger("usher")

# A show on the server, wholly or partly, gets a Follow only: the availability
# row would never fire.
_ON_SERVER = (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_PARTIALLY_AVAILABLE,
              MEDIA_STATUS_BLOCKLISTED)


def _callbacks(media_type: str, tmdb_id: int) -> tuple[str, str]:
    """The (Subscribe, Unsubscribe) callback data of a title's button: a
    show's are the Follow callbacks, a movie's the availability ones."""
    if media_type == "tv":
        return f"{FOLLOW_ADD}:{tmdb_id}", f"{FOLLOW_DEL}:{tmdb_id}"
    return (f"{SUBSCRIPTION_ADD}:{media_type}:{tmdb_id}",
            f"{SUBSCRIPTION_UNDO}:{media_type}:{tmdb_id}")


def subscribe_button(media_type: str, tmdb_id: int, subscribed: bool,
                     name: Optional[str] = None,
                     label_note: str = "") -> InlineKeyboardButton:
    """Subscribe or Unsubscribe for a title. A show's button carries the
    Follow callbacks, a movie's the availability-row ones. `name`
    replaces the word, as in the numbered buttons of an automatic-subscription
    summary ("🔕 3"). `label_note` is appended to the Subscribe word."""
    add, delete = _callbacks(media_type, tmdb_id)
    if subscribed:
        return InlineKeyboardButton(f"🔕 {name or 'Unsubscribe'}",
                                    callback_data=delete)
    return InlineKeyboardButton(f"🔔 {name or 'Subscribe'}{label_note}",
                                callback_data=add)


def follow_button(tmdb_id: int, following: bool,
                  name: Optional[str] = None) -> InlineKeyboardButton:
    """The show's Subscribe or Unsubscribe button (its Follow callbacks)."""
    return subscribe_button("tv", tmdb_id, following, name)


def _button_name(text: str) -> Optional[str]:
    """The name a button was made with, or None for the plain labels."""
    name = text.split(" ", 1)[1] if " " in text else ""
    return (None if name.startswith(("Subscribe", "Unsubscribe")) or not name
            else name)


async def _may_subscribe(bot_data: dict, telegram_id: int) -> bool:
    if telegram_id == bot_data.get("admin_id"):
        return True
    link = await bot_data["store"].get(telegram_id)
    return link is not None and bool(link.plex_token)


async def subscribe_state(bot_data: dict, telegram_id: int, media_type: str,
                          tmdb_id: int) -> Optional[bool]:
    """Whether `telegram_id` is subscribed to the title: None when they may
    not subscribe (not Linked and not the Admin) or the lookup failed.
    notice_markup shows no button for None; a title page still offers
    Subscribe when its state calls for one (the tap asks them to /link). A
    show counts as subscribed with a Follow or an availability
    row, so a show Followed before Subscribe existed reads as subscribed."""
    try:
        if not await _may_subscribe(bot_data, telegram_id):
            return None
        store = bot_data["store"]
        if media_type == "tv" and await store.is_following(telegram_id, tmdb_id):
            return True
        return bool(await store.has_subscription(telegram_id, media_type,
                                                 tmdb_id))
    except Exception:
        logger.warning("Subscribe state lookup failed", exc_info=True)
        return None


async def follow_state(bot_data: dict, telegram_id: int,
                       tmdb_id: int) -> Optional[bool]:
    """`subscribe_state` for a show."""
    return await subscribe_state(bot_data, telegram_id, "tv", tmdb_id)


async def notice_markup(bot_data: dict, media_type: str, tmdb_id: int,
                        chat_id: int, watch_button) -> Optional[InlineKeyboardMarkup]:
    """Keyboard of an availability notice: Watch now when `watch_button` is
    given, and Subscribe or Unsubscribe beside it for a show, with Request
    remaining seasons, and Pick seasons when two or more are left, each on its
    own row (Request remaining seasons is left out for a viewer whose season
    limit is smaller than the seasons left)."""
    row = [watch_button] if watch_button else []
    rows = [row] if row else []
    if media_type == "tv" and tmdb_id:
        state = await follow_state(bot_data, chat_id, tmdb_id)
        if state is not None:
            row.append(follow_button(tmdb_id, state))
            if not rows:
                rows.append(row)
            left = await requestable_seasons(bot_data["seerr"], tmdb_id)
            for button in await left_buttons(bot_data, chat_id, tmdb_id, left):
                rows.append([button])
    return InlineKeyboardMarkup(rows) if rows else None


async def swap_button(q, media_type: str, tmdb_id: int,
                      subscribed: bool, dms_off: bool = False) -> None:
    """Replace the tapped message's Subscribe or Unsubscribe button for this
    title with the opposite one, leaving every other button alone. With
    `dms_off` a movie's Subscribe gets its "(DMs off on this server)" note,
    as on the detail card."""
    markup = getattr(q.message, "reply_markup", None)
    if markup is None:
        return
    ours = _callbacks(media_type, tmdb_id)
    note = (" (DMs off on this server)"
            if dms_off and media_type == "movie" else "")
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for btn in row:
            if getattr(btn, "callback_data", None) in ours:
                btn = subscribe_button(media_type, tmdb_id, subscribed,
                                       _button_name(btn.text or ""),
                                       label_note=note)
            new_row.append(btn)
        rows.append(new_row)
    try:
        await q.edit_message_reply_markup(
            reply_markup=InlineKeyboardMarkup(rows))
    except Exception:
        logger.debug("Subscribe button swap failed", exc_info=True)


def _tmdb_from(q) -> Optional[int]:
    try:
        return int(q.data.split(":")[1])
    except (ValueError, IndexError, AttributeError):
        return None


async def follow_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Subscribe tap on a show's detail card or availability notice."""
    tmdb_id = _tmdb_from(update.callback_query)
    if tmdb_id is None:
        await update.callback_query.answer()
        return
    await subscribe_show(update, ctx, tmdb_id)


async def subscribe_show(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                         tmdb_id: int) -> None:
    """Subscribe to a show: a Follow, plus an availability row when the show
    is not on the server yet."""
    q = update.callback_query
    user_id = update.effective_user.id
    is_admin, token, decrypt_failed = await token_for(ctx, user_id)
    if not is_admin and not token:
        await q.answer(DECRYPT_FAILED_MSG if decrypt_failed
                       else "DM me /link first so I know who to ping.",
                       show_alert=True)
        return
    store = ctx.bot_data["store"]
    # Answer before the lookups: the Seerr retry chain can outlive the
    # callback query. The rows go in first with a placeholder title.
    added = await store.add_follow(user_id, tmdb_id, 0, f"TMDb {tmdb_id}")
    if not added:
        toast = "Already subscribed."
    elif _pings_off(ctx):
        toast = f"🔔 Subscribed. {FOLLOW_PINGS_OFF}"
    else:
        toast = "🔔 Subscribed. I'll ping you for each new episode."
    await q.answer(toast)
    await swap_button(q, "tv", tmdb_id, True)
    if not added:
        return
    schedule_title_languages(ctx.bot_data, "tv", tmdb_id, user_id)
    seerr = ctx.bot_data["seerr"]
    label = f"TMDb {tmdb_id}"
    tvdb_id = 0
    try:
        title, year = await seerr.get_media_title("tv", tmdb_id)
        label = f"{title} ({year})" if year else title
    except Exception:
        logger.warning("Subscribe title lookup failed (tmdb=%s)", tmdb_id,
                       exc_info=True)
    try:
        _seasons, tvdb = await seerr.get_tv_seasons(tmdb_id)
        tvdb_id = tvdb or 0
    except Exception:
        logger.warning("Subscribe seasons lookup failed (tmdb=%s)", tmdb_id,
                       exc_info=True)
    if label != f"TMDb {tmdb_id}" or tvdb_id:
        await store.set_follow_info(user_id, tmdb_id, tvdb_id, label)
    # Only a known on-server status skips the availability row. A failed
    # lookup is unknown, so the row is written: the Subscribe must still send
    # the arrival ping. No answer at all (None) leaves the Follow alone.
    try:
        result = await seerr.get_media_result("tv", tmdb_id)
    except Exception:
        logger.warning("Subscribe status lookup failed (tmdb=%s)", tmdb_id,
                       exc_info=True)
        await store.add_subscription(user_id, "tv", tmdb_id, label)
        return
    if result is not None and (result.status or 0) not in _ON_SERVER:
        await store.add_subscription(user_id, "tv", tmdb_id, label)


def _pings_off(ctx) -> bool:
    return follow_pings_off(ctx.bot_data)


async def follow_del(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Unsubscribe tap on a show's detail card, notice or new-episode ping:
    removes the Follow and any availability row."""
    q = update.callback_query
    tmdb_id = _tmdb_from(q)
    if tmdb_id is None:
        await q.answer()
        return
    user_id = update.effective_user.id
    store = ctx.bot_data["store"]
    removed = await store.remove_follow(user_id, tmdb_id)
    removed_sub = await store.remove_subscription_for_title(user_id, "tv",
                                                            tmdb_id)
    await q.answer("🔕 Unsubscribed." if removed or removed_sub
                   else "You weren't subscribed.")
    await swap_button(q, "tv", tmdb_id, False)


async def follow_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """❌ n on the Subscriptions list for a show: Unsubscribe from it (the
    Follow and any availability row), then re-render."""
    from bot.subscriptions import render_subscriptions_again
    q = update.callback_query
    await q.answer()
    try:
        follow_id = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        return
    user_id = update.effective_user.id
    store = ctx.bot_data["store"]
    # Owner-scoped: a forged id belonging to someone else is a no-op.
    for fid, tmdb_id, _title in await store.list_follows(user_id):
        if fid == follow_id:
            await store.remove_subscription_for_title(user_id, "tv", tmdb_id)
            break
    await store.remove_follow_by_id(follow_id, user_id)
    await render_subscriptions_again(update, ctx)
