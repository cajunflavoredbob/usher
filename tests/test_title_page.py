"""The title page: the buttons it offers for the title's state and the
viewer's, the line telling a movie's own Requester they will be told when it
arrives, the Request button's tap, and the Digest and Coming soon detail
buttons that open it."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from telegram.ext import ConversationHandler

from seerr import (
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_BLOCKLISTED,
    MEDIA_STATUS_DELETED,
    MEDIA_STATUS_PARTIALLY_AVAILABLE,
    MEDIA_STATUS_PENDING,
    MEDIA_STATUS_PROCESSING,
    MEDIA_STATUS_UNKNOWN,
    PERMISSION_REQUEST_4K,
    MediaResult,
    SeasonAvailability,
)
from bot.coming_soon import _build as build_coming_soon
from bot.digest import Title, digest_info
from bot.media_card import send_detail_card
from bot.shared import RQ_CONFIRM, RQ_PICK_SEASONS
from bot.subscriptions import subscription_add

from tests._handler_harness import (
    make_ctx, make_link, make_tv_quota, make_update)

USER_ID = 42
OTHER_ADMIN = 999
MOVIE = 550
SHOW = 1396
URL = "https://plex.example/web/x"
# The buttons every page keeps under its main ones.
_KEPT = ("🔁 More like this", "🗑 Dismiss")


def _result(media_type, status, status_4k=None):
    tmdb_id = MOVIE if media_type == "movie" else SHOW
    return MediaResult(media_type, tmdb_id, "Title", "2026", None,
                       status=status, status_4k=status_4k)


async def _ctx(store, who="linked", *, subscribed_to=None):
    """A ctx whose viewer USER_ID is a Linked user, the Admin (no Link) or a
    User without a Link, over a real store, optionally holding a
    Subscription to (media_type, tmdb_id)."""
    link = make_link(telegram_id=USER_ID) if who == "linked" else None
    store.get = AsyncMock(
        side_effect=lambda tid: link if tid == USER_ID else None)
    ctx = make_ctx(admin_id=USER_ID if who == "admin" else OTHER_ADMIN)
    ctx.bot_data["store"] = store
    ctx.bot_data["conversations"] = {}
    ctx.bot_data["flow_convs"] = []
    ctx.args = []
    if subscribed_to is not None:
        media_type, tmdb_id = subscribed_to
        if media_type == "tv":
            await store.add_follow(USER_ID, tmdb_id, 0, "Title")
        else:
            await store.add_subscription(USER_ID, media_type, tmdb_id, "Title")
    return ctx


def _sent(ctx):
    kwargs = ctx.bot.send_message.call_args.kwargs
    buttons = [b for row in kwargs["reply_markup"].inline_keyboard
               for b in row]
    return kwargs["text"], buttons


def _main(ctx):
    """The page's button labels above the ones every page keeps, the Plex
    watchlist button left out."""
    _, buttons = _sent(ctx)
    return [b.text for b in buttons
            if b.text not in _KEPT and "watchlist" not in b.text.lower()]


# --- The state table ------------------------------------------------------------

@pytest.mark.parametrize("who", ["linked", "admin"])
@pytest.mark.parametrize("media_type,status,seasons,url,expected", [
    ("movie", None, None, None, ["📨 Request"]),
    ("movie", MEDIA_STATUS_UNKNOWN, None, None, ["📨 Request"]),
    ("movie", MEDIA_STATUS_DELETED, None, None, ["📨 Request"]),
    ("tv", None, [(1, True)], None, ["📨 Request"]),
    ("movie", MEDIA_STATUS_PENDING, None, None, ["🔔 Subscribe"]),
    ("movie", MEDIA_STATUS_PROCESSING, None, None, ["🔔 Subscribe"]),
    ("tv", MEDIA_STATUS_PENDING, [(1, False), (2, True)], None,
     ["🔔 Subscribe", "➕ Request remaining seasons"]),
    ("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE, [(1, False), (2, True)], None,
     ["🔔 Subscribe", "➕ Request remaining seasons"]),
    ("tv", MEDIA_STATUS_PENDING, [(1, False), (2, True), (3, True)], None,
     ["🔔 Subscribe", "➕ Request remaining seasons", "☑️ Pick seasons"]),
    ("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE,
     [(1, False), (2, True), (3, True)], None,
     ["🔔 Subscribe", "➕ Request remaining seasons", "☑️ Pick seasons"]),
    ("tv", MEDIA_STATUS_AVAILABLE, [(1, False)], None, ["🔔 Subscribe"]),
    ("movie", MEDIA_STATUS_AVAILABLE, None, URL, ["▶️ Watch now"]),
    ("movie", MEDIA_STATUS_AVAILABLE, None, None, []),
    ("movie", MEDIA_STATUS_BLOCKLISTED, None, None, []),
    ("tv", MEDIA_STATUS_BLOCKLISTED, [(1, True)], None, []),
])
async def test_the_main_buttons_follow_the_titles_state(
        fresh_store, who, media_type, status, seasons, url, expected):
    ctx = await _ctx(fresh_store, who)
    seerr = ctx.bot_data["seerr"]
    seerr.get_tv_season_availability.return_value = [
        SeasonAvailability(n, ok) for n, ok in seasons or ()]
    seerr.get_media_url.return_value = url
    await send_detail_card(ctx, USER_ID, _result(media_type, status))
    assert _main(ctx) == expected
    _, buttons = _sent(ctx)
    assert [b.text for b in buttons][-2:] == list(_KEPT)


@pytest.mark.parametrize("who", ["linked", "admin"])
@pytest.mark.parametrize("media_type,status", [
    ("movie", None), ("movie", MEDIA_STATUS_PENDING),
    ("movie", MEDIA_STATUS_AVAILABLE), ("movie", MEDIA_STATUS_BLOCKLISTED),
    ("tv", None), ("tv", MEDIA_STATUS_PENDING), ("tv", MEDIA_STATUS_AVAILABLE),
    ("tv", MEDIA_STATUS_BLOCKLISTED),
])
async def test_unsubscribe_shows_whenever_the_viewer_is_subscribed(
        fresh_store, who, media_type, status):
    r = _result(media_type, status)
    ctx = await _ctx(fresh_store, who, subscribed_to=(media_type, r.tmdb_id))
    await send_detail_card(ctx, USER_ID, r)
    main = _main(ctx)
    assert "🔕 Unsubscribe" in main
    assert not any(t.startswith("🔔") for t in main)


async def test_a_user_without_a_link_is_offered_Request_or_Subscribe_by_the_titles_state(
        fresh_store):
    ctx = await _ctx(fresh_store, "stranger")
    await send_detail_card(ctx, USER_ID, _result("movie", None))
    assert _main(ctx) == ["📨 Request"]
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_PENDING))
    assert _main(ctx) == ["🔔 Subscribe"]
    await send_detail_card(ctx, USER_ID, _result("tv", MEDIA_STATUS_AVAILABLE))
    assert _main(ctx) == ["🔔 Subscribe"]


async def test_a_user_without_a_link_sees_request_remaining_seasons_on_a_show_here(
        fresh_store):
    ctx = await _ctx(fresh_store, "stranger")
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False), SeasonAvailability(2, True)]
    await send_detail_card(
        ctx, USER_ID, _result("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE))
    assert _main(ctx) == ["🔔 Subscribe", "➕ Request remaining seasons"]


async def test_a_user_without_a_link_who_taps_request_remaining_seasons_is_told_to_link_first(
        fresh_store):
    from bot.request_flow import remaining_seasons_ask
    ctx = await _ctx(fresh_store, "stranger")
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False), SeasonAvailability(2, True)]
    await send_detail_card(
        ctx, USER_ID, _result("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE))
    _, buttons = _sent(ctx)
    data = next(b.callback_data for b in buttons
                if b.text == "➕ Request remaining seasons")
    upd = make_update(callback_data=data, user_id=USER_ID)
    await remaining_seasons_ask(upd, ctx)
    assert "/link first" in upd.effective_message.reply_calls[-1]["text"]
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


# --- Pick seasons ---------------------------------------------------------------

_SEASONS_1_OF_3 = [SeasonAvailability(1, False), SeasonAvailability(2, True),
                   SeasonAvailability(3, True)]


async def test_a_season_limit_under_the_seasons_left_offers_pick_seasons_and_not_request_remaining(
        fresh_store):
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_tv_season_availability.return_value = _SEASONS_1_OF_3
    seerr.get_quota.return_value = make_tv_quota(1)
    await send_detail_card(
        ctx, USER_ID, _result("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE))
    assert _main(ctx) == ["🔔 Subscribe", "☑️ Pick seasons"]


async def test_a_season_limit_that_fits_the_seasons_left_keeps_request_remaining(
        fresh_store):
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_tv_season_availability.return_value = _SEASONS_1_OF_3
    seerr.get_quota.return_value = make_tv_quota(2)
    await send_detail_card(
        ctx, USER_ID, _result("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE))
    assert _main(ctx) == ["🔔 Subscribe", "➕ Request remaining seasons",
                          "☑️ Pick seasons"]


async def test_a_failed_quota_lookup_keeps_request_remaining(fresh_store):
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_tv_season_availability.return_value = _SEASONS_1_OF_3
    seerr.get_quota.side_effect = RuntimeError("down")
    await send_detail_card(
        ctx, USER_ID, _result("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE))
    assert _main(ctx) == ["🔔 Subscribe", "➕ Request remaining seasons",
                          "☑️ Pick seasons"]


async def test_pick_seasons_on_a_partly_here_show_lists_only_the_missing_seasons(
        fresh_store):
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_media_result.return_value = _result(
        "tv", MEDIA_STATUS_PARTIALLY_AVAILABLE)
    seerr.get_tv_season_availability.return_value = _SEASONS_1_OF_3
    await send_detail_card(
        ctx, USER_ID, _result("tv", MEDIA_STATUS_PARTIALLY_AVAILABLE))
    _, buttons = _sent(ctx)
    data = next(b.callback_data for b in buttons
                if b.text == "☑️ Pick seasons")
    upd = make_update(callback_data=data, user_id=USER_ID)
    assert await _request(upd, ctx) == RQ_PICK_SEASONS
    reply = upd.effective_message.reply_calls[-1]
    labels = [b.text for row in reply["reply_markup"].inline_keyboard
              for b in row]
    assert labels[:2] == ["S2", "S3"]
    assert not any("S1" in t for t in labels)


async def _pick_and_confirm(ctx, picks):
    """Tap Pick seasons, toggle `picks`, tap Done; the confirm's reply."""
    from bot.request_flow import request_seasons_done, request_toggle_season
    seerr = ctx.bot_data["seerr"]
    seerr.get_media_result.return_value = _result(
        "tv", MEDIA_STATUS_PARTIALLY_AVAILABLE)
    seerr.get_tv_season_availability.return_value = _SEASONS_1_OF_3
    upd = _tap("tv", SHOW)
    assert await _request(upd, ctx) == RQ_PICK_SEASONS
    kb = upd.effective_message.reply_calls[-1]["reply_markup"]
    datas = {b.text: b.callback_data for row in kb.inline_keyboard
             for b in row}
    for n in picks:
        await request_toggle_season(
            make_update(callback_data=datas[f"S{n}"], user_id=USER_ID), ctx)
    done = make_update(callback_data=datas["▶️ Done"], user_id=USER_ID)
    assert await request_seasons_done(done, ctx) == RQ_CONFIRM
    return done.callback_query.edits[-1]


async def test_a_single_picked_season_of_a_partly_here_show_is_filed(
        fresh_store):
    from bot.request_flow import request_submit
    from seerr import CreatedRequest, REQUEST_STATUS_PENDING
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=3, status=REQUEST_STATUS_PENDING, seasons=[2])
    confirm = await _pick_and_confirm(ctx, [2])
    assert "Title (2026) - S2" in confirm["text"]
    go = next(b.callback_data for row in confirm["reply_markup"].inline_keyboard
              for b in row if b.text == "✅ Request")
    await request_submit(make_update(callback_data=go, user_id=USER_ID), ctx)
    kwargs = ctx.bot_data["seerr"].create_request.call_args.kwargs
    assert kwargs["seasons"] == [2] and kwargs["is4k"] is False


async def test_a_single_picked_season_can_be_requested_in_4k_by_a_viewer_allowed_it(
        fresh_store):
    from bot.request_flow import request_submit
    from seerr import CreatedRequest, REQUEST_STATUS_PENDING
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_my_permissions.return_value = PERMISSION_REQUEST_4K
    seerr.create_request.return_value = CreatedRequest(
        id=3, status=REQUEST_STATUS_PENDING, seasons=[3])
    confirm = await _pick_and_confirm(ctx, [3])
    go = next(b.callback_data for row in confirm["reply_markup"].inline_keyboard
              for b in row if b.text == "✨ 4K")
    await request_submit(make_update(callback_data=go, user_id=USER_ID), ctx)
    kwargs = seerr.create_request.call_args.kwargs
    assert kwargs["seasons"] == [3] and kwargs["is4k"] is True


async def test_a_viewer_with_a_season_limit_of_one_files_one_picked_season_of_two_left(
        fresh_store):
    from bot.request_flow import request_submit
    from seerr import CreatedRequest, REQUEST_STATUS_PENDING
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_quota.return_value = make_tv_quota(1)
    seerr.create_request.return_value = CreatedRequest(
        id=3, status=REQUEST_STATUS_PENDING, seasons=[3])
    confirm = await _pick_and_confirm(ctx, [3])
    go = next(b.callback_data for row in confirm["reply_markup"].inline_keyboard
              for b in row if b.text == "✅ Request")
    await request_submit(make_update(callback_data=go, user_id=USER_ID), ctx)
    kwargs = seerr.create_request.call_args.kwargs
    assert kwargs["seasons"] == [3]


async def test_picking_more_seasons_than_the_limit_says_they_can_never_fit(
        fresh_store):
    from bot.request_flow import request_submit
    from seerr import QuotaExceededError
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_quota.return_value = make_tv_quota(1)
    seerr.create_request.side_effect = QuotaExceededError("Quota exceeded.")
    confirm = await _pick_and_confirm(ctx, [2, 3])
    go = next(b.callback_data for row in confirm["reply_markup"].inline_keyboard
              for b in row if b.text == "✅ Request")
    upd = make_update(callback_data=go, user_id=USER_ID)
    await request_submit(upd, ctx)
    text = (upd.callback_query.edits or upd.effective_message.reply_calls)[-1]["text"]
    assert ("Your limit is 1 season per 30 days, so 2 seasons can never fit."
            in text)
    assert "Pick fewer seasons." in text and "frees up" not in text


# --- 4K on a movie that is here -------------------------------------------------

@pytest.mark.parametrize("perms,status_4k,expected", [
    (PERMISSION_REQUEST_4K, None, ["▶️ Watch now", "✨ Request in 4K"]),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_PENDING, ["▶️ Watch now"]),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_AVAILABLE, ["▶️ Watch now"]),
    (0, None, ["▶️ Watch now"]),
])
async def test_a_movie_here_offers_4k_to_a_viewer_allowed_it_while_4k_is_not_covered(
        fresh_store, perms, status_4k, expected):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_url.return_value = URL
    ctx.bot_data["seerr"].get_my_permissions.return_value = perms
    await send_detail_card(
        ctx, USER_ID, _result("movie", MEDIA_STATUS_AVAILABLE, status_4k))
    assert _main(ctx) == expected


@pytest.mark.parametrize("status", [MEDIA_STATUS_PENDING, MEDIA_STATUS_PROCESSING])
@pytest.mark.parametrize("perms,status_4k,expected", [
    (PERMISSION_REQUEST_4K, None, ["✨ Request in 4K", "🔔 Subscribe"]),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_PENDING, ["🔔 Subscribe"]),
    (0, None, ["🔔 Subscribe"]),
])
async def test_a_movie_on_its_way_offers_4k_to_a_viewer_allowed_it_while_4k_is_not_covered(
        fresh_store, status, perms, status_4k, expected):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_my_permissions.return_value = perms
    await send_detail_card(ctx, USER_ID, _result("movie", status, status_4k))
    assert _main(ctx) == expected


async def test_watch_now_opens_the_titles_link(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_url.return_value = URL
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_AVAILABLE))
    _, buttons = _sent(ctx)
    assert [b.url for b in buttons if b.text == "▶️ Watch now"] == [URL]


# --- A movie the viewer requested -----------------------------------------------

async def test_a_movie_on_its_way_that_the_viewer_requested_promises_a_dm_and_no_subscribe(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_requester_ids.return_value = {7}  # the Link's
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_PENDING))
    text, _ = _sent(ctx)
    assert "You requested this, so I'll DM you when it's available." in text
    assert _main(ctx) == []


async def test_a_movie_someone_else_requested_offers_subscribe(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_requester_ids.return_value = {8}
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_PENDING))
    text, _ = _sent(ctx)
    assert "You requested this" not in text
    assert _main(ctx) == ["🔔 Subscribe"]


async def test_a_failed_lookup_of_the_viewers_requests_offers_subscribe(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_requester_ids.side_effect = RuntimeError("down")
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_PENDING))
    text, _ = _sent(ctx)
    assert "You requested this" not in text
    assert _main(ctx) == ["🔔 Subscribe"]


async def test_with_request_updates_off_a_requested_movie_offers_subscribe(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.tg_notify_requester = False
    ctx.bot_data["seerr"].get_requester_ids.return_value = {7}
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_PENDING))
    text, _ = _sent(ctx)
    assert "You requested this" not in text
    assert _main(ctx) == ["🔔 Subscribe"]


async def test_a_show_the_viewer_requested_still_offers_subscribe(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_requester_ids.return_value = {7}
    await send_detail_card(ctx, USER_ID, _result("tv", MEDIA_STATUS_PENDING))
    text, _ = _sent(ctx)
    assert "You requested this" not in text
    assert _main(ctx) == ["🔔 Subscribe"]


# --- The Request tap ------------------------------------------------------------

async def _request(upd, ctx):
    from bot.request_flow import request_from_title_page
    return await request_from_title_page(upd, ctx)


def _tap(media_type="movie", tmdb_id=MOVIE):
    return make_update(callback_data=f"tpr:{media_type}:{tmdb_id}",
                       user_id=USER_ID)


async def test_request_on_a_movie_opens_the_confirm_step_under_the_page(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_result.return_value = _result("movie", None)
    upd = _tap()
    state = await _request(upd, ctx)
    assert state == RQ_CONFIRM
    reply = upd.effective_message.reply_calls[-1]
    assert reply["text"].startswith("Request <b>Title (2026)</b>?")
    labels = [b.text for row in reply["reply_markup"].inline_keyboard
              for b in row]
    assert labels[0] == "✅ Request"
    assert upd.callback_query.edits == []
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


async def test_request_on_a_show_opens_the_season_picker_under_the_page(
        fresh_store):
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_media_result.return_value = _result("tv", None)
    seerr.get_tv_season_availability.return_value = [
        SeasonAvailability(1, True), SeasonAvailability(2, True)]
    upd = _tap("tv", SHOW)
    state = await _request(upd, ctx)
    assert state == RQ_PICK_SEASONS
    assert "Which seasons?" in upd.effective_message.reply_calls[-1]["text"]
    assert upd.callback_query.edits == []


async def test_request_in_4k_on_a_movie_here_opens_the_4k_confirm(fresh_store):
    ctx = await _ctx(fresh_store)
    seerr = ctx.bot_data["seerr"]
    seerr.get_media_result.return_value = _result("movie", MEDIA_STATUS_AVAILABLE)
    seerr.get_my_permissions.return_value = PERMISSION_REQUEST_4K
    upd = _tap()
    assert await _request(upd, ctx) == RQ_CONFIRM
    reply = upd.effective_message.reply_calls[-1]
    assert "request the 4K copy?" in reply["text"]
    datas = [b.callback_data for row in reply["reply_markup"].inline_keyboard
             for b in row]
    assert datas[0].startswith("rqgo4k:")


async def test_request_on_a_title_requested_since_the_page_was_sent_says_so(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_result.return_value = _result(
        "movie", MEDIA_STATUS_PENDING)
    upd = _tap()
    assert await _request(upd, ctx) == ConversationHandler.END
    assert upd.effective_message.reply_calls[-1]["text"] == (
        "Title: Already requested. It's on its way ⏳")
    assert "rq_media" not in ctx.user_data


async def test_request_when_the_title_cannot_be_read_says_so(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_result.side_effect = RuntimeError("down")
    upd = _tap()
    assert await _request(upd, ctx) == ConversationHandler.END
    assert upd.effective_message.reply_calls[-1]["text"] == (
        "Couldn't load that title right now. Try again in a bit.")


async def test_a_user_without_a_link_who_taps_request_is_told_to_link_first(
        fresh_store):
    ctx = await _ctx(fresh_store, "stranger")
    ctx.bot_data["seerr"].get_media_result.return_value = _result("movie", None)
    upd = _tap()
    assert await _request(upd, ctx) == ConversationHandler.END
    assert "/link first" in upd.effective_message.reply_calls[-1]["text"]
    assert "rq_media" not in ctx.user_data


async def test_a_user_without_a_link_who_taps_subscribe_is_told_to_link_first(
        fresh_store):
    ctx = await _ctx(fresh_store, "stranger")
    await send_detail_card(ctx, USER_ID, _result("movie", MEDIA_STATUS_PENDING))
    _, buttons = _sent(ctx)
    data = next(b.callback_data for b in buttons if b.text == "🔔 Subscribe")
    upd = make_update(callback_data=data, user_id=USER_ID)
    await subscription_add(upd, ctx)
    assert any("/link first" in text and alert
               for text, alert in upd.callback_query.answers)
    assert not await fresh_store.has_subscription(USER_ID, "movie", MOVIE)


# --- Other ways in --------------------------------------------------------------

async def test_the_digest_details_button_opens_the_title_page(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_result.return_value = _result(
        "movie", MEDIA_STATUS_AVAILABLE)
    ctx.bot_data["seerr"].get_media_url.return_value = URL
    await digest_info(make_update(callback_data=f"dgi:movie:{MOVIE}",
                                  user_id=USER_ID), ctx)
    assert _main(ctx) == ["▶️ Watch now"]


async def test_the_coming_soon_details_button_opens_the_title_page(fresh_store):
    _, markup = build_coming_soon(
        [Title("movie", MOVIE, "Title", 1.0)], 10, "weekly")
    details = markup.inline_keyboard[0][0].callback_data
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_result.return_value = _result("movie", None)
    await digest_info(make_update(callback_data=details, user_id=USER_ID), ctx)
    assert _main(ctx) == ["📨 Request"]
