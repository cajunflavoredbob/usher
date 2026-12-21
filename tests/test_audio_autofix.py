"""An Audio Ticket's Auto-fix is a Mark failed (the current release is
blocklisted if it can be identified, the file deleted, a new search started);
a Video Auto-fix, and a Subtitles Auto-fix without the subtitle service, stay a plain delete and search."""
from __future__ import annotations

import inspect
from unittest.mock import AsyncMock

import pytest

from bot.callback_prefixes import TICKET_AUTOFIX_OFFER
from bot.ticket_flow import (ticket_description, ticket_offer_autofix,
                             _submit_ticket_inner)
from bot.webhook_handlers import handle_seerr_reported
from fix_kinds import KIND_AUTO_FIX
from fix_result import FixResult
from seerr import CreatedIssue, IssueListItem
from store import RecentFixEvent, UserStore
from tests._handler_harness import make_ctx, make_link, make_update

USER = 42
ADMIN = 999
VIDEO, AUDIO, SUBTITLES = 1, 2, 3
MOVIE = {"type": "movie", "tmdb_id": 1, "seerr_media_id": 10,
         "title": "Some Movie", "year": "2026"}
SHOW = {"type": "tv", "tmdb_id": 7, "tvdb_id": 42, "seerr_media_id": 11,
        "title": "Some Show", "year": "2026"}
TRASH = "https://trash-guides.info/Sonarr/Tips/How-to-setup-language-custom-formats"


def _ok(message="done"):
    return FixResult(status="ok", message=message,
                     steps_done=["delete", "search"],
                     poll_info={"movie_id": 5, "series_id": 8,
                                "episode_id": 9, "episode_ids": [9]})


def _ctx(issue_type, media=MOVIE, *, episode=None, season=None):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER),
                   user_data={"media": dict(media), "issue_type": issue_type,
                              "description": "wrong language",
                              "season": season, "episode": episode},
                   bot_data_overrides={"autofix_allow_all": True})
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=77, url="http://seerr.example/issues/77"))
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = False
    for client in (ctx.bot_data["radarr"], ctx.bot_data["sonarr"]):
        for name in ("auto_fix", "mark_failed", "auto_fix_episode",
                     "mark_failed_episode"):
            setattr(client, name, AsyncMock(return_value=_ok()))
    return ctx


async def _submit(ctx):
    upd = make_update(callback_data="x", user_id=USER)
    await _submit_ticket_inner(upd, ctx, autofix=True)
    return upd


def _calls(ctx):
    r, s = ctx.bot_data["radarr"], ctx.bot_data["sonarr"]
    return {"auto_fix": r.auto_fix.await_count,
            "mark_failed": r.mark_failed.await_count,
            "auto_fix_episode": s.auto_fix_episode.await_count,
            "mark_failed_episode": s.mark_failed_episode.await_count}


async def test_an_audio_auto_fix_on_a_movie_runs_mark_failed():
    ctx = _ctx(AUDIO)
    await _submit(ctx)
    assert _calls(ctx) == {"auto_fix": 0, "mark_failed": 1,
                           "auto_fix_episode": 0, "mark_failed_episode": 0}
    ctx.bot_data["radarr"].mark_failed.assert_awaited_once_with(1)


async def test_an_audio_auto_fix_on_an_episode_runs_mark_failed():
    ctx = _ctx(AUDIO, SHOW, season=2, episode=3)
    await _submit(ctx)
    assert _calls(ctx) == {"auto_fix": 0, "mark_failed": 0,
                           "auto_fix_episode": 0, "mark_failed_episode": 1}
    ctx.bot_data["sonarr"].mark_failed_episode.assert_awaited_once_with(42, 2, 3)


@pytest.mark.parametrize("issue_type", [VIDEO, SUBTITLES])
async def test_a_video_or_subtitles_auto_fix_stays_a_plain_fix(issue_type):
    movie = _ctx(issue_type)
    await _submit(movie)
    assert _calls(movie) == {"auto_fix": 1, "mark_failed": 0,
                             "auto_fix_episode": 0, "mark_failed_episode": 0}
    episode = _ctx(issue_type, SHOW, season=2, episode=3)
    await _submit(episode)
    assert _calls(episode) == {"auto_fix": 0, "mark_failed": 0,
                               "auto_fix_episode": 1, "mark_failed_episode": 0}


async def test_an_audio_auto_fix_is_logged_with_the_auto_fix_kind():
    ctx = _ctx(AUDIO)
    await _submit(ctx)
    (call,) = ctx.bot_data["store"].log_autofix.await_args_list
    # Bind against the real signature so a kind passed by position or by
    # name, or left to its default, is all read the same way.
    bound = inspect.signature(UserStore.log_autofix).bind(
        None, *call.args, **call.kwargs)
    bound.apply_defaults()
    assert bound.arguments["kind"] == KIND_AUTO_FIX
    assert call.args[0] == USER


async def test_a_failed_audio_auto_fix_gives_the_use_back():
    ctx = _ctx(AUDIO)
    ctx.bot_data["store"].log_autofix.return_value = 31
    ctx.bot_data["radarr"].mark_failed.return_value = FixResult.failed(
        "Couldn't blocklist release (timed out).")
    await _submit(ctx)
    ctx.bot_data["store"].release_autofix.assert_awaited_once_with(31)
    ctx.bot_data["store"].add_pending_autofix.assert_not_awaited()


async def test_an_audio_auto_fix_with_no_release_found_says_so_and_keeps_the_use():
    ctx = _ctx(AUDIO)
    ctx.bot_data["radarr"].mark_failed.return_value = _ok(
        "Couldn't identify the release, so it wasn't blocklisted; deleted "
        "'Some Movie' file, and triggered re-search.")
    upd = await _submit(ctx)
    note = ctx.bot_data["seerr"].add_issue_comment.call_args.args[1]
    assert "fresh download was started" in note
    assert "wasn't blocklisted" in note
    shown = [c["text"] for c in upd.effective_message.reply_calls]
    assert any("wasn't blocklisted" in t for t in shown)
    # The file was deleted and searched again, so the use is spent.
    ctx.bot_data["store"].release_autofix.assert_not_awaited()
    ctx.bot_data["store"].add_pending_autofix.assert_awaited_once()


async def test_a_video_auto_fix_note_does_not_repeat_the_fix_message():
    ctx = _ctx(VIDEO)
    await _submit(ctx)
    note = ctx.bot_data["seerr"].add_issue_comment.call_args.args[1]
    assert "done" not in note


# --- the words the Reporter reads -----------------------------------------------


async def _offer(issue_type, *, recent=None):
    ctx = _ctx(issue_type)
    ctx.bot_data["store"].recent_fix_event.return_value = recent
    update = make_update(text="wrong language", user_id=USER)
    await ticket_description(update, ctx)
    return update.effective_message.reply_calls[-1]["text"]


async def test_the_audio_offer_says_the_current_release_is_skipped():
    text = await _offer(AUDIO)
    assert "skip this release if it can be identified" in text
    assert "delete the file" in text


@pytest.mark.parametrize("issue_type", [VIDEO, SUBTITLES])
async def test_the_other_offers_do_not_mention_skipping(issue_type):
    assert "skip" not in await _offer(issue_type)


async def test_the_audio_offer_after_a_plain_auto_fix_warns_and_says_it_tries_to_skip():
    text = await _offer(AUDIO, recent=RecentFixEvent("auto-fix", "complete", 7200))
    assert "ran on this title 2 hours ago" in text
    assert "may grab the same file" in text
    assert "will try to skip the release now on disk" in text


async def test_the_video_offer_after_an_audio_mark_failed_warns_without_a_skip_claim():
    # An Audio Mark failed and a plain Auto-fix are logged the same way, so
    # the Video warning says only what holds for either.
    text = await _offer(VIDEO, recent=RecentFixEvent("auto-fix", "complete", 7200))
    assert "may grab the same file" in text
    assert "skip" not in text


async def _confirmation(issue_type):
    ctx = _ctx(issue_type)
    ctx.user_data["search_version"] = 1
    update = make_update(callback_data=f"{TICKET_AUTOFIX_OFFER}:1:yes",
                         user_id=USER)
    await ticket_offer_autofix(update, ctx)
    return update.callback_query.edits[-1]["text"]


async def test_the_audio_confirmation_says_the_current_release_is_skipped():
    text = await _confirmation(AUDIO)
    assert "delete the current file" in text
    assert "skip this release if it can be identified" in text


@pytest.mark.parametrize("issue_type", [VIDEO, SUBTITLES])
async def test_the_other_confirmations_do_not_mention_skipping(issue_type):
    text = await _confirmation(issue_type)
    assert "delete the current file" in text
    assert "skip" not in text


# --- the Admin's new-Ticket DM -------------------------------------------------


async def _dm(issue_type: str) -> str:
    app = make_ctx(admin_id=ADMIN).application
    app.bot_data["store"].get = AsyncMock(return_value=make_link(
        telegram_id=ADMIN, plex_username="adminplex"))
    app.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=38, issue_type=2, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=555, media_type="movie", created_by="Rep",
        problem_season=None, problem_episode=None)
    payload = {"notification_type": "ISSUE_CREATED", "message": "wrong",
               "issue": {"issue_id": 38, "issue_type": issue_type,
                         "reportedBy_username": "Rep"},
               "media": {"media_type": "movie", "tmdbId": 555}}
    await handle_seerr_reported(app, payload)
    return app.bot.send_message.call_args.kwargs["text"]


async def test_the_new_audio_ticket_dm_links_the_trash_guide():
    text = await _dm("AUDIO")
    assert f'<a href="{TRASH}">TRaSH guide: language custom formats</a>' in text


@pytest.mark.parametrize("issue_type", ["VIDEO", "SUBTITLES", "OTHER"])
async def test_the_other_new_ticket_dms_have_no_trash_link(issue_type):
    assert "trash-guides" not in await _dm(issue_type)
