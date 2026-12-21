"""#165: the Reporter closes their own Ticket. The Close on their Ticket card
and in the reminder and comment DMs (tkrc), its confirm, who may use it, the
completion DM's buttons outliving the button gate, and /cancel after a mistaken
"No, add a comment"."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationHandlerStop, ConversationHandler

from bot import callback_prefixes as cp
from bot.resolve_flow import (resolve_cancel, resolve_comment, resolve_start,
                              tk_reporter_close)
from bot.shared import (AWAIT_COMMENT, BTN_HISTORY_MAX, global_btn_gate,
                        record_btn, ticket_detail_kb)
from bot.tickets import _build_ticket_detail, tk_open
from bot.webhook_handlers import handle_seerr_comment
from seerr import ISSUE_STATUS_RESOLVED
from tests._handler_harness import make_ctx, make_link, make_update

REPORTER = 42
ADMIN = 999
STRANGER = 77
REPORTER_SEERR = 7        # make_link's default seerr_id
OTHER_SEERR = 8


def _issue(*, created_by_id=REPORTER_SEERR, status=1):
    return SimpleNamespace(
        created_by_id=created_by_id, status=status, created_by="Rep",
        issue_type=2, created_at="", description="", comments=[],
        media_type=None, tmdb_id=None, problem_season=None,
        problem_episode=None)


def _ctx(*, user=REPORTER, link="own", issue=None, followup_user=REPORTER):
    if link == "own":
        link = make_link(telegram_id=user, seerr_id=REPORTER_SEERR)
    ctx = make_ctx(admin_id=ADMIN, link=link)
    ctx.bot_data["seerr"].get_issue.return_value = issue or _issue()
    ctx.bot_data["store"].get_ticket_followup.return_value = SimpleNamespace(
        user_id=followup_user)
    return ctx


def _tap(data, user=REPORTER):
    return make_update(callback_data=data, user_id=user)


def _texts(upd):
    return [e["text"] for e in upd.callback_query.edits]


def _cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


# --- the Reporter's Close and its confirm -------------------------------------

async def test_close_asks_to_confirm_and_closes_nothing():
    upd, ctx = _tap("tkrc:5"), _ctx()
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    edit = upd.callback_query.edits[-1]
    assert edit["text"] == "Close ticket #5?"
    assert _cbs(edit["reply_markup"]) == ["tkrc:5:yes", "tkrc:5:no"]


async def test_confirm_closes_with_their_own_token_and_marks_the_followup():
    upd, ctx = _tap("tkrc:5:yes"), _ctx()
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_awaited_once_with(
        5, as_plex_token="plex-abc")
    store = ctx.bot_data["store"]
    store.mark_ticket_followup_closed.assert_awaited_once_with(5)
    store.mark_ticket_followup_answered.assert_awaited_once_with(5)
    assert "closed" in _texts(upd)[-1]


async def test_keep_it_open_closes_nothing():
    upd, ctx = _tap("tkrc:5:no"), _ctx()
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    assert "stays open" in _texts(upd)[-1]
    markup = upd.callback_query.edits[-1]["reply_markup"]
    assert _cbs(markup) == ["tkopen:5"]
    assert markup.inline_keyboard[0][0].text == "⬅️ Ticket"


@pytest.mark.parametrize("data", ["tkrc:5", "tkrc:5:yes", "tkrc:5:no"])
async def test_a_linked_user_who_did_not_file_it_is_refused(data):
    upd = _tap(data, user=STRANGER)
    ctx = _ctx(user=STRANGER, issue=_issue(created_by_id=OTHER_SEERR))
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    ctx.bot_data["store"].mark_ticket_followup_closed.assert_not_called()
    assert "Only the person who filed ticket #5" in _texts(upd)[-1]
    assert upd.callback_query.edits[-1].get("reply_markup") is None


async def test_a_ticket_whose_creator_cannot_be_told_is_refused():
    upd = _tap("tkrc:5:yes")
    ctx = _ctx(issue=_issue(created_by_id=None))
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()


async def test_an_unlinked_user_is_told_to_link_and_nothing_closes():
    upd, ctx = _tap("tkrc:5:yes", user=STRANGER), _ctx(user=STRANGER, link=None)
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    assert "/link" in _texts(upd)[0]


async def test_the_admin_is_sent_to_their_own_close():
    upd = _tap("tkrc:5:yes", user=ADMIN)
    ctx = _ctx(user=ADMIN, link=None)
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    assert "Close button on the Ticket" in _texts(upd)[-1]


async def test_an_already_closed_ticket_is_told_so_and_not_closed_again():
    upd = _tap("tkrc:5:yes")
    ctx = _ctx(issue=_issue(status=ISSUE_STATUS_RESOLVED))
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    ctx.bot_data["store"].mark_ticket_followup_closed.assert_awaited_once_with(5)
    assert _texts(upd) == ["Ticket #5 is already closed."]
    assert _cbs(upd.callback_query.edits[-1]["reply_markup"]) == ["tkopen:5"]


async def test_a_ticket_that_cannot_be_read_is_not_closed():
    upd, ctx = _tap("tkrc:5:yes"), _ctx()
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("down")
    await tk_reporter_close(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()
    assert "Couldn't check ticket #5" in _texts(upd)[-1]
    assert _cbs(upd.callback_query.edits[-1]["reply_markup"]) == [
        "tkrc:5:yes", "tkopen:5"]


async def test_a_close_that_fails_offers_try_again_and_the_ticket():
    upd, ctx = _tap("tkrc:5:yes"), _ctx()
    ctx.bot_data["seerr"].resolve_issue.side_effect = RuntimeError("down")
    await tk_reporter_close(upd, ctx)
    assert "Couldn't close ticket #5" in _texts(upd)[-1]
    markup = upd.callback_query.edits[-1]["reply_markup"]
    assert _cbs(markup) == ["tkrc:5:yes", "tkopen:5"]
    assert markup.inline_keyboard[0][1].text == "⬅️ Ticket"


async def test_a_user_opens_their_own_ticket_from_a_dm_through_the_ticket_button():
    upd = _tap("tkopen:7")
    ctx = _ctx()
    await tk_open(upd, ctx)
    sent = upd.callback_query.message.reply_calls[-1]
    assert "tkrc:7" in _cbs(sent["reply_markup"])


# --- the Close on the card ----------------------------------------------------

def test_the_card_offers_the_reporter_close_only_to_the_reporter_on_an_open_ticket():
    assert "tkrc:7" in _cbs(ticket_detail_kb(7, False, reporter_close=True))
    assert "tkrc:7" not in _cbs(ticket_detail_kb(7, False))
    assert "tkrc:7" not in _cbs(ticket_detail_kb(7, False, True, True))
    assert "tkrc:7" not in _cbs(ticket_detail_kb(7, True, reporter_close=True))


async def test_the_ticket_view_has_close_for_who_filed_it_and_not_for_others():
    mine = await _build_ticket_detail(_ctx(), 7, False, "plex-abc", REPORTER)
    assert "tkrc:7" in _cbs(mine[1])
    theirs = await _build_ticket_detail(
        _ctx(issue=_issue(created_by_id=OTHER_SEERR)), 7, False, "plex-abc",
        REPORTER)
    assert "tkrc:7" not in _cbs(theirs[1])
    closed = await _build_ticket_detail(
        _ctx(issue=_issue(status=ISSUE_STATUS_RESOLVED)), 7, False, "plex-abc",
        REPORTER)
    assert "tkrc:7" not in _cbs(closed[1])


async def test_a_store_failure_while_deciding_on_close_leaves_the_button_out():
    ctx = _ctx()
    ctx.bot_data["store"].get.side_effect = RuntimeError("db")
    text, kb = await _build_ticket_detail(ctx, 7, False, "plex-abc", REPORTER)
    assert "Couldn't load" not in text
    assert kb is not None and "tkrc:7" not in _cbs(kb)
    assert "tkr:7" in _cbs(kb)


async def test_the_admins_view_keeps_the_admin_close_only():
    ctx = _ctx(user=ADMIN, link=None)
    kb = (await _build_ticket_detail(ctx, 7, True, None, ADMIN))[1]
    assert "tkc:7" in _cbs(kb) and "tkrc:7" not in _cbs(kb)


# --- the comment DM -------------------------------------------------------------

def _comment_app(*, status="OPEN", reporter_tid=REPORTER):
    app = make_ctx(admin_id=ADMIN).application
    admin = make_link(telegram_id=ADMIN, plex_username="adminplex")
    reporter = make_link(telegram_id=reporter_tid, plex_username="rep")
    app.bot_data["store"].get = AsyncMock(return_value=admin)
    app.bot_data["store"].find_by_plex_username = AsyncMock(
        return_value=reporter)
    payload = {"notification_type": "ISSUE_COMMENT",
               "issue": {"issue_id": 42, "reportedBy_username": "rep",
                         "issue_status": status},
               "comment": {"commentedBy_username": "third",
                           "comment_message": "any news?"},
               "media": {}}
    return app, payload


def _dm_buttons(app, chat_id):
    for c in app.bot.send_message.call_args_list:
        if c.kwargs["chat_id"] == chat_id:
            return _cbs(c.kwargs["reply_markup"])
    raise AssertionError("no DM to that chat")


async def test_the_comment_dm_to_the_reporter_has_close_and_the_admins_does_not():
    app, payload = _comment_app()
    await handle_seerr_comment(app, payload)
    assert _dm_buttons(app, REPORTER) == ["tkr:42", "tkrc:42", "tkopen:42"]
    assert _dm_buttons(app, ADMIN) == ["tkr:42", "tkopen:42"]


async def test_the_comment_dm_on_a_closed_ticket_has_no_close():
    app, payload = _comment_app(status="RESOLVED")
    await handle_seerr_comment(app, payload)
    assert _dm_buttons(app, REPORTER) == ["tkopen:42"]


async def test_a_reporter_who_is_the_admin_gets_no_reporter_close():
    app, payload = _comment_app(reporter_tid=ADMIN)
    await handle_seerr_comment(app, payload)
    assert _dm_buttons(app, ADMIN) == ["tkr:42", "tkopen:42"]


# --- the button gate -----------------------------------------------------------

class _GateCtx:
    def __init__(self, app):
        self.application = app


def _gate_update(user, data, *, age=timedelta(days=3), group=False,
                 replied_to=None):
    msg = SimpleNamespace(
        message_id=2000, chat_id=-100 if group else 100,
        date=datetime.now(timezone.utc) - age,
        chat=SimpleNamespace(type="supergroup" if group else "private"),
        reply_to_message=(SimpleNamespace(
            from_user=SimpleNamespace(id=replied_to, is_bot=False))
            if replied_to else None))
    q = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=user),
                        data=data, answers=[], edits=[])

    async def _answer(text="", show_alert=False):
        q.answers.append(text)

    async def _edit(reply_markup=None):
        q.edits.append(reply_markup)

    q.answer, q.edit_message_reply_markup = _answer, _edit
    return SimpleNamespace(callback_query=q)


@pytest.mark.parametrize("data", ["resolve:5:yes", "resolve:5:no",
                                  "resolve:5:skip", "tkrc:5", "tkrc:5:yes"])
async def test_the_close_buttons_pass_the_gate_on_an_old_buried_message(data):
    app = SimpleNamespace(bot_data={})
    for i in range(BTN_HISTORY_MAX + 1):
        record_btn(app, REPORTER, SimpleNamespace(message_id=3000 + i,
                                                  chat_id=100))
    await global_btn_gate(_gate_update(REPORTER, data), _GateCtx(app))


@pytest.mark.parametrize("data", ["resolve:5:yes", "tkrc:5:yes"])
async def test_in_a_group_another_member_is_still_refused(data):
    upd = _gate_update(STRANGER, data, group=True, replied_to=REPORTER)
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _GateCtx(SimpleNamespace(bot_data={})))
    assert upd.callback_query.answers == ["This menu isn't yours."]


async def test_the_completion_yes_still_needs_the_taps_own_link():
    """Gate-exempt, so the handler is the check: an unlinked tapper closes
    nothing."""
    upd = _tap("resolve:5:yes", user=STRANGER)
    ctx = _ctx(user=STRANGER, link=None)
    await resolve_start(upd, ctx)
    ctx.bot_data["seerr"].resolve_issue.assert_not_called()


# --- /cancel after a mistaken "No, add a comment" -------------------------------

def _completion_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes, close it", callback_data="resolve:5:yes"),
         InlineKeyboardButton("💬 No, add a comment",
                              callback_data="resolve:5:no")],
        [InlineKeyboardButton("🙋 Ask the Admin", callback_data="askadm:5")]])


async def _tap_no(user=REPORTER, ctx=None):
    upd = _tap("resolve:5:no", user=user)
    upd.callback_query.message.reply_markup = _completion_markup()
    ctx = ctx or _ctx(user=user)
    state = await resolve_start(upd, ctx)
    assert state == AWAIT_COMMENT
    return ctx


async def test_cancel_gives_the_buttons_back():
    ctx = await _tap_no()
    upd = make_update(text="/cancel", user_id=REPORTER)
    assert await resolve_cancel(upd, ctx) == ConversationHandler.END
    sent = upd.effective_message.reply_calls[0]
    assert sent["text"] == "Cancelled."
    assert _cbs(sent["reply_markup"]) == [
        "resolve:5:yes", "resolve:5:no", "askadm:5"]


async def test_cancels_restored_buttons_are_recorded_for_the_gate():
    ctx = await _tap_no()
    upd = make_update(text="/cancel", user_id=REPORTER)
    await resolve_cancel(upd, ctx)
    entries = ctx.application.bot_data["btn_msgs"][REPORTER]
    assert len(entries) == 1


async def test_cancel_with_nothing_open_gives_no_buttons():
    upd = make_update(text="/cancel", user_id=REPORTER)
    await resolve_cancel(upd, _ctx())
    assert upd.effective_message.reply_calls[0].get("reply_markup") is None


async def test_tapping_add_a_comment_marks_the_followup_answered_for_the_reporter():
    ctx = await _tap_no()
    ctx.bot_data["store"].mark_ticket_followup_answered.assert_awaited_once_with(5)


async def test_sending_the_comment_marks_it_answered_for_the_reporter():
    ctx = await _tap_no()
    await resolve_comment(make_update(text="still no sound",
                                      user_id=REPORTER), ctx)
    ctx.bot_data["seerr"].add_issue_comment.assert_awaited_once()
    ctx.bot_data["store"].mark_ticket_followup_answered.assert_awaited_with(5)


async def test_an_admins_comment_does_not_mark_the_reporters_followup():
    ctx = _ctx(user=ADMIN, link=make_link(telegram_id=ADMIN, seerr_id=1))
    ctx.user_data.update({"awaiting_comment_for": 5,
                          "awaiting_comment_chat": 100})
    await resolve_comment(make_update(text="note", user_id=ADMIN), ctx)
    ctx.bot_data["seerr"].add_issue_comment.assert_awaited_once()
    ctx.bot_data["store"].mark_ticket_followup_answered.assert_not_called()
