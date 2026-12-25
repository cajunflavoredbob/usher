"""A change to the Auto-fix list or Allow all users made in the bot (Settings
card, Share card, "Add new Linked users to the Auto-fix list" at Link time)
reaches the offer, the run-time re-check and /help at once, with no restart."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot import app as app_mod
from bot import ticket_flow
from bot.callback_prefixes import ADMIN_SETTINGS, SHARE_AUTOFIX
from bot.help import can_autofix
from bot.invite_flow import share_autofix
from bot.link_flow import _finalize_link
from bot.settings_admin import settings_card
from bot.settings_save import refresh_autofix
from bot.ticket_flow import ticket_description
from fix_result import FixResult
from plex import PlexShare
from seerr import CreatedIssue
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
USER = 42
OTHER = 43
AUTOFIX = f"{ADMIN_SETTINGS}:autofix"
LIST = "allowed_autofix_telegram_ids"
SHARE_ID = 71
MEDIA = {"type": "movie", "tmdb_id": 5, "seerr_media_id": 15,
         "title": "Movie", "year": "2026"}


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


def _ctx(store, listed=()):
    store.settings.allowed_autofix_telegram_ids = list(listed)
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER),
                   bot_data_overrides={"settings_store": store})
    refresh_autofix(ctx.bot_data)  # the startup fill
    b = ctx.bot_data
    b["store"].list_linked_users = AsyncMock(
        return_value=[(USER, 7, "Friend"), (OTHER, 8, "Other")])
    b["store"].find_by_plex_username = AsyncMock(
        return_value=make_link(telegram_id=USER, plex_username="friendplex"))
    b["store"].link_with_plex = AsyncMock()
    b["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    b["seerr"].login_with_plex = AsyncMock(return_value=(7, "Name"))
    b["plex"] = AsyncMock()
    b["plex"].get_user = AsyncMock(
        return_value=SimpleNamespace(uuid="u1", username="plexname", id=None))
    b["plex"].get_owned_server.return_value = ("machine-1", "server1")
    b["plex"].list_shares.return_value = [
        PlexShare(id=SHARE_ID, email="friend@example.com",
                  username="friendplex", accepted=True, all_libraries=True,
                  libraries=())]
    b["store"].log_autofix = AsyncMock(return_value=1)
    b["http_port"] = 8765
    return ctx


async def _picker(ctx, verb, tg=USER):
    upd = make_update(callback_data=f"{AUTOFIX}:{LIST}:{verb}{tg}",
                      user_id=ADMIN)
    await settings_card(upd, ctx)


async def _allow_all(ctx, on):
    upd = make_update(
        callback_data=f"{AUTOFIX}:autofix_allow_all:{int(on)}", user_id=ADMIN)
    await settings_card(upd, ctx)


async def _share_tap(ctx, verb):
    upd = make_update(
        callback_data=f"{SHARE_AUTOFIX}:{SHARE_ID}:{verb}:{USER}",
        user_id=ADMIN)
    await share_autofix(upd, ctx)


async def _offered(ctx) -> bool:
    ctx.user_data.clear()
    ctx.user_data.update({"issue_type": 1, "media": dict(MEDIA),
                          "description": "no sound"})
    upd = make_update(text="no sound", user_id=USER)
    await ticket_description(upd, ctx)
    last = upd.effective_message.reply_calls[-1]
    markup = last.get("reply_markup")
    labels = ([b.text for row in markup.inline_keyboard for b in row]
              if markup else [])
    return "✅ Try auto-fix" in labels


async def _confirm_runs(ctx) -> bool:
    ctx.user_data.clear()
    ctx.user_data.update({"issue_type": 1, "media": dict(MEDIA),
                          "description": "no sound"})
    run = AsyncMock(return_value=FixResult.success("ok", steps_done=["delete"]))
    upd = make_update(callback_data="x", user_id=USER)
    with patch.object(ticket_flow, "run_arr_action", run):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    return run.await_count == 1


async def _all_three(ctx) -> tuple[bool, bool, bool]:
    return (await _offered(ctx), await _confirm_runs(ctx),
            can_autofix(ctx.bot_data, USER))


async def test_unticking_a_user_in_the_settings_card_takes_the_offer_the_re_check_and_help_away(store):
    ctx = _ctx(store, listed=[USER])
    assert await _all_three(ctx) == (True, True, True)
    await _picker(ctx, "r")
    assert await _all_three(ctx) == (False, False, False)


async def test_ticking_a_user_in_the_settings_card_gives_the_offer_the_re_check_and_help(store):
    ctx = _ctx(store, listed=[OTHER])
    assert await _all_three(ctx) == (False, False, False)
    await _picker(ctx, "a")
    assert await _all_three(ctx) == (True, True, True)


async def test_allow_all_users_turned_on_in_the_bot_reaches_a_user_off_the_list(store):
    ctx = _ctx(store, listed=[OTHER])
    await _allow_all(ctx, True)
    assert await _all_three(ctx) == (True, True, True)


async def test_allow_all_users_turned_off_in_the_bot_takes_it_from_a_user_off_the_list(store):
    ctx = _ctx(store, listed=[OTHER])
    await _allow_all(ctx, True)
    await _allow_all(ctx, False)
    assert await _all_three(ctx) == (False, False, False)


async def test_switching_auto_fix_off_on_a_share_card_takes_it_away(store):
    ctx = _ctx(store, listed=[USER])
    await _share_tap(ctx, "r")
    assert await _all_three(ctx) == (False, False, False)


async def test_switching_auto_fix_on_on_a_share_card_gives_it(store):
    ctx = _ctx(store, listed=[OTHER])
    await _share_tap(ctx, "a")
    assert await _all_three(ctx) == (True, True, True)


async def test_a_new_link_added_to_the_list_at_link_time_can_auto_fix_at_once(store):
    ctx = _ctx(store, listed=[OTHER])
    store.settings.autofix_add_new_linked = True
    ctx.bot_data["store"].get = AsyncMock(return_value=None)
    await _finalize_link(make_update(text="", user_id=USER), ctx, "tok")
    ctx.bot_data["store"].get = AsyncMock(return_value=make_link(telegram_id=USER))
    assert store.settings.allowed_autofix_telegram_ids == [OTHER, USER]
    assert await _all_three(ctx) == (True, True, True)


async def test_an_empty_list_after_a_bot_save_still_means_the_admin_alone(store):
    ctx = _ctx(store, listed=[USER])
    await _picker(ctx, "r")
    assert ctx.bot_data["allowlist"] == {ADMIN}


async def test_a_failed_save_in_the_settings_card_leaves_the_values_as_they_were(store, monkeypatch):
    ctx = _ctx(store, listed=[USER])
    monkeypatch.setattr(store, "save_async", AsyncMock(return_value=False))
    await _picker(ctx, "r")
    assert await _all_three(ctx) == (True, True, True)


async def test_a_failed_save_at_link_time_leaves_the_values_as_they_were(store, monkeypatch):
    ctx = _ctx(store, listed=[OTHER])
    store.settings.autofix_add_new_linked = True
    monkeypatch.setattr(store, "save_async", AsyncMock(return_value=False))
    ctx.bot_data["store"].get = AsyncMock(return_value=None)
    await _finalize_link(make_update(text="", user_id=USER), ctx, "tok")
    assert store.settings.allowed_autofix_telegram_ids == [OTHER]
    assert ctx.bot_data["allowlist"] == {OTHER}
    assert ctx.bot_data["autofix_allow_all"] is False


def test_the_panel_reload_refreshes_the_list_and_allow_all_users(store):
    ctx = _ctx(store, listed=[OTHER])
    assert ctx.bot_data["allowlist"] == {OTHER}
    store.settings.allowed_autofix_telegram_ids = [USER]
    store.settings.autofix_allow_all = True
    app_mod._build_clients_from_settings(
        SimpleNamespace(bot_data=ctx.bot_data))
    assert ctx.bot_data["allowlist"] == {USER}
    assert ctx.bot_data["autofix_allow_all"] is True
