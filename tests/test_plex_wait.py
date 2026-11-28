"""A Fix is complete only once Plex lists the new file (when the Plex server
is connected): the enqueue read, the one scan, the waiting line, completion,
Plex outages and the timeout wording."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot import autofix_poll, ticket_flow
from bot.autofix_poll import poll_pending_autofixes
from bot.plex_wait import PlexTarget, read_plex_target
from fix_result import FixResult
from http_util import TransientAPIError
from plex_server import PlexItem
from seerr import CreatedIssue
from store import UserStore
from tests._handler_harness import make_ctx, make_link, make_message, make_update

USER = 42
ADMIN = 999
MOVIE_DIR = "/media/movies/Film (2020)"
NEW = "Film.2020.WEB-DL.mkv"
OLD = "Film.2020.HDTV.mkv"


@pytest.fixture(autouse=True)
def _clear_inflight():
    autofix_poll._inflight.clear()
    yield
    autofix_poll._inflight.clear()


OLD_SIZE = 1000
NEW_SIZE = 2000


def _movie(*names, rk="500", section="3", size=OLD_SIZE):
    paths = [f"{MOVIE_DIR}/{n}" for n in names]
    return PlexItem(rating_key=rk, title="Film", type="movie",
                    section_id=section, files=paths,
                    parts=[(p, size) for p in paths])


def _plex(*names):
    return SimpleNamespace(get_item=AsyncMock(return_value=_movie(*names)),
                           get_children=AsyncMock(return_value=[]),
                           scan=AsyncMock())


def _ctx(store, plex, *, user=USER):
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={"store": store})
    ctx.bot_data["plex_server"] = plex
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    radarr = ctx.bot_data["radarr"]
    radarr.movie_has_file = AsyncMock(return_value=True)
    radarr.movie_new_file = AsyncMock(return_value=(NEW, NEW_SIZE))
    radarr.read_fingerprint = AsyncMock(side_effect=RuntimeError("n/a"))
    radarr.get_queue_progress = AsyncMock(return_value=None)
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    ctx.bot.edit_message_text = AsyncMock()
    return ctx


async def _enqueue(store, *, user=USER, plex_wait=True, section="3",
                   folder=MOVIE_DIR, rating_key="500", message_id=300):
    pid = await store.add_pending_autofix(
        chat_id=1, user_id=user, media_type="movie", label="Film",
        ticket_id=7, ticket_url="http://seerr.example/issues/7",
        radarr_movie_id=555, message_id=message_id, plex_wait=plex_wait,
        plex_rating_key=rating_key if plex_wait else "",
        plex_section=section if plex_wait else "",
        plex_folder=folder if plex_wait else "")
    return pid


def _texts(ctx):
    return [c.kwargs["text"] for c in ctx.bot.send_message.call_args_list]


def _edits(ctx):
    return [c.kwargs["text"] for c in ctx.bot.edit_message_text.call_args_list]


async def _status(store, pid):
    return not any(f.id == pid for f in await store.list_pending_autofixes())


# --- the enqueue read ----------------------------------------------------------


async def test_the_enqueue_read_of_a_movie_gives_its_section_and_folder():
    plex = _plex(OLD)
    t = await read_plex_target(plex, rating_key="500", media_type="movie",
                               season=None, episode=None)
    assert (t.wait, t.rating_key, t.section, t.folder) == (
        True, "500", "3", MOVIE_DIR)


async def test_the_enqueue_read_of_an_episode_uses_the_episodes_own_file():
    show = PlexItem("100", "Show", "show", "2", [])
    seasons = [PlexItem("101", "S1", "season", "2", [], index=1),
               PlexItem("102", "S2", "season", "2", [], index=2)]
    eps = [PlexItem("201", "E1", "episode", "2", ["/tv/Show/Season 2/a.mkv"],
                    index=1),
           PlexItem("202", "E2", "episode", "2", ["/tv/Show/Season 2/b.mkv"],
                    index=2)]
    plex = SimpleNamespace(
        get_item=AsyncMock(return_value=show),
        get_children=AsyncMock(side_effect=lambda k: seasons if k == "100"
                               else eps if k == "102" else []))
    t = await read_plex_target(plex, rating_key="100", media_type="tv",
                               season=2, episode=2)
    assert (t.section, t.folder) == ("2", "/tv/Show/Season 2")


async def test_the_enqueue_read_keeps_what_it_learned_when_plex_fails_midway():
    plex = _plex(OLD)
    plex.get_item.side_effect = TransientAPIError("down")
    t = await read_plex_target(plex, rating_key="500", media_type="movie",
                               season=None, episode=None)
    assert t.wait and t.section == "" and t.folder == ""


async def test_no_plex_connection_means_no_wait():
    t = await read_plex_target(None, rating_key="500", media_type="movie",
                               season=None, episode=None)
    assert t == PlexTarget()


# --- the poller ----------------------------------------------------------------


async def test_old_rows_and_no_plex_connection_complete_as_today(fresh_store):
    pid = await _enqueue(fresh_store, plex_wait=False)
    ctx = _ctx(fresh_store, _plex(OLD))
    await poll_pending_autofixes(ctx)
    assert await _status(fresh_store, pid)
    ctx.bot_data["plex_server"].scan.assert_not_awaited()
    assert any("complete" in t for t in _texts(ctx))

    pid2 = await _enqueue(fresh_store)          # row waits, Plex now gone
    ctx2 = _ctx(fresh_store, None)
    await poll_pending_autofixes(ctx2)
    assert await _status(fresh_store, pid2)


async def test_the_landed_download_asks_for_one_scan_of_the_stored_folder_and_waits(
        fresh_store):
    pid = await _enqueue(fresh_store)
    plex = _plex(OLD)
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    plex.scan.assert_awaited_once_with("3", MOVIE_DIR)
    assert not await _status(fresh_store, pid)
    assert not _texts(ctx)                       # no completion message
    assert "Downloaded, waiting for Plex to add it" in _edits(ctx)[-1]
    assert "Plex" in _edits(ctx)[-1] and "Radarr" not in _edits(ctx)[-1]


async def test_a_restart_mid_phase_does_not_ask_for_a_second_scan(fresh_store):
    await _enqueue(fresh_store)
    plex = _plex(OLD)
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    await poll_pending_autofixes(_ctx(fresh_store, plex))   # fresh row read
    plex.scan.assert_awaited_once()


async def test_without_a_folder_the_whole_section_is_scanned(fresh_store):
    await _enqueue(fresh_store, folder="")
    plex = _plex(OLD)
    await poll_pending_autofixes(_ctx(fresh_store, plex))
    plex.scan.assert_awaited_once_with("3", None)


async def test_without_a_section_there_is_no_scan_but_it_still_waits(fresh_store):
    pid = await _enqueue(fresh_store, section="", folder="")
    plex = _plex(OLD)
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    plex.scan.assert_not_awaited()
    assert not await _status(fresh_store, pid)
    assert not _texts(ctx)


async def test_it_completes_once_plex_lists_the_new_file_name(fresh_store):
    pid = await _enqueue(fresh_store)
    plex = _plex(OLD)
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    assert not _texts(ctx)
    plex.get_item.return_value = _movie(NEW, size=NEW_SIZE)
    await poll_pending_autofixes(ctx)
    assert await _status(fresh_store, pid)
    assert any("complete" in t and "Did this resolve" in t for t in _texts(ctx))
    assert any("Replacement downloaded" in e for e in _edits(ctx))
    plex.scan.assert_awaited_once()


async def test_plex_unreachable_keeps_waiting_then_times_out_with_its_own_wording(
        fresh_store):
    pid = await _enqueue(fresh_store)
    plex = _plex()
    plex.get_item.side_effect = TransientAPIError("down")
    plex.scan.side_effect = TransientAPIError("down")
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)           # no crash, no completion
    assert not await _status(fresh_store, pid)
    assert not _texts(ctx)
    # the timeout runs out while waiting
    import sqlite3
    with sqlite3.connect(fresh_store.path) as c:
        c.execute("UPDATE pending_autofixes SET timeout_at = '2000-01-01 00:00:00'")
    await poll_pending_autofixes(ctx)
    (msg,) = _texts(ctx)
    assert "downloaded, but Plex hasn't added it yet" in msg
    assert "Check the Plex library" not in msg          # the Reporter's version
    assert "Plex hasn't added it yet" in _edits(ctx)[-1]


async def test_the_admins_timeout_also_says_to_check_the_plex_library(fresh_store):
    await _enqueue(fresh_store, user=ADMIN)
    plex = _plex()
    plex.get_item.side_effect = TransientAPIError("down")
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    import sqlite3
    with sqlite3.connect(fresh_store.path) as c:
        c.execute("UPDATE pending_autofixes SET timeout_at = '2000-01-01 00:00:00'")
    await poll_pending_autofixes(ctx)
    assert "Check the Plex library" in _texts(ctx)[-1]


async def test_a_timeout_before_the_download_lands_keeps_the_old_wording(
        fresh_store):
    await _enqueue(fresh_store)
    ctx = _ctx(fresh_store, _plex(OLD))
    ctx.bot_data["radarr"].movie_has_file.return_value = False
    import sqlite3
    with sqlite3.connect(fresh_store.path) as c:
        c.execute("UPDATE pending_autofixes SET timeout_at = '2000-01-01 00:00:00'")
    await poll_pending_autofixes(ctx)
    assert "No new file was imported" in _texts(ctx)[0]


async def test_the_scan_is_not_asked_before_the_download_lands(fresh_store):
    await _enqueue(fresh_store)
    plex = _plex(OLD)
    ctx = _ctx(fresh_store, plex)
    ctx.bot_data["radarr"].movie_has_file.return_value = False
    await poll_pending_autofixes(ctx)
    plex.scan.assert_not_awaited()


async def test_every_tracked_episode_must_be_listed_before_completion(
        fresh_store):
    pid = await fresh_store.add_pending_autofix(
        chat_id=1, user_id=USER, media_type="tv", label="Show S01E01",
        ticket_id=7, ticket_url="u", sonarr_series_id=8, sonarr_episode_id=501,
        expected_episode_ids=[501, 502], message_id=300, plex_wait=True,
        plex_rating_key="100", plex_section="2", plex_folder="/tv/Show/S1")
    seasons = [PlexItem("101", "S1", "season", "2", [], index=1)]
    listed = [PlexItem("201", "E1", "episode", "2", ["/tv/Show/S1/a.mkv"],
                       parts=[("/tv/Show/S1/a.mkv", 10)], index=1)]
    plex = SimpleNamespace(
        get_item=AsyncMock(), scan=AsyncMock(),
        get_children=AsyncMock(side_effect=lambda k: seasons if k == "100"
                               else listed))
    ctx = _ctx(fresh_store, plex)
    sonarr = SimpleNamespace(
        episode_has_file=AsyncMock(return_value=True),
        episode_new_file=AsyncMock(side_effect=lambda i: (
            1, ("a.mkv", 10) if i == 501 else ("b.mkv", 20))),
        get_queue_progress=AsyncMock(return_value=None),
        read_fingerprint=AsyncMock(side_effect=RuntimeError("n/a")))
    ctx.bot_data["sonarr"] = sonarr
    await poll_pending_autofixes(ctx)
    assert not await _status(fresh_store, pid)       # b.mkv not listed yet
    listed.append(PlexItem("202", "E2", "episode", "2",
                           ["/tv/Show/S1/b.mkv"],
                           parts=[("/tv/Show/S1/b.mkv", 20)], index=2))
    await poll_pending_autofixes(ctx)
    assert await _status(fresh_store, pid)


# --- the enqueue sites ---------------------------------------------------------


async def test_a_reporters_auto_fix_stores_what_plex_listed_at_enqueue(
        fresh_store):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER),
                   user_data={"media": {"type": "movie", "tmdb_id": 5,
                                        "title": "Film", "year": "2020",
                                        "seerr_media_id": 10},
                              "issue_type": 1, "season": None,
                              "episode": None, "description": "no sound"})
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=77, url="http://seerr.example/issues/77"))
    ctx.bot_data["seerr"].get_issue.return_value = SimpleNamespace(
        rating_key="500")
    ctx.bot_data["allowlist"] = {USER}
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    ctx.bot_data["plex_server"] = _plex(OLD)
    result = FixResult.success("ok", steps_done=["delete", "search"],
                               poll_info={"movie_id": 555})
    upd = make_update(callback_data="x", user_id=USER)
    with patch.object(ticket_flow, "run_arr_action",
                      AsyncMock(return_value=result)):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert (kwargs["plex_wait"], kwargs["plex_rating_key"],
            kwargs["plex_section"], kwargs["plex_folder"]) == (
        True, "500", "3", MOVIE_DIR)


async def test_no_plex_connection_asks_seerr_for_nothing_and_does_not_wait():
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["plex_server"] = None
    t = await ticket_flow._read_plex_target_for(ctx, 77, "movie", None, None)
    assert t == PlexTarget()
    ctx.bot_data["seerr"].get_issue.assert_not_awaited()


async def test_an_admin_fix_stores_what_plex_listed_at_enqueue():
    from bot import tickets as tickets_mod
    from bot.tickets import apply_fix
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["plex_server"] = _plex(OLD)
    ctx.bot_data["store"].add_pending_autofix = AsyncMock(return_value=41)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Film", "2020")
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=88))
    ctx.bot_data["seerr"].get_issue.return_value = SimpleNamespace(
        id=12, status=1, media_type="movie", tmdb_id=5, problem_season=None,
        problem_episode=None, rating_key="500")
    result = FixResult(status="ok", message="deleted + search started",
                       steps_done=["delete", "search"],
                       poll_info={"movie_id": 555})
    upd = make_update(callback_data="tkfd:12", user_id=ADMIN)
    with patch.object(tickets_mod, "run_arr_action",
                      AsyncMock(return_value=result)):
        await apply_fix(upd, ctx, strategy="redownload")
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert (kwargs["plex_wait"], kwargs["plex_section"],
            kwargs["plex_folder"]) == (True, "3", MOVIE_DIR)


async def test_the_download_systems_report_the_new_file_name_of_either_slash():
    import httpx
    from radarr import RadarrClient
    from sonarr import SonarrClient

    def radarr_handler(request):
        return httpx.Response(200, json={"id": 5, "movieFile": {
            "path": "/movies/Film (2020)/Film.2020.mkv", "size": 77}})

    def sonarr_handler(request):
        if request.url.path.endswith("/episode/9"):
            return httpx.Response(200, json={
                "seasonNumber": 2, "hasFile": True, "episodeFileId": 4})
        return httpx.Response(200, json={
            "path": "D:" + chr(92) + "tv" + chr(92) + "Show" + chr(92) + "a.mkv", "size": 55})

    radarr = RadarrClient("http://radarr.test", "key")
    radarr._client = httpx.AsyncClient(
        base_url="http://radarr.test/api/v3",
        transport=httpx.MockTransport(radarr_handler))
    assert await radarr.movie_new_file(5) == ("Film.2020.mkv", 77)
    sonarr = SonarrClient("http://sonarr.test", "key")
    sonarr._client = httpx.AsyncClient(
        base_url="http://sonarr.test/api/v3",
        transport=httpx.MockTransport(sonarr_handler))
    assert await sonarr.episode_new_file(9) == (2, ("a.mkv", 55))


async def test_a_title_with_no_rating_key_does_not_wait_for_plex():
    plex = _plex(OLD)
    t = await read_plex_target(plex, rating_key=None, media_type="movie",
                               season=None, episode=None)
    assert t == PlexTarget()
    plex.get_item.assert_not_awaited()


async def _movie_wait(fresh_store, listed: PlexItem):
    pid = await _enqueue(fresh_store)
    plex = _plex()
    plex.get_item.return_value = listed
    ctx = _ctx(fresh_store, plex)
    await poll_pending_autofixes(ctx)
    return pid, ctx


async def test_the_same_name_with_the_old_size_keeps_waiting(fresh_store):
    pid, ctx = await _movie_wait(fresh_store, _movie(NEW, size=OLD_SIZE))
    assert not await _status(fresh_store, pid)
    assert not _texts(ctx)


async def test_the_same_name_with_the_new_size_completes(fresh_store):
    pid, ctx = await _movie_wait(fresh_store, _movie(NEW, size=NEW_SIZE))
    assert await _status(fresh_store, pid)
    assert any("Did this resolve" in t for t in _texts(ctx))


async def test_a_different_name_with_the_new_size_keeps_waiting(fresh_store):
    pid, ctx = await _movie_wait(fresh_store, _movie(OLD, size=NEW_SIZE))
    assert not await _status(fresh_store, pid)
    assert not _texts(ctx)


async def test_a_plex_part_with_no_size_never_matches(fresh_store):
    item = _movie(NEW)
    item.parts = [(f, None) for f, _ in item.parts]
    pid, _ = await _movie_wait(fresh_store, item)
    assert not await _status(fresh_store, pid)


async def test_plex_part_sizes_are_read_from_the_media_part():
    from plex_server import _parse_item
    item = _parse_item({"ratingKey": "1", "Media": [{"Part": [
        {"file": "/a/b.mkv", "size": 5}, {"file": "/a/c.mkv"}]}]}, None)
    assert item.parts == [("/a/b.mkv", 5), ("/a/c.mkv", None)]
