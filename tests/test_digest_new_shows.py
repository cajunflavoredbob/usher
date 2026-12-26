"""A new show imported up to 71 minutes before Usher's poll records it
reaches the Digest, on the Sonarr path and the Tautulli path, and a new title
imported up to 3 hours before the poll and upgraded before Usher first reads
it still counts as new (#230)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock

from bot.digest import run_digest_if_due
from bot.new_content import poll_new_content
from const import db_time
from store import UserStore

from tests._handler_harness import make_ctx

ADMIN_ID = 999
USER = 1
# Offsets spread over one 15-minute poll, counted back from the poll: the
# Sonarr test imports a show at each, and the Tautulli test lists shows in
# Plex at SPREAD[1] to SPREAD[4].
SPREAD = [timedelta(seconds=s) for s in (0, 120, 300, 540, 660, 780, 899)]


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


async def _linked_daily(store):
    await store.link_with_plex(
        telegram_id=USER, seerr_id=USER, seerr_display="U",
        plex_token="tok", plex_uuid="u1", plex_username="p1")
    await store.set_pref(USER, "digest_daily", True)
    await store.set_pref(USER, "digest_weekly", False)


def _ctx(store, sonarr, *, tautulli=None, hour):
    ctx = make_ctx(admin_id=ADMIN_ID)
    bd = ctx.application.bot_data
    bd.update(store=store, sonarr=sonarr, radarr=None, tautulli=tautulli)
    cfg = bd["settings_store"].settings
    cfg.digest_enabled, cfg.daily_on, cfg.daily_hour = True, True, hour
    cfg.tg_notify_follows = True
    return ctx


def _sonarr(files: dict[int, list[datetime]], *, history=(), imports=None):
    """A Sonarr holding `files` (series id -> episode file dates). Series id
    n is TMDb id 1000 + n and TVDb id 2000 + n. `imports` maps an episode id
    to its import history records, newest first (none by default)."""
    imports = imports or {}
    return SimpleNamespace(
        get_history_imports_since=AsyncMock(return_value=list(history)),
        get_series_ids=AsyncMock(side_effect=lambda sid: {
            "tmdb_id": 1000 + sid, "tvdb_id": 2000 + sid,
            "title": f"Show {sid}"}),
        get_series_by_tvdb=AsyncMock(side_effect=lambda tvdb: SimpleNamespace(
            id=tvdb - 2000, title="?")),
        get_episodes=AsyncMock(side_effect=lambda sid, season: [
            SimpleNamespace(id=sid * 100 + 1, episode=1)]),
        get_import_records=AsyncMock(
            side_effect=lambda eid, stop=None: list(imports.get(eid, []))),
        get_episode_file_dates=AsyncMock(
            side_effect=lambda sid: list(files[sid])))


def _history(sid: int, imported: datetime) -> dict:
    return {"id": sid, "seriesId": sid, "episodeId": sid * 100 + 1,
            "episode": {"seasonNumber": 1, "episodeNumber": 1},
            "date": _iso(imported)}


def _listed(ctx) -> list[str]:
    sends = ctx.application.bot.send_message.call_args_list
    return [line for call in sends for line in call.kwargs["text"].split("\n")
            if line.startswith("📺")]


async def test_shows_imported_across_a_poll_on_the_sonarr_path_are_each_listed_once(
        fresh_store):
    await _linked_daily(fresh_store)
    poll = _utcnow()
    imported = {n: poll - gap for n, gap in enumerate(SPREAD, start=1)}
    sonarr = _sonarr({n: [t] for n, t in imported.items()},
                     history=[_history(n, t) for n, t in imported.items()])
    await fresh_store.set_poller_mark("sonarr_history",
                                      _iso(poll - timedelta(hours=1)))
    now = poll + timedelta(minutes=1)
    ctx = _ctx(fresh_store, sonarr, hour=now.hour)
    await poll_new_content(ctx)
    await run_digest_if_due(ctx.application, now)
    assert sorted(_listed(ctx)) == sorted(
        f"📺 Show {n}" for n in imported)
    ctx.application.bot.send_message.reset_mock()
    await run_digest_if_due(ctx.application, now + timedelta(days=1))
    assert _listed(ctx) == []


async def test_shows_listed_late_by_plex_on_the_tautulli_path_are_each_listed_once(
        fresh_store):
    await _linked_daily(fresh_store)
    poll = _utcnow()
    # Each show's import, and how long Plex took to list it after that.
    plex_delay = [timedelta(0), timedelta(minutes=5), timedelta(minutes=15),
                  timedelta(hours=1)]
    shows = {}
    for n, delay in enumerate(plex_delay, start=1):
        listed = poll - SPREAD[n]
        shows[n] = (listed - delay, listed)
    items = [{"rating_key": n * 10, "added_at": str(int(listed.timestamp())),
              "media_type": "episode", "parent_media_index": 1,
              "media_index": 1, "grandparent_rating_key": n,
              "grandparent_title": f"Show {n}"}
             for n, (_imp, listed) in shows.items()]
    tautulli = SimpleNamespace(
        get_recently_added=AsyncMock(return_value=items),
        get_metadata=AsyncMock(side_effect=lambda key: {
            "guids": [f"tmdb://{1000 + key}", f"tvdb://{2000 + key}"]}))
    sonarr = _sonarr(
        {n: [imp] for n, (imp, _l) in shows.items()},
        imports={n * 100 + 1: [{"id": n, "eventType": "downloadFolderImported",
                                "date": _iso(imp)}]
                 for n, (imp, _l) in shows.items()})
    await fresh_store.set_poller_mark(
        "tautulli_added", str(int((poll - timedelta(hours=3)).timestamp())))
    now = poll + timedelta(minutes=1)
    ctx = _ctx(fresh_store, sonarr, tautulli=tautulli, hour=now.hour)
    await poll_new_content(ctx)
    await run_digest_if_due(ctx.application, now)
    assert sorted(_listed(ctx)) == sorted(f"📺 Show {n}" for n in shows)
    ctx.application.bot.send_message.reset_mock()
    await run_digest_if_due(ctx.application, now + timedelta(days=1))
    assert _listed(ctx) == []


async def test_a_show_recorded_after_its_period_was_sent_is_listed_in_the_next(
        fresh_store):
    await _linked_daily(fresh_store)
    poll = _utcnow()
    sent = poll - timedelta(minutes=3)
    imported = sent - timedelta(minutes=12)
    sonarr = _sonarr({1: [imported]}, history=[_history(1, imported)])
    await fresh_store.set_poller_mark("sonarr_history",
                                      _iso(poll - timedelta(hours=1)))
    ctx = _ctx(fresh_store, sonarr, hour=sent.hour)
    await run_digest_if_due(ctx.application, sent)  # nothing recorded yet
    assert _listed(ctx) == []
    await poll_new_content(ctx)
    # The row keeps the poll's time: the sent period stays empty.
    assert await fresh_store.list_new_content_between(
        db_time(sent - timedelta(days=1)), db_time(sent)) == []
    await run_digest_if_due(ctx.application, sent + timedelta(days=1))
    assert _listed(ctx) == ["📺 Show 1"]


async def test_a_show_with_a_file_over_ten_minutes_older_than_its_first_import_is_left_out(
        fresh_store):
    await _linked_daily(fresh_store)
    poll = _utcnow()
    imported = poll - timedelta(minutes=5)
    sonarr = _sonarr({1: [imported, imported - timedelta(minutes=10, seconds=1)]},
                     history=[_history(1, imported)])
    await fresh_store.set_poller_mark("sonarr_history",
                                      _iso(poll - timedelta(hours=1)))
    now = poll + timedelta(minutes=1)
    ctx = _ctx(fresh_store, sonarr, hour=now.hour)
    await poll_new_content(ctx)
    await run_digest_if_due(ctx.application, now)
    assert _listed(ctx) == []


def _tautulli_listing(listed: datetime):
    """A Tautulli that lists one episode of Show 1, added by Plex at
    `listed`."""
    return SimpleNamespace(
        get_recently_added=AsyncMock(return_value=[{
            "rating_key": 10, "added_at": str(int(listed.timestamp())),
            "media_type": "episode", "parent_media_index": 1,
            "media_index": 1, "grandparent_rating_key": 1,
            "grandparent_title": "Show 1"}]),
        get_metadata=AsyncMock(return_value={
            "guids": ["tmdb://1001", "tvdb://2001"]}))


def _upgraded_episode_ctx(first: datetime, upgrade: datetime,
                          mark: datetime, delete: bool = True,
                          listed: Optional[datetime] = None):
    """The Tautulli path for one episode of Show 1: imported at `first`,
    imported again at `upgrade` (with an Upgrade delete unless `delete` is
    False), and listed by Plex at `listed` (30 seconds after `upgrade` when
    not given), with the Tautulli mark at `mark`."""
    tautulli = _tautulli_listing(listed or upgrade + timedelta(seconds=30))
    records = [
        {"id": 3, "eventType": "downloadFolderImported",
         "date": _iso(upgrade)},
        {"id": 2, "eventType": "episodeFileDeleted",
         "data": {"reason": "Upgrade"}, "date": _iso(upgrade)},
        {"id": 1, "eventType": "downloadFolderImported",
         "date": _iso(first)}]
    if not delete:
        del records[1]
    sonarr = _sonarr({1: [upgrade]}, imports={101: records})
    return tautulli, sonarr, str(int(mark.timestamp()))


async def test_a_new_show_upgraded_before_usher_first_reads_it_is_new(
        fresh_store):
    await _linked_daily(fresh_store)
    poll = _utcnow()
    first = poll - timedelta(minutes=40)
    tautulli, sonarr, mark = _upgraded_episode_ctx(
        first, first + timedelta(minutes=30),
        mark=first - timedelta(minutes=5))
    await fresh_store.set_poller_mark("tautulli_added", mark)
    now = poll + timedelta(minutes=1)
    ctx = _ctx(fresh_store, sonarr, tautulli=tautulli, hour=now.hour)
    await poll_new_content(ctx)
    await run_digest_if_due(ctx.application, now)
    assert len(await fresh_store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00")) == 1
    assert _listed(ctx) == ["📺 Show 1"]


async def test_a_new_title_upgraded_after_the_mark_passed_its_import_is_new_once(
        fresh_store):
    # Imported at base, another item polled at base + 30 min moves the mark
    # past it, upgraded at base + 1 h, listed by Plex at base + 2 h.
    await _linked_daily(fresh_store)
    poll = _utcnow()
    base = poll - timedelta(hours=3)
    tautulli, sonarr, mark = _upgraded_episode_ctx(
        base, base + timedelta(hours=1), mark=base + timedelta(minutes=30),
        listed=base + timedelta(hours=2))
    await fresh_store.set_poller_mark("tautulli_added", mark)
    now = poll + timedelta(minutes=1)
    ctx = _ctx(fresh_store, sonarr, tautulli=tautulli, hour=now.hour)
    await poll_new_content(ctx)
    assert len(await fresh_store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00")) == 1
    await run_digest_if_due(ctx.application, now)
    assert _listed(ctx) == ["📺 Show 1"]
    ctx.application.bot.send_message.reset_mock()
    await run_digest_if_due(ctx.application, now + timedelta(days=1))
    assert _listed(ctx) == []


async def test_a_title_first_imported_over_a_day_before_the_poll_and_imported_again_is_old(
        fresh_store):
    await _linked_daily(fresh_store)
    poll = _utcnow()
    first = poll - timedelta(days=1, minutes=30)
    tautulli, sonarr, mark = _upgraded_episode_ctx(
        first, first + timedelta(minutes=30),
        mark=first - timedelta(minutes=5), delete=False)
    await fresh_store.set_poller_mark("tautulli_added", mark)
    ctx = _ctx(fresh_store, sonarr, tautulli=tautulli, hour=poll.hour)
    await poll_new_content(ctx)
    assert await fresh_store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00") == []


async def test_an_old_show_plex_lists_again_is_recorded_but_not_in_the_digest(
        fresh_store):
    # One import 90 days back and nothing since; the mark is recent.
    await _linked_daily(fresh_store)
    poll = _utcnow()
    imported = poll - timedelta(days=90)
    sonarr = _sonarr({1: [imported]}, imports={101: [
        {"id": 1, "eventType": "downloadFolderImported",
         "date": _iso(imported)}]})
    await fresh_store.set_poller_mark(
        "tautulli_added", str(int((poll - timedelta(hours=1)).timestamp())))
    now = poll + timedelta(minutes=1)
    ctx = _ctx(fresh_store, sonarr,
               tautulli=_tautulli_listing(poll - timedelta(minutes=5)),
               hour=now.hour)
    await poll_new_content(ctx)
    assert len(await fresh_store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00")) == 1
    await run_digest_if_due(ctx.application, now)
    assert _listed(ctx) == []


async def test_a_new_content_table_from_before_the_import_time_keeps_its_rows(
        tmp_db_path, fresh_token_crypto):
    with sqlite3.connect(tmp_db_path) as c:
        c.execute(
            "CREATE TABLE new_content (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "source_key TEXT NOT NULL UNIQUE, media_type TEXT NOT NULL, "
            "tmdb_id INTEGER NOT NULL, tvdb_id INTEGER NOT NULL DEFAULT 0, "
            "title TEXT NOT NULL DEFAULT '', season INTEGER, episode INTEGER, "
            "added_at TEXT NOT NULL DEFAULT (datetime('now')), "
            "pinged INTEGER NOT NULL DEFAULT 0)")
        c.execute(
            "INSERT INTO new_content (source_key, media_type, tmdb_id, title, "
            "season, episode, added_at) VALUES "
            "('sonarr:1', 'episode', 1001, 'Show 1', 1, 1, "
            "'2026-11-14 12:00:00')")
        c.execute("PRAGMA user_version = 9")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert await store.add_new_content(
        "sonarr:2", "episode", 1001, "Show 1", 1, 2,
        added_at="2026-11-14 12:30:00", imported_at="2026-11-14 11:00:00")
    assert len(await store.list_new_content_between(
        "2026-11-14 00:00:00", "2026-11-15 00:00:00")) == 2
    with sqlite3.connect(tmp_db_path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == UserStore.SCHEMA_VERSION
