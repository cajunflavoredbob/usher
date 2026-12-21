"""A Reply or Close from a new-Ticket DM, a comment DM or the Admin's new-Ticket
confirmation ends with the Ticket's buttons one tap away (#167)."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot import hub
from bot.callback_prefixes import (TICKETS_LIST, TK_BACK_DM, TK_BACK_HUB,
                                   TK_OPEN)
from bot.shared import new_ticket_dm_kb
from bot.tickets import (_card_origin, apply_fix, tk_back, tk_close_direct,
                         tk_close_menu, tk_close_with_comment_start, tk_fix,
                         tk_reply_cancel, tk_reply_retry, tk_reply_start,
                         tk_reply_text, tk_reply_timeout)
from bot.tickets_hub import TICKETS_HUB
from fix_result import FixResult
from seerr import IssueListItem
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN_ID = 999
USER_ID = 42
HUB_ROW = ("⬅️ Tickets", f"{hub.HUB_OPEN}:tickets")
DM_BACK = ("⬅️ Ticket", f"{TK_BACK_DM}:5")
HUB_BACK = ("⬅️ Ticket", f"{TK_BACK_HUB}:5")
HISTORY = ("📜 History", f"{TK_OPEN}:5")
ADMIN_ROW = [("💬 Reply", "tkr:5"), ("🔧 Fix", "tkf:5"), ("✅ Close", "tkc:5")]


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


def _ticket(**kwargs) -> IssueListItem:
    defaults = dict(
        id=5, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=12345, media_type="movie", problem_season=None,
        problem_episode=None, created_by="someone")
    defaults.update(kwargs)
    return IssueListItem(**defaults)


def _admin_ctx():
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["seerr"].get_issue.return_value = _ticket()
    return ctx


def _on(upd, markup):
    upd.callback_query.message.reply_markup = markup
    return upd


def _kb(*buttons):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(t, callback_data=d) for t, d in buttons]])


def _dm(upd):
    """The tapped message is the Admin's new-Ticket DM."""
    return _on(upd, new_ticket_dm_kb(5))


def _confirmation(upd):
    """The tapped message is the Admin's new-Ticket confirmation."""
    rows = [list(r) for r in _kb(*ADMIN_ROW).inline_keyboard]
    rows += hub.end_markup(TICKETS_HUB).inline_keyboard
    return _on(upd, InlineKeyboardMarkup(rows))


def _comment_dm(upd):
    """The tapped message is a User's "New comment" DM."""
    return _on(upd, _kb(("💬 Reply", "tkr:5"), HISTORY))


def _submenu(upd, prefix):
    return _on(upd, _kb(("⬅️ Back", f"{prefix}:5")))


async def _reply(ctx, card, text="on it", data="tkr:5", user_id=ADMIN_ID):
    start = tk_reply_start if data.startswith("tkr:") else tk_close_with_comment_start
    await start(card(make_update(callback_data=data, user_id=user_id)), ctx)
    upd = make_update(text=text, user_id=user_id)
    await tk_reply_text(upd, ctx)
    return upd.effective_message.reply_calls[-1]


def test_origin_is_read_from_the_card():
    assert _card_origin(_dm(make_update(callback_data="x")).callback_query.message) == "dm"
    assert _card_origin(_confirmation(make_update(callback_data="x")).callback_query.message) == "hub"
    assert _card_origin(_submenu(make_update(callback_data="x"), TK_BACK_HUB).callback_query.message) == "hub"
    list_card = _on(make_update(callback_data="x"), _kb(("⬅️ Tickets", TICKETS_LIST)))
    assert _card_origin(list_card.callback_query.message) != "hub"


async def test_reply_from_the_new_ticket_dm_ends_with_ticket_back():
    reply = await _reply(_admin_ctx(), _dm)
    assert reply["text"] == "💬 Replied to ticket #5."
    assert _flat(reply["reply_markup"]) == [DM_BACK]


async def test_reply_from_the_confirmation_ends_with_hub_ticket_back():
    reply = await _reply(_admin_ctx(), _confirmation)
    assert _flat(reply["reply_markup"]) == [HUB_BACK]


async def test_close_with_comment_from_the_dm_ends_with_ticket_back():
    reply = await _reply(_admin_ctx(), lambda u: _submenu(u, TK_BACK_DM),
                         data="tkcc:5")
    assert reply["text"] == "💬 Replied and ✅ closed ticket #5."
    assert _flat(reply["reply_markup"]) == [DM_BACK]


async def test_cancel_after_close_comment_keeps_a_way_back():
    ctx = _admin_ctx()
    await tk_close_with_comment_start(
        _submenu(make_update(callback_data="tkcc:5", user_id=ADMIN_ID),
                 TK_BACK_HUB), ctx)
    upd = make_update(text="/cancel", user_id=ADMIN_ID)
    await tk_reply_cancel(upd, ctx)
    assert _flat(upd.effective_message.reply_calls[-1]["reply_markup"]) == [HUB_BACK]


async def test_timeout_from_the_dm_offers_try_again_and_ticket_back():
    ctx = _admin_ctx()
    await tk_reply_start(_dm(make_update(callback_data="tkr:5", user_id=ADMIN_ID)), ctx)
    await tk_reply_timeout(make_update(text="x", user_id=ADMIN_ID), ctx)
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert _flat(kb) == [("🔁 Try again", "tkr:5"), DM_BACK]


async def test_failed_reply_from_the_dm_keeps_the_text_for_try_again():
    ctx = _admin_ctx()
    seerr = ctx.bot_data["seerr"]
    seerr.add_issue_comment.side_effect = RuntimeError("boom")
    reply = await _reply(ctx, _dm, text="my words")
    assert reply["text"].startswith("Couldn't post comment on #5.")
    assert _flat(reply["reply_markup"]) == [("🔁 Try again", "tkrd:5"), DM_BACK]
    seerr.add_issue_comment.side_effect = None
    again = _on(make_update(callback_data="tkrd:5", user_id=ADMIN_ID),
                reply["reply_markup"])
    await tk_reply_retry(again, ctx)
    assert seerr.add_issue_comment.call_args.args[:2] == (5, "my words")
    done = again.effective_message.reply_calls[-1]
    assert done["text"] == "💬 Replied to ticket #5."
    assert _flat(done["reply_markup"]) == [DM_BACK]


async def test_try_again_after_a_failed_reply_keeps_close_with_comment():
    ctx = _admin_ctx()
    seerr = ctx.bot_data["seerr"]
    seerr.add_issue_comment.side_effect = RuntimeError("boom")
    reply = await _reply(ctx, lambda u: _submenu(u, TK_BACK_HUB), "bye",
                         data="tkcc:5")
    seerr.add_issue_comment.side_effect = None
    again = _on(make_update(callback_data="tkrd:5", user_id=ADMIN_ID),
                reply["reply_markup"])
    await tk_reply_retry(again, ctx)
    seerr.resolve_issue.assert_awaited_once()
    assert again.effective_message.reply_calls[-1]["text"] == (
        "💬 Replied and ✅ closed ticket #5.")


async def test_try_again_with_no_kept_text_says_so_and_goes_back():
    ctx = _admin_ctx()
    upd = _on(make_update(callback_data="tkrd:5", user_id=ADMIN_ID),
              _kb(("🔁 Try again", "tkrd:5"), DM_BACK))
    await tk_reply_retry(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("That reply is gone.")
    assert _flat(edit["reply_markup"]) == [DM_BACK]
    ctx.bot_data["seerr"].add_issue_comment.assert_not_awaited()


async def test_close_from_the_dm_ends_with_ticket_back():
    ctx = _admin_ctx()
    upd = _submenu(make_update(callback_data="tkcd:5", user_id=ADMIN_ID), TK_BACK_DM)
    await tk_close_direct(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == [DM_BACK]


async def test_close_with_seerr_down_offers_try_again_and_ticket_back():
    ctx = _admin_ctx()
    ctx.bot_data["seerr"].resolve_issue.side_effect = RuntimeError("boom")
    upd = _submenu(make_update(callback_data="tkcd:5", user_id=ADMIN_ID), TK_BACK_HUB)
    await tk_close_direct(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("Couldn't close #5.")
    assert _flat(edit["reply_markup"]) == [("🔁 Try again", "tkcd:5"), HUB_BACK]


async def test_close_menu_and_fix_menu_on_the_confirmation_back_to_it():
    ctx = _admin_ctx()
    for handler, data in ((tk_fix, "tkf:5"), (tk_close_menu, "tkc:5")):
        upd = _confirmation(make_update(callback_data=data, user_id=ADMIN_ID))
        await handler(upd, ctx)
        assert ("⬅️ Back", f"{TK_BACK_HUB}:5") in _flat(
            upd.callback_query.edits[-1]["reply_markup"])


async def test_back_on_the_confirmation_restores_buttons_and_hub_row():
    ctx = _admin_ctx()
    upd = _submenu(make_update(callback_data=f"{TK_BACK_HUB}:5", user_id=ADMIN_ID),
                   TK_BACK_HUB)
    await tk_back(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == ADMIN_ROW + [HUB_ROW]


async def test_fix_on_the_confirmation_keeps_the_hub_row():
    ctx = _admin_ctx()
    ctx.bot_data["radarr"].auto_fix.return_value = FixResult.success(
        "Deleted file and triggered re-search.", steps_done=["delete", "search"],
        poll_info={"movie_id": 555})
    upd = _submenu(make_update(callback_data="tkfd:5", user_id=ADMIN_ID), TK_BACK_HUB)
    await apply_fix(upd, ctx, strategy="redownload")
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == ADMIN_ROW + [HUB_ROW]


async def test_fix_that_cannot_start_on_the_confirmation_backs_to_it():
    ctx = _admin_ctx()
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("boom")
    upd = _submenu(make_update(callback_data="tkfd:5", user_id=ADMIN_ID), TK_BACK_HUB)
    await apply_fix(upd, ctx, strategy="redownload")
    assert HUB_BACK in _flat(upd.callback_query.edits[-1]["reply_markup"])


async def test_users_comment_dm_keeps_history_after_a_reply_and_back():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    ctx.bot_data["seerr"].get_issue.return_value = _ticket()
    reply = await _reply(ctx, _comment_dm, user_id=USER_ID)
    assert _flat(reply["reply_markup"]) == [DM_BACK]
    upd = _on(make_update(callback_data=f"{TK_BACK_DM}:5", user_id=USER_ID),
              reply["reply_markup"])
    await tk_back(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"]) == [
        ("💬 Reply", "tkr:5"), HISTORY]


async def test_a_list_card_keeps_its_list_back_after_a_reply():
    ctx = _admin_ctx()
    card = lambda u: _on(u, _kb(("💬 Reply", "tkr:5"), ("⬅️ Tickets", TICKETS_LIST)))
    reply = await _reply(ctx, card)
    assert _flat(reply["reply_markup"]) == [("⬅️ Tickets", TICKETS_LIST)]


def test_the_new_callback_data_fits_telegrams_limit():
    for data in (f"{TK_BACK_HUB}:{10**9}", f"tkrd:{10**9}"):
        assert len(data.encode()) <= 64
