"""The Admin's Fix menu on a Subtitles Ticket (#101): Search, Replace and Sync
subtitles beside Redownload and Mark Failed. Each runs the Subtitle fix the
Reporter's matching choice runs, with no daily limit and the per-title lock,
and never calls the Sonarr or Radarr delete. A real temporary store holds the
Fix rows; fakes stand in for Bazarr, Radarr, Sonarr and Seerr."""
from __future__ import annotations

import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot import subtitle_fix as sfx
from bot.callback_prefixes import (ASK_ADMIN, TK_BACK, TK_BACK_DM,
                                   TK_BACK_LIST, TK_FIX_SUB_LANG,
                                   TK_FIX_SUB_REPLACE, TK_FIX_SUB_SEARCH,
                                   TK_FIX_SUB_SYNC, TK_OPEN)
from bot.shared import media_action_key, try_begin_action
from bot.tickets import tk_fix, tk_fix_subtitle_language, tk_fix_subtitles
from bazarr import TitleNotSearchableError
from http_util import TransientAPIError
from seerr import IssueListItem
from tests._handler_harness import make_ctx, make_update
from tests.test_subtitle_fix import (FakeBazarr, MOVIE, SHOW, _arr, _expire,
                                     _link, _poll_ctx, hist, sub)

ADMIN = 999
USER = 42
CARD = 777


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


async def _ctx(store, *, issue_type=3, media_type="movie", season=None,
               episode=None, bazarr=True, languages=(), reporter=7):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = store
    ctx.bot_data["bazarr"] = FakeBazarr() if bazarr else None
    _arr(ctx)
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=5, issue_type=issue_type, status=1,
        created_at="2026-05-29T12:00:00Z",
        tmdb_id=(MOVIE if media_type == "movie" else SHOW)["tmdb_id"],
        media_type=media_type, problem_season=season,
        problem_episode=episode, created_by="someone", created_by_id=reporter)
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 5000)
    ctx.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=CARD))
    ctx.bot.delete_message = AsyncMock()
    await _link(store, USER)
    for code in languages:
        assert await store.add_subtitle_language(USER, code)
    return ctx


async def _tap(handler, ctx, data, user=ADMIN):
    upd = make_update(callback_data=data, user_id=user)
    await handler(upd, ctx)
    return upd


def _card_texts(ctx):
    texts = [c.kwargs["text"] for c in ctx.bot.send_message.call_args_list]
    texts += [c.kwargs["text"] for c in ctx.bot.edit_message_text.call_args_list
              if c.kwargs.get("message_id") == CARD]
    return texts


def _no_delete(ctx):
    assert not ctx.bot_data["radarr"].auto_fix.await_count
    assert not ctx.bot_data["radarr"].mark_failed.await_count
    assert not ctx.bot_data["sonarr"].auto_fix_episode.await_count
    assert not ctx.bot_data["sonarr"].mark_failed_episode.await_count


SUBTITLE_BUTTONS = [
    ("🔎 Search subtitles", f"{TK_FIX_SUB_SEARCH}:5"),
    ("♻️ Replace subtitles", f"{TK_FIX_SUB_REPLACE}:5"),
    ("⏱️ Sync subtitles", f"{TK_FIX_SUB_SYNC}:5")]
OLD_BUTTONS = [("🔄 Redownload", "tkfd:5"), ("🚫 Mark Failed", "tkfm:5"),
               ("⬅️ Back", f"{TK_BACK}:5")]


# --- the menu --------------------------------------------------------------------


async def test_a_subtitles_ticket_on_a_movie_with_bazarr_adds_the_three_subtitle_actions(
        fresh_store):
    ctx = await _ctx(fresh_store)
    upd = await _tap(tk_fix, ctx, "tkf:5")
    edit = upd.callback_query.edits[-1]
    assert _flat(edit["reply_markup"]) == SUBTITLE_BUTTONS + OLD_BUTTONS
    assert "Search, Replace and Sync subtitles leave the video alone." in edit["text"]
    assert ("Only Redownload and Mark Failed delete the current video file"
            in edit["text"])
    assert "Both options" not in edit["text"]


async def test_a_subtitles_ticket_on_one_episode_with_bazarr_adds_the_three_subtitle_actions(
        fresh_store):
    ctx = await _ctx(fresh_store, media_type="tv", season=1, episode=2)
    upd = await _tap(tk_fix, ctx, "tkf:5")
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == (
        SUBTITLE_BUTTONS + OLD_BUTTONS)


@pytest.mark.parametrize("issue_type", [1, 2, 4])
async def test_a_video_audio_or_other_ticket_keeps_todays_menu(
        fresh_store, issue_type):
    ctx = await _ctx(fresh_store, issue_type=issue_type)
    upd = await _tap(tk_fix, ctx, "tkf:5")
    edit = upd.callback_query.edits[-1]
    assert _flat(edit["reply_markup"]) == OLD_BUTTONS
    assert edit["text"].endswith(
        "⚠️ Both options delete the current file from disk before searching "
        "for a replacement.")


async def test_without_bazarr_a_subtitles_ticket_keeps_todays_menu(fresh_store):
    ctx = await _ctx(fresh_store, bazarr=False)
    upd = await _tap(tk_fix, ctx, "tkf:5")
    edit = upd.callback_query.edits[-1]
    assert _flat(edit["reply_markup"]) == OLD_BUTTONS
    assert "Both options" in edit["text"]


async def test_a_whole_season_subtitles_ticket_gets_no_subtitle_actions(
        fresh_store):
    ctx = await _ctx(fresh_store, media_type="tv", season=1, episode=None)
    upd = await _tap(tk_fix, ctx, "tkf:5")
    edit = upd.callback_query.edits[-1]
    assert _flat(edit["reply_markup"]) == OLD_BUTTONS


async def test_a_subtitle_action_on_a_whole_season_ticket_is_refused(
        fresh_store):
    ctx = await _ctx(fresh_store, media_type="tv", season=1, episode=None)
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    edit = upd.callback_query.edits[-1]
    assert "only works on individual episodes or movies" in edit["text"]
    assert _flat(edit["reply_markup"]) == [("⬅️ Ticket", f"{TK_BACK}:5")]


async def test_a_movie_with_no_radarr_is_not_offered_subtitle_actions_that_would_always_be_refused(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["radarr"] = None
    upd = await _tap(tk_fix, ctx, "tkf:5")
    edit = upd.callback_query.edits[-1]
    assert _flat(edit["reply_markup"]) == OLD_BUTTONS
    assert "Radarr: not configured." in edit["text"]


async def test_an_episode_with_no_sonarr_is_not_offered_subtitle_actions(
        fresh_store):
    ctx = await _ctx(fresh_store, media_type="tv", season=1, episode=2)
    ctx.bot_data["sonarr"] = None
    upd = await _tap(tk_fix, ctx, "tkf:5")
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == OLD_BUTTONS


# --- running an action -------------------------------------------------------------


async def test_search_subtitles_with_one_reporter_language_sends_one_search_and_follows_it(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "fr", 1)]
    _no_delete(ctx)
    ticket = upd.callback_query.edits[-1]
    assert ticket["text"].startswith("<b>Ticket #5</b>")
    first = ctx.bot.send_message.call_args_list[0].kwargs
    assert first["text"] == "⏳ Search subtitles for #5 - working..."
    final = _card_texts(ctx)[-1]
    assert final.startswith("🔧 Search subtitles for #5.")
    assert "searching for French subtitles. The video is left alone." in final
    assert "I'll DM you when the subtitle turns up (or after 30 minutes)." in final
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert (row.user_id, row.language, row.ticket_id, row.fix_kind,
            row.message_id) == (ADMIN, "fr", 5, "subtitle search", CARD)
    assert row.reply_markup == ""
    assert row.ticket_url == "http://seerr.example/issues/5"


async def test_an_admin_subtitle_action_has_no_daily_limit_and_logs_the_fix_kind(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    s = ctx.bot_data["settings_store"].settings
    s.daily_autofix_unlimited = False
    s.daily_autofix_limit = 1
    for _ in range(3):
        await fresh_store.log_autofix(ADMIN, "movie", 1, kind="auto-fix")
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "fr", 1)]
    recent = await fresh_store.recent_fix_event("movie", 600)
    assert recent.kind == "subtitle search"


async def test_replace_subtitles_blacklists_the_matching_download_and_searches(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["en"])
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("en", path="/m/a.en.srt")])
    bz.movie_history[60] = [hist()]
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_REPLACE}:5")
    assert bz.calls == []
    upd = await _tap(tk_fix_subtitle_language, ctx,
                     f"{TK_FIX_SUB_LANG}:5:wrong:en")
    assert [c[0] for c in bz.calls] == ["blacklist", "search"]
    assert "removed the English subtitle and marked it" in _card_texts(ctx)[-1]
    _no_delete(ctx)
    assert upd.callback_query.edits[-1]["text"].startswith("<b>Ticket #5</b>")
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert row.fix_kind == "subtitle replace"


async def test_sync_subtitles_sends_one_sync_of_the_separate_subtitle(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["en"])
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("en", path="/m/a.en.srt")])
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SYNC}:5")
    assert bz.calls == [("sync", "movie", 60, "en", "/m/a.en.srt", False,
                         False)]
    assert "sync started for the English subtitles" in _card_texts(ctx)[-1]
    assert "or after 15 minutes" in _card_texts(ctx)[-1]
    _no_delete(ctx)
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert row.fix_kind == "subtitle sync"


async def test_an_episode_action_searches_the_series_and_episode(fresh_store):
    ctx = await _ctx(fresh_store, media_type="tv", season=1, episode=2,
                     languages=["fr"])
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert ctx.bot_data["bazarr"].episode_searches == [(7, 70, "fr")]
    _no_delete(ctx)


# --- the language ------------------------------------------------------------------


async def test_with_two_reporter_languages_the_admin_gets_a_picker_ordered_reporter_then_file_then_enabled(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["de", "fr"])
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("es"), sub("fr")])
    bz.languages.append({"code2": "es", "name": "Spanish", "enabled": True})
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    edit = upd.callback_query.edits[-1]
    buttons = _flat(edit["reply_markup"])
    codes = [d.split(":")[3] for _, d in buttons
             if d.startswith(TK_FIX_SUB_LANG)]
    assert sorted(codes[:2]) == ["de", "fr"]
    assert codes[2:] == ["es", "en"]
    assert buttons[-1] == ("⬅️ Ticket", f"{TK_BACK}:5")
    assert edit["text"].endswith("Which language is missing?")
    assert bz.movie_searches == []
    assert ctx.bot.send_message.await_count == 0


async def test_replace_shows_the_picker_even_with_one_reporter_language_and_sync_does_not(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("fr", path="/m/a.fr.srt")])
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_REPLACE}:5")
    edit = upd.callback_query.edits[-1]
    assert edit["text"].endswith("Which language has the wrong subtitles?")
    assert f"{TK_FIX_SUB_LANG}:5:wrong:fr" in [d for _, d in _flat(
        edit["reply_markup"])]
    assert bz.calls == []
    assert await fresh_store.recent_fix_event("movie", 600) is None
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SYNC}:5")
    assert [c[0] for c in bz.calls] == ["sync"]


async def test_a_reporter_with_no_language_gets_the_picker(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_REPLACE}:5")
    edit = upd.callback_query.edits[-1]
    assert edit["text"].endswith("Which language has the wrong subtitles?")
    assert f"{TK_FIX_SUB_LANG}:5:wrong:en" in [d for _, d in _flat(
        edit["reply_markup"])]


async def test_picking_a_language_runs_the_action_for_it(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = await _tap(tk_fix_subtitle_language, ctx,
                     f"{TK_FIX_SUB_LANG}:5:none:de")
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "de", 1)]
    assert upd.callback_query.edits[-1]["text"].startswith("<b>Ticket #5</b>")


async def test_a_language_the_picker_does_not_offer_is_refused_and_sends_nothing(
        fresh_store):
    ctx = await _ctx(fresh_store)
    upd = await _tap(tk_fix_subtitle_language, ctx,
                     f"{TK_FIX_SUB_LANG}:5:none:xx")
    edit = upd.callback_query.edits[-1]
    assert edit["text"] == "That language isn't on the list for this title."
    assert _flat(edit["reply_markup"]) == [("⬅️ Ticket", f"{TK_BACK}:5")]
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.list_pending_subtitle_searches() == []


# --- refusals ------------------------------------------------------------------------


async def test_search_for_a_language_the_file_has_is_refused_with_nothing_sent_or_logged(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["en"])
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("en")])
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    edit = upd.callback_query.edits[-1]
    assert "already has English subtitles" in edit["text"]
    assert "Report to Admin" not in edit["text"]
    assert _flat(edit["reply_markup"]) == [("⬅️ Ticket", f"{TK_BACK}:5")]
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.recent_fix_event("movie", 600) is None
    assert ctx.bot.send_message.await_count == 0


@pytest.mark.parametrize("prefix", [TK_FIX_SUB_REPLACE, TK_FIX_SUB_SYNC])
@pytest.mark.parametrize("subs, words", [
    ([], "no English subtitles to fix. Use Search subtitles"),
    ([sub("en")], "built into the video")])
async def test_replace_and_sync_need_a_separate_subtitle(fresh_store, prefix,
                                                         subs, words):
    ctx = await _ctx(fresh_store, languages=["en"])
    ctx.bot_data["bazarr"].movie_subs[60] = (1, subs)
    upd = await _tap(tk_fix_subtitles, ctx, f"{prefix}:5")
    if prefix == TK_FIX_SUB_REPLACE:
        upd = await _tap(tk_fix_subtitle_language, ctx,
                         f"{TK_FIX_SUB_LANG}:5:wrong:en")
    assert words in upd.callback_query.edits[-1]["text"]
    assert ctx.bot_data["bazarr"].calls == []
    assert await fresh_store.recent_fix_event("movie", 600) is None


async def test_an_action_while_another_fix_on_the_title_runs_is_refused_by_the_lock(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    assert try_begin_action(ctx, media_action_key(
        {"type": "movie", "tmdb_id": MOVIE["tmdb_id"]}))
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert "Another fix for" in upd.callback_query.edits[-1]["text"]
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert ctx.bot.send_message.await_count == 0


async def test_a_second_action_for_the_same_title_and_language_is_refused_and_its_use_given_back(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    ctx.bot.delete_message.reset_mock()
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    edit = upd.callback_query.edits[-1]
    assert "already running for this title" in edit["text"]
    assert _flat(edit["reply_markup"]) == [("⬅️ Ticket", f"{TK_BACK}:5")]
    assert len(ctx.bot_data["bazarr"].movie_searches) == 1
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    assert await fresh_store.count_autofix_24h(ADMIN) == 1
    ctx.bot.delete_message.assert_awaited_once()


async def test_a_search_the_service_cannot_take_says_so_deletes_the_card_and_gives_the_use_back(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    ctx.bot_data["bazarr"].search_error = TitleNotSearchableError("no profile")
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("⚠️ Search subtitles for #5 didn't run: ")
    assert _flat(edit["reply_markup"]) == [("⬅️ Ticket", f"{TK_BACK}:5")]
    ctx.bot.delete_message.assert_awaited_once()
    assert await fresh_store.count_autofix_24h(ADMIN) == 0
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_search_whose_answer_was_lost_is_followed_and_keeps_its_use(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    ctx.bot_data["bazarr"].search_error = TransientAPIError("timeout", status_code=504)
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert "I couldn't confirm the search started" in _card_texts(ctx)[-1]
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    assert await fresh_store.count_autofix_24h(ADMIN) == 1
    ctx.bot.delete_message.assert_not_awaited()


async def test_a_ticket_that_is_not_a_subtitles_ticket_gets_no_action_from_a_stale_button(
        fresh_store):
    ctx = await _ctx(fresh_store, issue_type=1, languages=["fr"])
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert "isn't a Subtitles Ticket" in upd.callback_query.edits[-1]["text"]
    assert ctx.bot_data["bazarr"].movie_searches == []


async def test_a_stale_button_with_no_bazarr_starts_nothing(fresh_store):
    ctx = await _ctx(fresh_store, bazarr=False, languages=["fr"])
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert upd.callback_query.edits[-1]["text"] == (
        "Subtitles aren't set up right now.")


# --- who may tap ---------------------------------------------------------------------


@pytest.mark.parametrize("handler, data", [
    (tk_fix_subtitles, f"{TK_FIX_SUB_SEARCH}:5"),
    (tk_fix_subtitles, f"{TK_FIX_SUB_REPLACE}:5"),
    (tk_fix_subtitles, f"{TK_FIX_SUB_SYNC}:5"),
    (tk_fix_subtitle_language, f"{TK_FIX_SUB_LANG}:5:none:en")])
async def test_only_the_admin_can_use_the_subtitle_actions(fresh_store,
                                                           handler, data):
    ctx = await _ctx(fresh_store, languages=["fr"])
    upd = await _tap(handler, ctx, data, user=USER)
    assert upd.callback_query.answers == [("Admin only.", False)]
    assert ctx.bot_data["bazarr"].calls == []
    assert upd.callback_query.edits == []


def test_the_two_handler_names_and_the_button_pattern_strings_appear_in_app_py():
    src = (pathlib.Path(__file__).resolve().parent.parent
           / "bot" / "app.py").read_text(encoding="utf-8")
    assert "tk_fix_subtitles," in src and "tk_fix_subtitle_language," in src
    assert "TK_FIX_SUB_SEARCH}|{TK_FIX_SUB_REPLACE}|{TK_FIX_SUB_SYNC}" in src
    assert "TK_FIX_SUB_LANG}:" in src


# --- finishing -----------------------------------------------------------------------


async def test_the_poller_finishes_an_admin_search_on_its_card_with_a_comment_that_names_the_admin(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("fr", path="/m/a.fr.srt")])
    poll = _poll_ctx(fresh_store, bz)
    await sfx.poll_subtitle_searches(poll)
    poll.bot.edit_message_text.assert_awaited_once()
    assert poll.bot.edit_message_text.call_args.kwargs["message_id"] == CARD
    note = poll.bot_data["seerr"].add_issue_comment.call_args.args[1]
    assert note == ("Subtitle fix requested by the Admin: French subtitles "
                    "were found and added. The video was not touched.")
    (dm,) = poll.bot.send_message.await_args_list
    data = [d for _, d in _flat(dm.kwargs["reply_markup"])]
    assert not any(d.startswith(ASK_ADMIN + ":") for d in data)


async def test_a_timed_out_admin_search_names_the_admin_in_its_comment_and_promises_no_refund(
        fresh_store, tmp_db_path):
    ctx = await _ctx(fresh_store, languages=["fr"])
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    (row,) = await fresh_store.list_pending_subtitle_searches()
    _expire(tmp_db_path, row.id)
    poll = _poll_ctx(fresh_store, ctx.bot_data["bazarr"])
    await sfx.poll_subtitle_searches(poll)
    note = poll.bot_data["seerr"].add_issue_comment.call_args.args[1]
    assert note.startswith("Subtitle fix requested by the Admin:")
    (dm,) = poll.bot.send_message.await_args_list
    assert "given back" not in dm.kwargs["text"]
    assert await fresh_store.count_autofix_24h(ADMIN) == 1


# --- the #101 fix round ----------------------------------------------------------


def _opened_with(upd, *callbacks):
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("x", callback_data=c) for c in callbacks]])
    return upd


@pytest.mark.parametrize("card, back", [
    ((f"{TK_BACK_LIST}:5",), f"{TK_BACK_LIST}:5"),
    ((f"{TK_OPEN}:5",), f"{TK_BACK_DM}:5"),
    ((f"{TK_BACK}:5",), f"{TK_BACK}:5")])
async def test_the_pickers_back_returns_to_where_the_card_was_opened_from(
        fresh_store, card, back):
    ctx = await _ctx(fresh_store)
    upd = _opened_with(make_update(callback_data=f"{TK_FIX_SUB_SEARCH}:5",
                                   user_id=ADMIN), *card)
    await tk_fix_subtitles(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"])[-1] == (
        "⬅️ Ticket", back)


async def test_a_failed_read_while_drawing_the_fix_menu_does_not_hide_the_subtitle_actions(
        fresh_store):
    ctx = await _ctx(fresh_store)
    with patch("bot.tickets.describe_fix_target",
               AsyncMock(side_effect=RuntimeError("read failed"))):
        upd = await _tap(tk_fix, ctx, "tkf:5")
    edit = upd.callback_query.edits[-1]
    assert _flat(edit["reply_markup"]) == SUBTITLE_BUTTONS + OLD_BUTTONS
    assert "Couldn't check which file this is." in edit["text"]


async def test_a_fix_that_raises_after_its_use_was_logged_gives_the_use_back(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    with patch("bot.tickets.run_fix",
               AsyncMock(side_effect=RuntimeError("boom"))):
        upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert upd.callback_query.edits[-1]["text"].startswith(
        "⚠️ Search subtitles for #5 didn't run: ")
    assert await fresh_store.count_autofix_24h(ADMIN) == 0
    assert await fresh_store.recent_fix_event("movie", 600) is None


async def test_a_reporters_only_language_the_picker_would_not_list_falls_back_to_the_picker(
        fresh_store):
    ctx = await _ctx(fresh_store)
    with patch("bot.tickets._reporter_subtitle_languages",
               AsyncMock(return_value=["not a code"])):
        upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    edit = upd.callback_query.edits[-1]
    assert edit["text"].endswith("Which language is missing?")
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.recent_fix_event("movie", 600) is None


@pytest.mark.parametrize("kw, gone, text", [
    ({}, "radarr", "Radarr: not configured."),
    ({"media_type": "tv", "season": 1, "episode": 2}, "sonarr",
     "Sonarr: not configured.")])
async def test_a_stale_button_for_a_title_whose_download_system_is_not_connected_starts_nothing(
        fresh_store, kw, gone, text):
    ctx = await _ctx(fresh_store, languages=["fr"], **kw)
    ctx.bot_data[gone] = None
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    assert upd.callback_query.edits[-1]["text"] == text
    assert ctx.bot_data["bazarr"].calls == []
    assert await fresh_store.count_autofix_24h(ADMIN) == 0


async def test_a_timed_out_admin_search_asks_for_a_note_not_a_comment_for_the_admin_to_follow_up(
        fresh_store, tmp_db_path):
    ctx = await _ctx(fresh_store, languages=["fr"])
    await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    (row,) = await fresh_store.list_pending_subtitle_searches()
    _expire(tmp_db_path, row.id)
    poll = _poll_ctx(fresh_store, ctx.bot_data["bazarr"])
    await sfx.poll_subtitle_searches(poll)
    (dm,) = poll.bot.send_message.await_args_list
    assert "for the admin to follow up" not in dm.kwargs["text"]
    assert dm.kwargs["text"].endswith("Want to add a note to the ticket?")


async def test_a_ticket_that_cannot_be_read_offers_try_again_on_a_list_card(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("down")
    upd = _opened_with(make_update(callback_data=f"{TK_FIX_SUB_SEARCH}:5",
                                   user_id=ADMIN), f"{TK_BACK_LIST}:5")
    await tk_fix_subtitles(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert [d for _, d in _flat(edit["reply_markup"])] == [
        f"{TK_FIX_SUB_SEARCH}:5", f"{TK_BACK_LIST}:5"]
    assert ctx.bot_data["bazarr"].movie_searches == []


async def test_with_no_language_to_list_the_admin_is_told_and_can_try_again_from_the_list(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["bazarr"].languages.clear()
    upd = _opened_with(make_update(callback_data=f"{TK_FIX_SUB_SYNC}:5",
                                   user_id=ADMIN), f"{TK_BACK_LIST}:5")
    await tk_fix_subtitles(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert edit["text"] == "I couldn't load the subtitle languages for #5."
    assert [d for _, d in _flat(edit["reply_markup"])] == [
        f"{TK_FIX_SUB_SYNC}:5", f"{TK_BACK_LIST}:5"]


async def test_a_language_tap_with_an_unknown_choice_does_nothing(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = await _tap(tk_fix_subtitle_language, ctx, f"{TK_FIX_SUB_LANG}:5:zap:en")
    assert upd.callback_query.edits == []
    assert ctx.bot_data["bazarr"].calls == []


async def test_a_fix_that_raises_deletes_the_card_and_offers_try_again_on_a_list_card(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    upd = _opened_with(make_update(callback_data=f"{TK_FIX_SUB_SEARCH}:5",
                                   user_id=ADMIN), f"{TK_BACK_LIST}:5")
    with patch("bot.tickets.run_fix",
               AsyncMock(side_effect=RuntimeError("boom"))):
        await tk_fix_subtitles(upd, ctx)
    ctx.bot.delete_message.assert_awaited_once()
    assert [d for _, d in _flat(upd.callback_query.edits[-1]["reply_markup"])
            ] == [f"{TK_FIX_SUB_SEARCH}:5", f"{TK_BACK_LIST}:5"]


async def test_a_fix_the_service_cannot_take_offers_try_again_on_a_list_card(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    ctx.bot_data["bazarr"].search_error = TitleNotSearchableError("no profile")
    upd = _opened_with(make_update(callback_data=f"{TK_FIX_SUB_SEARCH}:5",
                                   user_id=ADMIN), f"{TK_BACK_LIST}:5")
    await tk_fix_subtitles(upd, ctx)
    assert [d for _, d in _flat(upd.callback_query.edits[-1]["reply_markup"])
            ] == [f"{TK_FIX_SUB_SEARCH}:5", f"{TK_BACK_LIST}:5"]


async def test_a_refusal_on_a_list_card_goes_back_to_the_ticket_with_its_list_row(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["en"])
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("en")])
    upd = _opened_with(make_update(callback_data=f"{TK_FIX_SUB_SEARCH}:5",
                                   user_id=ADMIN), f"{TK_BACK_LIST}:5")
    await tk_fix_subtitles(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == [
        ("⬅️ Ticket", f"{TK_BACK_LIST}:5")]


async def test_a_fix_whose_poll_row_cannot_be_saved_says_it_cannot_be_followed(
        fresh_store):
    ctx = await _ctx(fresh_store, languages=["fr"])
    with patch.object(fresh_store, "add_pending_subtitle_search",
                      AsyncMock(side_effect=RuntimeError("db"))):
        await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    final = _card_texts(ctx)[-1]
    assert sfx.ADMIN_NOT_FOLLOWED_LINE in final
    assert "ask the Admin" not in final
    assert "I'll DM you" not in final
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "fr", 1)]


async def test_the_picker_lists_at_most_thirty_languages(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["bazarr"].languages[:] = [
        {"code2": f"a{i:02d}", "name": f"Lang {i:02d}", "enabled": True}
        for i in range(35)]
    upd = await _tap(tk_fix_subtitles, ctx, f"{TK_FIX_SUB_SEARCH}:5")
    langs = [d for _, d in _flat(upd.callback_query.edits[-1]["reply_markup"])
             if d.startswith(TK_FIX_SUB_LANG)]
    assert len(langs) == sfx.SUBTITLE_PICKER_MAX == 30


def test_language_buttons_cut_a_long_name_and_put_two_on_a_row():
    exact = "x" * sfx.SUBTITLE_LABEL_MAX
    long = "y" * (sfx.SUBTITLE_LABEL_MAX + 1)
    rows = sfx.language_buttons(
        [("aa", exact), ("bb", long), ("cc", "Short")], lambda c: f"cb:{c}")
    assert [[b.text for b in row] for row in rows] == [
        [exact, "y" * (sfx.SUBTITLE_LABEL_MAX - 1) + "…"], ["Short"]]
    assert [[b.callback_data for b in row] for row in rows] == [
        ["cb:aa", "cb:bb"], ["cb:cc"]]
