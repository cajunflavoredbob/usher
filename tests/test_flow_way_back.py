"""Flow steps with a way out: every Cancel ends with the way back to the Hub
the flow started from and leaves no open conversation; a revoked Plex sign-in
on History keeps the comment DM and opens History after signing in; What's new
keeps its headlines after Send or Don't send. (#178)"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ConversationHandler

import bot.broadcast as bc
import bot.whats_new as wn
from bot import hub, link_flow
from bot.admin_hub import ADMIN_HUB
from bot.callback_prefixes import (ADMIN_INVITE, HUB_OPEN, LINK_CONSENT,
                                   LINK_HELP, LINK_PLATFORM, REQUESTS_NEW,
                                   RQ_FROM_ISSUE_MARK, RQ_FROM_TICKET,
                                   TK_OPEN, WHATS_NEW_SEND, WHATS_NEW_SKIP)
from bot.invite_flow import (_invite_conversation, invite_cancel,
                             invite_hub_start, invite_start)
from bot.release_notes import TELEGRAM_LIMIT, _units
from bot.request_flow import (_request_conversation, request_cancel,
                              request_from_ticket, request_hub_behalf,
                              request_behalf_pick, request_hub_new)
from bot.requests_hub import REQUESTS_HUB
from bot.shared import (INV_EMAIL, RQ_TITLE, RELINK_RESUME_EXECUTORS,
                        global_btn_gate, record_btn, run_relink_resume)
from bot.tickets import (_resume_ticket_open, tk_open, tk_reply_timeout)
from bot.tickets_hub import TICKETS_HUB
from bot.whats_new import (ADMIN_MARK, USERS_MARK, whats_new_send,
                           whats_new_skip)
from seerr import PlexTokenInvalidError

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


def _linked_ctx(**kwargs):
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID),
                   **kwargs)
    ctx.args = []
    return ctx


# --- Requests Hub title prompts ----------------------------------------------

async def test_new_request_title_prompt_has_cancel_that_ends_back_at_the_hub():
    ctx = _linked_ctx()
    upd = make_update(callback_data=REQUESTS_NEW, user_id=USER_ID)
    assert await request_hub_new(upd, ctx) == RQ_TITLE
    edit = upd.callback_query.edits[0]
    assert "/cancel" in edit["text"]
    cancel = _flat(edit["reply_markup"])
    assert cancel == [("🛑 Cancel", "rqcancel:0")]
    tap = make_update(callback_data=cancel[0][1], user_id=USER_ID)
    assert await request_cancel(tap, ctx) == ConversationHandler.END
    end = tap.callback_query.edits[0]
    assert end["text"] == "Cancelled."
    assert _flat(end["reply_markup"]) == [("⬅️ Requests", f"{HUB_OPEN}:requests")]


async def test_request_for_someone_title_prompt_has_cancel(monkeypatch):
    ctx = _linked_ctx()
    ctx.bot_data["store"].list_linked_users = AsyncMock(
        return_value=[(7, 70, "Pat")])
    ctx.user_data["rq_search_version"] = 3
    hub.set_hub_origin(ctx, REQUESTS_HUB)
    upd = make_update(callback_data="rqbp:70", user_id=ADMIN_ID)
    assert await request_behalf_pick(upd, ctx) == RQ_TITLE
    edit = upd.callback_query.edits[0]
    assert _flat(edit["reply_markup"]) == [("🛑 Cancel", "rqcancel:3")]
    assert "/cancel" in edit["text"]


def test_request_conversation_cancel_button_is_a_fallback():
    patterns = {h.pattern.pattern for h in _request_conversation().fallbacks
                if getattr(h, "pattern", None) is not None}
    assert "^rqcancel" in patterns


# --- Admin Hub Invite --------------------------------------------------------

def _invite_ctx():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=ADMIN_ID))
    ctx.args = []
    ctx.bot_data["plex"] = AsyncMock()
    return ctx


async def test_hub_invite_prompt_has_cancel_and_cancel_hint_and_ends_at_the_admin_hub():
    ctx = _invite_ctx()
    upd = make_update(callback_data=ADMIN_INVITE, user_id=ADMIN_ID)
    assert await invite_hub_start(upd, ctx) == INV_EMAIL
    edit = upd.callback_query.edits[0]
    assert "/cancel" in edit["text"]
    cancel = _flat(edit["reply_markup"])
    assert cancel == [("🛑 Cancel", "invx:0")]
    tap = make_update(callback_data=cancel[0][1], user_id=ADMIN_ID)
    assert await invite_cancel(tap, ctx) == ConversationHandler.END
    end = tap.callback_query.edits[0]
    assert _flat(end["reply_markup"]) == [("⬅️ Admin", f"{HUB_OPEN}:{ADMIN_HUB}")]
    assert "inv_email" not in ctx.user_data


def test_invite_cancel_button_is_a_fallback():
    patterns = {h.pattern.pattern for h in _invite_conversation().fallbacks
                if getattr(h, "pattern", None) is not None}
    assert "^invx:" in patterns


# --- Link flow ---------------------------------------------------------------

def test_platform_step_has_a_cancel_row():
    rows = _flat(link_flow._platform_keyboard())
    assert rows[-1] == ("🛑 Cancel", f"{LINK_CONSENT}:no")


@pytest.mark.parametrize("platform", ["desktop", "mobile"])
async def test_the_sign_in_step_has_cancel_under_both_pin_kinds(
        platform, monkeypatch):
    plex = SimpleNamespace(request_pin=AsyncMock(return_value=SimpleNamespace(
        id=1, auth_url="https://example.com/a", code="ABCD")))
    ctx = make_ctx(admin_id=ADMIN_ID, bot_data_overrides={"plex": plex})
    upd = make_update(callback_data=f"{LINK_PLATFORM}:{platform}",
                      user_id=USER_ID)
    ctx.user_data["link_active_loop"] = "x"
    monkeypatch.setattr(link_flow, "_poll_with_cancel",
                        AsyncMock(return_value=None))
    await link_flow._start_plex_auth(upd, ctx, platform)
    first = upd.callback_query.edits[0]["reply_markup"]
    assert _flat(first)[-1] == ("🛑 Cancel", f"{LINK_CONSENT}:no")


async def test_cancel_button_on_a_sign_in_step_ends_with_the_hub_back_and_stops_the_poll():
    ctx = make_ctx(admin_id=ADMIN_ID)
    hub.set_hub_origin(ctx, "account")
    ctx.user_data["link_active_loop"] = "loop"
    ctx.user_data["relink_resume"] = {"kind": "x", "payload": {}, "saved_at": 0}
    upd = make_update(callback_data=f"{LINK_CONSENT}:no", user_id=USER_ID)
    assert await link_flow.link_cancel(upd, ctx) == ConversationHandler.END
    edit = upd.callback_query.edits[0]
    assert edit["text"] == "Cancelled."
    assert _flat(edit["reply_markup"]) == [("⬅️ Account", f"{HUB_OPEN}:account")]
    assert "link_active_loop" not in ctx.user_data
    assert "relink_resume" not in ctx.user_data


def test_link_cancel_button_is_a_fallback_and_an_entry_point():
    conv = link_flow._link_conversation()
    for handlers in (conv.fallbacks, conv.entry_points):
        assert f"^{LINK_CONSENT}:no$" in {
            h.pattern.pattern for h in handlers
            if getattr(h, "pattern", None) is not None}


# --- Reply after a revoked sign-in -------------------------------------------

async def test_resumed_reply_from_the_list_ends_with_a_recorded_way_back():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    upd = make_update(user_id=USER_ID)
    await RELINK_RESUME_EXECUTORS["ticket_reply"](
        upd, ctx, {"ticket_id": 5, "text": "hi", "origin": "list"})
    reply = upd.effective_message.reply_calls[-1]
    assert reply["text"] == "💬 Replied to ticket #5."
    assert _flat(reply["reply_markup"]) == [("⬅️ Tickets", "tkhl")]
    recorded = ctx.application.bot_data["btn_msgs"][USER_ID]
    assert recorded[-1]["message_id"] != upd.effective_message.message_id


# --- Request it instead from the Tickets Hub ---------------------------------

async def test_request_it_instead_from_the_tickets_hub_ends_at_the_tickets_hub():
    ctx = _linked_ctx()
    ctx.bot_data["flow_convs"] = []
    upd = make_update(
        callback_data=f"{RQ_FROM_TICKET}:movie:550:{RQ_FROM_ISSUE_MARK}",
        user_id=USER_ID)
    upd.callback_query.message.reply_markup = hub.end_markup(TICKETS_HUB)
    await request_from_ticket(upd, ctx)
    assert hub.hub_origin(ctx) == TICKETS_HUB
    cancel = make_update(callback_data="rqcancel:%d" % ctx.user_data["rq_search_version"],
                         user_id=USER_ID)
    await request_cancel(cancel, ctx)
    assert _flat(cancel.callback_query.edits[0]["reply_markup"]) == [
        ("⬅️ Tickets", f"{HUB_OPEN}:tickets")]


# --- History on a comment DM with a revoked sign-in --------------------------

def _history_tap(ctx):
    upd = make_update(callback_data=f"{TK_OPEN}:5", user_id=USER_ID)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "📜 History", callback_data=f"{TK_OPEN}:5")]])
    return upd


async def test_history_with_a_revoked_sign_in_keeps_the_dm_and_prompts_in_a_new_message():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    ctx.bot_data["seerr"].get_issue.side_effect = PlexTokenInvalidError()
    upd = _history_tap(ctx)
    await tk_open(upd, ctx)
    assert upd.callback_query.edits == []
    prompt = upd.callback_query.message.reply_calls[-1]
    assert "Sign in to Plex again" in str(_flat(prompt["reply_markup"]))
    assert "pick up where you left off" in prompt["text"]
    assert ctx.user_data["relink_resume"]["kind"] == "ticket_open"
    assert ctx.user_data["relink_resume"]["payload"] == {"ticket_id": 5}


async def test_after_signing_in_again_history_opens(monkeypatch):
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    detail = AsyncMock(return_value=("Ticket #5 detail", None))
    monkeypatch.setattr("bot.tickets._build_ticket_detail", detail)
    upd = make_update(user_id=USER_ID)
    ctx.user_data["relink_resume"] = {
        "kind": "ticket_open", "payload": {"ticket_id": 5},
        "saved_at": time.time()}
    assert await run_relink_resume(upd, ctx) is True
    assert upd.effective_message.reply_calls[-1]["text"] == "Ticket #5 detail"
    assert ctx.application.bot_data["btn_msgs"][USER_ID]


async def test_history_still_revoked_after_signing_in_says_to_tap_history_again(monkeypatch):
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=USER_ID))
    monkeypatch.setattr("bot.tickets._build_ticket_detail",
                        AsyncMock(side_effect=PlexTokenInvalidError()))
    upd = make_update(user_id=USER_ID)
    await _resume_ticket_open(upd, ctx, {"ticket_id": 5})
    assert "Tap History on the ticket again" in (
        upd.effective_message.reply_calls[-1]["text"])


# --- Close, Comment timeout ---------------------------------------------------

@pytest.mark.parametrize("close_after,button", [(True, "Close, Comment"),
                                                (False, "Reply")])
async def test_reply_timeout_names_the_button_that_was_tapped(close_after, button):
    ctx = make_ctx(admin_id=ADMIN_ID, user_data={
        "tk_reply_id": 5, "tk_reply_chat": 100,
        **({"tk_close_after": True} if close_after else {})})
    ctx.bot_data["conversations"] = {"ticket_reply": SimpleNamespace(
        _conversations={(100, USER_ID): 1},
        _get_key=lambda u: (u.effective_chat.id, u.effective_user.id))}
    await tk_reply_timeout(make_update(text="x", user_id=USER_ID), ctx)
    text = ctx.bot.send_message.await_args.kwargs["text"]
    assert f"Tap {button} on the ticket again" in text
    if not close_after:
        assert "Close" not in text


# --- What's new keeps its headlines -------------------------------------------

LOG = ("# Changelog\n\n## [Unreleased]\n\n### Added\n\n- **Later**: x\n\n"
       "## [0.27.0] - 2026-01-01\n\n### Added\n\n- **H27**: x\n\n"
       "### For users\n\n- Note 27.\n\n"
       "## [0.26.0] - 2026-01-01\n\n### Added\n\n- **H26**: x\n\n")


@pytest.fixture
def _wn(tmp_path, monkeypatch, fresh_store):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(LOG, encoding="utf-8")
    monkeypatch.setattr(wn, "CHANGELOG_PATH", p)
    monkeypatch.setattr(wn, "USHER_VERSION", "0.27.0")
    monkeypatch.setattr(bc, "BROADCAST_SEND_INTERVAL_S", 0)
    return fresh_store


def _dm_text(headlines: str) -> str:
    return f"🆕 What's new in Usher 0.27.0\n\n{headlines}\n\nUsers will get:\n• Note 27."


async def _ctx_for(store, headlines: str):
    await store.set_poller_mark(ADMIN_MARK, "0.27.0")
    await store.set_poller_mark(USERS_MARK, "0.26.0")
    await store.link_with_plex(telegram_id=1, seerr_id=1, seerr_display="u1",
                               plex_token="t", plex_uuid="u", plex_username="p1")
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = store
    ctx.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=700, chat_id=1))
    ctx.bot.edit_message_text = AsyncMock(
        return_value=SimpleNamespace(message_id=200, chat_id=100))
    ctx.application.bot = ctx.bot
    upd = make_update(callback_data=f"{WHATS_NEW_SEND}:0.27.0", user_id=ADMIN_ID)
    upd.callback_query.message.text_html = _dm_text(headlines)
    return ctx, upd


async def _drain(ctx):
    for task in list(ctx.application.bot_data.get("broadcast_tasks") or ()):
        await task


async def test_send_keeps_the_headlines_without_the_send_buttons_and_the_report_keeps_them(_wn):
    heads = "<b>Added</b>\n• H27"
    ctx, upd = await _ctx_for(_wn, heads)
    await whats_new_send(upd, ctx)
    edit = upd.callback_query.edits[0]
    assert edit["text"].startswith("🆕 Sending to 1 Linked user")
    assert heads in edit["text"] and "Users will get" not in edit["text"]
    assert "reply_markup" not in edit and edit["parse_mode"] == "HTML"
    await _drain(ctx)
    report = ctx.bot.edit_message_text.await_args.kwargs
    assert report["text"].splitlines()[0] == "🆕 What's new done."
    assert heads in report["text"] and report["parse_mode"] == "HTML"


async def test_dont_send_keeps_the_headlines(_wn):
    heads = "<b>Added</b>\n• H27"
    ctx, upd = await _ctx_for(_wn, heads)
    skip = make_update(callback_data=f"{WHATS_NEW_SKIP}:0.27.0", user_id=ADMIN_ID)
    skip.callback_query.message.text_html = upd.callback_query.message.text_html
    await whats_new_skip(skip, ctx)
    edit = skip.callback_query.edits[0]
    assert edit["text"].startswith("🙅 Not sent.") and heads in edit["text"]
    assert "Users will get" not in edit["text"]
    assert _flat(edit["reply_markup"]) == [("⬅️ Admin", f"{HUB_OPEN}:{ADMIN_HUB}")]


async def test_long_headlines_are_cut_by_whole_lines_to_fit_the_limit(_wn):
    heads = "<b>Added</b>\n" + "\n".join(f"• line {i} " + "x" * 90
                                         for i in range(40))
    assert _units(heads) > TELEGRAM_LIMIT - 300
    ctx, upd = await _ctx_for(_wn, heads)
    await whats_new_send(upd, ctx)
    text = upd.callback_query.edits[0]["text"]
    assert _units(text) + wn._REPORT_ROOM <= TELEGRAM_LIMIT
    assert "• line 0 " in text
    assert text.endswith("\n\nOlder notes were left out.")
    await _drain(ctx)
    assert _units(ctx.bot.edit_message_text.await_args.kwargs["text"]) <= TELEGRAM_LIMIT


async def test_send_without_a_readable_dm_text_still_edits_to_the_status_alone(_wn):
    ctx, upd = await _ctx_for(_wn, "x")
    del upd.callback_query.message.text_html
    await whats_new_send(upd, ctx)
    assert upd.callback_query.edits[0]["text"] == "🆕 Sending to 1 Linked user…"
    await _drain(ctx)


async def test_the_code_entry_step_has_cancel(monkeypatch):
    plex = SimpleNamespace(request_pin=AsyncMock(return_value=SimpleNamespace(
        id=1, auth_url="u", code="abcd")))
    ctx = make_ctx(admin_id=ADMIN_ID, bot_data_overrides={"plex": plex})
    ctx.user_data["link_active_loop"] = "x"
    monkeypatch.setattr(link_flow, "_poll_with_cancel",
                        AsyncMock(return_value=None))
    upd = make_update(callback_data=LINK_HELP, user_id=USER_ID)
    await link_flow.cmd_link_didnt_work(upd, ctx)
    first = upd.callback_query.edits[0]["reply_markup"]
    assert _flat(first)[-1] == ("🛑 Cancel", f"{LINK_CONSENT}:no")


# --- Fix round ----------------------------------------------------------------

def _seed_history(ctx, user_id, ids=(900, 901, 902)):
    for mid in ids:
        record_btn(ctx.application, user_id,
                   SimpleNamespace(message_id=mid, chat_id=100))


def _gate_update(user_id, message_id, chat_id=100):
    q = SimpleNamespace(
        message=SimpleNamespace(message_id=message_id, chat_id=chat_id),
        from_user=SimpleNamespace(id=user_id), answers=[])

    async def _answer(text="", show_alert=False):
        q.answers.append(text)

    async def _edit_reply_markup(reply_markup=None):
        pass

    q.answer = _answer
    q.edit_message_reply_markup = _edit_reply_markup
    return SimpleNamespace(callback_query=q)


async def test_typed_invite_prompt_is_recorded_and_its_cancel_passes_the_gate():
    ctx = _invite_ctx()
    _seed_history(ctx, ADMIN_ID)
    upd = make_update(text="/invite", user_id=ADMIN_ID)
    assert await invite_start(upd, ctx) == INV_EMAIL
    prompt_id = ctx.application.bot_data["btn_msgs"][ADMIN_ID][-1]["message_id"]
    assert prompt_id not in (900, 901, 902)
    await global_btn_gate(_gate_update(ADMIN_ID, prompt_id),
                          SimpleNamespace(application=ctx.application))


async def test_cancel_on_the_consent_step_drops_the_relink_resume_marker():
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.user_data["relink_resume"] = {"kind": "x", "payload": {}, "saved_at": 0}
    upd = make_update(callback_data=f"{LINK_CONSENT}:no", user_id=USER_ID)
    assert await link_flow.cmd_link_consent(upd, ctx) == ConversationHandler.END
    assert "relink_resume" not in ctx.user_data


async def test_a_stale_link_cancel_tidies_only_its_own_message():
    ctx = make_ctx(admin_id=ADMIN_ID)
    marker = {"kind": "x", "payload": {}, "saved_at": 0}
    ctx.user_data["relink_resume"] = marker
    hub.set_hub_origin(ctx, "account")
    upd = make_update(callback_data=f"{LINK_CONSENT}:no", user_id=USER_ID)
    upd.callback_query.message.reply_markup = hub.end_markup(REQUESTS_HUB)
    await link_flow.link_cancel(upd, ctx)
    edit = upd.callback_query.edits[0]
    assert edit["text"] == "Cancelled."
    assert _flat(edit["reply_markup"]) == [("⬅️ Requests", f"{HUB_OPEN}:requests")]
    assert ctx.user_data["relink_resume"] is marker
    assert hub.hub_origin(ctx) == "account"


async def test_a_stale_link_cancel_on_a_message_with_no_back_shows_none():
    ctx = make_ctx(admin_id=ADMIN_ID)
    hub.set_hub_origin(ctx, "account")
    upd = make_update(callback_data=f"{LINK_CONSENT}:no", user_id=USER_ID)
    await link_flow.link_cancel(upd, ctx)
    edit = upd.callback_query.edits[0]
    assert edit["text"] == "Cancelled." and "reply_markup" not in edit


async def test_a_resumed_whats_new_job_reports_in_a_new_message(_wn):
    job = await _wn.create_whats_new_broadcast(
        USERS_MARK, None, "0.27.0", "• x", 100, 200, [1])
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = _wn
    ctx.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=700, chat_id=100))
    ctx.bot.edit_message_text = AsyncMock()
    ctx.application.bot = ctx.bot
    await bc.run_broadcast(ctx.application, job)
    ctx.bot.edit_message_text.assert_not_awaited()
    last = ctx.bot.send_message.await_args.kwargs
    assert last["chat_id"] == 100
    assert last["text"].startswith("🆕 What's new done.")


async def test_an_ordinary_broadcast_report_still_edits_its_preview(_wn):
    bid = await _wn.create_broadcast("hi", 100, 200, [1])
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = _wn
    ctx.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=700, chat_id=100))
    ctx.bot.edit_message_text = AsyncMock(
        return_value=SimpleNamespace(message_id=200, chat_id=100))
    ctx.application.bot = ctx.bot
    await bc.run_broadcast(ctx.application, bid)
    assert ctx.bot.edit_message_text.await_args.kwargs["text"].startswith(
        "📣 Broadcast done.")


async def test_the_kept_headlines_entry_is_dropped_when_the_run_ends_early(_wn):
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = _wn
    ctx.application.bot_data.setdefault(bc.HEADLINES_KEY, {})[999] = "<b>x</b>"
    await bc.run_broadcast(ctx.application, 999)
    assert 999 not in ctx.application.bot_data[bc.HEADLINES_KEY]
