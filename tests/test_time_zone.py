"""The Admin's Time zone setting: the helper's fallbacks, where the Digest
and Coming this week read it, and the panel's dropdown and save."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import local_time
from bot import coming_week, digest
from bot.callback_prefixes import REQUESTS_WEEK
from settings import Settings

from tests._handler_harness import make_ctx, make_link, make_update
from tests.test_settings_overview import _get, _post, client  # noqa: F401


# --- the helper ----------------------------------------------------------------

def test_a_known_name_gives_that_zone():
    assert local_time.local_zone("America/Chicago") == ZoneInfo("America/Chicago")


@pytest.mark.parametrize("name", ["", "   ", "Mars/Olympus", "not a zone", "../etc"])
def test_an_empty_or_unknown_name_gives_the_container_zone(name):
    assert local_time.local_zone(name) == local_time.container_zone()


def test_the_container_zone_follows_a_valid_TZ_and_survives_a_bad_one(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert local_time.container_zone() == ZoneInfo("Asia/Tokyo")
    assert local_time.container_zone_label() == "Asia/Tokyo"
    monkeypatch.setenv("TZ", "Nowhere/Bad")
    assert local_time.container_zone() is not None
    assert isinstance(local_time.container_zone_label(), str)


def test_the_label_names_the_zone_in_effect(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert local_time.zone_label("Europe/Paris") == "Europe/Paris"
    assert local_time.zone_label("bogus") == "Asia/Tokyo"
    assert local_time.zone_label("") == "Asia/Tokyo"


def test_the_setting_is_read_from_the_file_and_defaults_to_empty():
    assert Settings.from_dict({}).time_zone == ""
    assert Settings.from_dict({"time_zone": None}).time_zone == ""
    assert Settings.from_dict({"time_zone": " Europe/Paris "}).time_zone == "Europe/Paris"


# --- the Digest ------------------------------------------------------------------

async def test_the_digest_job_asks_for_now_in_the_saved_zone(monkeypatch):
    seen = []

    def fake_now(name=""):
        seen.append(name)
        return datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(digest, "now_local", fake_now)
    ctx = make_ctx(admin_id=1)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.digest_enabled, cfg.time_zone = True, "Pacific/Auckland"
    await digest.run_digest_if_due(ctx.application)
    cfg.time_zone = "Europe/Paris"  # a later save, no restart
    await digest.run_digest_if_due(ctx.application)
    assert seen == ["Pacific/Auckland", "Europe/Paris"]


def test_the_digest_window_is_the_previous_day_in_the_chosen_zone():
    now = datetime(2026, 11, 14, 18, 0, tzinfo=ZoneInfo("America/Chicago"))
    start, end = digest._day_window(now)
    assert (start, end) == ("2026-11-13 06:00:00", "2026-11-14 06:00:00")


# --- Coming this week -----------------------------------------------------------

def test_an_episode_day_follows_the_chosen_zone():
    raw = "2026-11-14T02:00:00Z"
    assert coming_week._day_of_episode(
        raw, ZoneInfo("America/Chicago")) == date(2026, 11, 13)
    assert coming_week._day_of_episode(
        raw, ZoneInfo("Asia/Tokyo")) == date(2026, 11, 14)


async def test_the_week_starts_today_in_the_saved_zone():
    ctx = make_ctx(admin_id=999)
    store = SimpleNamespace(
        get=AsyncMock(return_value=make_link(telegram_id=42)),
        list_follow_ids=AsyncMock(return_value=[]))
    sonarr = SimpleNamespace(get_calendar=AsyncMock(return_value=[]))
    ctx.bot_data.update(store=store, sonarr=sonarr, radarr=None)
    ctx.bot_data["settings_store"].settings.time_zone = "Pacific/Kiritimati"
    upd = make_update(callback_data=REQUESTS_WEEK, user_id=42)
    await coming_week.coming_week_hub(upd, ctx)
    start = sonarr.get_calendar.await_args.args[0]
    assert start == datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()


# --- the panel -------------------------------------------------------------------

async def test_the_messages_page_has_a_time_zone_dropdown_with_the_container_default(client):
    html = await (await _get(client, "/admin/messages")).text()
    assert 'name="time_zone"' in html
    assert '<option value="" selected>Same as the container (' in html
    assert '<option value="America/Chicago">' in html
    assert "the container's own zone, because none is chosen" in html


async def test_saving_a_zone_keeps_it_selected_and_says_it_is_in_use(client):
    r = await _post(client, "/admin/messages", {
        "digest_hour": "6", "time_zone": "America/Chicago"})
    assert r.status == 200
    assert client.store.settings.time_zone == "America/Chicago"
    html = await (await _get(client, "/admin/messages")).text()
    assert '<option value="America/Chicago" selected>' in html
    assert "In use: America/Chicago" in html


async def test_choosing_the_container_default_clears_the_saved_zone(client):
    client.store.settings.time_zone = "Europe/Paris"
    await _post(client, "/admin/messages", {"digest_hour": "6", "time_zone": ""})
    assert client.store.settings.time_zone == ""


async def test_an_unknown_zone_is_refused_and_nothing_is_saved(client):
    r = await _post(client, "/admin/messages", {
        "digest_hour": "6", "time_zone": "Mars/Olympus"})
    assert r.status == 400
    assert "Pick a time zone from the list." in await r.text()
    assert client.store.settings.time_zone == ""


# --- the panel's "tested" times --------------------------------------------------

def test_a_tested_time_uses_the_chosen_zone():
    import conn_status
    at = int(datetime(2026, 11, 14, 3, 30, tzinfo=timezone.utc).timestamp())
    now = at + 60
    item = {"at": at, "source": "admin"}
    assert conn_status.when_text(
        item, now, ZoneInfo("America/Chicago")) == "tested today 21:30"
    assert conn_status.when_text(
        item, now, ZoneInfo("Asia/Tokyo")) == "tested today 12:30"
