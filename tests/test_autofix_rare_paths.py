"""Rare Auto-fix paths that used to say the wrong thing: a Mark Failed that
deleted the file but could not search, a Mark Failed that blocklisted nothing,
a Subtitles Ticket without the subtitle service, and a follow-up question that
was never delivered."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import telegram.error

from bot import autofix_poll
from bot.ask_admin import (DEFAULT_ASK_LABEL, SUBTITLE_ASK_LABEL,
                           is_subtitle_ticket)
from bot.autofix_poll import (Repeat, _blocklist_on_repeat, _notify_complete)
from bot.ticket_followup_job import _ask_reporter
from fix_result import FixResult, ReleaseFingerprint as FP
from seerr import IssueListItem
from store import FOLLOWUP_ASKED, PendingAutofix
from tests._handler_harness import make_ctx, make_message

ADMIN = 999


def _fix(issue_type=1) -> PendingAutofix:
    now = datetime.now(timezone.utc)
    return PendingAutofix(
        id=1, chat_id=100, user_id=42, media_type="movie",
        radarr_movie_id=555, sonarr_series_id=None, sonarr_episode_id=None,
        sonarr_season=None, expected_episode_ids=[], label="Test Movie",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        timeout_at=(now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
        message_id=300, before_fingerprint=FP(release_name="Movie.2020-GRP"),
        issue_type=issue_type)


def _texts(ctx):
    return [c.kwargs["text"] for c in ctx.bot.send_message.call_args_list]


async def _run_blocklist(result, outcome):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=7, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=12345, media_type="movie", problem_season=None,
        problem_episode=None, created_by="someone")
    ctx.bot_data["radarr"].mark_failed.return_value = result
    store = ctx.bot_data["store"]
    store.log_autofix.return_value = 77
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    autofix_poll._inflight.clear()
    ran = await _blocklist_on_repeat(
        ctx, store, _fix(), Repeat(release=FP(release_name="x")), outcome)
    return ctx, ran


async def test_delete_without_search_is_reported_and_user_is_not_told_downloaded():
    outcome: dict = {}
    result = FixResult.partial("Cleaned up but couldn't trigger search",
                               ["blocklist", "delete"],
                               poll_info={"movie_id": 555})
    ctx, ran = await _run_blocklist(result, outcome)
    assert ran is False
    assert outcome == {"blocklisted": True, "file_deleted_no_search": True}
    assert "No new search is running" in _texts(ctx)[0]

    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=1))
    await _notify_complete(ctx, _fix(), repeat=Repeat(release=FP(release_name="x")),
                           file_deleted_no_search=True)
    kw = ctx.bot.send_message.call_args.kwargs
    assert "downloaded" not in kw["text"]
    assert "could not start a new search" in kw["text"]
    assert kw.get("reply_markup") is None


async def test_unblocklisted_mark_failed_is_not_called_blocklisted():
    outcome: dict = {}
    result = FixResult.success(
        "Couldn't identify the release, so it wasn't blocklisted; deleted file.",
        ["delete", "search"], poll_info={"movie_id": 555})
    ctx, ran = await _run_blocklist(result, outcome)
    assert ran is True
    assert outcome["blocklisted"] is False
    admin_text = _texts(ctx)[0]
    assert "blocklisted a release" not in admin_text
    assert "without blocklisting" in admin_text

    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=1))
    await _notify_complete(ctx, _fix(), repeat=Repeat(release=FP(release_name="x")),
                           retrying=True, blocklisted=False)
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert "different release" not in text
    assert "searching again" in text


def _sub_ctx(*, bazarr, has_fix):
    ctx = make_ctx(admin_id=ADMIN)
    store = MagicMock()
    store.latest_subtitle_search_for_ticket = AsyncMock(return_value=None)
    store.latest_autofix_for_ticket = AsyncMock(
        return_value=_fix(3) if has_fix else None)
    ctx.bot_data["store"] = store
    ctx.bot_data["bazarr"] = object() if bazarr else None
    return ctx


async def test_subtitles_ticket_without_subtitle_service_uses_release_wording():
    ctx = _sub_ctx(bazarr=False, has_fix=True)
    assert await is_subtitle_ticket(ctx, 7, 3) is False
    ctx = _sub_ctx(bazarr=True, has_fix=True)
    assert await is_subtitle_ticket(ctx, 7, 3) is True
    ctx = _sub_ctx(bazarr=False, has_fix=False)
    assert await is_subtitle_ticket(ctx, 7, 3) is True


async def test_repeat_dm_label_follows_the_same_rule():
    for bazarr, label in ((False, DEFAULT_ASK_LABEL), (True, SUBTITLE_ASK_LABEL)):
        ctx = _sub_ctx(bazarr=bazarr, has_fix=True)
        ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=1))
        await _notify_complete(ctx, _fix(3),
                               repeat=Repeat(release=FP(release_name="x")))
        markup = ctx.bot.send_message.call_args.kwargs["reply_markup"]
        labels = [b.text for row in markup.inline_keyboard for b in row]
        assert label in labels


def _followup_app(send_exc):
    app = SimpleNamespace()
    app.bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_exc))
    app.bot_data = {"store": MagicMock()}
    store = MagicMock()
    store.claim_ticket_followup_step = AsyncMock(return_value=True)
    store.release_ticket_followup_step = AsyncMock()
    store.mark_ticket_followup_answered = AsyncMock()
    app.bot_data["store"] = store
    return app, store


def _row():
    return SimpleNamespace(ticket_id=7, user_id=42, label="Movie")


@pytest.mark.parametrize("exc", [telegram.error.NetworkError("down"),
                                 telegram.error.RetryAfter(5)])
async def test_definite_send_failure_gives_the_claim_back(exc):
    app, store = _followup_app(exc)
    await _ask_reporter(app, store, _row(), datetime.now(timezone.utc))
    store.release_ticket_followup_step.assert_awaited_once_with(7, FOLLOWUP_ASKED)


async def test_timed_out_send_keeps_the_claim_and_is_not_sent_again():
    app, store = _followup_app(telegram.error.TimedOut("slow"))
    await _ask_reporter(app, store, _row(), datetime.now(timezone.utc))
    store.release_ticket_followup_step.assert_not_awaited()
    app.bot.send_message.assert_awaited_once()


async def test_blocked_reporter_ends_the_follow_up_without_retry():
    app, store = _followup_app(telegram.error.Forbidden("blocked"))
    await _ask_reporter(app, store, _row(), datetime.now(timezone.utc))
    store.release_ticket_followup_step.assert_not_awaited()
    store.mark_ticket_followup_answered.assert_awaited_once_with(7)
