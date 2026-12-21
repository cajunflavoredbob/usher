"""The Subscriptions page and /help's Account paragraph no longer point an
unlinked person at the Notifications menu, which refuses them."""
from __future__ import annotations

from unittest.mock import AsyncMock

import bot.link_flow  # noqa: F401  registers the account hub
from bot.help import build_help
from bot.subscriptions import _render_subscriptions
from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999


def _ctx(store, *, linked, auto=True):
    link = make_link(telegram_id=USER_ID) if linked else None
    store.get = AsyncMock(return_value=link)
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = store
    ctx.bot_data["tautulli"] = object() if auto else None
    return ctx


async def _page(ctx, user_id, hub="notifications"):
    upd = make_update(callback_data="ntsb", user_id=user_id)
    await _render_subscriptions(upd, ctx, upd.callback_query.message.reply_text,
                                user_id=user_id, hub=hub)
    return upd.callback_query.message.reply_calls[0]


def _cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


async def test_a_stranger_with_no_subscriptions_gets_the_link_first_answer(
        fresh_store):
    sent = await _page(_ctx(fresh_store, linked=False), USER_ID)
    assert sent["text"] == "Link your Plex account first."
    assert "Discover" not in " ".join(_texts(sent["reply_markup"]))


async def test_an_unlinked_admin_with_no_subscriptions_gets_the_same_answer(
        fresh_store):
    sent = await _page(_ctx(fresh_store, linked=False), ADMIN_ID)
    assert sent["text"] == "Link your Plex account first."


async def test_an_unlinked_admin_keeps_the_list_without_the_automatic_row(
        fresh_store):
    await fresh_store.add_subscription(ADMIN_ID, "movie", 550, "Fight Club")
    sent = await _page(_ctx(fresh_store, linked=False), ADMIN_ID)
    assert "Fight Club" in sent["text"]
    assert not any("Automatic" in t for t in _texts(sent["reply_markup"]))
    assert "ntg:auto" not in " ".join(_cbs(sent["reply_markup"]))
    # The Notifications menu refuses them, so no back button leads there.
    assert not any("Notifications" in t for t in _texts(sent["reply_markup"]))


async def test_an_unlinked_admin_opened_from_discover_keeps_that_way_back(
        fresh_store):
    await fresh_store.add_subscription(ADMIN_ID, "movie", 550, "Fight Club")
    sent = await _page(_ctx(fresh_store, linked=False), ADMIN_ID, hub="discover")
    assert any("Discover" in t for t in _texts(sent["reply_markup"]))


async def test_a_linked_user_still_gets_the_automatic_row(fresh_store):
    await fresh_store.add_subscription(USER_ID, "movie", 550, "Fight Club")
    sent = await _page(_ctx(fresh_store, linked=True), USER_ID)
    assert any("Automatic subscriptions" in t
               for t in _texts(sent["reply_markup"]))


async def test_help_leaves_notifications_out_for_an_unlinked_admin(fresh_store):
    ctx = _ctx(fresh_store, linked=False)
    text = await build_help(ctx, ADMIN_ID)
    assert "Notifications" not in text
    assert "Subscriptions" not in text.split("(/account)")[1]


async def test_help_still_names_notifications_for_a_linked_user(fresh_store):
    ctx = _ctx(fresh_store, linked=True)
    assert "Notifications" in await build_help(ctx, USER_ID)


async def test_an_unlinked_non_admin_with_a_list_gets_the_account_back_button(
        fresh_store):
    await fresh_store.add_subscription(USER_ID, "movie", 550, "Fight Club")
    sent = await _page(_ctx(fresh_store, linked=False), USER_ID)
    assert "Fight Club" in sent["text"]
    assert not any("Automatic" in t for t in _texts(sent["reply_markup"]))
    assert _texts(sent["reply_markup"])[-1:] == ["⬅️ Account"]


async def test_the_empty_page_from_discover_goes_back_to_discover_for_the_admin(
        fresh_store):
    sent = await _page(_ctx(fresh_store, linked=False), ADMIN_ID, hub="discover")
    assert sent["text"] == "Link your Plex account first."
    assert _texts(sent["reply_markup"]) == ["⬅️ Discover"]


async def test_the_empty_page_from_discover_goes_back_to_account_for_a_stranger(
        fresh_store):
    sent = await _page(_ctx(fresh_store, linked=False), USER_ID, hub="discover")
    assert _texts(sent["reply_markup"]) == ["⬅️ Account"]


async def test_help_for_an_unlinked_user_says_link_first_and_leaves_notifications_out(
        fresh_store):
    text = await build_help(_ctx(fresh_store, linked=False), USER_ID)
    assert text.startswith("Link your Plex account first")
    assert "Notifications" not in text


async def test_help_for_a_linked_admin_names_notifications(fresh_store):
    text = await build_help(_ctx(fresh_store, linked=True), ADMIN_ID)
    assert "Your Plex link and Notifications" in text
