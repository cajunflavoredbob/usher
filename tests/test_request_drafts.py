"""Each title a search takes toward a Request is a title draft with a stamp
of its own. Its season picker's buttons but Cancel carry that stamp and
each confirm's Request buttons one of their own; a tap with an older one of
the same search that reaches its handler files nothing and says it is out of
date; a picker or confirm whose title draft was replaced during its slow calls is
not sent; and what is filed is what the confirm named."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

from telegram.ext import ConversationHandler

from seerr import (
    REQUEST_STATUS_APPROVED,
    CreatedRequest,
    MediaResult,
    SeasonAvailability,
)
from bot.request_flow import (
    request_back_to_list,
    request_page_go,
    request_pick_media,
    request_seasons_done,
    request_start,
    request_submit,
    request_toggle_season,
)
from bot.shared import BTN_TTL_SECONDS, RQ_CONFIRM, RQ_PICK_MEDIA, RQ_PICK_SEASONS

from tests._handler_harness import make_ctx, make_link, make_update
from tests.test_request_behalf_snapshot import _last_menu, h  # noqa: F401 (fixture)

USER_ID = 42
ADMIN_ID = 999
OUT_OF_DATE = "That menu is out of date: use the newest one."
SEARCH_ENDED = "That menu is out of date. /request to search again."
STILL_SENDING = ("Still sending your other Request, so this one wasn't "
                 "sent. Once it's sent, /request to search again.")

SHOW_A = MediaResult("tv", 9, "Alpha Show", "2024", None)
SHOW_B = MediaResult("tv", 10, "Beta Show", "2025", None)
MOVIE_1 = MediaResult("movie", 1, "First Movie", "2026", None)
MOVIE_2 = MediaResult("movie", 2, "Second Movie", "2026", None)
SEASONS = {9: [SeasonAvailability(1, True), SeasonAvailability(2, True),
               SeasonAvailability(3, True)],
           10: [SeasonAvailability(1, True), SeasonAvailability(2, True)]}


def _ctx(*results):
    """A Linked user's open search (version 1) holding `results`."""
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID),
                   user_data={
                       "rq_search_version": 1,
                       "rq_search_results": {"version": 1, "by_key": {
                           (r.media_type, r.tmdb_id): r for r in results}},
                       "rq_perms": 0,
                   })
    ctx.args = []
    ctx.bot_data["conversations"] = {}
    seerr = ctx.bot_data["seerr"]
    seerr.get_tv_season_availability.side_effect = lambda tmdb_id: SEASONS[tmdb_id]
    seerr.create_request.return_value = CreatedRequest(
        id=5, status=REQUEST_STATUS_APPROVED)
    return ctx


def _tap(data):
    return make_update(callback_data=data, user_id=USER_ID)


def _button(markup, label):
    return next(b.callback_data for row in markup.inline_keyboard
                for b in row if b.text == label)


async def _open_picker(ctx, show, *, from_list=False):
    """Open `show`'s page from the list (from the picker or confirm step
    when `from_list`), tap its Request; returns the picker's markup."""
    number = _tap(f"rqm:1:tv:{show.tmdb_id}")
    if from_list:
        await request_back_to_list(number, ctx)
    else:
        assert await request_pick_media(number, ctx) == RQ_PICK_MEDIA
    go = _tap(f"tpgo:1:tv:{show.tmdb_id}")
    assert await request_page_go(go, ctx) == RQ_PICK_SEASONS
    return go.callback_query.message.reply_calls[-1]["reply_markup"]


async def _to_confirm(ctx, picker, season):
    """Tick `season` on `picker` and tap Done; returns (confirm text, markup)."""
    await request_toggle_season(_tap(_button(picker, f"S{season}")), ctx)
    done = _tap(_button(picker, "▶️ Done"))
    assert await request_seasons_done(done, ctx) == RQ_CONFIRM
    return done.callback_query.edits[-1]["text"], done.callback_query.edits[-1]["reply_markup"]


def _filed(ctx):
    return [(c.kwargs["tmdb_id"], c.kwargs["seasons"])
            for c in ctx.bot_data["seerr"].create_request.call_args_list]


async def test_request_on_an_older_shows_confirm_files_nothing_and_says_it_is_out_of_date():
    ctx = _ctx(SHOW_A, SHOW_B)
    _, confirm_a = await _to_confirm(ctx, await _open_picker(ctx, SHOW_A), 1)
    picker_b = await _open_picker(ctx, SHOW_B, from_list=True)
    _, confirm_b = await _to_confirm(ctx, picker_b, 2)
    old = _tap(_button(confirm_a, "✅ Request"))
    await request_submit(old, ctx)
    assert old.callback_query.answers == [(OUT_OF_DATE, True)]
    assert _filed(ctx) == []
    await request_submit(_tap(_button(confirm_b, "✅ Request")), ctx)
    assert _filed(ctx) == [(10, [2])]


async def test_one_show_opened_twice_files_only_the_newer_confirms_seasons():
    ctx = _ctx(SHOW_A)
    _, first = await _to_confirm(ctx, await _open_picker(ctx, SHOW_A), 1)
    _, second = await _to_confirm(
        ctx, await _open_picker(ctx, SHOW_A, from_list=True), 3)
    old = _tap(_button(first, "✅ Request"))
    await request_submit(old, ctx)
    assert old.callback_query.answers == [(OUT_OF_DATE, True)]
    assert _filed(ctx) == []
    await request_submit(_tap(_button(second, "✅ Request")), ctx)
    assert _filed(ctx) == [(9, [3])]


async def test_a_season_tap_on_an_older_picker_leaves_the_newer_pick_alone():
    ctx = _ctx(SHOW_A, SHOW_B)
    picker_a = await _open_picker(ctx, SHOW_A)
    await _open_picker(ctx, SHOW_B, from_list=True)
    old = _tap(_button(picker_a, "S3"))
    assert await request_toggle_season(old, ctx) == RQ_PICK_SEASONS
    assert old.callback_query.answers == [(OUT_OF_DATE, True)]
    assert ctx.user_data["rq_selected"] == set()


async def test_a_shows_picker_is_not_sent_when_another_shows_request_is_tapped_during_its_season_read():
    ctx = _ctx(SHOW_A, SHOW_B)
    await request_pick_media(_tap("rqm:1:tv:9"), ctx)
    await request_pick_media(_tap("rqm:1:tv:10"), ctx)
    seerr = ctx.bot_data["seerr"]
    go_b = _tap("tpgo:1:tv:10")

    async def read_seasons(tmdb_id):
        if tmdb_id == 9:  # B's Request is tapped while A's seasons load
            seerr.get_tv_season_availability.side_effect = (
                lambda n: SEASONS[n])
            await request_page_go(go_b, ctx)
        return SEASONS[tmdb_id]
    seerr.get_tv_season_availability.side_effect = read_seasons
    go_a = _tap("tpgo:1:tv:9")
    await request_page_go(go_a, ctx)
    assert go_a.callback_query.message.reply_calls == []
    assert "Beta Show" in go_b.callback_query.message.reply_calls[-1]["text"]
    assert ctx.user_data["rq_media"]["tmdb_id"] == 10
    assert ([s.season_number for s in ctx.user_data["rq_seasons"]]
            == [1, 2])


async def test_a_confirm_is_not_drawn_when_another_title_is_opened_during_its_slow_calls():
    ctx = _ctx(SHOW_A, SHOW_B)
    picker_a = await _open_picker(ctx, SHOW_A)
    await request_toggle_season(_tap(_button(picker_a, "S1")), ctx)
    seerr = ctx.bot_data["seerr"]
    quota = seerr.get_quota.return_value

    async def read_quota(*_args, **_kwargs):
        # B's number on the list is tapped while A's confirm loads.
        seerr.get_quota.side_effect = None
        await request_back_to_list(_tap("rqm:1:tv:10"), ctx)
        return quota
    seerr.get_quota.side_effect = read_quota
    done = _tap(_button(picker_a, "▶️ Done"))
    await request_seasons_done(done, ctx)
    assert done.callback_query.edits == []


async def test_a_done_tapped_again_while_the_first_confirm_loads_draws_only_the_later_one():
    ctx = _ctx(SHOW_A)
    picker = await _open_picker(ctx, SHOW_A)
    await request_toggle_season(_tap(_button(picker, "S1")), ctx)
    seerr = ctx.bot_data["seerr"]
    quota = seerr.get_quota.return_value
    second = _tap(_button(picker, "▶️ Done"))

    async def read_quota(*_args, **_kwargs):
        seerr.get_quota.side_effect = None
        await request_toggle_season(_tap(_button(picker, "S3")), ctx)
        await request_seasons_done(second, ctx)
        return quota
    seerr.get_quota.side_effect = read_quota
    first = _tap(_button(picker, "▶️ Done"))
    await request_seasons_done(first, ctx)
    assert first.callback_query.edits == []
    confirm = second.callback_query.edits[-1]
    assert "S1, S3</b>?" in confirm["text"]
    await request_submit(_tap(_button(confirm["reply_markup"], "✅ Request")), ctx)
    assert _filed(ctx) == [(9, [1, 3])]


async def test_a_confirm_is_not_drawn_when_another_shows_picker_opens_during_its_slow_calls():
    ctx = _ctx(SHOW_A, SHOW_B)
    picker_a = await _open_picker(ctx, SHOW_A)
    await request_toggle_season(_tap(_button(picker_a, "S1")), ctx)
    seerr = ctx.bot_data["seerr"]
    quota = seerr.get_quota.return_value

    async def read_quota(*_args, **_kwargs):
        # B's Request opens B's picker while A's confirm loads.
        seerr.get_quota.side_effect = None
        await request_page_go(_tap("tpgo:1:tv:10"), ctx)
        return quota
    seerr.get_quota.side_effect = read_quota
    done = _tap(_button(picker_a, "▶️ Done"))
    await request_seasons_done(done, ctx)
    assert done.callback_query.edits == []
    assert ctx.user_data["rq_media"]["tmdb_id"] == 10


async def test_a_season_tapped_while_the_confirm_loads_is_neither_named_nor_filed():
    ctx = _ctx(SHOW_A)
    picker = await _open_picker(ctx, SHOW_A)
    await request_toggle_season(_tap(_button(picker, "S1")), ctx)
    seerr = ctx.bot_data["seerr"]
    quota = seerr.get_quota.return_value

    async def read_quota(*_args, **_kwargs):
        seerr.get_quota.side_effect = None
        await request_toggle_season(_tap(_button(picker, "S3")), ctx)
        return quota
    seerr.get_quota.side_effect = read_quota
    done = _tap(_button(picker, "▶️ Done"))
    await request_seasons_done(done, ctx)
    confirm = done.callback_query.edits[-1]
    assert "Alpha Show (2024) - S1</b>?" in confirm["text"]
    await request_submit(_tap(_button(confirm["reply_markup"], "✅ Request")), ctx)
    assert _filed(ctx) == [(9, [1])]


async def test_a_second_movie_tapped_while_the_first_is_filed_is_told_why_it_was_not():
    ctx = _ctx(MOVIE_1, MOVIE_2)
    await request_pick_media(_tap("rqm:1:movie:1"), ctx)
    await request_pick_media(_tap("rqm:1:movie:2"), ctx)
    seerr = ctx.bot_data["seerr"]
    created = seerr.create_request.return_value
    second = _tap("tpgo:1:movie:2")

    async def file(**_kwargs):
        seerr.create_request.side_effect = None
        await request_page_go(second, ctx)
        return created
    seerr.create_request.side_effect = file
    assert await request_page_go(_tap("tpgo:1:movie:1"), ctx) == ConversationHandler.END
    assert second.callback_query.answers == [(STILL_SENDING, True)]
    assert [c.kwargs["tmdb_id"] for c in seerr.create_request.call_args_list] == [1]


async def test_request_in_4k_tapped_while_the_standard_copy_is_filed_is_told_why_it_was_not():
    ctx = _ctx(MOVIE_1)
    ctx.user_data["rq_perms"] = 0
    await request_pick_media(_tap("rqm:1:movie:1"), ctx)
    seerr = ctx.bot_data["seerr"]
    created = seerr.create_request.return_value
    four_k = _tap("tpgo4k:1:movie:1")

    async def file(**_kwargs):
        seerr.create_request.side_effect = None
        await request_page_go(four_k, ctx)
        return created
    seerr.create_request.side_effect = file
    await request_page_go(_tap("tpgo:1:movie:1"), ctx)
    assert four_k.callback_query.answers == [(STILL_SENDING, True)]
    assert [c.kwargs["is4k"] for c in seerr.create_request.call_args_list] == [False]


async def _three_pickers_from_one_list(h) -> tuple[int, int]:
    """Search, then open three shows' pages and pickers from the list.
    Returns (version, the list's message id)."""
    seerr = h.app.bot_data["seerr"]
    shows = [MediaResult("tv", 20 + i, f"Show {i}", "2024", None) for i in range(3)]
    seerr.search = AsyncMock(return_value=[*shows, MOVIE_1])
    seerr.get_tv_season_availability = AsyncMock(
        return_value=[SeasonAvailability(1, True)])
    await h.say("/request show")
    version = h.user_data["rq_search_version"]
    listing = _last_menu(h)
    for show in shows:
        await h.tap(f"rqm:{version}:tv:{show.tmdb_id}", listing)
        await h.tap(f"tpgo:{version}:tv:{show.tmdb_id}", _last_menu(h))
        assert "Which seasons?" in h.sent[-1]
    return version, listing


async def test_the_search_lists_numbers_pass_the_button_gate_after_three_shows_pickers_were_opened(h):
    version, listing = await _three_pickers_from_one_list(h)
    await h.tap(f"rqm:{version}:movie:1", listing)
    assert "First Movie" in h.sent[-1]


async def test_a_search_list_older_than_the_button_lifetime_stays_behind_the_button_gate(
        h, monkeypatch):
    version, listing = await _three_pickers_from_one_list(h)
    sent = len(h.sent)
    old = time.time() - BTN_TTL_SECONDS - 60
    monkeypatch.setattr(time, "time", lambda: old)
    await h.tap(f"rqm:{version}:movie:1", listing)
    assert len(h.sent) == sent



async def test_a_movie_refused_while_another_is_filed_files_after_searching_again_as_told():
    ctx = _ctx(MOVIE_1, MOVIE_2)
    await request_pick_media(_tap("rqm:1:movie:2"), ctx)
    seerr = ctx.bot_data["seerr"]
    created = seerr.create_request.return_value
    second = _tap("tpgo:1:movie:2")

    async def file(**_kwargs):
        seerr.create_request.side_effect = None
        await request_page_go(second, ctx)
        return created
    seerr.create_request.side_effect = file
    await request_page_go(_tap("tpgo:1:movie:1"), ctx)
    assert "/request to search again" in second.callback_query.answers[0][0]
    seerr.search.return_value = [MOVIE_2]
    ctx.args = ["second", "movie"]
    await request_start(make_update(text="/request second movie",
                                    user_id=USER_ID), ctx)
    version = ctx.user_data["rq_search_version"]
    await request_pick_media(_tap(f"rqm:{version}:movie:2"), ctx)
    await request_page_go(_tap(f"tpgo:{version}:movie:2"), ctx)
    assert [c.kwargs["tmdb_id"] for c in seerr.create_request.call_args_list] == [1, 2]


async def test_a_shows_picker_whose_search_ended_during_its_season_read_says_the_menu_is_out_of_date():
    ctx = _ctx(MOVIE_1, SHOW_B)
    seerr = ctx.bot_data["seerr"]
    filed, seasons_read = asyncio.Event(), asyncio.Event()
    created = seerr.create_request.return_value

    async def file(**_kwargs):
        await filed.wait()
        return created

    async def read_seasons(tmdb_id):
        await seasons_read.wait()
        return SEASONS[tmdb_id]
    seerr.create_request.side_effect = file
    seerr.get_tv_season_availability.side_effect = read_seasons
    movie = asyncio.ensure_future(request_page_go(_tap("tpgo:1:movie:1"), ctx))
    await asyncio.sleep(0)
    go_b = _tap("tpgo:1:tv:10")
    show = asyncio.ensure_future(request_page_go(go_b, ctx))
    await asyncio.sleep(0)
    filed.set()
    await movie  # the movie's Request ends the search
    seasons_read.set()
    await show
    assert [c["text"] for c in go_b.callback_query.message.reply_calls] == [SEARCH_ENDED]


async def test_the_same_show_with_other_seasons_tapped_while_the_first_is_filed_is_told_why():
    ctx = _ctx(SHOW_A)
    _, first = await _to_confirm(ctx, await _open_picker(ctx, SHOW_A), 1)
    seerr = ctx.bot_data["seerr"]
    created = seerr.create_request.return_value
    later = {}

    async def file(**_kwargs):
        seerr.create_request.side_effect = None
        _, confirm = await _to_confirm(
            ctx, await _open_picker(ctx, SHOW_A, from_list=True), 2)
        later["tap"] = _tap(_button(confirm, "✅ Request"))
        await request_submit(later["tap"], ctx)
        return created
    seerr.create_request.side_effect = file
    await request_submit(_tap(_button(first, "✅ Request")), ctx)
    assert later["tap"].callback_query.answers == [(STILL_SENDING, True)]
    assert _filed(ctx) == [(9, [1])]


async def test_request_on_a_confirm_overtaken_by_a_later_done_of_the_same_show_is_out_of_date():
    ctx = _ctx(SHOW_A)
    picker = await _open_picker(ctx, SHOW_A)
    await request_toggle_season(_tap(_button(picker, "S1")), ctx)
    first, second = _tap(_button(picker, "▶️ Done")), _tap(_button(picker, "▶️ Done"))
    draw_first = first.callback_query.edit_message_text

    async def edit(text, **kwargs):
        # S3 and Done again while the first confirm is on its way.
        first.callback_query.edit_message_text = draw_first
        await request_toggle_season(_tap(_button(picker, "S3")), ctx)
        await request_seasons_done(second, ctx)
        return await draw_first(text, **kwargs)
    first.callback_query.edit_message_text = edit
    await request_seasons_done(first, ctx)
    confirm = first.callback_query.edits[-1]
    assert "S1</b>?" in confirm["text"]
    old = _tap(_button(confirm["reply_markup"], "✅ Request"))
    await request_submit(old, ctx)
    assert old.callback_query.answers == [(OUT_OF_DATE, True)]
    assert _filed(ctx) == []
    await request_submit(_tap(_button(
        second.callback_query.edits[-1]["reply_markup"], "✅ Request")), ctx)
    assert _filed(ctx) == [(9, [1, 3])]


async def test_a_number_on_a_message_that_is_not_the_search_list_stays_behind_the_button_gate(h):
    seerr = h.app.bot_data["seerr"]
    seerr.search = AsyncMock(return_value=[MOVIE_1])
    await h.say("/request movie")
    version = h.user_data["rq_search_version"]
    sent = len(h.sent)
    await h.tap(f"rqm:{version}:movie:1", 9999)
    assert len(h.sent) == sent
