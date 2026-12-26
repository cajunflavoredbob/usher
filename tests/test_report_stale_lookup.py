"""#219: a title search or season lookup in the report flow that the report
moves on from while the Seerr call runs (another title tapped, a newer
search, a /cancel) changes nothing and ends quietly, so the filed Ticket and
its Auto-fix act on the title the report names. The Auto-fix confirm names the show, season and episode."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from bot.callback_prefixes import (ISSUE_TYPE, TICKET_AUTOFIX_CONFIRM,
                                   TICKET_AUTOFIX_OFFER, TICKET_EPISODE,
                                   TICKET_MEDIA, TICKET_RESEARCH_PARENT,
                                   TICKET_SEASON)
from bot.shared import ISSUE_OWNER_KEY, PICK_MEDIA, PICK_SEASON, claim_draft
from bot.ticket_flow import (ticket_confirm_autofix, ticket_description,
                             ticket_offer_autofix, ticket_pick_episode,
                             ticket_pick_media, ticket_pick_season,
                             ticket_pick_type, ticket_research_parent,
                             ticket_cancel, ticket_title)
from telegram.ext import ConversationHandler

from fix_result import FixResult
from seerr import CreatedIssue, MediaResult, TvSeason
from tests._handler_harness import make_ctx, make_link, make_update

USER = 42
ADMIN = 999
VIDEO = 1
SHOW_A = MediaResult("tv", 101, "Show A", "2001", 11)
SHOW_B = MediaResult("tv", 202, "Show B", "2002", 22)
MOVIE_C = MediaResult("movie", 303, "Movie C", "2003", None)
TVDB = {101: 1001, 202: 2002}
SEASONS = {101: [TvSeason(season_number=1, episode_count=9),
                 TvSeason(season_number=2, episode_count=9)],
           202: [TvSeason(season_number=1, episode_count=4)]}


def _ctx():
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER),
                   bot_data_overrides={"autofix_allow_all": True})
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    ctx.user_data["search_version"] = 3
    ctx.user_data["search_results"] = {
        "version": 3,
        "by_key": {(r.media_type, r.tmdb_id): r for r in (SHOW_A, SHOW_B)}}
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=77, url="http://seerr.example/issues/77"))
    ctx.bot_data["store"].add_ticket_followup = AsyncMock()
    ctx.bot_data["sonarr"].auto_fix_episode = AsyncMock(
        return_value=FixResult(status="ok", message="done",
                               steps_done=["delete", "search"],
                               poll_info={"series_id": 8, "episode_id": 9,
                                          "episode_ids": [9]}))
    return ctx


def _slow_lookups(ctx, *, a_fails: bool = False):
    """get_tv_seasons where Show A's answer waits for the returned event."""
    release_a = asyncio.Event()

    async def get_tv_seasons(tmdb_id):
        if tmdb_id == SHOW_A.tmdb_id:
            await release_a.wait()
            if a_fails:
                raise RuntimeError("lookup failed")
        return SEASONS[tmdb_id], TVDB[tmdb_id]

    ctx.bot_data["seerr"].get_tv_seasons = AsyncMock(side_effect=get_tv_seasons)
    return release_a


def _tap(data: str):
    return make_update(callback_data=data, user_id=USER)


async def _tap_a_then_b(ctx, release_a):
    """Tap Show A, then Show B while A's lookup still runs, then let A's
    lookup finish. Returns (A's tap, A's state, B's tap, B's state)."""
    tap_a = _tap(f"{TICKET_MEDIA}:3:tv:{SHOW_A.tmdb_id}")
    a_task = asyncio.ensure_future(ticket_pick_media(tap_a, ctx))
    await asyncio.sleep(0)
    tap_b = _tap(f"{TICKET_MEDIA}:3:tv:{SHOW_B.tmdb_id}")
    b_state = await ticket_pick_media(tap_b, ctx)
    release_a.set()
    a_state = await a_task
    return tap_a, a_state, tap_b, b_state


def _sonarr_tvdb_ids(ctx) -> set:
    """Every TVDb id the fake Sonarr was called with (first argument)."""
    sonarr = ctx.bot_data["sonarr"]
    ids = set()
    for mock in vars(sonarr).values():
        for call in getattr(mock, "await_args_list", []):
            if call.args:
                ids.add(call.args[0])
    return ids


async def test_the_filed_ticket_and_auto_fix_act_on_the_second_show_when_the_first_lookup_is_slower():
    ctx = _ctx()
    release_a = _slow_lookups(ctx)
    tap_a, a_state, _tap_b, b_state = await _tap_a_then_b(ctx, release_a)
    assert b_state == PICK_SEASON
    seasons_offered = set(ctx.user_data["seasons"])

    await ticket_pick_season(_tap(f"{TICKET_SEASON}:3:1"), ctx)
    await ticket_pick_episode(_tap(f"{TICKET_EPISODE}:3:2"), ctx)
    await ticket_pick_type(_tap(f"{ISSUE_TYPE}:3:{VIDEO}"), ctx)
    await ticket_description(make_update(text="the picture is green",
                                         user_id=USER), ctx)
    await ticket_offer_autofix(_tap(f"{TICKET_AUTOFIX_OFFER}:3:yes"), ctx)
    await ticket_confirm_autofix(_tap(f"{TICKET_AUTOFIX_CONFIRM}:3:yes"), ctx)

    create = ctx.bot_data["seerr"].create_issue
    create.assert_awaited_once()
    assert create.await_args.kwargs["seerr_media_id"] == SHOW_B.seerr_media_id
    assert TVDB[SHOW_A.tmdb_id] not in _sonarr_tvdb_ids(ctx)
    ctx.bot_data["sonarr"].auto_fix_episode.assert_awaited_once_with(
        TVDB[SHOW_B.tmdb_id], 1, 2)
    # A's late lookup ended quietly and left B's report as it was.
    assert a_state is None
    assert tap_a.callback_query.edits == []
    assert seasons_offered == {1}


async def test_a_failed_lookup_for_the_first_show_does_not_end_the_second_shows_report():
    ctx = _ctx()
    release_a = _slow_lookups(ctx, a_fails=True)
    tap_a, a_state, _tap_b, b_state = await _tap_a_then_b(ctx, release_a)
    assert b_state == PICK_SEASON
    assert a_state is None
    assert tap_a.callback_query.edits == []
    assert ctx.user_data["media"]["title"] == "Show B"
    assert ctx.user_data["media"]["tvdb_id"] == TVDB[SHOW_B.tmdb_id]


async def test_a_lookup_that_finishes_after_a_cancel_changes_nothing():
    ctx = _ctx()
    release_a = _slow_lookups(ctx)
    tap_a = _tap(f"{TICKET_MEDIA}:3:tv:{SHOW_A.tmdb_id}")
    a_task = asyncio.ensure_future(ticket_pick_media(tap_a, ctx))
    await asyncio.sleep(0)
    cancel = make_update(text="/cancel", user_id=USER)
    assert await ticket_cancel(cancel, ctx) == ConversationHandler.END
    assert cancel.effective_message.reply_calls[-1]["text"].startswith(
        "Cancelled.")
    release_a.set()
    assert await a_task is None
    assert tap_a.callback_query.edits == []
    assert "media" not in ctx.user_data
    assert "seasons" not in ctx.user_data


async def test_a_lookup_that_finishes_after_a_title_not_in_the_library_was_tapped_changes_nothing():
    ctx = _ctx()
    ctx.user_data["search_results"]["by_key"][("movie", MOVIE_C.tmdb_id)] = MOVIE_C
    release_a = _slow_lookups(ctx)
    tap_a = _tap(f"{TICKET_MEDIA}:3:tv:{SHOW_A.tmdb_id}")
    a_task = asyncio.ensure_future(ticket_pick_media(tap_a, ctx))
    await asyncio.sleep(0)
    tap_c = _tap(f"{TICKET_MEDIA}:3:movie:{MOVIE_C.tmdb_id}")
    assert await ticket_pick_media(tap_c, ctx) == ConversationHandler.END
    release_a.set()
    # A's late lookup edits nothing and brings back no season picker.
    assert await a_task is None
    assert tap_a.callback_query.edits == []
    (c_answer,) = tap_c.callback_query.edits
    assert "isn't in the library" in c_answer["text"]
    buttons = [b.text for row in c_answer["reply_markup"].inline_keyboard
               for b in row]
    assert "📥 Request it instead" in buttons
    assert "seasons" not in ctx.user_data


async def test_a_lookup_that_finishes_after_a_newer_search_leaves_that_list():
    ctx = _ctx()
    release_a = _slow_lookups(ctx)
    ctx.user_data["research_parent"] = "Show B"
    ctx.bot_data["seerr"].search = AsyncMock(return_value=[SHOW_B])
    tap_a = _tap(f"{TICKET_MEDIA}:3:tv:{SHOW_A.tmdb_id}")
    a_task = asyncio.ensure_future(ticket_pick_media(tap_a, ctx))
    await asyncio.sleep(0)
    research = _tap(f"{TICKET_RESEARCH_PARENT}:3")
    assert await ticket_research_parent(research, ctx) == PICK_MEDIA
    release_a.set()
    assert await a_task is None
    assert tap_a.callback_query.edits == []
    assert "tvdb_id" not in ctx.user_data["media"]
    assert "seasons" not in ctx.user_data


async def test_the_auto_fix_confirm_names_the_show_season_and_episode():
    ctx = _ctx()
    ctx.user_data.update({
        "media": {"type": "tv", "tmdb_id": 202, "tvdb_id": 2002,
                  "seerr_media_id": 22, "title": "Show B", "year": "2002"},
        "season": 3, "episode": 7, "issue_type": VIDEO})
    # The Sonarr line says nothing about the show when it can't check.
    ctx.bot_data["sonarr"].describe_episode = AsyncMock(
        return_value="Episode: couldn't check which episode this is.")
    offer = _tap(f"{TICKET_AUTOFIX_OFFER}:3:yes")
    await ticket_offer_autofix(offer, ctx)
    text = offer.callback_query.edits[-1]["text"]
    assert "Show: Show B (2002) - S03E07" in text
    assert "couldn't check which episode" in text


def _slow_searches(ctx, *, old_fails: bool = False):
    """search where the "old" query waits for the returned event."""
    release_old = asyncio.Event()
    results = {"old": [SHOW_A], "new": [SHOW_B]}

    async def search(query, limit=None, **kw):
        if query == "old":
            await release_old.wait()
            if old_fails:
                raise RuntimeError("search failed")
        return results[query]

    ctx.bot_data["seerr"].search = AsyncMock(side_effect=search)
    return release_old


async def _old_then_new(ctx, release_old):
    old = make_update(text="old", user_id=USER)
    old_task = asyncio.ensure_future(ticket_title(old, ctx))
    await asyncio.sleep(0)
    new = make_update(text="new", user_id=USER)
    new_state = await ticket_title(new, ctx)
    release_old.set()
    old_state = await old_task
    return old, old_state, new, new_state


async def test_an_older_search_that_finishes_last_does_not_replace_the_newer_list():
    ctx = _ctx()
    release_old = _slow_searches(ctx)
    old, old_state, new, new_state = await _old_then_new(ctx, release_old)
    assert new_state == PICK_MEDIA
    assert old_state is None
    assert old.effective_message.reply_calls == []
    assert list(ctx.user_data["search_results"]["by_key"]) == [
        ("tv", SHOW_B.tmdb_id)]
    # The newer list's buttons still pick from it.
    (button, *_), *_ = new.effective_message.reply_calls[-1][
        "reply_markup"].inline_keyboard
    ctx.bot_data["seerr"].get_tv_seasons = AsyncMock(
        return_value=(SEASONS[SHOW_B.tmdb_id], TVDB[SHOW_B.tmdb_id]))
    assert await ticket_pick_media(_tap(button.callback_data), ctx) == PICK_SEASON
    assert ctx.user_data["media"]["title"] == "Show B"


async def test_a_search_that_finishes_after_a_cancel_changes_nothing():
    ctx = _ctx()
    ctx.user_data.pop("search_results")
    release_old = _slow_searches(ctx)
    old = make_update(text="old", user_id=USER)
    claim_draft(ctx, old, ISSUE_OWNER_KEY)
    old_task = asyncio.ensure_future(ticket_title(old, ctx))
    await asyncio.sleep(0)
    cancel = make_update(text="/cancel", user_id=USER)
    assert await ticket_cancel(cancel, ctx) == ConversationHandler.END
    release_old.set()
    assert await old_task is None
    assert old.effective_message.reply_calls == []
    assert "search_results" not in ctx.user_data


async def test_an_older_search_that_fails_last_does_not_end_the_newer_list():
    ctx = _ctx()
    release_old = _slow_searches(ctx, old_fails=True)
    old, old_state, _new, new_state = await _old_then_new(ctx, release_old)
    assert new_state == PICK_MEDIA
    assert old_state is None
    assert old.effective_message.reply_calls == []
    assert list(ctx.user_data["search_results"]["by_key"]) == [
        ("tv", SHOW_B.tmdb_id)]


async def test_a_newer_search_is_kept_when_the_older_one_finishes_first():
    ctx = _ctx()
    release_new = asyncio.Event()

    async def search(query, limit=None, **kw):
        if query == "new":
            await release_new.wait()
        return {"old": [SHOW_A], "new": [SHOW_B]}[query]

    ctx.bot_data["seerr"].search = AsyncMock(side_effect=search)
    old = make_update(text="old", user_id=USER)
    old_task = asyncio.ensure_future(ticket_title(old, ctx))
    await asyncio.sleep(0)
    new = make_update(text="new", user_id=USER)
    new_task = asyncio.ensure_future(ticket_title(new, ctx))
    await asyncio.sleep(0)
    await old_task
    release_new.set()
    assert await new_task == PICK_MEDIA
    assert list(ctx.user_data["search_results"]["by_key"]) == [
        ("tv", SHOW_B.tmdb_id)]
