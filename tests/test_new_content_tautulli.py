"""The new-content poller's Tautulli source: recently added items land once,
items without a TMDb id are skipped, and the source switches with the link."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot.new_content import poll_new_content

from tests._handler_harness import make_ctx

ADMIN_ID = 999
MARK = "1700000000"


def _iso(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _item(key, added, **kw):
    return {"rating_key": key, "added_at": str(added), **kw}


def _movie(key, added, guids, title="Fight Club"):
    return _item(key, added, media_type="movie", title=title, guids=guids)


def _episode(key, added, season, number, show_key=7):
    return _item(key, added, media_type="episode", parent_media_index=season,
                 media_index=number, grandparent_rating_key=show_key,
                 grandparent_title="Breaking Bad", guids=["tvdb://999"])


def _tautulli(items, show_guids=("tmdb://1396", "tvdb://81189")):
    return SimpleNamespace(
        get_recently_added=AsyncMock(return_value=items),
        get_metadata=AsyncMock(return_value={"guids": list(show_guids)}))


def _arr():
    return SimpleNamespace(
        get_history_imports_since=AsyncMock(return_value=[]),
        get_series_ids=AsyncMock(return_value=None),
        get_episode_numbers=AsyncMock(return_value=None),
        get_import_records=AsyncMock(return_value=[]))


def _ctx(store, *, tautulli=None, radarr=None, sonarr=None):
    ctx = make_ctx(admin_id=ADMIN_ID)
    bd = ctx.application.bot_data
    bd.update(store=store, tautulli=tautulli, radarr=radarr, sonarr=sonarr)
    bd["settings_store"].settings.tg_notify_follows = True
    return ctx


async def _rows(store):
    # The first five columns; the sixth is the TVDb id.
    return [r[:5] for r in await store.list_new_content_between(
        "2000-01-01 00:00:00", "2100-01-01 00:00:00")]


async def test_recent_movies_and_episodes_land_once(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([
        _movie(1, 1700000500, ["tmdb://550"]),
        _episode(2, 1700000600, 1, 1), _episode(3, 1700000700, 1, 2),
        _movie(4, 1699999000, ["tmdb://680"], "Old")])  # before the mark
    ctx = _ctx(fresh_store, tautulli=tau)
    await poll_new_content(ctx)
    await poll_new_content(ctx)  # the same items come back
    rows = await _rows(fresh_store)
    assert sorted(rows) == sorted([
        ("movie", 550, "Fight Club", None, None),
        ("episode", 1396, "Breaking Bad", 1, 1),
        ("episode", 1396, "Breaking Bad", 1, 2)])
    assert await fresh_store.get_poller_mark("tautulli_added") == "1700000700"
    tau.get_metadata.assert_awaited_once_with(7)  # the show, once


async def test_items_without_a_tmdb_id_are_skipped(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["imdb://tt0137523"]),
                     _movie(2, 1700000600, ["tvdb://5"]),
                     _episode(3, 1700000700, 1, 1)], show_guids=("imdb://x",))
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert await _rows(fresh_store) == []


async def test_first_run_with_no_arr_mark_starts_from_now(fresh_store):
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert await fresh_store.get_poller_mark("tautulli_added")
    assert await _rows(fresh_store) == []


async def test_a_failing_read_keeps_the_mark(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([])
    tau.get_recently_added.side_effect = RuntimeError("down")
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert await fresh_store.get_poller_mark("tautulli_added") == MARK


async def test_with_tautulli_linked_the_arr_history_is_not_read(fresh_store):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    await fresh_store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    radarr, sonarr = _arr(), _arr()
    await poll_new_content(_ctx(fresh_store, tautulli=_tautulli([]),
                                radarr=radarr, sonarr=sonarr))
    radarr.get_history_imports_since.assert_not_awaited()
    sonarr.get_history_imports_since.assert_not_awaited()


async def test_unlinking_switches_to_arr_without_rerecording(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    # Radarr's history holds the same movie from before; its mark moved on
    # while Tautulli was linked, so it asks only for what is newer.
    radarr = SimpleNamespace(
        get_import_records=AsyncMock(return_value=[]),
        get_history_imports_since=AsyncMock(
            return_value=[{"id": 9, "date": "2026-11-14T10:00:00Z",
                           "movie": {"tmdbId": 550,
                                     "title": "Fight Club"}}]))
    await poll_new_content(_ctx(fresh_store, radarr=radarr))
    since = radarr.get_history_imports_since.call_args.args[0]
    assert since > "2026-11-14T09:00:00Z"
    assert len(await _rows(fresh_store)) == 1  # the same movie, once


async def test_without_tautulli_the_arr_history_is_read_as_before(fresh_store):
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = SimpleNamespace(
        get_import_records=AsyncMock(return_value=[]),
        get_history_imports_since=AsyncMock(
            return_value=[{"id": 9, "date": "2026-11-14T10:00:00Z",
                           "movie": {"tmdbId": 550,
                                     "title": "Fight Club"}}]))
    await poll_new_content(_ctx(fresh_store, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_a_reimported_episode_is_skipped_with_sonarr_configured(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_episode(2, 1700000600, 1, 1),
                     _episode(3, 1700000700, 1, 2)])
    sonarr = SimpleNamespace(
        get_series_by_tvdb=AsyncMock(return_value=SimpleNamespace(id=5)),
        get_episodes=AsyncMock(return_value=[
            SimpleNamespace(id=11, episode=1), SimpleNamespace(id=12, episode=2)]),
        get_import_records=AsyncMock(
            side_effect=lambda eid, stop=None: [
                {"id": 2, "date": _iso(1700000600 - 30)},
                {"id": 1, "date": _iso(1700000600 - 86400)}] if eid == 11
            else [{"id": 3, "date": _iso(1700000700 - 30)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, sonarr=sonarr))
    assert await _rows(fresh_store) == [
        ("episode", 1396, "Breaking Bad", 1, 2)]
    sonarr.get_series_by_tvdb.assert_awaited_once_with(81189)


async def test_a_reimported_movie_is_skipped_with_radarr_configured(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 2, "date": _iso(1700000500 - 30)},
            {"id": 1, "date": _iso(1700000500 - 86400)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []


async def test_a_new_movie_upgraded_before_it_is_read_is_recorded(
        fresh_store):
    # The import Plex listed and a quick upgrade of it are both within ten
    # minutes of added_at: no file existed well before, so it is new.
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 2, "date": _iso(1700000500 + 120)},
            {"id": 1, "date": _iso(1700000500 - 120)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_a_first_import_listed_by_plex_hours_later_is_recorded(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 1, "date": _iso(1700000500 - 7200)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_an_upgrade_five_minutes_after_the_first_import_is_recorded(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 2, "date": _iso(1700000500 - 7200 + 300)},
            {"id": 1, "date": _iso(1700000500 - 7200)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_an_upgrade_three_days_after_the_first_import_is_skipped(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 2, "date": _iso(1700000500 - 7200)},
            {"id": 1, "date": _iso(1700000500 - 7200 - 3 * 86400)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []


async def test_a_library_import_then_upgrade_is_skipped_on_the_tautulli_path(
        fresh_store):
    # Only a file-deleted record (no earlier import) dated a day before.
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 3, "eventType": "downloadFolderImported",
             "date": _iso(1700000500 - 30)},
            {"id": 2, "eventType": "movieFileDeleted",
             "data": {"reason": "Upgrade"},
             "date": _iso(1700000500 - 86400)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []


async def test_a_library_imported_upgrade_seconds_after_its_delete_is_skipped(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 3, "eventType": "downloadFolderImported",
             "date": _iso(1700000500 - 20)},
            {"id": 2, "eventType": "movieFileDeleted",
             "data": {"reason": "Upgrade"},
             "date": _iso(1700000500 - 40)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []


async def test_a_fix_with_a_manual_delete_five_minutes_before_is_skipped(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 3, "eventType": "downloadFolderImported",
             "date": _iso(1700000500 - 20)},
            {"id": 2, "eventType": "movieFileDeleted",
             "data": {"reason": "Manual"},
             "date": _iso(1700000500 - 300)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []


async def test_a_new_item_upgraded_five_minutes_after_its_import_is_recorded(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    first = 1700000500 - 7200
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 3, "eventType": "downloadFolderImported",
             "date": _iso(first + 300)},
            {"id": 2, "eventType": "movieFileDeleted",
             "data": {"reason": "Upgrade"}, "date": _iso(first + 290)},
            {"id": 1, "eventType": "downloadFolderImported",
             "date": _iso(first)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_a_first_import_alone_is_recorded_with_real_event_types(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 1, "eventType": "downloadFolderImported",
             "date": _iso(1700000500 - 7200)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_an_arr_lookup_error_past_the_window_records_the_item_as_new(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])  # years old
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(side_effect=RuntimeError("down")))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]


async def test_an_arr_lookup_error_leaves_the_tautulli_item_for_next_poll(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    added = int(__import__("time").time()) - 60
    tau = _tautulli([_movie(1, added, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(side_effect=RuntimeError("down")))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []
    assert int(await fresh_store.get_poller_mark("tautulli_added")) < added


def _paged(rows):
    async def fake(count=50, start=0):
        return rows[start:start + count]
    return AsyncMock(side_effect=fake)


async def test_a_season_row_yields_one_row_per_episode_once(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    season = _item(20, 1700000500, media_type="season", parent_rating_key=7,
                   parent_title="Breaking Bad")
    kids = [{"media_type": "episode", "rating_key": 100 + n,
             "parent_media_index": "2", "media_index": str(n),
             "grandparent_rating_key": "7"} for n in (1, 2, 3)]
    tau = _tautulli([season])
    tau.get_children_metadata = AsyncMock(return_value=kids)
    ctx = _ctx(fresh_store, tautulli=tau)
    await poll_new_content(ctx)
    await poll_new_content(ctx)
    assert sorted(await _rows(fresh_store)) == [
        ("episode", 1396, "Breaking Bad", 2, n) for n in (1, 2, 3)]
    tau.get_children_metadata.assert_awaited_with(20, "season")


async def test_season_children_without_a_season_number_use_the_rows(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    season = _item(20, 1700000500, media_type="season", parent_rating_key=7,
                   parent_title="Breaking Bad", media_index="2")
    kids = [{"media_type": "episode", "rating_key": 100,
             "media_index": "4"}]
    tau = _tautulli([season])
    tau.get_children_metadata = AsyncMock(return_value=kids)
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert await _rows(fresh_store) == [
        ("episode", 1396, "Breaking Bad", 2, 4)]


async def test_a_show_row_expands_its_seasons(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    show = _item(7, 1700000500, media_type="show", title="Breaking Bad")
    seasons = [{"media_type": "season", "rating_key": 30 + n}
               for n in (1, 2)]

    async def children(key, media_type):
        if media_type == "show":
            return seasons
        n = key - 30
        return [{"media_type": "episode", "rating_key": key * 10,
                 "parent_media_index": str(n), "media_index": "1"}]
    tau = _tautulli([show])
    tau.get_children_metadata = AsyncMock(side_effect=children)
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert sorted(await _rows(fresh_store)) == [
        ("episode", 1396, "Breaking Bad", n, 1) for n in (1, 2)]


async def test_more_than_250_items_are_all_recorded_over_polls(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    rows = [_movie(1000 + i, 1700000001 + i, [f"tmdb://{5000 + i}"],
                   f"M{i}") for i in range(300)]
    tau = _tautulli([])
    tau.get_recently_added = _paged(list(reversed(rows)))  # newest first
    ctx = _ctx(fresh_store, tautulli=tau)
    await poll_new_content(ctx)
    assert len(await _rows(fresh_store)) == 250
    await poll_new_content(ctx)
    assert len(await _rows(fresh_store)) == 300


async def test_more_than_250_items_in_one_second_do_not_stall_the_mark(
        fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    same = [_movie(1000 + i, 1700000100, [f"tmdb://{5000 + i}"], f"M{i}")
            for i in range(260)]
    later = _movie(9000, 1700000200, ["tmdb://9000"], "Later")
    tau = _tautulli([])
    tau.get_recently_added = _paged([later] + same)  # newest first
    ctx = _ctx(fresh_store, tautulli=tau)
    await poll_new_content(ctx)
    assert len(await _rows(fresh_store)) == 260
    assert await fresh_store.get_poller_mark("tautulli_added") == "1700000100"
    await poll_new_content(ctx)
    assert len(await _rows(fresh_store)) == 261
    assert await fresh_store.get_poller_mark("tautulli_added") == "1700000200"


async def test_a_full_250_second_with_more_after_it_still_moves_on(
        fresh_store):
    # Exactly the cap in the oldest second plus later rows: that second is
    # taken whole (no more than the cap), the mark passes it, and the later
    # rows are read on the next poll.
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    same = [_movie(1000 + i, 1700000100, [f"tmdb://{5000 + i}"], f"M{i}")
            for i in range(250)]
    later = [_movie(9000 + i, 1700000200 + i, [f"tmdb://{9000 + i}"],
                    f"L{i}") for i in range(3)]
    tau = _tautulli([])
    tau.get_recently_added = _paged(list(reversed(later)) + same)
    ctx = _ctx(fresh_store, tautulli=tau)
    await poll_new_content(ctx)
    assert len(await _rows(fresh_store)) == 250
    await poll_new_content(ctx)
    assert len(await _rows(fresh_store)) == 253


async def test_an_unmatched_item_is_recorded_once_plex_has_a_guid(
        fresh_store, monkeypatch):
    import time
    monkeypatch.setattr(time, "time", lambda: 1700001000)
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    late = _movie(1, 1700000500, [])
    newer = _movie(2, 1700000600, ["tmdb://680"], "Pulp Fiction")
    tau = _tautulli([late, newer])
    tau.get_metadata = AsyncMock(return_value={"guids": []})
    ctx = _ctx(fresh_store, tautulli=tau)
    await poll_new_content(ctx)
    assert await fresh_store.get_poller_mark("tautulli_added") == "1700000499"
    assert await _rows(fresh_store) == [
        ("movie", 680, "Pulp Fiction", None, None)]
    tau.get_metadata = AsyncMock(return_value={"guids": ["tmdb://550"]})
    await poll_new_content(ctx)
    assert sorted(await _rows(fresh_store)) == [
        ("movie", 550, "Fight Club", None, None),
        ("movie", 680, "Pulp Fiction", None, None)]
    assert await fresh_store.get_poller_mark("tautulli_added") == "1700000600"


async def test_an_unmatched_item_is_given_up_after_the_retry_window(
        fresh_store, monkeypatch):
    import time
    monkeypatch.setattr(time, "time", lambda: 1700000500 + 7 * 3600)
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["imdb://tt1"])])
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert await fresh_store.get_poller_mark("tautulli_added") == "1700000500"


async def test_a_failed_tautulli_poll_leaves_the_arr_marks(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    await fresh_store.set_poller_mark("sonarr_history", "2026-11-14T09:00:00Z")
    tau = _tautulli([])
    tau.get_recently_added.side_effect = RuntimeError("down")
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert await fresh_store.get_poller_mark(
        "radarr_history") == "2026-11-14T09:00:00Z"
    assert await fresh_store.get_poller_mark(
        "sonarr_history") == "2026-11-14T09:00:00Z"


async def test_a_failed_arr_poll_leaves_the_tautulli_mark(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    await fresh_store.set_poller_mark("radarr_history", "2026-11-14T09:00:00Z")
    radarr = SimpleNamespace(
        get_history_imports_since=AsyncMock(side_effect=RuntimeError("down")))
    await poll_new_content(_ctx(fresh_store, radarr=radarr))
    assert await fresh_store.get_poller_mark("tautulli_added") == MARK


async def test_first_link_starts_from_the_arr_mark_without_repeats(
        fresh_store):
    # 2023-11-14T22:13:20Z is 1700000000.
    await fresh_store.set_poller_mark("radarr_history", "2023-11-14T22:13:20Z")
    await fresh_store.set_poller_mark("sonarr_history", "2023-11-14T23:00:00Z")
    await fresh_store.add_new_content("radarr:1", "movie", 550, "Fight Club")
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"]),
                     _movie(2, 1700000600, ["tmdb://680"], "Pulp Fiction"),
                     _movie(3, 1699990000, ["tmdb://13"], "Old")])
    await poll_new_content(_ctx(fresh_store, tautulli=tau))
    assert sorted(await _rows(fresh_store)) == [
        ("movie", 550, "Fight Club", None, None),
        ("movie", 680, "Pulp Fiction", None, None)]


async def test_a_library_imported_upgrade_deleting_in_the_import_second_is_skipped(
        fresh_store):
    # An atomic move writes the Upgrade delete in the same second as the
    # import; with no earlier import it must not count as a quick upgrade.
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=AsyncMock(return_value=[
            {"id": 3, "eventType": "downloadFolderImported",
             "date": _iso(1700000500 - 20)},
            {"id": 2, "eventType": "movieFileDeleted",
             "data": {"reason": "Upgrade"},
             "date": _iso(1700000500 - 20)}]))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []


def _paged_records(pages, read):
    """A get_import_records that pages like the Sonarr client: it reads one
    page at a time and stops once `stop` is true for a record on it."""
    async def get(item_id, stop=None):
        out = []
        for page in pages:
            read.append(page)
            out.extend(page)
            if stop is not None and any(stop(r) for r in page):
                break
        return out
    return get


async def test_a_manual_delete_stops_the_history_paging_early(fresh_store):
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    t = 1700000500
    pages = [
        [{"id": 3, "eventType": "downloadFolderImported", "date": _iso(t - 20)},
         {"id": 2, "eventType": "movieFileDeleted",
          "data": {"reason": "Manual"}, "date": _iso(t - 300)}],
        [{"id": 1, "eventType": "downloadFolderImported",
          "date": _iso(t - 400)}]]
    read: list = []
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=_paged_records(pages, read))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert await _rows(fresh_store) == []
    assert len(read) == 1


async def test_an_upgrade_delete_does_not_stop_the_history_paging(fresh_store):
    # The quick-upgrade delete is exempt only once the first import is seen,
    # so paging must carry on past it to the page that holds that import.
    await fresh_store.set_poller_mark("tautulli_added", MARK)
    tau = _tautulli([_movie(1, 1700000500, ["tmdb://550"])])
    first = 1700000500 - 7200
    pages = [
        [{"id": 3, "eventType": "downloadFolderImported",
          "date": _iso(first + 300)},
         {"id": 2, "eventType": "movieFileDeleted",
          "data": {"reason": "Upgrade"}, "date": _iso(first + 290)}],
        [{"id": 1, "eventType": "downloadFolderImported",
          "date": _iso(first)}]]
    read: list = []
    radarr = SimpleNamespace(
        get_movie_by_tmdb=AsyncMock(return_value=SimpleNamespace(id=4)),
        get_import_records=_paged_records(pages, read))
    await poll_new_content(_ctx(fresh_store, tautulli=tau, radarr=radarr))
    assert [r[1] for r in await _rows(fresh_store)] == [550]
    assert len(read) == 2
