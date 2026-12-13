"""A Share's card in the bot (Admin Hub, Shares, tap a person) shows the
person's Auto-fix state and a button that adds or removes their Telegram ID
on the Auto-fix list, when their Plex username is on a Link."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from bot import callback_prefixes
from bot.callback_prefixes import SHARE_AUTOFIX, SHARE_VIEW
from bot.settings_save import SAVE_FAILED
from bot.invite_flow import share_autofix, share_view
from plex import PlexShare
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
PERSON = 4242
LIST = "allowed_autofix_telegram_ids"
SHARE_ID = 71


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


def _ctx(store, *, linked=True, shares=None, users=None):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=ADMIN),
                   bot_data_overrides={"settings_store": store})
    link = make_link(telegram_id=PERSON, plex_username="friendplex")
    ctx.bot_data["store"].find_by_plex_username = AsyncMock(
        return_value=link if linked else None)
    ctx.bot_data["store"].list_linked_users = AsyncMock(
        return_value=[(PERSON, 7, "Friend")] if users is None else users)
    plex = AsyncMock()
    plex.get_owned_server.return_value = ("machine-1", "server1")
    plex.list_shares.return_value = (
        [PlexShare(id=SHARE_ID, email="friend@example.com",
                   username="friendplex", accepted=True, all_libraries=True,
                   libraries=())] if shares is None else shares)
    ctx.bot_data["plex"] = plex
    return ctx


def _buttons(upd):
    return [(b.text, b.callback_data)
            for row in upd.callback_query.edits[-1]["reply_markup"]
            .inline_keyboard for b in row]


def _text(upd):
    return upd.callback_query.edits[-1]["text"]


async def _view(ctx):
    upd = make_update(callback_data=f"{SHARE_VIEW}:{SHARE_ID}", user_id=ADMIN)
    await share_view(upd, ctx)
    return upd


async def _tap(ctx, action, user_id=ADMIN, shown=PERSON,
               one_answer_only=False):
    upd = make_update(
        callback_data=f"{SHARE_AUTOFIX}:{SHARE_ID}:{action}:{shown}",
        user_id=user_id)
    upd.callback_query.one_answer_only = one_answer_only
    await share_autofix(upd, ctx)
    return upd


def _on_disk(store):
    return json.loads(store.path.read_text())


async def test_a_linked_person_not_on_the_list_shows_auto_fix_off_and_a_button_to_add_them(
        store):
    upd = await _view(_ctx(store))
    assert "Auto-fix: off" in _text(upd)
    assert ("⬜ Auto-fix", f"{SHARE_AUTOFIX}:{SHARE_ID}:a:{PERSON}") in _buttons(upd)


async def test_a_linked_person_on_the_list_shows_auto_fix_on_and_a_button_to_remove_them(
        store):
    store.settings.allowed_autofix_telegram_ids = [PERSON]
    upd = await _view(_ctx(store))
    assert "Auto-fix: on" in _text(upd)
    assert ("✅ Auto-fix", f"{SHARE_AUTOFIX}:{SHARE_ID}:r:{PERSON}") in _buttons(upd)


async def test_a_share_with_no_link_says_not_linked_yet_and_has_no_auto_fix_button(
        store):
    upd = await _view(_ctx(store, linked=False))
    assert "they have not linked yet" in _text(upd)
    assert not [d for _, d in _buttons(upd)
                if d.startswith(SHARE_AUTOFIX)]


async def test_a_share_with_no_plex_username_is_not_looked_up_and_counts_as_not_linked(
        store):
    shares = [PlexShare(id=SHARE_ID, email="pending@example.com",
                        username="", accepted=False, all_libraries=True,
                        libraries=())]
    ctx = _ctx(store, shares=shares)
    upd = await _view(ctx)
    assert "they have not linked yet" in _text(upd)
    assert not [d for _, d in _buttons(upd)
                if d.startswith(SHARE_AUTOFIX)]


async def test_the_add_tap_puts_their_telegram_id_on_the_list_and_saves_it(
        store):
    upd = await _tap(_ctx(store), "a")
    assert store.settings.allowed_autofix_telegram_ids == [PERSON]
    assert _on_disk(store)[LIST] == [PERSON]
    assert "Auto-fix: on" in _text(upd)
    assert ("✅ Auto-fix", f"{SHARE_AUTOFIX}:{SHARE_ID}:r:{PERSON}") in _buttons(upd)


async def test_the_remove_tap_takes_their_id_off_and_keeps_the_others(store):
    store.settings.allowed_autofix_telegram_ids = [5, PERSON, 6]
    upd = await _tap(_ctx(store), "r")
    assert store.settings.allowed_autofix_telegram_ids == [5, 6]
    assert _on_disk(store)[LIST] == [5, 6]
    assert "Auto-fix: off" in _text(upd)


async def test_a_stale_add_tap_when_already_on_the_list_does_not_remove_them(
        store):
    store.settings.allowed_autofix_telegram_ids = [PERSON]
    upd = await _tap(_ctx(store), "a")
    assert store.settings.allowed_autofix_telegram_ids == [PERSON]
    assert "Auto-fix: on" in _text(upd)


async def test_a_stale_remove_tap_when_already_off_the_list_does_not_add_them(
        store):
    upd = await _tap(_ctx(store), "r")
    assert store.settings.allowed_autofix_telegram_ids == []
    assert _on_disk(store).get(LIST) in (None, [])
    assert "Auto-fix: off" in _text(upd)


async def test_a_tap_for_a_share_that_is_no_longer_linked_changes_nothing(
        store):
    upd = await _tap(_ctx(store, linked=False), "a")
    assert store.settings.allowed_autofix_telegram_ids == []
    assert _on_disk(store).get(LIST) in (None, [])
    assert "they have not linked yet" in _text(upd)


async def test_a_tap_with_an_unknown_action_changes_nothing(store):
    await _tap(_ctx(store), "x")
    assert store.settings.allowed_autofix_telegram_ids == []
    assert _on_disk(store).get(LIST) in (None, [])


async def test_with_allow_all_users_on_the_card_says_everyone_can_and_the_button_still_edits_the_list(
        store):
    store.settings.autofix_allow_all = True
    ctx = _ctx(store)
    upd = await _view(ctx)
    assert "Everyone can Auto-fix" in _text(upd)
    assert ("⬜ Auto-fix", f"{SHARE_AUTOFIX}:{SHARE_ID}:a:{PERSON}") in _buttons(upd)
    upd = await _tap(ctx, "a")
    assert store.settings.allowed_autofix_telegram_ids == [PERSON]
    assert store.settings.autofix_allow_all is True
    assert "Everyone can Auto-fix" in _text(upd)
    assert ("✅ Auto-fix", f"{SHARE_AUTOFIX}:{SHARE_ID}:r:{PERSON}") in _buttons(upd)


async def test_the_auto_fix_button_refuses_anyone_but_the_admin(store):
    ctx = _ctx(store)
    upd = await _tap(ctx, "a", user_id=5)
    assert upd.callback_query.answers == [("Admin only.", True)]
    assert store.settings.allowed_autofix_telegram_ids == []


async def test_a_tap_for_a_share_that_is_gone_changes_nothing(store):
    upd = await _tap(_ctx(store, shares=[]), "a")
    assert store.settings.allowed_autofix_telegram_ids == []
    assert "That Share is gone" in _text(upd)


async def test_a_failed_save_leaves_the_list_as_it_was(store, monkeypatch):
    monkeypatch.setattr(store, "save",
                        lambda: (_ for _ in ()).throw(OSError("disk full")))
    upd = await _tap(_ctx(store), "a")
    assert store.settings.allowed_autofix_telegram_ids == []
    assert upd.callback_query.answers[-1][1] is True


async def test_a_failed_save_gives_the_admin_one_alert_when_a_second_answer_is_rejected(
        store, monkeypatch):
    monkeypatch.setattr(store, "save",
                        lambda: (_ for _ in ()).throw(OSError("disk full")))
    upd = await _tap(_ctx(store), "a", one_answer_only=True)
    assert upd.callback_query.answers == [(SAVE_FAILED, True)]
    assert store.settings.allowed_autofix_telegram_ids == []


async def test_a_good_tap_answers_the_query_once(store):
    upd = await _tap(_ctx(store), "a", one_answer_only=True)
    assert upd.callback_query.answers == [("", False)]
    assert store.settings.allowed_autofix_telegram_ids == [PERSON]


async def test_a_tap_whose_card_showed_another_telegram_id_changes_nothing_and_redraws(
        store):
    upd = await _tap(_ctx(store), "a", shown=PERSON + 1)
    assert store.settings.allowed_autofix_telegram_ids == []
    assert _on_disk(store).get(LIST) in (None, [])
    assert ("⬜ Auto-fix", f"{SHARE_AUTOFIX}:{SHARE_ID}:a:{PERSON}") in _buttons(upd)


async def test_a_tap_with_no_telegram_id_changes_nothing(store):
    upd = make_update(callback_data=f"{SHARE_AUTOFIX}:{SHARE_ID}:a",
                      user_id=ADMIN)
    await share_autofix(upd, _ctx(store))
    assert store.settings.allowed_autofix_telegram_ids == []


def test_the_auto_fix_callback_fits_telegrams_limit_and_is_a_unique_callback_prefix():
    data = f"{SHARE_AUTOFIX}:{2**40}:a:-{2**52}"
    assert len(data.encode()) <= 64
    assert SHARE_AUTOFIX == "shaf"
    values = [v for n, v in vars(callback_prefixes).items()
              if n.isupper() and isinstance(v, str)]
    assert values.count(SHARE_AUTOFIX) == 1


async def test_a_tap_carrying_the_pickers_clear_action_does_not_clear_no_longer_linked_ids(
        store):
    store.settings.allowed_autofix_telegram_ids = [7, PERSON]
    await _tap(_ctx(store), "c")
    assert store.settings.allowed_autofix_telegram_ids == [7, PERSON]
