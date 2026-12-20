"""Users see one word, Subscribe (ADR 0010): what a Subscribe tap writes for
a movie and for a show, what Unsubscribe removes, how a show Followed before
this change reads, and the merged Subscriptions list."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from seerr import (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_BLOCKLISTED,
                   MEDIA_STATUS_PARTIALLY_AVAILABLE, MEDIA_STATUS_PENDING,
                   MediaResult)
from bot.follows import follow_add, follow_del
from bot.media_card import card_keyboard, send_detail_card
from bot.title_page import Viewer
from bot.subscriptions import (_render_subscriptions, subscription_add,
                               subscription_del, subscription_undo)

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999
SHOW = 1396
MOVIE = 550


def _store_ctx(store):
    store.get = AsyncMock(return_value=make_link(telegram_id=USER_ID))
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = store
    ctx.bot_data["seerr"].get_media_title.return_value = ("Title", "2008")
    return ctx


def _show_status(ctx, status):
    ctx.bot_data["seerr"].get_media_result.return_value = MediaResult(
        "tv", SHOW, "Title", "2008", None, status=status)


def _cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


async def test_subscribe_on_a_show_not_here_yet_writes_a_follow_and_a_subscription(
        fresh_store):
    ctx = _store_ctx(fresh_store)
    _show_status(ctx, MEDIA_STATUS_PENDING)
    await follow_add(make_update(callback_data=f"folad:{SHOW}",
                                 user_id=USER_ID), ctx)
    assert await fresh_store.is_following(USER_ID, SHOW)
    assert await fresh_store.has_subscription(USER_ID, "tv", SHOW)


async def test_subscribe_on_a_show_with_no_status_answer_writes_the_follow_only(
        fresh_store):
    ctx = _store_ctx(fresh_store)  # the harness answers None
    await follow_add(make_update(callback_data=f"folad:{SHOW}",
                                 user_id=USER_ID), ctx)
    assert await fresh_store.is_following(USER_ID, SHOW)
    assert not await fresh_store.has_subscription(USER_ID, "tv", SHOW)


async def test_subscribe_on_a_show_already_here_writes_a_follow_only(fresh_store):
    for status in (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_PARTIALLY_AVAILABLE,
                   MEDIA_STATUS_BLOCKLISTED):
        ctx = _store_ctx(fresh_store)
        _show_status(ctx, status)
        await follow_add(make_update(callback_data=f"folad:{SHOW}",
                                     user_id=USER_ID), ctx)
        assert await fresh_store.is_following(USER_ID, SHOW)
        assert not await fresh_store.has_subscription(USER_ID, "tv", SHOW)
        await follow_del(make_update(callback_data=f"foldl:{SHOW}",
                                     user_id=USER_ID), ctx)


async def test_subscribe_on_a_show_keeps_the_availability_row_when_a_lookup_fails(
        fresh_store):
    """Each of the three lookups failing alone still leaves a Follow and the
    availability row for a show that is not on the server."""
    for failing in ("get_media_title", "get_tv_seasons", "get_media_result"):
        ctx = _store_ctx(fresh_store)
        _show_status(ctx, MEDIA_STATUS_PENDING)
        getattr(ctx.bot_data["seerr"], failing).side_effect = RuntimeError("x")
        await follow_add(make_update(callback_data=f"folad:{SHOW}",
                                     user_id=USER_ID), ctx)
        assert await fresh_store.is_following(USER_ID, SHOW), failing
        assert await fresh_store.has_subscription(USER_ID, "tv", SHOW), failing
        await follow_del(make_update(callback_data=f"foldl:{SHOW}",
                                     user_id=USER_ID), ctx)


async def test_subscribe_on_a_movie_writes_a_subscription_and_swaps_the_button(
        fresh_store):
    from telegram import InlineKeyboardMarkup
    from bot.follows import subscribe_button
    ctx = _store_ctx(fresh_store)
    upd = make_update(callback_data=f"subadd:movie:{MOVIE}", user_id=USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[subscribe_button("movie", MOVIE, False)]])
    await subscription_add(upd, ctx)
    assert await fresh_store.has_subscription(USER_ID, "movie", MOVIE)
    assert not await fresh_store.is_following(USER_ID, MOVIE)
    assert _cbs(upd.callback_query.markup_edits[0]) == [f"subun:movie:{MOVIE}"]
    assert _texts(upd.callback_query.markup_edits[0]) == ["🔕 Unsubscribe"]


async def test_the_old_bell_tap_on_a_show_subscribes_like_the_new_button(
        fresh_store):
    ctx = _store_ctx(fresh_store)
    _show_status(ctx, MEDIA_STATUS_PENDING)
    await subscription_add(make_update(callback_data=f"subadd:tv:{SHOW}",
                                       user_id=USER_ID), ctx)
    assert await fresh_store.is_following(USER_ID, SHOW)
    assert await fresh_store.has_subscription(USER_ID, "tv", SHOW)


async def test_unsubscribe_on_a_show_removes_every_row_subscribe_wrote(
        fresh_store):
    ctx = _store_ctx(fresh_store)
    _show_status(ctx, MEDIA_STATUS_PENDING)
    await follow_add(make_update(callback_data=f"folad:{SHOW}",
                                 user_id=USER_ID), ctx)
    await follow_del(make_update(callback_data=f"foldl:{SHOW}",
                                 user_id=USER_ID), ctx)
    assert not await fresh_store.is_following(USER_ID, SHOW)
    assert not await fresh_store.has_subscription(USER_ID, "tv", SHOW)
    assert await fresh_store.list_subscriptions(USER_ID) == []


async def test_unsubscribe_on_a_movie_removes_the_subscription_and_swaps_back(
        fresh_store):
    from telegram import InlineKeyboardMarkup
    from bot.follows import subscribe_button
    await fresh_store.add_subscription(USER_ID, "movie", MOVIE, "Fight Club")
    ctx = _store_ctx(fresh_store)
    upd = make_update(callback_data=f"subun:movie:{MOVIE}", user_id=USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[subscribe_button("movie", MOVIE, True)]])
    await subscription_undo(upd, ctx)
    assert not await fresh_store.has_subscription(USER_ID, "movie", MOVIE)
    assert _cbs(upd.callback_query.markup_edits[0]) == [
        f"subadd:movie:{MOVIE}"]


async def test_an_unsubscribe_cannot_touch_another_users_rows(fresh_store):
    await fresh_store.add_subscription(7, "movie", MOVIE, "Fight Club")
    ctx = _store_ctx(fresh_store)
    await subscription_undo(make_update(callback_data=f"subun:movie:{MOVIE}",
                                        user_id=USER_ID), ctx)
    assert await fresh_store.has_subscription(7, "movie", MOVIE)


async def test_a_show_followed_before_this_change_reads_as_subscribed(
        fresh_store):
    show = MediaResult("tv", SHOW, "T", "2008", None)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Old follow")
    ctx = _store_ctx(fresh_store)
    await send_detail_card(ctx, USER_ID, show)
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert f"foldl:{SHOW}" in _cbs(kb)
    assert "🔕 Unsubscribe" in _texts(kb)


async def test_a_movie_card_shows_unsubscribe_once_subscribed(fresh_store):
    movie = MediaResult("movie", MOVIE, "T", "1999", None,
                        status=MEDIA_STATUS_PENDING)
    ctx = _store_ctx(fresh_store)
    await send_detail_card(ctx, USER_ID, movie)
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert "🔔 Subscribe" in _texts(kb) and f"subadd:movie:{MOVIE}" in _cbs(kb)
    await fresh_store.add_subscription(USER_ID, "movie", MOVIE, "T")
    await send_detail_card(ctx, USER_ID, movie)
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert "🔕 Unsubscribe" in _texts(kb) and f"subun:movie:{MOVIE}" in _cbs(kb)


def test_a_card_has_one_subscribe_button_whatever_the_title():
    for media_type in ("movie", "tv"):
        r = MediaResult(media_type, 5, "T", "2008", None,
                        status=MEDIA_STATUS_PENDING)
        words = [t for t in _texts(card_keyboard(r, Viewer()))
                 if "ubscribe" in t]
        assert words == ["🔔 Subscribe"]


def test_an_available_movie_offers_no_subscribe():
    r = MediaResult("movie", 5, "T", "2008", None,
                    status=MEDIA_STATUS_AVAILABLE)
    assert not any("ubscribe" in t for t in _texts(card_keyboard(r, Viewer())))


def test_the_movie_button_says_when_subscription_dms_are_off():
    r = MediaResult("movie", 5, "T", "2008", None, status=MEDIA_STATUS_PENDING)
    assert "🔔 Subscribe (DMs off on this server)" in _texts(
        card_keyboard(r, Viewer(), dms_off=True))


async def test_the_list_shows_a_subscribed_show_once_and_unsubscribing_it_removes_both_rows(
        fresh_store):
    ctx = _store_ctx(fresh_store)
    _show_status(ctx, MEDIA_STATUS_PENDING)
    await follow_add(make_update(callback_data=f"folad:{SHOW}",
                                 user_id=USER_ID), ctx)
    await fresh_store.add_subscription(USER_ID, "movie", MOVIE, "Fight Club")
    upd = make_update(callback_data="rqhs", user_id=USER_ID)
    await _render_subscriptions(upd, ctx, upd.callback_query.message.reply_text,
                                user_id=USER_ID)
    sent = upd.callback_query.message.reply_calls[0]
    assert sent["text"].count("Title (2008)") == 1
    assert "Your Subscriptions (2)" in sent["text"]
    assert "unsubscribe" in sent["text"]
    show_cb = [c for c in _cbs(sent["reply_markup"]) if c.startswith("folrm")]
    assert len(show_cb) == 1
    from bot.follows import follow_remove
    await follow_remove(make_update(callback_data=show_cb[0],
                                    user_id=USER_ID), ctx)
    assert not await fresh_store.is_following(USER_ID, SHOW)
    assert not await fresh_store.has_subscription(USER_ID, "tv", SHOW)
    assert await fresh_store.has_subscription(USER_ID, "movie", MOVIE)


async def test_the_list_deletes_a_movie_row_by_its_id(fresh_store):
    await fresh_store.add_subscription(USER_ID, "movie", MOVIE, "Fight Club")
    sub_id = (await fresh_store.list_subscriptions(USER_ID))[0][0]
    ctx = _store_ctx(fresh_store)
    await subscription_del(make_update(callback_data=f"subdel:{sub_id}",
                                       user_id=USER_ID), ctx)
    assert await fresh_store.list_subscriptions(USER_ID) == []


async def test_a_show_followed_before_this_change_is_listed(fresh_store):
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    ctx = _store_ctx(fresh_store)
    upd = make_update(callback_data="rqhs", user_id=USER_ID)
    await _render_subscriptions(upd, ctx, upd.callback_query.message.reply_text,
                                user_id=USER_ID)
    assert "Breaking Bad" in upd.callback_query.message.reply_calls[0]["text"]


async def test_unsubscribing_a_movie_keeps_the_dms_off_note_on_the_swapped_button(
        fresh_store):
    from telegram import InlineKeyboardMarkup
    from bot.follows import subscribe_button
    await fresh_store.add_subscription(USER_ID, "movie", MOVIE, "Fight Club")
    ctx = _store_ctx(fresh_store)
    ctx.bot_data["settings_store"] = SimpleNamespace(
        settings=SimpleNamespace(tg_notify_subscriptions=False,
                                 tg_notify_follows=True))
    upd = make_update(callback_data=f"subun:movie:{MOVIE}", user_id=USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[subscribe_button("movie", MOVIE, True)]])
    await subscription_undo(upd, ctx)
    assert _texts(upd.callback_query.markup_edits[0]) == [
        "🔔 Subscribe (DMs off on this server)"]
