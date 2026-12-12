"""Tests for the Digest (who gets each slot, what it lists, when each slot
runs and what it covers), the per-user frequency ticks, and the Admin's panel
settings."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from bot import hub
from bot.callback_prefixes import FOLLOW_ADD, NOTIFY_OPEN
from bot.digest import (DIGEST_INTRO, digest_info, run_digest_if_due,
                        schedule_line, send_digest)
from seerr import MediaResult, RequestListItem
from settings import Settings

from tests._handler_harness import make_ctx, make_link, make_update

ADMIN_ID = 999
# The test box's time zone is unknown, so every "now" is built in UTC.
# 2026-11-14 is a Saturday; 2026-11-15 a Sunday; 2026-12-01 a Tuesday.
NOW = datetime(2026, 11, 14, 18, 5, tzinfo=timezone.utc)
SUNDAY = datetime(2026, 11, 15, 18, 5, tzinfo=timezone.utc)
RECENT = "2026-11-14 12:00:00"  # inside the last day before NOW
RECENT_DT = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
OLD_DT = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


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
    # Sonarr holds one episode file for every show, added in the last day.
    sonarr = ctx.bot_data["sonarr"]
    sonarr.get_series_by_tvdb.return_value = SimpleNamespace(id=5, title="?")
    sonarr.get_episode_file_dates = AsyncMock(return_value=[RECENT_DT])
    return ctx


async def _seed(store):
    await store.add_new_content("radarr:1", "movie", 550, "Fight Club",
                                added_at=RECENT)
    await store.add_new_content("sonarr:1", "episode", 1396, "Breaking Bad",
                                1, 1, tvdb_id=81189, added_at=RECENT)
    await store.add_new_content("sonarr:2", "episode", 1396, "Breaking Bad",
                                1, 2, tvdb_id=81189, added_at=RECENT)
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
        "digest_weekly": True, "digest_monthly": False,
        "coming_soon_daily": False, "coming_soon_weekly": True,
        "coming_soon_monthly": False}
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


async def test_digest_lists_the_periods_new_movie_and_show_and_not_older_ones(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "🎬 Fight Club" in text and "📺 Breaking Bad" in text
    assert "new episodes" not in text  # a show is listed whole, no count
    assert "Pulp Fiction" not in text  # two days back, before the period
    assert "Daily Digest" in text


async def test_each_title_has_watch_now_or_a_details_button(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    urls = {"movie": "https://plex.example/m", "tv": None}
    ctx.bot_data["seerr"].get_media_url.side_effect = (
        lambda media_type, tmdb_id: urls[media_type])
    _stub_popularity(ctx, {550: 9})  # the movie ranks first
    await run_digest_if_due(ctx.application, NOW)
    rows = _sends(ctx)[0].kwargs["reply_markup"].inline_keyboard
    assert [(b.url, b.callback_data) for b in rows[0][:1]] == [
        ("https://plex.example/m", None)]
    assert [(b.url, b.callback_data) for b in rows[1][:1]] == [
        (None, "dgi:tv:1396")]


async def test_a_new_show_has_a_subscribe_button_and_a_movie_does_not(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    _stub_popularity(ctx, {550: 9})  # the movie ranks first
    await run_digest_if_due(ctx.application, NOW)
    rows = _sends(ctx)[0].kwargs["reply_markup"].inline_keyboard
    assert len(rows[0]) == 1  # the movie
    assert [b.callback_data for b in rows[1][1:]] == ["folad:1396"]
    assert "Subscribe" in rows[1][1].text


# --- which shows count as new ---------------------------------------------------

async def test_a_show_with_an_older_episode_file_is_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    ctx.bot_data["sonarr"].get_episode_file_dates.return_value = [
        RECENT_DT, OLD_DT]
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Fight Club" in text and "Breaking Bad" not in text


@pytest.mark.parametrize("dates", [
    [], [None], [RECENT_DT, None],
    [datetime(2026, 11, 14, 18, 5, tzinfo=timezone.utc)],  # at the end
    [datetime(2026, 11, 13, 18, 4, tzinfo=timezone.utc)]])  # before the start
async def test_a_show_whose_files_are_not_all_inside_the_period_is_left_out(
        fresh_store, dates):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    ctx.bot_data["sonarr"].get_episode_file_dates.return_value = dates
    await run_digest_if_due(ctx.application, NOW)
    assert "Breaking Bad" not in _sends(ctx)[0].kwargs["text"]


@pytest.mark.parametrize("second, counts", [(0, True), (1, False)])
async def test_a_file_counts_up_to_ten_minutes_before_the_first_row(
        fresh_store, second, counts):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)  # the show's first row is 2026-11-14 12:00:00
    ctx = _ctx(fresh_store)
    ctx.bot_data["sonarr"].get_episode_file_dates.return_value = [
        datetime(2026, 11, 14, 11, 50, 0, tzinfo=timezone.utc)
        - timedelta(seconds=second)]
    await run_digest_if_due(ctx.application, NOW)
    assert ("Breaking Bad" in _sends(ctx)[0].kwargs["text"]) is counts


async def test_a_show_takes_its_tvdb_id_from_a_row_that_has_one(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.add_new_content("t:1", "episode", 1396, "Breaking Bad",
                                      1, 1, tvdb_id=0, added_at=RECENT)
    await fresh_store.add_new_content("s:2", "episode", 1396, "Breaking Bad",
                                      1, 2, tvdb_id=81189, added_at=RECENT)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    assert "Breaking Bad" in _sends(ctx)[0].kwargs["text"]
    ctx.bot_data["sonarr"].get_series_by_tvdb.assert_awaited_once_with(81189)


async def test_a_file_imported_just_before_the_start_of_a_row_just_after_it_counts(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    # The period starts 2026-11-13 18:05:00; the webhook row lands 2 s after
    # it, the file was imported 2 s before it.
    await fresh_store.add_new_content("s:1", "episode", 1396, "Breaking Bad",
                                      1, 1, tvdb_id=81189,
                                      added_at="2026-11-13 18:05:02")
    ctx = _ctx(fresh_store)
    ctx.bot_data["sonarr"].get_episode_file_dates.return_value = [
        datetime(2026, 11, 13, 18, 4, 58, tzinfo=timezone.utc)]
    await run_digest_if_due(ctx.application, NOW)
    assert "Breaking Bad" in _sends(ctx)[0].kwargs["text"]


async def test_a_show_whose_first_rows_were_in_an_earlier_period_is_not_listed_again(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.add_new_content("s:1", "episode", 1396, "Breaking Bad",
                                      1, 1, tvdb_id=81189,
                                      added_at="2026-11-10 12:00:00")
    await fresh_store.add_new_content("s:2", "episode", 1396, "Breaking Bad",
                                      1, 2, tvdb_id=81189, added_at=RECENT)
    await fresh_store.add_new_content("r:1", "movie", 550, "Fight Club",
                                      added_at=RECENT)
    ctx = _ctx(fresh_store)
    # Sonarr's files all fall in the period (the 10 Nov file was replaced).
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Breaking Bad" not in text and "Fight Club" in text


async def test_a_show_with_no_tvdb_id_or_no_sonarr_or_a_failing_lookup_is_left_out(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.add_new_content("s:1", "episode", 10, "No Id", 1, 1,
                                      added_at=RECENT)
    await fresh_store.add_new_content("r:1", "movie", 11, "A Movie",
                                      added_at=RECENT)
    await fresh_store.add_new_content("s:2", "episode", 12, "Has Id", 1, 1,
                                      tvdb_id=99, added_at=RECENT)
    ctx = _ctx(fresh_store)
    sonarr = ctx.bot_data["sonarr"]
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "No Id" not in text and "Has Id" in text
    sonarr.get_series_by_tvdb.assert_awaited_once_with(99)
    for broken in ("unlinked", "unknown", "error"):
        again = _ctx(fresh_store)
        await fresh_store.set_poller_mark("digest_sent", "2026-11-13 00:00:00")
        if broken == "unlinked":
            again.bot_data["sonarr"] = None
        elif broken == "unknown":
            again.bot_data["sonarr"].get_series_by_tvdb.return_value = None
        else:
            again.bot_data["sonarr"].get_episode_file_dates.side_effect = (
                RuntimeError("down"))
        await run_digest_if_due(again.application, NOW)
        assert "Has Id" not in _sends(again)[0].kwargs["text"]


# --- what a user's Digest leaves out ----------------------------------------------

async def test_titles_the_user_subscribes_to_are_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _link(fresh_store, 2)
    await _daily_only(fresh_store, 1)
    await _daily_only(fresh_store, 2)
    await _seed(fresh_store)
    await fresh_store.add_subscription(1, "movie", 550, "Fight Club")
    await fresh_store.add_follow(1, 1396, 81189, "Breaking Bad")
    await fresh_store.add_follow(2, 1396, 81189, "Breaking Bad")
    await fresh_store.remove_follow(2, 1396)  # an unfollowed show is news
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    sends = {c.kwargs["chat_id"]: c.kwargs["text"] for c in _sends(ctx)}
    assert list(sends) == [2]  # user 1 has nothing left, so gets no message
    assert "Fight Club" in sends[2] and "Breaking Bad" in sends[2]


async def test_a_show_subscribed_by_availability_row_is_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    await fresh_store.add_subscription(1, "tv", 1396, "Breaking Bad")
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Breaking Bad" not in text and "Fight Club" in text


async def test_a_subscription_pinged_on_arrival_still_leaves_the_title_out(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    await fresh_store.add_subscription(1, "movie", 550, "Fight Club")
    assert await fresh_store.pop_subscribers("movie", 550) == [1]  # pinged
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Fight Club" not in text and "Breaking Bad" in text


async def test_a_movie_subscription_does_not_hide_a_show_with_the_same_id(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    await fresh_store.add_subscription(1, "movie", 1396, "Other")
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    assert "Breaking Bad" in _sends(ctx)[0].kwargs["text"]


async def test_titles_the_user_requested_themselves_are_left_out(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    ctx.bot_data["seerr"].list_requests.return_value = ([
        RequestListItem(id=1, status=2, media_type="movie", tmdb_id=550)], 1)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Fight Club" not in text and "Breaking Bad" in text
    kwargs = ctx.bot_data["seerr"].list_requests.await_args.kwargs
    assert kwargs["requested_by"] == 1  # the user's Seerr id


async def test_requests_are_read_across_pages(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    pages = {0: ([RequestListItem(id=1, status=2, media_type="tv",
                                  tmdb_id=5)], 2),
             1: ([RequestListItem(id=2, status=2, media_type="movie",
                                  tmdb_id=550)], 2)}
    ctx.bot_data["seerr"].list_requests.side_effect = (
        lambda **kw: pages[kw["skip"]])
    await run_digest_if_due(ctx.application, NOW)
    assert "Fight Club" not in _sends(ctx)[0].kwargs["text"]


async def test_a_failure_on_a_later_requests_page_keeps_the_pages_read(
        fresh_store, caplog):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)

    def page(**kw):
        if kw["skip"] == 0:
            return ([RequestListItem(id=1, status=2, media_type="movie",
                                     tmdb_id=550)], 2)
        raise RuntimeError("down")
    ctx.bot_data["seerr"].list_requests.side_effect = page
    with caplog.at_level("WARNING", logger="usher"):
        await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Fight Club" not in text and "Breaking Bad" in text
    assert "Requests" in caplog.text


async def test_a_failed_requests_lookup_still_sends_leaving_out_subscriptions(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    await fresh_store.add_subscription(1, "movie", 550, "Fight Club")
    ctx = _ctx(fresh_store)
    ctx.bot_data["seerr"].list_requests.side_effect = RuntimeError("down")
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert "Fight Club" not in text and "Breaking Bad" in text


# --- order and cap ---------------------------------------------------------------------

def _stub_popularity(ctx, numbers):
    """Make the title lookup answer each TMDb id's popularity number."""
    async def lookup(media_type, tmdb_id):
        return MediaResult(media_type, tmdb_id, "t", "", None,
                           popularity=numbers.get(tmdb_id, 0))
    ctx.bot_data["seerr"].get_media_result = AsyncMock(side_effect=lookup)


async def test_titles_are_ordered_by_popularity_then_title(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    for i, name in ((1, "Bravo"), (2, "alpha"), (3, "Zulu"), (4, "Mike")):
        await fresh_store.add_new_content(f"r:{i}", "movie", i, name,
                                          added_at=RECENT)
    ctx = _ctx(fresh_store)
    _stub_popularity(ctx, {1: 5.0, 2: 5.0, 3: 90.5, 4: 7.0})
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    order = [text.index(n) for n in ("Zulu", "Mike", "alpha", "Bravo")]
    assert order == sorted(order)


async def test_movies_and_shows_are_ranked_together(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    _stub_popularity(ctx, {550: 10, 1396: 50})
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert text.index("Breaking Bad") < text.index("Fight Club")


async def test_a_title_whose_popularity_cannot_be_read_goes_last(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _ctx(fresh_store)
    ctx.bot_data["seerr"].get_media_result = AsyncMock(
        side_effect=lambda t, i: (_ for _ in ()).throw(RuntimeError("x"))
        if t == "movie" else MediaResult(t, i, "t", "", None, popularity=3))
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert text.index("Breaking Bad") < text.index("Fight Club")


async def _many_movies(store, n):
    for i in range(1, n + 1):
        await store.add_new_content(f"r:{i}", "movie", i, f"Movie {i:02d}",
                                    added_at=RECENT)


async def test_the_default_cap_is_ten_and_the_rest_are_counted(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _many_movies(fresh_store, 13)
    await fresh_store.mark_intro_seen(1, DIGEST_INTRO)  # a later Digest
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    msg = _sends(ctx)[0].kwargs
    assert msg["text"].count("🎬") == 10
    assert "and 3 more" in msg["text"]
    assert len(msg["reply_markup"].inline_keyboard) == 10


@pytest.mark.parametrize("cap", [5, 20])
async def test_a_users_cap_sets_how_many_titles_are_listed(fresh_store, cap):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.set_title_cap(1, cap)
    await _many_movies(fresh_store, 22)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert text.count("🎬") == cap
    assert f"and {22 - cap} more" in text


async def test_no_more_line_when_everything_fits(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _many_movies(fresh_store, 10)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    assert "more" not in _sends(ctx)[0].kwargs["text"]


async def test_the_count_leaves_out_what_the_user_already_subscribes_to(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.set_title_cap(1, 5)
    await _many_movies(fresh_store, 8)
    await fresh_store.add_subscription(1, "movie", 1, "Movie 01")
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    assert "and 2 more" in _sends(ctx)[0].kwargs["text"]


async def test_a_users_cap_defaults_to_ten_saves_twenty_and_rejects_seven(
        fresh_store):
    assert await fresh_store.get_title_cap(1) == 10
    await fresh_store.set_title_cap(1, 20)
    assert await fresh_store.get_title_cap(1) == 20
    with pytest.raises(ValueError):
        await fresh_store.set_title_cap(1, 7)


async def test_an_older_user_row_reads_as_cap_ten(tmp_db_path,
                                                  fresh_token_crypto):
    import sqlite3
    from contextlib import closing
    from store import UserStore
    with closing(sqlite3.connect(tmp_db_path)) as c, c:
        c.execute("CREATE TABLE user_prefs (telegram_id INTEGER PRIMARY KEY, "
                  "digest INTEGER NOT NULL DEFAULT 0, "
                  "auto_follow INTEGER NOT NULL DEFAULT 1)")
        c.execute("INSERT INTO user_prefs (telegram_id) VALUES (5)")
        c.execute("PRAGMA user_version = 6")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert await store.get_title_cap(5) == 10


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


async def test_no_digest_text_or_button_names_a_backend_service(fresh_store):
    import re
    from tests.test_no_service_names import SERVICE_NAME
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    await _many_movies(fresh_store, 12)
    ctx = _ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    msg = _sends(ctx)[0].kwargs
    seen = [msg["text"]] + [b.text for row in msg["reply_markup"].inline_keyboard
                            for b in row]
    assert "more" in msg["text"] and len(seen) > 10
    assert not [t for t in seen if re.search(SERVICE_NAME, t)]


# --- the intro on a user's first Digest (#134) -----------------------------------------

NEXT_DAY = NOW + timedelta(days=1)
FRESH = "2026-11-15 10:00:00"  # inside the day before NEXT_DAY


async def _fresh_movie(store, n=1):
    await store.add_new_content(f"r:fresh{n}", "movie", 7000 + n,
                                f"Fresh {n}", added_at=FRESH)


def _intro_ctx(store, **kwargs):
    ctx = _ctx(store, **kwargs)
    ctx.bot_data["settings_store"].settings.time_zone = "UTC"
    return ctx


def _button_texts(call):
    return [b.text for row in call.kwargs["reply_markup"].inline_keyboard
            for b in row]


def _settings_buttons(call):
    return [b for row in call.kwargs["reply_markup"].inline_keyboard
            for b in row if b.callback_data == NOTIFY_OPEN]


async def test_the_first_digest_opens_with_what_it_is_and_the_offered_schedules(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.monthly_on = False
    await run_digest_if_due(ctx.application, NOW)
    text = _sends(ctx)[0].kwargs["text"]
    assert text.startswith("👋 <b>This is your Digest</b>")
    assert "lists the new movies and shows added to the server" in text
    assert "Daily: every day at 6:00 PM UTC" in text
    assert "Weekly: Sundays at 6:00 PM UTC" in text
    assert "Monthly" not in text
    assert "Change this any time in /account → Notifications." in text
    assert text.index("Change this any time") < text.index("New on the server")


async def test_the_first_digest_carries_one_settings_button_at_the_end(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    call = _sends(ctx)[0]
    rows = call.kwargs["reply_markup"].inline_keyboard
    assert len(_settings_buttons(call)) == 1
    assert [(b.text, b.callback_data) for b in rows[-1]] == [
        ("⚙️ Notification settings", NOTIFY_OPEN)]


async def test_a_later_digest_has_no_intro_and_no_settings_button(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    await _fresh_movie(fresh_store)
    assert await run_digest_if_due(ctx.application, NEXT_DAY) == 1
    first, later = _sends(ctx)
    assert "Fresh 1" in later.kwargs["text"]
    assert "👋" not in later.kwargs["text"]
    assert "/account" not in later.kwargs["text"]
    assert _settings_buttons(first) and not _settings_buttons(later)
    assert not [t for t in _button_texts(later) if "Notification" in t]


async def test_no_digest_carries_a_turn_this_off_button(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    await _fresh_movie(fresh_store)
    await run_digest_if_due(ctx.application, NEXT_DAY)
    for call in _sends(ctx):
        callbacks = [b.callback_data for row in
                     call.kwargs["reply_markup"].inline_keyboard
                     for b in row if b.callback_data]
        assert all(c.split(":")[0] in (NOTIFY_OPEN, "dgi", FOLLOW_ADD)
                   for c in callbacks)
        assert not [t for t in _button_texts(call)
                    if re.search(r"turn|off|stop|unsub", t, re.I)]


async def test_an_empty_digest_leaves_no_mark_and_the_intro_waits(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await fresh_store.add_new_content("radarr:2", "movie", 680, "Pulp Fiction",
                                      added_at="2026-11-12 12:00:00")
    ctx = _intro_ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, NOW) == 0
    assert not await fresh_store.intro_seen(1, DIGEST_INTRO)
    await _fresh_movie(fresh_store)
    assert await run_digest_if_due(ctx.application, NEXT_DAY) == 1
    assert "👋" in _sends(ctx)[0].kwargs["text"]
    assert await fresh_store.intro_seen(1, DIGEST_INTRO)


async def test_a_user_with_nothing_left_after_their_own_titles_keeps_the_intro(
        fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _fresh_movie(fresh_store)
    await fresh_store.add_subscription(1, "movie", 7001, "Fresh 1")
    ctx = _intro_ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, NEXT_DAY) == 0
    assert not await fresh_store.intro_seen(1, DIGEST_INTRO)


async def test_a_failed_send_does_not_use_up_the_intro(fresh_store):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    ctx.application.bot.send_message.side_effect = RuntimeError("blocked")
    assert await run_digest_if_due(ctx.application, NOW) == 0
    assert not await fresh_store.intro_seen(1, DIGEST_INTRO)
    ctx.application.bot.send_message.side_effect = None
    await _fresh_movie(fresh_store)
    assert await run_digest_if_due(ctx.application, NEXT_DAY) == 1
    assert "👋" in _sends(ctx)[-1].kwargs["text"]


async def test_a_failed_intro_mark_after_a_good_send_still_counts_and_is_logged(
        fresh_store, caplog):
    await _link(fresh_store, 1)
    await _daily_only(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    fresh_store.mark_intro_seen = AsyncMock(side_effect=RuntimeError("disk"))
    with caplog.at_level("ERROR"):
        assert await run_digest_if_due(ctx.application, NOW) == 1
    assert len(_sends(ctx)) == 1
    assert "intro mark" in caplog.text


async def test_the_intro_is_kept_per_user(fresh_store):
    for uid in (1, 2):
        await _link(fresh_store, uid)
        await _daily_only(fresh_store, uid)
    await _seed(fresh_store)
    await fresh_store.mark_intro_seen(1, DIGEST_INTRO)
    ctx = _intro_ctx(fresh_store)
    await run_digest_if_due(ctx.application, NOW)
    by_user = {c.kwargs["chat_id"]: c for c in _sends(ctx)}
    assert "👋" not in by_user[1].kwargs["text"]
    assert not _settings_buttons(by_user[1])
    assert "👋" in by_user[2].kwargs["text"]
    assert len(_settings_buttons(by_user[2])) == 1


async def test_a_user_with_two_slots_ticked_sees_the_intro_once(fresh_store):
    await _link(fresh_store, 1)
    await _ticks(fresh_store, 1, daily=True)  # weekly is ticked by default
    await fresh_store.add_new_content("r:a", "movie", 1, "Alpha",
                                      added_at="2026-11-15 10:00:00")
    ctx = _intro_ctx(fresh_store)
    assert await run_digest_if_due(ctx.application, SUNDAY) == 2
    first, second = _sends(ctx)
    assert "Daily Digest" in first.kwargs["text"] and "👋" in first.kwargs["text"]
    assert "Weekly Digest" in second.kwargs["text"]
    assert "👋" not in second.kwargs["text"]
    assert not _settings_buttons(second)


async def test_the_intro_mark_survives_a_restart(tmp_db_path,
                                                 fresh_token_crypto):
    from store import UserStore
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    await _link(store, 1)
    await _daily_only(store, 1)
    await _seed(store)
    ctx = _intro_ctx(store)
    await run_digest_if_due(ctx.application, NOW)
    assert "👋" in _sends(ctx)[0].kwargs["text"]
    restarted = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert await restarted.intro_seen(1, DIGEST_INTRO)
    await _fresh_movie(restarted)
    ctx2 = _intro_ctx(restarted)
    await run_digest_if_due(ctx2.application, NEXT_DAY)
    assert "👋" not in _sends(ctx2)[0].kwargs["text"]


@pytest.mark.parametrize("on,expected", [
    ((), []),
    (("weekly",), ["Weekly: Sundays at 6:00 PM UTC"]),
    (("daily", "weekly", "monthly"), [
        "Daily: every day at 6:00 PM UTC", "Weekly: Sundays at 6:00 PM UTC",
        "Monthly: the 1st at 6:00 PM UTC"]),
])
async def test_the_intro_lists_only_the_frequencies_the_admin_offers(
        fresh_store, on, expected):
    from bot.digest import SLOTS
    await _link(fresh_store, 1)
    await _seed(fresh_store)
    ctx = _intro_ctx(fresh_store)
    cfg = ctx.bot_data["settings_store"].settings
    for slot in SLOTS:
        setattr(cfg, f"{slot}_on", slot in on)
    # send_digest does not look at the slot switches; the run does.
    assert await send_digest(ctx.application, "weekly",
                             NOW - timedelta(days=1), NOW) == 1
    text = _sends(ctx)[0].kwargs["text"]
    lines = [ln for ln in text.splitlines()
             if re.match(r"(Daily|Weekly|Monthly): ", ln)]
    assert lines == expected
    assert "Change this any time" in text


async def test_the_intro_text_is_built_from_what_the_caller_passes():
    from bot.intro import intro_text
    text = intro_text("Hello <you>", "What it is & more.", ["A: now"])
    assert text == ("👋 <b>Hello &lt;you&gt;</b>\n\nWhat it is &amp; more."
                    "\n\nA: now\n\nChange this any time in /account → "
                    "Notifications.\n\n")
    assert "\n\n\n" not in intro_text("T", "w", [])


async def test_each_feature_keeps_its_own_intro_mark(fresh_store):
    assert not await fresh_store.intro_seen(1, DIGEST_INTRO)
    await fresh_store.mark_intro_seen(1, DIGEST_INTRO)
    await fresh_store.mark_intro_seen(1, DIGEST_INTRO)  # again, no error
    assert await fresh_store.intro_seen(1, DIGEST_INTRO)
    assert not await fresh_store.intro_seen(1, "coming_soon")
    assert not await fresh_store.intro_seen(2, DIGEST_INTRO)
