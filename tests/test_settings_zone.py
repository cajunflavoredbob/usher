"""The Admin's Time zone card in /admin Settings, Messages to Users: the zone in
use and where it comes from, typing a city, picking among several matches,
clearing to the container's zone, and the Admin-and-DM gate on all of it."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from telegram.ext import CallbackQueryHandler, ConversationHandler, MessageHandler

import local_time
import webui
from bot import settings_admin
from bot.callback_prefixes import ADMIN_SETTINGS
from bot.settings_admin import settings_card
from bot.settings_zone import (ZONE_TEXT, _zone_conversation, zone_cancel,
                               zone_end_on_other_tap, zone_start, zone_text)
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_update

ADMIN = 999
CARD = f"{ADMIN_SETTINGS}:zone"
TYPE = f"{ADMIN_SETTINGS}:zone:type:1"
CLEAR = f"{ADMIN_SETTINGS}:zone:clear:1"


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture(autouse=True)
def _tz(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Paris")


def _ctx(store, user_data=None):
    ctx = make_ctx(admin_id=ADMIN, user_data=user_data,
                   bot_data_overrides={"settings_store": store})
    ctx.bot_data["store"].list_linked_users = AsyncMock(return_value=[])
    return ctx


async def _tap(store, data=CARD, user_id=ADMIN, ctx=None):
    upd = make_update(callback_data=data, user_id=user_id)
    await settings_card(upd, ctx or _ctx(store))
    return upd


async def _type(store, text, user_id=ADMIN, ctx=None):
    ctx = ctx or _ctx(store)
    upd = make_update(text=text, user_id=user_id)
    state = await zone_text(upd, ctx)
    return upd, state


def _buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard
            for b in row]


def _card(upd):
    edit = upd.callback_query.edits[-1]
    return edit["text"], _buttons(edit["reply_markup"])


def _reply(upd):
    call = upd.effective_message.reply_calls[-1]
    markup = call.get("reply_markup")
    return call["text"], _buttons(markup) if markup else []


def _on_disk(store):
    return json.loads(store.path.read_text())


# --- the button and the card ----------------------------------------------------

async def test_messages_to_users_has_a_time_zone_button_that_opens_the_card(store):
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages")
    assert ("🕒 Time zone", CARD) in _card(upd)[1]
    upd = await _tap(store, CARD)
    assert _card(upd)[0].startswith("🕒 <b>Time zone</b>")


async def test_the_card_says_none_is_chosen_and_names_the_containers_zone(store):
    text, _ = _card(await _tap(store))
    assert ("In use: Europe/Paris, the container's own zone, because none is "
            "chosen") in text


async def test_the_card_names_the_chosen_zone(store):
    store.settings.time_zone = "America/Chicago"
    text, _ = _card(await _tap(store))
    assert "In use: America/Chicago" in text
    assert "container's own zone" not in text


async def test_the_card_says_when_the_saved_zone_is_not_known(store):
    store.settings.time_zone = "Mars/Olympus"
    text, _ = _card(await _tap(store))
    assert ("In use: Europe/Paris, the container's own zone, because the "
            "saved zone is not known") in text


async def test_the_card_shows_a_zone_saved_in_the_panel(store):
    assert "In use: Asia/Tokyo" not in _card(await _tap(store))[0]
    store.settings.time_zone = "Asia/Tokyo"  # the panel's save sets this
    assert "In use: Asia/Tokyo" in _card(await _tap(store))[0]


async def test_with_no_zone_saved_the_card_has_type_a_city_and_back_only(store):
    _, buttons = _card(await _tap(store))
    assert buttons == [("⌨️ Type a city", TYPE),
                       ("⬅️ Messages to Users", f"{ADMIN_SETTINGS}:messages")]


async def test_with_a_zone_saved_the_card_adds_same_as_the_container(store):
    store.settings.time_zone = "Asia/Tokyo"
    _, buttons = _card(await _tap(store))
    assert buttons == [("⌨️ Type a city", TYPE),
                       ("Same as the container", CLEAR),
                       ("⬅️ Messages to Users", f"{ADMIN_SETTINGS}:messages")]


async def test_same_as_the_container_clears_the_saved_zone(store):
    store.settings.time_zone = "Asia/Tokyo"
    store.save()
    upd = await _tap(store, CLEAR)
    assert store.settings.time_zone == ""
    assert _on_disk(store)["time_zone"] == ""
    text, buttons = _card(upd)
    assert "because none is chosen" in text
    assert not any(data == CLEAR for _, data in buttons)


# --- typing a city -----------------------------------------------------------------

async def test_type_a_city_asks_for_a_name_and_waits_for_the_text():
    upd = make_update(callback_data=TYPE, user_id=ADMIN)
    state = await zone_start(upd, make_ctx(admin_id=ADMIN))
    assert state == ZONE_TEXT
    text = upd.callback_query.edits[-1]["text"]
    assert "Chicago" in text and "Europe/London" in text and "/cancel" in text


@pytest.mark.parametrize("typed,zone", [
    ("Chicago", "America/Chicago"),
    ("chicago", "America/Chicago"),
    ("NEW YORK", "America/New_York"),
    ("  new york ", "America/New_York"),
    ("europe/london", "Europe/London"),
    ("Europe/London", "Europe/London"),
    ("UTC", "UTC"),
])
async def test_a_typed_name_of_one_zone_saves_it_and_redraws_the_card(
        store, typed, zone):
    upd, state = await _type(store, typed)
    assert state == ConversationHandler.END
    assert store.settings.time_zone == zone
    assert _on_disk(store)["time_zone"] == zone
    text, _ = _reply(upd)
    assert text.startswith("🕒 <b>Time zone</b>")
    assert f"In use: {zone}" in text


async def test_the_panel_shows_the_zone_typed_in_the_bot_as_selected(store):
    await _type(store, "Tokyo")
    options = webui._zone_options(store.settings.time_zone)
    assert '<option value="Asia/Tokyo" selected>' in options
    assert local_time.zone_note(store.settings.time_zone) == "In use: Asia/Tokyo"


async def test_a_text_matching_a_few_zones_offers_them_as_buttons(store):
    upd, state = await _type(store, "kentucky")
    assert state == ZONE_TEXT
    text, buttons = _reply(upd)
    names = ["America/Kentucky/Louisville", "America/Kentucky/Monticello"]
    picks = [(n, f"{ADMIN_SETTINGS}:zone:pick:{local_time.zone_names().index(n)}")
             for n in names]
    assert buttons[:2] == picks
    assert "2 zones match" in text
    assert store.settings.time_zone == ""


async def test_tapping_an_offered_zone_saves_it(store):
    upd, _ = await _type(store, "kentucky")
    _, buttons = _reply(upd)
    data = next(d for t, d in buttons if t == "America/Kentucky/Monticello")
    tapped = await _tap(store, data)
    assert store.settings.time_zone == "America/Kentucky/Monticello"
    assert "In use: America/Kentucky/Monticello" in _card(tapped)[0]


async def test_more_than_eight_matches_show_eight_and_ask_for_a_longer_name(store):
    assert len(local_time.find_zones("argentina")) > 8
    upd, state = await _type(store, "argentina")
    assert state == ZONE_TEXT
    text, buttons = _reply(upd)
    picks = [b for b in buttons if ":zone:pick:" in b[1]]
    assert len(picks) == 8
    assert "longer name" in text
    assert store.settings.time_zone == ""


async def test_a_text_matching_no_zone_says_so_asks_again_and_saves_nothing(store):
    upd, state = await _type(store, "Atlantis")
    assert state == ZONE_TEXT
    text, _ = _reply(upd)
    assert "No zone matches" in text and "Atlantis" in text
    assert "/cancel" in text
    assert store.settings.time_zone == ""


async def test_a_very_long_text_still_gets_a_reply_that_fits_telegram(store):
    upd, state = await _type(store, "Atlantis" * 600)
    assert state == ZONE_TEXT
    assert len(_reply(upd)[0]) <= 4096
    assert "No zone matches" in _reply(upd)[0]


async def test_a_pick_for_a_zone_not_on_the_list_saves_nothing(store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_SETTINGS}:zone:pick:99999")
    assert store.settings.to_dict() == before
    assert _card(upd)[0].startswith("🕒 <b>Time zone</b>")


async def test_every_offered_button_fits_telegrams_limit_and_the_route(store):
    for query in ("argentina", "indiana", "kentucky"):
        upd, _ = await _type(store, query)
        for _, data in _reply(upd)[1]:
            assert len(data.encode()) <= 64
            assert settings_admin.PATTERN.match(data)
    for data in (CARD, TYPE, CLEAR, f"{ADMIN_SETTINGS}:zone:pick:598"):
        assert settings_admin.PATTERN.match(data)


async def test_a_failed_save_tells_the_admin_and_keeps_the_old_zone(
        store, monkeypatch):
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(store, "save", boom)
    upd, _ = await _type(store, "Tokyo")
    assert store.settings.time_zone == ""
    assert "Couldn't save that" in _reply(upd)[0]


# --- ending the typing -----------------------------------------------------------------

async def test_cancel_ends_the_typing_and_changes_nothing(store):
    upd = make_update(text="/cancel", user_id=ADMIN)
    state = await zone_cancel(upd, _ctx(store))
    assert state == ConversationHandler.END
    assert "not changed" in _reply(upd)[0]
    assert store.settings.time_zone == ""


async def test_the_typing_state_has_a_tap_handler_matching_the_card_buttons():
    conv = _zone_conversation()
    taps = [h for h in conv.states[ZONE_TEXT]
            if isinstance(h, CallbackQueryHandler)]
    assert taps and all(h.pattern.match(CLEAR) for h in taps)


async def test_a_tap_on_another_card_while_typing_ends_the_typing(store):
    conv = _zone_conversation()
    ctx = _ctx(store)
    ctx.application.bot_data["conversations"] = {"time_zone": conv}
    key = conv._get_key(make_update(text="x", user_id=ADMIN))
    conv._update_state(ZONE_TEXT, key)
    other = make_update(callback_data="adsg:digests", user_id=ADMIN)
    await zone_end_on_other_tap(other, ctx)
    assert key not in conv._conversations


async def test_a_tap_on_a_settings_button_is_left_to_the_conversation(store):
    conv = _zone_conversation()
    ctx = _ctx(store)
    ctx.application.bot_data["conversations"] = {"time_zone": conv}
    key = conv._get_key(make_update(text="x", user_id=ADMIN))
    conv._update_state(ZONE_TEXT, key)
    await zone_end_on_other_tap(make_update(callback_data=CARD, user_id=ADMIN), ctx)
    assert conv._conversations[key] == ZONE_TEXT


async def test_the_conversation_times_out_with_a_notice(store):
    conv = _zone_conversation()
    assert conv.conversation_timeout
    handler = conv.states[ConversationHandler.TIMEOUT][0]
    ctx = _ctx(store)
    ctx.application.bot_data["conversations"] = {}
    upd = make_update(text="x", user_id=ADMIN)
    assert await handler.callback(upd, ctx) == ConversationHandler.END
    assert "timed out" in ctx.bot.send_message.await_args.kwargs["text"]


# --- who can open it and what is read as a zone --------------------------------------------

@pytest.mark.parametrize("data", [CARD, CLEAR, f"{ADMIN_SETTINGS}:zone:pick:3"])
async def test_a_user_cannot_open_the_card_or_save_a_zone(store, data):
    store.settings.time_zone = "Asia/Tokyo"
    before = store.settings.to_dict()
    upd = await _tap(store, data, user_id=42)
    assert upd.callback_query.answers[-1] == ("Admin only.", True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


@pytest.mark.parametrize("data", [CARD, CLEAR, f"{ADMIN_SETTINGS}:zone:pick:3"])
async def test_the_admin_in_a_group_cannot_open_the_card_or_save_a_zone(
        store, data):
    store.settings.time_zone = "Asia/Tokyo"
    before = store.settings.to_dict()
    upd = make_update(callback_data=data, user_id=ADMIN)
    upd.effective_chat.type = "supergroup"
    await settings_card(upd, _ctx(store))
    assert upd.callback_query.answers[-1] == ("DM me /admin", True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


async def test_a_user_cannot_start_the_typing():
    upd = make_update(callback_data=TYPE, user_id=42)
    assert await zone_start(upd, make_ctx(admin_id=ADMIN)) == ConversationHandler.END
    assert upd.callback_query.answers[-1] == ("Admin only.", True)


async def test_the_admin_in_a_group_cannot_start_the_typing():
    upd = make_update(callback_data=TYPE, user_id=ADMIN)
    upd.effective_chat.type = "supergroup"
    assert await zone_start(upd, make_ctx(admin_id=ADMIN)) == ConversationHandler.END
    assert upd.callback_query.answers[-1] == ("DM me /admin", True)


async def test_text_from_a_user_is_not_taken_as_a_zone(store):
    upd, state = await _type(store, "Tokyo", user_id=42)
    assert state == ConversationHandler.END
    assert store.settings.time_zone == ""
    assert upd.effective_message.reply_calls[-1]["text"] == "Admin only."


async def test_text_from_the_admin_in_a_group_is_not_taken_as_a_zone(store):
    upd = make_update(text="Tokyo", user_id=ADMIN)
    upd.effective_chat.type = "supergroup"
    state = await zone_text(upd, _ctx(store))
    assert state == ConversationHandler.END
    assert store.settings.time_zone == ""


async def test_text_is_read_as_a_zone_only_in_the_state_the_type_tap_opens():
    conv = _zone_conversation()
    assert all(isinstance(h, CallbackQueryHandler) for h in conv.entry_points)
    assert [h.pattern.pattern for h in conv.entry_points] == [
        f"^{ADMIN_SETTINGS}:zone:type:1$"]
    readers = [(state, h) for state, hs in conv.states.items() for h in hs
               if isinstance(h, MessageHandler)]
    assert readers and {state for state, _ in readers} == {ZONE_TEXT}
    assert not any(isinstance(h, MessageHandler) for h in conv.fallbacks)

