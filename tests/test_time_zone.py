"""The Admin's Time zone setting: the helper's fallbacks, where the Digest
and Coming this week read it, and the panel's dropdown and save."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import conn_status
import local_time
import webui
from bot import coming_soon, coming_week, digest, playback, shared
from bot.callback_prefixes import REQUESTS_WEEK
from settings import Settings

from tests._handler_harness import make_ctx, make_link, make_update
from tests import test_coming_soon as soon
from tests.test_digest import _ctx, _link, _sends, _ticks
from tests.test_settings_overview import _get, _post, client  # noqa: F401


# --- the helper ----------------------------------------------------------------

def test_a_known_name_gives_that_zone():
    assert local_time.local_zone("America/Chicago") == ZoneInfo("America/Chicago")


@pytest.mark.parametrize("name", ["", "   ", "Mars/Olympus", "not a zone", "../etc"])
def test_an_empty_or_unknown_name_gives_the_container_zone(name):
    assert local_time.local_zone(name) == local_time.container_zone()


def test_the_container_zone_follows_a_valid_TZ(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert local_time.container_zone() == ZoneInfo("Asia/Tokyo")
    assert local_time.container_zone_label() == "Asia/Tokyo"


@pytest.mark.parametrize("tz", [None, "", "Nowhere/Bad"])
def test_with_TZ_unset_or_bad_the_system_rules_apply_date_by_date(monkeypatch, tz):
    if tz is None:
        monkeypatch.delenv("TZ", raising=False)
    else:
        monkeypatch.setenv("TZ", tz)
    assert local_time.container_zone() is None
    assert local_time.local_zone("bogus") is None
    assert local_time.container_zone_label() == (
        datetime.now().astimezone().tzname() or "UTC")


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_the_system_zone_keeps_daylight_saving_per_date(monkeypatch):
    # A POSIX rule is not a zone name, so container_zone() is None and the
    # system's rules apply: winter and summer instants get different offsets.
    monkeypatch.setenv("TZ", "CST6CDT,M3.2.0,M11.1.0")
    time.tzset()
    try:
        zone = local_time.container_zone()
        assert zone is None
        winter = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
        summer = datetime(2026, 7, 15, 12, tzinfo=timezone.utc)
        assert (winter.astimezone(zone).utcoffset()
                != summer.astimezone(zone).utcoffset())
        assert coming_week._day_of_episode(
            "2026-07-15T04:30:00Z", zone) == date(2026, 7, 14)
        assert coming_week._day_of_episode(
            "2026-01-15T05:30:00Z", zone) == date(2026, 1, 14)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_zone_for_reads_the_saved_name_and_empty_means_the_container_zone():
    s = Settings.from_dict({"time_zone": "Europe/Paris"})
    assert local_time.zone_for(s) == ZoneInfo("Europe/Paris")
    assert local_time.zone_for(Settings.from_dict({})) == local_time.container_zone()


def test_a_saved_name_in_another_letter_case_is_used_not_just_shown():
    assert local_time.local_zone("america/chicago") == ZoneInfo("America/Chicago")
    assert local_time.zone_for(
        Settings.from_dict({"time_zone": " ASIA/tokyo "})) == ZoneInfo("Asia/Tokyo")


def test_a_name_matches_its_listed_spelling_without_regard_to_case():
    assert local_time.canonical_zone(" asia/tokyo ") == "Asia/Tokyo"
    assert local_time.canonical_zone("posix/Asia/Tokyo") is None
    assert local_time.canonical_zone("") is None
    assert local_time.is_known_zone("EUROPE/PARIS")


def test_the_zone_list_is_read_once(monkeypatch):
    calls = []
    real = local_time.available_timezones
    monkeypatch.setattr(local_time, "available_timezones",
                        lambda: calls.append(1) or real())
    local_time._names.cache_clear()
    try:
        local_time.zone_names()
        local_time.zone_names()
        assert len(calls) == 1
    finally:
        monkeypatch.undo()
        local_time._names.cache_clear()


def test_a_date_is_the_day_in_the_chosen_zone():
    at = datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc)
    assert local_time.date_text(at, ZoneInfo("America/Chicago")) == "2026-11-13"
    assert local_time.date_text(at, ZoneInfo("Asia/Tokyo")) == "2026-11-14"


def test_the_setting_is_read_from_the_file_and_defaults_to_empty():
    assert Settings.from_dict({}).time_zone == ""
    assert Settings.from_dict({"time_zone": None}).time_zone == ""
    assert Settings.from_dict({"time_zone": " Europe/Paris "}).time_zone == "Europe/Paris"


# --- the Digest ------------------------------------------------------------------

async def test_the_digest_job_asks_for_now_in_the_saved_zone(monkeypatch):
    seen = []

    def fake_now(zone=None):
        seen.append(zone)
        return datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(digest, "now_local", fake_now)
    ctx = make_ctx(admin_id=1)
    cfg = ctx.bot_data["settings_store"].settings
    cfg.digest_enabled, cfg.time_zone = True, "Pacific/Auckland"
    await digest.run_digest_if_due(ctx.application)
    cfg.time_zone = "Europe/Paris"  # a later save, no restart
    await digest.run_digest_if_due(ctx.application)
    assert seen == [ZoneInfo("Pacific/Auckland"), ZoneInfo("Europe/Paris")]


async def test_the_digest_hour_is_read_in_the_saved_zone_end_to_end(fresh_store, monkeypatch):
    instant = datetime(2026, 11, 15, 5, 5, tzinfo=timezone.utc)  # 18:05 in Auckland
    monkeypatch.setattr(digest, "now_local", lambda zone=None: instant.astimezone(zone))
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    # Inside the last 24 hours ...
    await fresh_store.add_new_content("radarr:1", "movie", 550, "Fight Club",
                                      added_at="2026-11-14 20:00:00")
    # ... and before them.
    await fresh_store.add_new_content("radarr:2", "movie", 680, "Pulp Fiction",
                                      added_at="2026-11-14 03:00:00")
    ctx = _ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.time_zone = "Pacific/Auckland"
    assert await digest.run_digest_if_due(ctx.application) == 1
    text = _sends(ctx)[0].kwargs["text"]
    assert "Fight Club" in text and "Pulp Fiction" not in text


async def _rows(store, **titles):
    """Add one movie per title (name=added_at) to new_content."""
    for i, (title, added_at) in enumerate(titles.items()):
        await store.add_new_content(f"r:{title}", "movie", 100 + i, title,
                                    added_at=added_at)


async def _run_at(store, zone, utc_instant, hour=18):
    """Run the Digest job as it would at `utc_instant` with the Admin's zone
    and Daily hour; returns the text sent, or None when nothing went out."""
    ctx = _ctx(store, hour=hour)
    ctx.bot_data["settings_store"].settings.time_zone = zone
    sent = await digest.run_digest_if_due(
        ctx.application, utc_instant.astimezone(ZoneInfo(zone)))
    sends = _sends(ctx)
    assert sent == len(sends)
    return sends[0].kwargs["text"] if sends else None


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


async def test_moving_the_zone_covers_each_moment_once(fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    await _rows(fresh_store, Alpha="2026-11-14 10:00:00",
                Bravo="2026-11-15 05:04:59", Charlie="2026-11-15 05:05:01",
                Delta="2026-11-15 23:59:59", Late="2026-11-16 00:06:00")
    # Auckland at 18:05 local is 05:05 UTC on the 15th; Chicago at 18:05 local
    # on the 15th is 00:05 UTC on the 16th.
    first = await _run_at(fresh_store, "Pacific/Auckland", _utc(2026, 11, 15, 5, 5))
    assert "Alpha" in first and "Bravo" in first
    assert "Charlie" not in first
    second = await _run_at(fresh_store, "America/Chicago", _utc(2026, 11, 16, 0, 5))
    assert "Charlie" in second and "Delta" in second
    assert "Alpha" not in second and "Bravo" not in second and "Late" not in second


async def test_moving_the_hour_later_the_same_day_covers_only_what_came_since(
        fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    await _rows(fresh_store, Alpha="2026-11-13 12:00:00",
                Bravo="2026-11-14 12:00:00")
    first = await _run_at(fresh_store, "UTC", _utc(2026, 11, 14, 6, 5), hour=6)
    assert "Alpha" in first and "Bravo" not in first
    second = await _run_at(fresh_store, "UTC", _utc(2026, 11, 14, 18, 5), hour=18)
    assert "Bravo" in second and "Alpha" not in second


async def test_moving_the_hour_earlier_still_sends_the_next_day(fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    await _rows(fresh_store, Alpha="2026-11-14 12:00:00",
                Bravo="2026-11-14 19:00:00")
    assert await _run_at(fresh_store, "UTC", _utc(2026, 11, 14, 18, 5), hour=18)
    text = await _run_at(fresh_store, "UTC", _utc(2026, 11, 15, 5, 5), hour=5)
    assert "Bravo" in text and "Alpha" not in text


async def test_a_date_mark_from_an_earlier_version_still_blocks_that_day(fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    await _rows(fresh_store, Alpha="2026-11-13 12:00:00",
                Bravo="2026-11-14 12:00:00")
    await fresh_store.set_poller_mark(digest.DIGEST_SENT_MARK, "2026-11-14")
    assert await _run_at(fresh_store, "UTC", _utc(2026, 11, 14, 18, 5)) is None
    text = await _run_at(fresh_store, "UTC", _utc(2026, 11, 15, 18, 5))
    assert "Bravo" in text and "Alpha" not in text


async def test_a_covered_mark_from_an_earlier_version_blocks_that_day_and_starts_the_next_period(
        fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    await _rows(fresh_store, Alpha="2026-11-13 12:00:00",
                Bravo="2026-11-14 12:00:00")
    await fresh_store.set_poller_mark(digest.DIGEST_SENT_MARK,
                                      "covered 2026-11-14 00:00:00")
    assert await _run_at(fresh_store, "UTC", _utc(2026, 11, 14, 18, 5)) is None
    text = await _run_at(fresh_store, "UTC", _utc(2026, 11, 15, 18, 5))
    assert "Bravo" in text and "Alpha" not in text


# --- Coming this week -----------------------------------------------------------

def test_an_episode_day_follows_the_chosen_zone():
    raw = "2026-11-14T02:00:00Z"
    assert coming_week._day_of_episode(
        raw, ZoneInfo("America/Chicago")) == date(2026, 11, 13)
    assert coming_week._day_of_episode(
        raw, ZoneInfo("Asia/Tokyo")) == date(2026, 11, 14)


async def test_the_week_starts_today_in_the_saved_zone(monkeypatch):
    frozen = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)  # 11-15 02:00 on Kiritimati

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen.astimezone(tz) if tz else frozen.replace(tzinfo=None)

    monkeypatch.setattr(coming_week, "datetime", _Frozen)
    ctx = make_ctx(admin_id=999)
    store = SimpleNamespace(
        get=AsyncMock(return_value=make_link(telegram_id=42)),
        list_follow_ids=AsyncMock(return_value=[]))
    sonarr = SimpleNamespace(get_calendar=AsyncMock(return_value=[]))
    ctx.bot_data.update(store=store, sonarr=sonarr, radarr=None)
    ctx.bot_data["settings_store"].settings.time_zone = "Pacific/Kiritimati"
    upd = make_update(callback_data=REQUESTS_WEEK, user_id=42)
    await coming_week.coming_week_hub(upd, ctx)
    assert sonarr.get_calendar.await_args.args[0] == "2026-11-15"


# --- the panel -------------------------------------------------------------------

async def test_the_messages_page_has_a_time_zone_dropdown_with_the_container_default(client):
    html = await (await _get(client, "/admin/messages")).text()
    assert 'name="time_zone"' in html
    assert '<option value="" selected>Same as the container (' in html
    assert '<option value="America/Chicago">' in html
    assert "the container's own zone, because none is chosen" in html


async def test_saving_a_zone_keeps_it_selected_and_says_it_is_in_use(client):
    r = await _post(client, "/admin/messages", {
        "daily_hour": "6", "time_zone": "America/Chicago"})
    assert r.status == 200
    assert client.store.settings.time_zone == "America/Chicago"
    html = await (await _get(client, "/admin/messages")).text()
    assert '<option value="America/Chicago" selected>' in html
    assert "In use: America/Chicago" in html


async def test_a_saved_name_in_another_letter_case_is_selected_under_its_listed_name(client):
    client.store.settings.time_zone = "asia/tokyo"
    html = await (await _get(client, "/admin/messages")).text()
    assert '<option value="Asia/Tokyo" selected>' in html
    assert "In use: Asia/Tokyo" in html


async def test_a_name_posted_in_another_letter_case_is_saved_under_its_listed_name(client):
    r = await _post(client, "/admin/messages", {
        "daily_hour": "6", "time_zone": "asia/tokyo"})
    assert r.status == 200
    assert client.store.settings.time_zone == "Asia/Tokyo"


async def test_a_name_that_is_not_in_the_list_is_refused(client):
    r = await _post(client, "/admin/messages", {
        "daily_hour": "6", "time_zone": "posix/Asia/Tokyo"})
    assert r.status == 400
    assert client.store.settings.time_zone == ""


async def test_an_unknown_saved_zone_is_said_to_be_unknown_not_unchosen(client):
    client.store.settings.time_zone = "Mars/Olympus"
    html = await (await _get(client, "/admin/messages")).text()
    assert "because the saved zone is not known" in html
    assert "because none is chosen" not in html
    assert '<option value="" selected>' in html


async def test_choosing_the_container_default_clears_the_saved_zone(client):
    client.store.settings.time_zone = "Europe/Paris"
    await _post(client, "/admin/messages", {"daily_hour": "6", "time_zone": ""})
    assert client.store.settings.time_zone == ""


async def test_an_unknown_zone_is_refused_and_nothing_is_saved(client):
    r = await _post(client, "/admin/messages", {
        "daily_hour": "6", "time_zone": "Mars/Olympus"})
    assert r.status == 400
    assert "Pick a time zone from the list." in await r.text()
    assert client.store.settings.time_zone == ""


# --- the panel's "tested" times --------------------------------------------------

def test_a_tested_time_uses_the_chosen_zone():
    at = int(datetime(2026, 11, 14, 3, 30, tzinfo=timezone.utc).timestamp())
    now = at + 60
    item = {"at": at, "source": "admin"}
    assert conn_status.when_text(
        item, now, ZoneInfo("America/Chicago")) == "tested today 21:30"
    assert conn_status.when_text(
        item, now, ZoneInfo("Asia/Tokyo")) == "tested today 12:30"


def test_the_panels_tested_time_reads_the_saved_zone():
    s = Settings.from_dict({})
    s.seerr_url, s.seerr_api_key = "http://192.0.2.10:5056", "k"
    at = int(time.time())
    conn_status.record(s.test_results, "seerr", url=s.seerr_url, secret="k",
                       ok=True, detail="Connected", now=at)
    for zone in ("America/Chicago", "Asia/Tokyo"):
        s.time_zone = zone
        shown = webui._connection_status(s, "seerr").when
        assert f"{datetime.fromtimestamp(at, ZoneInfo(zone)):%H:%M}" in shown


# --- the other dates Usher shows ------------------------------------------------

def test_the_played_date_is_the_day_in_the_chosen_zone():
    row = {"date": int(datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc).timestamp())}
    chicago = playback._format(row, {}, ZoneInfo("America/Chicago"))
    tokyo = playback._format(row, {}, ZoneInfo("Asia/Tokyo"))
    assert "<b>Played:</b> 2026-11-13" in chicago
    assert "<b>Played:</b> 2026-11-14" in tokyo


def test_an_old_request_shows_its_date_in_the_chosen_zone():
    iso = "2026-10-01T02:00:00Z"
    assert shared.format_age(iso, ZoneInfo("America/Chicago")) == "2026-09-30"
    assert shared.format_age(iso, ZoneInfo("Asia/Tokyo")) == "2026-10-01"


def test_zone_of_reads_the_live_setting():
    ctx = make_ctx(admin_id=1)
    ctx.bot_data["settings_store"].settings.time_zone = "Europe/Paris"
    assert shared.zone_of(ctx.bot_data) == ZoneInfo("Europe/Paris")
    assert shared.zone_of({}) is None


async def test_the_backup_file_name_uses_the_saved_zone(client, monkeypatch):
    frozen = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen.astimezone(tz) if tz else frozen.replace(tzinfo=None)

    monkeypatch.setattr(webui, "datetime", _Frozen)
    client.store.settings.time_zone = "Pacific/Kiritimati"
    r = await _post(client, "/admin/backup",
                    {"passphrase": "", "unencrypted_ok": "1"})
    assert r.status == 200
    assert "20261115-020000" in r.headers["Content-Disposition"]


# --- no zone set: the system's own zone, aware, date by date ---------------------

FROZEN = datetime(2026, 11, 14, 18, 5, tzinfo=timezone.utc)


def _freeze(monkeypatch, instant):
    """Make local_time's clock read `instant`."""
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(local_time, "datetime", _Frozen)


def _system_is(monkeypatch, name):
    """Pretend the system's own zone is `name` (the seam the real system
    reads go through)."""
    zone = ZoneInfo(name)

    def fixed(local):  # like astimezone(): a fixed offset, fold dropped
        return local.replace(tzinfo=timezone(local.utcoffset(), local.tzname()),
                             fold=0)

    monkeypatch.setattr(local_time, "_wall_to_local",
                        lambda naive: fixed(naive.replace(tzinfo=zone)))
    monkeypatch.setattr(local_time, "_utc_to_local",
                        lambda aware: fixed(aware.astimezone(zone)))


def _no_zone(monkeypatch, ctx=None):
    monkeypatch.delenv("TZ", raising=False)
    if ctx is not None:
        ctx.bot_data["settings_store"].settings.time_zone = ""


def test_now_local_with_no_zone_is_aware(monkeypatch):
    _no_zone(monkeypatch)
    assert local_time.now_local(None).utcoffset() is not None


async def test_the_digest_job_with_no_zone_lists_a_show_and_a_movie_without_now(
        fresh_store, monkeypatch):
    _freeze(monkeypatch, FROZEN)
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True, weekly=False)
    await fresh_store.add_new_content("radarr:1", "movie", 550, "Fight Club",
                                      added_at="2026-11-14 12:00:00")
    await fresh_store.add_new_content("sonarr:1", "episode", 1396, "Breaking Bad",
                                      1, 1, tvdb_id=81189,
                                      added_at="2026-11-14 12:00:00")
    ctx = _ctx(fresh_store, hour=FROZEN.astimezone().hour)
    _no_zone(monkeypatch, ctx)
    assert await digest.run_digest_if_due(ctx.application) == 1
    text = _sends(ctx)[0].kwargs["text"]
    assert "🎬 Fight Club" in text and "📺 Breaking Bad" in text


async def test_the_coming_soon_job_with_no_zone_lists_a_requested_title_without_now(
        fresh_store, monkeypatch):
    _freeze(monkeypatch, FROZEN)
    await soon._link(fresh_store, 1)
    await soon._daily_only(fresh_store, 1)
    world = soon.World()
    world.ask(soon.req(1, "movie", 550), "Fight Club")
    ctx = soon._ctx(fresh_store, world, hour=FROZEN.astimezone().hour)
    _no_zone(monkeypatch, ctx)
    assert await coming_soon.run_coming_soon_if_due(ctx.application) == 1
    assert "Fight Club" in soon._texts(soon._sends(ctx)[0])


def test_the_zone_label_with_no_zone_names_the_system_zone(monkeypatch):
    _no_zone(monkeypatch)
    _system_is(monkeypatch, "America/Chicago")
    _freeze(monkeypatch, datetime(2026, 1, 15, 12, tzinfo=timezone.utc))
    assert digest.zone_label(None) == "CST"
    _freeze(monkeypatch, datetime(2026, 7, 15, 12, tzinfo=timezone.utc))
    assert digest.zone_label(None) == "CDT"


def test_the_system_zone_follows_daylight_saving_date_by_date(monkeypatch):
    _no_zone(monkeypatch)
    _system_is(monkeypatch, "America/Chicago")
    _freeze(monkeypatch, datetime(2026, 1, 15, 12, tzinfo=timezone.utc))
    winter = local_time.now_local(None)
    _freeze(monkeypatch, datetime(2026, 7, 15, 12, tzinfo=timezone.utc))
    summer = local_time.now_local(None)
    assert winter.utcoffset().total_seconds() == -6 * 3600
    assert summer.utcoffset().total_seconds() == -5 * 3600


def test_both_occurrences_of_the_repeated_autumn_hour_round_trip(monkeypatch):
    _no_zone(monkeypatch)
    _system_is(monkeypatch, "America/Chicago")
    # Daylight saving ended 2026-11-01: 01:30 happens at 06:30Z and 07:30Z.
    for instant in (datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc),
                    datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc)):
        local = instant.astimezone(local_time._SYSTEM_ZONE)
        assert (local.hour, local.minute) == (1, 30)
        assert local.astimezone(timezone.utc) == instant


def test_a_nonexistent_spring_forward_wall_time_does_not_raise(monkeypatch):
    _no_zone(monkeypatch)
    _system_is(monkeypatch, "America/Chicago")
    gap = datetime(2026, 3, 8, 2, 30, tzinfo=local_time._SYSTEM_ZONE)
    assert gap.utcoffset() is not None
    assert gap.astimezone(timezone.utc).year == 2026


def test_a_period_start_across_a_clock_change_keeps_the_local_hour(monkeypatch):
    _no_zone(monkeypatch)
    _system_is(monkeypatch, "America/Chicago")
    # Daylight saving began 2026-03-08; a day back from the 8th at 18:05 is
    # the 7th at 18:05, which is 23 hours earlier.
    _freeze(monkeypatch, datetime(2026, 3, 8, 23, 5, tzinfo=timezone.utc))
    now = local_time.now_local(None)
    assert now.hour == 18
    start = digest._natural_start("daily", now)
    assert (start.day, start.hour, start.minute) == (7, 18, 5)
    assert now.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=23)
    week = digest._natural_start("weekly", now)
    assert (week.day, week.hour) == (1, 18)
    assert (now.astimezone(timezone.utc) - week.astimezone(timezone.utc)
            == timedelta(days=7) - timedelta(hours=1))


# --- finding a zone from typed text ---------------------------------------------

@pytest.mark.parametrize("text,found", [
    ("Chicago", ["America/Chicago"]),
    ("chicago", ["America/Chicago"]),
    ("CHICAGO", ["America/Chicago"]),
    ("  chicago  ", ["America/Chicago"]),
    ("new york", ["America/New_York"]),
    ("New_York", ["America/New_York"]),
    ("america/chicago", ["America/Chicago"]),
    ("Europe/London", ["Europe/London"]),
    ("UTC", ["UTC"]),
    ("kentucky", ["America/Kentucky/Louisville",
                  "America/Kentucky/Monticello"]),
])
def test_typed_text_finds_zones_by_full_name_or_a_part_after_a_slash(text, found):
    assert local_time.find_zones(text) == found


@pytest.mark.parametrize("text", ["", "   ", "Atlantis", "chicag", "America",
                                  "Mars/Olympus", "../etc"])
def test_typed_text_that_names_no_zone_finds_none(text):
    assert local_time.find_zones(text) == []


def test_a_full_name_wins_over_longer_names_holding_it_as_a_part():
    # "UTC" is a zone itself and a part of Etc/UTC.
    assert "Etc/UTC" in local_time.zone_names()
    assert local_time.find_zones("utc") == ["UTC"]


def test_every_zone_is_found_by_its_own_name():
    for name in local_time.zone_names():
        assert name in local_time.find_zones(name)
