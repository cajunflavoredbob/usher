"""#174: a Link whose Seerr sign-in fails. A real rejection (Seerr answered and
refused the Plex account) offers a User "Ask for access"; an outage never does;
the Admin never gets Ask for access or "tell the admin"."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.constants import ChatType
from telegram.ext import ConversationHandler

from bot import link_flow
from bot.access_asks import (access_ask_cancel, access_ask_send,
                             access_ask_start, remember_sign_in)
from bot.callback_prefixes import (ACCESS_ASK, ACCESS_CANCEL, ACCESS_SEND,
                                   ACCOUNT_LINK, HUB_OPEN, LINK_AGAIN)
from bot.mystats_cmd import build_mystats
from bot.shared import AWAIT_LINK_CONSENT
from http_util import (AmbiguousWriteError, PermanentAPIError,
                       TransientAPIError, user_friendly_message)
from seerr import AmbiguousResponseError, plex_sign_in_rejected
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN_ID = 999
USER_ID = 42
BACK = ("⬅️ Account", f"{HUB_OPEN}:account")
TRY_AGAIN = "🔁 Try again"

REJECTION = PermanentAPIError("Access denied.", status_code=403, service="Seerr")
OUTAGES = [
    TransientAPIError("Unable to authenticate.", status_code=500,
                      service="Seerr"),
    TransientAPIError("bad gateway", status_code=502, service="Seerr"),
    httpx.ConnectError("down"),
    httpx.ReadTimeout("slow"),
    AmbiguousResponseError("Seerr returned an unreadable response"),
    AmbiguousWriteError(service="Seerr"),
]


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


async def _fail(exc, user_id, hub=None):
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(side_effect=exc)
    upd = make_update(callback_data=ACCOUNT_LINK, user_id=user_id)
    await link_flow._finalize_link(upd, ctx, "tok", hub=hub)
    return ctx, ctx.bot.send_message.call_args.kwargs


def test_only_a_401_or_403_answer_is_a_rejection():
    assert plex_sign_in_rejected(REJECTION)
    assert plex_sign_in_rejected(
        PermanentAPIError("no", status_code=401, service="Seerr"))
    for exc in OUTAGES + [RuntimeError("x"),
                          PermanentAPIError("x", status_code=400,
                                            service="Seerr")]:
        assert not plex_sign_in_rejected(exc), exc


async def test_user_rejection_offers_ask_for_access_and_says_not_shared():
    ctx, kw = await _fail(REJECTION, USER_ID)
    assert "isn't shared on this server" in kw["text"]
    assert ("🙋 Ask for access", ACCESS_ASK) in _flat(kw["reply_markup"])
    assert "access_ask" in ctx.user_data


@pytest.mark.parametrize("exc", OUTAGES, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("hub", [None, "account"])
async def test_user_outage_offers_try_again_and_no_ask_or_sharing_text(exc, hub):
    ctx, kw = await _fail(exc, USER_ID, hub)
    assert "request service isn't responding" in kw["text"]
    assert "shared" not in kw["text"] and "invite" not in kw["text"].lower()
    buttons = _flat(kw["reply_markup"])
    assert not any(cb == ACCESS_ASK for _, cb in buttons)
    expected = ACCOUNT_LINK if hub else LINK_AGAIN
    assert (TRY_AGAIN, expected) in buttons
    assert ("⬅️ Account", f"{HUB_OPEN}:account") in buttons or hub is None
    assert "access_ask" not in ctx.user_data


@pytest.mark.parametrize("hub", [None, "account"])
async def test_admin_rejection_gets_check_connection_wording_and_try_again(hub):
    ctx, kw = await _fail(REJECTION, ADMIN_ID, hub)
    text = kw["text"]
    assert "Check its connection" in text
    assert "owns this server" in text
    assert "tell the admin" not in text.lower()
    assert "Ask the admin" not in text and "shared" not in text
    buttons = _flat(kw["reply_markup"])
    assert not any(cb == ACCESS_ASK for _, cb in buttons)
    assert (TRY_AGAIN, ACCOUNT_LINK if hub else LINK_AGAIN) in buttons
    assert "access_ask" not in ctx.user_data


@pytest.mark.parametrize("hub", [None, "account"])
async def test_admin_outage_uses_admin_wording_and_try_again(hub):
    exc = TransientAPIError("down", status_code=503, service="Seerr")
    ctx, kw = await _fail(exc, ADMIN_ID, hub)
    assert user_friendly_message(exc, admin=True) in kw["text"]
    assert "Seerr isn't responding" in kw["text"]
    assert "tell the admin" not in kw["text"].lower()
    buttons = _flat(kw["reply_markup"])
    assert not any(cb == ACCESS_ASK for _, cb in buttons)
    assert (TRY_AGAIN, ACCOUNT_LINK if hub else LINK_AGAIN) in buttons


async def test_admin_unknown_error_does_not_say_tell_the_admin():
    ctx, kw = await _fail(RuntimeError("boom"), ADMIN_ID)
    assert "tell the admin" not in kw["text"].lower()


def test_admin_unexpected_error_text_does_not_say_tell_the_admin():
    assert "tell the admin" not in user_friendly_message(
        ValueError("x"), admin=True)
    assert "tell the admin" in user_friendly_message(ValueError("x"))


async def test_link_again_restarts_at_consent_with_no_hub_origin():
    ctx = make_ctx()
    from bot import hub as hub_mod
    hub_mod.set_hub_origin(ctx, "account")
    upd = make_update(callback_data=LINK_AGAIN)
    upd.effective_message.chat = SimpleNamespace(type=ChatType.PRIVATE)
    state = await link_flow.link_again(upd, ctx)
    assert state == AWAIT_LINK_CONSENT
    assert hub_mod.hub_origin(ctx) is None
    assert upd.callback_query.edits[0]["text"].startswith("Sign in with Plex")


async def test_link_again_is_a_link_conversation_entry_point():
    conv = link_flow._link_conversation()
    patterns = {ep.pattern.pattern for ep in conv.entry_points
                if getattr(ep, "pattern", None) is not None}
    assert f"^{LINK_AGAIN}$" in patterns


async def test_link_again_refuses_a_group():
    ctx = make_ctx()
    upd = make_update(callback_data=LINK_AGAIN)
    upd.effective_chat.type = "supergroup"
    state = await link_flow.link_again(upd, ctx)
    assert state == ConversationHandler.END
    assert [c["text"] for c in upd.effective_message.reply_calls] == [
        "Please DM me to link your account."]
    assert upd.callback_query.edits == []


# --- the access-ask handlers refuse the Admin --------------------------------

def _admin_ctx():
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = SimpleNamespace(
        create_access_ask=AsyncMock(), get_access_ask=AsyncMock())
    ctx.bot_data["plex"] = AsyncMock()
    remember_sign_in(ctx, "tok", None)
    return ctx


@pytest.mark.parametrize("handler,data", [
    (access_ask_start, ACCESS_ASK),
    (access_ask_send, ACCESS_SEND),
    (access_ask_cancel, ACCESS_CANCEL),
])
async def test_the_ask_send_and_cancel_handlers_refuse_the_admin_and_write_nothing(handler, data):
    ctx = _admin_ctx()
    upd = make_update(callback_data=data, user_id=ADMIN_ID)
    await handler(upd, ctx)
    q = upd.callback_query
    assert q.edits == []
    assert q.answers[-1][1] is True
    assert "You're the Admin" in q.answers[-1][0]
    ctx.bot.send_message.assert_not_called()
    ctx.bot_data["store"].create_access_ask.assert_not_called()
    ctx.bot_data["plex"].get_account.assert_not_called()
    assert "access_ask" not in ctx.user_data


# --- /mystats --------------------------------------------------------------

async def test_mystats_failure_never_tells_the_admin_to_tell_the_admin():
    tautulli = SimpleNamespace(
        get_user_watch_time_stats=AsyncMock(side_effect=ValueError("boom")))
    ctx = make_ctx(admin_id=ADMIN_ID,
                   link=make_link(telegram_id=ADMIN_ID, plex_username="adm"))
    ctx.bot_data["tautulli"] = tautulli
    from bot import mystats_cmd
    orig = mystats_cmd.find_user_by_plex_username
    mystats_cmd.find_user_by_plex_username = AsyncMock(
        return_value={"user_id": 1})
    try:
        text, failed = await build_mystats(ctx, ADMIN_ID)
        user_text, _ = await build_mystats(ctx, USER_ID)
    finally:
        mystats_cmd.find_user_by_plex_username = orig
    assert failed and "Couldn't fetch your stats" in text
    assert "tell the admin" not in text.lower()
    assert "tell the admin" in user_text.lower()
