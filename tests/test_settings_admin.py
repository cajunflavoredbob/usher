"""The Admin Hub's Settings menu and its pages: the menu mirrors the panel's
page names and order, each page is a card of fields that save at once to the
settings the panel edits, and only the Admin in a DM gets any of it."""
from __future__ import annotations

import json
import re
from dataclasses import fields
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest

from bot import settings_admin
from bot.admin_hub import render_admin_hub
from bot.callback_prefixes import ADMIN_SETTINGS
from bot.hub import hub_rows
from bot.settings_admin import Field, Page, settings_card
from settings import Settings, SettingsStore, WHOLE_NUMBER_LIMITS
from tests._handler_harness import make_ctx, make_update
from webui import GROUPS, TOPICS

ADMIN = 999
# Telegram's cap on a button's callback data, in bytes.
TELEGRAM_CALLBACK_LIMIT = 64
MESSAGE_FLAGS = [
    ("tg_notify_requester", "Request updates to requesters"),
    ("tg_notify_admin_requests", "New-request notices to the admin"),
    ("tg_notify_admin_failed", "Failed-download alarm to the admin"),
    ("tg_notify_issues", "Ticket DMs"),
    ("tg_notify_subscriptions", "Subscription DMs"),
    ("tg_notify_follows", "New-episode pings"),
]


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


def _ctx(store, users=()):
    ctx = make_ctx(admin_id=ADMIN,
                   bot_data_overrides={"settings_store": store})
    ctx.bot_data["store"].list_linked_users = AsyncMock(
        return_value=list(users))
    return ctx


async def _tap(store, data=ADMIN_SETTINGS, user_id=ADMIN, users=()):
    upd = make_update(callback_data=data, user_id=user_id)
    await settings_card(upd, _ctx(store, users))
    return upd


def _markup(upd):
    return upd.callback_query.edits[-1]["reply_markup"]


def _buttons(upd):
    return [(b.text, b.callback_data) for row in _markup(upd).inline_keyboard
            for b in row]


def _text(upd):
    return upd.callback_query.edits[-1]["text"]


def _break_save(store, monkeypatch):
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(store, "save", boom)


async def _assert_user_refused(store, data):
    before = store.settings.to_dict()
    upd = await _tap(store, data, user_id=42)
    assert upd.callback_query.answers[-1] == ("Admin only.", True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


async def _assert_group_admin_refused(store, data):
    before = store.settings.to_dict()
    upd = make_update(callback_data=data, user_id=ADMIN)
    upd.effective_chat.type = "supergroup"
    await settings_card(upd, _ctx(store))
    assert upd.callback_query.answers[-1] == ("DM me /admin", True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


def _on_disk(store):
    return json.loads(store.path.read_text())


CONNECTION_NAMES = ("bazarr", "tautulli", "sabnzbd")
SECRET_KEYS = {"bazarr": "bz-secret-key", "tautulli": "tt-secret-key",
               "sabnzbd": "sb-secret-key"}
ADDRESSES = {"bazarr": "http://bz-host.example:6767",
             "tautulli": "http://tt-host.example:8181",
             "sabnzbd": "http://sb-host.example:8080"}


def _set_up(store, *names):
    for name in names:
        setattr(store.settings, f"{name}_url", ADDRESSES[name])
        setattr(store.settings, f"{name}_api_key", SECRET_KEYS[name])
    store.save()


# --- the Hub button and the menu (stories 1, 2, 15) ---------------------------

async def test_the_admin_hub_has_a_settings_button_and_at_most_two_per_row():
    for sab in (None, object()):
        ctx = make_ctx(admin_id=ADMIN)
        ctx.bot_data["sabnzbd"] = sab
        view = await render_admin_hub(None, ctx)
        assert ("⚙️ Settings", ADMIN_SETTINGS) in [
            (b.text, b.callback_data) for b in view.buttons]
        assert all(len(r) <= 2 for r in hub_rows(view.buttons))


async def test_the_menu_lists_the_built_pages_and_goes_back_to_admin(store):
    upd = await _tap(store)
    assert _text(upd).startswith("⚙️ <b>Settings</b>")
    assert upd.callback_query.edits[-1]["parse_mode"] == "HTML"
    assert _buttons(upd) == [
        ("🔌 Connections", f"{ADMIN_SETTINGS}:connections"),
        ("💬 Messages to Users", f"{ADMIN_SETTINGS}:messages"),
        ("🚨 Alarms", f"{ADMIN_SETTINGS}:alarms"),
        ("🔁 Failed requests", f"{ADMIN_SETTINGS}:retries"),
        ("🛠 Auto-fix", f"{ADMIN_SETTINGS}:autofix"),
        ("🎫 Tickets", f"{ADMIN_SETTINGS}:tickets"),
        ("⬅️ Admin", "hubo:admin")]


def test_the_page_names_and_their_order_match_the_panels():
    panel = ["Connections"] + [t.title for t in TOPICS
                               if t.group == "features"]
    names = [p.title for p in settings_admin.PAGES]
    assert names
    assert names == [n for n in panel if n in names]


def test_every_page_names_a_panel_page_by_its_key():
    by_key = {t.key: t.title for t in TOPICS}
    by_key.update(GROUPS)
    for page in settings_admin.PAGES:
        assert by_key[page.key] == page.title


async def test_a_menu_with_an_address_has_an_open_panel_link_before_back(store):
    store.settings.usher_public_url = "https://usher.example.com/admin/"
    upd = await _tap(store)
    link = [b for row in _markup(upd).inline_keyboard for b in row if b.url]
    assert [(b.text, b.url) for b in link] == [
        ("🌐 Open admin panel", "https://usher.example.com/admin")]
    assert _buttons(upd)[-1] == ("⬅️ Admin", "hubo:admin")


async def test_a_menu_with_no_address_has_no_link(store):
    store.settings.usher_public_url = ""
    upd = await _tap(store)
    assert not [b for row in _markup(upd).inline_keyboard for b in row if b.url]


async def test_a_menu_with_only_a_blank_address_has_no_link(store):
    store.settings.usher_public_url = "   "
    upd = await _tap(store)
    assert not [b for row in _markup(upd).inline_keyboard for b in row if b.url]


async def test_the_menu_rows_hold_at_most_two_buttons_with_many_pages(
        store, monkeypatch):
    pages = tuple(Page(f"p{i}", f"Page {i}", "•", "", ()) for i in range(5))
    monkeypatch.setattr(settings_admin, "PAGES", pages)
    store.settings.usher_public_url = "https://usher.example.com"
    upd = await _tap(store)
    assert all(len(r) <= 2 for r in _markup(upd).inline_keyboard)
    assert len(_buttons(upd)) == 5 + 2


# --- the Messages to Users page (story 3) -----------------------------------

async def test_the_messages_page_has_a_toggle_for_each_of_the_six_notification_switches(store):
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages")
    assert _text(upd).startswith("💬 <b>Messages to Users</b>")
    assert "Off silences that class for everyone." in _text(upd)
    assert _buttons(upd) == [
        (f"✅ {label}", f"{ADMIN_SETTINGS}:messages:{key}:0")
        for key, label in MESSAGE_FLAGS
    ] + [("🕒 Time zone", f"{ADMIN_SETTINGS}:zone"),
         ("⬅️ Settings", ADMIN_SETTINGS)]


async def test_the_messages_page_has_no_digest_coming_soon_slot_or_time_zone_callback(
        store):
    data = " ".join(d for _, d in _buttons(
        await _tap(store, f"{ADMIN_SETTINGS}:messages")))
    for name in ("digest", "coming_soon", "daily", "weekly", "monthly",
                 "time_zone"):
        assert name not in data


async def test_a_switch_that_is_off_shows_off(store):
    store.settings.tg_notify_issues = False
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages")
    assert ("⬜ Ticket DMs", f"{ADMIN_SETTINGS}:messages:tg_notify_issues:1") \
        in _buttons(upd)


# --- a tap saves at once and redraws (stories 16, 17) -------------------------

@pytest.mark.parametrize("key,label", MESSAGE_FLAGS)
async def test_a_toggle_tap_flips_only_that_setting_and_saves_it(
        store, key, label):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:{key}:0")
    assert getattr(store.settings, key) is False
    assert _on_disk(store)[key] is False
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {key}
    assert (f"⬜ {label}", f"{ADMIN_SETTINGS}:messages:{key}:1") in _buttons(upd)
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:{key}:1")
    assert getattr(store.settings, key) is True
    assert (f"✅ {label}", f"{ADMIN_SETTINGS}:messages:{key}:0") in _buttons(upd)


async def test_a_change_made_in_the_bot_reaches_a_fresh_load_of_the_settings(
        store):
    await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_follows:0")
    assert SettingsStore(store.path).settings.tg_notify_follows is False


async def test_a_change_saved_on_the_settings_shows_on_the_next_card(store):
    store.settings.tg_notify_requester = False
    store.save()
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages")
    assert ("⬜ Request updates to requesters",
            f"{ADMIN_SETTINGS}:messages:tg_notify_requester:1") in _buttons(upd)


async def test_an_unknown_field_changes_nothing_and_redraws_the_page(store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:time_zone:1")
    assert store.settings.to_dict() == before
    assert _text(upd).startswith("💬 <b>Messages to Users</b>")


async def test_an_unknown_page_draws_the_menu_and_changes_nothing(store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_SETTINGS}:nope:tg_notify_issues:0")
    assert store.settings.to_dict() == before
    assert _text(upd).startswith("⚙️ <b>Settings</b>")


async def test_a_save_a_restore_froze_is_undone_and_the_admin_is_told(store):
    store.write_restored(b"{}")
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0")
    assert store.settings.tg_notify_issues is True
    assert upd.callback_query.answers[-1] == (
        "Usher is restarting; your change was not saved.", True)


async def test_a_save_that_fails_is_undone_and_the_admin_is_told(
        store, monkeypatch):
    _break_save(store, monkeypatch)
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0")
    assert store.settings.tg_notify_issues is True
    assert upd.callback_query.answers[-1] == (
        "Couldn't save that. Try again.", True)


async def test_a_failed_save_keeps_a_change_another_tap_made_meanwhile(
        store, monkeypatch):
    async def fails_after_another_tap():
        store.settings.tg_notify_issues = False
        return False
    store.settings.tg_notify_issues = True
    monkeypatch.setattr(store, "save_async", fails_after_another_tap)
    # A stale card offers True while the setting is already True, so the
    # put-back value equals the tap's value and differs from the other tap's.
    await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_issues:1")
    assert store.settings.tg_notify_issues is False


async def test_a_telegram_error_on_the_answer_still_redraws_the_card(store):
    from telegram.error import BadRequest
    upd = make_update(
        callback_data=f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0",
        user_id=ADMIN)
    real = upd.callback_query.answer

    async def late(text="", show_alert=False):
        if not text:
            raise BadRequest("Query is too old")
        await real(text, show_alert)
    upd.callback_query.answer = late
    await settings_card(upd, _ctx(store))
    assert store.settings.tg_notify_issues is False
    assert ("⬜ Ticket DMs", f"{ADMIN_SETTINGS}:messages:tg_notify_issues:1") \
        in _buttons(upd)


# --- the gate (story 18) ----------------------------------------------------

@pytest.mark.parametrize("data", [
    ADMIN_SETTINGS, f"{ADMIN_SETTINGS}:messages",
    f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0"])
async def test_a_user_is_refused_and_nothing_changes(store, data):
    await _assert_user_refused(store, data)


@pytest.mark.parametrize("data", [
    ADMIN_SETTINGS, f"{ADMIN_SETTINGS}:messages",
    f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0"])
async def test_the_admin_in_a_group_is_refused_and_nothing_changes(store, data):
    await _assert_group_admin_refused(store, data)


# --- the restart note (story 19) --------------------------------------------

async def test_a_field_the_panel_flags_for_a_restart_carries_the_note(
        store, monkeypatch):
    page = Page("demo", "Demo", "•", "A note.", (
        Field("tg_notify_issues", "Ticket DMs"),
        Field("tg_notify_follows", "New-episode pings", restart=True)))
    monkeypatch.setattr(settings_admin, "PAGES", (page,))
    text = _text(await _tap(store, f"{ADMIN_SETTINGS}:demo"))
    assert "New-episode pings: Saving restarts Usher." in text
    assert "Ticket DMs: Saving" not in text


async def test_the_messages_page_has_no_restart_note(store):
    assert "restart" not in _text(
        await _tap(store, f"{ADMIN_SETTINGS}:messages")).lower()


# --- the shape of every card (stories 20, callback limit) -------------------

def test_a_field_of_an_unknown_kind_is_refused_when_it_is_made():
    with pytest.raises(ValueError):
        Field("tg_notify_issues", "Ticket DMs", kind="slider")


def _every_field():
    return [(p.key, f.key) for p in settings_admin.PAGES for f in p.fields]


@pytest.mark.parametrize("value", ["0", "1", "-10", "100", "100000"])
@pytest.mark.parametrize("page,field", _every_field())
def test_every_fields_callback_data_fits_telegrams_limit_and_the_route(
        page, field, value):
    data = f"{ADMIN_SETTINGS}:{page}:{field}:{value}"
    assert len(data.encode()) <= 64
    assert settings_admin.PATTERN.match(data)


@pytest.mark.parametrize("page", settings_admin.PAGES, ids=lambda p: p.key)
async def test_every_page_keeps_two_buttons_a_row_and_goes_back_to_settings(
        store, page):
    _set_up(store, *CONNECTION_NAMES)
    upd = await _tap(store, f"{ADMIN_SETTINGS}:{page.key}")
    rows = _markup(upd).inline_keyboard
    assert all(len(r) <= 2 for r in rows)
    assert [(b.text, b.callback_data) for b in rows[-1]] == [
        ("⬅️ Settings", ADMIN_SETTINGS)]
    assert all(len(b.callback_data.encode()) <= 64
               for row in rows for b in row)


@pytest.mark.parametrize("page", settings_admin.PAGES, ids=lambda p: p.key)
def test_every_field_is_a_setting_the_store_holds(store, page):
    for field in page.fields:
        want = {"toggle": bool, "stepper": int, "users": list,
                "cycler": str, "zone": str}[field.kind]
        assert type(getattr(store.settings, field.key)) is want


@pytest.mark.parametrize("page", settings_admin.PAGES, ids=lambda p: p.key)
async def test_every_stepper_button_fits_the_route_and_the_limit_at_its_edges(
        store, page):
    # A stepper's offered values change with the setting, so walk its edges
    # as well as its default.
    _set_up(store, *CONNECTION_NAMES)
    for field in page.fields:
        if field.kind != "stepper":
            continue
        for value in (field.min, field.min + 1,
                      field.max if field.max is not None else 100_000):
            setattr(store.settings, field.key, value)
            upd = await _tap(store, f"{ADMIN_SETTINGS}:{page.key}")
            for _, data in _buttons(upd):
                assert len(data.encode()) <= TELEGRAM_CALLBACK_LIMIT
                assert settings_admin.PATTERN.match(data)


# --- the value a tap carries ------------------------------------------------

async def test_a_tap_on_a_stale_card_sets_the_value_the_card_offered(store):
    # The card showed the switch on and offered 0; it was turned off on the
    # panel meanwhile. The tap must leave it off, not flip it back on.
    store.settings.tg_notify_issues = False
    await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0")
    assert store.settings.tg_notify_issues is False
    assert _on_disk(store)["tg_notify_issues"] is False


async def test_a_tap_with_no_value_changes_nothing_and_redraws_the_page(store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_issues")
    assert store.settings.to_dict() == before
    assert _text(upd).startswith("💬 <b>Messages to Users</b>")


# --- the card reads the settings after the save -----------------------------

async def test_the_card_is_drawn_from_the_settings_as_they_are_after_the_save(
        store, monkeypatch):
    async def save_that_swaps_the_settings():
        swapped = SettingsStore(store.path).settings
        swapped.tg_notify_follows = False
        store.settings = swapped
        return True
    monkeypatch.setattr(store, "save_async", save_that_swaps_the_settings)
    upd = await _tap(store, f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0")
    assert ("⬜ New-episode pings",
            f"{ADMIN_SETTINGS}:messages:tg_notify_follows:1") in _buttons(upd)


# --- the menu's link and Telegram rejecting it ------------------------------

async def test_the_keys_line_shows_only_with_the_panel_link(store):
    store.settings.usher_public_url = "https://usher.example.com"
    with_link = _text(await _tap(store))
    store.settings.usher_public_url = ""
    without = _text(await _tap(store))
    line = "Keys, addresses and connection setup are only in the admin panel."
    assert line in with_link
    assert line not in without


async def test_a_rejected_panel_link_redraws_the_menu_without_it(store):
    from telegram.error import BadRequest
    store.settings.usher_public_url = "http://localhost:8080"
    upd = make_update(callback_data=ADMIN_SETTINGS, user_id=ADMIN)
    q = upd.callback_query
    real_edit = q.edit_message_text

    def refuse_urls(kwargs):
        if any(b.url for row in kwargs["reply_markup"].inline_keyboard
               for b in row):
            raise BadRequest("Button_url_invalid")

    async def edit(text, **kwargs):
        refuse_urls(kwargs)
        return await real_edit(text, **kwargs)

    async def reply(text, **kwargs):
        refuse_urls(kwargs)

    q.edit_message_text = edit
    q.message.reply_text = reply
    await settings_card(upd, _ctx(store))
    shown = q.edits[-1]
    rows = shown["reply_markup"].inline_keyboard
    assert shown["text"].startswith("⚙️ <b>Settings</b>")
    assert "Keys, addresses" not in shown["text"]
    assert not [b for row in rows for b in row if b.url]
    assert ("⬅️ Admin", "hubo:admin") in [
        (b.text, b.callback_data) for row in rows for b in row]


def test_the_restart_note_is_the_panels_own_words():
    from pathlib import Path
    import webui
    panel = Path(webui.__file__).read_text(encoding="utf-8")
    assert f"<strong>{settings_admin.RESTART_NOTE}</strong>" in panel


# --- the Alarms page (stories 4, 5) ------------------------------------------

ALARM_FLAGS = [
    ("alarm_health", "Radarr and Sonarr health warnings and errors"),
    ("alarm_disk", "Low disk space"),
    ("alarm_plex", "Plex server offline (after two failed checks in a row)"),
    ("alarm_stuck", "Stuck downloads that need your help (15 minutes)"),
]
ALARMS = f"{ADMIN_SETTINGS}:alarms"
RETRIES = f"{ADMIN_SETTINGS}:retries"
PERCENT_REASON = "Low disk percent must be a whole number from 0 to 100."
GB_REASON = "Low disk GB must be a whole number."
TRIES_REASON = "Number of tries must be a whole number from 1 to 5."


async def test_the_alarms_page_has_a_toggle_for_each_alarm_and_a_stepper_for_each_disk_limit(
        store):
    store.settings.low_disk_percent = 10
    store.settings.low_disk_gb = 50
    upd = await _tap(store, ALARMS)
    text = _text(upd)
    assert text.startswith("🚨 <b>Alarms</b>")
    assert "checked every 5 minutes" in text
    assert ("Alarm when a disk has less free space than (percent, "
            "whichever is hit first): 10%") in text
    assert "or less than (GB, 0 turns the GB limit off): 50 GB" in text
    assert _buttons(upd) == [
        (f"✅ {label}", f"{ALARMS}:{key}:0") for key, label in ALARM_FLAGS
    ] + [("➖ 1%", f"{ALARMS}:low_disk_percent:9"),
         ("➕ 1%", f"{ALARMS}:low_disk_percent:11"),
         ("➖ 10 GB", f"{ALARMS}:low_disk_gb:40"),
         ("➕ 10 GB", f"{ALARMS}:low_disk_gb:60"),
         ("⬅️ Settings", ADMIN_SETTINGS)]
    # Each stepper is one row of two buttons.
    assert [len(r) for r in _markup(upd).inline_keyboard] == [1, 1, 1, 1, 2, 2, 1]


@pytest.mark.parametrize("key,label", ALARM_FLAGS)
async def test_an_alarm_toggle_tap_flips_only_that_setting_and_saves_it(
        store, key, label):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ALARMS}:{key}:0")
    assert getattr(store.settings, key) is False
    assert _on_disk(store)[key] is False
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {key}
    assert (f"⬜ {label}", f"{ALARMS}:{key}:1") in _buttons(upd)


@pytest.mark.parametrize("key,start,tap,shown", [
    ("low_disk_percent", 10, 11, "11%"),
    ("low_disk_percent", 10, 9, "9%"),
    ("low_disk_gb", 50, 60, "60 GB"),
    ("low_disk_gb", 50, 40, "40 GB"),
])
async def test_a_disk_stepper_tap_saves_the_stepped_value_and_redraws(
        store, key, start, tap, shown):
    setattr(store.settings, key, start)
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ALARMS}:{key}:{tap}")
    assert getattr(store.settings, key) == tap
    assert _on_disk(store)[key] == tap
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {key}
    assert f": {shown}" in _text(upd)
    assert SettingsStore(store.path).settings.to_dict()[key] == tap


async def test_the_disk_steppers_can_reach_their_edges(store):
    store.settings.low_disk_percent = 99
    store.settings.low_disk_gb = 5
    await _tap(store, f"{ALARMS}:low_disk_percent:100")
    await _tap(store, f"{ALARMS}:low_disk_gb:0")
    assert store.settings.low_disk_percent == 100
    assert store.settings.low_disk_gb == 0
    store.settings.low_disk_percent = 1
    await _tap(store, f"{ALARMS}:low_disk_percent:0")
    assert store.settings.low_disk_percent == 0


async def test_a_stepper_near_an_edge_offers_the_edge_not_a_value_past_it(store):
    store.settings.low_disk_gb = 5
    store.settings.low_disk_percent = 99
    upd = await _tap(store, ALARMS)
    assert ("➖ 10 GB", f"{ALARMS}:low_disk_gb:0") in _buttons(upd)
    assert ("➕ 1%", f"{ALARMS}:low_disk_percent:100") in _buttons(upd)


@pytest.mark.parametrize("key,start,data,reason", [
    ("low_disk_percent", 100, "low_disk_percent:101", PERCENT_REASON),
    ("low_disk_percent", 0, "low_disk_percent:-1", PERCENT_REASON),
    ("low_disk_percent", 10, "low_disk_percent:500", PERCENT_REASON),
    ("low_disk_gb", 0, "low_disk_gb:-10", GB_REASON),
])
async def test_a_stepper_tap_out_of_range_is_refused_with_the_reason_and_changes_nothing(
        store, key, start, data, reason):
    setattr(store.settings, key, start)
    store.save()
    before = store.settings.to_dict()
    disk_before = _on_disk(store)
    upd = await _tap(store, f"{ALARMS}:{data}")
    assert upd.callback_query.answers[-1] == (reason, True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before
    assert _on_disk(store) == disk_before


async def test_the_buttons_at_an_edge_offer_a_step_the_card_then_refuses(store):
    store.settings.low_disk_gb = 0
    store.settings.low_disk_percent = 100
    buttons = dict(_buttons(await _tap(store, ALARMS)))
    for data, reason in ((buttons["➖ 10 GB"], GB_REASON),
                         (buttons["➕ 1%"], PERCENT_REASON)):
        tapped = await _tap(store, data)
        assert tapped.callback_query.answers[-1] == (reason, True)
        assert not tapped.callback_query.edits
    assert store.settings.low_disk_gb == 0
    assert store.settings.low_disk_percent == 100


@pytest.mark.parametrize("raw", ["1.5", "abc", "1e2"])
async def test_a_stepper_value_that_is_not_a_whole_number_changes_nothing(
        store, raw):
    before = store.settings.to_dict()
    await _tap(store, f"{ALARMS}:low_disk_gb:{raw}")
    assert store.settings.to_dict() == before


async def test_a_stepper_tap_with_no_value_changes_nothing_and_redraws_the_page(
        store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ALARMS}:low_disk_gb")
    assert store.settings.to_dict() == before
    assert _text(upd).startswith("🚨 <b>Alarms</b>")


async def test_a_stepper_save_that_fails_is_undone_and_the_admin_is_told(
        store, monkeypatch):
    store.settings.low_disk_gb = 50
    _break_save(store, monkeypatch)
    upd = await _tap(store, f"{ALARMS}:low_disk_gb:60")
    assert store.settings.low_disk_gb == 50
    assert upd.callback_query.answers[-1] == (
        "Couldn't save that. Try again.", True)


def test_the_pages_are_connections_then_messages_alarms_retries_autofix_tickets():
    assert [p.key for p in settings_admin.PAGES] == [
        "connections", "messages", "alarms", "retries", "autofix", "tickets"]


# --- the Failed requests page (story 6) -------------------------------------

async def test_the_failed_requests_page_has_a_toggle_and_a_tries_stepper(store):
    store.settings.auto_retry_tries = 3
    upd = await _tap(store, RETRIES)
    text = _text(upd)
    assert text.startswith("🔁 <b>Failed requests</b>")
    assert "retries it in Seerr by itself after 1 hour" in text
    assert "Number of tries (1 to 5): 3" in text
    assert _buttons(upd) == [
        ("✅ Retry failed Requests automatically",
         f"{RETRIES}:auto_retry_failed:0"),
        ("➖ 1", f"{RETRIES}:auto_retry_tries:2"),
        ("➕ 1", f"{RETRIES}:auto_retry_tries:4"),
        ("⬅️ Settings", ADMIN_SETTINGS)]


async def test_the_retry_toggle_tap_flips_only_that_setting_and_saves_it(store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{RETRIES}:auto_retry_failed:0")
    assert store.settings.auto_retry_failed is False
    assert _on_disk(store)["auto_retry_failed"] is False
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {"auto_retry_failed"}
    assert ("⬜ Retry failed Requests automatically",
            f"{RETRIES}:auto_retry_failed:1") in _buttons(upd)


@pytest.mark.parametrize("start,tap", [(3, 4), (3, 2), (1, 2), (5, 4)])
async def test_a_tries_tap_saves_the_stepped_value_and_redraws(
        store, start, tap):
    store.settings.auto_retry_tries = start
    upd = await _tap(store, f"{RETRIES}:auto_retry_tries:{tap}")
    assert store.settings.auto_retry_tries == tap
    assert _on_disk(store)["auto_retry_tries"] == tap
    assert f"Number of tries (1 to 5): {tap}" in _text(upd)


@pytest.mark.parametrize("start,tap", [(1, 0), (5, 6), (3, 9), (3, -1)])
async def test_a_tries_tap_outside_one_to_five_is_refused_with_the_reason(
        store, start, tap):
    store.settings.auto_retry_tries = start
    store.save()
    before = store.settings.to_dict()
    upd = await _tap(store, f"{RETRIES}:auto_retry_tries:{tap}")
    assert upd.callback_query.answers[-1] == (TRIES_REASON, True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before
    assert _on_disk(store)["auto_retry_tries"] == start


async def test_the_tries_buttons_at_the_ends_offer_the_refused_step(store):
    store.settings.auto_retry_tries = 1
    assert ("➖ 1", f"{RETRIES}:auto_retry_tries:0") in _buttons(
        await _tap(store, RETRIES))
    store.settings.auto_retry_tries = 5
    assert ("➕ 1", f"{RETRIES}:auto_retry_tries:6") in _buttons(
        await _tap(store, RETRIES))


@pytest.mark.parametrize("data", [
    f"{ALARMS}:low_disk_gb:60", f"{RETRIES}:auto_retry_tries:4"])
async def test_a_user_cannot_tap_a_stepper_and_nothing_changes(store, data):
    await _assert_user_refused(store, data)


@pytest.mark.parametrize("data", [
    f"{ALARMS}:low_disk_gb:60", f"{RETRIES}:auto_retry_tries:4"])
async def test_the_admin_in_a_group_cannot_tap_a_stepper_and_nothing_changes(
        store, data):
    await _assert_group_admin_refused(store, data)


# --- the range rule the panel and the card share ------------------------------

def test_each_stepper_field_carries_its_limits_from_the_shared_table():
    from settings import WHOLE_NUMBER_LIMITS
    steppers = {f.key: f for p in settings_admin.PAGES for f in p.fields
                if f.kind == "stepper"}
    assert set(steppers) == set(WHOLE_NUMBER_LIMITS)
    for key, (label, low, high) in WHOLE_NUMBER_LIMITS.items():
        f = steppers[key]
        assert (f.range_label, f.min, f.max) == (label, low, high)


@pytest.mark.parametrize("raw,low,high,ok", [
    ("0", 0, 100, True), ("100", 0, 100, True), ("101", 0, 100, False),
    ("-1", 0, 100, False), (" 7 ", 1, 5, False), (" 4 ", 1, 5, True),
    ("1000000", 0, None, True), ("x", 0, None, False)])
def test_the_shared_range_rule_accepts_only_whole_numbers_in_range(
        raw, low, high, ok):
    from settings import whole_number_in_range
    value, err = whole_number_in_range(raw, "Thing", low, high)
    assert (err == "") is ok
    assert (value is not None) is ok


def test_the_shared_range_rule_words_its_reason_with_or_without_a_top():
    from settings import whole_number_in_range
    assert whole_number_in_range("9", "Thing", 1, 5)[1] == (
        "Thing must be a whole number from 1 to 5.")
    assert whole_number_in_range("-9", "Thing", 0, None)[1] == (
        "Thing must be a whole number.")
    assert whole_number_in_range("0", "Thing", 1, None)[1] == (
        "Thing must be a whole number of 1 or more.")


def test_the_panel_checks_a_form_number_with_the_shared_range_rule(monkeypatch):
    import webui

    class Form(dict):
        pass
    monkeypatch.setattr(webui, "whole_number_in_range",
                        lambda raw, label, low, high: ("seen", f"{raw}|{label}|{low}|{high}"))
    got = webui._whole_number(Form(auto_retry_tries="9"), None,
                              "auto_retry_tries", "Number of tries", 1, 5)
    assert got == ("seen", "9|Number of tries|1|5")



# --- the Auto-fix page (stories 7, 8, 9, 10) ---------------------------------

AUTOFIX = f"{ADMIN_SETTINGS}:autofix"
LIST = "allowed_autofix_telegram_ids"
PICKER = f"{AUTOFIX}:{LIST}"
LIMIT_REASON = "Per-user daily limit must be a whole number of 1 or more."


def _names(upd):
    """The picker's name buttons: each one's text."""
    return [t for t, d in _buttons(upd) if re.search(r":[ar][0-9]+$", d)]


def _linked(count, first=1000):
    """`count` Linked users as the store lists them: (telegram id, seerr id,
    name), named in order so their pages are easy to tell apart."""
    return [(first + i, 50 + i, f"User {i:02d}") for i in range(count)]


async def test_the_auto_fix_page_has_the_three_switches_the_list_the_limit_and_the_repeat_switch(
        store):
    store.settings.allowed_autofix_telegram_ids = [1000, 1001, 7]
    store.settings.daily_autofix_limit = 4
    upd = await _tap(store, AUTOFIX)
    text = _text(upd)
    assert text.startswith("🛠 <b>Auto-fix</b>")
    assert "Per-user daily limit: 4" in text
    assert _buttons(upd) == [
        ("⬜ Allow all users", f"{AUTOFIX}:autofix_allow_all:1"),
        ("👥 Auto-fix list (3)", f"{PICKER}:p0"),
        ("⬜ Add new Linked users to the Auto-fix list",
         f"{AUTOFIX}:autofix_add_new_linked:1"),
        ("➖ 1", f"{AUTOFIX}:daily_autofix_limit:3"),
        ("➕ 1", f"{AUTOFIX}:daily_autofix_limit:5"),
        ("⬜ Unlimited", f"{AUTOFIX}:daily_autofix_unlimited:1"),
        ("⬜ Auto-fix blocklists on a repeat",
         f"{AUTOFIX}:autofix_blocklist_on_repeat:1"),
        ("⬅️ Settings", ADMIN_SETTINGS)]


async def test_the_auto_fix_page_never_names_a_service_to_the_admin(store):
    text = _text(await _tap(store, AUTOFIX))
    for name in ("Seerr", "Radarr", "Sonarr"):
        assert name not in text


@pytest.mark.parametrize("field,start", [
    ("autofix_allow_all", False), ("autofix_allow_all", True),
    ("autofix_add_new_linked", False), ("autofix_add_new_linked", True),
    ("daily_autofix_unlimited", False), ("daily_autofix_unlimited", True),
    ("autofix_blocklist_on_repeat", False),
    ("autofix_blocklist_on_repeat", True)])
async def test_an_auto_fix_switch_tap_flips_only_that_setting_and_saves_it(
        store, field, start):
    setattr(store.settings, field, start)
    before = store.settings.to_dict()
    upd = await _tap(store, f"{AUTOFIX}:{field}:{int(not start)}")
    assert getattr(store.settings, field) is (not start)
    assert _on_disk(store)[field] is (not start)
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {field}
    mark = "✅" if not start else "⬜"
    assert any(t.startswith(mark) and d.startswith(f"{AUTOFIX}:{field}:")
               for t, d in _buttons(upd))


async def test_everyone_can_auto_fix_keeps_the_list_and_turning_it_off_restores_it(
        store):
    store.settings.allowed_autofix_telegram_ids = [1000, 1001]
    await _tap(store, f"{AUTOFIX}:autofix_allow_all:1")
    await _tap(store, f"{AUTOFIX}:autofix_allow_all:0")
    assert store.settings.allowed_autofix_telegram_ids == [1000, 1001]


# the daily limit (story 9)

@pytest.mark.parametrize("start,tap", [(3, 4), (3, 2), (2, 1), (1, 2)])
async def test_a_daily_limit_tap_saves_the_stepped_value_and_redraws(
        store, start, tap):
    store.settings.daily_autofix_limit = start
    upd = await _tap(store, f"{AUTOFIX}:daily_autofix_limit:{tap}")
    assert store.settings.daily_autofix_limit == tap
    assert _on_disk(store)["daily_autofix_limit"] == tap
    assert f"Per-user daily limit: {tap}" in _text(upd)


async def test_the_daily_limit_cannot_go_below_one_and_the_refusal_says_why(
        store):
    store.settings.daily_autofix_limit = 1
    store.save()
    assert ("➖ 1", f"{AUTOFIX}:daily_autofix_limit:0") in _buttons(
        await _tap(store, AUTOFIX))
    upd = await _tap(store, f"{AUTOFIX}:daily_autofix_limit:0")
    assert upd.callback_query.answers[-1] == (LIMIT_REASON, True)
    assert not upd.callback_query.edits
    assert store.settings.daily_autofix_limit == 1
    assert _on_disk(store)["daily_autofix_limit"] == 1


async def test_the_daily_limit_has_no_top(store):
    store.settings.daily_autofix_limit = 500
    upd = await _tap(store, f"{AUTOFIX}:daily_autofix_limit:501")
    assert store.settings.daily_autofix_limit == 501
    assert ("➕ 1", f"{AUTOFIX}:daily_autofix_limit:502") in _buttons(upd)


async def test_unlimited_keeps_the_daily_number_and_turning_it_off_shows_it_again(
        store):
    store.settings.daily_autofix_limit = 7
    upd = await _tap(store, f"{AUTOFIX}:daily_autofix_unlimited:1")
    assert store.settings.daily_autofix_unlimited is True
    assert store.settings.daily_autofix_limit == 7
    assert _on_disk(store)["daily_autofix_limit"] == 7
    assert "Per-user daily limit: 7" in _text(upd)
    upd = await _tap(store, f"{AUTOFIX}:daily_autofix_unlimited:0")
    assert store.settings.daily_autofix_unlimited is False
    assert store.settings.daily_autofix_limit == 7
    assert "Per-user daily limit: 7" in _text(upd)


# the list picker (story 8)

async def test_the_picker_lists_linked_users_by_name_with_a_mark_for_those_on_the_list(
        store):
    store.settings.allowed_autofix_telegram_ids = [1001]
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(3))
    assert _text(upd).startswith("👥 <b>Auto-fix list</b>")
    assert upd.callback_query.edits[-1]["parse_mode"] == "HTML"
    assert _buttons(upd) == [
        ("⬜ User 00", f"{PICKER}:a1000"),
        ("✅ User 01", f"{PICKER}:r1001"),
        ("⬜ User 02", f"{PICKER}:a1002"),
        ("⬅️ Auto-fix", AUTOFIX)]


async def test_a_name_that_is_blank_shows_as_user_and_its_seerr_number(store):
    upd = await _tap(store, f"{PICKER}:p0", users=[(1000, 77, "")])
    assert ("⬜ User 77", f"{PICKER}:a1000") in _buttons(upd)


async def test_the_picker_puts_at_most_two_buttons_in_a_row(store):
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(10))
    rows = _markup(upd).inline_keyboard
    assert all(len(r) <= 2 for r in rows)
    assert len([b for r in rows for b in r if b.callback_data.startswith(
        f"{PICKER}:a")]) == 10


async def test_the_picker_shows_ten_users_a_page_with_prev_and_next(store):
    users = _linked(25)
    first = await _tap(store, f"{PICKER}:p0", users=users)
    assert _names(first) == [f"⬜ User {i:02d}" for i in range(10)]
    assert "(page 1 of 3)" in _text(first)
    assert ("Next ▶️", f"{PICKER}:p1") in _buttons(first)
    assert not [t for t, _ in _buttons(first) if "Prev" in t]
    middle = await _tap(store, f"{PICKER}:p1", users=users)
    assert _names(middle) == [
        f"⬜ User {i:02d}" for i in range(10, 20)]
    assert ("◀️ Prev", f"{PICKER}:p0") in _buttons(middle)
    assert ("Next ▶️", f"{PICKER}:p2") in _buttons(middle)
    last = await _tap(store, f"{PICKER}:p2", users=users)
    assert _names(last) == [
        f"⬜ User {i:02d}" for i in range(20, 25)]
    assert "(page 3 of 3)" in _text(last)
    assert not [t for t, _ in _buttons(last) if "Next" in t]


async def test_exactly_ten_users_is_one_page_with_no_prev_or_next(store):
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(10))
    assert "page" not in _text(upd)
    assert not [t for t, _ in _buttons(upd) if "Prev" in t or "Next" in t]


async def test_a_page_past_the_end_shows_the_last_page(store):
    upd = await _tap(store, f"{PICKER}:p9", users=_linked(25))
    assert "(page 3 of 3)" in _text(upd)


async def test_a_tap_on_a_name_adds_it_saves_and_stays_on_that_names_page(
        store):
    store.settings.allowed_autofix_telegram_ids = [7]
    users = _linked(25)
    upd = await _tap(store, f"{PICKER}:a1012", users=users)
    assert store.settings.allowed_autofix_telegram_ids == [7, 1012]
    assert _on_disk(store)[LIST] == [7, 1012]
    assert "(page 2 of 3)" in _text(upd)
    assert ("✅ User 12", f"{PICKER}:r1012") in _buttons(upd)


async def test_a_tap_on_a_listed_name_removes_only_it_and_saves(store):
    store.settings.allowed_autofix_telegram_ids = [1001, 1002, 1003]
    before = store.settings.to_dict()
    upd = await _tap(store, f"{PICKER}:r1002", users=_linked(5))
    assert store.settings.allowed_autofix_telegram_ids == [1001, 1003]
    assert _on_disk(store)[LIST] == [1001, 1003]
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {LIST}
    assert ("⬜ User 02", f"{PICKER}:a1002") in _buttons(upd)


@pytest.mark.parametrize("data", [f"{PICKER}:a1001", f"{PICKER}:r1002"])
async def test_adding_a_name_already_on_the_list_or_removing_one_that_is_not_changes_nothing(
        store, data):
    store.settings.allowed_autofix_telegram_ids = [1001]
    upd = await _tap(store, data, users=_linked(5))
    assert store.settings.allowed_autofix_telegram_ids == [1001]
    assert upd.callback_query.edits
    assert _on_disk(store).get(LIST) in (None, [])


async def test_a_tap_on_someone_who_is_not_a_linked_user_adds_nothing(store):
    upd = await _tap(store, f"{PICKER}:a555", users=_linked(25))
    assert store.settings.allowed_autofix_telegram_ids == []
    assert "(page 1 of 3)" in _text(upd)


async def test_a_picker_tap_changes_only_the_list_and_never_everyone_can_auto_fix(
        store):
    before = store.settings.to_dict()
    await _tap(store, f"{PICKER}:a1000", users=_linked(3))
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {LIST}
    assert store.settings.autofix_allow_all is False


async def test_the_picker_says_so_when_no_one_has_linked(store):
    upd = await _tap(store, f"{PICKER}:p0")
    assert "No one has linked their Plex account yet." in _text(upd)
    assert _buttons(upd) == [("⬅️ Auto-fix", AUTOFIX)]


async def test_the_picker_counts_listed_ids_that_are_not_linked_users(store):
    store.settings.allowed_autofix_telegram_ids = [7, 8, 1000]
    upd = await _tap(store, f"{PICKER}:a1001", users=_linked(3))
    assert "2 on the list are no longer Linked users." in _text(upd)
    assert "are kept" not in _text(upd)


async def test_adding_a_name_keeps_the_listed_ids_that_are_not_linked_users(
        store):
    store.settings.allowed_autofix_telegram_ids = [7, 8, 1000]
    await _tap(store, f"{PICKER}:a1001", users=_linked(3))
    assert store.settings.allowed_autofix_telegram_ids == [7, 8, 1000, 1001]


async def test_the_picker_says_no_longer_linked_on_a_page_tap_too(store):
    store.settings.allowed_autofix_telegram_ids = [7, 8, 1000]
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(3))
    assert "no longer" in _text(upd)


async def test_the_picker_does_not_say_no_longer_linked_when_all_listed_ids_are_linked(
        store):
    store.settings.allowed_autofix_telegram_ids = [1000]
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(3))
    assert "no longer" not in _text(upd)


CLEAR_ON_PAGE_1 = f"{PICKER}:c0"


async def test_the_picker_offers_to_remove_the_no_longer_linked_ids_with_their_count(
        store):
    store.settings.allowed_autofix_telegram_ids = [7, 8, 1000]
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(3))
    assert ("🧹 Remove 2 no longer Linked", CLEAR_ON_PAGE_1) in _buttons(upd)


async def test_the_picker_offers_no_removal_when_every_listed_id_is_linked(
        store):
    store.settings.allowed_autofix_telegram_ids = [1000]
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(3))
    assert not [d for _, d in _buttons(upd) if d == CLEAR_ON_PAGE_1]


async def test_tapping_remove_takes_off_every_no_longer_linked_id_and_keeps_the_linked_ones(
        store):
    store.settings.allowed_autofix_telegram_ids = [7, 1000, 8, 1002]
    before = store.settings.to_dict()
    upd = await _tap(store, CLEAR_ON_PAGE_1, users=_linked(3))
    assert store.settings.allowed_autofix_telegram_ids == [1000, 1002]
    assert _on_disk(store)[LIST] == [1000, 1002]
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {LIST}
    assert "no longer" not in _text(upd)
    assert not [d for _, d in _buttons(upd) if d == CLEAR_ON_PAGE_1]


async def test_a_remove_tap_with_none_left_changes_nothing_saves_nothing_and_redraws(
        store):
    store.settings.allowed_autofix_telegram_ids = [1000]
    upd = await _tap(store, CLEAR_ON_PAGE_1, users=_linked(3))
    assert store.settings.allowed_autofix_telegram_ids == [1000]
    assert _on_disk(store).get(LIST) in (None, [])
    assert upd.callback_query.edits
    assert ("✅ User 00", f"{PICKER}:r1000") in _buttons(upd)


async def test_unticking_allow_all_users_keeps_the_list_with_no_longer_linked_ids_on_it(
        store):
    store.settings.allowed_autofix_telegram_ids = [7, 1000]
    await _tap(store, f"{AUTOFIX}:autofix_allow_all:1", users=_linked(3))
    await _tap(store, f"{AUTOFIX}:autofix_allow_all:0", users=_linked(3))
    assert store.settings.allowed_autofix_telegram_ids == [7, 1000]


async def test_the_remove_button_carries_the_current_page_and_a_tap_redraws_that_page(
        store):
    store.settings.allowed_autofix_telegram_ids = [7, 1000]
    upd = await _tap(store, f"{PICKER}:p1", users=_linked(25))
    assert ("🧹 Remove 1 no longer Linked", f"{PICKER}:c1") in _buttons(upd)
    upd = await _tap(store, f"{PICKER}:c1", users=_linked(25))
    assert store.settings.allowed_autofix_telegram_ids == [1000]
    assert "(page 2 of 3)" in _text(upd)


async def test_the_remove_button_fits_telegrams_limit_and_the_pattern(store):
    store.settings.allowed_autofix_telegram_ids = [9_999_999_999_999]
    upd = await _tap(store, f"{PICKER}:p0", users=_linked(3))
    data = [d for _, d in _buttons(upd) if d == CLEAR_ON_PAGE_1]
    assert data and len(data[0].encode()) <= TELEGRAM_CALLBACK_LIMIT
    assert settings_admin.PATTERN.match(data[0])


async def test_a_picker_save_that_fails_is_undone_and_the_admin_is_told(
        store, monkeypatch):
    _break_save(store, monkeypatch)
    upd = await _tap(store, f"{PICKER}:a1000", users=_linked(3))
    assert store.settings.allowed_autofix_telegram_ids == []
    assert upd.callback_query.answers[-1] == (
        "Couldn't save that. Try again.", True)
    assert not upd.callback_query.edits


async def test_a_picker_button_fits_telegrams_limit_with_a_long_telegram_id(
        store):
    big = 9_999_999_999_999
    users = [(big, 1, "Big Id")]
    for listed in ([], [big]):
        store.settings.allowed_autofix_telegram_ids = listed
        upd = await _tap(store, f"{PICKER}:p0", users=users)
        for _, data in _buttons(upd):
            assert len(data.encode()) <= TELEGRAM_CALLBACK_LIMIT
            assert settings_admin.PATTERN.match(data)


REFUSED_TAPS = [
    f"{AUTOFIX}:daily_autofix_limit:4", f"{PICKER}:a1000", f"{PICKER}:p0",
    f"{AUTOFIX}:autofix_allow_all:1"]


@pytest.mark.parametrize("data", REFUSED_TAPS)
async def test_a_user_cannot_tap_the_auto_fix_page_and_nothing_changes(
        store, data):
    await _assert_user_refused(store, data)


@pytest.mark.parametrize("data", REFUSED_TAPS)
async def test_the_admin_in_a_group_cannot_tap_the_auto_fix_page_and_nothing_changes(
        store, data):
    await _assert_group_admin_refused(store, data)


def test_the_daily_limit_is_in_the_shared_limits_table_from_one_with_no_top():
    from settings import WHOLE_NUMBER_LIMITS
    assert WHOLE_NUMBER_LIMITS["daily_autofix_limit"] == (
        "Per-user daily limit", 1, None)


# --- the Tickets page (stories 11, 12) ---------------------------------------

TICKETS = f"{ADMIN_SETTINGS}:tickets"
AGES_REASON = "Auto-close age must be greater than the Follow-up delay."
DELAY_REASON = "Follow-up delay must be a whole number of 1 or more."
CLOSE_REASON = "Auto-close age must be a whole number of 1 or more."
AGE_LABELS = {"followup_delay_days": "Follow-up delay (days)",
              "autoclose_days": "Auto-close age (days)"}


def _ages(store, delay, close):
    store.settings.followup_delay_days = delay
    store.settings.autoclose_days = close
    store.save()


async def test_the_tickets_page_has_a_switch_and_a_stepper_for_each_age(store):
    _ages(store, 3, 7)
    upd = await _tap(store, TICKETS)
    text = _text(upd)
    assert text.startswith("🎫 <b>Tickets</b>")
    assert "Follow-up delay (days): 3" in text
    assert "Auto-close age (days): 7" in text
    assert _buttons(upd) == [
        ("✅ Follow up on open Tickets", f"{TICKETS}:ticket_followups_enabled:0"),
        ("➖ 1", f"{TICKETS}:followup_delay_days:2"),
        ("➕ 1", f"{TICKETS}:followup_delay_days:4"),
        ("➖ 1", f"{TICKETS}:autoclose_days:6"),
        ("➕ 1", f"{TICKETS}:autoclose_days:8"),
        ("⬅️ Settings", ADMIN_SETTINGS)]


async def test_the_follow_ups_switch_tap_flips_only_that_setting_and_saves_it(
        store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{TICKETS}:ticket_followups_enabled:0")
    assert store.settings.ticket_followups_enabled is False
    assert _on_disk(store)["ticket_followups_enabled"] is False
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {
        "ticket_followups_enabled"}
    assert ("⬜ Follow up on open Tickets",
            f"{TICKETS}:ticket_followups_enabled:1") in _buttons(upd)


@pytest.mark.parametrize("key,tap", [
    ("followup_delay_days", 4), ("followup_delay_days", 2),
    ("autoclose_days", 8), ("autoclose_days", 4)])
async def test_an_age_tap_saves_the_stepped_value_and_redraws(store, key, tap):
    _ages(store, 3, 7)
    upd = await _tap(store, f"{TICKETS}:{key}:{tap}")
    assert getattr(store.settings, key) == tap
    assert _on_disk(store)[key] == tap
    assert f"{AGE_LABELS[key]}: {tap}" in _text(upd)


@pytest.mark.parametrize("delay,close,key,tap", [
    (3, 7, "followup_delay_days", 7), (3, 7, "followup_delay_days", 8),
    (3, 7, "autoclose_days", 3), (3, 7, "autoclose_days", 2),
    (3, 4, "autoclose_days", 3)])
async def test_an_age_that_puts_auto_close_at_or_below_the_delay_is_refused_and_nothing_is_saved(
        store, delay, close, key, tap):
    _ages(store, delay, close)
    before = store.settings.to_dict()
    upd = await _tap(store, f"{TICKETS}:{key}:{tap}")
    assert upd.callback_query.answers[-1] == (AGES_REASON, True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before
    on_disk = _on_disk(store)
    assert (on_disk["followup_delay_days"], on_disk["autoclose_days"]) == (
        delay, close)


async def test_a_delay_one_below_auto_close_is_taken_and_one_step_further_is_refused(
        store):
    _ages(store, 3, 5)
    await _tap(store, f"{TICKETS}:followup_delay_days:4")
    assert store.settings.followup_delay_days == 4
    upd = await _tap(store, f"{TICKETS}:followup_delay_days:5")
    assert upd.callback_query.answers[-1] == (AGES_REASON, True)
    assert store.settings.followup_delay_days == 4


@pytest.mark.parametrize("key,reason", [
    ("followup_delay_days", DELAY_REASON), ("autoclose_days", CLOSE_REASON)])
async def test_an_age_below_one_is_refused_with_the_range_reason(
        store, key, reason):
    _ages(store, 1, 2)
    before = store.settings.to_dict()
    upd = await _tap(store, f"{TICKETS}:{key}:0")
    assert upd.callback_query.answers[-1] == (reason, True)
    assert store.settings.to_dict() == before


async def test_the_auto_close_age_has_no_top_and_its_plus_button_offers_the_next_step(store):
    _ages(store, 3, 500)
    upd = await _tap(store, f"{TICKETS}:autoclose_days:501")
    assert store.settings.autoclose_days == 501
    assert ("➕ 1", f"{TICKETS}:autoclose_days:502") in _buttons(upd)


async def test_an_auto_close_age_save_that_fails_is_undone_and_the_admin_is_told(
        store, monkeypatch):
    _ages(store, 3, 7)
    _break_save(store, monkeypatch)
    upd = await _tap(store, f"{TICKETS}:autoclose_days:8")
    assert store.settings.autoclose_days == 7
    assert upd.callback_query.answers[-1] == (
        "Couldn't save that. Try again.", True)


TICKET_TAPS = [f"{TICKETS}:followup_delay_days:2",
               f"{TICKETS}:autoclose_days:8",
               f"{TICKETS}:ticket_followups_enabled:0"]


@pytest.mark.parametrize("data", TICKET_TAPS)
async def test_a_user_cannot_tap_the_tickets_page_and_nothing_changes(
        store, data):
    await _assert_user_refused(store, data)


@pytest.mark.parametrize("data", TICKET_TAPS)
async def test_the_admin_in_a_group_cannot_tap_the_tickets_page_and_nothing_changes(
        store, data):
    await _assert_group_admin_refused(store, data)


def test_the_ages_are_in_the_shared_limits_table_from_one_with_no_top():
    from settings import WHOLE_NUMBER_LIMITS
    assert WHOLE_NUMBER_LIMITS["followup_delay_days"] == (
        "Follow-up delay", 1, None)
    assert WHOLE_NUMBER_LIMITS["autoclose_days"] == ("Auto-close age", 1, None)


def test_the_shared_ages_rule_refuses_auto_close_at_or_below_the_delay():
    from settings import ticket_ages_error
    assert ticket_ages_error(3, 4) == ""
    assert ticket_ages_error(3, 3) == AGES_REASON
    assert ticket_ages_error(4, 3) == AGES_REASON


async def test_the_tickets_page_has_no_restart_note(store):
    assert "restart" not in _text(await _tap(store, TICKETS)).lower()


# --- the Connections page (stories 13, 14, 15) --------------------------------

CONN = f"{ADMIN_SETTINGS}:connections"
BOOST_LABEL = "Auto-bump priority"
SHARE_LABEL = "Inactive Share after (days)"
SEARCHES_LABEL = "Searches per pass"
SHARE_REASON = "Inactive Share days must be a whole number of 1 or more."
SEARCHES_REASON = "Searches per pass must be a whole number from 1 to 500."
NONE_SET_UP = ("None of the connections these options belong to is set up. "
               "Set them up in the admin panel.")
# Each connection's setting keys on the page, by connection.
CONN_OPTIONS = {
    "bazarr": ("bazarr_fetch_subtitles", "bazarr_searches_per_pass"),
    "tautulli": ("inactive_share_days",),
    "sabnzbd": ("sabnzbd_boost",)}


def _option_keys(upd):
    return {data.split(":")[2] for _, data in _buttons(upd)
            if data.startswith(f"{CONN}:")}


async def test_the_connections_page_has_the_share_days_the_boost_and_the_subtitle_options(
        store):
    _set_up(store, *CONNECTION_NAMES)
    store.settings.inactive_share_days = 60
    store.settings.bazarr_searches_per_pass = 20
    store.settings.sabnzbd_boost = "off"
    upd = await _tap(store, CONN)
    text = _text(upd)
    assert text.startswith("🔌 <b>Connections</b>")
    assert f"{SHARE_LABEL}: 60" in text
    assert f"{SEARCHES_LABEL}: 20" in text
    assert _buttons(upd) == [
        ("✅ Fetch subtitles for tracked titles",
         f"{CONN}:bazarr_fetch_subtitles:0"),
        ("➖ 5", f"{CONN}:bazarr_searches_per_pass:15"),
        ("➕ 5", f"{CONN}:bazarr_searches_per_pass:25"),
        ("➖ 10", f"{CONN}:inactive_share_days:50"),
        ("➕ 10", f"{CONN}:inactive_share_days:70"),
        (f"🔁 {BOOST_LABEL}: Off", f"{CONN}:sabnzbd_boost:1"),
        ("⬅️ Settings", ADMIN_SETTINGS)]


@pytest.mark.parametrize("name", CONNECTION_NAMES)
async def test_an_option_shows_only_when_its_own_connection_is_set_up(
        store, name):
    _set_up(store, name)
    assert _option_keys(await _tap(store, CONN)) == set(CONN_OPTIONS[name])


@pytest.mark.parametrize("blank", ["url", "api_key"])
@pytest.mark.parametrize("name", CONNECTION_NAMES)
async def test_a_connection_with_no_address_or_no_key_hides_only_its_own_options(
        store, name, blank):
    _set_up(store, *CONNECTION_NAMES)
    setattr(store.settings, f"{name}_{blank}", "")
    others = {k for n in CONNECTION_NAMES if n != name for k in CONN_OPTIONS[n]}
    assert _option_keys(await _tap(store, CONN)) == others


async def test_with_no_connection_set_up_the_page_says_so_and_has_no_options(
        store):
    store.settings.usher_public_url = ""
    upd = await _tap(store, CONN)
    assert NONE_SET_UP in _text(upd)
    assert _buttons(upd) == [("⬅️ Settings", ADMIN_SETTINGS)]


async def test_with_no_connection_set_up_the_page_links_to_the_panel(store):
    store.settings.usher_public_url = "https://usher.example.com/admin/"
    upd = await _tap(store, CONN)
    links = [(b.text, b.url) for row in _markup(upd).inline_keyboard
             for b in row if b.url]
    assert links == [("🌐 Open admin panel", "https://usher.example.com/admin")]
    assert _buttons(upd)[-1] == ("⬅️ Settings", ADMIN_SETTINGS)


async def test_a_page_with_a_connection_set_up_does_not_say_none_is_set_up(
        store):
    _set_up(store, "tautulli")
    assert "None of the connections" not in _text(await _tap(store, CONN))


async def test_a_rejected_panel_link_redraws_the_empty_connections_page_without_it(
        store):
    store.settings.usher_public_url = "http://localhost:8080"
    upd = make_update(callback_data=CONN, user_id=ADMIN)
    q = upd.callback_query
    real_edit = q.edit_message_text

    def refuse_urls(kwargs):
        if any(b.url for row in kwargs["reply_markup"].inline_keyboard
               for b in row):
            raise BadRequest("Button_url_invalid")

    async def edit(text, **kwargs):
        refuse_urls(kwargs)
        return await real_edit(text, **kwargs)

    async def reply(text, **kwargs):
        refuse_urls(kwargs)

    q.edit_message_text = edit
    q.message.reply_text = reply
    await settings_card(upd, _ctx(store))
    shown = q.edits[-1]
    assert "None of the connections these options belong to is set up." \
        in shown["text"]
    assert not [b for row in shown["reply_markup"].inline_keyboard
                for b in row if b.url]


async def test_the_page_shows_no_key_and_no_address(store):
    _set_up(store, *CONNECTION_NAMES)
    store.settings.usher_public_url = "https://usher.example.com"
    upd = await _tap(store, CONN)
    shown = _text(upd) + " ".join(
        f"{b.text} {b.callback_data}" for row in _markup(upd).inline_keyboard
        for b in row)
    for secret in (*SECRET_KEYS.values(), *ADDRESSES.values()):
        assert secret not in shown


def test_no_field_on_the_page_edits_a_key_address_or_token():
    secret = {f.name for f in fields(Settings)
              if f.name.endswith(("_url", "_api_key", "_token"))}
    assert {"tautulli_api_key", "sabnzbd_url", "bazarr_api_key"} <= secret
    page = next(p for p in settings_admin.PAGES if p.key == "connections")
    assert not secret & {f.key for f in page.fields}


@pytest.mark.parametrize("key,tap", [
    ("inactive_share_days", 50), ("inactive_share_days", 70),
    ("bazarr_searches_per_pass", 15), ("bazarr_searches_per_pass", 25)])
async def test_a_number_tap_saves_the_stepped_value_and_redraws(store, key, tap):
    _set_up(store, *CONNECTION_NAMES)
    upd = await _tap(store, f"{CONN}:{key}:{tap}")
    assert getattr(store.settings, key) == tap
    assert _on_disk(store)[key] == tap
    label = SHARE_LABEL if key == "inactive_share_days" else SEARCHES_LABEL
    assert f"{label}: {tap}" in _text(upd)


@pytest.mark.parametrize("key,tap,reason", [
    ("inactive_share_days", 0, SHARE_REASON),
    ("inactive_share_days", -10, SHARE_REASON),
    ("bazarr_searches_per_pass", 0, SEARCHES_REASON),
    ("bazarr_searches_per_pass", 501, SEARCHES_REASON)])
async def test_a_number_tap_outside_the_panels_range_is_refused_and_nothing_is_saved(
        store, key, tap, reason):
    _set_up(store, *CONNECTION_NAMES)
    before = store.settings.to_dict()
    upd = await _tap(store, f"{CONN}:{key}:{tap}")
    assert upd.callback_query.answers[-1] == (reason, True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


async def test_a_step_that_would_cross_the_bottom_offers_the_bottom_and_the_button_at_it_offers_a_step_the_card_refuses(
        store):
    _set_up(store, *CONNECTION_NAMES)
    store.settings.inactive_share_days = 4
    assert ("➖ 10", f"{CONN}:inactive_share_days:1") in _buttons(
        await _tap(store, CONN))
    store.settings.inactive_share_days = 1
    assert ("➖ 10", f"{CONN}:inactive_share_days:-9") in _buttons(
        await _tap(store, CONN))


async def test_the_searches_plus_button_at_the_top_offers_a_step_the_card_refuses(
        store):
    _set_up(store, "bazarr")
    store.settings.bazarr_searches_per_pass = 500
    assert ("➕ 5", f"{CONN}:bazarr_searches_per_pass:505") in _buttons(
        await _tap(store, CONN))


async def test_the_share_days_save_a_very_large_number(store):
    _set_up(store, "tautulli")
    await _tap(store, f"{CONN}:inactive_share_days:100000")
    assert store.settings.inactive_share_days == 100000


async def test_the_fetch_toggle_tap_flips_only_that_setting_and_saves_it(store):
    _set_up(store, *CONNECTION_NAMES)
    before = store.settings.to_dict()
    upd = await _tap(store, f"{CONN}:bazarr_fetch_subtitles:0")
    assert store.settings.bazarr_fetch_subtitles is False
    assert _on_disk(store)["bazarr_fetch_subtitles"] is False
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {
        "bazarr_fetch_subtitles"}
    assert ("⬜ Fetch subtitles for tracked titles",
            f"{CONN}:bazarr_fetch_subtitles:1") in _buttons(upd)


BOOST_NAMES = {"off": "Off", "high": "High priority", "force": "Force"}


@pytest.mark.parametrize("current,offered", [
    ("off", 1), ("high", 2), ("force", 0)])
async def test_the_boost_button_shows_the_choice_and_offers_the_next_one_round(
        store, current, offered):
    _set_up(store, "sabnzbd")
    store.settings.sabnzbd_boost = current
    shown = f"🔁 {BOOST_LABEL}: {BOOST_NAMES[current]}"
    assert (shown, f"{CONN}:sabnzbd_boost:{offered}") in _buttons(
        await _tap(store, CONN))


@pytest.mark.parametrize("tap,want", [(0, "off"), (1, "high"), (2, "force")])
async def test_a_boost_tap_sets_the_choice_it_carries_and_saves_it(
        store, tap, want):
    _set_up(store, "sabnzbd")
    store.settings.sabnzbd_boost = "high" if want != "high" else "off"
    upd = await _tap(store, f"{CONN}:sabnzbd_boost:{tap}")
    assert store.settings.sabnzbd_boost == want
    assert _on_disk(store)["sabnzbd_boost"] == want
    assert f"🔁 {BOOST_LABEL}: {BOOST_NAMES[want]}" in [
        text for text, _ in _buttons(upd)]


async def test_a_boost_tap_for_a_choice_that_does_not_exist_changes_nothing_and_redraws(
        store):
    _set_up(store, "sabnzbd")
    store.settings.sabnzbd_boost = "high"
    before = store.settings.to_dict()
    upd = await _tap(store, f"{CONN}:sabnzbd_boost:3")
    assert store.settings.to_dict() == before
    assert f"🔁 {BOOST_LABEL}: High priority" in [
        text for text, _ in _buttons(upd)]


async def test_a_boost_tap_with_no_value_changes_nothing_and_redraws(store):
    _set_up(store, "sabnzbd")
    store.settings.sabnzbd_boost = "force"
    before = store.settings.to_dict()
    upd = await _tap(store, f"{CONN}:sabnzbd_boost")
    assert store.settings.to_dict() == before
    assert f"🔁 {BOOST_LABEL}: Force" in [text for text, _ in _buttons(upd)]


@pytest.mark.parametrize("tap", [
    f"{CONN}:inactive_share_days:50", f"{CONN}:sabnzbd_boost:1",
    f"{CONN}:bazarr_fetch_subtitles:0", f"{CONN}:bazarr_searches_per_pass:25"])
async def test_a_tap_on_an_option_whose_connection_is_not_set_up_changes_nothing(
        store, tap):
    before = store.settings.to_dict()
    upd = await _tap(store, tap)
    assert store.settings.to_dict() == before
    assert NONE_SET_UP in _text(upd)


async def test_a_tap_on_a_hidden_option_redraws_the_options_that_are_shown(
        store):
    _set_up(store, "tautulli")
    before = store.settings.to_dict()
    upd = await _tap(store, f"{CONN}:sabnzbd_boost:1")
    assert store.settings.to_dict() == before
    assert _option_keys(upd) == {"inactive_share_days"}


@pytest.mark.parametrize("tap,key", [
    (f"{CONN}:inactive_share_days:50", "inactive_share_days"),
    (f"{CONN}:sabnzbd_boost:1", "sabnzbd_boost"),
    (f"{CONN}:bazarr_fetch_subtitles:0", "bazarr_fetch_subtitles")])
async def test_a_connections_save_that_fails_is_undone_and_the_admin_is_told(
        store, monkeypatch, tap, key):
    _set_up(store, *CONNECTION_NAMES)
    was = getattr(store.settings, key)
    _break_save(store, monkeypatch)
    upd = await _tap(store, tap)
    assert getattr(store.settings, key) == was
    assert upd.callback_query.answers[-1] == (
        "Couldn't save that. Try again.", True)


CONN_TAPS = [f"{CONN}:inactive_share_days:50", f"{CONN}:sabnzbd_boost:1",
             f"{CONN}:bazarr_fetch_subtitles:0"]


@pytest.mark.parametrize("data", CONN_TAPS)
async def test_a_user_cannot_tap_the_connections_page_and_nothing_changes(
        store, data):
    _set_up(store, *CONNECTION_NAMES)
    await _assert_user_refused(store, data)


@pytest.mark.parametrize("data", CONN_TAPS)
async def test_the_admin_in_a_group_cannot_tap_the_connections_page_and_nothing_changes(
        store, data):
    _set_up(store, *CONNECTION_NAMES)
    await _assert_group_admin_refused(store, data)


def test_the_share_days_and_searches_are_in_the_shared_limits_table():
    assert WHOLE_NUMBER_LIMITS["inactive_share_days"] == (
        "Inactive Share days", 1, None)
    assert WHOLE_NUMBER_LIMITS["bazarr_searches_per_pass"] == (
        "Searches per pass", 1, 500)


async def test_the_connections_page_and_menu_text_name_none_of_bazarr_tautulli_sabnzbd_sonarr_radarr_or_seerr(store):
    _set_up(store, *CONNECTION_NAMES)
    store.settings.usher_public_url = "https://usher.example.com"
    shown = _text(await _tap(store, CONN)) + _text(
        await _tap(store, ADMIN_SETTINGS))
    assert not re.search(r"Bazarr|Tautulli|SABnzbd|Sonarr|Radarr|Seerr", shown)
