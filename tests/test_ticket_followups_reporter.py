"""Ticket follow-ups, Reporter slice: the question after an Auto-fix ("Is it
working now?"), its buttons, the no-reply close, the completion message's
answer marking the record, the bot's own closes marking it closed, and a
Seerr reopen opening the record again. Driven with a controllable clock over
a real store and fake clients."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot import app as bot_app
from bot.callback_prefixes import (FOLLOWUP_ANSWER, RESOLVE, TK_FIX,
                                   TK_OPEN)
from bot.resolve_flow import (_resume_resolve_close,
                              _resolve_timeout, resolve_cancel,
                              resolve_comment, resolve_start)
from bot.shared import _GATE_EXEMPT_PREFIXES
from bot.ticket_followup_job import followup_answer, run_ticket_followups
from bot.tickets import tk_close_direct
from bot.webhook_handlers import handle_seerr_reopened, handle_seerr_resolved
from http_util import TransientAPIError
from store import FOLLOWUP_ASKED
from tests._handler_harness import make_ctx, make_link, make_message, make_update
from tests.test_ticket_followups import (ADMIN, REPORTER, _day, _issue,
                                         _sent, _setup)


async def _pending_fix(store, ticket_id=7):
    return await store.add_pending_autofix(
        chat_id=REPORTER, user_id=REPORTER, media_type="movie",
        label="Movie (2026)", ticket_id=ticket_id,
        ticket_url="http://seerr.example/issues/7", radarr_movie_id=5)


# --- the question ------------------------------------------------------------


async def test_an_autofix_done_before_day_3_asks_once_at_day_3_never_again(
        fresh_store):
    app, _ = await _setup(fresh_store, autofix=True)
    await run_ticket_followups(app, _day(2))
    assert _sent(app) == []
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(3, hours=1))
    await run_ticket_followups(app, _day(5))
    sent = _sent(app)
    assert len(sent) == 1
    assert sent[0]["chat_id"] == REPORTER
    assert "Is <b>Movie (2026)</b> working now?" in sent[0]["text"]
    buttons = [(b.text, b.callback_data)
               for row in sent[0]["reply_markup"].inline_keyboard for b in row]
    assert buttons == [("✅ Yes, close it", f"{FOLLOWUP_ANSWER}:7:yes"),
                       ("🔧 Still broken", f"{FOLLOWUP_ANSWER}:7:no")]
    assert (await fresh_store.get_ticket_followup(7)).asked_at is not None


async def test_the_question_is_recorded_with_the_button_gate(fresh_store):
    app, _ = await _setup(fresh_store, autofix=True)
    app.bot.send_message.return_value = SimpleNamespace(
        message_id=55, chat_id=REPORTER)
    await run_ticket_followups(app, _day(3))
    entries = app.bot_data["btn_msgs"][REPORTER]
    assert [(e["chat_id"], e["message_id"]) for e in entries] == [(REPORTER, 55)]


async def test_a_fix_still_pending_at_day_3_is_not_asked_until_it_ends(
        fresh_store):
    app, _ = await _setup(fresh_store, autofix=True)
    first = await _pending_fix(fresh_store)
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []
    # The first Fix ends but the bot's own retry (a new row) now runs.
    retry = await _pending_fix(fresh_store)
    await fresh_store.mark_autofix_status(first, "complete")
    await run_ticket_followups(app, _day(4))
    assert _sent(app) == []
    await fresh_store.mark_autofix_status(retry, "complete")
    await run_ticket_followups(app, _day(4, hours=1))
    assert len(_sent(app)) == 1


async def test_a_timed_out_fix_counts_as_ended(fresh_store):
    app, _ = await _setup(fresh_store, autofix=True)
    fix = await _pending_fix(fresh_store)
    await fresh_store.mark_autofix_status(fix, "timeout")
    await run_ticket_followups(app, _day(3))
    assert len(_sent(app)) == 1


async def test_an_answered_ticket_is_never_asked_or_closed(fresh_store):
    app, seerr = await _setup(fresh_store, autofix=True)
    await fresh_store.mark_ticket_followup_answered(7)
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(9))
    assert _sent(app) == []
    seerr.resolve_issue.assert_not_awaited()


async def test_a_ticket_closed_in_seerr_at_fire_time_is_skipped_and_marked(
        fresh_store):
    app, _ = await _setup(fresh_store, autofix=True, issue=_issue(status=2))
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []
    assert (await fresh_store.get_ticket_followup(7)).closed is True


async def test_a_seerr_failure_asks_nothing_and_retries_next_tick(fresh_store):
    app, seerr = await _setup(fresh_store, autofix=True)
    seerr.get_issue.side_effect = TransientAPIError("down", service="Seerr")
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []
    seerr.get_issue.side_effect = None
    seerr.get_issue.return_value = _issue()
    await run_ticket_followups(app, _day(3, hours=1))
    assert len(_sent(app)) == 1


async def test_followups_off_skips_the_autofix_branch_too(fresh_store):
    app, _ = await _setup(fresh_store, autofix=True, enabled=False)
    await run_ticket_followups(app, _day(9))
    assert _sent(app) == []


# --- a Ticket filed in a group ---------------------------------------------------

GROUP = -100123


async def test_a_ticket_filed_in_a_group_asks_the_reporter_in_private(
        fresh_store):
    app, _ = await _setup(fresh_store, autofix=True, chat_id=GROUP)
    app.bot.send_message.return_value = SimpleNamespace(
        message_id=55, chat_id=REPORTER)
    await run_ticket_followups(app, _day(3))
    sent = _sent(app)
    assert [c["chat_id"] for c in sent] == [REPORTER]
    assert "Is <b>Movie (2026)</b> working now?" in sent[0]["text"]
    assert [e["chat_id"] for e in app.bot_data["btn_msgs"][REPORTER]] == [
        REPORTER]


async def test_a_ticket_filed_in_a_group_closes_with_the_notice_in_private(
        fresh_store):
    app, seerr = await _setup(fresh_store, autofix=True, chat_id=GROUP)
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(7))
    seerr.resolve_issue.assert_awaited_once_with(7, as_plex_token=None)
    sent = _sent(app)
    assert [c["chat_id"] for c in sent] == [REPORTER, REPORTER]
    assert "closed ticket #7" in sent[-1]["text"]


@pytest.mark.parametrize("day", [3, 7])
async def test_a_failed_private_send_is_not_retried_and_never_goes_to_the_group(
        fresh_store, day, caplog):
    app, _ = await _setup(fresh_store, autofix=True, chat_id=GROUP)
    if day == 7:
        await run_ticket_followups(app, _day(3))
        app.bot.send_message.reset_mock()
    app.bot.send_message.side_effect = RuntimeError("blocked")
    await run_ticket_followups(app, _day(day))
    await run_ticket_followups(app, _day(day, hours=2))
    assert [c["chat_id"] for c in _sent(app)] == [REPORTER]
    assert "(not retried)" in caplog.text


async def test_yes_from_the_private_chat_closes_a_ticket_filed_in_a_group(
        fresh_store):
    ctx = await _ctx(fresh_store, chat_id=GROUP)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:yes")
    await followup_answer(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_awaited_once_with(
        7, as_plex_token="plex-abc")
    assert (await fresh_store.get_ticket_followup(7)).closed is True


async def test_still_broken_from_the_private_chat_works_for_a_group_ticket(
        fresh_store):
    ctx = await _ctx(fresh_store, chat_id=GROUP)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:no")
    await followup_answer(upd, ctx)
    assert ctx.bot.send_message.await_args.kwargs["chat_id"] == ADMIN
    offer = upd.callback_query.edits[-1]
    assert [b.callback_data for row in offer["reply_markup"].inline_keyboard
            for b in row] == [f"{RESOLVE}:7:no", f"{RESOLVE}:7:skip"]
    assert (await fresh_store.get_ticket_followup(7)).answered is True


# --- the no-reply close ------------------------------------------------------


async def test_no_answer_by_day_7_closes_with_a_note_and_tells_the_reporter_once(
        fresh_store):
    app, seerr = await _setup(fresh_store, autofix=True)
    await run_ticket_followups(app, _day(3))          # the question
    await run_ticket_followups(app, _day(6))          # too early to close
    seerr.resolve_issue.assert_not_awaited()
    await run_ticket_followups(app, _day(7))
    seerr.add_issue_comment.assert_awaited_once()
    note = seerr.add_issue_comment.await_args
    assert note.args[0] == 7 and "no reply" in note.args[1]
    assert note.kwargs["as_plex_token"] is None
    seerr.resolve_issue.assert_awaited_once_with(7, as_plex_token=None)
    closing = _sent(app)[-1]
    assert closing["chat_id"] == REPORTER
    assert "closed ticket #7" in closing["text"] and "/issue" in closing["text"]
    row = await fresh_store.get_ticket_followup(7)
    assert row.closed is True and row.auto_closed_at is not None
    sent_so_far = len(_sent(app))
    await run_ticket_followups(app, _day(8))
    await run_ticket_followups(app, _day(20))
    assert len(_sent(app)) == sent_so_far
    seerr.resolve_issue.assert_awaited_once()


async def test_a_reporter_asked_late_has_the_gap_to_answer_before_the_close(
        fresh_store):
    """The fix ran until day 6: asked then, and not closed before day 10 (the
    4 days between the two ages after the question)."""
    app, seerr = await _setup(fresh_store, autofix=True)
    fix = await _pending_fix(fresh_store)
    await run_ticket_followups(app, _day(6))
    await fresh_store.mark_autofix_status(fix, "complete")
    await run_ticket_followups(app, _day(6, hours=1))
    assert len(_sent(app)) == 1
    await run_ticket_followups(app, _day(9))
    seerr.resolve_issue.assert_not_awaited()
    await run_ticket_followups(app, _day(10, hours=2))
    seerr.resolve_issue.assert_awaited_once()


async def test_a_failed_close_is_tried_again_and_tells_the_reporter_once(
        fresh_store):
    app, seerr = await _setup(fresh_store, autofix=True)
    await run_ticket_followups(app, _day(3))
    seerr.resolve_issue.side_effect = TransientAPIError("down", service="Seerr")
    await run_ticket_followups(app, _day(7))
    assert len(_sent(app)) == 1                        # just the question
    assert (await fresh_store.get_ticket_followup(7)).auto_closed_at is None
    seerr.resolve_issue.side_effect = None
    await run_ticket_followups(app, _day(7, hours=1))
    assert len(_sent(app)) == 2
    assert "closed ticket #7" in _sent(app)[-1]["text"]


async def test_the_close_is_skipped_when_the_reporter_answered_meanwhile(
        fresh_store):
    app, seerr = await _setup(fresh_store, autofix=True)
    await run_ticket_followups(app, _day(3))
    real_get = fresh_store.get_ticket_followup

    async def answered_in_between(ticket_id):
        await fresh_store.mark_ticket_followup_answered(ticket_id)
        return await real_get(ticket_id)
    fresh_store.get_ticket_followup = answered_in_between
    await run_ticket_followups(app, _day(7))
    seerr.resolve_issue.assert_not_awaited()


@pytest.mark.parametrize("auto_closed, reporter_told", [(True, False),
                                                        (False, True)])
async def test_the_resolved_webhook_skips_the_reporter_dm_only_after_an_auto_close(
        fresh_store, auto_closed, reporter_told):
    await fresh_store.add_ticket_followup(
        ticket_id=7, user_id=REPORTER, chat_id=REPORTER, label="Movie (2026)",
        filed_at="2030-06-01 12:00:00", autofix_ran=True, pending_id=3)
    if auto_closed:
        await fresh_store.claim_ticket_followup_step(7, "auto_closed", "x")
    ctx = make_ctx(admin_id=ADMIN)
    store = ctx.bot_data["store"]
    store.mark_ticket_followup_closed = fresh_store.mark_ticket_followup_closed
    store.get_ticket_followup = fresh_store.get_ticket_followup
    store.find_by_plex_username = AsyncMock(
        return_value=make_link(telegram_id=REPORTER))
    await handle_seerr_resolved(
        ctx.application,
        {"issue": {"issue_id": 7, "reportedBy_username": "user1plex"},
         "media": {}})
    chats = [c.kwargs["chat_id"] for c in ctx.bot.send_message.await_args_list]
    assert (REPORTER in chats) is reporter_told
    assert ADMIN in chats


# --- the buttons -------------------------------------------------------------


def _tap(data, user_id=REPORTER, markup=True):
    upd = make_update(callback_data=data, user_id=user_id, chat_id=user_id)
    if markup:
        upd.callback_query.message.reply_markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("Yes", callback_data=f"{FOLLOWUP_ANSWER}:7:yes"),
            InlineKeyboardButton("No", callback_data=f"{FOLLOWUP_ANSWER}:7:no"),
        ]])
    return upd


async def _ctx(store, user_id=REPORTER, chat_id=None):
    await store.add_ticket_followup(
        ticket_id=7, user_id=user_id, chat_id=chat_id or user_id,
        label="Movie (2026)",
        filed_at="2030-06-01 12:00:00", autofix_ran=True, pending_id=3)
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=user_id))
    ctx.bot_data["store"].mark_ticket_followup_answered = (
        store.mark_ticket_followup_answered)
    ctx.bot_data["store"].clear_ticket_followup_answered = (
        store.clear_ticket_followup_answered)
    ctx.bot_data["store"].mark_ticket_followup_closed = (
        store.mark_ticket_followup_closed)
    ctx.bot_data["store"].get_ticket_followup = store.get_ticket_followup
    ctx.bot_data["seerr"].get_issue.return_value = _issue()
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    return ctx


async def test_yes_closes_the_ticket_and_marks_the_record_closed(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:yes")
    await followup_answer(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_awaited_once_with(
        7, as_plex_token="plex-abc")
    assert "closed" in upd.callback_query.edits[-1]["text"]
    row = await fresh_store.get_ticket_followup(7)
    assert row.closed is True and row.answered is True


async def test_yes_from_an_unlinked_reporter_does_not_fall_back_to_the_admin_key(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["store"].get = AsyncMock(return_value=None)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:yes")
    await followup_answer(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_awaited()
    assert "/link" in upd.callback_query.edits[-1]["text"]
    assert (await fresh_store.get_ticket_followup(7)).closed is False


async def test_still_broken_tells_the_admin_and_offers_the_comment_step(
        fresh_store):
    ctx = await _ctx(fresh_store)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:no")
    await followup_answer(upd, ctx)
    dm = ctx.bot.send_message.await_args.kwargs
    assert dm["chat_id"] == ADMIN
    assert "#7" in dm["text"] and "Movie (2026)" in dm["text"]
    assert "no sound after 10 minutes" in dm["text"]
    assert [b.callback_data for row in dm["reply_markup"].inline_keyboard
            for b in row] == [f"{TK_OPEN}:7", f"{TK_FIX}:7"]
    offer = upd.callback_query.edits[-1]
    assert [b.callback_data for row in offer["reply_markup"].inline_keyboard
            for b in row] == [f"{RESOLVE}:7:no", f"{RESOLVE}:7:skip"]
    row = await fresh_store.get_ticket_followup(7)
    assert row.answered is True and row.closed is False
    ctx.bot_data["seerr"].resolve_issue.assert_not_awaited()


async def test_the_admins_own_still_broken_sends_no_dm(fresh_store):
    ctx = await _ctx(fresh_store, user_id=ADMIN)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:no", user_id=ADMIN)
    await followup_answer(upd, ctx)
    ctx.bot.send_message.assert_not_awaited()
    assert upd.callback_query.edits[-1]["reply_markup"] is not None
    assert (await fresh_store.get_ticket_followup(7)).answered is True


async def test_a_failed_admin_dm_still_offers_the_comment_step(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot.send_message = AsyncMock(side_effect=RuntimeError("blocked"))
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:no")
    await followup_answer(upd, ctx)
    assert upd.callback_query.edits[-1]["reply_markup"] is not None


async def test_a_tap_from_a_message_without_the_button_does_nothing(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:yes", markup=False)
    await followup_answer(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_awaited()
    assert upd.callback_query.edits == []


async def test_a_tap_by_someone_else_does_nothing(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = _tap(f"{FOLLOWUP_ANSWER}:7:yes", user_id=555)
    await followup_answer(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_awaited()
    assert (await fresh_store.get_ticket_followup(7)).closed is False


# --- the completion message's buttons ----------------------------------------


@pytest.mark.parametrize("choice", ["yes", "skip"])
async def test_answering_the_completion_message_marks_it_answered_and_nothing_follows(
        fresh_store, choice):
    ctx = await _ctx(fresh_store)
    upd = make_update(callback_data=f"{RESOLVE}:7:{choice}", user_id=REPORTER)
    await resolve_start(upd, ctx)
    assert (await fresh_store.get_ticket_followup(7)).answered is True
    app, _ = await _setup(fresh_store, autofix=True)   # the same row
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(9))
    assert _sent(app) == []


async def test_a_failed_login_check_leaves_the_completion_message_unanswered(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["store"].get = AsyncMock(return_value=None)
    upd = make_update(callback_data=f"{RESOLVE}:7:no", user_id=REPORTER)
    await resolve_start(upd, ctx)
    assert (await fresh_store.get_ticket_followup(7)).answered is False


async def test_a_failed_close_does_not_mark_the_record_closed(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].resolve_issue.side_effect = RuntimeError("boom")
    upd = make_update(callback_data=f"{RESOLVE}:7:yes", user_id=REPORTER)
    await resolve_start(upd, ctx)
    row = await fresh_store.get_ticket_followup(7)
    assert row.closed is False and row.answered is False


# --- the bot's own closes mark the record closed -----------------------------


async def test_the_admins_direct_close_marks_the_record_closed(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = make_update(callback_data="tkcd:7", user_id=ADMIN)
    await tk_close_direct(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_awaited_once()
    assert (await fresh_store.get_ticket_followup(7)).closed is True


async def test_a_resumed_close_after_relink_marks_the_record_closed(fresh_store):
    ctx = await _ctx(fresh_store)
    upd = make_update(user_id=REPORTER, text="x")
    await _resume_resolve_close(upd, ctx, {"ticket_id": 7})
    assert (await fresh_store.get_ticket_followup(7)).closed is True


# --- reopen ------------------------------------------------------------------


async def test_a_reopened_ticket_opens_the_record_again_and_sends_nothing(
        fresh_store):
    app, _ = await _setup(fresh_store, autofix=True)
    await fresh_store.mark_ticket_followup_closed(7)
    await handle_seerr_reopened(app, {"issue": {"issue_id": 7}})
    assert (await fresh_store.get_ticket_followup(7)).closed is False
    assert _sent(app) == []
    await run_ticket_followups(app, _day(3))
    assert len(_sent(app)) == 1


async def test_a_reopen_with_no_ticket_id_is_dropped(fresh_store):
    app, _ = await _setup(fresh_store, autofix=True)
    await handle_seerr_reopened(app, {"issue": {}})


# --- the prefix --------------------------------------------------------------


def test_the_followup_prefix_is_registered_with_the_gate_and_the_app():
    assert FOLLOWUP_ANSWER in _GATE_EXEMPT_PREFIXES
    import inspect
    assert "followup_answer" in inspect.getsource(bot_app._build_app)
    assert FOLLOWUP_ASKED == "asked"


# --- the no-reply note ---------------------------------------------------------


@pytest.mark.parametrize("auto_closed, announced", [(True, False), (False, True)])
async def test_the_no_reply_note_is_not_announced_to_the_reporter(
        fresh_store, auto_closed, announced):
    from store import AUTO_CLOSE_NOTE_PREFIX
    from bot.webhook_handlers import handle_seerr_comment
    await fresh_store.add_ticket_followup(
        ticket_id=7, user_id=REPORTER, chat_id=REPORTER, label="Movie (2026)",
        filed_at="2030-06-01 12:00:00", autofix_ran=True, pending_id=3)
    if auto_closed:
        await fresh_store.claim_ticket_followup_step(7, "auto_closed", "x")
    ctx = make_ctx(admin_id=ADMIN)
    store = ctx.bot_data["store"]
    store.get_ticket_followup = fresh_store.get_ticket_followup
    store.get = AsyncMock(return_value=make_link(
        telegram_id=ADMIN, plex_username="adminplex"))
    store.find_by_plex_username = AsyncMock(
        return_value=make_link(telegram_id=REPORTER))
    await handle_seerr_comment(ctx.application, {
        "issue": {"issue_id": 7, "reportedBy_username": "user1plex"},
        "comment": {"commentedBy_username": "adminplex",
                    "comment_message": f"{AUTO_CLOSE_NOTE_PREFIX} from the "
                                       "reporter after 7 days."},
        "media": {}})
    chats = [c.kwargs["chat_id"] for c in ctx.bot.send_message.await_args_list]
    assert (REPORTER in chats) is announced


# --- only the Reporter's own tap marks the record answered -------------------


async def _answered(store):
    return (await store.get_ticket_followup(7)).answered


async def test_the_admins_add_a_note_on_the_reporters_ticket_leaves_the_record_unanswered(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["seerr"].get_issue.return_value = _issue()
    upd = make_update(callback_data=f"{RESOLVE}:7:no", user_id=ADMIN)
    await resolve_start(upd, ctx)
    assert ctx.user_data["awaiting_comment_for"] == 7
    assert await _answered(fresh_store) is False


async def test_the_admins_no_leave_it_on_the_reporters_ticket_leaves_the_record_unanswered(
        fresh_store):
    ctx = await _ctx(fresh_store)
    upd = make_update(callback_data=f"{RESOLVE}:7:skip", user_id=ADMIN)
    await resolve_start(upd, ctx)
    assert "leaving the ticket open" in upd.callback_query.edits[-1]["text"]
    assert await _answered(fresh_store) is False


async def test_the_admins_close_of_the_reporters_ticket_closes_the_record_but_does_not_answer_it(
        fresh_store):
    ctx = await _ctx(fresh_store)
    upd = make_update(callback_data=f"{RESOLVE}:7:yes", user_id=ADMIN)
    await resolve_start(upd, ctx)
    row = await fresh_store.get_ticket_followup(7)
    assert row.closed is True and row.answered is False


async def test_a_forged_skip_from_a_linked_stranger_leaves_the_record_unanswered(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["store"].get = AsyncMock(
        return_value=make_link(telegram_id=77))
    upd = make_update(callback_data=f"{RESOLVE}:7:skip", user_id=77)
    await resolve_start(upd, ctx)
    assert await _answered(fresh_store) is False


async def test_a_forged_skip_from_an_unlinked_stranger_is_refused_and_leaves_the_record_unanswered(
        fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["store"].get = AsyncMock(return_value=None)
    upd = make_update(callback_data=f"{RESOLVE}:7:skip", user_id=77)
    await resolve_start(upd, ctx)
    assert "/link" in upd.callback_query.edits[-1]["text"]
    assert await _answered(fresh_store) is False


async def test_a_no_from_a_stranger_leaves_the_record_unanswered(fresh_store):
    ctx = await _ctx(fresh_store)
    ctx.bot_data["store"].get = AsyncMock(
        return_value=make_link(telegram_id=77))
    upd = make_update(callback_data=f"{RESOLVE}:7:no", user_id=77)
    await resolve_start(upd, ctx)
    assert await _answered(fresh_store) is False


async def test_tapping_add_a_comment_marks_it_answered_at_the_tap(fresh_store):
    ctx = await _ctx(fresh_store)
    await resolve_start(
        make_update(callback_data=f"{RESOLVE}:7:no", user_id=REPORTER), ctx)
    assert await _answered(fresh_store) is True


async def test_cancel_after_the_tap_takes_the_answered_mark_back(fresh_store):
    ctx = await _ctx(fresh_store)
    await resolve_start(
        make_update(callback_data=f"{RESOLVE}:7:no", user_id=REPORTER), ctx)
    await resolve_cancel(make_update(text="/cancel", user_id=REPORTER), ctx)
    assert await _answered(fresh_store) is False


async def test_cancel_leaves_a_mark_that_was_there_before_the_tap(fresh_store):
    ctx = await _ctx(fresh_store)
    await fresh_store.mark_ticket_followup_answered(7)
    await resolve_start(
        make_update(callback_data=f"{RESOLVE}:7:no", user_id=REPORTER), ctx)
    await resolve_cancel(make_update(text="/cancel", user_id=REPORTER), ctx)
    assert await _answered(fresh_store) is True


async def test_a_prompt_timeout_keeps_the_answered_mark(fresh_store):
    ctx = await _ctx(fresh_store)
    await resolve_start(
        make_update(callback_data=f"{RESOLVE}:7:no", user_id=REPORTER), ctx)
    await _resolve_timeout(make_update(text="x", user_id=REPORTER), ctx)
    assert await _answered(fresh_store) is True


async def test_a_sent_comment_keeps_the_mark_and_a_later_cancel_takes_nothing(
        fresh_store):
    ctx = await _ctx(fresh_store)
    await resolve_start(
        make_update(callback_data=f"{RESOLVE}:7:no", user_id=REPORTER), ctx)
    await resolve_comment(make_update(text="still broken", user_id=REPORTER),
                          ctx)
    await resolve_cancel(make_update(text="/cancel", user_id=REPORTER), ctx)
    assert await _answered(fresh_store) is True


@pytest.mark.parametrize("choice", ["skip", "yes"])
async def test_the_admin_who_filed_the_ticket_answers_it_with_their_own_taps(
        fresh_store, choice):
    ctx = await _ctx(fresh_store, user_id=ADMIN)
    upd = make_update(callback_data=f"{RESOLVE}:7:{choice}", user_id=ADMIN)
    await resolve_start(upd, ctx)
    assert await _answered(fresh_store) is True


async def test_the_reporters_still_broken_follow_up_taps_still_mark_the_record(
        fresh_store):
    ctx = await _ctx(fresh_store)
    await followup_answer(_tap(f"{FOLLOWUP_ANSWER}:7:no"), ctx)
    assert await _answered(fresh_store) is True


async def test_a_resumed_close_by_the_admin_does_not_answer_the_reporters_record(
        fresh_store):
    ctx = await _ctx(fresh_store)
    upd = make_update(user_id=ADMIN, text="x")
    await _resume_resolve_close(upd, ctx, {"ticket_id": 7})
    row = await fresh_store.get_ticket_followup(7)
    assert row.closed is True and row.answered is False
