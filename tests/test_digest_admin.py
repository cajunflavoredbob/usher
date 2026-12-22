"""The Admin Hub's Digests card: the Digest and Coming soon switches and the
Daily, Weekly and Monthly slots, set with buttons that save at once to the
settings the panel edits."""
from __future__ import annotations

import json
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import local_time
from bot import digest_admin
from bot.admin_hub import render_admin_hub
from bot.callback_prefixes import ADMIN_DIGESTS
from bot.digest_admin import digests_card
from bot.hub import hub_rows
from settings import SettingsStore
from tests._handler_harness import make_ctx, make_update

ADMIN = 999


@pytest.fixture
def store(tmp_path):
    s = SettingsStore(tmp_path / "settings.json")
    s.settings.time_zone = "Asia/Kolkata"
    return s


def _ctx(store):
    return make_ctx(admin_id=ADMIN,
                    bot_data_overrides={"settings_store": store})


async def _tap(store, data=ADMIN_DIGESTS, user_id=ADMIN):
    upd = make_update(callback_data=data, user_id=user_id)
    await digests_card(upd, _ctx(store))
    return upd


def _buttons(upd):
    markup = upd.callback_query.edits[-1]["reply_markup"]
    return [(b.text, b.callback_data) for row in markup.inline_keyboard
            for b in row]


def _text(upd):
    return upd.callback_query.edits[-1]["text"]


def _on_disk(store):
    return json.loads(store.path.read_text())


# --- the Hub button and the card (stories 37, 38, 39) -----------------------

async def test_hub_has_a_digests_button_and_at_most_two_per_row():
    for sab in (None, object()):
        ctx = make_ctx(admin_id=ADMIN)
        ctx.bot_data["sabnzbd"] = sab
        view = await render_admin_hub(None, ctx)
        assert ("📰 Digests", ADMIN_DIGESTS) in [
            (b.text, b.callback_data) for b in view.buttons]
        assert all(len(r) <= 2 for r in hub_rows(view.buttons))


async def test_one_card_holds_both_switches_and_all_three_slots(store):
    upd = await _tap(store)
    edit = upd.callback_query.edits[-1]
    assert edit["text"].startswith("📰 <b>Digests</b>")
    assert edit["parse_mode"] == "HTML"
    assert _buttons(upd) == [
        ("✅ Digest", f"{ADMIN_DIGESTS}:digest_enabled"),
        ("✅ Coming soon", f"{ADMIN_DIGESTS}:coming_soon_enabled"),
        ("✅ Daily", f"{ADMIN_DIGESTS}:daily_on"),
        ("⬅️ Earlier", f"{ADMIN_DIGESTS}:daily_hour:-1"),
        ("Later ➡️", f"{ADMIN_DIGESTS}:daily_hour:1"),
        ("✅ Weekly", f"{ADMIN_DIGESTS}:weekly_on"),
        ("📅 Sundays", f"{ADMIN_DIGESTS}:weekly_day"),
        ("⬅️ Earlier", f"{ADMIN_DIGESTS}:weekly_hour:-1"),
        ("Later ➡️", f"{ADMIN_DIGESTS}:weekly_hour:1"),
        ("✅ Monthly", f"{ADMIN_DIGESTS}:monthly_on"),
        ("📅 the 1st", f"{ADMIN_DIGESTS}:monthly_when"),
        ("⬅️ Earlier", f"{ADMIN_DIGESTS}:monthly_hour:-1"),
        ("Later ➡️", f"{ADMIN_DIGESTS}:monthly_hour:1"),
        ("⬅️ Admin", "hubo:admin")]


async def test_the_card_names_each_slot_with_its_schedule(store):
    text = _text(await _tap(store))
    assert "Daily: every day at 6:00 PM IST" in text
    assert "Weekly: Sundays at 6:00 PM IST" in text
    assert "Monthly: the 1st at 6:00 PM IST" in text


async def test_no_card_row_holds_more_than_two_buttons(store):
    upd = await _tap(store)
    markup = upd.callback_query.edits[-1]["reply_markup"]
    assert all(len(row) <= 2 for row in markup.inline_keyboard)


async def test_a_switch_shows_off_when_the_setting_is_off(store):
    s = store.settings
    s.digest_enabled = s.coming_soon_enabled = False
    s.daily_on = s.weekly_on = s.monthly_on = False
    upd = await _tap(store)
    labels = [t for t, _ in _buttons(upd)]
    assert labels[:2] == ["⬜ Digest", "⬜ Coming soon"]
    assert {"⬜ Daily", "⬜ Weekly", "⬜ Monthly"} <= set(labels)
    assert "Daily: every day at 6:00 PM IST (off)" in _text(upd)


async def test_the_monthly_button_names_the_day_it_is_on(store):
    store.settings.monthly_when = "end"
    upd = await _tap(store)
    assert ("📅 the last day", f"{ADMIN_DIGESTS}:monthly_when") in _buttons(upd)


# --- every tap saves at once and redraws (stories 39 to 43, 45) -------------

@pytest.mark.parametrize("setting", [
    "digest_enabled", "coming_soon_enabled", "daily_on", "weekly_on",
    "monthly_on"])
async def test_a_switch_tap_flips_only_that_setting_and_saves_it(store, setting):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_DIGESTS}:{setting}")
    assert getattr(store.settings, setting) is False
    assert _on_disk(store)[setting] is False
    after = store.settings.to_dict()
    assert {k for k in after if after[k] != before[k]} == {setting}
    assert _text(upd).startswith("📰 <b>Digests</b>")
    await _tap(store, f"{ADMIN_DIGESTS}:{setting}")
    assert getattr(store.settings, setting) is True


@pytest.mark.parametrize("setting", ["daily_hour", "weekly_hour",
                                     "monthly_hour"])
async def test_the_hour_buttons_move_one_hour_and_save(store, setting):
    await _tap(store, f"{ADMIN_DIGESTS}:{setting}:1")
    assert getattr(store.settings, setting) == 19
    assert _on_disk(store)[setting] == 19
    await _tap(store, f"{ADMIN_DIGESTS}:{setting}:-1")
    await _tap(store, f"{ADMIN_DIGESTS}:{setting}:-1")
    assert getattr(store.settings, setting) == 17


async def test_hours_wrap_between_23_and_0(store):
    store.settings.daily_hour = 23
    await _tap(store, f"{ADMIN_DIGESTS}:daily_hour:1")
    assert store.settings.daily_hour == 0
    await _tap(store, f"{ADMIN_DIGESTS}:daily_hour:-1")
    assert store.settings.daily_hour == 23


async def test_an_hour_tap_shows_the_new_hour_on_the_card(store):
    text = _text(await _tap(store, f"{ADMIN_DIGESTS}:weekly_hour:1"))
    assert "Weekly: Sundays at 7:00 PM IST" in text
    assert "Daily: every day at 6:00 PM IST" in text


async def test_the_weekday_button_steps_forward_and_wraps_after_sunday(store):
    upd = await _tap(store, f"{ADMIN_DIGESTS}:weekly_day")
    assert store.settings.weekly_day == 0
    assert ("📅 Mondays", f"{ADMIN_DIGESTS}:weekly_day") in _buttons(upd)
    await _tap(store, f"{ADMIN_DIGESTS}:weekly_day")
    assert store.settings.weekly_day == 1
    assert _on_disk(store)["weekly_day"] == 1


async def test_the_monthly_button_cycles_start_middle_end(store):
    seen = []
    for _ in range(3):
        await _tap(store, f"{ADMIN_DIGESTS}:monthly_when")
        seen.append(store.settings.monthly_when)
    assert seen == ["middle", "end", "start"]
    await _tap(store, f"{ADMIN_DIGESTS}:monthly_when")
    assert _on_disk(store)["monthly_when"] == "middle"


async def test_a_change_made_in_the_bot_is_saved_to_settings_json(store):
    await _tap(store, f"{ADMIN_DIGESTS}:daily_hour:1")
    assert SettingsStore(store.path).settings.daily_hour == 19


async def test_a_saved_change_to_the_settings_shows_on_the_next_card(store):
    store.settings.weekly_hour = 9
    store.settings.monthly_when = "middle"
    store.save()
    upd = await _tap(store)
    assert "Weekly: Sundays at 9:00 AM IST" in _text(upd)
    assert ("📅 the 15th", f"{ADMIN_DIGESTS}:monthly_when") in _buttons(upd)


async def test_an_unknown_setting_changes_nothing_and_redraws(store):
    before = store.settings.to_dict()
    upd = await _tap(store, f"{ADMIN_DIGESTS}:time_zone")
    assert store.settings.to_dict() == before
    assert _text(upd).startswith("📰 <b>Digests</b>")


async def test_a_step_that_is_not_one_hour_changes_nothing_in_the_handler(store):
    await _tap(store, f"{ADMIN_DIGESTS}:daily_hour:5")
    await _tap(store, f"{ADMIN_DIGESTS}:daily_hour:x")
    assert store.settings.daily_hour == 18


async def test_a_save_a_restore_froze_is_undone_and_the_admin_is_told(store):
    store.write_restored(b"{}")
    upd = await _tap(store, f"{ADMIN_DIGESTS}:daily_on")
    assert store.settings.daily_on is True
    assert upd.callback_query.answers[-1] == (
        "Usher is restarting; your change was not saved.", True)


async def test_a_save_that_fails_is_undone_and_the_admin_is_told(
        store, monkeypatch):
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(store, "save", boom)
    upd = await _tap(store, f"{ADMIN_DIGESTS}:daily_on")
    assert store.settings.daily_on is True
    assert upd.callback_query.answers[-1] == (
        "Couldn't save that. Try again.", True)


async def test_a_failed_save_keeps_a_change_another_tap_made_meanwhile(
        store, monkeypatch):
    async def fails_after_another_tap():
        store.settings.daily_hour = 7
        return False
    monkeypatch.setattr(store, "save_async", fails_after_another_tap)
    await _tap(store, f"{ADMIN_DIGESTS}:daily_hour:1")
    assert store.settings.daily_hour == 7


async def test_a_telegram_error_on_the_answer_still_redraws_the_card(store):
    from telegram.error import BadRequest
    upd = make_update(callback_data=f"{ADMIN_DIGESTS}:daily_on",
                      user_id=ADMIN)
    real = upd.callback_query.answer

    async def late(text="", show_alert=False):
        if not text:
            raise BadRequest("Query is too old")
        await real(text, show_alert)
    upd.callback_query.answer = late
    await digests_card(upd, _ctx(store))
    assert store.settings.daily_on is False
    assert "(off)" in _text(upd)


# --- the UTC note (story 46) ------------------------------------------

async def test_the_card_says_times_are_in_utc_when_the_zone_is_utc(store):
    store.settings.time_zone = "UTC"
    text = _text(await _tap(store))
    assert "Times are in UTC. Change the time zone in the panel." in text
    assert "Weekly: Sundays at 6:00 PM UTC" in text


async def test_with_no_zone_chosen_the_containers_utc_gets_the_note(
        store, monkeypatch):
    store.settings.time_zone = ""
    monkeypatch.setenv("TZ", "UTC")
    assert "Times are in UTC." in _text(await _tap(store))


async def test_with_no_zone_and_no_tz_set_the_lines_name_the_system_zone(
        store, monkeypatch):
    store.settings.time_zone = ""
    monkeypatch.delenv("TZ", raising=False)
    zone = ZoneInfo("Asia/Kolkata")
    monkeypatch.setattr(local_time, "_wall_to_local",
                        lambda naive: naive.replace(tzinfo=zone))
    monkeypatch.setattr(local_time, "_utc_to_local",
                        lambda aware: aware.astimezone(zone))
    text = _text(await _tap(store))
    assert "Weekly: Sundays at 6:00 PM IST" in text
    assert "UTC" not in text


async def test_with_no_zone_and_no_tz_set_on_a_utc_system_the_note_shows(
        store, monkeypatch):
    store.settings.time_zone = ""
    monkeypatch.delenv("TZ", raising=False)
    utc = ZoneInfo("UTC")
    monkeypatch.setattr(local_time, "_wall_to_local",
                        lambda naive: naive.replace(tzinfo=utc))
    monkeypatch.setattr(local_time, "_utc_to_local",
                        lambda aware: aware.astimezone(utc))
    text = _text(await _tap(store))
    assert "Weekly: Sundays at 6:00 PM UTC" in text
    assert "Times are in UTC. Change the time zone in the panel." in text


@pytest.mark.parametrize("zone", ["", "UTC", "Asia/Kolkata"])
async def test_the_note_shows_exactly_when_the_lines_say_utc(
        store, monkeypatch, zone):
    store.settings.time_zone = zone
    monkeypatch.delenv("TZ", raising=False)
    text = _text(await _tap(store))
    says_utc = "Daily: every day at 6:00 PM UTC" in text
    assert says_utc == ("Times are in UTC." in text)


async def test_the_card_has_no_utc_note_in_another_zone(store):
    assert "UTC" not in _text(await _tap(store))


# --- Admin only, DM only (story 52) -----------------------------------------

@pytest.mark.parametrize("data", [
    ADMIN_DIGESTS, f"{ADMIN_DIGESTS}:daily_on",
    f"{ADMIN_DIGESTS}:daily_hour:1", f"{ADMIN_DIGESTS}:weekly_day"])
async def test_a_non_admin_is_refused_and_nothing_changes(store, data):
    before = store.settings.to_dict()
    upd = await _tap(store, data, user_id=42)
    assert upd.callback_query.answers[-1] == ("Admin only.", True)
    assert upd.callback_query.edits == []
    assert store.settings.to_dict() == before


@pytest.mark.parametrize("data", [ADMIN_DIGESTS, f"{ADMIN_DIGESTS}:daily_on"])
async def test_the_admin_in_a_group_is_told_to_dm_and_nothing_changes(
        store, data):
    before = store.settings.to_dict()
    upd = make_update(callback_data=data, user_id=ADMIN)
    upd.effective_chat.type = "group"
    await digests_card(upd, _ctx(store))
    assert upd.callback_query.answers[-1] == ("DM me /admin", True)
    assert upd.callback_query.edits == []
    assert store.settings.to_dict() == before


def test_the_digests_handler_is_registered_before_the_catch_all():
    src = (Path(__file__).resolve().parent.parent / "bot" / "app.py").read_text(encoding="utf-8")
    last = src.index("CallbackQueryHandler(unmatched_callback)")
    found = re.search(r"CallbackQueryHandler\(digests_card,", src)
    assert found and found.start() < last
    assert digest_admin.PATTERN.match(ADMIN_DIGESTS)
    assert digest_admin.PATTERN.match(f"{ADMIN_DIGESTS}:daily_hour:-1")
    assert not digest_admin.PATTERN.match(f"{ADMIN_DIGESTS}x")
