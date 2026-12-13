"""Tests for bot.tickets.apply_fix: admin gate, get_issue resolution,
strategy dispatch, FixResult handling (ok/partial/failed), pending-autofix
enqueue, message rendering."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from bot.tickets import apply_fix
from fix_result import FixResult
from sonarr import FixScope, SonarrEpisode, SonarrSeries
from seerr import IssueListItem
from tests._handler_harness import make_ctx, make_update


def _card_text(ctx) -> str:
    """The Progress card's latest text: its last edit, else its first send."""
    edits = ctx.bot.edit_message_text.call_args_list
    if edits:
        return edits[-1].kwargs["text"]
    return ctx.bot.send_message.call_args.kwargs["text"]


def _ticket(*, media_type: str = "movie", tmdb_id: int = 12345,
            season=None, episode=None) -> IssueListItem:
    return IssueListItem(
        id=42, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=tmdb_id, media_type=media_type,
        problem_season=season, problem_episode=episode,
        created_by="someone",
    )


# --- admin gate ---


async def test_non_admin_blocked_with_toast_and_audit(caplog):
    upd = make_update(callback_data="tkfd:42", user_id=42)  # not admin
    ctx = make_ctx(admin_id=999)
    caplog.set_level(logging.WARNING, logger="usher.audit")
    await apply_fix(upd, ctx, strategy="redownload")
    # The admin check runs before the handler's own ack, so the
    # "Admin only." toast is the query's one and only answer.
    assert upd.callback_query.answers == [("Admin only.", False)]
    # Audit event
    audit_msgs = [r.getMessage() for r in caplog.records if r.name == "usher.audit"]
    assert any("admin_callback_blocked" in m for m in audit_msgs)
    # get_issue NEVER called
    ctx.bot_data["seerr"].get_issue.assert_not_called()


# --- happy path: movie redownload ---


async def test_movie_redownload_happy_path_enqueues_poller():
    upd = make_update(callback_data="tkfd:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket(media_type="movie")
    ctx.bot_data["seerr"].get_media_title.return_value = ("Inception", "2010")
    ctx.bot_data["radarr"].auto_fix.return_value = FixResult.success(
        "Deleted file and triggered re-search.",
        steps_done=["delete", "search"],
        poll_info={"movie_id": 555},
    )

    await apply_fix(upd, ctx, strategy="redownload")

    # Pending autofix enqueued
    ctx.bot_data["store"].add_pending_autofix.assert_called_once()
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert kwargs["media_type"] == "movie"
    assert kwargs["radarr_movie_id"] == 555
    assert kwargs["ticket_id"] == 42
    # ticket_url populated (the poller DMs render "Original issue: <url>")
    assert kwargs["ticket_url"] == "http://seerr.example/issues/42"

    # log_autofix called
    ctx.bot_data["store"].log_autofix.assert_called_once()

    # Success message on the Progress card
    text = _card_text(ctx)
    assert "🔧 Redownload for #42" in text
    assert "Inception (2010)" in text
    assert "I'll DM when the new file finishes" in text


# --- happy path: mark_failed ---


async def test_movie_mark_failed_happy_path():
    upd = make_update(callback_data="tkfm:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket(media_type="movie")
    ctx.bot_data["radarr"].mark_failed.return_value = FixResult.success(
        "Blocklisted current release, deleted 'M' file, and triggered re-search.",
        steps_done=["blocklist", "delete", "search"],
        poll_info={"movie_id": 555},
    )
    await apply_fix(upd, ctx, strategy="mark_failed")
    ctx.bot_data["radarr"].mark_failed.assert_called_once()
    ctx.bot_data["store"].add_pending_autofix.assert_called_once()
    assert "🔧 Mark Failed for #42" in _card_text(ctx)


# --- failed path: get_issue fails ---


async def test_get_issue_failure_surfaces_friendly_message():
    upd = make_update(callback_data="tkfd:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("seerr-down-noise")
    await apply_fix(upd, ctx, strategy="redownload")
    assert upd.callback_query.edits
    text = upd.callback_query.edits[-1]["text"]
    assert "Couldn't fetch ticket #42" in text
    # Raw exception NOT echoed
    assert "seerr-down-noise" not in text
    # No enqueue
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


# --- whole-season TV: the Admin's Fix asks for a confirm first (see
# tests/test_whole_scope_fix.py for the whole-scope Fix itself) ---


async def test_whole_season_tv_redownload_stops_at_the_confirm_step():
    upd = make_update(callback_data="tkfd:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket(
        media_type="tv", season=1, episode=None,
    )
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 42)
    ctx.bot_data["sonarr"].read_scope.return_value = (
        FixScope(series=SonarrSeries(id=8, title="Show"), season=1,
                 episodes=[SonarrEpisode(1, 1, 1, "Pilot", True, 9)]), None)
    await apply_fix(upd, ctx, strategy="redownload")
    text = upd.callback_query.edits[-1]["text"]
    assert "This will delete and re-search 1 episode file across 1 season." in text
    # Nothing was deleted, searched or enqueued
    ctx.bot_data["sonarr"].auto_fix_scope.assert_not_called()
    ctx.bot_data["sonarr"].auto_fix_episode.assert_not_called()
    ctx.bot_data["radarr"].auto_fix.assert_not_called()
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


# --- partial success ---


async def test_partial_after_blocklist_shows_partial_prefix():
    """Blocklisted but the delete failed (and the re-check found the file still
    there) -> partial with no search: the card says so and no poller is queued."""
    upd = make_update(callback_data="tkfm:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket(media_type="movie")
    ctx.bot_data["radarr"].mark_failed.return_value = FixResult.partial(
        "Blocklisted release but couldn't delete file: <permanent>",
        steps_done=["blocklist"],
        poll_info={"movie_id": 555},
    )

    await apply_fix(upd, ctx, strategy="mark_failed")

    ctx.bot_data["store"].add_pending_autofix.assert_not_called()
    text = _card_text(ctx)
    assert "⚠️ Mark Failed for #42" in text


# --- partial without search: logged but not enqueued ---


async def test_partial_without_search_logs_but_does_not_enqueue():
    """The autofix event is logged for every ok/partial result (mirrors
    _submit_ticket); the poller is only enqueued when a search ran."""
    upd = make_update(callback_data="tkfm:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket(media_type="movie")
    ctx.bot_data["radarr"].mark_failed.return_value = FixResult.partial(
        "Blocklisted release but search failed: <transient>",
        steps_done=["blocklist", "delete"],
    )
    await apply_fix(upd, ctx, strategy="mark_failed")
    ctx.bot_data["store"].log_autofix.assert_called_once()
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


# --- failed: arr returns failure ---


async def test_arr_failure_no_enqueue():
    upd = make_update(callback_data="tkfd:42", user_id=999)
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket(media_type="movie")
    ctx.bot_data["radarr"].auto_fix.return_value = FixResult.failed(
        "Movie isn't in Radarr (not monitored)."
    )
    await apply_fix(upd, ctx, strategy="redownload")
    text = upd.callback_query.edits[-1]["text"]
    assert "⚠️ Redownload for #42 didn't run" in text
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


async def test_apply_fix_attaches_progress_card_message():
    """Admin-triggered fixes must attach their Progress card (the new
    message sent when the Fix starts) to the enqueued row, so the poller
    paints progress onto it."""
    from fix_result import FixResult
    from bot import tickets as tickets_mod
    from bot.tickets import apply_fix
    from unittest.mock import AsyncMock, patch

    ctx = make_ctx(admin_id=999)
    ctx.bot_data["store"].add_pending_autofix = AsyncMock(return_value=41)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2026")
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 777)
    upd = make_update(callback_data="tkfd:12", user_id=999)
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=88))
    result = FixResult(status="ok", message="deleted + search started",
                       steps_done=["delete", "search"],
                       poll_info={"series_id": 5, "episode_id": 9})
    ticket = SimpleNamespace(id=12, status=1, media_type="tv", tmdb_id=1399,
                             problem_season=1, problem_episode=2)
    with patch.object(tickets_mod, "run_arr_action",
                      AsyncMock(return_value=result)), \
         patch.object(tickets_mod, "_ticket_for_fix",
                      AsyncMock(return_value=(ticket, None)), create=True):
        # resolve_fix_context reads the Ticket via seerr.get_issue
        ctx.bot_data["seerr"].get_issue.return_value = ticket
        await apply_fix(upd, ctx, strategy="redownload")
    ctx.bot_data["store"].set_autofix_message.assert_awaited_once()
    args = ctx.bot_data["store"].set_autofix_message.call_args.args
    assert args[:2] == (41, 88)  # the enqueued row gets the Progress card
