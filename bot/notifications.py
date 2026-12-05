"""The Account Hub's Notifications menu (/account, 🔔 Notifications).

The menu lists Subscriptions, Digest and Coming soon, and shows only what
this server has on. The Subscriptions page is the merged list in
bot.subscriptions plus the Automatic subscriptions switch kept here. The
Digest and Coming soon pages are placeholders until their own tickets fill
them in."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.callback_prefixes import NOTICE_TOGGLE, NOTIFY_DIGEST, NOTIFY_SOON, NOTIFY_SUBS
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


def coming_soon_live(bot_data) -> bool:
    return bool(bot_data["settings_store"].settings.coming_soon_enabled)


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
    if coming_soon_live(ctx.bot_data):
        buttons.append(InlineKeyboardButton("⏳ Coming soon",
                                            callback_data=NOTIFY_SOON))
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


async def _placeholder(update, ctx, live: bool, text: str) -> None:
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    if not live or not await is_linked(ctx, uid):
        await show_hub(update, ctx, NOTIFICATIONS_HUB)
        return
    sent = await edit_or_send(q, text, reply_markup=end_markup(NOTIFICATIONS_HUB),
                              parse_mode="HTML")
    record_btn(ctx.application, uid, sent)


async def notify_digest(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifications menu "Digest": a placeholder page for now."""
    await _placeholder(update, ctx, digest_live(ctx.bot_data),
                       "📰 <b>Digest</b>\n\nThe Digest settings are coming soon.")


async def notify_soon(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifications menu "Coming soon": a placeholder page for now."""
    await _placeholder(update, ctx, coming_soon_live(ctx.bot_data),
                       "⏳ <b>Coming soon</b>\n\nThe Coming soon settings are "
                       "coming soon.")


async def notice_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """The Automatic subscriptions switch: flip it, redraw the Subscriptions
    page. Any other ntg tap (an old card's Digest switch) opens the menu."""
    from bot.subscriptions import render_subscriptions_again
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    if q.data != f"{NOTICE_TOGGLE}:auto" or not await is_linked(ctx, uid):
        await show_hub(update, ctx, NOTIFICATIONS_HUB)
        return
    if auto_subscribe_live(ctx.bot_data):
        store = ctx.bot_data["store"]
        prefs = await store.get_prefs(uid)
        await store.set_pref(uid, "auto_follow", not prefs["auto_follow"])
    await render_subscriptions_again(update, ctx)
