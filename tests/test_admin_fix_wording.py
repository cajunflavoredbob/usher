"""The Admin's Fix messages on someone else's Ticket: the Admin is the person
doing the fixing, not the Reporter. The Admin's own Ticket and a non-Admin
Reporter keep their wording."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ConversationHandler

from bot import autofix_poll
from bot.autofix_poll import _notify_complete, poll_pending_autofixes
from bot.resolve_flow import resolve_comment, resolve_start
from bot.shared import AWAIT_COMMENT
from store import PendingAutofix
from tests._handler_harness import (make_ctx, make_link, make_message,
                                    make_update)

ADMIN_TG = 999
ADMIN_SEERR = 7
OTHER_SEERR = 21

BANNED = ("Sorry it's still broken", "Thanks!", "Did this resolve the problem?")


def _fix(*, action_name="Redownload", user_id=ADMIN_TG) -> PendingAutofix:
    now = datetime.now(timezone.utc)
    return PendingAutofix(
        id=1, chat_id=100, user_id=user_id, media_type="movie",
        radarr_movie_id=555, sonarr_series_id=None, sonarr_episode_id=None,
        sonarr_season=None, expected_episode_ids=[], label="Example Movie (2026)",
        ticket_id=5, ticket_url="http://seerr.example/issues/5",
        started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        timeout_at=(now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
        action_name=action_name)


def _ctx(*, reporter_id=OTHER_SEERR, name="Pat", issue_error=False,
         user_data=None):
    link = make_link(telegram_id=ADMIN_TG, seerr_id=ADMIN_SEERR)
    ctx = make_ctx(admin_id=ADMIN_TG, link=link, user_data=user_data)
    seerr = ctx.bot_data["seerr"]
    if issue_error:
        seerr.get_issue = AsyncMock(side_effect=RuntimeError("down"))
    else:
        seerr.get_issue = AsyncMock(return_value=SimpleNamespace(
            created_by_id=reporter_id, created_by=name, status=1))
    seerr.get_admin_user_id = AsyncMock(return_value=None)
    return ctx


def _sent(ctx):
    kwargs = ctx.bot.send_message.call_args.kwargs
    buttons = [b.text for row in kwargs["reply_markup"].inline_keyboard
               for b in row]
    return kwargs["text"], buttons


async def _complete_dm(ctx, fix, **kwargs):
    """The poller's way: read the Reporter once, then send the DM."""
    reporter = await autofix_poll._read_reporter(ctx, fix)
    await _notify_complete(ctx, fix, reporter=reporter, **kwargs)


# --- the completion DM --------------------------------------------------------


async def test_admin_fix_on_another_users_ticket_completion_dm_asks_as_the_fixer():
    ctx = _ctx()
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await _complete_dm(ctx, _fix())
    text, buttons = _sent(ctx)
    assert "Close the Ticket, or add a note for <b>Pat</b>?" in text
    assert buttons == ["✅ Close it", "💬 Add a note"]
    for banned in BANNED:
        assert banned not in text


async def test_admin_fix_on_the_admins_own_ticket_completion_dm_keeps_todays_words():
    ctx = _ctx(reporter_id=ADMIN_SEERR)
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await _complete_dm(ctx, _fix())
    text, buttons = _sent(ctx)
    assert "Did this resolve the problem?" in text
    assert buttons == ["✅ Yes, close it", "💬 No, add a comment"]


async def test_non_admin_reporters_completion_dm_is_unchanged_and_reads_no_ticket():
    ctx = _ctx()
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await _complete_dm(ctx, _fix(action_name="", user_id=42))
    text, buttons = _sent(ctx)
    assert "Did this resolve the problem?" in text
    assert buttons == ["✅ Yes, close it", "💬 No, add a comment"]
    ctx.bot_data["seerr"].get_issue.assert_not_called()


async def test_completion_dm_uses_the_neutral_fixer_wording_when_the_reporter_cannot_be_read():
    ctx = _ctx(issue_error=True)
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await _complete_dm(ctx, _fix())
    text, buttons = _sent(ctx)
    assert "Close the Ticket, or add a note for <b>the Reporter</b>?" in text
    assert buttons == ["✅ Close it", "💬 Add a note"]


async def test_repeat_completion_dm_for_the_fixer_keeps_the_mark_failed_warning():
    ctx = _ctx()
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    repeat = autofix_poll.Repeat(language="no English audio")
    await _complete_dm(ctx, _fix(), repeat=repeat)
    text, buttons = _sent(ctx)
    assert "Close the Ticket, or add a note for <b>Pat</b>?" in text
    assert "Mark Failed deletes the current file" in text
    assert "💬 Add a note" in buttons
    for banned in BANNED:
        assert banned not in text


async def test_the_completion_reads_the_ticket_once_for_the_dm_and_the_comment(
        monkeypatch):
    autofix_poll._inflight.clear()
    monkeypatch.setattr(autofix_poll, "refresh_arr_downloads", AsyncMock())
    monkeypatch.setattr(autofix_poll, "_paint_progress", AsyncMock())
    monkeypatch.setattr(autofix_poll, "_detect_repeat",
                        AsyncMock(return_value=None))
    monkeypatch.setattr(autofix_poll, "_detect_language_gap",
                        AsyncMock(return_value=""))
    ctx = _ctx()
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    fix = _fix()

    async def is_complete(radarr, sonarr):
        return True, ""
    fix.is_complete = is_complete  # type: ignore[method-assign]
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(return_value=[fix])
    store.mark_autofix_status = AsyncMock()
    await poll_pending_autofixes(ctx)
    assert ctx.bot_data["seerr"].get_issue.await_count == 1
    ctx.bot_data["seerr"].add_issue_comment.assert_awaited_once()
    autofix_poll._inflight.clear()


# --- the note prompt (tap on "no", old or new button: same callback data) -----


async def test_note_prompt_for_another_users_ticket_names_the_reporter():
    upd = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    ctx = _ctx()
    assert await resolve_start(upd, ctx) == AWAIT_COMMENT
    text = upd.callback_query.edits[-1]["text"]
    assert text == ("What should Pat see on Ticket #5? "
                    "(Send a brief message; I'll add it as a comment.)")
    assert "Sorry" not in text


async def test_note_prompt_on_the_admins_own_ticket_keeps_todays_words():
    upd = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    ctx = _ctx(reporter_id=ADMIN_SEERR)
    await resolve_start(upd, ctx)
    assert upd.callback_query.edits[-1]["text"] == (
        "Sorry it's still broken. What's still wrong? "
        "(Send a brief message; I'll add it to the ticket.)")


async def test_note_prompt_for_a_non_admin_reporter_is_unchanged():
    upd = make_update(callback_data="resolve:5:no", user_id=42)
    ctx = make_ctx(admin_id=ADMIN_TG, link=make_link(plex_token="plex-abc"))
    await resolve_start(upd, ctx)
    assert upd.callback_query.edits[0]["text"] == (
        "Sorry it's still broken. What's still wrong? "
        "(Send a brief message; admin will see it on the ticket.)")


async def test_note_prompt_names_the_reporter_neutrally_when_the_ticket_cannot_be_read():
    upd = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    ctx = _ctx(issue_error=True)
    await resolve_start(upd, ctx)
    text = upd.callback_query.edits[-1]["text"]
    assert text.startswith("What should the Reporter see on Ticket #5?")


# --- confirmations ------------------------------------------------------------


async def test_note_confirmation_after_the_fixers_prompt_says_note_added():
    prompt = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    ctx = _ctx()
    await resolve_start(prompt, ctx)
    ctx.user_data["awaiting_comment_chat"] = 100
    reply = make_update(text="Swapped the file", user_id=ADMIN_TG)
    await resolve_comment(reply, ctx)
    assert reply.effective_message.reply_calls[0]["text"] == (
        "💬 Note added to ticket #5.")
    assert "awaiting_comment_note_for" not in ctx.user_data


async def test_comment_confirmation_on_the_admins_own_ticket_is_unchanged():
    prompt = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    ctx = _ctx(reporter_id=ADMIN_SEERR)
    await resolve_start(prompt, ctx)
    reply = make_update(text="Still bad", user_id=ADMIN_TG)
    await resolve_comment(reply, ctx)
    assert reply.effective_message.reply_calls[0]["text"] == (
        "💬 Added your comment to ticket #5.")


async def test_a_later_prompt_on_the_admins_own_ticket_forgets_the_fixer_note():
    ctx = _ctx()
    await resolve_start(make_update(callback_data="resolve:5:no",
                                    user_id=ADMIN_TG), ctx)
    ctx.bot_data["seerr"].get_issue = AsyncMock(return_value=SimpleNamespace(
        created_by_id=ADMIN_SEERR, created_by="Admin", status=1))
    await resolve_start(make_update(callback_data="resolve:6:no",
                                    user_id=ADMIN_TG), ctx)
    reply = make_update(text="x", user_id=ADMIN_TG)
    await resolve_comment(reply, ctx)
    assert reply.effective_message.reply_calls[0]["text"].startswith(
        "💬 Added your comment")


async def test_closing_another_users_ticket_as_the_fixer_does_not_say_thanks():
    upd = make_update(callback_data="resolve:5:yes", user_id=ADMIN_TG)
    ctx = _ctx()
    await resolve_start(upd, ctx)
    assert upd.callback_query.edits[-1]["text"] == "✅ Ticket #5 closed."


async def test_closing_the_admins_own_ticket_still_says_thanks():
    upd = make_update(callback_data="resolve:5:yes", user_id=ADMIN_TG)
    ctx = _ctx(reporter_id=ADMIN_SEERR)
    await resolve_start(upd, ctx)
    assert upd.callback_query.edits[-1]["text"] == (
        "✅ Ticket #5 closed. Thanks!")


async def test_closing_as_a_non_admin_reporter_still_says_thanks():
    upd = make_update(callback_data="resolve:5:yes", user_id=42)
    ctx = make_ctx(admin_id=ADMIN_TG, link=make_link(plex_token="plex-abc"))
    await resolve_start(upd, ctx)
    assert upd.callback_query.edits[-1]["text"] == (
        "✅ Ticket #5 closed. Thanks!")
    ctx.bot_data["seerr"].get_issue.assert_not_called()


# --- the Admin's subtitle fix completion DM ------------------------------------


def _search(user_id):
    return SimpleNamespace(
        id=1, chat_id=100, user_id=user_id, ticket_id=5, ticket_url="",
        label="Example Movie (2026)", language_name="English", fix_kind="",
        message_id=0, reply_markup="")


async def test_admin_subtitle_fix_on_another_users_ticket_asks_as_the_fixer():
    from bot import subtitle_fix
    ctx = _ctx()
    ctx.bot_data["store"].finish_subtitle_search = AsyncMock(return_value=True)
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await subtitle_fix._finish_found(ctx, _search(ADMIN_TG))
    text, buttons = _sent(ctx)
    assert "Close the Ticket, or add a note for <b>Pat</b>?" in text
    assert buttons == ["✅ Close it", "💬 Add a note"]


async def test_admin_subtitle_fix_on_the_admins_own_ticket_keeps_todays_words():
    from bot import subtitle_fix
    ctx = _ctx(reporter_id=ADMIN_SEERR)
    ctx.bot_data["store"].finish_subtitle_search = AsyncMock(return_value=True)
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await subtitle_fix._finish_found(ctx, _search(ADMIN_TG))
    text, buttons = _sent(ctx)
    assert "Did this resolve the problem?" in text
    assert buttons == ["✅ Yes, close it", "💬 No, add a comment"]


async def test_a_reporters_subtitle_fix_dm_is_unchanged():
    from bot import subtitle_fix
    ctx = _ctx()
    ctx.bot_data["store"].finish_subtitle_search = AsyncMock(return_value=True)
    ctx.bot.send_message = AsyncMock(return_value=make_message())
    await subtitle_fix._finish_found(ctx, _search(42))
    text, buttons = _sent(ctx)
    assert "Did this resolve the problem?" in text
    assert buttons[:2] == ["✅ Yes, close it", "💬 No, add a comment"]


# --- the Reporter read at the tap (slow Seerr, two taps) ----------------------


def _gated_issue_read(ctx, *, slow_ticket=None, slow_first_call=False):
    """Make the Seerr read wait on `gate` for `slow_ticket`, or for the first
    call. `entered` is set once a read is waiting."""
    gate, entered = asyncio.Event(), asyncio.Event()
    calls = []

    async def get_issue(ticket_id):
        calls.append(ticket_id)
        if ticket_id == slow_ticket or (slow_first_call and len(calls) == 1):
            entered.set()
            await gate.wait()
        return SimpleNamespace(created_by_id=OTHER_SEERR, created_by="Pat",
                               status=1)
    ctx.bot_data["seerr"].get_issue = AsyncMock(side_effect=get_issue)
    return gate, entered


async def test_the_older_notes_late_read_leaves_the_newer_prompt_alone():
    ctx = _ctx()
    gate, entered = _gated_issue_read(ctx, slow_ticket=5)
    first = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    second = make_update(callback_data="resolve:6:no", user_id=ADMIN_TG)
    task = asyncio.create_task(resolve_start(first, ctx))
    await entered.wait()
    assert await resolve_start(second, ctx) == AWAIT_COMMENT
    gate.set()
    assert await task == AWAIT_COMMENT
    assert ctx.user_data["awaiting_comment_for"] == 6
    assert not any(e["text"].startswith("What should")
                   for e in first.callback_query.edits)
    assert first.callback_query.edits[-1]["text"] == (
        "That reply prompt is no longer open.")
    reply = make_update(text="Swapped the file", user_id=ADMIN_TG)
    await resolve_comment(reply, ctx)
    assert ctx.bot_data["seerr"].add_issue_comment.call_args.args[0] == 6
    assert reply.effective_message.reply_calls[0]["text"] == (
        "💬 Note added to ticket #6.")


async def test_the_older_notes_late_read_in_another_chat_paints_no_prompt():
    ctx = _ctx()
    gate, entered = _gated_issue_read(ctx, slow_first_call=True)
    first = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG,
                        chat_id=100)
    second = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG,
                         chat_id=200)
    task = asyncio.create_task(resolve_start(first, ctx))
    await entered.wait()
    await resolve_start(second, ctx)
    gate.set()
    assert await task == ConversationHandler.END
    assert ctx.user_data["awaiting_comment_chat"] == 200
    assert not any(e["text"].startswith("What should")
                   for e in first.callback_query.edits)


async def test_a_second_close_tap_during_a_slow_read_never_closes_twice():
    ctx = _ctx()
    gate, entered = _gated_issue_read(ctx, slow_first_call=True)
    first = make_update(callback_data="resolve:5:yes", user_id=ADMIN_TG)
    second = make_update(callback_data="resolve:5:yes", user_id=ADMIN_TG)
    task = asyncio.create_task(resolve_start(first, ctx))
    await entered.wait()
    await resolve_start(second, ctx)
    gate.set()
    await task
    assert ctx.bot_data["seerr"].resolve_issue.call_count == 1
    assert first.callback_query.edits[-1]["text"] == "✅ Ticket #5 closed."


async def test_a_slow_read_shows_the_closing_state_at_once():
    ctx = _ctx()
    gate, entered = _gated_issue_read(ctx, slow_first_call=True)
    upd = make_update(callback_data="resolve:5:yes", user_id=ADMIN_TG)
    task = asyncio.create_task(resolve_start(upd, ctx))
    await entered.wait()
    assert upd.callback_query.edits[0]["text"] == "⏳ Closing ticket #5..."
    gate.set()
    await task


async def test_a_slow_read_shows_a_working_state_on_the_note_path():
    ctx = _ctx()
    gate, entered = _gated_issue_read(ctx, slow_first_call=True)
    upd = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    task = asyncio.create_task(resolve_start(upd, ctx))
    await entered.wait()
    assert upd.callback_query.edits[0]["text"].startswith("⏳")
    gate.set()
    await task
    assert upd.callback_query.edits[-1]["text"].startswith(
        "What should Pat see on Ticket #5?")


async def test_another_active_flow_refuses_the_note_before_any_read():
    ctx = _ctx()
    ctx.bot_data["conversations"] = {"issue": SimpleNamespace(
        _conversations={(100, ADMIN_TG): object()})}
    upd = make_update(callback_data="resolve:5:no", user_id=ADMIN_TG)
    assert await resolve_start(upd, ctx) == ConversationHandler.END
    ctx.bot_data["seerr"].get_issue.assert_not_called()
    assert "awaiting_comment_for" not in ctx.user_data
    assert "middle of another flow" in upd.callback_query.message.reply_calls[0]["text"]


async def test_a_non_admin_note_makes_no_read_and_shows_no_working_state():
    upd = make_update(callback_data="resolve:5:no", user_id=42)
    ctx = make_ctx(admin_id=ADMIN_TG, link=make_link(plex_token="plex-abc"))
    await resolve_start(upd, ctx)
    ctx.bot_data["seerr"].get_issue.assert_not_called()
    assert len(upd.callback_query.edits) == 1


async def test_the_confirmation_keeps_the_fixer_wording_when_the_note_marker_is_cleared_during_the_post():
    ctx = _ctx()
    await resolve_start(make_update(callback_data="resolve:5:no",
                                    user_id=ADMIN_TG), ctx)

    async def post_then_cancel(*args, **kwargs):
        ctx.user_data.pop("awaiting_comment_note_for", None)
    ctx.bot_data["seerr"].add_issue_comment = AsyncMock(
        side_effect=post_then_cancel)
    reply = make_update(text="Swapped the file", user_id=ADMIN_TG)
    await resolve_comment(reply, ctx)
    assert reply.effective_message.reply_calls[0]["text"] == (
        "💬 Note added to ticket #5.")
