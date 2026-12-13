"""The Admin Hub's Settings menu and its pages: the menu mirrors the panel's
page names and order, each page is a card of fields that save at once to the
settings the panel edits, and only the Admin in a DM gets any of it."""
from __future__ import annotations

import json

import pytest

from bot import settings_admin
from bot.admin_hub import render_admin_hub
from bot.callback_prefixes import ADMIN_SETTINGS
from bot.hub import hub_rows
from bot.settings_admin import Field, Page, settings_card
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_update
from webui import TOPICS

ADMIN = 999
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


def _ctx(store):
    return make_ctx(admin_id=ADMIN,
                    bot_data_overrides={"settings_store": store})


async def _tap(store, data=ADMIN_SETTINGS, user_id=ADMIN):
    upd = make_update(callback_data=data, user_id=user_id)
    await settings_card(upd, _ctx(store))
    return upd


def _markup(upd):
    return upd.callback_query.edits[-1]["reply_markup"]


def _buttons(upd):
    return [(b.text, b.callback_data) for row in _markup(upd).inline_keyboard
            for b in row]


def _text(upd):
    return upd.callback_query.edits[-1]["text"]


def _on_disk(store):
    return json.loads(store.path.read_text())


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
        ("💬 Messages to Users", f"{ADMIN_SETTINGS}:messages"),
        ("⬅️ Admin", "hubo:admin")]


def test_the_page_names_and_their_order_match_the_panels():
    panel = [t.title for t in TOPICS if t.group == "features"]
    names = [p.title for p in settings_admin.PAGES]
    assert names
    assert names == [n for n in panel if n in names]


def test_every_page_names_a_panel_page_by_its_key():
    by_key = {t.key: t.title for t in TOPICS}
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
    ] + [("⬅️ Settings", ADMIN_SETTINGS)]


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


async def test_a_change_made_on_the_live_settings_shows_on_the_next_card(store):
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
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(store, "save", boom)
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
    before = store.settings.to_dict()
    upd = await _tap(store, data, user_id=42)
    assert upd.callback_query.answers[-1] == ("Admin only.", True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


@pytest.mark.parametrize("data", [
    ADMIN_SETTINGS, f"{ADMIN_SETTINGS}:messages",
    f"{ADMIN_SETTINGS}:messages:tg_notify_issues:0"])
async def test_the_admin_in_a_group_is_refused_and_nothing_changes(store, data):
    before = store.settings.to_dict()
    upd = make_update(callback_data=data, user_id=ADMIN)
    upd.effective_chat.type = "supergroup"
    await settings_card(upd, _ctx(store))
    assert upd.callback_query.answers[-1] == ("DM me /admin", True)
    assert not upd.callback_query.edits
    assert store.settings.to_dict() == before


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


@pytest.mark.parametrize("value", ["0", "1"])
@pytest.mark.parametrize("page,field", _every_field())
def test_every_fields_callback_data_fits_telegrams_limit_and_the_route(
        page, field, value):
    data = f"{ADMIN_SETTINGS}:{page}:{field}:{value}"
    assert len(data.encode()) <= 64
    assert settings_admin.PATTERN.match(data)


@pytest.mark.parametrize("page", settings_admin.PAGES, ids=lambda p: p.key)
async def test_every_page_keeps_two_buttons_a_row_and_goes_back_to_settings(
        store, page):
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
        assert isinstance(getattr(store.settings, field.key), bool)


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
