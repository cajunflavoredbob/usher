"""Tests for the Follow store behind Subscribe: the Subscribe / Unsubscribe
taps on a show, the store rules, the new-content poller and its mark, the
grouped new-episode pings, the notice keyboards and the merged
Subscriptions list."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from seerr import (MEDIA_STATUS_BLOCKLISTED, MEDIA_STATUS_PENDING,
                   MediaResult)
from bot.follows import follow_add, follow_del, follow_remove
from bot.media_card import card_keyboard, send_detail_card
from bot.title_page import Viewer
from bot.new_content import poll_new_content, send_follow_pings
from bot.requests_hub import render_requests_hub
from bot.subscriptions import _render_subscriptions, fan_out_availability

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999
SHOW = 1396


async def _link(store, telegram_id):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token="tok", plex_uuid=f"u{telegram_id}",
        plex_username=f"p{telegram_id}")


def _store_ctx(store):
    """A handler ctx over a real store whose `get` says USER_ID is Linked."""
    store.get = AsyncMock(return_value=make_link(telegram_id=USER_ID))
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = store
    return ctx


def _cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _btns(call):
    markup = call.kwargs.get("reply_markup")
    return [b for row in markup.inline_keyboard for b in row] if markup else []


# --- Follow / Unfollow taps ---------------------------------------------------

async def test_subscribe_tap_stores_one_follow_row(fresh_store):
    ctx = _store_ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2008")
    upd = make_update(callback_data=f"folad:{SHOW}", user_id=USER_ID)
    await follow_add(upd, ctx)
    await follow_add(make_update(callback_data=f"folad:{SHOW}", user_id=USER_ID), ctx)
    rows = await fresh_store.list_follows(USER_ID)
    assert [(r[1], r[2]) for r in rows] == [(SHOW, "Show (2008)")]
    assert await fresh_store.is_following(USER_ID, SHOW)


async def test_subscribe_tap_swaps_the_button_to_unsubscribe(fresh_store):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    ctx = _store_ctx(fresh_store)
    upd = make_update(callback_data=f"folad:{SHOW}", user_id=USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 Subscribe", callback_data=f"folad:{SHOW}")],
        [InlineKeyboardButton("🗑 Dismiss", callback_data="rqx")]])
    await follow_add(upd, ctx)
    assert _cbs(upd.callback_query.markup_edits[0]) == [f"foldl:{SHOW}", "rqx"]


async def test_unsubscribe_sets_removed_and_swaps_back(fresh_store):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Show")
    ctx = _store_ctx(fresh_store)
    upd = make_update(callback_data=f"foldl:{SHOW}", user_id=USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔕 Unsubscribe", callback_data=f"foldl:{SHOW}")]])
    await follow_del(upd, ctx)
    assert not await fresh_store.is_following(USER_ID, SHOW)
    assert _cbs(upd.callback_query.markup_edits[0]) == [f"folad:{SHOW}"]
    # The row stays, flagged removed, so an automatic follow can see it.
    assert await fresh_store.add_follow(USER_ID, SHOW, 0, "Show") is True


async def test_subscribe_gated_for_unlinked():
    ctx = make_ctx(admin_id=ADMIN_ID, link=None)
    upd = make_update(callback_data=f"folad:{SHOW}", user_id=USER_ID)
    await follow_add(upd, ctx)
    ctx.bot_data["store"].add_follow.assert_not_awaited()
    assert any(alert for _, alert in upd.callback_query.answers)


async def test_store_follow_is_unique_per_user_and_show(fresh_store):
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    assert await fresh_store.add_follow(1, SHOW, 0, "A") is True
    assert await fresh_store.add_follow(1, SHOW, 0, "A") is False
    assert await fresh_store.add_follow(2, SHOW, 0, "A") is True
    assert sorted(await fresh_store.list_followers(SHOW)) == [1, 2]
    # A forged id belonging to someone else is a no-op.
    follow_id = (await fresh_store.list_follows(1))[0][0]
    assert await fresh_store.remove_follow_by_id(follow_id, 2) is False
    assert await fresh_store.remove_follow_by_id(follow_id, 1) is True
    assert await fresh_store.list_followers(SHOW) == [2]


# --- Detail card and notices --------------------------------------------------

def test_card_keyboard_show_button_follows_the_viewers_state():
    show = MediaResult("tv", SHOW, "T", "2008", None,
                       status=MEDIA_STATUS_PENDING)
    movie = MediaResult("movie", 5, "T", "2008", None,
                        status=MEDIA_STATUS_PENDING)
    assert f"folad:{SHOW}" in _cbs(card_keyboard(show, Viewer()))
    assert f"foldl:{SHOW}" in _cbs(card_keyboard(show, Viewer(subscribed=True)))
    # A movie card uses the availability callbacks, never the show's.
    assert "subadd:movie:5" in _cbs(card_keyboard(movie, Viewer()))
    assert "subun:movie:5" in _cbs(card_keyboard(movie, Viewer(subscribed=True)))


async def test_detail_card_subscribe_depends_on_the_link_and_the_status():
    show = MediaResult("tv", SHOW, "T", "2008", None,
                       status=MEDIA_STATUS_PENDING)
    linked = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    await send_detail_card(linked, USER_ID, show)
    kb = linked.bot.send_message.call_args.kwargs["reply_markup"]
    assert f"folad:{SHOW}" in _cbs(kb)
    # An unlinked viewer of a show on its way still sees Subscribe (the tap
    # asks them to /link); no season is left to request in this test, so no
    # Request remaining seasons button.
    stranger = make_ctx(admin_id=ADMIN_ID, link=None)
    await send_detail_card(stranger, USER_ID, show)
    kb = stranger.bot.send_message.call_args.kwargs["reply_markup"]
    assert f"folad:{SHOW}" in _cbs(kb)
    assert not any(c.startswith("rqrem") for c in _cbs(kb))
    # A show that can't be requested offers nothing to subscribe to.
    blocked = MediaResult("tv", SHOW, "T", "2008", None,
                          status=MEDIA_STATUS_BLOCKLISTED)
    await send_detail_card(stranger, USER_ID, blocked)
    kb = stranger.bot.send_message.call_args.kwargs["reply_markup"]
    assert not any(c.startswith("fol") for c in _cbs(kb))
    assert not any(c.startswith("rqrem") for c in _cbs(kb))


async def test_group_detail_card_offers_subscribe_and_remaining_to_the_owner():
    """In a group the chat id is not the user id: the Link is looked up by
    the card's owner, so a Linked owner still gets both buttons."""
    from seerr import SeasonAvailability
    show = MediaResult("tv", SHOW, "T", "2008", None,
                       status=MEDIA_STATUS_PENDING)
    ctx = make_ctx(admin_id=ADMIN_ID)
    link = make_link(telegram_id=USER_ID)
    ctx.bot_data["store"].get = AsyncMock(
        side_effect=lambda tid: link if tid == USER_ID else None)
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, True)]
    group_id = -1001234567890
    await send_detail_card(ctx, group_id, show, owner_id=USER_ID)
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert f"folad:{SHOW}" in _cbs(kb)
    assert f"rqrem:{SHOW}" in _cbs(kb)


async def test_show_availability_notice_has_watch_now_and_subscribe():
    app = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID)).application
    app.bot_data["seerr"].get_media_url.return_value = "https://plex.example/x"
    app.bot_data["store"].pop_subscribers.return_value = [USER_ID]
    await fan_out_availability(app, "tv", SHOW, "📺 Show", set())
    buttons = _btns(app.bot.send_message.call_args)
    assert [b.text for b in buttons] == ["▶️ Watch now", "🔔 Subscribe"]


async def test_notice_shows_unsubscribe_when_already_subscribed():
    app = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID)).application
    app.bot_data["store"].is_following.return_value = True
    app.bot_data["store"].pop_subscribers.return_value = [USER_ID]
    await fan_out_availability(app, "tv", SHOW, "📺 Show", set())
    assert [b.callback_data for b in _btns(app.bot.send_message.call_args)] == [
        f"foldl:{SHOW}"]


async def test_movie_notice_has_no_subscribe_button():
    app = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID)).application
    app.bot_data["store"].pop_subscribers.return_value = [USER_ID]
    await fan_out_availability(app, "movie", 5, "🎬 Movie", set())
    assert _btns(app.bot.send_message.call_args) == []


# --- Poller -------------------------------------------------------------------

def _sonarr(records):
    return SimpleNamespace(
        get_history_imports_since=AsyncMock(return_value=records),
        get_series_ids=AsyncMock(return_value={
            "tmdb_id": SHOW, "tvdb_id": 81189, "title": "Breaking Bad"}),
        get_episode_numbers=AsyncMock(return_value=None),
        get_import_records=AsyncMock(return_value=[]))


def _rec(rec_id, season, ep, date="2026-11-14T10:00:00Z"):
    return {"id": rec_id, "date": date, "seriesId": 3, "episodeId": rec_id,
            "episode": {"seasonNumber": season, "episodeNumber": ep}}


def _app(store, *, sonarr=None, radarr=None, follows=True):
    ctx = make_ctx(admin_id=ADMIN_ID)
    app = ctx.application
    app.bot_data["store"] = store
    app.bot_data["sonarr"] = sonarr
    app.bot_data["radarr"] = radarr
    app.bot_data["settings_store"].settings.tg_notify_follows = follows
    app.bot_data["seerr"].get_media_url.return_value = "https://plex.example/show"
    return ctx


async def test_first_poll_sets_the_mark_and_records_nothing(fresh_store):
    sonarr = _sonarr([_rec(1, 1, 1)])
    ctx = _app(fresh_store, sonarr=sonarr)
    await poll_new_content(ctx)
    assert await fresh_store.get_poller_mark("sonarr_history")
    sonarr.get_history_imports_since.assert_not_awaited()


async def test_poller_records_each_import_once_and_keeps_its_mark(fresh_store):
    await fresh_store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    sonarr = _sonarr([_rec(1, 1, 1, "2026-11-14T10:00:00Z"),
                      _rec(2, 1, 2, "2026-11-14T10:05:00Z")])
    ctx = _app(fresh_store, sonarr=sonarr)
    await poll_new_content(ctx)
    await poll_new_content(ctx)  # the same records come back
    assert sonarr.get_history_imports_since.call_args.args == (
        "2026-11-14T10:05:00Z",)
    assert not await fresh_store.add_new_content(
        "sonarr:1", "episode", SHOW, "Breaking Bad", 1, 1)
    assert not await fresh_store.add_new_content(
        "sonarr:2", "episode", SHOW, "Breaking Bad", 1, 2)
    assert ctx.application.bot.send_message.await_count == 1


async def test_poller_records_radarr_movies(fresh_store):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = SimpleNamespace(get_history_imports_since=AsyncMock(return_value=[
        {"id": 9, "date": "2026-11-14T10:00:00Z",
         "movie": {"tmdbId": 550, "title": "Fight Club"}}]),
        get_import_records=AsyncMock(return_value=[]))
    ctx = _app(fresh_store, radarr=radarr)
    await poll_new_content(ctx)
    await poll_new_content(ctx)
    assert not await fresh_store.add_new_content("radarr:9", "movie", 550, "x")
    assert await fresh_store.get_poller_mark("radarr_history") == (
        "2026-11-14T10:00:00Z")


async def test_a_failing_source_keeps_its_mark(fresh_store):
    await fresh_store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    sonarr = _sonarr([])
    sonarr.get_history_imports_since.side_effect = RuntimeError("down")
    await poll_new_content(_app(fresh_store, sonarr=sonarr))
    assert await fresh_store.get_poller_mark("sonarr_history") == (
        "2026-11-14T09:00:00Z")


async def _poll_once(store, *, sonarr):
    await store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    await _link(store, USER_ID)
    await store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    ctx = _app(store, sonarr=sonarr)
    await poll_new_content(ctx)
    return ctx


async def test_an_upgrade_import_is_not_recorded_or_pinged(fresh_store):
    sonarr = _sonarr([_rec(50, 1, 1)])
    sonarr.get_import_records.return_value = [
        {"id": 50, "date": "2026-11-14T10:00:00Z"},
        {"id": 7, "date": "2026-01-02T10:00:00Z"}]
    ctx = await _poll_once(fresh_store, sonarr=sonarr)
    assert ctx.application.bot.send_message.await_count == 0
    assert await fresh_store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00") == []
    assert await fresh_store.get_poller_mark("sonarr_history") == (
        "2026-11-14T10:00:00Z")


async def test_a_first_ever_import_is_recorded_and_pinged(fresh_store):
    sonarr = _sonarr([_rec(50, 1, 1)])
    sonarr.get_import_records.return_value = [
        {"id": 50, "date": "2026-11-14T10:00:00Z"}]
    ctx = await _poll_once(fresh_store, sonarr=sonarr)
    assert sonarr.get_import_records.await_args.args == (50,)
    assert ctx.application.bot.send_message.await_count == 1
    assert len(await fresh_store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00")) == 1


def _clock(monkeypatch, iso):
    """Pin the poller's clock to an ISO time (UTC)."""
    from datetime import datetime
    import bot.new_content as nc
    now = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    monkeypatch.setattr(nc, "time", SimpleNamespace(time=lambda: now))


async def _episode_rows(store):
    return sorted((r[3], r[4]) for r in await store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00"))


async def test_a_history_lookup_error_pings_nothing_and_is_read_again(
        fresh_store, monkeypatch):
    _clock(monkeypatch, "2026-11-14T10:10:00Z")
    sonarr = _sonarr([_rec(50, 1, 1, "2026-11-14T10:00:00Z"),
                      _rec(51, 1, 2, "2026-11-14T10:05:00Z")])
    sonarr.get_import_records.side_effect = [
        RuntimeError("down"), [{"id": 51, "date": "2026-11-14T10:05:00Z"}]]
    ctx = await _poll_once(fresh_store, sonarr=sonarr)
    assert ctx.application.bot.send_message.await_count == 1  # E02 only
    assert await _episode_rows(fresh_store) == [(1, 2)]  # E01 has no row
    # The mark stops before the failed import so it is read again.
    assert await fresh_store.get_poller_mark("sonarr_history") == (
        "2026-11-14T09:00:00Z")


async def test_a_lookup_error_that_repeats_is_given_up_after_the_window(
        fresh_store, monkeypatch):
    from bot.new_content import TAUTULLI_RETRY_S
    _clock(monkeypatch, "2026-11-14T10:00:00Z")
    sonarr = _sonarr([_rec(50, 1, 1, "2026-11-14T10:00:00Z")])
    sonarr.get_import_records.side_effect = RuntimeError("down")
    await _poll_once(fresh_store, sonarr=sonarr)
    assert await fresh_store.get_poller_mark("sonarr_history") == (
        "2026-11-14T09:00:00Z")  # held inside the window
    _clock(monkeypatch, "2026-11-14T16:00:01Z")
    assert TAUTULLI_RETRY_S == 6 * 3600
    ctx = _app(fresh_store, sonarr=sonarr)
    await poll_new_content(ctx)
    assert await _episode_rows(fresh_store) == []  # skipped, not announced
    assert ctx.application.bot.send_message.await_count == 0
    assert await fresh_store.get_poller_mark("sonarr_history") == (
        "2026-11-14T10:00:00Z")  # the mark moved on


async def test_a_first_import_with_a_later_upgrade_in_history_is_recorded(
        fresh_store):
    sonarr = _sonarr([_rec(50, 1, 1)])
    sonarr.get_import_records.return_value = [
        {"id": 60, "date": "2026-11-14T10:30:00Z"},
        {"id": 50, "date": "2026-11-14T10:00:00Z"}]
    await _poll_once(fresh_store, sonarr=sonarr)
    assert await _episode_rows(fresh_store) == [(1, 1)]


async def test_a_library_import_then_upgrade_is_not_recorded(fresh_store):
    # No earlier downloadFolderImported, but the client returns the
    # file-deleted record that came before this import.
    sonarr = _sonarr([_rec(50, 1, 1)])
    sonarr.get_import_records.return_value = [
        {"id": 50, "date": "2026-11-14T10:00:00Z"},
        {"id": 45, "date": "2026-11-14T09:59:00Z"}]
    ctx = await _poll_once(fresh_store, sonarr=sonarr)
    assert await _episode_rows(fresh_store) == []
    assert ctx.application.bot.send_message.await_count == 0


async def test_a_radarr_upgrade_is_not_recorded(fresh_store):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = SimpleNamespace(
        get_history_imports_since=AsyncMock(return_value=[
            {"id": 9, "date": "2026-11-14T10:00:00Z", "movieId": 4,
             "movie": {"tmdbId": 550, "title": "Fight Club"}}]),
        get_import_records=AsyncMock(return_value=[{"id": 9}, {"id": 2}]))
    await poll_new_content(_app(fresh_store, radarr=radarr))
    assert radarr.get_import_records.await_args.args == (4,)
    assert await fresh_store.add_new_content("radarr:9", "movie", 550, "x")


def _radarr_poll(records, history):
    return SimpleNamespace(
        get_history_imports_since=AsyncMock(return_value=records),
        get_import_records=AsyncMock(
            side_effect=history if isinstance(history, Exception) else None,
            return_value=None if isinstance(history, Exception) else history))


_MOVIE_IMPORT = {"id": 9, "date": "2026-11-14T10:00:00Z", "movieId": 4,
                 "movie": {"tmdbId": 550, "title": "Fight Club"}}


async def test_a_radarr_first_import_with_a_later_upgrade_is_recorded(
        fresh_store):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = _radarr_poll([_MOVIE_IMPORT], [{"id": 12}, {"id": 9}])
    await poll_new_content(_app(fresh_store, radarr=radarr))
    assert not await fresh_store.add_new_content(
        "radarr:9", "movie", 550, "x")  # already recorded


async def test_a_radarr_library_import_then_upgrade_is_not_recorded(
        fresh_store):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = _radarr_poll([_MOVIE_IMPORT], [{"id": 9}, {"id": 5}])
    await poll_new_content(_app(fresh_store, radarr=radarr))
    assert await fresh_store.add_new_content("radarr:9", "movie", 550, "x")


async def test_a_radarr_lookup_error_holds_the_mark_then_gives_up(
        fresh_store, monkeypatch):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = _radarr_poll([_MOVIE_IMPORT], RuntimeError("down"))
    _clock(monkeypatch, "2026-11-14T10:10:00Z")
    await poll_new_content(_app(fresh_store, radarr=radarr))
    assert await fresh_store.add_new_content("radarr:9", "movie", 550, "x")
    assert await fresh_store.get_poller_mark("radarr_history") == (
        "2026-11-14T09:00:00Z")
    _clock(monkeypatch, "2026-11-14T16:00:01Z")
    await poll_new_content(_app(fresh_store, radarr=radarr))
    assert await fresh_store.get_poller_mark("radarr_history") == (
        "2026-11-14T10:00:00Z")


# --- New-episode pings -------------------------------------------------------------

async def _polled(store, *, follows=True, records=None):
    await store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    sonarr = _sonarr(records if records is not None
                     else [_rec(1, 1, 1), _rec(2, 1, 2)])
    ctx = _app(store, sonarr=sonarr, follows=follows)
    await poll_new_content(ctx)
    return ctx


async def test_two_imports_in_one_poll_send_one_ping_with_watch_now(fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    ctx = await _polled(fresh_store)
    send = ctx.application.bot.send_message
    assert send.await_count == 1
    call = send.call_args
    assert call.kwargs["chat_id"] == USER_ID
    assert "S01E01 and S01E02" in call.kwargs["text"]
    assert "Breaking Bad" in call.kwargs["text"]
    assert [b.text for b in _btns(call)] == ["▶️ Watch now", "🔕 Unsubscribe"]


async def test_an_episode_is_never_pinged_twice(fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    ctx = await _polled(fresh_store)
    await poll_new_content(ctx)
    await send_follow_pings(ctx.application)
    # A fresh app on the same store is a restart.
    await send_follow_pings(_app(fresh_store).application)
    assert ctx.application.bot.send_message.await_count == 1
    # The same episode imported again (an upgrade) is not a new episode.
    assert not await fresh_store.add_new_content(
        "sonarr:77", "episode", SHOW, "Breaking Bad", 1, 1)


async def test_a_later_episode_gets_its_own_ping(fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    ctx = await _polled(fresh_store, records=[_rec(1, 1, 1)])
    await fresh_store.add_new_content("sonarr:2", "episode", SHOW,
                                      "Breaking Bad", 1, 2)
    await send_follow_pings(ctx.application)
    texts = [c.kwargs["text"] for c in ctx.application.bot.send_message.call_args_list]
    assert len(texts) == 2 and "S01E02" in texts[1] and "S01E01" not in texts[1]


async def test_the_new_episode_pings_switch_off_sends_none(fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    ctx = await _polled(fresh_store, follows=False)
    assert ctx.application.bot.send_message.await_count == 0
    # Missed events are not replayed once the switch is turned back on.
    ctx.application.bot_data["settings_store"].settings.tg_notify_follows = True
    await send_follow_pings(ctx.application)
    assert ctx.application.bot.send_message.await_count == 0


async def test_only_followers_of_that_show_are_pinged(fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    await _link(fresh_store, 7)
    await _link(fresh_store, 8)
    await fresh_store.add_follow(7, 555, 0, "Other")
    await fresh_store.add_follow(8, SHOW, 0, "Breaking Bad")
    await fresh_store.remove_follow(8, SHOW)
    ctx = await _polled(fresh_store)
    chats = [c.kwargs["chat_id"] for c in ctx.application.bot.send_message.call_args_list]
    assert chats == [USER_ID]


# --- Requests Hub and the merged list -------------------------------------------

async def test_requests_hub_has_no_follows_or_subscriptions_button_and_no_follow_wording():
    view = await render_requests_hub(None, None)
    assert "rqhf" not in [b.callback_data for b in view.buttons]
    assert "rqhs" not in [b.callback_data for b in view.buttons]
    assert "ubscri" not in view.text
    assert "follow" not in view.text.lower()


async def test_subscriptions_list_unsubscribes_own_follow_rows_only():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    store = ctx.bot_data["store"]
    store.list_follows.return_value = [(5, SHOW, "Breaking Bad")]
    upd = make_update(callback_data="folrm:5", user_id=USER_ID)
    await follow_remove(upd, ctx)
    store.remove_follow_by_id.assert_awaited_once_with(5, USER_ID)
    store.remove_subscription_for_title.assert_awaited_once_with(
        USER_ID, "tv", SHOW)
    text = upd.callback_query.edits[0]["text"]
    assert "Breaking Bad" in text
    assert "foldl" not in str(upd.callback_query.edits[0]["reply_markup"])
    assert "folrm:5" in [b.callback_data for row in
                         upd.callback_query.edits[0]["reply_markup"].inline_keyboard
                         for b in row]


async def test_a_forged_follow_id_removes_no_availability_row():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    store = ctx.bot_data["store"]
    store.list_follows.return_value = [(5, SHOW, "Breaking Bad")]
    await follow_remove(make_update(callback_data="folrm:99", user_id=USER_ID),
                        ctx)
    store.remove_subscription_for_title.assert_not_awaited()


async def test_empty_subscriptions_list_hint_says_subscribe():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    upd = make_update(callback_data="rqhs", user_id=USER_ID)
    await _render_subscriptions(upd, ctx, upd.callback_query.message.reply_text,
                                user_id=USER_ID)
    text = upd.callback_query.message.reply_calls[0]["text"]
    assert "Subscribe" in text and "follow" not in text.lower()


# --- Unlinked people get no pings ---------------------------------------------

async def test_an_unlinked_follower_gets_no_ping_and_a_relink_restores_it(
        fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    await fresh_store.unlink(USER_ID)
    assert await fresh_store.list_followers(SHOW) == []
    ctx = await _polled(fresh_store)
    assert ctx.application.bot.send_message.await_count == 0
    await _link(fresh_store, USER_ID)
    assert await fresh_store.list_followers(SHOW) == [USER_ID]


async def test_the_admin_without_a_link_still_gets_new_episode_pings(fresh_store):
    await fresh_store.add_follow(ADMIN_ID, SHOW, 0, "Breaking Bad")
    assert await fresh_store.list_followers(SHOW) == []
    assert await fresh_store.list_followers(SHOW, ADMIN_ID) == [ADMIN_ID]
    ctx = await _polled(fresh_store)
    assert ctx.application.bot.send_message.call_args.kwargs["chat_id"] == ADMIN_ID


# --- new-episode pings off on the server -------------------------------------------

async def test_subscribe_toast_says_pings_are_off_when_the_switch_is_off(fresh_store):
    ctx = _store_ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2008")
    ctx.bot_data["settings_store"].settings.tg_notify_follows = False
    upd = make_update(callback_data=f"folad:{SHOW}", user_id=USER_ID)
    await follow_add(upd, ctx)
    toast = upd.callback_query.answers[0][0]
    assert "pings are off" in toast and "I'll ping you" not in toast
    ctx.bot_data["settings_store"].settings.tg_notify_follows = True
    upd = make_update(callback_data=f"folad:{SHOW + 1}", user_id=USER_ID)
    await follow_add(upd, ctx)
    assert "I'll ping you" in upd.callback_query.answers[0][0]


# --- pings are marked as each show's go out ------------------------------------

async def test_each_shows_episodes_are_marked_pinged_as_its_pings_go_out(
        fresh_store):
    await _link(fresh_store, USER_ID)
    await fresh_store.add_follow(USER_ID, SHOW, 0, "Breaking Bad")
    await fresh_store.add_follow(USER_ID, SHOW + 1, 0, "Other Show")
    await fresh_store.add_new_content("s:1", "episode", SHOW, "Breaking Bad", 1, 1)
    await fresh_store.add_new_content("s:2", "episode", SHOW + 1, "Other Show", 1, 1)
    ctx = _app(fresh_store)
    marked_when_second_sent = []
    real_mark = fresh_store.mark_pinged
    calls = []

    async def spy(ids):
        calls.append(list(ids))
        await real_mark(ids)
    fresh_store.mark_pinged = spy

    async def send(**kw):
        if len(ctx.application.bot.send_message.call_args_list) == 2:
            marked_when_second_sent.append(len(calls))
    ctx.application.bot.send_message = AsyncMock(side_effect=send)
    await send_follow_pings(ctx.application)
    assert len(calls) == 2 and all(len(c) == 1 for c in calls)
    # The first show was already marked when the second show's ping went out.
    assert marked_when_second_sent == [1]
    assert await fresh_store.list_unpinged_episodes() == []


def _orphan(rec_id, date):
    """An import whose episode block is missing and whose episode Sonarr no
    longer has."""
    return {"id": rec_id, "date": date, "seriesId": 3, "episodeId": rec_id}


async def test_an_orphaned_import_does_not_stall_the_poll(
        fresh_store, monkeypatch):
    import time
    monkeypatch.setattr(time, "time", lambda: 1794650400)  # 2026-11-14 10:00Z
    await fresh_store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    sonarr = _sonarr([_orphan(1, "2026-11-14T09:30:00Z"),
                      _rec(2, 1, 2, "2026-11-14T09:40:00Z")])
    sonarr.get_episode_numbers.side_effect = RuntimeError("404")
    ctx = _app(fresh_store, sonarr=sonarr)
    await poll_new_content(ctx)
    # The good import after it is recorded; the orphan is read again until
    # the retry window passes, so the mark stays before it.
    assert not await fresh_store.add_new_content(
        "sonarr:2", "episode", SHOW, "Breaking Bad", 1, 2)
    assert await fresh_store.get_poller_mark("sonarr_history") < (
        "2026-11-14T09:30:00Z")


async def test_an_old_orphaned_import_is_skipped_and_the_mark_moves_on(
        fresh_store, monkeypatch):
    import time
    monkeypatch.setattr(time, "time", lambda: 1794650400 + 86400)
    await fresh_store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    sonarr = _sonarr([_orphan(1, "2026-11-14T09:30:00Z"),
                      _rec(2, 1, 2, "2026-11-14T09:40:00Z")])
    sonarr.get_episode_numbers.side_effect = RuntimeError("404")
    ctx = _app(fresh_store, sonarr=sonarr)
    await poll_new_content(ctx)
    assert await fresh_store.get_poller_mark("sonarr_history") == (
        "2026-11-14T09:40:00Z")
    assert not await fresh_store.add_new_content(
        "sonarr:2", "episode", SHOW, "Breaking Bad", 1, 2)
