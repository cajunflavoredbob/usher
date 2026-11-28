"""The Admin is offered Auto-fix while filing a Ticket, whether or not they are
on the allowlist, with no daily-limit line."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from bot import ticket_flow
from bot.ticket_flow import ticket_description
from fix_result import FixResult
from seerr import CreatedIssue
from store import RecentFixEvent
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
USER = 42


def _ctx(*, media=None, episode=None, season=None, issue_type=1):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=ADMIN), user_data={
        "issue_type": issue_type,
        "media": media or {"type": "movie", "tmdb_id": 5, "seerr_media_id": 15,
                           "title": "Movie", "year": "2026"},
        "season": season, "episode": episode, "description": "no sound",
    })
    ctx.bot_data["allowlist"] = set()
    ctx.bot_data["autofix_allow_all"] = False
    s = ctx.bot_data["settings_store"].settings
    s.daily_autofix_unlimited = False
    s.daily_autofix_limit = 1
    ctx.bot_data["store"].recent_fix_event.return_value = None
    ctx.bot_data["store"].count_autofix_24h = AsyncMock(return_value=50)
    return ctx


async def _describe(ctx, user_id):
    upd = make_update(text="no sound", user_id=user_id)
    await ticket_description(upd, ctx)
    return upd.effective_message.reply_calls


def _labels(call):
    markup = call.get("reply_markup")
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


async def test_admin_off_the_allowlist_is_offered_on_a_movie():
    calls = await _describe(_ctx(), ADMIN)
    assert "✅ Try auto-fix" in _labels(calls[-1])
    assert "remaining today" not in calls[-1]["text"]
    assert all("used your" not in c["text"] for c in calls)


async def test_admin_off_the_allowlist_is_offered_on_an_episode():
    ctx = _ctx(media={"type": "tv", "tmdb_id": 10, "tvdb_id": 4, "seerr_media_id": 20, "title": "Show", "year": "2026"},
               season=1, episode=2)
    calls = await _describe(ctx, ADMIN)
    assert "✅ Try auto-fix" in _labels(calls[-1])
    assert "remaining today" not in calls[-1]["text"]


async def test_admin_still_sees_the_retry_warning():
    ctx = _ctx()
    ctx.bot_data["store"].recent_fix_event.return_value = RecentFixEvent(
        "redownload", "complete", 3 * 86400)
    calls = await _describe(ctx, ADMIN)
    assert "same file" in calls[-1]["text"]
    assert "Try auto-fix anyway" in _labels(calls[-1])


async def test_a_reporter_off_the_allowlist_gets_no_offer():
    ctx = _ctx()
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    calls = await _describe(ctx, USER)
    assert "Reported as ticket" in calls[-1]["text"]
    assert all("auto-fix" not in " ".join(_labels(c)).lower() for c in calls)


async def test_admin_gets_no_offer_on_a_whole_season_or_other_ticket():
    for ctx in (_ctx(media={"type": "tv", "tmdb_id": 10, "tvdb_id": 4, "seerr_media_id": 20, "title": "Show", "year": "2026"}, season=1),
                _ctx(issue_type=4)):
        ctx.bot_data["seerr"].create_issue = AsyncMock(
            return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
        calls = await _describe(ctx, ADMIN)
        assert "Reported as ticket" in calls[-1]["text"]
        assert all("auto-fix" not in " ".join(_labels(c)).lower() for c in calls)


async def test_confirming_runs_the_fix_for_the_admin_with_no_limit():
    ctx = _ctx()
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    ctx.bot_data["store"].log_autofix = AsyncMock(return_value=1)
    run = AsyncMock(return_value=FixResult.success("ok", steps_done=["delete"]))
    upd = make_update(callback_data="x", user_id=ADMIN)
    with patch.object(ticket_flow, "run_arr_action", run):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    run.assert_awaited_once()
    text = "\n".join(c.get("text", "") for c in upd.effective_message.reply_calls)
    assert "Reported as ticket" in text
    assert "no longer turned on" not in text
    assert ctx.bot_data["store"].log_autofix.call_args.kwargs["limit"] is None
