"""Admin role edges (#182): the Admin's request list and Decline of another
User's pending Request, the Auto-fix picker without the Admin, the former
Admin's command menu, and the Admin Hub rendering only for the Admin."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import app as app_mod
from bot.admin_hub import ADMIN_HUB
from bot.callback_prefixes import ADMIN_SETTINGS
from bot.hub import hub_open_callback
from bot.link_flow import _finalize_link
from bot.requests_cmd import cmd_requests, rq_list_cancel
from bot.requests_hub import render_requests_hub
from bot.settings_admin import settings_card
from seerr import REQUEST_STATUS_PENDING, RequestListItem
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
USER = 42
OWN_SEERR = 3
OTHER_SEERR = 7
LIST = "allowed_autofix_telegram_ids"
PICKER = f"{ADMIN_SETTINGS}:autofix:{LIST}"


def _pending(rid, requester_id):
    return RequestListItem(
        id=rid, status=REQUEST_STATUS_PENDING, media_type="movie",
        tmdb_id=550, created_at="2026-08-16T10:00:00.000Z",
        requested_by="someone", requested_by_id=requester_id)


def _admin_ctx(info):
    ctx = make_ctx(admin_id=ADMIN,
                   link=make_link(telegram_id=ADMIN, seerr_id=OWN_SEERR))
    seerr = ctx.bot_data["seerr"]
    seerr.get_request.side_effect = None
    seerr.get_request.return_value = info
    seerr.decline_request = AsyncMock()
    seerr.list_requests.return_value = ([], 0)
    return ctx


def _cbs(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


# --- My requests for the Admin -----------------------------------------------

async def test_the_requests_hub_calls_the_admins_list_all_requests_and_a_users_my_requests():
    admin = await render_requests_hub(make_update(text="", user_id=ADMIN),
                                      make_ctx(admin_id=ADMIN))
    user = await render_requests_hub(make_update(text="", user_id=USER),
                                     make_ctx(admin_id=ADMIN))
    assert "📥 All requests" in [b.text for b in admin.buttons]
    assert "My requests" not in admin.text and "your requests" not in admin.text
    assert "📥 My requests" in [b.text for b in user.buttons]


async def test_the_admin_list_marks_another_users_pending_request_as_a_decline_and_their_own_as_cancel():
    ctx = make_ctx(admin_id=ADMIN,
                   link=make_link(telegram_id=ADMIN, seerr_id=OWN_SEERR))
    ctx.bot_data["seerr"].list_requests.return_value = (
        [_pending(12, OTHER_SEERR), _pending(13, OWN_SEERR)], 2)
    upd = make_update(text="/requests", user_id=ADMIN)
    await cmd_requests(upd, ctx)
    buttons = dict((d, t) for t, d in _cbs(
        upd.effective_message.reply_calls[-1]["reply_markup"]))
    assert buttons["rqlc:12"].startswith("🚫")
    assert buttons["rqlc:13"].startswith("❌")


async def test_the_admin_declining_another_users_pending_request_declines_it_and_says_they_are_told():
    ctx = _admin_ctx(_pending(12, OTHER_SEERR))
    seerr = ctx.bot_data["seerr"]
    upd = make_update(callback_data="rqlc:12", user_id=ADMIN)
    await rq_list_cancel(upd, ctx)
    seerr.decline_request.assert_awaited_once_with(12)
    seerr.delete_request.assert_not_awaited()
    text = upd.callback_query.edits[-1]["text"]
    assert "declined" in text and "told" in text
    # Their card is left to Seerr's decline event, not painted as cancelled.
    ctx.bot_data["store"].delete_progress_card.assert_not_awaited()
    ctx.bot.edit_message_text.assert_not_awaited()


async def test_a_failed_decline_says_so_and_does_not_delete():
    ctx = _admin_ctx(_pending(12, OTHER_SEERR))
    seerr = ctx.bot_data["seerr"]
    seerr.decline_request.side_effect = RuntimeError("seerr down")
    upd = make_update(callback_data="rqlc:12", user_id=ADMIN)
    await rq_list_cancel(upd, ctx)
    seerr.delete_request.assert_not_awaited()
    assert "Couldn't decline #12" in upd.callback_query.edits[-1]["text"]


async def test_the_admin_cancelling_their_own_pending_request_still_deletes_it():
    ctx = _admin_ctx(_pending(13, OWN_SEERR))
    seerr = ctx.bot_data["seerr"]
    upd = make_update(callback_data="rqlc:13", user_id=ADMIN)
    await rq_list_cancel(upd, ctx)
    seerr.delete_request.assert_awaited_once()
    seerr.decline_request.assert_not_awaited()


# --- the Auto-fix picker without the Admin ------------------------------------

@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


def _picker_ctx(store, users):
    ctx = make_ctx(admin_id=ADMIN,
                   bot_data_overrides={"settings_store": store})
    ctx.bot_data["store"].list_linked_users = AsyncMock(
        return_value=list(users))
    return ctx


LINKED = [(ADMIN, 1, "Admin Name"), (USER, 2, "Friend")]


def _buttons(upd):
    return [(b.text, b.callback_data) for row in
            upd.callback_query.edits[-1]["reply_markup"].inline_keyboard
            for b in row]


async def test_the_picker_does_not_list_the_admin(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    upd = make_update(callback_data=f"{PICKER}:p0", user_id=ADMIN)
    await settings_card(upd, _picker_ctx(store, LINKED))
    texts = " ".join(t for t, _d in _buttons(upd))
    assert "Friend" in texts and "Admin Name" not in texts


async def test_the_picker_ignores_a_forged_add_of_the_admin(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    upd = make_update(callback_data=f"{PICKER}:a{ADMIN}", user_id=ADMIN)
    await settings_card(upd, _picker_ctx(store, LINKED))
    assert ADMIN not in store.settings.allowed_autofix_telegram_ids


async def test_the_page_count_leaves_the_admin_out_and_the_stored_admin_id_stays(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    store.settings.allowed_autofix_telegram_ids = [ADMIN, USER]
    ctx = _picker_ctx(store, LINKED)
    upd = make_update(callback_data=f"{ADMIN_SETTINGS}:autofix", user_id=ADMIN)
    await settings_card(upd, ctx)
    label = next(t for t, d in _buttons(upd) if d.endswith(f"{LIST}:p0"))
    assert "(1)" in label
    # Cleaning up not-Linked ids and a tap on the Friend keep the Admin id.
    upd = make_update(callback_data=f"{PICKER}:r{USER}", user_id=ADMIN)
    await settings_card(upd, ctx)
    assert store.settings.allowed_autofix_telegram_ids == [ADMIN]


async def test_the_picker_does_not_call_the_stored_admin_id_no_longer_linked(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    store.settings.allowed_autofix_telegram_ids = [ADMIN]
    upd = make_update(callback_data=f"{PICKER}:p0", user_id=ADMIN)
    await settings_card(upd, _picker_ctx(store, LINKED))
    assert not any("no longer Linked" in t or d.endswith(":c0")
                   for t, d in _buttons(upd))


async def test_the_admins_own_link_is_not_added_to_the_auto_fix_list(tmp_path):
    cfg = SettingsStore(tmp_path / "settings.json")
    cfg.settings.autofix_add_new_linked = True
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["settings_store"] = cfg
    ctx.bot_data["plex"] = SimpleNamespace(get_user=AsyncMock(
        return_value=SimpleNamespace(uuid="u1", username="plexname")))
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(return_value=(7, "Name"))
    ctx.bot_data["store"].link_with_plex = AsyncMock()
    await _finalize_link(make_update(text="", user_id=ADMIN), ctx, "tok")
    assert cfg.settings.allowed_autofix_telegram_ids == []
    await _finalize_link(make_update(text="", user_id=USER), ctx, "tok")
    assert cfg.settings.allowed_autofix_telegram_ids == [USER]


# --- the former Admin's command menu ------------------------------------------

async def _settings_changed(monkeypatch, *, new_admin, delete):
    async def noop(*a, **k):
        return None

    async def checks(app):
        return {}

    async def runner(*a, **k):
        return object()

    seen = {}
    for name, fn in (("_register_commands", noop), ("_register_profile", noop),
                     ("attach_webhook", lambda *a, **k: None),
                     ("attach_webui", lambda *a, **k: seen.update(k)),
                     ("start_http_server", runner), ("_check_connections", checks),
                     ("announce_whats_new", noop), ("resume_broadcasts", noop)):
        monkeypatch.setattr(app_mod, name, fn)
    monkeypatch.setattr(app_mod, "format_status", lambda summary: "")
    exits = []
    monkeypatch.setattr(app_mod, "register_log_secret", lambda secret: None)
    monkeypatch.setattr(app_mod, "_build_clients_from_settings",
                        lambda app: None)
    monkeypatch.setattr(app_mod, "schedule_clean_exit",
                        lambda delay: exits.append(delay))
    settings = SimpleNamespace(telegram_bot_token="t", admin_telegram_id=ADMIN,
                               webhook_secret="", usher_public_url="")
    store = SimpleNamespace(
        prune_autofix_history=AsyncMock(return_value=(0, 0)),
        count_decrypt_failures=AsyncMock(return_value=0),
        get=AsyncMock(return_value=None))
    app = SimpleNamespace(
        bot=SimpleNamespace(send_message=AsyncMock(), delete_my_commands=delete),
        bot_data={"settings_store": SimpleNamespace(settings=settings),
                  "store": store, "admin_id": ADMIN, "session_secret": "s",
                  "data_dir": Path("."), "settings_path": Path("."),
                  "db_path": ".", "trusted_proxies": [], "http_port": 8080,
                  "http_bind": "127.0.0.1"})
    await app_mod._post_init(app)
    settings.admin_telegram_id = new_admin
    await seen["on_settings_changed"]()
    return exits


async def test_changing_the_admin_id_deletes_the_old_admin_chats_command_scope(monkeypatch):
    delete = AsyncMock()
    exits = await _settings_changed(monkeypatch, new_admin=555, delete=delete)
    assert delete.await_args.kwargs["scope"].chat_id == ADMIN
    assert exits == [2.0]


async def test_a_failed_scope_delete_never_stops_the_admin_id_change(monkeypatch):
    delete = AsyncMock(side_effect=RuntimeError("telegram down"))
    exits = await _settings_changed(monkeypatch, new_admin=555, delete=delete)
    assert delete.await_count == 1
    assert exits == [2.0]


async def test_an_unchanged_admin_id_deletes_no_scope(monkeypatch):
    delete = AsyncMock()
    await _settings_changed(monkeypatch, new_admin=ADMIN, delete=delete)
    delete.assert_not_awaited()


# --- the Admin Hub renders only for the Admin ---------------------------------

async def test_a_forged_admin_hub_open_from_a_user_renders_nothing():
    ctx = make_ctx(admin_id=ADMIN)
    upd = make_update(callback_data=f"hubo:{ADMIN_HUB}", user_id=USER)
    await hub_open_callback(upd, ctx)
    assert upd.callback_query.edits == []
    assert upd.effective_message.reply_calls == []


async def test_the_admin_opening_the_admin_hub_gets_it():
    ctx = make_ctx(admin_id=ADMIN)
    upd = make_update(callback_data=f"hubo:{ADMIN_HUB}", user_id=ADMIN)
    await hub_open_callback(upd, ctx)
    assert "Admin" in upd.callback_query.edits[-1]["text"]
