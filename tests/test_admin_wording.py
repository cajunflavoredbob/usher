"""Wording for the Admin ("you", not "the Admin") and no DM about what the
person just did themselves (#176)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import app as app_mod
from bot.alarms import plex_state
from bot.reminder_marks import (COMMENT, RESOLVE, mark_own_action,
                                take_own_action)
from bot.reminder_marks import own_action
from bot.shared import require_seerr
from http_util import AmbiguousWriteError, APIError, TransientAPIError
from seerr import PlexTokenInvalidError
from bot.tickets import Origin, _post_reply, tk_close_direct
from bot.webhook_handlers import handle_seerr_comment, handle_seerr_resolved
from tests._handler_harness import make_ctx, make_link, make_update
from tests.test_webhook_issue_routing import (
    ADMIN_TG, REPORTER_TG, VICTIM_SID, _app, _issue, _payload, _sent)

ADMIN = 999


# --- plex_state: the Admin is "you" ------------------------------------------


async def test_plex_state_no_token_note_says_you():
    ctx = make_ctx(admin_id=ADMIN, link=None)
    ctx.bot_data["plex"] = object()
    online, note = await plex_state(ctx)
    assert online is None
    assert "the Admin" not in note and "you" in note


async def test_plex_state_no_server_note_says_you():
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=ADMIN))
    ctx.bot_data["plex"] = SimpleNamespace(
        get_owned_server_online=AsyncMock(side_effect=LookupError("none")))
    online, note = await plex_state(ctx)
    assert "the Admin" not in note and "you linked" in note


# --- restart DM --------------------------------------------------------------


async def _restart_text(monkeypatch, link):
    sent: list[str] = []

    async def noop(*a, **k):
        return None

    async def send(**kwargs):
        sent.append(kwargs["text"])

    async def checks(app):
        return {}

    async def runner(*a, **k):
        return object()

    for name, fn in (("_register_commands", noop), ("_register_profile", noop),
                     ("attach_webhook", lambda *a, **k: None),
                     ("attach_webui", lambda *a, **k: None),
                     ("start_http_server", runner), ("_check_connections", checks),
                     ("announce_whats_new", noop), ("resume_broadcasts", noop)):
        monkeypatch.setattr(app_mod, name, fn)
    monkeypatch.setattr(app_mod, "format_status", lambda summary: "")
    settings = SimpleNamespace(telegram_bot_token="t", admin_telegram_id=ADMIN,
                               webhook_secret="", usher_public_url="")
    store = SimpleNamespace(
        prune_autofix_history=AsyncMock(return_value=(0, 0)),
        count_decrypt_failures=AsyncMock(return_value=0),
        get=AsyncMock(return_value=link))
    app = SimpleNamespace(
        bot=SimpleNamespace(send_message=send),
        bot_data={"settings_store": SimpleNamespace(settings=settings),
                  "store": store, "admin_id": ADMIN, "session_secret": "s",
                  "data_dir": Path("."), "settings_path": Path("."),
                  "db_path": ".", "trusted_proxies": [], "http_port": 8080,
                  "http_bind": "127.0.0.1"})
    await app_mod._post_init(app)
    return sent[0]


async def test_restart_dm_says_nothing_about_link_when_the_admin_is_linked(
        monkeypatch):
    text = await _restart_text(monkeypatch, make_link(telegram_id=ADMIN))
    assert "/link" not in text and "Plex" not in text


async def test_restart_dm_says_tickets_invite_and_shares_need_the_link_when_not(
        monkeypatch):
    text = await _restart_text(monkeypatch, None)
    assert "Tickets, Invite and Shares need your Link" in text
    assert "/link" in text


# --- command menu ------------------------------------------------------------


def test_admin_menu_tickets_entry_is_not_the_users_wording():
    admin = dict(app_mod._ADMIN_BOT_COMMANDS)["tickets"]
    user = dict(app_mod._BOT_COMMANDS)["tickets"]
    assert admin != user and "report a problem" in admin
    assert "every" in admin or "all" in admin


# --- Seerr not set up --------------------------------------------------------


def _no_seerr_ctx():
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"] = None
    return ctx


async def test_admin_in_a_group_does_not_get_the_panel_address():
    ctx = _no_seerr_ctx()
    upd = make_update(text="/tickets", user_id=ADMIN, chat_id=-500)
    upd.effective_chat.type = "group"
    assert await require_seerr(upd, ctx) is None
    text = upd.effective_message.reply_calls[0]["text"]
    assert "/admin" not in text and "<host>" not in text
    assert "ask the admin" not in text


async def test_admin_in_private_gets_the_panel_address():
    ctx = _no_seerr_ctx()
    upd = make_update(text="/tickets", user_id=ADMIN, chat_id=ADMIN)
    await require_seerr(upd, ctx)
    assert "/admin" in upd.effective_message.reply_calls[0]["text"]


# --- unanswered Auto-fixed Ticket of the Admin -------------------------------


@pytest.mark.parametrize("who, again", [(ADMIN, False), (REPORTER_TG, True)])
async def test_auto_close_notice_words_the_admins_own_ticket_for_the_admin(
        fresh_store, who, again):
    from bot.ticket_followup_job import _auto_close
    await fresh_store.add_ticket_followup(
        ticket_id=7, user_id=who, chat_id=who, label="Movie (2026)",
        filed_at="2030-06-01 12:00:00", autofix_ran=True, pending_id=3)
    row = await fresh_store.get_ticket_followup(7)
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = fresh_store
    ctx.application.bot_data["store"] = fresh_store
    await _auto_close(ctx.application, fresh_store, row,
                      datetime(2030, 6, 8), 7)
    text = ctx.bot.send_message.await_args.kwargs["text"]
    assert ("/issue" in text) is again
    assert "closed ticket #7" in text


# --- no DM about one's own close or comment ----------------------------------


async def test_resolved_without_a_mark_still_tells_both():
    app = _app(_issue())
    await handle_seerr_resolved(app, _payload(reporter="reporterplex"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_resolved_by_the_reporter_in_the_bot_does_not_dm_them_again():
    app = _app(_issue())
    mark_own_action(app.bot_data, RESOLVE, 42, REPORTER_TG)
    await handle_seerr_resolved(app, _payload(reporter="reporterplex"))
    assert _sent(app) == [ADMIN_TG]


async def test_resolved_by_the_admin_in_the_bot_does_not_dm_the_admin():
    app = _app(_issue())
    mark_own_action(app.bot_data, RESOLVE, 42, ADMIN_TG)
    await handle_seerr_resolved(app, _payload(reporter="reporterplex"))
    assert _sent(app) == [REPORTER_TG]


async def test_a_resolve_mark_is_used_once():
    app = _app(_issue())
    mark_own_action(app.bot_data, RESOLVE, 42, ADMIN_TG)
    await handle_seerr_resolved(app, _payload(reporter="reporterplex"))
    app.bot.send_message.reset_mock()
    await handle_seerr_resolved(app, _payload(reporter="reporterplex"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_comment_by_the_admin_in_the_bot_from_another_account_does_not_dm_them():
    app = _app(_issue(commenter_id=VICTIM_SID))
    mark_own_action(app.bot_data, COMMENT, 42, ADMIN_TG, text="hello")
    await handle_seerr_comment(app, _payload(reporter="reporterplex",
                                             commenter="Someone"))
    assert _sent(app) == [REPORTER_TG]


async def test_comment_from_someone_else_still_dms_the_admin_despite_a_mark_for_other_text():
    app = _app(_issue(commenter_id=VICTIM_SID))
    mark_own_action(app.bot_data, COMMENT, 42, ADMIN_TG, text="other words")
    await handle_seerr_comment(app, _payload(reporter="reporterplex",
                                             commenter="Someone"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


def test_a_mark_runs_out(monkeypatch):
    import time
    bd: dict = {}
    mark_own_action(bd, RESOLVE, 5, 1)
    real = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: real + 301)
    assert take_own_action(bd, RESOLVE, 5) is None


# --- the bot marks before it calls Seerr -------------------------------------


async def test_the_admins_close_marks_the_ticket_before_the_close_call():
    ctx = make_ctx(admin_id=ADMIN)
    seen = []

    async def resolve(ticket_id, as_plex_token=None):
        seen.append(take_own_action(ctx.bot_data, RESOLVE, ticket_id))

    ctx.bot_data["seerr"].resolve_issue = resolve
    await tk_close_direct(make_update(callback_data="tkcd:42", user_id=ADMIN),
                          ctx)
    assert seen == [ADMIN]


async def test_the_admins_reply_marks_its_text_before_the_comment_call():
    ctx = make_ctx(admin_id=ADMIN, user_data={"tk_reply_id": 42,
                                              "tk_reply_chat": 100})
    seen = []

    async def comment(ticket_id, text, as_plex_token=None):
        seen.append(take_own_action(ctx.bot_data, COMMENT, ticket_id,
                                    text=text))

    ctx.bot_data["seerr"].add_issue_comment = comment
    await _post_reply(make_update(text="hi there", user_id=ADMIN), ctx, 42,
                      "hi there", False, Origin.LIST)
    assert seen == [ADMIN]


# --- resolve_flow marks, and a failed call takes its mark back ---------------


async def test_the_reporters_close_marks_the_ticket_before_the_close_call():
    from bot.resolve_flow import close_as_reporter
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER_TG))
    seen = []

    async def resolve(ticket_id, as_plex_token=None):
        seen.append(take_own_action(ctx.bot_data, RESOLVE, ticket_id))

    ctx.bot_data["seerr"].resolve_issue = resolve
    upd = make_update(callback_data="x", user_id=REPORTER_TG)
    await close_as_reporter(upd, ctx, 42, "tok")
    assert seen == [REPORTER_TG]


async def test_the_resumed_close_and_comment_mark_before_their_calls():
    from bot.resolve_flow import _resume_resolve_close, _resume_resolve_comment
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER_TG))
    seen = []

    async def resolve(ticket_id, as_plex_token=None):
        seen.append(take_own_action(ctx.bot_data, RESOLVE, ticket_id))

    async def comment(ticket_id, text, as_plex_token=None):
        seen.append(take_own_action(ctx.bot_data, COMMENT, ticket_id,
                                    text=text))

    ctx.bot_data["seerr"].resolve_issue = resolve
    ctx.bot_data["seerr"].add_issue_comment = comment
    upd = make_update(text="x", user_id=REPORTER_TG)
    await _resume_resolve_close(upd, ctx, {"ticket_id": 42})
    await _resume_resolve_comment(upd, ctx, {"ticket_id": 42, COMMENT: "c"})
    assert seen == [REPORTER_TG, REPORTER_TG]


async def test_a_failed_close_takes_its_mark_back():
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER_TG))
    ctx.bot_data["seerr"].resolve_issue = AsyncMock(side_effect=APIError("no", status_code=403))
    from bot.resolve_flow import _resume_resolve_close
    await _resume_resolve_close(make_update(text="x", user_id=REPORTER_TG),
                                ctx, {"ticket_id": 42})
    assert take_own_action(ctx.bot_data, RESOLVE, 42) is None


async def test_a_failed_comment_takes_its_mark_back():
    from bot.resolve_flow import _resume_resolve_comment
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER_TG))
    ctx.bot_data["seerr"].add_issue_comment = AsyncMock(
        side_effect=APIError("no", status_code=403))
    await _resume_resolve_comment(make_update(text="x", user_id=REPORTER_TG),
                                  ctx, {"ticket_id": 42, COMMENT: "c"})
    assert take_own_action(ctx.bot_data, COMMENT, 42, text="c") is None


async def test_a_failed_admin_close_in_tickets_takes_its_mark_back():
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"].resolve_issue = AsyncMock(side_effect=APIError("no", status_code=403))
    await tk_close_direct(make_update(callback_data="tkcd:42", user_id=ADMIN),
                          ctx)
    assert take_own_action(ctx.bot_data, RESOLVE, 42) is None


# --- when a failed call takes its mark back ----------------------------------


@pytest.mark.parametrize("exc, kept", [
    (APIError("no", status_code=403), False),
    (APIError("no", status_code=400), False),
    (PlexTokenInvalidError(), False),
    (AmbiguousWriteError(), True),
    (APIError("down", status_code=502), True),
    (TransientAPIError("slow"), True),
    (RuntimeError("dropped"), True),
])
def test_only_a_certain_no_takes_the_mark_back(exc, kept):
    bd: dict = {}
    with pytest.raises(type(exc)):
        with own_action(bd, RESOLVE, 5, 1):
            raise exc
    assert (take_own_action(bd, RESOLVE, 5) == 1) is kept


def test_adding_a_mark_drops_expired_ones(monkeypatch):
    import time
    bd: dict = {}
    mark_own_action(bd, RESOLVE, 5, 1)
    real = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: real + 301)
    mark_own_action(bd, RESOLVE, 6, 1)
    assert len(bd["own_action_marks"]) == 1


async def test_a_timed_out_close_keeps_its_mark():
    from bot.resolve_flow import _resume_resolve_close
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER_TG))
    ctx.bot_data["seerr"].resolve_issue = AsyncMock(
        side_effect=AmbiguousWriteError())
    await _resume_resolve_close(make_update(text="x", user_id=REPORTER_TG),
                                ctx, {"ticket_id": 42})
    assert take_own_action(ctx.bot_data, RESOLVE, 42) == REPORTER_TG
