"""Tests for Account, Notifications: the menu, the one Subscriptions list with
its Automatic subscriptions switch, and the Digest page with its frequency
ticks, and the Coming soon page (#130, #132, #134, #135)."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ConversationHandler

from bot import hub
from bot import link_flow  # registers the Account Hub
from bot.callback_prefixes import (FOLLOW_REMOVE, NOTICE_TOGGLE,
                                   NOTIFY_COMING_SOON, NOTIFY_DIGEST,
                                   NOTIFY_OPEN, NOTIFY_SUBS,
                                   REQUESTS_FOLLOWS, REQUESTS_SUBSCRIPTIONS,
                                   SUBSCRIPTION_DEL)
from bot.notifications import (NOTIFICATIONS_HUB, account_notices, notice_toggle,
                               notify_coming_soon, notify_digest, notify_open)
from bot.subscriptions import (cmd_subscriptions, subscription_del,
                               subscriptions_hub)
from bot.follows import follow_remove

from tests._handler_harness import make_ctx, make_link, make_update

ADMIN_ID = 999
USER = 1
BACK_TO_ACCOUNT = ("⬅️ Account", f"{hub.HUB_OPEN}:account")
BACK_TO_MENU = ("⬅️ Notifications", f"{hub.HUB_OPEN}:{NOTIFICATIONS_HUB}")
DISCOVER_BUTTON = ("🔎 Discover", f"{hub.HUB_OPEN}:discover")


@pytest.fixture(autouse=True)
def _restore_hubs(monkeypatch):
    monkeypatch.setattr(hub, "HUBS", dict(hub.HUBS))


async def _link(store, telegram_id=USER):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token="tok", plex_uuid=f"u{telegram_id}",
        plex_username=f"p{telegram_id}")


def _ctx(store, *, digest=True, subs_dm=True, pings=True, watch_stats=True,
         coming_soon=False):
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.args = []
    ctx.bot_data["store"] = store
    cfg = ctx.bot_data["settings_store"].settings
    cfg.digest_enabled, cfg.coming_soon_enabled = digest, coming_soon
    cfg.tg_notify_subscriptions, cfg.tg_notify_follows = subs_dm, pings
    ctx.bot_data["tautulli"] = AsyncMock() if watch_stats else None
    return ctx


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


def _from_menu(upd):
    """Mark the tapped message as carrying the Notifications back button."""
    upd.callback_query.message.reply_markup = hub.end_markup(NOTIFICATIONS_HUB)
    return upd


async def _open_menu(ctx):
    upd = make_update(callback_data="accnt", user_id=USER)
    await account_notices(upd, ctx)
    edit = upd.callback_query.edits[-1]
    return edit["text"], _flat(edit["reply_markup"])


# --- the menu --------------------------------------------------------------

async def test_menu_shows_subscriptions_digest_and_coming_soon(fresh_store):
    await _link(fresh_store)
    text, buttons = await _open_menu(_ctx(fresh_store, coming_soon=True))
    assert text.startswith("🔔 <b>Notifications</b>")
    assert buttons == [
        ("🔔 Subscriptions", NOTIFY_SUBS), ("📰 Digest", NOTIFY_DIGEST),
        ("⏳ Coming soon", NOTIFY_COMING_SOON), BACK_TO_ACCOUNT]


async def test_menu_hides_coming_soon_when_the_server_has_it_off(fresh_store):
    await _link(fresh_store)
    _, buttons = await _open_menu(_ctx(fresh_store, coming_soon=False))
    assert NOTIFY_COMING_SOON not in [c for _, c in buttons]


async def test_menu_hides_coming_soon_when_every_slot_is_off(fresh_store):
    await _link(fresh_store)
    ctx = _ctx(fresh_store, coming_soon=True)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.daily_on = cfg.weekly_on = cfg.monthly_on = False
    _, buttons = await _open_menu(ctx)
    assert NOTIFY_COMING_SOON not in [c for _, c in buttons]


@pytest.mark.parametrize("kwargs,gone", [
    ({"digest": False}, NOTIFY_DIGEST),
    ({"subs_dm": False, "pings": False}, NOTIFY_SUBS),
])
async def test_menu_hides_what_the_server_has_off(fresh_store, kwargs, gone):
    await _link(fresh_store)
    text, buttons = await _open_menu(_ctx(fresh_store, **kwargs))
    callbacks = [c for _, c in buttons]
    assert gone not in callbacks
    assert len(callbacks) == 2  # one entry and the back button
    assert "off on this server" not in text


async def test_menu_keeps_subscriptions_while_either_message_class_is_on(fresh_store):
    await _link(fresh_store)
    for kwargs in ({"subs_dm": False}, {"pings": False}):
        _, buttons = await _open_menu(_ctx(fresh_store, **kwargs))
        assert NOTIFY_SUBS in [c for _, c in buttons]


async def test_menu_says_there_is_nothing_to_set_when_everything_is_off(fresh_store):
    await _link(fresh_store)
    text, buttons = await _open_menu(_ctx(
        fresh_store, digest=False, subs_dm=False, pings=False))
    assert "There is nothing to set right now." in text
    assert buttons == [BACK_TO_ACCOUNT]


async def test_menu_asks_an_unlinked_user_to_link_first(fresh_store):
    text, buttons = await _open_menu(_ctx(fresh_store))
    assert text == "Link your Plex account first."
    assert buttons == [BACK_TO_ACCOUNT]


# --- the Subscriptions page -----------------------------------------------

async def _page(ctx, data=NOTIFY_SUBS, handler=subscriptions_hub):
    upd = make_update(callback_data=data, user_id=USER)
    await handler(upd, ctx)
    edit = upd.callback_query.edits[-1]
    return upd, edit["text"], _flat(edit["reply_markup"])


async def test_subscriptions_page_lists_a_show_once_with_a_remove_button(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "tv", 1396, "Breaking Bad (2008)")
    await fresh_store.add_follow(USER, 1396, 0, "Breaking Bad (2008)")
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    await fresh_store.add_follow(USER, 1399, 0, "Game of Thrones (2011)")
    _, text, buttons = await _page(_ctx(fresh_store))
    assert text.count("Breaking Bad") == 1
    assert "Fight Club" in text and "Game of Thrones" in text
    assert "Your Subscriptions (3)" in text
    remove = [c for t, c in buttons if t.startswith("❌")]
    assert len(remove) == 3
    assert buttons[-1] == BACK_TO_MENU


async def test_removing_a_show_row_clears_both_stores_and_keeps_the_page(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "tv", 1396, "Breaking Bad (2008)")
    await fresh_store.add_follow(USER, 1396, 0, "Breaking Bad (2008)")
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    ctx = _ctx(fresh_store)
    _, _, buttons = await _page(ctx)
    follow_cb = next(c for _, c in buttons if c.startswith(FOLLOW_REMOVE))
    upd = _from_menu(make_update(callback_data=follow_cb, user_id=USER))
    await follow_remove(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert "Breaking Bad" not in edit["text"] and "Fight Club" in edit["text"]
    assert await fresh_store.list_follows(USER) == []
    assert [s[3] for s in await fresh_store.list_subscriptions(USER)] == [
        "Fight Club (1999)"]
    assert _flat(edit["reply_markup"])[-1] == BACK_TO_MENU


async def test_removing_a_movie_row_keeps_the_page_with_its_switch(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    await fresh_store.add_subscription(USER, "movie", 680, "Pulp Fiction (1994)")
    ctx = _ctx(fresh_store)
    _, _, buttons = await _page(ctx)
    del_cb = next(c for _, c in buttons if c.startswith(SUBSCRIPTION_DEL))
    upd = _from_menu(make_update(callback_data=del_cb, user_id=USER))
    await subscription_del(upd, ctx)
    shown = _flat(upd.callback_query.edits[-1]["reply_markup"])
    assert ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto") in shown
    assert shown[-1] == BACK_TO_MENU
    assert len(await fresh_store.list_subscriptions(USER)) == 1


async def test_subscriptions_page_has_the_automatic_switch_above_back(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    _, _, buttons = await _page(_ctx(fresh_store))
    assert buttons[-3:] == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


async def test_an_empty_subscriptions_page_still_has_the_switch_and_back(fresh_store):
    await _link(fresh_store)
    _, text, buttons = await _page(_ctx(fresh_store))
    assert text.startswith("You have no Subscriptions.")
    assert buttons == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


async def test_removing_the_last_row_keeps_the_switch_and_back_buttons(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    ctx = _ctx(fresh_store)
    _, _, buttons = await _page(ctx)
    del_cb = next(c for _, c in buttons if c.startswith(SUBSCRIPTION_DEL))
    upd = _from_menu(make_update(callback_data=del_cb, user_id=USER))
    await subscription_del(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("You have no Subscriptions.")
    assert _flat(edit["reply_markup"]) == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


async def test_removal_from_a_card_without_the_back_button_still_shows_the_page(
        fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    await fresh_store.add_subscription(USER, "movie", 680, "Pulp Fiction (1994)")
    ctx = _ctx(fresh_store)
    _, _, buttons = await _page(ctx)
    del_cb = next(c for _, c in buttons if c.startswith(SUBSCRIPTION_DEL))
    upd = make_update(callback_data=del_cb, user_id=USER)  # an old typed list
    await subscription_del(upd, ctx)
    shown = _flat(upd.callback_query.edits[-1]["reply_markup"])
    assert shown[-3:] == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


async def test_the_switch_is_hidden_without_a_watch_stats_connection(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    ctx = _ctx(fresh_store, watch_stats=False)
    _, text, buttons = await _page(ctx)
    assert NOTICE_TOGGLE not in " ".join(c for _, c in buttons)
    assert "Automatic" not in text and "off on this server" not in text
    assert buttons[-1] == BACK_TO_MENU
    upd = _from_menu(make_update(callback_data=f"{NOTICE_TOGGLE}:auto",
                                 user_id=USER))
    await notice_toggle(upd, ctx)
    assert (await fresh_store.get_prefs(USER))["auto_follow"] is True


async def test_the_switch_flips_and_the_page_shows_the_new_state(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    ctx = _ctx(fresh_store)
    assert (await fresh_store.get_prefs(USER))["auto_follow"] is True
    upd = _from_menu(make_update(callback_data=f"{NOTICE_TOGGLE}:auto",
                                 user_id=USER))
    await notice_toggle(upd, ctx)
    assert (await fresh_store.get_prefs(USER))["auto_follow"] is False
    edit = upd.callback_query.edits[-1]
    assert "Fight Club" in edit["text"]
    assert ("➕ Automatic subscriptions: off",
            f"{NOTICE_TOGGLE}:auto") in _flat(edit["reply_markup"])
    upd = _from_menu(make_update(callback_data=f"{NOTICE_TOGGLE}:auto",
                                 user_id=USER))
    await notice_toggle(upd, ctx)
    assert (await fresh_store.get_prefs(USER))["auto_follow"] is True


async def test_an_unlinked_user_cannot_flip_the_switch(fresh_store):
    ctx = _ctx(fresh_store)
    upd = _from_menu(make_update(callback_data=f"{NOTICE_TOGGLE}:auto",
                                 user_id=5))
    await notice_toggle(upd, ctx)
    assert (await fresh_store.get_prefs(5))["auto_follow"] is True
    assert upd.callback_query.edits[-1]["text"] == "Link your Plex account first."


async def test_the_page_without_the_set_up_service_says_so_with_back_to_menu(fresh_store):
    await _link(fresh_store)
    ctx = _ctx(fresh_store)
    ctx.bot_data["seerr"] = None
    upd = make_update(callback_data=NOTIFY_SUBS, user_id=USER)
    await subscriptions_hub(upd, ctx)
    reply = upd.callback_query.message.reply_calls[0]
    assert "isn't set up yet" in reply["text"]
    assert _flat(reply["reply_markup"]) == [BACK_TO_MENU]


async def test_the_subscriptions_button_ends_other_flows(fresh_store):
    await _link(fresh_store)
    ctx = _ctx(fresh_store)
    key = (100, USER)
    updates = []
    conv = SimpleNamespace(
        _get_key=lambda update: key, _conversations={key: 1},
        _update_state=lambda state, k: updates.append((state, k)),
        timeout_jobs={}, updates=updates)
    ctx.bot_data["flow_convs"] = [conv]
    await subscriptions_hub(make_update(callback_data=NOTIFY_SUBS,
                                        user_id=USER), ctx)
    assert updates == [(ConversationHandler.END, key)]


# --- typed commands and old buttons -------------------------------------------

async def test_typed_subscriptions_shows_the_same_page_with_switch_and_back(
        fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "tv", 1396, "Breaking Bad (2008)")
    await fresh_store.add_follow(USER, 1396, 0, "Breaking Bad (2008)")
    ctx = _ctx(fresh_store)
    typed = make_update(text="/follows", user_id=USER)
    await cmd_subscriptions(typed, ctx)
    reply = typed.effective_message.reply_calls[-1]
    assert reply["text"].count("Breaking Bad") == 1
    _, page_text, page_buttons = await _page(ctx)
    assert reply["text"] == page_text
    assert _flat(reply["reply_markup"]) == page_buttons
    assert page_buttons[-3:] == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


async def test_typed_empty_subscriptions_keeps_the_switch_and_back(fresh_store):
    await _link(fresh_store)
    typed = make_update(text="/subscriptions", user_id=USER)
    await cmd_subscriptions(typed, _ctx(fresh_store))
    reply = typed.effective_message.reply_calls[-1]
    assert reply["text"].startswith("You have no Subscriptions.")
    assert _flat(reply["reply_markup"]) == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


@pytest.mark.parametrize("data", [REQUESTS_SUBSCRIPTIONS, REQUESTS_FOLLOWS])
async def test_old_requests_hub_buttons_open_the_full_page(fresh_store, data):
    await _link(fresh_store)
    await fresh_store.add_subscription(USER, "movie", 550, "Fight Club (1999)")
    ctx = _ctx(fresh_store)
    _, text, buttons = await _page(ctx, data=data)
    _, page_text, page_buttons = await _page(ctx)
    assert (text, buttons) == (page_text, page_buttons)
    assert buttons[-3:] == [
        ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto"),
        DISCOVER_BUTTON, BACK_TO_MENU]


def test_follows_typed_opens_the_same_handler_as_subscriptions():
    src = Path("bot/app.py").read_text(encoding="utf-8")
    for command in ("subscriptions", "follows"):
        assert re.search(r'CommandHandler\("' + command
                         + r'", cmd_subscriptions\)', src), command


def test_every_route_to_the_subscriptions_page_is_one_registration():
    src = Path("bot/app.py").read_text(encoding="utf-8")
    assert len(re.findall(r"CallbackQueryHandler\(\s*subscriptions_hub", src)) == 1
    assert re.search(
        r'CallbackQueryHandler\(\s*subscriptions_hub,\s*pattern=\(fr"\^\('
        r'\{NOTIFY_SUBS\}\|\{REQUESTS_SUBSCRIPTIONS\}\|\{REQUESTS_FOLLOWS\}"'
        r'\s*fr"\|\{DISCOVER_SUBS\}\)\$"\)\)', src)
    assert REQUESTS_SUBSCRIPTIONS and REQUESTS_FOLLOWS


# --- the Digest page ---------------------------------------------------------

DAILY = f"{NOTICE_TOGGLE}:digest_daily"
WEEKLY = f"{NOTICE_TOGGLE}:digest_weekly"
MONTHLY = f"{NOTICE_TOGGLE}:digest_monthly"
CAPS = [("5", f"{NOTICE_TOGGLE}:cap_5"), ("✅ 10", f"{NOTICE_TOGGLE}:cap_10"),
        ("20", f"{NOTICE_TOGGLE}:cap_20")]


def _utc_ctx(store, **kwargs):
    ctx = _ctx(store, **kwargs)
    ctx.bot_data["settings_store"].settings.time_zone = "UTC"
    return ctx


async def test_digest_page_shows_each_offered_frequency_with_its_schedule(
        fresh_store):
    await _link(fresh_store)
    upd = make_update(callback_data=NOTIFY_DIGEST, user_id=USER)
    await notify_digest(upd, _utc_ctx(fresh_store))
    edit = upd.callback_query.edits[-1]
    assert "<b>Digest</b>" in edit["text"]
    assert "coming soon" not in edit["text"].lower()
    assert _flat(edit["reply_markup"]) == [
        ("⬜ Daily: every day at 6:00 PM UTC", DAILY),
        ("✅ Weekly: Sundays at 6:00 PM UTC", WEEKLY),
        ("⬜ Monthly: the 1st at 6:00 PM UTC", MONTHLY),
        *CAPS, BACK_TO_MENU]


async def test_digest_page_shows_only_the_frequencies_the_admin_has_on(
        fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.daily_on, cfg.monthly_on = False, False
    upd = make_update(callback_data=NOTIFY_DIGEST, user_id=USER)
    await notify_digest(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == [
        ("✅ Weekly: Sundays at 6:00 PM UTC", WEEKLY), *CAPS, BACK_TO_MENU]


async def test_a_cap_tap_saves_it_and_the_page_marks_it(fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store)
    upd = make_update(callback_data=f"{NOTICE_TOGGLE}:cap_5", user_id=USER)
    await notice_toggle(upd, ctx)
    assert await fresh_store.get_title_cap(USER) == 5
    flat = _flat(upd.callback_query.edits[-1]["reply_markup"])
    assert ("✅ 5", f"{NOTICE_TOGGLE}:cap_5") in flat
    assert ("10", f"{NOTICE_TOGGLE}:cap_10") in flat
    assert (await fresh_store.get_prefs(USER))["digest_weekly"] is True


async def test_a_cap_tap_from_an_unlinked_user_or_a_digest_off_changes_nothing(
        fresh_store):
    ctx = _utc_ctx(fresh_store)
    await notice_toggle(make_update(
        callback_data=f"{NOTICE_TOGGLE}:cap_20", user_id=USER), ctx)
    await _link(fresh_store)
    ctx.bot_data["settings_store"].settings.digest_enabled = False
    await notice_toggle(make_update(
        callback_data=f"{NOTICE_TOGGLE}:cap_20", user_id=USER), ctx)
    assert await fresh_store.get_title_cap(USER) == 10


async def test_a_tick_flips_and_the_page_shows_the_new_state(fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store)
    for want, mark in ((True, "✅"), (False, "⬜")):
        upd = make_update(callback_data=DAILY, user_id=USER)
        await notice_toggle(upd, ctx)
        assert (await fresh_store.get_prefs(USER))["digest_daily"] is want
        edit = upd.callback_query.edits[-1]
        assert "<b>Digest</b>" in edit["text"]
        assert _flat(edit["reply_markup"])[0] == (
            f"{mark} Daily: every day at 6:00 PM UTC", DAILY)
    assert (await fresh_store.get_prefs(USER))["digest_weekly"] is True


async def test_each_frequency_ticks_on_its_own(fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store)
    await notice_toggle(make_update(callback_data=WEEKLY, user_id=USER), ctx)
    await notice_toggle(make_update(callback_data=MONTHLY, user_id=USER), ctx)
    prefs = await fresh_store.get_prefs(USER)
    assert (prefs["digest_daily"], prefs["digest_weekly"],
            prefs["digest_monthly"]) == (False, False, True)


async def test_a_tick_works_without_a_watch_stats_connection(fresh_store):
    await _link(fresh_store)
    await notice_toggle(make_update(callback_data=DAILY, user_id=USER),
                             _ctx(fresh_store, watch_stats=False))
    assert (await fresh_store.get_prefs(USER))["digest_daily"] is True


async def test_a_tick_for_a_frequency_the_admin_has_off_changes_nothing(
        fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.daily_on = False
    upd = make_update(callback_data=DAILY, user_id=USER)
    await notice_toggle(upd, ctx)
    assert (await fresh_store.get_prefs(USER))["digest_daily"] is False
    assert all(c != DAILY
               for _, c in _flat(upd.callback_query.edits[-1]["reply_markup"]))


async def test_an_old_digest_switch_card_opens_the_page_and_changes_nothing(
        fresh_store):
    await _link(fresh_store)
    before = await fresh_store.get_prefs(USER)
    upd = make_update(callback_data=f"{NOTICE_TOGGLE}:digest", user_id=USER)
    await notice_toggle(upd, _utc_ctx(fresh_store))
    assert await fresh_store.get_prefs(USER) == before
    assert "<b>Digest</b>" in upd.callback_query.edits[-1]["text"]


@pytest.mark.parametrize("off", ["digest_enabled", "all_slots"])
async def test_a_digest_the_server_has_off_opens_the_menu_and_changes_nothing(
        fresh_store, off):
    await _link(fresh_store)
    ctx = _ctx(fresh_store)
    cfg = ctx.bot_data["settings_store"].settings
    if off == "digest_enabled":
        cfg.digest_enabled = False
    else:
        cfg.daily_on = cfg.weekly_on = cfg.monthly_on = False
    for handler, data in ((notify_digest, NOTIFY_DIGEST),
                          (notice_toggle, WEEKLY)):
        upd = make_update(callback_data=data, user_id=USER)
        await handler(upd, ctx)
        assert upd.callback_query.edits[-1]["text"].startswith(
            "🔔 <b>Notifications</b>")
    assert (await fresh_store.get_prefs(USER))["digest_weekly"] is True
    _, buttons = await _open_menu(ctx)
    assert NOTIFY_DIGEST not in [c for _, c in buttons]


async def test_an_unlinked_user_cannot_flip_a_tick(fresh_store):
    upd = make_update(callback_data=DAILY, user_id=5)
    await notice_toggle(upd, _ctx(fresh_store))
    assert (await fresh_store.get_prefs(5))["digest_daily"] is False
    assert upd.callback_query.edits[-1]["text"] == "Link your Plex account first."


# --- the settings button on a first Digest (#134) --------------------------------

async def test_the_intro_settings_button_opens_the_menu_as_a_new_message(
        fresh_store):
    await _link(fresh_store)
    upd = make_update(callback_data=NOTIFY_OPEN, user_id=USER)
    await notify_open(upd, _ctx(fresh_store))
    assert upd.callback_query.edits == []  # the Digest message stays
    sent = upd.callback_query.message.reply_calls[-1]
    assert sent["text"].startswith("🔔 <b>Notifications</b>")
    assert ("📰 Digest", NOTIFY_DIGEST) in _flat(sent["reply_markup"])


async def test_the_menu_the_settings_button_opens_is_recorded_for_its_buttons(
        fresh_store):
    await _link(fresh_store)
    ctx = _ctx(fresh_store)
    upd = make_update(callback_data=NOTIFY_OPEN, user_id=USER)
    await notify_open(upd, ctx)
    tapped = upd.callback_query.message
    recorded = ctx.application.bot_data["btn_msgs"][USER]
    assert [e["message_id"] for e in recorded] == [tapped.message_id + 1]


async def test_the_intro_settings_button_asks_an_unlinked_user_to_link(
        fresh_store):
    upd = make_update(callback_data=NOTIFY_OPEN, user_id=USER)
    await notify_open(upd, _ctx(fresh_store))
    sent = upd.callback_query.message.reply_calls[-1]
    assert sent["text"] == "Link your Plex account first."


# --- the Coming soon page (#135) ----------------------------------------------

SOON_DAILY = f"{NOTICE_TOGGLE}:coming_soon_daily"
SOON_WEEKLY = f"{NOTICE_TOGGLE}:coming_soon_weekly"
SOON_MONTHLY = f"{NOTICE_TOGGLE}:coming_soon_monthly"
SOON_CAPS = [("5", f"{NOTICE_TOGGLE}:cscap_5"),
             ("✅ 10", f"{NOTICE_TOGGLE}:cscap_10"),
             ("20", f"{NOTICE_TOGGLE}:cscap_20")]


async def _soon_page(ctx, data=NOTIFY_COMING_SOON):
    upd = make_update(callback_data=data, user_id=USER)
    await notify_coming_soon(upd, ctx)
    return upd, upd.callback_query.edits[-1]


async def test_coming_soon_page_shows_its_own_ticks_with_weekly_on(fresh_store):
    await _link(fresh_store)
    _, edit = await _soon_page(_utc_ctx(fresh_store, coming_soon=True))
    assert "<b>Coming soon</b>" in edit["text"]
    assert _flat(edit["reply_markup"]) == [
        ("⬜ Daily: every day at 6:00 PM UTC", SOON_DAILY),
        ("✅ Weekly: Sundays at 6:00 PM UTC", SOON_WEEKLY),
        ("⬜ Monthly: the 1st at 6:00 PM UTC", SOON_MONTHLY),
        *SOON_CAPS, BACK_TO_MENU]


async def test_a_coming_soon_tick_leaves_the_digest_ticks_alone(fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store, coming_soon=True)
    upd = make_update(callback_data=SOON_DAILY, user_id=USER)
    await notice_toggle(upd, ctx)
    prefs = await fresh_store.get_prefs(USER)
    assert prefs["coming_soon_daily"] is True
    assert (prefs["digest_daily"], prefs["digest_weekly"]) == (False, True)
    edit = upd.callback_query.edits[-1]
    assert "<b>Coming soon</b>" in edit["text"]
    assert ("✅ Daily: every day at 6:00 PM UTC", SOON_DAILY) in _flat(
        edit["reply_markup"])


async def test_a_digest_tick_leaves_the_coming_soon_ticks_alone(fresh_store):
    await _link(fresh_store)
    await notice_toggle(make_update(callback_data=DAILY, user_id=USER),
                        _utc_ctx(fresh_store, coming_soon=True))
    prefs = await fresh_store.get_prefs(USER)
    assert prefs["digest_daily"] is True
    assert (prefs["coming_soon_daily"], prefs["coming_soon_weekly"]) == (
        False, True)


async def test_a_coming_soon_cap_tap_saves_the_shared_number_and_stays_there(
        fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store, coming_soon=True)
    upd = make_update(callback_data=f"{NOTICE_TOGGLE}:cscap_20", user_id=USER)
    await notice_toggle(upd, ctx)
    assert await fresh_store.get_title_cap(USER) == 20
    edit = upd.callback_query.edits[-1]
    assert "<b>Coming soon</b>" in edit["text"]
    assert ("✅ 20", f"{NOTICE_TOGGLE}:cscap_20") in _flat(edit["reply_markup"])
    digest = make_update(callback_data=NOTIFY_DIGEST, user_id=USER)
    await notify_digest(digest, ctx)
    assert ("✅ 20", f"{NOTICE_TOGGLE}:cap_20") in _flat(
        digest.callback_query.edits[-1]["reply_markup"])


async def test_a_coming_soon_tick_for_a_frequency_the_admin_has_off_changes_nothing(
        fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store, coming_soon=True)
    ctx.bot_data["settings_store"].settings.daily_on = False
    upd = make_update(callback_data=SOON_DAILY, user_id=USER)
    await notice_toggle(upd, ctx)
    assert (await fresh_store.get_prefs(USER))["coming_soon_daily"] is False
    assert all(c != SOON_DAILY
               for _, c in _flat(upd.callback_query.edits[-1]["reply_markup"]))


@pytest.mark.parametrize("off", ["coming_soon_enabled", "all_slots"])
async def test_a_coming_soon_the_server_has_off_opens_the_menu_and_changes_nothing(
        fresh_store, off):
    await _link(fresh_store)
    ctx = _ctx(fresh_store, coming_soon=True)
    cfg = ctx.bot_data["settings_store"].settings
    if off == "coming_soon_enabled":
        cfg.coming_soon_enabled = False
    else:
        cfg.daily_on = cfg.weekly_on = cfg.monthly_on = False
    for handler, data in ((notify_coming_soon, NOTIFY_COMING_SOON),
                          (notice_toggle, SOON_DAILY),
                          (notice_toggle, f"{NOTICE_TOGGLE}:cscap_5")):
        upd = make_update(callback_data=data, user_id=USER)
        await handler(upd, ctx)
        assert upd.callback_query.edits[-1]["text"].startswith(
            "🔔 <b>Notifications</b>")
    prefs = await fresh_store.get_prefs(USER)
    assert prefs["coming_soon_daily"] is False
    assert await fresh_store.get_title_cap(USER) == 10


async def test_the_digest_off_does_not_hide_coming_soon_ticks(fresh_store):
    await _link(fresh_store)
    ctx = _utc_ctx(fresh_store, digest=False, coming_soon=True)
    await notice_toggle(make_update(callback_data=SOON_MONTHLY, user_id=USER),
                        ctx)
    assert (await fresh_store.get_prefs(USER))["coming_soon_monthly"] is True


async def test_an_unlinked_user_cannot_open_or_tick_coming_soon(fresh_store):
    upd, edit = await _soon_page(_ctx(fresh_store, coming_soon=True))
    assert edit["text"] == "Link your Plex account first."
    upd = make_update(callback_data=SOON_DAILY, user_id=5)
    await notice_toggle(upd, _ctx(fresh_store, coming_soon=True))
    assert (await fresh_store.get_prefs(5))["coming_soon_daily"] is False
