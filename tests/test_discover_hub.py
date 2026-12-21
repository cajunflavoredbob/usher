"""Tests for the Discover Hub (/discover): its buttons, its search (shared with
New request), the Trending and Coming this week lists going back to it, the
Subscriptions page going back to the Hub it was opened from, and the old
Requests Hub buttons that keep working (#160)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, ConversationHandler

from bot import hub
from bot.callback_prefixes import (DISCOVER_SEARCH, DISCOVER_SUBS,
                                   DISCOVER_TRENDING, DISCOVER_WEEK, HUB_OPEN,
                                   NOTICE_TOGGLE, REQUESTS_BEHALF,
                                   REQUESTS_FOLLOWS, REQUESTS_MINE,
                                   REQUESTS_NEW, REQUESTS_SUBSCRIPTIONS,
                                   REQUESTS_TRENDING, REQUESTS_WEEK)
from bot.coming_week import coming_week_hub
from bot.discover_cmd import cmd_trending, dv_category, trending_hub
from bot.discover_hub import DISCOVER_HUB, render_discover_hub
from bot.follows import follow_remove
from bot.notifications import NOTIFICATIONS_HUB, notice_toggle
from bot.request_flow import (_request_conversation, _request_timeout,
                              _start_draft_from_tap, discover_hub_search,
                              discover_start, request_cancel, request_hub_new,
                              request_pick_media, request_start,
                              request_submit, request_title)
from bot.requests_hub import REQUESTS_HUB
from bot.requests_hub import render_requests_hub
from bot.shared import RQ_DISCOVER_KEY, RQ_PICK_MEDIA, RQ_TITLE
from bot.subscriptions import (cmd_subscriptions, subscription_del,
                               subscriptions_hub)
from seerr import MediaResult

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999
STORE_USER_ID = 1  # the user in the real-store tests
BACK = ("⬅️ Discover", f"{HUB_OPEN}:discover")
RETRY_SEARCH = ("🔁 Try again", DISCOVER_SEARCH)
OPEN_DISCOVER = ("🔎 Discover", f"{HUB_OPEN}:discover")
BACK_TO_NOTIFICATIONS = ("⬅️ Notifications",
                         f"{HUB_OPEN}:{NOTIFICATIONS_HUB}")
AUTO_SWITCH = ("➕ Automatic subscriptions: on", f"{NOTICE_TOGGLE}:auto")


def _asks(user_id=USER_ID):
    return make_update(text="/discover", user_id=user_id)


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


def _cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _linked_ctx(**kwargs):
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID),
                   **kwargs)
    ctx.args = []
    return ctx


def _results(n=3):
    return [MediaResult("movie" if i % 2 == 0 else "tv", 100 + i,
                        f"Title {i + 1}", "2026", None)
            for i in range(n)]


def _from_discover(upd):
    upd.callback_query.message.reply_markup = hub.end_markup(DISCOVER_HUB)
    return upd


# --- the Hub -------------------------------------------------------------------

async def test_discover_hub_holds_search_trending_week_and_my_subscriptions():
    ctx = _linked_ctx()
    view = await render_discover_hub(_asks(), ctx)
    assert view.text.startswith("🔎 <b>Discover</b>")
    assert [(b.text, b.callback_data) for b in view.buttons] == [
        ("🔎 Search", DISCOVER_SEARCH), ("🔥 Trending", DISCOVER_TRENDING),
        ("🗓 Coming this week", DISCOVER_WEEK),
        ("🔔 My subscriptions", DISCOVER_SUBS)]


async def test_my_subscriptions_is_left_out_when_the_notifications_menu_would_leave_it_out():
    ctx = _linked_ctx()
    cfg = ctx.bot_data["settings_store"].settings
    cfg.tg_notify_subscriptions = False
    cfg.tg_notify_follows = False
    view = await render_discover_hub(_asks(), ctx)
    assert [b.callback_data for b in view.buttons] == [
        DISCOVER_SEARCH, DISCOVER_TRENDING, DISCOVER_WEEK]
    assert "My subscriptions" not in view.text


async def test_my_subscriptions_stays_when_only_one_of_the_two_dms_is_off():
    ctx = _linked_ctx()
    ctx.bot_data["settings_store"].settings.tg_notify_follows = False
    view = await render_discover_hub(_asks(), ctx)
    assert DISCOVER_SUBS in [b.callback_data for b in view.buttons]


async def test_typed_discover_without_a_title_opens_the_hub():
    ctx = _linked_ctx()
    upd = make_update(text="/discover", user_id=USER_ID)
    state = await discover_start(upd, ctx)
    assert state == ConversationHandler.END
    reply = upd.effective_message.reply_calls[0]
    assert reply["text"].startswith("🔎 <b>Discover</b>")
    assert [c for _, c in _flat(reply["reply_markup"])] == [
        DISCOVER_SEARCH, DISCOVER_TRENDING, DISCOVER_WEEK, DISCOVER_SUBS]
    ctx.bot_data["seerr"].get_my_permissions.assert_not_awaited()


async def test_the_discover_back_button_shows_the_hub():
    ctx = _linked_ctx()
    upd = make_update(callback_data=BACK[1], user_id=USER_ID)
    await hub.hub_open_callback(upd, ctx)
    assert upd.callback_query.edits[0]["text"].startswith(
        "🔎 <b>Discover</b>")


def test_the_menu_lists_discover_right_after_request_for_users_and_the_admin():
    from bot.app import _ADMIN_BOT_COMMANDS, _BOT_COMMANDS
    for menu in (_BOT_COMMANDS, _ADMIN_BOT_COMMANDS):
        names = [c for c, _ in menu]
        assert names.index("discover") == names.index("request") + 1


# --- the Requests Hub no longer holds the lists --------------------------------

async def test_requests_hub_holds_new_request_and_my_requests_for_a_user_who_is_not_the_admin():
    ctx = _linked_ctx()
    view = await render_requests_hub(
        make_update(text="/request", user_id=USER_ID), ctx)
    assert [b.callback_data for b in view.buttons] == [
        REQUESTS_NEW, REQUESTS_MINE]
    assert "Trending" not in view.text and "week" not in view.text


async def test_requests_hub_adds_request_for_someone_for_the_admin_only():
    ctx = _linked_ctx()
    upd = make_update(text="/request", user_id=ADMIN_ID)
    view = await render_requests_hub(upd, ctx)
    assert [b.callback_data for b in view.buttons] == [
        REQUESTS_NEW, REQUESTS_MINE, REQUESTS_BEHALF]
    assert "Trending" not in view.text and "week" not in view.text


# --- /discover <title> and the Hub's Search ------------------------------------

async def test_typed_discover_with_a_title_searches_at_once_without_a_hub():
    ctx = _linked_ctx()
    ctx.args = ["dune"]
    ctx.bot_data["seerr"].search.return_value = _results()
    upd = make_update(text="/discover dune", user_id=USER_ID)
    state = await discover_start(upd, ctx)
    assert state == RQ_PICK_MEDIA
    ctx.bot_data["seerr"].search.assert_awaited_once()
    assert ctx.bot_data["seerr"].search.call_args.args[0] == "dune"
    reply = upd.effective_message.reply_calls[0]
    assert reply["text"].startswith("Pick a title to open its page:")
    assert "request" not in reply["text"].split("\n")[0]
    cbs = _cbs(reply["reply_markup"])
    assert cbs[0].startswith("rqm:1:movie:100")
    assert not any(c.startswith(HUB_OPEN) for c in cbs)


async def test_typed_request_with_a_title_keeps_its_own_wording_after_a_discover():
    ctx = _linked_ctx()
    ctx.args = ["dune"]
    ctx.bot_data["seerr"].search.return_value = _results()
    await discover_start(make_update(text="/discover dune", user_id=USER_ID), ctx)
    assert ctx.user_data[RQ_DISCOVER_KEY]
    upd = make_update(text="/request dune", user_id=USER_ID)
    await request_start(upd, ctx)
    assert upd.effective_message.reply_calls[0]["text"].startswith(
        "Pick which one to request:")
    assert RQ_DISCOVER_KEY not in ctx.user_data


async def test_the_hub_search_asks_for_a_title_in_discover_wording():
    ctx = _linked_ctx()
    upd = make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID)
    state = await discover_hub_search(upd, ctx)
    assert state == RQ_TITLE
    assert hub.hub_origin(ctx) == DISCOVER_HUB
    assert upd.callback_query.edits[0]["text"] == (
        "What movie or show are you looking for? (Reply with the title, or /cancel.)")


async def test_the_hub_search_runs_the_new_request_search_and_shows_discover_results():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].search.return_value = _results()
    await discover_hub_search(
        make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID), ctx)
    upd = make_update(text="dune", user_id=USER_ID)
    state = await request_title(upd, ctx)
    assert state == RQ_PICK_MEDIA
    assert ctx.bot_data["seerr"].search.call_args.args[0] == "dune"
    reply = upd.effective_message.reply_calls[0]
    assert reply["text"].startswith("Pick a title to open its page:")


async def test_a_new_request_search_still_says_pick_which_one_to_request():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].search.return_value = _results()
    await request_hub_new(
        make_update(callback_data=REQUESTS_NEW, user_id=USER_ID), ctx)
    upd = make_update(text="dune", user_id=USER_ID)
    await request_title(upd, ctx)
    assert upd.effective_message.reply_calls[0]["text"].startswith(
        "Pick which one to request:")


async def test_the_hub_search_ends_back_at_discover_when_cancelled():
    ctx = _linked_ctx()
    await discover_hub_search(
        make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID), ctx)
    version = ctx.user_data.get("rq_search_version") or 0
    upd = make_update(callback_data=f"rqcancel:{version}", user_id=USER_ID)
    state = await request_cancel(upd, ctx)
    assert state == ConversationHandler.END
    edit = upd.callback_query.edits[0]
    assert edit["text"] == "Cancelled."
    assert _flat(edit["reply_markup"]) == [BACK]


async def test_a_failed_hub_search_offers_a_discover_try_again_and_back():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].search.side_effect = RuntimeError("boom")
    await discover_hub_search(
        make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID), ctx)
    upd = make_update(text="dune", user_id=USER_ID)
    state = await request_title(upd, ctx)
    assert state == ConversationHandler.END
    reply = upd.effective_message.reply_calls[0]
    assert reply["text"].startswith("Search failed.")
    assert _flat(reply["reply_markup"]) == [RETRY_SEARCH, BACK]


async def test_a_new_request_failure_keeps_its_own_try_again():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].search.side_effect = RuntimeError("boom")
    await request_hub_new(
        make_update(callback_data=REQUESTS_NEW, user_id=USER_ID), ctx)
    upd = make_update(text="dune", user_id=USER_ID)
    await request_title(upd, ctx)
    assert _flat(upd.effective_message.reply_calls[0]["reply_markup"])[0] == (
        "🔁 Try again", REQUESTS_NEW)


async def test_a_hub_search_that_times_out_offers_a_discover_try_again():
    ctx = _linked_ctx()
    await discover_hub_search(
        make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID), ctx)
    upd = make_update(text="x", user_id=USER_ID)
    state = await _request_timeout(upd, ctx)
    assert state == ConversationHandler.END
    kwargs = ctx.bot.send_message.call_args.kwargs
    assert kwargs["text"] == "⏱️ The search timed out."
    assert _flat(kwargs["reply_markup"]) == [RETRY_SEARCH, BACK]


async def test_a_typed_discover_search_that_times_out_names_discover():
    ctx = _linked_ctx()
    ctx.args = ["dune"]
    ctx.bot_data["seerr"].search.return_value = _results()
    await discover_start(make_update(text="/discover dune", user_id=USER_ID), ctx)
    await _request_timeout(make_update(text="x", user_id=USER_ID), ctx)
    assert ctx.bot.send_message.call_args.kwargs["text"] == (
        "⏱️ The /discover flow timed out. Start again with /discover.")


async def test_a_user_without_a_link_who_opens_search_is_told_to_link_first():
    ctx = make_ctx(admin_id=ADMIN_ID, link=None)
    ctx.args = []
    upd = make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID)
    state = await discover_hub_search(upd, ctx)
    assert state == ConversationHandler.END
    edit = upd.callback_query.edits[0]
    assert edit["text"] == "DM me /link first so I know which Plex account is yours."
    assert _flat(edit["reply_markup"]) == [BACK]
    assert RQ_DISCOVER_KEY not in ctx.user_data


async def test_a_user_without_a_link_who_types_discover_with_a_title_is_told_to_link_first():
    ctx = make_ctx(admin_id=ADMIN_ID, link=None)
    ctx.args = ["dune"]
    upd = make_update(text="/discover dune", user_id=USER_ID)
    state = await discover_start(upd, ctx)
    assert state == ConversationHandler.END
    assert upd.effective_message.reply_calls[0]["text"].startswith(
        "DM me /link first")
    ctx.bot_data["seerr"].search.assert_not_awaited()


async def test_a_user_without_a_link_who_opens_trending_is_told_to_link_first():
    ctx = make_ctx(admin_id=ADMIN_ID, link=None)
    upd = make_update(callback_data=DISCOVER_TRENDING, user_id=USER_ID)
    await trending_hub(upd, ctx)
    edit = upd.callback_query.edits[0]
    assert edit["text"] == "DM me /link first so I know which Plex account is yours."
    assert _flat(edit["reply_markup"]) == [BACK]
    ctx.bot_data["seerr"].discover.assert_not_awaited()


# --- Trending and its lists go back to Discover --------------------------------

async def test_trending_from_discover_ends_with_the_discover_back_button():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].discover.return_value = _results(7)
    upd = make_update(callback_data=DISCOVER_TRENDING, user_id=USER_ID)
    await trending_hub(upd, ctx)
    assert _flat(upd.callback_query.edits[0]["reply_markup"])[-1] == BACK


async def test_a_category_tap_on_a_list_from_discover_keeps_the_discover_back_button():
    ctx = _linked_ctx(user_data={"dv_version": 1})
    ctx.bot_data["seerr"].discover.return_value = _results(3)
    upd = _from_discover(make_update(callback_data="dvc:tv", user_id=USER_ID))
    await dv_category(upd, ctx)
    assert _flat(upd.callback_query.edits[0]["reply_markup"])[-1] == BACK


async def test_a_trending_number_opens_the_title_page_from_the_list_it_is_on():
    from bot.discover_cmd import dv_info
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].discover.return_value = [
        MediaResult("movie", 100, "Title 1", "2026", None,
                    poster_path="/p.jpg", overview="A thing happens.")]
    await trending_hub(make_update(callback_data=DISCOVER_TRENDING,
                                   user_id=USER_ID), ctx)
    listed = ctx.user_data["dv_version"]
    upd = make_update(callback_data=f"dvi:{listed}:movie:100", user_id=USER_ID)
    await dv_info(upd, ctx)
    assert "Title 1" in ctx.bot.send_photo.call_args.kwargs["caption"]


async def test_old_requests_hub_trending_button_opens_the_list_back_to_discover():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].discover.return_value = _results(7)
    upd = make_update(callback_data=REQUESTS_TRENDING, user_id=USER_ID)
    await trending_hub(upd, ctx)
    edit = upd.callback_query.edits[0]
    assert "🔥 Trending" in edit["text"]
    assert _flat(edit["reply_markup"])[-1] == BACK


async def test_typed_trending_has_no_back_button():
    ctx = _linked_ctx()
    ctx.bot_data["seerr"].discover.return_value = _results(7)
    upd = make_update(text="/trending", user_id=USER_ID)
    await cmd_trending(upd, ctx)
    cbs = _cbs(upd.effective_message.reply_calls[-1]["reply_markup"])
    assert not any(c.startswith(HUB_OPEN) for c in cbs)


# --- Coming this week goes back to Discover ------------------------------------

def _calendar_ctx():
    ctx = _linked_ctx()
    ctx.bot_data["sonarr"] = SimpleNamespace(
        get_calendar=AsyncMock(return_value=[]))
    ctx.bot_data["radarr"] = None
    return ctx


@pytest.mark.parametrize("data", [DISCOVER_WEEK, REQUESTS_WEEK,
                                  f"{REQUESTS_WEEK}:0:0"])
async def test_coming_this_week_ends_with_the_discover_back_button(data):
    upd = make_update(callback_data=data, user_id=USER_ID)
    await coming_week_hub(upd, _calendar_ctx())
    assert _flat(upd.callback_query.edits[-1]["reply_markup"])[-1] == BACK


async def test_coming_this_week_without_a_calendar_goes_back_to_discover():
    ctx = _linked_ctx()
    ctx.bot_data["sonarr"] = None
    ctx.bot_data["radarr"] = None
    upd = make_update(callback_data=DISCOVER_WEEK, user_id=USER_ID)
    await coming_week_hub(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == [BACK]


# --- the Subscriptions page goes back to the Hub it was opened from ------------

async def _link(store, telegram_id=STORE_USER_ID):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token="tok", plex_uuid=f"u{telegram_id}",
        plex_username=f"p{telegram_id}")


def _subs_ctx(store):
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.args = []
    ctx.bot_data["store"] = store
    ctx.bot_data["tautulli"] = MagicMock()
    return ctx


async def _open(ctx, data):
    upd = make_update(callback_data=data, user_id=STORE_USER_ID)
    await subscriptions_hub(upd, ctx)
    edit = upd.callback_query.edits[-1]
    return edit["text"], _flat(edit["reply_markup"])


async def test_my_subscriptions_opens_the_page_with_a_back_button_to_discover(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(STORE_USER_ID, "movie", 550, "Fight Club (1999)")
    text, buttons = await _open(_subs_ctx(fresh_store), DISCOVER_SUBS)
    assert "Fight Club" in text
    assert buttons[-2:] == [AUTO_SWITCH, BACK]
    assert OPEN_DISCOVER not in buttons


async def test_the_notifications_page_has_a_button_that_opens_discover_before_its_back_button(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(STORE_USER_ID, "movie", 550, "Fight Club (1999)")
    _, buttons = await _open(_subs_ctx(fresh_store), "ntsb")
    assert buttons[-3:] == [AUTO_SWITCH, OPEN_DISCOVER, BACK_TO_NOTIFICATIONS]


async def test_an_empty_page_has_the_discover_button_and_no_picture_button_hint(fresh_store):
    await _link(fresh_store)
    ctx = _subs_ctx(fresh_store)
    text, buttons = await _open(ctx, "ntsb")
    assert text.startswith("You have no Subscriptions.")
    assert "🖼" not in text and "/trending" not in text and "/request" not in text
    assert "Discover" in text and "Subscribe" in text
    assert buttons == [AUTO_SWITCH, OPEN_DISCOVER, BACK_TO_NOTIFICATIONS]
    text, buttons = await _open(ctx, DISCOVER_SUBS)
    assert buttons == [AUTO_SWITCH, BACK]


async def test_typed_subscriptions_goes_back_to_notifications_with_a_discover_button(fresh_store):
    await _link(fresh_store)
    typed = make_update(text="/subscriptions", user_id=STORE_USER_ID)
    await cmd_subscriptions(typed, _subs_ctx(fresh_store))
    buttons = _flat(typed.effective_message.reply_calls[-1]["reply_markup"])
    assert buttons[-2:] == [OPEN_DISCOVER, BACK_TO_NOTIFICATIONS]


async def test_an_unsubscribe_on_a_page_from_discover_goes_back_to_discover(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(STORE_USER_ID, "movie", 550, "Fight Club (1999)")
    await fresh_store.add_subscription(STORE_USER_ID, "movie", 551, "Other (2000)")
    ctx = _subs_ctx(fresh_store)
    _, buttons = await _open(ctx, DISCOVER_SUBS)
    sub_id = next(c for _, c in buttons if c.startswith("subdel:"))
    upd = _from_discover(make_update(callback_data=sub_id, user_id=STORE_USER_ID))
    await subscription_del(upd, ctx)
    shown = _flat(upd.callback_query.edits[-1]["reply_markup"])
    assert "Your Subscriptions (1)" in upd.callback_query.edits[-1]["text"]
    assert shown[-2:] == [AUTO_SWITCH, BACK]


async def test_an_unsubscribe_on_a_show_from_discover_goes_back_to_discover(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_follow(STORE_USER_ID, 1396, 0, "Breaking Bad (2008)")
    ctx = _subs_ctx(fresh_store)
    _, buttons = await _open(ctx, DISCOVER_SUBS)
    remove = next(c for _, c in buttons if c.startswith("folrm:"))
    upd = _from_discover(make_update(callback_data=remove, user_id=STORE_USER_ID))
    await follow_remove(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("You have no Subscriptions.")
    assert _flat(edit["reply_markup"]) == [AUTO_SWITCH, BACK]


async def test_an_automatic_subscriptions_tap_on_a_page_from_discover_goes_back_to_discover(fresh_store):
    await _link(fresh_store)
    ctx = _subs_ctx(fresh_store)
    upd = _from_discover(make_update(callback_data=f"{NOTICE_TOGGLE}:auto",
                                     user_id=STORE_USER_ID))
    await notice_toggle(upd, ctx)
    shown = _flat(upd.callback_query.edits[-1]["reply_markup"])
    assert shown[-1] == BACK
    assert OPEN_DISCOVER not in shown
    assert (await fresh_store.get_prefs(STORE_USER_ID))["auto_follow"] is False


async def test_an_unsubscribe_on_a_page_from_notifications_stays_on_notifications(fresh_store):
    await _link(fresh_store)
    await fresh_store.add_subscription(STORE_USER_ID, "movie", 550, "Fight Club (1999)")
    ctx = _subs_ctx(fresh_store)
    _, buttons = await _open(ctx, "ntsb")
    sub_id = next(c for _, c in buttons if c.startswith("subdel:"))
    upd = make_update(callback_data=sub_id, user_id=STORE_USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton(t, callback_data=c) for t, c in buttons[-2:]]])
    await subscription_del(upd, ctx)
    shown = _flat(upd.callback_query.edits[-1]["reply_markup"])
    assert shown[-2:] == [OPEN_DISCOVER, BACK_TO_NOTIFICATIONS]


# --- old buttons and routing ---------------------------------------------------

def _app(monkeypatch):
    import bot.app as app_mod
    monkeypatch.setattr(app_mod, "_build_clients_from_settings",
                        lambda app: None)
    settings = MagicMock()
    settings.settings.telegram_bot_token = "123:abc"
    settings.settings.admin_telegram_id = 1
    return app_mod._build_app(settings, b"secret", MagicMock(), MagicMock(),
                              Path("."), Path("settings.json"), ":memory:",
                              8080, "127.0.0.1")


def _handlers_for(app, data):
    """Names of the callbacks whose pattern matches `data`, in routing order."""
    found = []

    def walk(handler):
        if isinstance(handler, ConversationHandler):
            for h in handler.entry_points:
                walk(h)
        elif isinstance(handler, CallbackQueryHandler):
            pattern = handler.pattern
            if pattern is not None and pattern.match(data):
                found.append(handler.callback.__name__)

    for group in sorted(app.handlers):
        for h in app.handlers[group]:
            walk(h)
    return found


@pytest.mark.parametrize("data, name", [
    (DISCOVER_SEARCH, "discover_hub_search"),
    (DISCOVER_TRENDING, "trending_hub"),
    (REQUESTS_TRENDING, "trending_hub"),
    (DISCOVER_WEEK, "coming_week_hub"),
    (f"{DISCOVER_WEEK}:1:2", "coming_week_hub"),
    (REQUESTS_WEEK, "coming_week_hub"),
    (f"{REQUESTS_WEEK}:0:1", "coming_week_hub"),
    (DISCOVER_SUBS, "subscriptions_hub"),
    (REQUESTS_SUBSCRIPTIONS, "subscriptions_hub"),
    (REQUESTS_FOLLOWS, "subscriptions_hub"),
    ("rqfi:movie:100", "request_from_ticket"),
    ("dvi:3:movie:100", "dv_info"),
])
def test_new_and_old_buttons_reach_their_handlers(monkeypatch, data, name):
    assert name in _handlers_for(_app(monkeypatch), data)


def test_discover_search_and_the_typed_command_enter_the_request_conversation():
    conv = _request_conversation()
    patterns = {ep.pattern.pattern for ep in conv.entry_points
                if getattr(ep, "pattern", None) is not None}
    assert f"^{DISCOVER_SEARCH}$" in patterns
    commands = {c for ep in conv.entry_points
                for c in getattr(ep, "commands", ())}
    assert {"request", "discover"} <= commands


# --- the Hub's My subscriptions follows the Notifications rule -----------------

async def test_my_subscriptions_is_left_out_for_a_user_without_a_link():
    ctx = make_ctx(admin_id=ADMIN_ID, link=None)
    view = await render_discover_hub(_asks(), ctx)
    assert [b.callback_data for b in view.buttons] == [
        DISCOVER_SEARCH, DISCOVER_TRENDING, DISCOVER_WEEK]
    assert "My subscriptions" not in view.text


# --- a Request from a Discover search ends at Discover -------------------------

def _submit_ctx(hub_name=None, discover=False):
    ctx = _linked_ctx(user_data={
        "rq_media": {"type": "movie", "tmdb_id": 1, "title": "New Movie",
                     "year": "2026"},
        "rq_search_version": 1})
    ctx.bot_data["seerr"].create_request.return_value = SimpleNamespace(
        id=5, status=2, seasons=None)
    hub.set_hub_origin(ctx, hub_name)
    if discover:
        ctx.user_data[RQ_DISCOVER_KEY] = True
    return ctx


async def test_a_request_filed_from_a_discover_search_ends_with_the_discover_back_button():
    ctx = _submit_ctx(DISCOVER_HUB, discover=True)
    upd = make_update(callback_data="rqgo:1", user_id=USER_ID)
    await request_submit(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert "Approved" in edit["text"]
    assert _flat(edit["reply_markup"]) == [BACK]


async def test_a_request_filed_from_a_new_request_search_still_ends_at_requests():
    ctx = _submit_ctx(REQUESTS_HUB)
    upd = make_update(callback_data="rqgo:1", user_id=USER_ID)
    await request_submit(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == [
        ("⬅️ Requests", f"{HUB_OPEN}:{REQUESTS_HUB}")]


# --- a Discover flow names /discover when it ends ------------------------------

async def test_a_cancelled_typed_discover_search_says_to_start_over_with_discover():
    ctx = _linked_ctx()
    ctx.args = ["dune"]
    ctx.bot_data["seerr"].search.return_value = _results()
    await discover_start(make_update(text="/discover dune", user_id=USER_ID), ctx)
    upd = make_update(callback_data="rqcancel:1", user_id=USER_ID)
    await request_cancel(upd, ctx)
    assert upd.callback_query.edits[0]["text"] == (
        "Cancelled. /discover to start over.")


async def test_a_cancelled_typed_request_still_says_to_start_over_with_request():
    ctx = _linked_ctx()
    ctx.args = ["dune"]
    ctx.bot_data["seerr"].search.return_value = _results()
    await request_start(make_update(text="/request dune", user_id=USER_ID), ctx)
    upd = make_update(callback_data="rqcancel:1", user_id=USER_ID)
    await request_cancel(upd, ctx)
    assert upd.callback_query.edits[0]["text"] == (
        "Cancelled. /request to start over.")


async def test_a_shared_error_text_in_a_typed_discover_search_names_discover():
    ctx = _linked_ctx()
    ctx.args = ["dune"]
    ctx.bot_data["seerr"].search.return_value = _results()
    await discover_start(make_update(text="/discover dune", user_id=USER_ID), ctx)
    upd = make_update(callback_data="rqm:1:bad", user_id=USER_ID)
    await request_pick_media(upd, ctx)
    assert upd.callback_query.edits[0]["text"] == (
        "Couldn't parse selection. /discover to start over.")


# --- one place holds "this search is Discover" ----------------------------------

async def test_a_title_page_request_during_a_discover_search_keeps_it_a_discover_search():
    ctx = _linked_ctx()
    await discover_hub_search(
        make_update(callback_data=DISCOVER_SEARCH, user_id=USER_ID), ctx)
    conv = _request_conversation()
    ctx.application.bot_data["flow_convs"] = [conv]
    conv._conversations[(100, USER_ID)] = RQ_PICK_MEDIA
    upd = make_update(callback_data="tpr:movie:100", user_id=USER_ID)
    _start_draft_from_tap(upd, ctx, hub.hub_origin(ctx))
    await _request_timeout(make_update(text="x", user_id=USER_ID), ctx)
    kwargs = ctx.bot.send_message.call_args.kwargs
    assert kwargs["text"] == "⏱️ The search timed out."
    assert _flat(kwargs["reply_markup"]) == [RETRY_SEARCH, BACK]
