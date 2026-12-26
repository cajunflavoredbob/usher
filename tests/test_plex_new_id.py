"""A Fix whose title Plex lists again under a new rating key: the title is
found again by its guid (its Plex guid, another guid it listed, or the TMDb
or TVDb id from Seerr's media record), exact match only, never by name."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from bot import autofix_poll, plex_wait
from bot.autofix_poll import poll_pending_autofixes
from bot.plex_wait import plex_lists_new_files, read_plex_target
from bot.tickets import _FixContext, enqueue_fix_completion
from fix_result import FixResult
from http_util import NotFoundAPIError, PermanentAPIError
from plex_server import PlexItem, PlexServerClient
from tests._handler_harness import make_ctx, make_message

USER = 42
ADMIN = 999
MOVIE_DIR = "/media/movies/Example Movie (2020)"
NEW = ("Example.Movie.2020.WEB-DL.mkv", 2000)
PLEX_GUID = "plex://movie/5d00000000000000000000aa"
TMDB = 700


@pytest.fixture(autouse=True)
def _clear_state():
    autofix_poll._inflight.clear()
    plex_wait._found.clear()
    plex_wait._searched_at.clear()
    yield
    autofix_poll._inflight.clear()
    plex_wait._found.clear()
    plex_wait._searched_at.clear()


def _movie(rk, *, name=NEW[0], size=NEW[1], guid=PLEX_GUID, guids=(),
           title="Example Movie", section="3"):
    path = f"{MOVIE_DIR}/{name}"
    return PlexItem(rating_key=rk, title=title, type="movie",
                    section_id=section, files=[path], parts=[(path, size)],
                    guid=guid, guids=list(guids))


def _plex(items: dict, listing: list, libraries=()):
    """A Plex with `items` by rating key (a missing key answers None) and
    `listing` as every movie a Library lists; with a guid, only the movies
    with that Plex guid."""
    async def section_items(section, kind, guid=None):
        return [i for i in listing if guid is None or i.guid == guid]
    return SimpleNamespace(
        get_item=AsyncMock(side_effect=lambda k: items.get(str(k))),
        get_children=AsyncMock(return_value=[]),
        get_libraries=AsyncMock(return_value=list(libraries)),
        section_items=AsyncMock(side_effect=section_items),
        scan=AsyncMock())


def _ctx(store, plex):
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={"store": store})
    ctx.bot_data["plex_server"] = plex
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    radarr = ctx.bot_data["radarr"]
    radarr.movie_has_file = AsyncMock(return_value=True)
    radarr.movie_new_file = AsyncMock(return_value=NEW)
    radarr.read_fingerprint = AsyncMock(side_effect=RuntimeError("n/a"))
    radarr.get_queue_progress = AsyncMock(return_value=None)
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=1))
    ctx.bot.edit_message_text = AsyncMock()
    return ctx


async def _enqueue(store, *, rating_key="500", section="3", folder=MOVIE_DIR,
                   guids=(PLEX_GUID, f"tmdb://{TMDB}"), tmdb_id=None,
                   timeout_hours=6):
    event_id = (await store.log_autofix(USER, "movie", tmdb_id)
                if tmdb_id else None)
    return await store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="movie", label="Example Movie",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        radarr_movie_id=555, message_id=300, plex_wait=True,
        plex_rating_key=rating_key, plex_section=section, plex_folder=folder,
        plex_guids=list(guids), event_id=event_id,
        timeout_hours=timeout_hours)


async def _done(store, pid):
    return not any(f.id == pid for f in await store.list_pending_autofixes())


def _texts(ctx):
    return [c.kwargs["text"] for c in ctx.bot.send_message.call_args_list]


def _keys_read(plex):
    return [str(c.args[0]) for c in plex.get_item.await_args_list]


# --- a movie Plex lists again under a new id -------------------------------


async def test_a_movie_whose_id_500_is_gone_completes_when_plex_lists_the_new_file_as_900(
        fresh_store):
    pid = await _enqueue(fresh_store)
    new_item = _movie("900", guids=[f"tmdb://{TMDB}"])
    plex = _plex({"900": new_item}, [new_item])
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    assert await _done(fresh_store, pid)
    assert any("complete" in t for t in _texts(ctx))
    assert "900" in _keys_read(plex)
    plex.section_items.assert_awaited_once_with("3", "movie", guid=PLEX_GUID)


async def test_a_movie_found_again_under_900_keeps_reading_900_not_searching_again_within_a_minute(
        fresh_store):
    await _enqueue(fresh_store)
    new_item = _movie("900", name="Old.mkv", size=1000)   # new file not yet
    plex = _plex({"900": new_item}, [new_item])
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    plex.get_item.reset_mock()
    await poll_pending_autofixes(ctx)
    plex.section_items.assert_awaited_once()
    assert _keys_read(plex) == ["500", "900"]


async def test_the_tmdb_guid_finds_the_movie_when_its_plex_guid_lists_nothing(
        fresh_store):
    pid = await _enqueue(fresh_store)
    new_item = _movie("900", guid="plex://movie/other",
                      guids=[f"tmdb://{TMDB}"])
    plex = _plex({"900": new_item}, [new_item])
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    assert await _done(fresh_store, pid)
    assert plex.section_items.await_args_list[-1].args == ("3", "movie")


async def test_only_an_exact_guid_counts_never_the_same_title_or_a_longer_id(
        fresh_store):
    pid = await _enqueue(fresh_store, guids=[f"tmdb://{TMDB}"])
    same_title = _movie("901", guid="plex://movie/other",
                        guids=[f"tmdb://{TMDB}0"])
    no_guids = _movie("902", guid="", guids=[])
    plex = _plex({"901": same_title, "902": no_guids},
                 [same_title, no_guids])
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    assert not await _done(fresh_store, pid)
    assert not _texts(ctx)
    assert "901" not in _keys_read(plex) and "902" not in _keys_read(plex)


async def test_a_library_that_ignores_the_guid_filter_still_gives_only_the_exact_plex_guid(
        fresh_store):
    pid = await _enqueue(fresh_store, guids=[PLEX_GUID])
    other = _movie("901", guid="plex://movie/other")
    new_item = _movie("900")
    plex = _plex({"900": new_item, "901": other}, [other, new_item])
    plex.section_items.side_effect = None
    plex.section_items.return_value = [other, new_item]   # filter ignored
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    assert await _done(fresh_store, pid)
    assert "901" not in _keys_read(plex)


async def test_a_search_that_found_nothing_runs_again_only_after_a_minute(
        fresh_store):
    pid = await _enqueue(fresh_store)
    plex = _plex({}, [])
    ctx = _ctx(fresh_store, plex)
    with patch("bot.plex_wait.time.monotonic", return_value=1000.0):
        await poll_pending_autofixes(ctx)
    searched = plex.section_items.await_count       # Plex guid, then TMDb
    assert searched == 2
    with patch("bot.plex_wait.time.monotonic", return_value=1059.0):
        await poll_pending_autofixes(ctx)
    assert plex.section_items.await_count == searched
    new_item = _movie("900")
    plex.get_item.side_effect = lambda k: {"900": new_item}.get(str(k))
    plex.section_items.side_effect = None
    plex.section_items.return_value = [new_item]
    with patch("bot.plex_wait.time.monotonic", return_value=1060.0):
        await poll_pending_autofixes(ctx)
    assert await _done(fresh_store, pid)


# --- an id already dead when the Fix starts --------------------------------


async def test_an_id_dead_at_the_start_asks_for_a_scan_and_is_found_by_seerrs_tmdb_id(
        fresh_store):
    libraries = [{"key": "3", "type": "movie"}, {"key": "4", "type": "show"}]
    plex = _plex({}, [], libraries)
    target = await read_plex_target(plex, rating_key="500",
                                    media_type="movie", season=None,
                                    episode=None)
    assert (target.wait, target.section, target.folder, target.guids) == (
        True, "3", "", [])
    event_id = await fresh_store.log_autofix(USER, "movie", TMDB)
    pid = await fresh_store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="movie", label="Example Movie",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        radarr_movie_id=555, message_id=300, event_id=event_id,
        **target.as_kwargs())
    other = _movie("899", guid="plex://movie/other", guids=["tmdb://701"])
    new_item = _movie("900", guid="plex://movie/x", guids=[f"tmdb://{TMDB}"])
    plex.get_item.side_effect = lambda k: {"899": other,
                                           "900": new_item}.get(str(k))
    plex.section_items.side_effect = None
    plex.section_items.return_value = [other, new_item]
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    plex.scan.assert_awaited_once_with("3", None)
    assert await _done(fresh_store, pid)
    assert "900" in _keys_read(plex) and "899" not in _keys_read(plex)


async def _enqueue_dead_at_the_start(store, plex, *, media_type="movie",
                                     **extra):
    target = await read_plex_target(plex, rating_key="500",
                                    media_type=media_type, season=None,
                                    episode=None)
    event_id = await store.log_autofix(USER, media_type, TMDB)
    pid = await store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type=media_type, label="Example Movie",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        radarr_movie_id=555, message_id=300, event_id=event_id,
        **target.as_kwargs(), **extra)
    return target, pid


async def test_an_id_dead_at_the_start_with_two_movie_libraries_scans_and_searches_both(
        fresh_store):
    libraries = [{"key": "3", "type": "movie"}, {"key": "4", "type": "show"},
                 {"key": "5", "type": "movie"}]
    plex = _plex({}, [], libraries)
    target, pid = await _enqueue_dead_at_the_start(fresh_store, plex)
    assert target.section == "3,5"
    new_item = _movie("900", section="5", guids=[f"tmdb://{TMDB}"])
    plex.get_item.side_effect = lambda k: {"900": new_item}.get(str(k))
    plex.section_items.side_effect = (
        lambda section, kind, guid=None: [new_item] if section == "5" else [])
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    assert [c.args for c in plex.scan.await_args_list] == [
        ("3", None), ("5", None)]
    assert [c.args[0] for c in plex.section_items.await_args_list] == [
        "3", "5"]
    assert await _done(fresh_store, pid)


async def test_a_scan_of_one_of_two_libraries_that_fails_is_asked_again_next_check(
        fresh_store):
    libraries = [{"key": "3", "type": "movie"}, {"key": "5", "type": "movie"}]
    plex = _plex({}, [], libraries)
    await _enqueue_dead_at_the_start(fresh_store, plex)
    plex.scan.side_effect = [None, RuntimeError("down"), None, None]
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    await poll_pending_autofixes(ctx)
    await poll_pending_autofixes(ctx)
    assert [c.args[0] for c in plex.scan.await_args_list] == [
        "3", "5", "3", "5"]


async def test_a_raise_in_one_library_keeps_what_the_other_found(fresh_store):
    libraries = [{"key": "3", "type": "movie"}, {"key": "5", "type": "movie"}]
    plex = _plex({}, [], libraries)
    _target, pid = await _enqueue_dead_at_the_start(fresh_store, plex)
    new_item = _movie("900", section="5", guids=[f"tmdb://{TMDB}"])
    plex.get_item.side_effect = lambda k: {"900": new_item}.get(str(k))

    async def section_items(section, kind, guid=None):
        if section == "3":
            raise RuntimeError("timed out")
        return [new_item]
    plex.section_items.side_effect = section_items
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    assert await _done(fresh_store, pid)


async def test_the_enqueue_read_keeps_the_titles_guids_plex_guid_first():
    item = _movie("500", guids=[f"tmdb://{TMDB}", "imdb://tt0000001"])
    plex = _plex({"500": item}, [])
    target = await read_plex_target(plex, rating_key="500",
                                    media_type="movie", season=None,
                                    episode=None)
    assert target.guids == [PLEX_GUID, f"tmdb://{TMDB}", "imdb://tt0000001"]
    assert target.as_kwargs()["plex_guids"] == target.guids


async def test_a_row_stored_without_guids_or_a_logged_fix_reads_as_unknown(
        fresh_store):
    await fresh_store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="movie", label="Example Movie",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        radarr_movie_id=555)
    (fix,) = await fresh_store.list_pending_autofixes()
    assert (fix.plex_guids, fix.seerr_tmdb_id) == ([], None)


# --- a show Plex lists again under a new id --------------------------------


def _ep(rk, idx, name, size):
    path = f"/tv/Example Show/Season 01/{name}"
    return PlexItem(rk, name, "episode", "2", [path], parts=[(path, size)],
                    index=idx)


async def test_a_show_whose_id_answers_404_completes_under_the_id_its_plex_guid_finds(
        fresh_store):
    show_guid = "plex://show/5d00000000000000000000bb"
    await fresh_store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="tv", label="Example Show",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        sonarr_series_id=8, sonarr_episode_id=101, expected_episode_ids=[101],
        plex_wait=True, plex_rating_key="100", plex_section="2",
        plex_guids=[show_guid])
    (fix,) = await fresh_store.list_pending_autofixes()
    new_show = PlexItem("300", "Example Show", "show", "2", [],
                        guid=show_guid)
    season = PlexItem("301", "Season 1", "season", "2", [], index=1)

    async def children(key):
        if key == "100":
            raise PermanentAPIError("gone", status_code=404, service="Plex")
        return {"300": [season],
                "301": [_ep("302", 1, "new.mkv", 20)]}.get(key, [])
    plex = SimpleNamespace(
        get_children=AsyncMock(side_effect=children),
        section_items=AsyncMock(return_value=[new_show]))
    sonarr = SimpleNamespace(
        episode_new_file=AsyncMock(return_value=(1, ("new.mkv", 20))))
    assert await plex_lists_new_files(plex, fix, None, sonarr)
    plex.section_items.assert_awaited_once_with("2", "show", guid=show_guid)


async def test_a_show_read_error_other_than_404_still_raises(fresh_store):
    await fresh_store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="tv", label="Example Show",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        sonarr_series_id=8, sonarr_episode_id=101, expected_episode_ids=[101],
        plex_wait=True, plex_rating_key="100", plex_section="2",
        plex_guids=["plex://show/x"])
    (fix,) = await fresh_store.list_pending_autofixes()
    plex = SimpleNamespace(
        get_children=AsyncMock(side_effect=PermanentAPIError(
            "no", status_code=401, service="Plex")),
        section_items=AsyncMock(return_value=[]))
    sonarr = SimpleNamespace(
        episode_new_file=AsyncMock(return_value=(1, ("new.mkv", 20))))
    with pytest.raises(PermanentAPIError):
        await plex_lists_new_files(plex, fix, None, sonarr)
    plex.section_items.assert_not_awaited()


# --- the Plex server client ------------------------------------------------

BASE = "http://192.0.2.10:32400"


def _client(handler) -> PlexServerClient:
    c = PlexServerClient(BASE, "tok-123")
    c._client = httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(handler),
        headers=dict(c._client.headers))
    return c


LISTING = {"MediaContainer": {"size": 1, "librarySectionID": 3, "Metadata": [{
    "ratingKey": "900", "title": "Example Movie", "type": "movie",
    "guid": PLEX_GUID,
    "Guid": [{"id": f"tmdb://{TMDB}"}, {"id": "imdb://tt0000001"}, {}]}]}}


async def test_a_librarys_items_by_plex_guid_are_asked_for_with_their_guids():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=LISTING)

    c = _client(handler)
    (item,) = await c.section_items(3, "movie", guid=PLEX_GUID)
    assert seen == {"path": "/library/sections/3/all",
                    "params": {"type": "1", "includeGuids": "1",
                               "guid": PLEX_GUID}}
    assert (item.rating_key, item.section_id, item.guid, item.guids) == (
        "900", "3", PLEX_GUID, [f"tmdb://{TMDB}", "imdb://tt0000001"])
    await c.section_items(3, "show")
    assert seen["params"] == {"type": "2", "includeGuids": "1"}
    await c.close()


async def test_an_item_read_asks_for_its_guids():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=LISTING)

    c = _client(handler)
    item = await c.get_item(900)
    assert seen["params"] == {"includeGuids": "1"}
    assert item.guid == PLEX_GUID
    await c.close()


# --- a search hit that lists nothing new, or a search that fails ------------


async def test_a_found_item_that_lists_no_new_file_is_searched_past_after_a_minute(
        fresh_store):
    pid = await _enqueue(fresh_store)
    edition = _movie("899", name="Example.Movie.2020.Extended.mkv", size=3000)
    new_item = _movie("900")
    plex = _plex({"899": edition, "900": new_item}, [edition])
    ctx = _ctx(fresh_store, plex)
    with patch("bot.plex_wait.time.monotonic", return_value=1000.0):
        await poll_pending_autofixes(ctx)
    assert not await _done(fresh_store, pid)
    plex.section_items.side_effect = None
    plex.section_items.return_value = [edition, new_item]
    with patch("bot.plex_wait.time.monotonic", return_value=1059.0):
        await poll_pending_autofixes(ctx)
    assert not await _done(fresh_store, pid)
    with patch("bot.plex_wait.time.monotonic", return_value=1060.0):
        await poll_pending_autofixes(ctx)
    assert await _done(fresh_store, pid)
    assert pid not in plex_wait._found and pid not in plex_wait._searched_at


async def test_a_search_that_raises_runs_again_only_after_a_minute(
        fresh_store):
    pid = await _enqueue(fresh_store)
    plex = _plex({}, [])
    plex.section_items.side_effect = RuntimeError("timed out")
    ctx = _ctx(fresh_store, plex)
    with patch("bot.plex_wait.time.monotonic", return_value=1000.0):
        await poll_pending_autofixes(ctx)
    assert plex.section_items.await_count == 1
    with patch("bot.plex_wait.time.monotonic", return_value=1059.0):
        await poll_pending_autofixes(ctx)
    assert plex.section_items.await_count == 1
    new_item = _movie("900")
    plex.get_item.side_effect = lambda k: {"900": new_item}.get(str(k))
    plex.section_items.side_effect = None
    plex.section_items.return_value = [new_item]
    with patch("bot.plex_wait.time.monotonic", return_value=1060.0):
        await poll_pending_autofixes(ctx)
    assert await _done(fresh_store, pid)


async def test_a_found_key_that_reads_nothing_is_searched_again_only_after_a_minute(
        fresh_store):
    await _enqueue(fresh_store)
    plex = _plex({}, [_movie("900")])          # listed, but reads as gone
    ctx = _ctx(fresh_store, plex)
    with patch("bot.plex_wait.time.monotonic", return_value=1000.0):
        await poll_pending_autofixes(ctx)
    searched = plex.section_items.await_count
    with patch("bot.plex_wait.time.monotonic", return_value=1059.0):
        await poll_pending_autofixes(ctx)
    assert plex.section_items.await_count == searched
    with patch("bot.plex_wait.time.monotonic", return_value=1060.0):
        await poll_pending_autofixes(ctx)
    assert plex.section_items.await_count == searched + 1


# --- a show by Seerr's TVDb id, a legacy-agent guid ------------------------


async def test_a_show_dead_at_the_start_is_found_by_seerrs_tvdb_id(
        fresh_store):
    await fresh_store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="tv", label="Example Show",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        sonarr_series_id=8, sonarr_episode_id=101, expected_episode_ids=[101],
        plex_wait=True, plex_rating_key="100", plex_section="2",
        seerr_tvdb_id=900)
    (fix,) = await fresh_store.list_pending_autofixes()
    assert fix.seerr_tvdb_id == 900
    new_show = PlexItem("300", "Example Show", "show", "2", [],
                        guid="plex://show/x", guids=["tvdb://900"])
    other = PlexItem("310", "Example Show", "show", "2", [],
                     guid="plex://show/y", guids=["tvdb://9000"])
    season = PlexItem("301", "Season 1", "season", "2", [], index=1)

    async def children(key):
        return {"300": [season], "310": [season],
                "301": [_ep("302", 1, "new.mkv", 20)]}.get(key, [])
    plex = SimpleNamespace(
        get_children=AsyncMock(side_effect=children),
        section_items=AsyncMock(return_value=[other, new_show]))
    sonarr = SimpleNamespace(
        episode_new_file=AsyncMock(return_value=(1, ("new.mkv", 20))))
    assert await plex_lists_new_files(plex, fix, None, sonarr)
    keys = [c.args[0] for c in plex.get_children.await_args_list]
    assert "300" in keys and "310" not in keys


async def test_a_tv_fix_stores_seerrs_tvdb_id():
    store = SimpleNamespace(add_pending_autofix=AsyncMock(return_value=3))
    fix = _FixContext(ticket_id=7, media={"type": "tv", "tmdb_id": 7,
                                          "tvdb_id": 900},
                      season=1, episode=1, label="Show S01E01")
    result = FixResult.success("ok", steps_done=["delete", "search"],
                               poll_info={"series_id": 8, "episode_id": 501,
                                          "episode_ids": [501]})
    await enqueue_fix_completion(store, fix=fix, result=result, chat_id=1,
                                 user_id=2, ticket_url="http://x/issues/7")
    assert store.add_pending_autofix.call_args.kwargs["seerr_tvdb_id"] == 900


async def test_a_legacy_agent_guid_matches_the_items_own_guid(fresh_store):
    legacy = "com.plexapp.agents.imdb://tt0000001?lang=en"
    pid = await _enqueue(fresh_store, guids=[legacy])
    other = _movie("901", guid="com.plexapp.agents.imdb://tt0000002?lang=en")
    new_item = _movie("900", guid=legacy)
    plex = _plex({"900": new_item, "901": other}, [other, new_item])
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    assert await _done(fresh_store, pid)
    assert "901" not in _keys_read(plex)


# --- what the wait keeps in memory -----------------------------------------


async def test_a_timed_out_fix_forgets_its_search(fresh_store):
    pid = await _enqueue(fresh_store, timeout_hours=0)
    plex_wait._found[pid] = ["900"]
    plex_wait._searched_at[pid] = 1000.0
    await poll_pending_autofixes(_ctx(fresh_store, _plex({}, [])))
    assert await _done(fresh_store, pid)
    assert pid not in plex_wait._found and pid not in plex_wait._searched_at


async def test_a_fix_whose_movie_is_gone_forgets_its_search(fresh_store):
    pid = await _enqueue(fresh_store)
    plex_wait._found[pid] = ["900"]
    plex_wait._searched_at[pid] = 1000.0
    ctx = _ctx(fresh_store, _plex({}, []))
    ctx.bot_data["radarr"].movie_has_file = AsyncMock(
        side_effect=NotFoundAPIError("gone", status_code=404))
    await poll_pending_autofixes(ctx)
    assert await _done(fresh_store, pid)
    assert pid not in plex_wait._found and pid not in plex_wait._searched_at


async def test_a_reporters_auto_fix_on_a_new_ticket_stores_seerrs_tvdb_id():
    from bot import ticket_flow
    from seerr import CreatedIssue
    from tests._handler_harness import make_link, make_update
    media = {"type": "tv", "tmdb_id": 7, "tvdb_id": 900, "title": "Show",
             "year": "2026", "seerr_media_id": 10}
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER),
                   user_data={"media": media, "issue_type": 1, "season": 1,
                              "episode": 1, "description": "no sound"})
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=77, url="http://seerr.example/issues/77"))
    ctx.bot_data["allowlist"] = {USER}
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    result = FixResult.success("ok", steps_done=["delete", "search"],
                               poll_info={"series_id": 8, "episode_id": 501,
                                          "episode_ids": [501]})
    upd = make_update(callback_data="x", user_id=USER)
    with patch.object(ticket_flow, "run_arr_action",
                      AsyncMock(return_value=result)):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert kwargs["seerr_tvdb_id"] == 900
