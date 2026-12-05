"""The Account Hub's Notifications menu (/account, 🔔 Notifications).

The menu lists Subscriptions and Digest, and shows only what this server has
on. The Subscriptions page is the merged list in bot.subscriptions plus the
Automatic subscriptions switch kept here. The Digest page is one per-user
on/off switch until #132 replaces it. Coming soon gets its entry when #135
builds the page."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.callback_prefixes import NOTICE_TOGGLE, NOTIFY_DIGEST, NOTIFY_SUBS
from bot.digest import is_linked
from bot.hub import HubView, back_button, end_markup, register_hub, show_hub
from bot.shared import edit_or_send, follow_pings_off, record_btn, subscription_dms_off

NOTIFICATIONS_HUB = "notifications"


def subscriptions_live(bot_data) -> bool:
    """False only when the Admin has both Subscription DMs and new-episode
    pings off, so a Subscription can never reach anyone."""
    return not (subscription_dms_off(bot_data) and follow_pings_off(bot_data))


def digest_live(bot_data) -> bool:
    cfg = bot_data["settings_store"].settings
    return bool(cfg.digest_enabled and cfg.tg_notify_digest)


def auto_subscribe_live(bot_data) -> bool:
    """Automatic subscriptions read the watch stats, so they need that
    connection."""
    return bot_data.get("tautulli") is not None


async def auto_switch_buttons(ctx, user_id: int) -> list[InlineKeyboardButton]:
    """The Automatic subscriptions switch, or nothing when the server cannot
    run it."""
    if not auto_subscribe_live(ctx.bot_data):
        return []
    prefs = await ctx.bot_data["store"].get_prefs(user_id)
    state = "on" if prefs["auto_follow"] else "off"
    return [InlineKeyboardButton(f"➕ Automatic subscriptions: {state}",
                                 callback_data=f"{NOTICE_TOGGLE}:auto")]


async def render_notifications(update, ctx) -> HubView:
    if not await is_linked(ctx, update.effective_user.id):
        return HubView("Link your Plex account first.",
                       [back_button("account")])
    buttons = []
    if subscriptions_live(ctx.bot_data):
        buttons.append(InlineKeyboardButton("🔔 Subscriptions",
                                            callback_data=NOTIFY_SUBS))
    if digest_live(ctx.bot_data):
        buttons.append(InlineKeyboardButton("📰 Digest",
                                            callback_data=NOTIFY_DIGEST))
    if buttons:
        text = "🔔 <b>Notifications</b>\n\nPick what you want to manage."
    else:
        text = ("🔔 <b>Notifications</b>\n\n"
                "There is nothing to set right now.")
    buttons.append(back_button("account"))
    return HubView(text, buttons)


register_hub(NOTIFICATIONS_HUB, "Notifications", render_notifications)


async def account_notices(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Account Hub "Notifications" tap: open the menu."""
    await update.callback_query.answer()
    await show_hub(update, ctx, NOTIFICATIONS_HUB)


async def _show_digest_page(update, ctx) -> None:
    """The Digest page: one per-user on/off switch and the back button."""
    uid = update.effective_user.id
    prefs = await ctx.bot_data["store"].get_prefs(uid)
    state = "on" if prefs["digest"] else "off"
    text = ("📰 <b>Digest</b>\n\nA daily message listing what was added to "
            "the server the day before.")
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📰 Daily digest: {state}",
                              callback_data=f"{NOTICE_TOGGLE}:digest")],
        [back_button(NOTIFICATIONS_HUB)]])
    sent = await edit_or_send(update.callback_query, text, reply_markup=markup,
                              parse_mode="HTML")
    record_btn(ctx.application, uid, sent)


async def notify_digest(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifications menu "Digest": the page with its switch. The menu opens
    instead when the server has the Digest off or the user is not linked."""
    await update.callback_query.answer()
    if digest_live(ctx.bot_data) and await is_linked(
            ctx, update.effective_user.id):
        await _show_digest_page(update, ctx)
    else:
        await show_hub(update, ctx, NOTIFICATIONS_HUB)


async def notice_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A switch tap: ntg:auto (Automatic subscriptions) or ntg:digest (the
    Digest switch, an old Notices card's too). An unlinked user, an unknown
    switch, or a Digest the server has off opens the menu and changes
    nothing. Otherwise the switch flips and its page is redrawn: the
    Subscriptions page, or the Digest page. Without a watch stats connection
    the Automatic subscriptions tap flips nothing and redraws the
    Subscriptions page."""
    from bot.subscriptions import render_subscriptions_again
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    name = q.data.split(":", 1)[1]
    if (name not in ("auto", "digest") or not await is_linked(ctx, uid)
            or (name == "digest" and not digest_live(ctx.bot_data))):
        await show_hub(update, ctx, NOTIFICATIONS_HUB)
        return
    store = ctx.bot_data["store"]
    pref = "digest" if name == "digest" else "auto_follow"
    if name == "digest" or auto_subscribe_live(ctx.bot_data):
        prefs = await store.get_prefs(uid)
        await store.set_pref(uid, pref, not prefs[pref])
    if name == "digest":
        await _show_digest_page(update, ctx)
    else:
        await render_subscriptions_again(update, ctx)
