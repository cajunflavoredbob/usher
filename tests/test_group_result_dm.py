"""A Ticket filed in a group gets its Fix result by DM, with the group as the
fallback, and the group cards Usher sends unprompted stay tappable by their
owner (#172). The taps go through the real global_btn_gate."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import telegram
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationHandlerStop

from bot import callback_prefixes as cp
from bot import request_flow
from bot.autofix_poll import (Repeat, _notify_complete, _notify_media_gone,
                              _notify_timeout)
from bot import shared
from bot.shared import (BTN_TTL_SECONDS, GROUP_DM_FALLBACK_NOTE,
                        GROUP_DM_REFUSED_NOTE,
                        global_btn_gate, new_ticket_dm_kb, record_btn,
                        record_card_owner)
from bot.subtitle_fix import _send
from bot.tickets import _reply_result, tk_reply_retry
from store import PendingAutofix, TicketFollowup
from tests._handler_harness import make_ctx, make_message, make_update

GROUP = -1001
OWNER = 42
OTHER = 77
ADMIN = 999


def _fix(**kw) -> PendingAutofix:
    now = datetime.now(timezone.utc)
    base = dict(
        id=1, chat_id=GROUP, user_id=OWNER, media_type="movie",
        radarr_movie_id=555, sonarr_series_id=None, sonarr_episode_id=None,
        sonarr_season=None, expected_episode_ids=[], label="Test Movie",
        ticket_id=5, ticket_url="http://seerr.example/issues/5",
        started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        timeout_at=(now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
        message_id=300)
    base.update(kw)
    return PendingAutofix(**base)


def _sent_ids():
    """A send_message that numbers its messages, so the group copy and the DM
    differ."""
    counter = iter(range(5000, 6000))

    async def send(chat_id, text, **kwargs):
        return make_message(message_id=next(counter), chat_id=chat_id)
    return AsyncMock(side_effect=send)


def _ctx():
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot.send_message = _sent_ids()
    return ctx


def _chats(ctx) -> list[int]:
    return [c.kwargs["chat_id"] for c in ctx.bot.send_message.call_args_list]


def _gate_update(tapper: int, data: str, message_id: int, *, chat_id=GROUP,
                 replied_to_bot=True, age: timedelta = timedelta(0)):
    msg = SimpleNamespace(
        message_id=message_id, chat_id=chat_id,
        date=datetime.now(timezone.utc) - age,
        chat=SimpleNamespace(type="supergroup"),
        reply_to_message=(SimpleNamespace(from_user=SimpleNamespace(
            id=1, is_bot=True)) if replied_to_bot else None))
    q = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=tapper),
                        data=data, answers=[], edits=[])

    async def _answer(text="", show_alert=False):
        q.answers.append(text)

    async def _edit(reply_markup=None):
        q.edits.append(reply_markup)
    q.answer = _answer
    q.edit_message_reply_markup = _edit
    return SimpleNamespace(callback_query=q)


async def _admitted(ctx, tapper, data, message_id) -> bool:
    upd = _gate_update(tapper, data, message_id)
    try:
        await global_btn_gate(upd, ctx)
    except ApplicationHandlerStop:
        assert upd.callback_query.answers == ["This menu isn't yours."]
        return False
    return True


def _followup(user_id=OWNER) -> TicketFollowup:
    return TicketFollowup(5, user_id, GROUP, "Test Movie", "2026-01-01 00:00:00",
                          True, 1, False, False, None, None, None, None)


# --- the result goes by DM ----------------------------------------------------


@pytest.mark.parametrize("notify", [_notify_complete, _notify_timeout,
                                    _notify_media_gone])
async def test_fix_result_for_a_group_ticket_goes_to_the_reporters_dm(notify):
    ctx = _ctx()
    await notify(ctx, _fix())
    assert _chats(ctx) == [OWNER]


async def test_subtitle_fix_result_for_a_group_ticket_goes_by_dm():
    ctx = _ctx()
    search = SimpleNamespace(id=1, chat_id=GROUP, user_id=OWNER)
    await _send(ctx, search, ["done"], [[InlineKeyboardButton("x", callback_data="y")]])
    assert _chats(ctx) == [OWNER]


async def test_a_private_chat_fix_still_answers_in_its_chat():
    ctx = _ctx()
    await _notify_complete(ctx, _fix(chat_id=555, user_id=OWNER))
    assert _chats(ctx) == [555]


async def test_repeat_result_goes_by_dm_with_its_ask_the_admin_button():
    ctx = _ctx()
    await _notify_complete(ctx, _fix(), repeat=Repeat(language="no English audio"))
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert any(b.callback_data == f"{cp.ASK_ADMIN}:5"
               for row in kb.inline_keyboard for b in row)
    assert _chats(ctx) == [OWNER]


# --- the group fallback -------------------------------------------------------


async def test_fallback_posts_in_the_group_and_does_not_claim_a_dm():
    ctx = _ctx()
    forbidden = telegram.error.Forbidden("bot can't initiate conversation")
    real = ctx.bot.send_message.side_effect

    async def send(chat_id, text, **kwargs):
        if chat_id == OWNER:
            raise forbidden
        return await real(chat_id, text, **kwargs)
    ctx.bot.send_message = AsyncMock(side_effect=send)
    await _notify_complete(ctx, _fix(), repeat=Repeat(language="no English audio"),
                           retrying=True)
    assert _chats(ctx) == [OWNER, GROUP]
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert text.endswith(GROUP_DM_REFUSED_NOTE)
    assert "DM you when" not in text and "will tell you when it lands" in text


async def test_fallback_after_a_refused_dm_also_for_the_timeout_text():
    ctx = _ctx()
    real = ctx.bot.send_message.side_effect

    async def send(chat_id, text, **kwargs):
        if chat_id == OWNER:
            raise telegram.error.BadRequest("Chat not found")
        return await real(chat_id, text, **kwargs)
    ctx.bot.send_message = AsyncMock(side_effect=send)
    await _notify_timeout(ctx, _fix())
    assert _chats(ctx) == [OWNER, GROUP]
    assert ctx.bot.send_message.call_args.kwargs["text"].endswith(
        GROUP_DM_REFUSED_NOTE)


@pytest.fixture
def sleeps(monkeypatch):
    """Every pause the sender takes, without waiting."""
    waited = []

    async def fake_sleep(n):
        waited.append(n)
    monkeypatch.setattr(shared.asyncio, "sleep", fake_sleep)
    return waited


def _dm_raises(ctx, *errors):
    """The DM to OWNER raises each error in turn, then works; the group works."""
    real = ctx.bot.send_message.side_effect
    queue = list(errors)

    async def send(chat_id, text, **kwargs):
        if chat_id == OWNER and queue:
            raise queue.pop(0)
        return await real(chat_id, text, **kwargs)
    ctx.bot.send_message = AsyncMock(side_effect=send)


async def test_a_timed_out_dm_is_neither_resent_nor_posted_in_the_group(sleeps):
    ctx = _ctx()
    _dm_raises(ctx, telegram.error.TimedOut("timed out"))
    await _notify_complete(ctx, _fix())
    assert _chats(ctx) == [OWNER]


async def test_a_flood_wait_on_the_dm_waits_then_sends_again(sleeps):
    ctx = _ctx()
    _dm_raises(ctx, telegram.error.RetryAfter(3))
    await _notify_complete(ctx, _fix())
    assert _chats(ctx) == [OWNER, OWNER]
    assert sleeps == [3]


async def test_a_long_flood_wait_is_capped(sleeps):
    ctx = _ctx()
    _dm_raises(ctx, telegram.error.RetryAfter(900))
    await _notify_complete(ctx, _fix())
    assert sleeps == [shared.RETRY_WAIT_MAX]


async def test_a_flood_wait_on_the_group_post_waits_then_posts_again(sleeps):
    ctx = _ctx()
    real = ctx.bot.send_message.side_effect
    group_errors = [telegram.error.RetryAfter(2)]

    async def send(chat_id, text, **kwargs):
        if chat_id == OWNER:
            raise telegram.error.Forbidden("blocked")
        if group_errors:
            raise group_errors.pop()
        return await real(chat_id, text, **kwargs)
    ctx.bot.send_message = AsyncMock(side_effect=send)
    await _notify_timeout(ctx, _fix())
    assert _chats(ctx) == [OWNER, GROUP, GROUP]
    assert sleeps == [2]


async def test_a_dropped_connection_is_retried_after_a_pause(sleeps):
    ctx = _ctx()
    _dm_raises(ctx, telegram.error.NetworkError("reset"))
    await _notify_complete(ctx, _fix())
    assert _chats(ctx) == [OWNER, OWNER]
    assert len(sleeps) == 1


async def test_three_network_errors_fall_back_to_the_group_without_the_chat_hint(
        sleeps):
    ctx = _ctx()
    _dm_raises(ctx, *[telegram.error.NetworkError("down")] * 3)
    await _notify_timeout(ctx, _fix())
    assert _chats(ctx) == [OWNER, OWNER, OWNER, GROUP]
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert text.endswith(GROUP_DM_FALLBACK_NOTE)
    assert "Open a chat" not in text


async def test_a_notice_without_buttons_does_not_push_a_menu_out_of_the_history():
    ctx = _ctx()
    for i in range(3):
        record_btn(ctx.application, OWNER,
                   SimpleNamespace(message_id=8000 + i, chat_id=OWNER))
    before = list(ctx.application.bot_data["btn_msgs"][OWNER])
    await _notify_media_gone(ctx, _fix())
    assert ctx.application.bot_data["btn_msgs"][OWNER] == before


async def test_the_retrying_sentence_differs_only_in_where_the_result_lands():
    ctx = _ctx()
    _dm_raises(ctx, telegram.error.Forbidden("blocked"))
    await _notify_complete(ctx, _fix(), repeat=Repeat(language="no English audio"),
                           retrying=True)
    dm, group = (c.kwargs["text"] for c in ctx.bot.send_message.call_args_list)
    assert "will DM you when it lands" in dm
    assert "will tell you when it lands" in group
    assert group.replace("tell you", "DM you").startswith(dm)


# --- the owner can tap the fallback card -------------------------------------


async def _fallback_message(ctx, fix, **kw):
    real = ctx.bot.send_message.side_effect

    async def send(chat_id, text, **kwargs):
        if chat_id == fix.user_id:
            raise telegram.error.Forbidden("blocked")
        return await real(chat_id, text, **kwargs)
    ctx.bot.send_message = AsyncMock(side_effect=send)
    await _notify_complete(ctx, fix, repeat=Repeat(language="no English audio"), **kw)
    return 5000


async def test_fallback_card_taps_owner_admitted_other_refused():
    ctx = _ctx()
    mid = await _fallback_message(ctx, _fix())
    for data in (f"{cp.ASK_ADMIN}:5", f"{cp.RESOLVE}:5:yes"):
        assert await _admitted(ctx, OWNER, data, mid)
        assert not await _admitted(ctx, OTHER, data, mid)


async def test_fallback_card_still_tappable_after_a_restart():
    ctx = _ctx()
    mid = await _fallback_message(ctx, _fix())
    # Restart: no memory of the card or the User's menus at all.
    ctx.application.bot_data.pop("card_owners", None)
    ctx.application.bot_data.pop("btn_msgs", None)
    ctx.bot_data["store"].get_ticket_followup = AsyncMock(return_value=_followup())
    data = f"{cp.ASK_ADMIN}:5"
    assert await _admitted(ctx, OWNER, data, mid)
    assert not await _admitted(ctx, OTHER, data, mid)


async def test_fallback_card_owner_expires_in_memory_without_a_stored_owner():
    ctx = _ctx()
    mid = await _fallback_message(ctx, _fix())
    owners = ctx.application.bot_data["card_owners"]
    key = (GROUP, mid)
    owners[key] = (OWNER, datetime.now(timezone.utc)
                   - timedelta(seconds=BTN_TTL_SECONDS + 5))
    ctx.application.bot_data.pop("btn_msgs", None)
    assert not await _admitted(ctx, OWNER, f"{cp.ASK_ADMIN}:5", mid)


async def test_other_reporters_ticket_does_not_admit_the_tapper():
    ctx = _ctx()
    mid = await _fallback_message(ctx, _fix())
    ctx.application.bot_data.pop("card_owners", None)
    ctx.application.bot_data.pop("btn_msgs", None)
    ctx.bot_data["store"].get_ticket_followup = AsyncMock(
        return_value=_followup(user_id=OTHER))
    assert not await _admitted(ctx, OWNER, f"{cp.ASK_ADMIN}:5", mid)


async def test_three_newer_menus_do_not_lock_the_owner_out_of_ask_the_admin():
    ctx = _ctx()
    mid = await _fallback_message(ctx, _fix())
    ctx.application.bot_data.pop("card_owners", None)
    for i in range(4):
        record_btn(ctx.application, OWNER,
                   SimpleNamespace(message_id=8000 + i, chat_id=GROUP))
    ctx.bot_data["store"].get_ticket_followup = AsyncMock(return_value=_followup())
    assert await _admitted(ctx, OWNER, f"{cp.ASK_ADMIN}:5", mid)


# --- Ping the Admin on a Request Progress card --------------------------------


def _card_row(user_id=OWNER, message_id=300):
    return {"id": 1, "chat_id": GROUP, "message_id": message_id,
            "user_id": user_id}


async def test_progress_card_is_recorded_for_its_requester():
    ctx = _ctx()
    await request_flow._send_progress_card(
        ctx, chat_id=GROUP, owner_id=OWNER, media_type="movie", tmdb_id=1,
        label="Movie", is4k=False, approved=True, seasons=None)
    assert ctx.application.bot_data["card_owners"][(GROUP, 5000)][0] == OWNER


async def test_ping_the_admin_admitted_for_the_request_holder_long_after():
    ctx = _ctx()
    ctx.bot_data["store"].list_progress_cards = AsyncMock(
        return_value=[_card_row()])
    ctx.bot_data["store"].list_pending_autofixes = AsyncMock(return_value=[])
    data = f"{cp.STUCK_PING}:s:abc"
    # No memory at all (a restart, or 6 hours passed with 3 newer menus).
    assert await _admitted(ctx, OWNER, data, 300)
    assert not await _admitted(ctx, OTHER, data, 300)


async def test_ping_the_admin_admitted_for_the_fix_holder_while_it_is_pending():
    ctx = _ctx()
    ctx.bot_data["store"].list_progress_cards = AsyncMock(return_value=[])
    ctx.bot_data["store"].list_pending_autofixes = AsyncMock(
        return_value=[_fix(message_id=300)])
    data = f"{cp.STUCK_PING}:r:abc"
    assert await _admitted(ctx, OWNER, data, 300)
    assert not await _admitted(ctx, OTHER, data, 300)


async def test_stored_owner_wins_over_a_memory_entry_for_someone_else():
    ctx = _ctx()
    ctx.bot_data["store"].list_progress_cards = AsyncMock(
        return_value=[_card_row(user_id=OWNER)])
    ctx.bot_data["store"].list_pending_autofixes = AsyncMock(return_value=[])
    record_card_owner(ctx.application, OTHER,
                      SimpleNamespace(message_id=300, chat_id=GROUP))
    data = f"{cp.STUCK_PING}:s:abc"
    assert await _admitted(ctx, OWNER, data, 300)
    assert not await _admitted(ctx, OTHER, data, 300)


async def test_ping_the_admin_falls_back_to_memory_when_no_row_has_the_card():
    ctx = _ctx()
    ctx.bot_data["store"].list_progress_cards = AsyncMock(return_value=[])
    ctx.bot_data["store"].list_pending_autofixes = AsyncMock(return_value=[])
    record_card_owner(ctx.application, OWNER,
                      SimpleNamespace(message_id=300, chat_id=GROUP))
    data = f"{cp.STUCK_PING}:s:abc"
    assert await _admitted(ctx, OWNER, data, 300)
    assert not await _admitted(ctx, OTHER, data, 300)


# --- a failed Reply's result and Try again in a group ------------------------


def _group_update(user_id, callback_data):
    upd = make_update(callback_data=callback_data, user_id=user_id,
                      chat_id=GROUP, message_id=700)
    upd.effective_chat = SimpleNamespace(id=GROUP, type="supergroup")
    return upd


def _only_entry(ctx, user_id):
    entries = ctx.application.bot_data["btn_msgs"][user_id]
    return entries[-1]["message_id"]


async def test_reply_result_after_a_tap_is_tappable_by_its_owner_only():
    ctx = make_ctx(admin_id=ADMIN)
    upd = _group_update(OWNER, f"{cp.TK_REPLY_RETRY}:5")
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(
        "🔁 Try again", callback_data=f"{cp.TK_REPLY_RETRY}:5")]])
    await _reply_result(upd, ctx, "Couldn't post comment on #5.", markup)
    mid = _only_entry(ctx, OWNER)
    data = f"{cp.TK_REPLY_RETRY}:5"
    assert await _admitted(ctx, OWNER, data, mid)
    assert not await _admitted(ctx, OTHER, data, mid)


async def test_message_the_retry_edits_stays_tappable_by_its_owner_only():
    ctx = make_ctx(admin_id=ADMIN)
    upd = _group_update(OWNER, f"{cp.TK_REPLY_RETRY}:5")
    upd.callback_query.message.reply_markup = new_ticket_dm_kb(5)
    await tk_reply_retry(upd, ctx)  # no kept text: the card is edited
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("That reply is gone.")
    mid = upd.callback_query.message.message_id
    data = edit["reply_markup"].inline_keyboard[0][0].callback_data
    assert await _admitted(ctx, OWNER, data, mid)
    assert not await _admitted(ctx, OTHER, data, mid)


async def test_admin_repeat_in_a_group_gets_mark_failed_by_dm():
    ctx = _ctx()
    await _notify_complete(ctx, _fix(user_id=ADMIN),
                           repeat=Repeat(language="no English audio"))
    assert _chats(ctx) == [ADMIN]
    kb = ctx.bot.send_message.call_args.kwargs["reply_markup"]
    assert any(b.callback_data.startswith(cp.TK_FIX_MARK_FAILED)
               for row in kb.inline_keyboard for b in row)

