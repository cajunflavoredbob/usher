"""After an Admin's Fix on someone else's Ticket completes, the poller comments
on the Ticket as the Admin to ask the Reporter whether it is resolved."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import autofix_poll
from bot.autofix_poll import poll_pending_autofixes
from http_util import NotFoundAPIError
from seerr import ISSUE_STATUS_RESOLVED
from store import PendingAutofix
from tests._handler_harness import make_ctx, make_message

ADMIN_TG = 999
ADMIN_SEERR = 7
REPORTER_SEERR = 21


def _fix(*, action_name="Redownload", user_id=ADMIN_TG, ticket_id=5,
         media_type="movie", label="Example Movie (2026)",
         episode_id=None, siblings=(), season=None,
         timed_out=False) -> PendingAutofix:
    now = datetime.now(timezone.utc)
    delta = timedelta(hours=-1 if timed_out else 1)
    return PendingAutofix(
        id=1, chat_id=100, user_id=user_id, media_type=media_type,
        radarr_movie_id=555 if media_type == "movie" else None,
        sonarr_series_id=None if media_type == "movie" else 3,
        sonarr_episode_id=episode_id, sonarr_season=season,
        expected_episode_ids=list(siblings), label=label,
        ticket_id=ticket_id, ticket_url="http://seerr.example/issues/5",
        started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        timeout_at=(now + delta).strftime("%Y-%m-%d %H:%M:%S"),
        action_name=action_name)


def _tv(count, *, season=None, label="Example Show (2026) - S02"):
    ids = list(range(100, 100 + count))
    return _fix(media_type="tv", label=label, episode_id=ids[0],
                siblings=ids[1:], season=season)


def _ctx(*, reporter_id=REPORTER_SEERR, key_owner=None, calls=None,
         status=1):
    link = SimpleNamespace(telegram_id=ADMIN_TG, seerr_id=ADMIN_SEERR)
    ctx = make_ctx(admin_id=ADMIN_TG, link=link)
    seerr = ctx.bot_data["seerr"]
    seerr.get_issue = AsyncMock(
        return_value=SimpleNamespace(created_by_id=reporter_id, status=status))
    seerr.get_admin_user_id = AsyncMock(return_value=key_owner)
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(return_value=[])
    store.mark_autofix_status = AsyncMock()
    if calls is not None:
        ctx.bot.send_message = AsyncMock(
            side_effect=lambda **k: calls.append("dm") or make_message())
        seerr.add_issue_comment = AsyncMock(
            side_effect=lambda *a, **k: calls.append("comment"))
    return ctx


@pytest.fixture(autouse=True)
def _quiet_poller(monkeypatch):
    autofix_poll._inflight.clear()
    monkeypatch.setattr(autofix_poll, "refresh_arr_downloads", AsyncMock())
    monkeypatch.setattr(autofix_poll, "_paint_progress", AsyncMock())
    monkeypatch.setattr(autofix_poll, "_detect_repeat",
                        AsyncMock(return_value=None))
    monkeypatch.setattr(autofix_poll, "_detect_language_gap",
                        AsyncMock(return_value=""))
    yield
    autofix_poll._inflight.clear()


def _with_pending(ctx, fix):
    ctx.bot_data["store"].list_pending_autofixes = AsyncMock(
        return_value=[fix])
    return ctx


async def _complete(ctx, fix, *, ticks=1):
    async def is_complete(radarr, sonarr):
        return True, ""
    fix.is_complete = is_complete  # type: ignore[method-assign]
    ctx.bot_data["store"].list_pending_autofixes = AsyncMock(
        side_effect=[[fix]] + [[]] * (ticks - 1))
    for _ in range(ticks):
        await poll_pending_autofixes(ctx)


async def test_admin_fix_on_another_users_ticket_comments_once_after_the_dm():
    """Two ticks: the Fix leaves the pending list only when the poller marks
    it complete, so a second comment would show up as a second call."""
    calls: list[str] = []
    ctx = _ctx(calls=calls)
    fix = _fix()

    async def is_complete(radarr, sonarr):
        return True, ""
    fix.is_complete = is_complete  # type: ignore[method-assign]
    pending = [fix]
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(side_effect=lambda: list(pending))

    async def mark(fix_id, status, *a, **k):
        pending[:] = [f for f in pending if f.id != fix_id]
    store.mark_autofix_status = AsyncMock(side_effect=mark)
    await poll_pending_autofixes(ctx)
    await poll_pending_autofixes(ctx)
    assert calls == ["dm", "comment"]
    args, kwargs = ctx.bot_data["seerr"].add_issue_comment.call_args
    assert args[0] == 5
    assert args[1].startswith("Replaced Example Movie (2026). Is it working now?")
    assert kwargs.get("as_plex_token") is None


async def test_admin_fix_on_the_admins_own_ticket_adds_no_comment():
    ctx = _ctx(reporter_id=ADMIN_SEERR)
    await _complete(ctx, _fix())
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()
    ctx.bot.send_message.assert_called_once()


async def test_ticket_filed_by_the_api_key_account_counts_as_the_admins():
    ctx = _ctx(reporter_id=31, key_owner=31)
    await _complete(ctx, _fix())
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()


async def test_reporters_own_auto_fix_adds_no_comment():
    ctx = _ctx()
    await _complete(ctx, _fix(action_name="", user_id=42))
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()
    ctx.bot_data["seerr"].get_issue.assert_not_called()


async def test_fix_without_a_ticket_adds_no_comment():
    ctx = _ctx()
    await _complete(ctx, _fix(ticket_id=0))
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()


async def test_timed_out_fix_adds_no_comment():
    ctx = _ctx()
    await poll_pending_autofixes(_with_pending(ctx, _fix(timed_out=True)))
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()


async def test_repeat_fix_still_adds_one_comment_after_the_dm(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(autofix_poll, "_combine",
                        lambda a, b: autofix_poll.Repeat(language="no English audio"))
    ctx = _ctx(calls=calls)
    ctx.bot_data["store"].mark_autofix_repeat = AsyncMock()
    await _complete(ctx, _fix())
    assert calls == ["dm", "comment"]
    ctx.bot_data["seerr"].add_issue_comment.assert_called_once()


async def test_resolved_ticket_adds_no_comment():
    ctx = _ctx(status=ISSUE_STATUS_RESOLVED)
    await _complete(ctx, _fix())
    ctx.bot_data["seerr"].get_issue.assert_called_once()
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()
    ctx.bot.send_message.assert_called_once()


async def test_failed_fix_adds_no_comment():
    ctx = _ctx()
    fix = _fix()

    async def is_complete(radarr, sonarr):
        raise NotFoundAPIError("gone")
    fix.is_complete = is_complete  # type: ignore[method-assign]
    await poll_pending_autofixes(_with_pending(ctx, fix))
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()
    ctx.bot_data["seerr"].get_issue.assert_not_called()


async def test_seerr_error_on_the_comment_is_logged_and_dm_still_goes(caplog):
    ctx = _ctx()
    ctx.bot_data["seerr"].add_issue_comment = AsyncMock(
        side_effect=TimeoutError("seerr timed out"))
    await _complete(ctx, _fix())
    ctx.bot.send_message.assert_called_once()
    assert "couldn't ask the Reporter on ticket #5" in caplog.text


async def test_unreadable_ticket_adds_no_comment_and_does_not_raise():
    ctx = _ctx()
    ctx.bot_data["seerr"].get_issue = AsyncMock(side_effect=RuntimeError("x"))
    await _complete(ctx, _fix())
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()
    ctx.bot.send_message.assert_called_once()


async def test_ticket_with_no_reporter_id_adds_no_comment():
    ctx = _ctx(reporter_id=None)
    await _complete(ctx, _fix())
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()


def test_question_names_a_movie_or_one_episode():
    assert autofix_poll._reporter_question(_fix()) == (
        "Replaced Example Movie (2026). Is it working now? Reply here if "
        "not, or close the Ticket if it is.")
    one = _tv(1, label="Example Show (2026) - S02E03")
    assert autofix_poll._reporter_question(one).startswith(
        "Replaced Example Show (2026) - S02E03. Is it working now?")


def test_question_names_the_other_episodes_in_a_shared_file():
    assert autofix_poll._reporter_question(
        _tv(3, label="Example Show (2026) - S01E02")).startswith(
        "Replaced Example Show (2026) - S01E02 and the 2 other episodes "
        "in the same file. ")
    assert "and the 1 other episode in the same file." in autofix_poll._reporter_question(
        _tv(2, label="Example Show (2026) - S01E02"))


def test_question_names_a_whole_season_and_its_episode_count():
    assert autofix_poll._reporter_question(_tv(24, season=2)).startswith(
        "Got a new file for 24 episodes of Example Show (2026) - S02. ")


def test_question_names_a_single_episode_season_in_the_singular():
    assert autofix_poll._reporter_question(
        _tv(1, season=2, label="Example Show (2026) - S02")).startswith(
        "Got a new file for 1 episode of Example Show (2026) - S02. ")


def test_question_names_a_whole_show_and_its_episode_count():
    fix = _tv(120, season=0, label="Example Show (2026)")
    assert autofix_poll._reporter_question(fix).startswith(
        "Got a new file for 120 episodes of Example Show (2026). ")
    assert autofix_poll._reporter_question(_tv(1, season=1)).startswith(
        "Got a new file for 1 episode of ")


async def test_unknown_admin_account_adds_no_comment():
    """The Reporter is known but nothing says which Seerr account is the
    Admin's, so the Admin's own Ticket can't be ruled out."""
    ctx = _ctx()
    ctx.bot_data["store"].get = AsyncMock(return_value=None)
    await _complete(ctx, _fix())
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()


async def test_named_fix_run_by_someone_else_adds_no_comment():
    ctx = _ctx()
    await _complete(ctx, _fix(user_id=42))
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()
