"""Tests for "Add new Linked users to the Auto-fix list": a completed Link
adds the person's Telegram ID to the Auto-fix list when the setting is on."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.link_flow import _finalize_link
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_link, make_update


@pytest.fixture
def cfg(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


def _ctx(cfg, *, existing_link=None):
    ctx = make_ctx(link=existing_link)
    ctx.bot_data["settings_store"] = cfg
    ctx.bot_data["plex"] = SimpleNamespace(get_user=AsyncMock(
        return_value=SimpleNamespace(uuid="u1", username="plexname", id=None)))
    ctx.bot_data["seerr"].login_with_plex = AsyncMock(return_value=(7, "Name"))
    ctx.bot_data["store"].link_with_plex = AsyncMock()
    return ctx


async def _link(ctx, tg=42):
    await _finalize_link(make_update(text="", user_id=tg), ctx, "tok")


async def test_a_new_link_adds_the_telegram_id_when_the_setting_is_on_and_saves_it(cfg):
    cfg.settings.autofix_add_new_linked = True
    cfg.settings.allowed_autofix_telegram_ids = [5]
    await _link(_ctx(cfg))
    assert cfg.settings.allowed_autofix_telegram_ids == [5, 42]
    assert SettingsStore(cfg.path).settings.allowed_autofix_telegram_ids == [5, 42]


async def test_a_new_link_changes_nothing_on_the_list_when_the_setting_is_off(cfg):
    cfg.settings.allowed_autofix_telegram_ids = [5]
    await _link(_ctx(cfg))
    assert cfg.settings.allowed_autofix_telegram_ids == [5]


async def test_linking_someone_already_on_the_list_adds_no_duplicate(cfg):
    cfg.settings.autofix_add_new_linked = True
    cfg.settings.allowed_autofix_telegram_ids = [42, 5]
    await _link(_ctx(cfg))
    assert cfg.settings.allowed_autofix_telegram_ids == [42, 5]


async def test_a_person_who_unlinks_and_links_again_is_added_again_after_the_admin_removed_them(cfg):
    cfg.settings.autofix_add_new_linked = True
    await _link(_ctx(cfg))
    cfg.settings.allowed_autofix_telegram_ids = []  # the Admin removes them
    await _link(_ctx(cfg))  # unlinked meanwhile: no Link exists
    assert cfg.settings.allowed_autofix_telegram_ids == [42]


async def test_signing_in_again_on_an_existing_link_does_not_re_add_a_removed_person(cfg):
    cfg.settings.autofix_add_new_linked = True
    cfg.settings.allowed_autofix_telegram_ids = []
    await _link(_ctx(cfg, existing_link=make_link(telegram_id=42)))
    assert cfg.settings.allowed_autofix_telegram_ids == []


@pytest.mark.parametrize("failure", [
    {"side_effect": OSError("disk full")}, {"return_value": False}])
async def test_a_failed_settings_save_leaves_the_list_as_it_was_and_the_link_stands(
        cfg, failure):
    cfg.settings.autofix_add_new_linked = True
    cfg.settings.allowed_autofix_telegram_ids = [5]
    cfg.save_async = AsyncMock(**failure)
    ctx = _ctx(cfg)
    await _link(ctx)
    assert cfg.settings.allowed_autofix_telegram_ids == [5]
    ctx.bot_data["store"].link_with_plex.assert_awaited_once()
    assert "Linked as" in ctx.bot.send_message.call_args_list[0].kwargs["text"]


async def test_a_failed_save_keeps_a_person_the_admin_ticked_while_the_save_ran(cfg):
    cfg.settings.autofix_add_new_linked = True
    cfg.settings.allowed_autofix_telegram_ids = [5]

    async def fail_after_the_admin_ticks_another_person():
        cfg.settings.allowed_autofix_telegram_ids = [
            *cfg.settings.allowed_autofix_telegram_ids, 99]
        raise OSError("disk full")

    cfg.save_async = fail_after_the_admin_ticks_another_person
    ctx = _ctx(cfg)
    await _link(ctx)
    assert cfg.settings.allowed_autofix_telegram_ids == [5, 42, 99]
    ctx.bot_data["store"].link_with_plex.assert_awaited_once()


async def test_a_failed_read_of_the_existing_link_adds_nobody_and_the_link_still_completes(cfg):
    cfg.settings.autofix_add_new_linked = True
    cfg.settings.allowed_autofix_telegram_ids = [5]
    ctx = _ctx(cfg)
    ctx.bot_data["store"].get = AsyncMock(side_effect=OSError("db locked"))
    await _link(ctx)
    assert cfg.settings.allowed_autofix_telegram_ids == [5]
    ctx.bot_data["store"].link_with_plex.assert_awaited_once()
    assert "Linked as" in ctx.bot.send_message.call_args_list[0].kwargs["text"]
