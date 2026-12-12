"""Tests for the Digest (who gets each slot, what it lists, when each slot
runs and what it covers), the per-user frequency ticks, and the Admin's panel
settings."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from bot import hub
from bot.digest import (digest_info, run_digest_if_due, schedule_line,
                        send_digest)
from seerr import MediaResult
from settings import Settings

from tests._handler_harness import make_ctx, make_link, make_update

ADMIN_ID = 999
# The test box's time zone is unknown, so every "now" is built in UTC.
# 2026-11-14 is a Saturday; 2026-11-15 a Sunday; 2026-12-01 a Tuesday.
NOW = datetime(2026, 11, 14, 18, 5, tzinfo=timezone.utc)
SUNDAY = datetime(2026, 11, 15, 18, 5, tzinfo=timezone.utc)
RECENT = "2026-11-14 12:00:00"  # inside the last day before NOW


@pytest.fixture(autouse=True)
def _restore_hubs(monkeypatch):
    # register_hub writes the module-level HUBS dict; keep a stub from
    # leaking into later test files.
    monkeypatch.setattr(hub, "HUBS", dict(hub.HUBS))


async def _link(store, telegram_id):
    await store.link_with_plex(
        telegram_id=telegram_id, seerr_id=telegram_id, seerr_display="U",
        plex_token="tok", plex_uuid=f"u{telegram_id}",
        plex_username=f"p{telegram_id}")


async def _ticks(store, telegram_id, **ticks):
    """Set a user's Digest ticks, e.g. _ticks(store, 1, daily=True,
    weekly=False)."""
    for slot, on in ticks.items():
        await store.set_pref(telegram_id, f"digest_{slot}", on)


async def _daily_only(store, telegram_id):
    await _ticks(store, telegram_id, daily=True, weekly=False)


def _ctx(store, *, enabled=True, hour=18, daily=True, url="https://plex.example/x"):
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["store"] = store
    cfg = ctx.bot_data["settings_store"].settings
    cfg.digest_enabled, cfg.daily_hour, cfg.daily_on = enabled, hour, daily
    ctx.bot_data["seerr"].get_media_url.return_value = url
    return ctx


async def _seed(store):
    await store.add_new_content("radarr:1", "movie", 550, "Fight Club",
                                added_at=RECENT)
    await store.add_new_content("sonarr:1", "episode", 1396, "Breaking Bad",
                                1, 1, added_at=RECENT)
    await store.add_new_content("sonarr:2", "episode", 1396, "Breaking Bad",
                                1, 2, added_at=RECENT)
    await store.add_new_content("radarr:2", "movie", 680, "Pulp Fiction",
                                added_at="2026-11-12 12:00:00")


def _sends(ctx):
    return ctx.application.bot.send_message.call_args_list


# --- who gets it, what it lists ----------------------------------------------

async def test_only_linked_users_who_ticked_the_slot_get_it(fresh_store):
    for uid in (1, 2, 3):
        await _link(fresh_store, uid)
    await _daily_only(fresh_store, 1)
    await _daily_only(fresh_store, 3)
    await _ticks(fresh_store, 3, daily=False)
    await _ticks(fresh_store, 77, daily=True)  # ticked but never Linked
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, NOW) == 1
    assert [c.kwargs["chat_id"] for c in _sends(ctx)] == [1]


async def test_every_linked_user_starts_on_weekly_only(fresh_store):
    await _link(fresh_store, 1)
    assert await fresh_store.get_prefs(1) == {
        "auto_follow": True, "digest_daily": False,
        "digest_weekly": True, "digest_monthly": False}
    await fresh_store.set_pref(1, "auto_follow", False)  # a row now exists
    prefs = await fresh_store.get_prefs(1)
    assert (prefs["digest_daily"], prefs["digest_weekly"],
            prefs["digest_monthly"]) == (False, True, False)
    assert await fresh_store.list_digest_users("weekly") == [1]
    assert await fresh_store.list_digest_users("daily") == []
    assert await fresh_store.list_digest_users("monthly") == []


async def test_a_user_row_from_before_the_ticks_reads_as_weekly_only(
        tmp_db_path, fresh_token_crypto):
    import sqlite3
    from contextlib import closing
    from store import UserStore
    with closing(sqlite3.connect(tmp_db_path)) as c, c:
        c.execute("CREATE TABLE user_prefs (telegram_id INTEGER PRIMARY KEY, "
                  "digest INTEGER NOT NULL DEFAULT 0, "
                  "auto_follow INTEGER NOT NULL DEFAULT 1)")
        c.execute("INSERT INTO user_prefs (telegram_id, digest) VALUES (5, 0)")
        c.execute("PRAGMA user_version = 6")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    prefs = await store.get_prefs(5)
    assert (prefs["digest_daily"], prefs["digest_weekly"],
            prefs["digest_monthly"]) == (False, True, False)
    await _link(store, 5)
    assert await store.list_digest_users("weekly") == [5]


async def test_a_mapping_without_a_plex_sign_in_gets_no_digest(fresh_store):
    await _link(fresh_store, 4)
    with fresh_store._conn() as c:
        c.execute("UPDATE user_mapping SET plex_token_enc = NULL")
    assert await fresh_store.list_digest_users("weekly") == []


@pytest.mark.parametrize("stored", ["not a token", ""])
async def test_a_mapping_whose_token_is_unusable_gets_no_digest(
        fresh_store, stored):
    await _link(fresh_store, 6)
    with fresh_store._conn() as c:
        c.execute("UPDATE user_mapping SET plex_token_enc = ?", (stored,))
    assert await fresh_store.list_digest_users("weekly") == []


async def test_digest_lists_the_period_grouped_movies_then_shows(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert text.index("Movies") < text.index("Fight Club") < text.index("Shows")
    assert text.index("Shows") < text.index("Breaking Bad")
    assert "Breaking Bad: 2 new episodes" in text
    assert "Pulp Fiction" not in text  # two days back, before the period
    assert "Daily Digest" in text


async def test_each_entry_has_watch_now_or_a_detail_card_button(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    urls = {"movie": "https://plex.example/m", "tv": None}
    ctx.bot_data["seerr"].get_media_url.side_effect = (
        lambda media_type, tmdb_id: urls[media_type])
    await run_digest_if_due(ctx.application, NOW)
    btns = [b for row in _sends(ctx)[0].kwargs["reply_markup"].inline_keyboard
            for b in row]
    assert [(b.url, b.callback_data) for b in btns] == [
        ("https://plex.example/m", None), (None, "dgi:tv:1396")]


# --- empty period, switches, hour ------------------------------------------------

async def test_an_empty_period_sends_nothing(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.add_new_content("radarr:2", "movie", 680, "Pulp Fiction",
                                      added_at="2026-11-12 12:00:00")
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, NOW) == 0
    assert _sends(ctx) == []


async def test_digest_or_slot_switch_off_sends_nothing(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    for kwargs in ({"enabled": False}, {"daily": False}):
        ctx = _ctx(fresh_store, **kwargs)
        assert await run_digest_if_due(ctx.application, NOW) == 0
        assert _sends(ctx) == []


async def test_a_slot_runs_only_in_its_hour_and_once_per_hour(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store, hour=7)
    assert await run_digest_if_due(ctx.application, NOW) == 0  # hour 18 != 7
    ctx.bot_data["settings_store"].settings.daily_hour = 18
    assert await run_digest_if_due(ctx.application, NOW) == 1
    later = NOW.replace(minute=45)
    assert await run_digest_if_due(ctx.application, later) == 0  # same hour
    # A restart (fresh app, same store) inside the hour does not resend.
    again = _ctx(fresh_store)
    assert await run_digest_if_due(again.application, later) == 0
    assert len(_sends(ctx)) == 1


async def test_a_new_style_mark_at_local_midnight_is_judged_by_its_hour(
        fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_new_content("r:a", "movie", 1, "Alpha",
                                      added_at="2026-11-15 10:00:00")
    await fresh_store.set_poller_mark("digest_sent_weekly",
                                      "2026-11-15 00:00:00")
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, SUNDAY) == 1
    assert "Alpha" in _sends(ctx)[0].kwargs["text"]


async def test_the_sent_mark_is_set_before_the_dms_go_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    seen = []

    async def crash(**kwargs):
        seen.append(await fresh_store.get_poller_mark("digest_sent"))
        raise RuntimeError("boom")

    ctx.application.bot.send_message = crash
    await run_digest_if_due(ctx.application, NOW)
    assert seen == ["2026-11-14 18:05:00"]
    again = _ctx(fresh_store)
    assert await run_digest_if_due(again.application, NOW) == 0
    assert _sends(again) == []


async def test_the_next_day_covers_since_the_last_send(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    await fresh_store.add_new_content("radarr:3", "movie", 603, "The Matrix",
                                      added_at="2026-11-14 20:00:00")
    assert await run_digest_if_due(
        ctx.application, NOW.replace(day=15)) == 1
    text = _sends(ctx)[1].kwargs["text"]
    assert "The Matrix" in text and "Fight Club" not in text


async def test_a_first_daily_run_covers_one_day(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.add_new_content("r:a", "movie", 1, "Inside",
                                      added_at="2026-11-13 18:06:00")
    await fresh_store.add_new_content("r:b", "movie", 2, "Outside",
                                      added_at="2026-11-13 18:04:00")
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Inside" in text and "Outside" not in text


# --- Weekly and Monthly -------------------------------------------------------------

async def test_weekly_sends_on_its_day_and_hour_to_those_who_ticked_it(fresh_store):
    for uid in (1, 2):
        await _link(fresh_store, uid)
    await _ticks(fresh_store, 2, weekly=False)
    await fresh_store.add_new_content("r:a", "movie", 1, "Inside",
                                      added_at="2026-11-09 12:00:00")
    await fresh_store.add_new_content("r:b", "movie", 2, "Outside",
                                      added_at="2026-11-08 12:00:00")
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, NOW) == 0  # a Saturday
    assert await run_digest_if_due(ctx.application, SUNDAY) == 1
    assert [c.kwargs["chat_id"] for c in _sends(ctx)] == [1]
    text = _sends(ctx)[0].kwargs["text"]
    assert "Inside" in text and "Outside" not in text
    assert "Weekly Digest" in text


async def test_weekly_covers_since_its_last_send_and_not_twice(fresh_store):
    await _link(fresh_store, 1)
    await fresh_store.add_new_content("r:a", "movie", 1, "Alpha",
                                      added_at="2026-11-12 12:00:00")
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, SUNDAY) == 1
    await fresh_store.add_new_content("r:b", "movie", 2, "Bravo",
                                      added_at="2026-11-20 12:00:00")
    assert await run_digest_if_due(ctx.application, SUNDAY.replace(minute=50)) == 0
    assert await run_digest_if_due(
        ctx.application, SUNDAY.replace(day=22)) == 1
    text = _sends(ctx)[1].kwargs["text"]
    assert "Bravo" in text and "Alpha" not in text


async def test_monthly_sends_on_the_chosen_day_and_covers_the_previous_month(
        fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, weekly=False, monthly=True)
    await fresh_store.add_new_content("r:a", "movie", 1, "Inside",
                                      added_at="2026-11-02 12:00:00")
    await fresh_store.add_new_content("r:b", "movie", 2, "Outside",
                                      added_at="2026-10-30 12:00:00")
    ctx = _ctx(fresh_store)
    first = datetime(2026, 12, 1, 18, 5, tzinfo=timezone.utc)
    assert await run_digest_if_due(
        ctx.application, first.replace(day=2)) == 0  # not the 1st
    assert await run_digest_if_due(ctx.application, first) == 1
    text = _sends(ctx)[0].kwargs["text"]
    assert "Inside" in text and "Outside" not in text
    assert "Monthly Digest" in text


async def test_monthly_end_sends_on_the_last_day_of_the_month(fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, weekly=False, monthly=True)
    await fresh_store.add_new_content("r:a", "movie", 1, "Alpha",
                                      added_at="2026-02-10 12:00:00")
    ctx = _ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.monthly_when = "end"
    assert await run_digest_if_due(
        ctx.application, datetime(2026, 2, 27, 18, 5, tzinfo=timezone.utc)) == 0
    assert await run_digest_if_due(
        ctx.application, datetime(2026, 2, 28, 18, 5, tzinfo=timezone.utc)) == 1


async def test_each_slot_keeps_its_own_mark(fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True)
    await fresh_store.add_new_content("r:a", "movie", 1, "Alpha",
                                      added_at="2026-11-15 10:00:00")
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, SUNDAY) == 2  # both slots
    assert [c.kwargs["chat_id"] for c in _sends(ctx)] == [1, 1]
    assert "Daily Digest" in _sends(ctx)[0].kwargs["text"]
    assert "Weekly Digest" in _sends(ctx)[1].kwargs["text"]


async def test_a_slot_the_admin_switched_off_sends_nothing_but_the_others_do(
        fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True)
    await fresh_store.add_new_content("r:a", "movie", 1, "Alpha",
                                      added_at="2026-11-15 10:00:00")
    ctx = _ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.weekly_on = False
    assert await run_digest_if_due(ctx.application, SUNDAY) == 1
    assert "Daily Digest" in _sends(ctx)[0].kwargs["text"]


# --- the schedule in words ------------------------------------------------------------

def test_schedule_lines_are_plain_words_with_the_zone_name():
    cfg = Settings()
    chicago = ZoneInfo("America/Chicago")
    assert schedule_line(cfg, "weekly", ZoneInfo("UTC")) == (
        "Weekly: Sundays at 6:00 PM UTC")
    assert schedule_line(cfg, "daily", ZoneInfo("UTC")) == (
        "Daily: every day at 6:00 PM UTC")
    assert schedule_line(cfg, "monthly", ZoneInfo("UTC")) == (
        "Monthly: the 1st at 6:00 PM UTC")
    assert schedule_line(cfg, "weekly", chicago).split()[-1] in ("CST", "CDT")
    cfg.monthly_when, cfg.monthly_hour = "end", 0
    cfg.weekly_day, cfg.weekly_hour = 0, 12
    assert schedule_line(cfg, "monthly", ZoneInfo("UTC")) == (
        "Monthly: the last day of the month at 12:00 AM UTC")
    assert schedule_line(cfg, "weekly", ZoneInfo("UTC")) == (
        "Weekly: Mondays at 12:00 PM UTC")
    cfg.monthly_when = "middle"
    assert schedule_line(cfg, "monthly", ZoneInfo("UTC")).startswith(
        "Monthly: the 15th")


# --- the detail-card button -----------------------------------------------------

async def test_digest_info_sends_the_detail_card():
    ctx = make_ctx(admin_id=ADMIN_ID, link=make_link(telegram_id=1))
    ctx.bot_data["seerr"].get_media_result = AsyncMock(return_value=MediaResult(
        "tv", 1396, "Breaking Bad", "2008", None))
    await digest_info(make_update(callback_data="dgi:tv:1396", user_id=1), ctx)
    ctx.bot_data["seerr"].get_media_result.assert_awaited_once_with("tv", 1396)
    assert "Breaking Bad" in ctx.bot.send_message.call_args.kwargs["text"]


async def test_digest_info_refuses_a_stranger_but_serves_the_admin():
    ctx = make_ctx(admin_id=ADMIN_ID)
    ctx.bot_data["seerr"].get_media_result = AsyncMock(return_value=MediaResult(
        "tv", 1396, "Breaking Bad", "2008", None))
    upd = make_update(callback_data="dgi:tv:1396", user_id=1)
    await digest_info(upd, ctx)
    ctx.bot_data["seerr"].get_media_result.assert_not_awaited()
    ctx.bot.send_message.assert_not_called()
    await digest_info(
        make_update(callback_data="dgi:tv:1396", user_id=ADMIN_ID), ctx)
    ctx.bot_data["seerr"].get_media_result.assert_awaited_once_with("tv", 1396)


# --- panel settings ---------------------------------------------------------------

def test_digest_settings_round_trip():
    s = Settings.from_dict({"digest_schedule_migrated": True,
                            "digest_enabled": False, "daily_hour": 7,
                            "daily_on": False})
    assert (s.digest_enabled, s.daily_hour, s.daily_on) == (False, 7, False)
    s = Settings.from_dict(s.to_dict())
    assert (s.digest_enabled, s.daily_hour, s.daily_on) == (False, 7, False)
    bad = Settings.from_dict({"digest_schedule_migrated": True,
                              "daily_hour": 30})
    assert bad.daily_hour == 18


async def test_an_old_bare_date_mark_for_today_does_not_send_again(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    await fresh_store.set_poller_mark("digest_sent", "2026-11-14")
    ctx = _ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, NOW) == 0
