"""#329: a person whose Invite is not accepted yet is told to accept it, and
the Admin's Access ask for them can be finished. Seerr and plex.tv are fakes:
nothing here shows how the real ones answer a pending Invite."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TelegramError
from telegram.ext import ConversationHandler

from bot import link_flow
from bot.access_asks import access_ask_send, remember_sign_in
from bot.callback_prefixes import (ACCESS_APPROVE, ACCESS_ASK, ACCESS_IGNORE,
                                   ACCESS_SEND, ACCOUNT_LINK, LINK_AGAIN)
from bot.invite_flow import invite_access_start, invite_libs_done, invite_send
from bot.shared import INV_LIBS
from http_util import PermanentAPIError
from plex import PlexAccount, PlexShare, PlexUser

from tests.test_access_asks import (STRANGER, _admin_update, _ctx, _db,
                                    _link_admin, _stranger_update)

PENDING = PlexShare(id=5, email="NEW@example.com", username="newbie",
                    accepted=False, all_libraries=True)
ACCEPTED = replace(PENDING, accepted=True)


def _buttons(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


async def _refused_link(store, shares, hub=None, ctx=None):
    """One sign-in against a Seerr that refuses until the Share is accepted."""
    ctx = ctx or _ctx(store, shares=shares)

    async def login(token):
        listed = ctx.bot_data["plex"].list_shares.return_value
        if not any(s.accepted for s in listed):
            raise PermanentAPIError("Access denied.", status_code=403,
                                    service="Seerr")
        return 7, "Newbie"

    ctx.bot_data["seerr"].login_with_plex = AsyncMock(side_effect=login)
    ctx.bot_data["plex"].get_user.return_value = PlexUser(uuid="n",
                                                          username="newbie")
    ctx.bot_data["settings_store"].settings.autofix_add_new_linked = False
    upd = _stranger_update(ACCOUNT_LINK)
    await link_flow._finalize_link(upd, ctx, "fresh-tok", hub=hub)
    return ctx, ctx.bot.send_message.call_args.kwargs


@pytest.mark.parametrize("hub, retry", [(None, LINK_AGAIN),
                                        ("account", ACCOUNT_LINK)])
async def test_a_pending_invite_is_told_to_accept_it_and_try_again(
        fresh_store, hub, retry):
    await _link_admin(fresh_store)
    ctx, kw = await _refused_link(fresh_store, [PENDING], hub=hub)
    assert "Accept it in Plex first (check your email)" in kw["text"]
    buttons = _buttons(kw["reply_markup"])
    assert ("🔁 Try again", retry) in buttons
    assert not any(cb == ACCESS_ASK for _, cb in buttons)
    assert "access_ask" not in ctx.user_data


async def test_the_same_person_links_once_the_invite_is_accepted(fresh_store):
    await _link_admin(fresh_store)
    ctx, _ = await _refused_link(fresh_store, [PENDING])
    ctx.bot_data["plex"].list_shares.return_value = [ACCEPTED]
    _, kw = await _refused_link(fresh_store, [], ctx=ctx)
    assert "Linked as" in kw["text"]
    assert await fresh_store.get(STRANGER) is not None


async def test_a_pending_invite_is_found_by_username(fresh_store):
    await _link_admin(fresh_store)
    _, kw = await _refused_link(fresh_store, [replace(PENDING, email="")])
    assert "Accept it in Plex first" in kw["text"]


@pytest.mark.parametrize("shares", [
    [],
    [replace(PENDING, email="other@example.com", username="other")],
], ids=["no-shares", "someone-elses"])
async def test_no_pending_invite_keeps_the_refusal_and_ask(fresh_store,
                                                           shares):
    await _link_admin(fresh_store)
    ctx, kw = await _refused_link(fresh_store, shares)
    assert "isn't shared on this server" in kw["text"]
    assert ("🙋 Ask for access", ACCESS_ASK) in _buttons(kw["reply_markup"])
    assert "access_ask" in ctx.user_data


async def test_an_accepted_share_seerr_still_refuses_keeps_the_refusal(
        fresh_store):
    await _link_admin(fresh_store)
    ctx = _ctx(fresh_store, shares=[ACCEPTED])
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(
        side_effect=PermanentAPIError("Access denied.", status_code=403,
                                      service="Seerr"))
    await link_flow._finalize_link(_stranger_update(ACCOUNT_LINK), ctx,
                                   "fresh-tok")
    kw = ctx.bot.send_message.call_args.kwargs
    assert "isn't shared on this server" in kw["text"]
    assert ("🙋 Ask for access", ACCESS_ASK) in _buttons(kw["reply_markup"])


async def test_an_unreadable_plex_account_keeps_the_refusal_and_ask_for_access(
        fresh_store):
    await _link_admin(fresh_store)
    ctx = _ctx(fresh_store)
    ctx.bot_data["plex"].get_account.side_effect = RuntimeError("plex.tv down")
    _, kw = await _refused_link(fresh_store, [], ctx=ctx)
    assert "isn't shared on this server" in kw["text"]
    assert ("🙋 Ask for access", ACCESS_ASK) in _buttons(kw["reply_markup"])


async def _sent_ask(store, shares):
    """A stranger's Send tap; returns (ask id, ctx)."""
    await _link_admin(store)
    ctx = _ctx(store, shares=shares)
    remember_sign_in(ctx, "fresh-tok", None)
    await access_ask_send(_stranger_update(ACCESS_SEND), ctx)
    ask_id = _db(store).execute("SELECT id FROM access_asks").fetchone()[0]
    return ask_id, ctx


def _status(store):
    return _db(store).execute("SELECT status FROM access_asks").fetchone()[0]


async def test_the_ask_dm_for_a_pending_invite_offers_no_approve(fresh_store):
    ask_id, ctx = await _sent_ask(fresh_store, [PENDING])
    kw = ctx.bot.send_message.call_args.kwargs
    assert "not accepted yet" in kw["text"]
    assert _buttons(kw["reply_markup"]) == [
        ("✉️ Tell them to accept", f"{ACCESS_APPROVE}:{ask_id}"),
        ("🚫 Ignore", f"{ACCESS_IGNORE}:{ask_id}")]


async def test_tell_them_to_accept_closes_the_ask_and_tells_the_person(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [PENDING])
    ctx = _ctx(fresh_store, shares=[PENDING])
    upd = _admin_update(f"{ACCESS_APPROVE}:{ask_id}")
    assert await invite_access_start(upd, ctx) == ConversationHandler.END
    assert upd.effective_message.reply_calls == []
    ctx.bot_data["plex"].invite_to_server.assert_not_called()
    assert _status(fresh_store) == "approved"
    dm = ctx.bot.send_message.call_args.kwargs
    assert dm["chat_id"] == STRANGER
    assert "Accept it in Plex (check your email), then /link again" in dm["text"]
    edited = ctx.bot.edit_message_text.call_args.kwargs
    assert "Told them to accept" in edited["text"]
    assert edited.get("reply_markup") is None


async def test_tell_them_to_accept_says_when_the_person_was_not_reached(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [PENDING])
    ctx = _ctx(fresh_store, shares=[PENDING])
    ctx.bot.send_message.side_effect = TelegramError("blocked")
    await invite_access_start(_admin_update(f"{ACCESS_APPROVE}:{ask_id}"), ctx)
    edited = ctx.bot.edit_message_text.call_args.kwargs["text"]
    assert "couldn't message them" in edited
    assert "Told them" not in edited


async def test_approve_of_an_accepted_share_closes_the_ask_and_tells_both(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [PENDING])
    ctx = _ctx(fresh_store, shares=[ACCEPTED])
    upd = _admin_update(f"{ACCESS_APPROVE}:{ask_id}")
    assert await invite_access_start(upd, ctx) == ConversationHandler.END
    ctx.bot_data["plex"].invite_to_server.assert_not_called()
    assert _status(fresh_store) == "approved"
    dm = ctx.bot.send_message.call_args.kwargs
    assert dm["chat_id"] == STRANGER
    assert "already have access" in dm["text"] and "/link again" in dm["text"]
    reply = upd.effective_message.reply_calls[-1]["text"]
    assert "I closed the ask and told them" in reply
    assert "/uninvite" not in reply
    edited = ctx.bot.edit_message_text.call_args.kwargs
    assert "already have access" in edited["text"]
    assert edited.get("reply_markup") is None


@pytest.mark.parametrize("shares", [[PENDING], [ACCEPTED]],
                         ids=["pending", "accepted"])
async def test_approve_tells_the_admin_when_the_person_was_not_reached(
        fresh_store, shares):
    ask_id, _ = await _sent_ask(fresh_store, [PENDING])
    ctx = _ctx(fresh_store, shares=shares)
    ctx.bot.send_message.side_effect = TelegramError("blocked")
    ctx.bot.edit_message_text.side_effect = TelegramError("gone")
    upd = _admin_update(f"{ACCESS_APPROVE}:{ask_id}")
    await invite_access_start(upd, ctx)
    assert "couldn't message them" in upd.effective_message.reply_calls[-1]["text"]


@pytest.mark.parametrize("shares", [[PENDING], [ACCEPTED]],
                         ids=["pending", "accepted"])
async def test_approve_tells_the_admin_when_the_ask_could_not_be_closed(
        fresh_store, monkeypatch, shares):
    ask_id, _ = await _sent_ask(fresh_store, [PENDING])
    monkeypatch.setattr(
        fresh_store, "decide_access_ask",
        AsyncMock(side_effect=sqlite3.OperationalError("locked")))
    ctx = _ctx(fresh_store, shares=shares)
    upd = _admin_update(f"{ACCESS_APPROVE}:{ask_id}")
    await invite_access_start(upd, ctx)
    assert "couldn't close the ask" in upd.effective_message.reply_calls[-1]["text"]
    ctx.bot.send_message.assert_not_called()


async def test_approve_of_an_ask_closed_meanwhile_says_it_was_handled(
        fresh_store, monkeypatch):
    ask_id, _ = await _sent_ask(fresh_store, [PENDING])
    monkeypatch.setattr(fresh_store, "decide_access_ask",
                        AsyncMock(return_value=False))
    ctx = _ctx(fresh_store, shares=[PENDING])
    upd = _admin_update(f"{ACCESS_APPROVE}:{ask_id}")
    await invite_access_start(upd, ctx)
    assert "already handled" in upd.effective_message.reply_calls[-1]["text"]
    ctx.bot.send_message.assert_not_called()


async def _refused_invite(store, ctx, ask_id):
    """Approve through to Send invite, with Plex refusing a second Invite."""
    ctx.bot_data["plex"].invite_to_server.side_effect = PermanentAPIError(
        "You're already sharing this server with them.", status_code=400,
        service="Plex")
    upd = _admin_update(f"{ACCESS_APPROVE}:{ask_id}")
    assert await invite_access_start(upd, ctx) == INV_LIBS
    version = ctx.user_data["inv_version"]
    await invite_libs_done(_admin_update(f"invd:{version}"), ctx)
    send = _admin_update(f"invgo:{version}")
    await invite_send(send, ctx)
    return send.callback_query.edits[-1]["text"]


async def test_a_refused_second_invite_finishes_an_ask_with_no_listed_share(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [])
    ctx = _ctx(fresh_store)
    text = await _refused_invite(fresh_store, ctx, ask_id)
    assert "closed the ask and told them to accept an Invite Plex emailed" in text
    assert _status(fresh_store) == "approved"
    dm = ctx.bot.send_message.call_args.kwargs
    assert dm["chat_id"] == STRANGER
    assert "accept it first, then /link again" in dm["text"]


async def test_a_refused_invite_says_when_the_person_was_not_reached(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [])
    ctx = _ctx(fresh_store)
    ctx.bot.send_message.side_effect = TelegramError("blocked")
    text = await _refused_invite(fresh_store, ctx, ask_id)
    assert ("couldn't message them: tell them to accept an Invite Plex "
            "emailed them") in text
    assert "told them" not in text
    edited = ctx.bot.edit_message_text.call_args.kwargs["text"]
    assert "if Plex emailed them an Invite, they need to accept it" in edited


async def test_a_refused_invite_for_a_share_accepted_meanwhile_closes_the_ask(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [])
    ctx = _ctx(fresh_store)
    ctx.bot_data["plex"].list_shares.side_effect = [[], [ACCEPTED]]
    text = await _refused_invite(fresh_store, ctx, ask_id)
    assert "already has access" in text
    assert "I closed the ask and told them" in text
    assert "/uninvite" not in text
    assert _status(fresh_store) == "approved"
    dm = ctx.bot.send_message.call_args.kwargs
    assert dm["chat_id"] == STRANGER
    assert "already have access" in dm["text"]


@pytest.mark.parametrize("method", ["get_access_ask", "decide_access_ask"])
async def test_a_refused_invite_says_when_the_ask_could_not_be_closed(
        fresh_store, monkeypatch, method):
    ask_id, _ = await _sent_ask(fresh_store, [])
    ctx = _ctx(fresh_store)
    real = getattr(fresh_store, method)

    async def fail_at_send(*args):
        if ctx.bot_data["plex"].invite_to_server.await_count:
            raise sqlite3.OperationalError("locked")
        return await real(*args)

    monkeypatch.setattr(fresh_store, method, fail_at_send)
    text = await _refused_invite(fresh_store, ctx, ask_id)
    assert "couldn't close the ask" in text
    assert _status(fresh_store) == "open"


@pytest.mark.parametrize("failing", ["get_owned_server", "list_shares"])
async def test_a_failed_share_listing_keeps_the_refusal_and_ask(fresh_store,
                                                                failing):
    await _link_admin(fresh_store)
    ctx = _ctx(fresh_store, shares=[PENDING])
    getattr(ctx.bot_data["plex"], failing).side_effect = RuntimeError("down")
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(
        side_effect=PermanentAPIError("Access denied.", status_code=403,
                                      service="Seerr"))
    await link_flow._finalize_link(_stranger_update(ACCOUNT_LINK), ctx,
                                   "fresh-tok")
    kw = ctx.bot.send_message.call_args.kwargs
    assert "isn't shared on this server" in kw["text"]
    assert ("🙋 Ask for access", ACCESS_ASK) in _buttons(kw["reply_markup"])


async def test_the_plain_refusal_says_to_accept_an_invite_email_first(
        fresh_store):
    await _link_admin(fresh_store)
    _, kw = await _refused_link(fresh_store, [])
    assert "If Plex emailed you an Invite, accept it first" in kw["text"]


async def test_after_a_refused_second_invite_the_refusal_names_the_answered_ask(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [])
    await _refused_invite(fresh_store, _ctx(fresh_store), ask_id)
    ctx, kw = await _refused_link(fresh_store, [])
    assert "The Admin already answered your ask" in kw["text"]
    assert "accept it first" in kw["text"]
    assert "invite you" not in kw["text"]
    assert ("🙋 Ask for access", ACCESS_ASK) in _buttons(kw["reply_markup"])
    assert "access_ask" in ctx.user_data


async def test_an_answered_ask_for_another_plex_account_keeps_the_refusal(
        fresh_store):
    ask_id, _ = await _sent_ask(fresh_store, [])
    await _refused_invite(fresh_store, _ctx(fresh_store), ask_id)
    ctx = _ctx(fresh_store)
    ctx.bot_data["plex"].get_account.return_value = PlexAccount(
        username="second", email="second@example.com")
    _, kw = await _refused_link(fresh_store, [], ctx=ctx)
    assert "isn't shared on this server" in kw["text"]
