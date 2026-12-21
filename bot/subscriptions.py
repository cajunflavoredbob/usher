"""Subscriptions as users see them: the Subscribe button on a movie's detail
card, the one Subscriptions page (typed /subscriptions or /follows, the
Account, Notifications button, the Discover Hub's My subscriptions and old
Requests Hub buttons all show it, with the Automatic subscriptions switch
when the server has a watch stats connection and the person is Linked, and a
back row to the Hub it was opened from, Notifications for a typed command,
plus a button that opens Discover when it was not opened from there). A
person who is not Linked is sent to link first, or, with a list left over,
keeps it without the switch (see _hub_rows). Also the MEDIA_AVAILABLE fan-out
consumer.

The list merges the two stores behind Subscribe (ADR 0010): availability
rows and Follows, a show once. Strictly per-user: a user only ever sees their
own list, unsubscribe only works on their own rows, and nothing anywhere
shows who else (or how many others) subscribed to a title. The availability
row is one-shot: consumed on the first availability event so re-adds and
auto-fix replacements can't re-fire."""
from __future__ import annotations

import html
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from seerr import SeerrClient
from store import UserStore

from bot.callback_prefixes import (DISCOVER_SUBS, FOLLOW_REMOVE, HUB_OPEN,
                                   SUBSCRIPTION_DEL)
from bot.digest import is_linked
from bot.discover_hub import DISCOVER_HUB
from bot.follows import notice_markup, subscribe_show, swap_button
from bot.hub import back_button, end_markup, message_hub
from bot.notifications import NOTIFICATIONS_HUB, auto_switch_buttons
from bot.shared import (
    DECRYPT_FAILED_MSG,
    SUBSCRIPTION_DMS_OFF,
    edit_or_send,
    force_end_flow_conversations,
    record_btn,
    require_seerr,
    subscription_dms_off,
    token_for,
    watch_now_button,
)
from bot.title_languages import schedule_title_languages

logger = logging.getLogger("usher")

# Leaves room under Telegram's 100-button keyboard limit for the back row,
# and keeps 60 long titles under the 4096-character message limit.
SUBSCRIPTIONS_SHOWN_MAX = 60


async def subscription_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Subscribe tap on a detail card. Linked users (and the admin) only: the
    card itself is visible to anyone, but standing notifications are an
    account-holder feature and an unlinked drive-by shouldn't grow the
    table. A show also gets a Follow (an old card's button lands here too)."""
    q = update.callback_query
    try:
        _, media_type, tmdb_id_s = q.data.split(":")
        tmdb_id = int(tmdb_id_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    if media_type == "tv":
        await subscribe_show(update, ctx, tmdb_id)
        return
    user_id = update.effective_user.id
    is_admin, token, decrypt_failed = await token_for(ctx, user_id)
    if not is_admin and not token:
        await q.answer(DECRYPT_FAILED_MSG if decrypt_failed
                       else "DM me /link first so I know who to notify.",
                       show_alert=True)
        return
    store: UserStore = ctx.bot_data["store"]
    # Answer BEFORE the Seerr title lookup: its retry chain can outlive the
    # callback query, and a late answer raises out of the handler. The row
    # is added first with a placeholder label, then given the real title.
    added = await store.add_subscription(user_id, media_type, tmdb_id,
                                         f"TMDb {tmdb_id}")
    if not added:
        await q.answer("Already subscribed. See /subscriptions.")
        await swap_button(q, media_type, tmdb_id, True,
                          subscription_dms_off(ctx.bot_data))
        return
    toast = "🔔 Subscribed. I'll DM you when it's available."
    if subscription_dms_off(ctx.bot_data):
        toast = f"🔔 Subscribed. {SUBSCRIPTION_DMS_OFF}"
    await q.answer(toast)
    await swap_button(q, media_type, tmdb_id, True,
                      subscription_dms_off(ctx.bot_data))
    schedule_title_languages(ctx.bot_data, media_type, tmdb_id, user_id)
    seerr: SeerrClient = ctx.bot_data["seerr"]
    try:
        title, year = await seerr.get_media_title(media_type, tmdb_id)
    except Exception:
        return
    label = f"{title} ({year})" if year else title
    await store.set_subscription_label(user_id, media_type, tmdb_id, label)


async def subscription_undo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Unsubscribe tap on a movie's detail card or notice."""
    q = update.callback_query
    try:
        _, media_type, tmdb_id_s = q.data.split(":")
        tmdb_id = int(tmdb_id_s)
    except (ValueError, IndexError):
        await q.answer()
        return
    store: UserStore = ctx.bot_data["store"]
    removed = await store.remove_subscription_for_title(
        update.effective_user.id, media_type, tmdb_id)
    await q.answer("🔕 Unsubscribed." if removed else "You weren't subscribed.")
    await swap_button(q, media_type, tmdb_id, False,
                      subscription_dms_off(ctx.bot_data))


async def cmd_subscriptions(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if await require_seerr(update, ctx) is None:
        return
    await _render_subscriptions(update, ctx, update.effective_message.reply_text,
                                user_id=update.effective_user.id)


async def subscriptions_hub(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Notifications menu's Subscriptions button (also an old Requests
    Hub Subscriptions or Follows button still in a chat) or the Discover
    Hub's My subscriptions: the merged list, edited into the tapped message,
    with the way back to the Hub it was opened from."""
    q = update.callback_query
    await q.answer()
    force_end_flow_conversations(ctx, update)
    hub = DISCOVER_HUB if q.data == DISCOVER_SUBS else NOTIFICATIONS_HUB
    if await require_seerr(update, ctx, reply_markup=end_markup(hub)) is None:
        return

    async def edit_into_hub(text, **kwargs):
        return await edit_or_send(q, text, **kwargs)

    await _render_subscriptions(update, ctx, edit_into_hub,
                                user_id=update.effective_user.id, hub=hub)


def _page_hub(message) -> str:
    """The Hub a Subscriptions page was opened from, read off the tapped
    message. Notifications is checked first: its page also holds Discover's
    open button."""
    return message_hub(message, (NOTIFICATIONS_HUB, DISCOVER_HUB)) or NOTIFICATIONS_HUB


async def _merged_list(store: UserStore, user_id: int) -> list[tuple]:
    """The user's Subscriptions as [(callback_data, media_type, title)], a
    show once however many rows it has: availability rows first, then
    Follows with no availability row."""
    subs = await store.list_subscriptions(user_id)
    follows = await store.list_follows(user_id)
    follow_by_tmdb = {tmdb_id: follow_id for follow_id, tmdb_id, _t in follows}
    entries: list[tuple] = []
    covered: set[int] = set()
    for sub_id, media_type, tmdb_id, title in subs:
        if media_type == "tv" and tmdb_id in follow_by_tmdb:
            # One entry for both rows; removing it clears both.
            data = f"{FOLLOW_REMOVE}:{follow_by_tmdb[tmdb_id]}"
            covered.add(tmdb_id)
        else:
            data = f"{SUBSCRIPTION_DEL}:{sub_id}"
        entries.append((data, media_type, title))
    for follow_id, tmdb_id, title in follows:
        if tmdb_id not in covered:
            entries.append((f"{FOLLOW_REMOVE}:{follow_id}", "tv", title))
    return entries


async def _hub_rows(ctx, user_id: int, hub: str,
                    linked: bool) -> list[list[InlineKeyboardButton]]:
    """The rows under the list: the Automatic subscriptions switch when the
    server can run it and the person is Linked, then the button that opens
    Discover (the back button itself when the page came from Discover) and the
    back button to `hub`. An unlinked person (rows survive an Unlink, and the
    Admin can Subscribe unlinked) gets no switch and no way back to the
    Notifications menu, which refuses them: the Admin keeps Discover, anyone
    else gets Account."""
    if not linked:
        if user_id != ctx.bot_data.get("admin_id"):
            return [[back_button("account")]]
        if hub != DISCOVER_HUB:
            return [[InlineKeyboardButton(
                "🔎 Discover", callback_data=f"{HUB_OPEN}:{DISCOVER_HUB}")]]
        return [[back_button(hub)]]
    switch = await auto_switch_buttons(ctx, user_id)
    last = [back_button(hub)]
    if hub != DISCOVER_HUB:
        last.insert(0, InlineKeyboardButton(
            "🔎 Discover", callback_data=f"{HUB_OPEN}:{DISCOVER_HUB}"))
    return ([switch] if switch else []) + [last]


async def _render_subscriptions(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                                reply_method, *, user_id: int,
                                hub: str = NOTIFICATIONS_HUB) -> None:
    """The one Subscriptions page, wherever it is opened from: the list (or
    the empty hint), the Automatic subscriptions switch when the server can
    run it and the person is Linked, the button that opens Discover and the
    back button to `hub`. An unlinked person with no Subscriptions gets "Link
    your Plex account first." instead, and one with a list gets it without
    the switch (see _hub_rows)."""
    store: UserStore = ctx.bot_data["store"]
    entries = await _merged_list(store, user_id)
    linked = await is_linked(ctx, user_id)
    if not entries and not linked:
        # Back to Discover only where Discover works for them (the Admin).
        back = (DISCOVER_HUB if hub == DISCOVER_HUB
                and user_id == ctx.bot_data.get("admin_id") else "account")
        sent = await reply_method(
            "Link your Plex account first.",
            reply_markup=InlineKeyboardMarkup([[back_button(back)]]))
        record_btn(ctx.application, user_id, sent)
        return
    if not entries:
        text = ("You have no Subscriptions. Open a title's page from "
                "Discover and tap Subscribe to get a DM when it becomes "
                "available.")
        if subscription_dms_off(ctx.bot_data):
            text = f"You have no Subscriptions. {SUBSCRIPTION_DMS_OFF}"
        sent = await reply_method(text, reply_markup=InlineKeyboardMarkup(
            await _hub_rows(ctx, user_id, hub, linked)))
        record_btn(ctx.application, user_id, sent)
        return
    total = len(entries)
    # Telegram caps a keyboard at 100 buttons and a message at 4096
    # characters; past that the send fails and the list can never be
    # trimmed. Show the first page and say how many more there are.
    entries = entries[:SUBSCRIPTIONS_SHOWN_MAX]
    lines = [f"🔔 Your Subscriptions ({total}):", ""]
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for n, (data, media_type, title) in enumerate(entries, start=1):
        type_emoji = "🎬" if media_type == "movie" else "📺"
        lines.append(f"{n}. {type_emoji} {html.escape(title)}")
        row.append(InlineKeyboardButton(f"❌ {n}", callback_data=data))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows += await _hub_rows(ctx, user_id, hub, linked)
    lines.append("")
    if total > len(entries):
        lines.append(f"Showing the first {len(entries)}. Remove some "
                     "to see the rest.")
    lines.append("❌ = unsubscribe")
    sent = await reply_method(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    record_btn(ctx.application, user_id, sent)


async def render_subscriptions_again(update: Update,
                                     ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Re-render the page into the tapped message after a removal or a
    switch tap, keeping its way back to the Hub it was opened from."""
    q = update.callback_query
    await _render_subscriptions(update, ctx, q.edit_message_text,
                                user_id=update.effective_user.id,
                                hub=_page_hub(q.message))


async def subscription_del(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """❌ n on the Subscriptions list for a title with an availability row
    and no Follow (a movie, or an old show row): remove that row, then
    re-render."""
    q = update.callback_query
    await q.answer()
    try:
        subscription_id = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        return
    user_id = update.effective_user.id
    store: UserStore = ctx.bot_data["store"]
    # Owner-scoped: a forged id belonging to someone else is a no-op. This
    # removes only the availability row. A show that also has a Follow is
    # listed under the Follow's button instead, which removes both.
    await store.remove_subscription(subscription_id, user_id)
    await render_subscriptions_again(update, ctx)


async def fan_out_availability(app, media_type: str, tmdb_id: int,
                               title_line: str,
                               already_notified: set[int]) -> None:
    """DM every subscriber of a now-available title (one-shot: rows are
    consumed atomically). Called from the MEDIA_AVAILABLE webhook handler;
    `already_notified` suppresses a double DM to the requester."""
    if not app.bot_data["settings_store"].settings.tg_notify_subscriptions:
        # Silenced class: leave the rows unconsumed so re-enabling the
        # toggle lets a later availability event deliver them.
        return
    store: UserStore = app.bot_data["store"]
    try:
        subscribers = await store.pop_subscribers(
            media_type, tmdb_id, app.bot_data.get("admin_id"))
    except Exception:
        logger.exception("subscription fan-out lookup failed")
        return
    body = "🔔 Now available in Plex!"
    if title_line:
        body += f"\n{html.escape(title_line)}"
    watch = None
    if any(c not in already_notified for c in subscribers):
        watch = await watch_now_button(app.bot_data.get("seerr"),
                                       media_type, tmdb_id)
    for chat_id in subscribers:
        if chat_id in already_notified:
            continue
        markup = await notice_markup(app.bot_data, media_type, tmdb_id,
                                     chat_id, watch)
        try:
            await app.bot.send_message(
                chat_id=chat_id, text=body, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=markup)
            logger.info("Notified subscriber telegram_id=%d of availability",
                        chat_id)
        except Exception as exc:
            logger.exception("Failed to DM subscriber telegram_id=%d", chat_id, exc_info=exc)
