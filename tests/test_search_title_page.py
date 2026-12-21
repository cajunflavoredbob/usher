"""A number in the /request results opens the title page under the list.
Request on a movie's page files the Request from the page; on a show's page
it opens the season picker. The page carries the remaining-limit line and the
4K button, and during Request for someone it names the person and files as
them."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ConversationHandler

from seerr import (
    MEDIA_STATUS_AVAILABLE,
    MEDIA_STATUS_BLOCKLISTED,
    MEDIA_STATUS_PARTIALLY_AVAILABLE,
    MEDIA_STATUS_PENDING,
    PERMISSION_REQUEST_4K,
    REQUEST_STATUS_APPROVED,
    CreatedRequest,
    MediaResult,
    PlexTokenInvalidError,
    Quota,
    QuotaBucket,
    SeasonAvailability,
)
from bot.request_flow import (
    _resume_submit_request,
    request_page_go,
    request_pick_media,
    request_submit,
    title_page_request_ended,
)
from bot.shared import RQ_OWNER_KEY, RQ_PICK_MEDIA, RQ_PICK_SEASONS, begin_submit

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999
PERSON = {"seerr_id": 21, "name": "Person 1", "telegram_id": 1001}
STALE = "That menu is from an older search: use the newest one."
CLEARED = "That Request for someone was ended"


def _movie(status=None, status_4k=None, tmdb_id=1, title="New Movie"):
    return MediaResult("movie", tmdb_id, title, "2026", None, status=status,
                       status_4k=status_4k)


def _show(status=None):
    return MediaResult("tv", 9, "Show", "2024", None, status=status)


def _ctx(*results, perms=0, admin=False, version=1, extra=None):
    """The open search `version` holding `results`, for a Linked user or,
    with `admin`, for the Admin (no Link)."""
    user_data = {
        "rq_search_version": version,
        "rq_search_results": {"version": version, "by_key": {
            (r.media_type, r.tmdb_id): r for r in results}},
        "rq_perms": perms,
        **(extra or {}),
    }
    if admin:
        ctx = make_ctx(admin_id=USER_ID, user_data=user_data)
    else:
        ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID),
                       user_data=user_data)
    ctx.args = []
    ctx.bot_data["conversations"] = {}
    return ctx


def _tap(data):
    return make_update(callback_data=data, user_id=USER_ID)


async def _open(ctx, data="rqm:1:movie:1"):
    upd = _tap(data)
    assert await request_pick_media(upd, ctx) == RQ_PICK_MEDIA
    return upd


def _page(ctx):
    """The last title page sent: (text, [(label, callback_data)])."""
    kwargs = ctx.bot.send_message.call_args.kwargs
    buttons = [(b.text, b.callback_data)
               for row in kwargs["reply_markup"].inline_keyboard for b in row]
    return kwargs["text"], buttons


def _requests(ctx):
    """The page's Request buttons."""
    return [b for b in _page(ctx)[1] if b[1].startswith("tpgo")]


def _quota(remaining=4, limit=10):
    bucket = QuotaBucket(days=7, limit=limit, used=limit - remaining,
                         remaining=remaining, restricted=remaining == 0)
    return Quota(movie=bucket, tv=bucket)


def _approved(ctx):
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=5, status=REQUEST_STATUS_APPROVED)


# --- Opening the page -------------------------------------------------------

async def test_a_number_opens_the_title_page_and_the_lists_other_numbers_still_work():
    ctx = _ctx(_movie(), _movie(tmdb_id=2, title="Second Movie"))
    first = await _open(ctx)
    assert first.callback_query.edits == []  # the list stays
    assert "<b>New Movie</b> (2026)" in _page(ctx)[0]
    second = await _open(ctx, "rqm:1:movie:2")
    assert second.callback_query.edits == []
    assert "<b>Second Movie</b> (2026)" in _page(ctx)[0]


async def test_a_pending_movie_the_viewer_did_not_request_opens_its_page_with_subscribe():
    ctx = _ctx(_movie(status=MEDIA_STATUS_PENDING))
    upd = await _open(ctx)
    assert upd.callback_query.answers == [("", False)]  # no alert
    labels = [label for label, _ in _page(ctx)[1]]
    assert "🔔 Subscribe" in labels
    assert _requests(ctx) == []


async def test_an_old_picture_button_on_the_current_list_opens_the_page():
    ctx = _ctx(_movie())
    await _open(ctx, "rqi:1:movie:1")
    assert "<b>New Movie</b> (2026)" in _page(ctx)[0]


# --- The remaining-limit line and the 4K button ------------------------------

async def test_a_movie_page_shows_the_remaining_limit_line():
    ctx = _ctx(_movie())
    ctx.bot_data["seerr"].get_quota.return_value = _quota(4, 10)
    await _open(ctx)
    assert ("Quota: 4 of 10 requests left in the current 7-day window."
            in _page(ctx)[0])


async def test_a_movie_page_whose_limit_is_used_up_says_so():
    ctx = _ctx(_movie())
    ctx.bot_data["seerr"].get_quota.return_value = _quota(0, 10)
    await _open(ctx)
    text = _page(ctx)[0]
    assert "is used up" in text and "0 of 10" not in text


async def test_a_failed_limit_lookup_leaves_the_line_out():
    ctx = _ctx(_movie())
    ctx.bot_data["seerr"].get_quota.side_effect = RuntimeError("down")
    await _open(ctx)
    assert "Quota" not in _page(ctx)[0]


async def test_a_movie_page_without_a_request_shows_no_limit_line():
    ctx = _ctx(_movie(status=MEDIA_STATUS_PENDING))
    ctx.bot_data["seerr"].get_quota.return_value = _quota(4, 10)
    await _open(ctx)
    assert "Quota" not in _page(ctx)[0]


@pytest.mark.parametrize("perms,status,status_4k,expected", [
    (PERMISSION_REQUEST_4K, None, None,
     [("📨 Request", "tpgo:1:movie:1"), ("✨ Request in 4K", "tpgo4k:1:movie:1")]),
    (0, None, None, [("📨 Request", "tpgo:1:movie:1")]),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_AVAILABLE, None,
     [("✨ Request in 4K", "tpgo4k:1:movie:1")]),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_AVAILABLE, []),
    (0, MEDIA_STATUS_AVAILABLE, None, []),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_PENDING, None,
     [("✨ Request in 4K", "tpgo4k:1:movie:1")]),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_PENDING, MEDIA_STATUS_PENDING, []),
    (0, MEDIA_STATUS_PENDING, None, []),
    (PERMISSION_REQUEST_4K, MEDIA_STATUS_BLOCKLISTED, None, []),
])
async def test_a_movie_pages_request_buttons_follow_the_4k_permission_and_state(
        perms, status, status_4k, expected):
    ctx = _ctx(_movie(status=status, status_4k=status_4k), perms=perms)
    await _open(ctx)
    assert _requests(ctx) == expected


async def test_a_blocklisted_show_offers_no_request():
    ctx = _ctx(_show(status=MEDIA_STATUS_BLOCKLISTED))
    await _open(ctx, "rqm:1:tv:9")
    assert _requests(ctx) == []
    ctx.bot_data["seerr"].get_tv_season_availability.assert_not_awaited()


# --- Request on a movie's page ----------------------------------------------

async def test_request_on_a_movie_page_files_one_request_as_the_viewer():
    ctx = _ctx(_movie())
    _approved(ctx)
    await _open(ctx)
    upd = _tap("tpgo:1:movie:1")
    assert await request_page_go(upd, ctx) == ConversationHandler.END
    create = ctx.bot_data["seerr"].create_request
    create.assert_awaited_once()
    kwargs = create.call_args.kwargs
    assert (kwargs["media_type"], kwargs["tmdb_id"], kwargs["is4k"],
            kwargs["as_plex_token"], kwargs["user_id"]) == (
        "movie", 1, False, "plex-abc", None)
    assert upd.callback_query.edits == []  # the page stays


async def test_request_in_4k_on_a_movie_page_files_the_4k_copy():
    ctx = _ctx(_movie(status=MEDIA_STATUS_AVAILABLE), perms=PERMISSION_REQUEST_4K)
    _approved(ctx)
    await _open(ctx)
    upd = _tap("tpgo4k:1:movie:1")
    await request_page_go(upd, ctx)
    assert ctx.bot_data["seerr"].create_request.call_args.kwargs["is4k"] is True
    assert "[4K]" in upd.callback_query.message.reply_calls[-1]["text"]


async def test_the_result_under_a_movie_page_reads_as_the_confirm_steps_does():
    """Same wording and the same way back to the Hub as the confirm step's
    result, and the Progress card goes out as from the confirm step."""
    confirm_ctx = _ctx(extra={"rq_media": {
        "type": "movie", "tmdb_id": 1, "title": "New Movie", "year": "2026"}})
    _approved(confirm_ctx)
    confirm = _tap("rqgo:1")
    await request_submit(confirm, confirm_ctx)
    ctx = _ctx(_movie())
    _approved(ctx)
    await _open(ctx)
    page = _tap("tpgo:1:movie:1")
    await request_page_go(page, ctx)
    result = page.callback_query.message.reply_calls[-1]
    expected = confirm.callback_query.edits[-1]
    assert result["text"] == expected["text"]
    assert result["text"].startswith("✅ Approved: <b>New Movie (2026)</b>")

    def datas(markup):
        return [b.callback_data for row in markup.inline_keyboard for b in row]
    assert datas(result["reply_markup"]) == datas(expected["reply_markup"])
    card = dict(ctx.bot_data["store"].add_progress_card.call_args.kwargs)
    confirm_card = dict(
        confirm_ctx.bot_data["store"].add_progress_card.call_args.kwargs)
    card.pop("message_id"), confirm_card.pop("message_id")
    assert card == confirm_card
    assert (card["tmdb_id"], card["status"]) == (1, "grabbing")


async def test_a_second_request_tap_while_the_first_is_being_filed_files_nothing():
    ctx = _ctx(_movie())
    await _open(ctx)
    begin_submit(ctx, "rq_submitting", RQ_OWNER_KEY)  # the first tap's
    upd = _tap("tpgo:1:movie:1")
    assert await request_page_go(upd, ctx) == ConversationHandler.END
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


# --- Stale pages ------------------------------------------------------------

async def test_a_request_button_from_an_older_search_files_nothing_and_says_so():
    ctx = _ctx(_movie(), version=2)
    upd = _tap("tpgo:1:movie:1")
    assert await request_page_go(upd, ctx) == RQ_PICK_MEDIA
    assert upd.callback_query.answers == [(STALE, True)]
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


async def test_a_request_button_after_its_search_ended_says_the_menu_is_out_of_date():
    ctx = _ctx()
    upd = _tap("tpgo:1:movie:1")
    await title_page_request_ended(upd, ctx)
    assert upd.callback_query.answers == [
        ("That menu is out of date. /request to search again.", True)]
    assert upd.callback_query.markup_edits == []  # the page keeps its buttons
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


async def test_a_request_button_while_the_request_is_at_a_later_step_says_to_finish_it():
    ctx = _ctx()
    upd = _tap("tpgo:1:movie:1")
    ctx.bot_data["conversations"] = {"request": SimpleNamespace(
        _conversations={(upd.effective_chat.id, USER_ID): RQ_PICK_SEASONS})}
    await title_page_request_ended(upd, ctx)
    assert upd.callback_query.answers == [
        ("Finish or /cancel the open request first.", True)]


async def test_an_older_searchs_request_button_while_the_request_is_at_a_later_step_says_so():
    ctx = _ctx(version=2)
    upd = _tap("tpgo:1:movie:1")
    ctx.bot_data["conversations"] = {"request": SimpleNamespace(
        _conversations={(upd.effective_chat.id, USER_ID): RQ_PICK_SEASONS})}
    await title_page_request_ended(upd, ctx)
    assert upd.callback_query.answers == [(STALE, True)]
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


# --- A show's page ------------------------------------------------------------

async def test_request_on_a_shows_page_opens_the_season_picker_under_it():
    ctx = _ctx(_show())
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False), SeasonAvailability(2, True)]
    await _open(ctx, "rqm:1:tv:9")
    assert _requests(ctx) == [("📨 Request", "tpgo:1:tv:9")]
    upd = _tap("tpgo:1:tv:9")
    assert await request_page_go(upd, ctx) == RQ_PICK_SEASONS
    assert "Which seasons?" in upd.callback_query.message.reply_calls[-1]["text"]
    assert upd.callback_query.edits == []
    ctx.bot_data["seerr"].create_request.assert_not_awaited()


async def test_a_show_with_every_season_covered_says_so_and_keeps_the_list():
    ctx = _ctx(_show())
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False)]
    upd = _tap("tpgo:1:tv:9")
    assert await request_page_go(upd, ctx) == RQ_PICK_MEDIA
    assert ("already available or requested"
            in upd.callback_query.message.reply_calls[-1]["text"])


# --- Request for someone ----------------------------------------------------

def _behalf_ctx(*results, **kwargs):
    return _ctx(*results, admin=True, extra={
        "rq_for": dict(PERSON), "rq_for_picked": True}, **kwargs)


async def test_a_page_for_someone_names_them_and_offers_only_request():
    ctx = _behalf_ctx(_movie())
    await _open(ctx)
    text, buttons = _page(ctx)
    assert "👥 Requesting for Person 1." in text
    assert buttons == [("📨 Request", "tpgo:1:movie:1"), ("🗑 Dismiss", "rqx")]


@pytest.mark.parametrize("status,expected", [
    (MEDIA_STATUS_PENDING, [("📨 Request", "tpgo:1:tv:9"), ("🗑 Dismiss", "rqx")]),
    (MEDIA_STATUS_PARTIALLY_AVAILABLE,
     [("📨 Request", "tpgo:1:tv:9"), ("🗑 Dismiss", "rqx")]),
])
async def test_a_show_page_for_someone_offers_request_for_seasons_left(
        status, expected):
    ctx = _behalf_ctx(_show(status=status))
    ctx.bot_data["seerr"].get_tv_season_availability.return_value = [
        SeasonAvailability(1, False), SeasonAvailability(2, True)]
    await _open(ctx, "rqm:1:tv:9")
    assert _page(ctx)[1] == expected


@pytest.mark.parametrize("perms,expected", [
    (0, [("🗑 Dismiss", "rqx")]),
    (PERMISSION_REQUEST_4K,
     [("✨ Request in 4K", "tpgo4k:1:movie:1"), ("🗑 Dismiss", "rqx")]),
])
async def test_a_movie_on_its_way_for_someone_offers_request_in_4k_when_allowed_and_no_subscribe(
        perms, expected):
    ctx = _behalf_ctx(_movie(status=MEDIA_STATUS_PENDING))
    ctx.bot_data["seerr"].get_user_permissions = AsyncMock(return_value=perms)
    await _open(ctx)
    assert _page(ctx)[1] == expected


async def test_request_on_a_page_for_someone_files_as_that_person():
    ctx = _behalf_ctx(_movie())
    _approved(ctx)
    await _open(ctx)
    upd = _tap("tpgo:1:movie:1")
    await request_page_go(upd, ctx)
    kwargs = ctx.bot_data["seerr"].create_request.call_args.kwargs
    assert kwargs["user_id"] == 21
    assert "Approved for Person 1" in upd.callback_query.message.reply_calls[-1]["text"]


async def test_a_page_for_someone_whose_pick_was_lost_files_nothing():
    ctx = _behalf_ctx(_movie())
    await _open(ctx)
    ctx.user_data.pop("rq_for")
    upd = _tap("tpgo:1:movie:1")
    assert await request_page_go(upd, ctx) == ConversationHandler.END
    ctx.bot_data["seerr"].create_request.assert_not_awaited()
    assert CLEARED in upd.callback_query.message.reply_calls[-1]["text"]
    assert upd.callback_query.edits == []


async def test_a_page_for_someone_after_its_chats_flows_were_reset_files_nothing():
    ctx = _behalf_ctx(_movie())
    await _open(ctx)
    upd = _tap("tpgo:1:movie:1")
    ctx.user_data["flow_gen"] = 3
    ctx.user_data["flow_ended_at"] = {upd.effective_chat.id: 3}
    await request_page_go(upd, ctx)
    ctx.bot_data["seerr"].create_request.assert_not_awaited()
    assert CLEARED in upd.callback_query.message.reply_calls[-1]["text"]


async def test_an_admins_page_request_with_another_searchs_snapshot_files_nothing():
    ctx = _behalf_ctx(_movie())
    await _open(ctx)
    ctx.user_data["rq_confirm_for"]["version"] = 0
    upd = _tap("tpgo:1:movie:1")
    await request_page_go(upd, ctx)
    ctx.bot_data["seerr"].create_request.assert_not_awaited()
    assert ("Lost conversation state"
            in upd.callback_query.message.reply_calls[-1]["text"])


# --- An expired Plex sign-in ------------------------------------------------

async def test_a_rejected_sign_in_on_a_movie_page_saves_the_request_and_resumes_it():
    ctx = _ctx(_movie())
    create = ctx.bot_data["seerr"].create_request
    create.side_effect = [PlexTokenInvalidError(),
                          CreatedRequest(id=5, status=REQUEST_STATUS_APPROVED)]
    await _open(ctx)
    upd = _tap("tpgo:1:movie:1")
    assert await request_page_go(upd, ctx) == ConversationHandler.END
    assert "sign-in is no longer valid" in upd.callback_query.message.reply_calls[-1]["text"]
    assert upd.callback_query.edits == []
    marker = ctx.user_data["relink_resume"]
    assert marker["kind"] == "submit_request"
    resumed = make_update(text="", user_id=USER_ID)
    await _resume_submit_request(resumed, ctx, marker["payload"])
    assert create.await_count == 2
    assert create.call_args.kwargs["tmdb_id"] == 1
    assert resumed.effective_message.reply_calls[-1]["text"] == (
        "✅ Approved: New Movie (2026) is being grabbed.")
