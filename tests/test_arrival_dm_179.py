"""#179: Subscribing to a show before it arrives gives one DM per arrival, in
either job order: 'Now available' first skips that person's episode DM for the
episodes already there, and an episode DM first consumes their availability row
so 'Now available' does not repeat it. Later episodes still DM."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from bot.new_content import send_follow_pings
from bot.subscriptions import fan_out_availability
from tests._handler_harness import make_ctx

ADMIN_ID = 999
SHOW = 1396
T0 = "2026-12-01 10:00:00"
EARLY = "2026-12-01 09:00:00"
SOON = "2026-12-01 10:20:00"
LATE = "2026-12-01 12:00:00"


async def _link(store, tid):
    await store.link_with_plex(
        telegram_id=tid, seerr_id=tid, seerr_display="U", plex_token="tok",
        plex_uuid=f"u{tid}", plex_username=f"p{tid}")


async def _episode(store, key, season, ep, added_at):
    await store.add_new_content(f"s:{key}", "episode", SHOW, "Show", season,
                                ep)
    with store._conn() as c:
        c.execute("UPDATE new_content SET added_at = ? WHERE source_key = ?",
                  (added_at, f"s:{key}"))


async def _told(store, tid, pinged_at):
    """The person got 'Now available' at pinged_at."""
    with store._conn() as c:
        c.execute("INSERT INTO availability_pinged (telegram_id, media_type, "
                  "tmdb_id, pinged_at) VALUES (?, 'tv', ?, ?)",
                  (tid, SHOW, pinged_at))


async def _subscribe(store, tid):
    await _link(store, tid)
    await store.add_follow(tid, SHOW, 0, "Show")
    await store.add_subscription(tid, "tv", SHOW, "Show")


def _app(store, *, pings=True, dms=True):
    ctx = make_ctx(admin_id=ADMIN_ID)
    app = ctx.application
    app.bot_data["store"] = store
    cfg = app.bot_data["settings_store"].settings
    cfg.tg_notify_follows = pings
    cfg.tg_notify_subscriptions = dms
    app.bot_data["seerr"].get_media_url.return_value = "https://plex.example/x"
    return app


def _sent(app):
    return [(c.kwargs["chat_id"], c.kwargs["text"])
            for c in app.bot.send_message.call_args_list]


async def _has_row(store, tid):
    return await store.has_subscription(tid, "tv", SHOW)


async def test_now_available_first_skips_the_episode_dm(fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    assert _sent(app) == []
    assert await fresh_store.list_unpinged_episodes() == []


async def test_a_later_episode_still_gets_its_dm(fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    await _episode(fresh_store, 2, 1, 2, LATE)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    [(chat, text)] = _sent(app)
    assert chat == 42 and "S01E02" in text and "S01E01" not in text


async def test_two_followers_only_the_told_one_is_left_out(fresh_store):
    await _subscribe(fresh_store, 42)
    await _subscribe(fresh_store, 43)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    assert [chat for chat, _ in _sent(app)] == [43]


async def test_episode_dm_first_consumes_the_availability_row(fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store)
    await send_follow_pings(app)
    assert [chat for chat, _ in _sent(app)] == [42]
    assert not await _has_row(fresh_store, 42)
    app.bot_data["seerr"].get_media_url.return_value = "https://plex.example/x"
    await fan_out_availability(app, "tv", SHOW, "Show", set())
    assert len(_sent(app)) == 1


async def test_a_failed_episode_dm_consumes_nothing(fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store)
    app.bot.send_message = AsyncMock(side_effect=RuntimeError("blocked"))
    await send_follow_pings(app)
    assert await _has_row(fresh_store, 42)


async def test_a_failing_consume_does_not_stop_the_other_pings(
        fresh_store, monkeypatch):
    await _subscribe(fresh_store, 42)
    await _subscribe(fresh_store, 43)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store)
    monkeypatch.setattr(fresh_store, "consume_subscription",
                        AsyncMock(side_effect=RuntimeError("db")))
    await send_follow_pings(app)
    assert [chat for chat, _ in _sent(app)] == [42, 43]


async def test_a_failing_pinged_lookup_sends(fresh_store, monkeypatch):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    monkeypatch.setattr(fresh_store, "list_availability_pinged",
                        AsyncMock(side_effect=RuntimeError("db")))
    await send_follow_pings(app)
    assert [chat for chat, _ in _sent(app)] == [42]


@pytest.mark.parametrize("bad", ["", "not a time"])
async def test_an_unreadable_time_sends(fresh_store, bad):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, bad)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    assert [chat for chat, _ in _sent(app)] == [42]


async def test_pings_off_changes_nothing_and_now_available_still_goes(
        fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store, pings=False)
    await send_follow_pings(app)
    assert _sent(app) == [] and await _has_row(fresh_store, 42)
    await fan_out_availability(app, "tv", SHOW, "Show", set())
    assert [chat for chat, _ in _sent(app)] == [42]


async def test_subscription_dms_off_sends_the_episode_dm_and_keeps_the_row(
        fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store, dms=False)
    await send_follow_pings(app)
    assert [chat for chat, _ in _sent(app)] == [42]
    assert await _has_row(fresh_store, 42)


async def test_a_consumed_row_is_recorded_like_a_popped_one(fresh_store):
    await _subscribe(fresh_store, 42)
    assert await fresh_store.consume_subscription(42, "tv", SHOW)
    assert not await fresh_store.consume_subscription(42, "tv", SHOW)
    assert ("tv", SHOW) in await fresh_store.list_subscribed_titles(42)
    assert await fresh_store.pop_subscribers("tv", SHOW, ADMIN_ID) == []


async def test_pinged_in_the_same_second_as_the_episode_counts_as_told(
        fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, T0)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    assert _sent(app) == []


async def test_an_episode_recorded_minutes_after_the_dm_is_left_out(
        fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, SOON)
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    assert _sent(app) == []


async def test_the_window_is_one_hour_after_the_dm(fresh_store):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, "2026-12-01 11:00:00")
    await _episode(fresh_store, 2, 1, 2, "2026-12-01 11:00:01")
    await _told(fresh_store, 42, T0)
    app = _app(fresh_store)
    await send_follow_pings(app)
    [(_, text)] = _sent(app)
    assert "S01E02" in text and "S01E01" not in text


async def test_a_row_consumed_by_an_episode_dm_is_not_a_now_available(
        fresh_store):
    # A season pack split over two polls: poll one DMs E01 and consumes the
    # row, poll two records E02 inside the hour. That consume is not a "Now
    # available" DM, so E02 still gets its DM.
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store)
    await send_follow_pings(app)
    await _episode(fresh_store, 2, 1, 2, "2026-12-01 10:10:00")
    with fresh_store._conn() as c:
        c.execute("UPDATE availability_pinged SET pinged_at = ?", (T0,))
    await send_follow_pings(app)
    assert [t for _, t in _sent(app)][-1].count("S01E02") == 1
    assert len(_sent(app)) == 2


async def test_only_now_available_rows_are_listed_for_the_window(fresh_store):
    await _subscribe(fresh_store, 42)
    await _subscribe(fresh_store, 43)
    await fresh_store.consume_subscription(42, "tv", SHOW)
    await fresh_store.pop_subscribers("tv", SHOW, ADMIN_ID)
    assert set(await fresh_store.list_availability_pinged("tv", SHOW)) == {43}


async def test_a_new_now_available_after_resubscribing_resets_the_time(
        fresh_store):
    await _subscribe(fresh_store, 42)
    await _told(fresh_store, 42, "2026-01-01 00:00:00")
    await fresh_store.add_subscription(42, "tv", SHOW, "Show")
    await fresh_store.pop_subscribers("tv", SHOW, ADMIN_ID)
    pinged = (await fresh_store.list_availability_pinged("tv", SHOW))[42]
    assert pinged > "2026-12-01"


async def test_the_added_times_are_not_read_without_a_now_available_row(
        fresh_store, monkeypatch):
    await _subscribe(fresh_store, 42)
    await _episode(fresh_store, 1, 1, 1, EARLY)
    app = _app(fresh_store)
    read = AsyncMock(return_value={})
    monkeypatch.setattr(fresh_store, "list_new_content_times", read)
    await send_follow_pings(app)
    read.assert_not_awaited()
    assert [chat for chat, _ in _sent(app)] == [42]


async def test_an_old_database_gets_the_by_episode_column(
        tmp_db_path, fresh_token_crypto):
    import sqlite3
    from store import UserStore
    UserStore(tmp_db_path, crypto=fresh_token_crypto)
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("ALTER TABLE availability_pinged DROP COLUMN by_episode")
        c.execute("PRAGMA user_version = 7")
    UserStore(tmp_db_path, crypto=fresh_token_crypto)
    with sqlite3.connect(tmp_db_path) as c:
        cols = {r[1] for r in c.execute(
            "PRAGMA table_info(availability_pinged)")}
    assert "by_episode" in cols
