"""Rare Auto-fix paths that used to say the wrong thing: a Mark Failed that
deleted the file but could not search, a Mark Failed that blocklisted nothing,
a Subtitles Ticket without the subtitle service, and a follow-up question whose send failed or was not
confirmed."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import telegram.error

from bot import autofix_poll
from bot.ask_admin import (DEFAULT_ASK_LABEL, SUBTITLE_ASK_LABEL,
                           is_subtitle_ticket)
from bot.autofix_poll import (BlocklistRun, Repeat, _blocklist_on_repeat,
                              _notify_complete)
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


async def _run_blocklist(result, *, log_raises=False, enqueue_raises=False,
                         monkeypatch=None):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=7, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=12345, media_type="movie", problem_season=None,
        problem_episode=None, created_by="someone")
    ctx.bot_data["radarr"].mark_failed.return_value = result
    store = ctx.bot_data["store"]
    if log_raises:
        store.log_autofix.side_effect = RuntimeError("db down")
    else:
        store.log_autofix.return_value = 77
    if enqueue_raises:
        monkeypatch.setattr(autofix_poll, "enqueue_fix_completion",
                            AsyncMock(side_effect=RuntimeError("db down")))
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    autofix_poll._inflight.clear()
    run = await _blocklist_on_repeat(
        ctx, store, _fix(), Repeat(release=FP(release_name="x")))
    return ctx, run


_DELETED_NO_SEARCH = FixResult.partial(
    "Cleaned up but couldn't trigger search", ["blocklist", "delete"],
    poll_info={"movie_id": 555})


async def test_delete_without_search_is_reported_and_user_is_not_told_downloaded():
    ctx, run = await _run_blocklist(_DELETED_NO_SEARCH)
    assert run == BlocklistRun(searching=False, blocklisted=True,
                               file_deleted=True)
    assert "Usher is not following a new download" in _texts(ctx)[0]

    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=1))
    await _notify_complete(ctx, _fix(), repeat=Repeat(release=FP(release_name="x")),
                           refunded=True, deleted_not_followed=True)
    kw = ctx.bot.send_message.call_args.kwargs
    assert "downloaded" not in kw["text"]
    assert "The Admin has been told" not in kw["text"]
    assert "can't follow a new download" in kw["text"]
    assert "Ask the Admin for a new copy" in kw["text"]
    assert "given back" in kw["text"]
    buttons = [b.callback_data for row in kw["reply_markup"].inline_keyboard
               for b in row]
    assert buttons == ["askadm:7"]


async def test_log_autofix_raising_after_mark_failed_still_tells_the_truth():
    ctx, run = await _run_blocklist(
        FixResult.success("ok", ["blocklist", "delete", "search"],
                          poll_info={"movie_id": 555}), log_raises=True)
    assert run == BlocklistRun(searching=False, blocklisted=True,
                               file_deleted=True)
    assert run.deleted_not_followed
    assert len(_texts(ctx)) == 1
    assert "blocklisted a release" in _texts(ctx)[0]


async def test_enqueue_raising_after_search_started_is_deleted_not_followed(
        monkeypatch):
    ctx, run = await _run_blocklist(
        FixResult.success("ok", ["blocklist", "delete", "search"],
                          poll_info={"movie_id": 555}),
        enqueue_raises=True, monkeypatch=monkeypatch)
    assert run.deleted_not_followed and not run.searching


async def test_unblocklisted_mark_failed_is_not_called_blocklisted():
    result = FixResult.success(
        "Couldn't identify the release, so it wasn't blocklisted; deleted file.",
        ["delete", "search"], poll_info={"movie_id": 555})
    ctx, run = await _run_blocklist(result)
    assert run.searching is True and run.blocklisted is False
    admin_text = _texts(ctx)[0]
    assert "blocklisted a release" not in admin_text
    assert "deleted a file on its own, without blocklisting" in admin_text

    ctx, run = await _run_blocklist(FixResult.partial("x", [], poll_info={}))
    assert "ran Mark Failed on its own, without blocklisting" in _texts(ctx)[0]

    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=1))
    await _notify_complete(ctx, _fix(), repeat=Repeat(release=FP(release_name="x")),
                           retrying=True, blocklisted=False)
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert "different release" not in text
    assert "searching again" in text


async def _poll(monkeypatch, result):
    from tests.test_autofix_blocklist_on_repeat import _tick
    autofix_poll._inflight.clear()
    spy = AsyncMock()
    monkeypatch.setattr(autofix_poll, "_ask_reporter_on_ticket", spy)
    notify = AsyncMock()
    monkeypatch.setattr(autofix_poll, "_notify_complete", notify)
    await _tick(mark_failed=result)
    return spy, notify


async def test_poller_skips_ticket_comment_when_deleted_and_not_followed(monkeypatch):
    spy, notify = await _poll(monkeypatch, _DELETED_NO_SEARCH)
    spy.assert_not_awaited()
    assert notify.call_args.kwargs["deleted_not_followed"] is True


async def test_poller_passes_blocklisted_false_to_the_completion_dm(monkeypatch):
    spy, notify = await _poll(monkeypatch, FixResult.success(
        "wasn't blocklisted", ["delete", "search"], poll_info={"movie_id": 555}))
    spy.assert_awaited_once()
    assert notify.call_args.kwargs["blocklisted"] is False
    assert notify.call_args.kwargs["retrying"] is True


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
async def test_flood_wait_or_network_error_gives_the_claim_back(exc):
    app, store = _followup_app(exc)
    await _ask_reporter(app, store, _row(), datetime.now(timezone.utc))
    store.release_ticket_followup_step.assert_awaited_once_with(7, FOLLOWUP_ASKED)


@pytest.mark.parametrize("exc", [telegram.error.TimedOut("slow"),
                                 RuntimeError("odd")])
async def test_unconfirmed_send_is_not_sent_again_and_ends_the_follow_up(exc):
    app, store = _followup_app(exc)
    await _ask_reporter(app, store, _row(), datetime.now(timezone.utc))
    store.release_ticket_followup_step.assert_not_awaited()
    app.bot.send_message.assert_awaited_once()
    store.mark_ticket_followup_answered.assert_awaited_once_with(7)


async def test_buttons_of_an_arrived_question_still_work_after_the_mark(monkeypatch):
    from bot import ticket_followup_job as job
    store = MagicMock()
    store.get_ticket_followup = AsyncMock(return_value=SimpleNamespace(
        ticket_id=7, user_id=42, answered=True, closed=False, label="Movie"))
    close = AsyncMock()
    monkeypatch.setattr(job, "reporter_identity",
                        AsyncMock(return_value=("n", "tok")))
    monkeypatch.setattr(job, "close_as_reporter", close)
    monkeypatch.setattr(job, "keyboard_callbacks", lambda m: {"tkfu:7:yes"})
    q = SimpleNamespace(data="tkfu:7:yes", message=object(), answer=AsyncMock())
    ctx = SimpleNamespace(bot_data={"store": store})
    update = SimpleNamespace(callback_query=q,
                             effective_user=SimpleNamespace(id=42))
    await job.followup_answer(update, ctx)
    close.assert_awaited_once()


async def test_blocked_reporter_ends_the_follow_up_without_retry():
    app, store = _followup_app(telegram.error.Forbidden("blocked"))
    await _ask_reporter(app, store, _row(), datetime.now(timezone.utc))
    store.release_ticket_followup_step.assert_not_awaited()
    store.mark_ticket_followup_answered.assert_awaited_once_with(7)
