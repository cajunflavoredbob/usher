"""The Account Hub's Notifications menu (/account, 🔔 Notifications).

The menu lists Subscriptions, Digest and Coming soon, and shows only what
this server has on. The Subscriptions page is the merged list in bot.subscriptions plus the
Automatic subscriptions switch kept here. The Digest page has one tick for
each frequency the Admin has on, each with its schedule in plain words, and the
number of titles one message lists (5, 10 or 20). The Coming soon page is the
same with its own ticks; the number of titles is one setting shared by both."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.callback_prefixes import (NOTICE_TOGGLE, NOTIFY_COMING_SOON,
                                   NOTIFY_DIGEST, NOTIFY_SUBS)
from bot.digest import SLOTS, is_linked, schedule_line, slot_on
from store import COMING_SOON_TICKS, DIGEST_TICKS, TITLE_CAPS
from bot.hub import (HubView, back_button, end_markup, register_hub, send_hub,
                     show_hub)
from bot.shared import (edit_or_send, follow_pings_off, record_btn,
                        subscription_dms_off, zone_of)

NOTIFICATIONS_HUB = "notifications"
# The ntg: names of the titles-per-message buttons, and the number each saves:
# the one place they are built (the page's buttons, the handler and its
# pattern in bot.app all read it).
CAP_TOGGLES = {f"cap_{n}": n for n in TITLE_CAPS}
# The same buttons on the Coming soon page: they save the same number and
# redraw that page.
COMING_SOON_CAP_TOGGLES = {f"cscap_{n}": n for n in TITLE_CAPS}


def subscriptions_live(bot_data) -> bool:
    """False only when the Admin has both Subscription DMs and new-episode
    pings off, so a Subscription can never reach anyone."""
    return not (subscription_dms_off(bot_data) and follow_pings_off(bot_data))


def digest_live(bot_data) -> bool:
    """True while the Digest switch is on and the Admin offers at least one
    frequency."""
    cfg = bot_data["settings_store"].settings
    return bool(cfg.digest_enabled) and any(slot_on(cfg, s) for s in SLOTS)


def coming_soon_live(bot_data) -> bool:
    """True while the Coming soon switch is on and the Admin offers at least
    one frequency."""
    cfg = bot_data["settings_store"].settings
    return bool(cfg.coming_soon_enabled) and any(slot_on(cfg, s) for s in SLOTS)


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
                                            callback_data=NOTIFY_COMING_SOON))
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


async def _show_ticks_page(update, ctx, title: str, blurb: str, ticks: dict,
                           cap_toggles: dict) -> None:
    """A page with a tick for each frequency the Admin has on, with its
    schedule in plain words, a row of title-count buttons (5, 10, 20) with
    the user's choice marked, and the back button."""
    uid = update.effective_user.id
    prefs = await ctx.bot_data["store"].get_prefs(uid)
    cap = await ctx.bot_data["store"].get_title_cap(uid)
    cfg = ctx.bot_data["settings_store"].settings
    zone = zone_of(ctx.bot_data)
    text = (f"{title}\n\n{blurb} Tick how often you want it, and how many "
            "titles one message shows.")
    rows = [[InlineKeyboardButton(
        f"{'✅' if prefs[ticks[slot]] else '⬜'} "
        f"{schedule_line(cfg, slot, zone)}",
        callback_data=f"{NOTICE_TOGGLE}:{ticks[slot]}")]
        for slot in SLOTS if slot_on(cfg, slot)]
    caps = [InlineKeyboardButton(f"{'✅ ' if n == cap else ''}{n}",
                                 callback_data=f"{NOTICE_TOGGLE}:{name}")
            for name, n in cap_toggles.items()]
    markup = InlineKeyboardMarkup(rows + [caps, [back_button(NOTIFICATIONS_HUB)]])
    sent = await edit_or_send(update.callback_query, text, reply_markup=markup,
                              parse_mode="HTML")
    record_btn(ctx.application, uid, sent)


async def _show_digest_page(update, ctx) -> None:
    """Show the Digest page with its frequency ticks and title count."""
    await _show_ticks_page(
        update, ctx, "📰 <b>Digest</b>",
        "A message listing the new movies and shows added to the server "
        "since your last one.", DIGEST_TICKS, CAP_TOGGLES)


async def _show_coming_soon_page(update, ctx) -> None:
    await _show_ticks_page(
        update, ctx, "⏳ <b>Coming soon</b>",
        "A message listing the titles Requested on this server that are not "
        "here yet, since your last one.", COMING_SOON_TICKS,
        COMING_SOON_CAP_TOGGLES)


async def notify_digest(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifications menu "Digest": the page with a tick for each frequency the Admin has on. The menu opens
    instead when the server has the Digest off or the user is not linked."""
    await update.callback_query.answer()
    if digest_live(ctx.bot_data) and await is_linked(
            ctx, update.effective_user.id):
        await _show_digest_page(update, ctx)
    else:
        await show_hub(update, ctx, NOTIFICATIONS_HUB)


async def notify_coming_soon(update: Update,
                             ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifications menu "Coming soon": its page. The menu opens instead
    when the server has Coming soon off or the user is not linked."""
    await update.callback_query.answer()
    if coming_soon_live(ctx.bot_data) and await is_linked(
            ctx, update.effective_user.id):
        await _show_coming_soon_page(update, ctx)
    else:
        await show_hub(update, ctx, NOTIFICATIONS_HUB)


async def notify_open(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """An intro's settings button: the Notifications menu as a new message,
    so the message the button sits on stays."""
    await update.callback_query.answer()
    await send_hub(update, ctx, NOTIFICATIONS_HUB)


async def notice_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """A switch or tick tap: ntg:auto (Automatic subscriptions), ntg:digest_daily,
    ntg:digest_weekly or ntg:digest_monthly (a Digest frequency tick),
    ntg:coming_soon_daily, ntg:coming_soon_weekly or ntg:coming_soon_monthly
    (a Coming soon tick), ntg:cap_5, ntg:cap_10 or ntg:cap_20 (how many titles
    one message lists, from the Digest page), ntg:cscap_5, ntg:cscap_10 or
    ntg:cscap_20 (the same setting, from the Coming soon page), or ntg:digest
    (an old Notices card's Digest switch, which only opens the Digest page).
    An unlinked user, an unknown toggle, or a page whose message type the
    server has off opens the menu and changes nothing. A tick for a frequency
    the Admin has off changes nothing and redraws the page. A cap tap saves
    that number and redraws the page it came from; a tick flips and redraws
    its own page; the Automatic subscriptions switch flips and redraws the
    Subscriptions page. Without a watch stats connection the Automatic
    subscriptions tap flips nothing and redraws the Subscriptions page."""
    from bot.subscriptions import render_subscriptions_again
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    name = q.data.split(":", 1)[1]
    digest_ticks = {col: slot for slot, col in DIGEST_TICKS.items()}
    soon_ticks = {col: slot for slot, col in COMING_SOON_TICKS.items()}
    on_soon_page = (name in soon_ticks or name in COMING_SOON_CAP_TOGGLES)
    live = coming_soon_live if on_soon_page else digest_live
    if (name not in ("auto", "digest", *digest_ticks, *soon_ticks,
                     *CAP_TOGGLES, *COMING_SOON_CAP_TOGGLES)
            or not await is_linked(ctx, uid)
            or (name != "auto" and not live(ctx.bot_data))):
        await show_hub(update, ctx, NOTIFICATIONS_HUB)
        return
    store = ctx.bot_data["store"]
    if name == "auto":
        if auto_subscribe_live(ctx.bot_data):
            prefs = await store.get_prefs(uid)
            await store.set_pref(uid, "auto_follow", not prefs["auto_follow"])
        await render_subscriptions_again(update, ctx)
        return
    cfg = ctx.bot_data["settings_store"].settings
    caps = {**CAP_TOGGLES, **COMING_SOON_CAP_TOGGLES}
    if name in caps:
        await store.set_title_cap(uid, caps[name])
    ticks = {**digest_ticks, **soon_ticks}
    if name in ticks and slot_on(cfg, ticks[name]):
        prefs = await store.get_prefs(uid)
        await store.set_pref(uid, name, not prefs[name])
    if on_soon_page:
        await _show_coming_soon_page(update, ctx)
    else:
        await _show_digest_page(update, ctx)
