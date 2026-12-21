"""The Admin filing a Ticket gets no Reporter Auto-fix offer and no Report to
Admin wording: the Ticket is filed and the Admin gets their own Fix button. A
User on the allowlist still gets the offer."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from bot import ticket_flow
from bot.callback_prefixes import TK_FIX
from bot.ticket_flow import ticket_description
from fix_result import FixResult
from seerr import CreatedIssue
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
USER = 42
EPISODE = {"type": "tv", "tmdb_id": 10, "tvdb_id": 4, "seerr_media_id": 20,
           "title": "Show", "year": "2026"}


def _ctx(*, user=ADMIN, media=None, episode=None, season=None, issue_type=1,
         bazarr=False, allowlist=()):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=user), user_data={
        "issue_type": issue_type,
        "media": media or {"type": "movie", "tmdb_id": 5, "seerr_media_id": 15,
                           "title": "Movie", "year": "2026"},
        "season": season, "episode": episode, "description": "no sound",
    })
    ctx.bot_data["allowlist"] = set(allowlist)
    ctx.bot_data["autofix_allow_all"] = False
    ctx.bot_data["bazarr"] = object() if bazarr else None
    s = ctx.bot_data["settings_store"].settings
    s.daily_autofix_unlimited = True
    ctx.bot_data["store"].recent_fix_event.return_value = None
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    return ctx


async def _describe(ctx, user_id):
    upd = make_update(text="no sound", user_id=user_id)
    await ticket_description(upd, ctx)
    return upd.effective_message.reply_calls


def _buttons(call):
    markup = call.get("reply_markup")
    return ([(b.text, b.callback_data)
             for row in markup.inline_keyboard for b in row]
            if markup else [])


def _all_text(calls):
    return " ".join(c["text"] + " " + " ".join(t for t, _ in _buttons(c))
                    for c in calls)


async def _assert_filed_with_fix_menu(ctx):
    calls = await _describe(ctx, ADMIN)
    assert len(calls) == 1
    assert "Reported as ticket #7" in calls[0]["text"]
    assert ("🔧 Fix", f"{TK_FIX}:7") in _buttons(calls[0])
    text = _all_text(calls).lower()
    assert "report to admin" not in text
    assert "auto-fix" not in text
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


async def test_admin_video_ticket_on_a_movie_is_filed_with_the_fix_menu():
    await _assert_filed_with_fix_menu(_ctx())


async def test_admin_audio_ticket_on_an_episode_is_filed_with_the_fix_menu():
    await _assert_filed_with_fix_menu(
        _ctx(media=EPISODE, season=1, episode=2, issue_type=2))


async def test_admin_on_the_allowlist_still_gets_no_offer():
    await _assert_filed_with_fix_menu(_ctx(allowlist={ADMIN}))


async def test_admin_subtitles_ticket_with_the_subtitle_service_has_no_report_to_admin():
    ctx = _ctx(issue_type=3, bazarr=True)
    await _assert_filed_with_fix_menu(ctx)
    ctx.bot_data["store"].log_autofix.assert_not_called()


async def test_admin_filing_a_ticket_with_autofix_true_runs_no_fix_logs_no_auto_fix_and_adds_no_comment():
    ctx = _ctx(allowlist={ADMIN})
    ctx.bot_data["store"].log_autofix = AsyncMock(return_value=1)
    run = AsyncMock(return_value=FixResult.success("ok", steps_done=["delete"]))
    upd = make_update(callback_data="x", user_id=ADMIN)
    with patch.object(ticket_flow, "run_arr_action", run):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    run.assert_not_awaited()
    ctx.bot_data["store"].log_autofix.assert_not_called()
    ctx.bot_data["seerr"].add_issue_comment.assert_not_called()


async def test_a_user_on_the_allowlist_still_gets_the_offer():
    ctx = _ctx(user=USER, allowlist={USER})
    calls = await _describe(ctx, USER)
    assert "✅ Try auto-fix" in [t for t, _ in _buttons(calls[-1])]
    assert "📨 Report to Admin" in [t for t, _ in _buttons(calls[-1])]


async def test_a_user_off_the_allowlist_gets_no_offer_and_no_fix_button():
    ctx = _ctx(user=USER)
    calls = await _describe(ctx, USER)
    assert "Reported as ticket" in calls[-1]["text"]
    assert _buttons(calls[-1]) == []
