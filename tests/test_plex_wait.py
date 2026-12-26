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
        episodes_new_files=AsyncMock(return_value={
            501: (1, ("a.mkv", 10)), 502: (1, ("b.mkv", 20))}),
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


# --- a whole season or a whole show ---------------------------------------------

SHOW_DIR = "/tv/Show (2020)"


def _show(*, locations=(SHOW_DIR,)):
    return PlexItem("100", "Show", "show", "2", [], locations=list(locations))


def _ep(rk, idx, folder, name, size=10):
    path = f"{folder}/{name}"
    return PlexItem(rk, name, "episode", "2", [path], parts=[(path, size)],
                    index=idx)


def _tv_plex(seasons: dict, *, show=None):
    """A Plex whose show lists `seasons` ({season number: [episodes]})."""
    show = show or _show()
    items = [PlexItem(f"10{n}", f"S{n}", "season", "2", [], index=n)
             for n in seasons]
    by_key = {f"10{n}": eps for n, eps in seasons.items()}
    return SimpleNamespace(
        get_item=AsyncMock(return_value=show), scan=AsyncMock(),
        get_children=AsyncMock(side_effect=lambda k: items if k == "100"
                               else by_key.get(k, [])))


async def _read(plex, **kw):
    kw.setdefault("episode", None)
    return await read_plex_target(plex, rating_key="100", media_type="tv",
                                  whole=True, **kw)


async def test_a_whole_seasons_target_is_the_folder_all_its_files_share():
    f1 = f"{SHOW_DIR}/Season 01"
    plex = _tv_plex({1: [_ep("201", 1, f1, "a.mkv"), _ep("202", 2, f1, "b.mkv")],
                     2: [_ep("203", 1, f"{SHOW_DIR}/Season 02", "c.mkv")]})
    t = await _read(plex, season=1)
    assert (t.wait, t.rating_key, t.section, t.folder) == (True, "100", "2", f1)


async def test_a_whole_season_whose_files_sit_in_two_folders_scans_the_show_folder():
    plex = _tv_plex({1: [_ep("201", 1, f"{SHOW_DIR}/Season 01", "a.mkv"),
                         _ep("202", 2, f"{SHOW_DIR}/Season 01 extra", "b.mkv")]})
    assert (await _read(plex, season=1)).folder == SHOW_DIR


async def test_a_whole_season_plex_does_not_list_scans_the_show_folder():
    plex = _tv_plex({2: [_ep("203", 1, f"{SHOW_DIR}/Season 02", "c.mkv")]})
    assert (await _read(plex, season=1)).folder == SHOW_DIR


async def test_a_whole_season_with_no_show_folder_to_fall_back_on_scans_the_section():
    plex = _tv_plex({}, show=_show(locations=()))
    t = await _read(plex, season=1)
    assert (t.wait, t.section, t.folder) == (True, "2", "")


async def test_a_whole_shows_target_is_the_folder_plex_names_for_the_show():
    plex = _tv_plex({1: [_ep("201", 1, f"{SHOW_DIR}/Season 01", "a.mkv")],
                     0: [_ep("202", 1, f"{SHOW_DIR}/Specials", "s.mkv")]})
    for season in (0, None):
        t = await _read(plex, season=season)
        assert (t.wait, t.section, t.folder) == (True, "2", SHOW_DIR)


async def test_a_whole_show_with_files_flat_in_its_folder_never_scans_the_library_root():
    plex = _tv_plex({1: [_ep("201", 1, SHOW_DIR, "a.mkv")]})
    assert (await _read(plex, season=None)).folder == SHOW_DIR


async def test_a_whole_show_with_no_or_several_folders_scans_the_section():
    for locations in ((), ("/tv/a/Show", "/tv2/Show")):
        plex = _tv_plex({1: [_ep("201", 1, f"{SHOW_DIR}/Season 01", "a.mkv")]},
                        show=_show(locations=locations))
        t = await _read(plex, season=None)
        assert (t.wait, t.section, t.folder) == (True, "2", "")


async def test_a_whole_show_with_windows_paths_keeps_the_path_as_plex_gave_it():
    win = r"D:\TV\Show (2020)"
    plex = _tv_plex({}, show=_show(locations=(win,)))
    assert (await _read(plex, season=None)).folder == win


async def test_a_plex_error_while_reading_a_whole_scope_keeps_the_wait():
    plex = _tv_plex({})
    plex.get_children.side_effect = TransientAPIError("down")
    t = await _read(plex, season=1)
    assert (t.wait, t.section) == (True, "2")
    plex.get_item.side_effect = TransientAPIError("down")
    t = await _read(plex, season=None)
    assert t.wait and t.section == "" and t.folder == ""


def _whole_fix_ctx(plex, season):
    """The context for confirming an Admin's whole-scope Fix of one episode
    (id 101) of a show Plex knows as "100": `season` is the issue's
    problem_season (None or 0 gives a scope with no season; a season 0
    Ticket here is Seerr's whole show: its report read with no Specials
    mark, made after Usher began recording Specials Tickets)."""
    from seerr import IssueListItem
    from sonarr import FixScope, SonarrEpisode, SonarrSeries
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=42, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=7, media_type="tv", problem_season=season,
        problem_episode=None, created_by="someone", specials_marked=False)
    ctx.bot_data["seerr"].get_issue.return_value.rating_key = "100"
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 42)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2020")
    ctx.bot_data["plex_server"] = plex
    scope = FixScope(series=SonarrSeries(id=8, title="Show"),
                     season=season or None,
                     episodes=[SonarrEpisode(101, 1, 1, "E", True, 900)])
    sonarr = ctx.bot_data["sonarr"]
    sonarr.read_scope.return_value = (scope, None)
    sonarr.auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101]})
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))
    ctx.bot_data["store"].add_pending_autofix = AsyncMock(return_value=41)
    ctx.bot_data["store"].is_specials_ticket = AsyncMock(return_value=False)
    ctx.bot_data["store"].specials_known_since = AsyncMock(
        return_value="2026-01-01 00:00:00")
    return ctx, sonarr


async def test_a_whole_scope_fix_stores_the_plex_target_read_before_the_delete():
    from bot.callback_prefixes import TK_FIX_CONFIRM
    from bot.tickets import tk_fix_confirm
    order = []
    f1 = f"{SHOW_DIR}/Season 01"
    for season, folder in ((1, f1), (0, SHOW_DIR), (None, SHOW_DIR)):
        order.clear()
        plex = _tv_plex({1: [_ep("201", 1, f1, "a.mkv")]})
        plex.get_item.side_effect = lambda k: order.append("read") or _show()
        ctx, sonarr = _whole_fix_ctx(plex, season)
        sonarr.auto_fix_scope.side_effect = lambda *a: order.append("fix") or (
            FixResult.success("done", ["delete", "search"], poll_info={
                "series_id": 8, "episode_id": 101, "episode_ids": [101]}))
        upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:1",
                          user_id=ADMIN)
        await tk_fix_confirm(upd, ctx)
        kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
        assert (kwargs["plex_wait"], kwargs["plex_rating_key"],
                kwargs["plex_section"], kwargs["plex_folder"]) == (
            True, "100", "2", folder), season
        assert order[0] == "read" and order[-1] == "fix", order


async def test_a_whole_scope_fix_with_plex_down_still_runs_and_waits():
    from bot.callback_prefixes import TK_FIX_CONFIRM
    from bot.tickets import tk_fix_confirm
    plex = SimpleNamespace(
        get_item=AsyncMock(side_effect=TransientAPIError("down")))
    ctx, sonarr = _whole_fix_ctx(plex, 1)
    await tk_fix_confirm(make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:1",
                                     user_id=ADMIN), ctx)
    sonarr.auto_fix_scope.assert_awaited_once()
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert (kwargs["plex_wait"], kwargs["plex_section"],
            kwargs["plex_folder"]) == (True, "", "")


async def _whole_row(store, *, ids, folder, season=None):
    return await store.add_pending_autofix(
        chat_id=1, user_id=ADMIN, media_type="tv", label="Show",
        ticket_id=7, ticket_url="u", action_name="Redownload",
        sonarr_series_id=8, sonarr_episode_id=ids[0],
        expected_episode_ids=ids, sonarr_season=season or 0, message_id=300,
        plex_wait=True, plex_rating_key="100", plex_section="2",
        plex_folder=folder)


def _whole_ctx(store, plex, files):
    """`files`: {episode id: (season, file name, size)}; a Sonarr that has a
    file for each."""
    link = SimpleNamespace(telegram_id=ADMIN, seerr_id=1)
    ctx = make_ctx(admin_id=ADMIN, link=link,
                   bot_data_overrides={"store": store})
    ctx.bot_data["plex_server"] = plex
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    store.get = AsyncMock(return_value=link)     # the Admin's own Link
    seerr = ctx.bot_data["seerr"]
    seerr.get_issue = AsyncMock(
        return_value=SimpleNamespace(created_by_id=21, status=1))
    seerr.get_admin_user_id = AsyncMock(return_value=None)
    seerr.add_issue_comment = AsyncMock()
    ctx.bot_data["sonarr"] = SimpleNamespace(
        episode_has_file=AsyncMock(return_value=True),
        episode_new_file=AsyncMock(side_effect=lambda i: (
            files[i][0], (files[i][1], files[i][2]))),
        episodes_new_files=AsyncMock(side_effect=lambda series, ids: {
            i: (files[i][0], (files[i][1], files[i][2])) for i in ids}),
        get_queue_progress=AsyncMock(return_value=None),
        get_series_episodes=AsyncMock(return_value=[]),
        read_fingerprint=AsyncMock(side_effect=RuntimeError("n/a")))
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    ctx.bot.edit_message_text = AsyncMock()
    return ctx


async def test_a_whole_show_scans_once_waits_for_every_season_and_then_asks_the_reporter(
        fresh_store):
    files = {101: (1, "a.mkv", 10), 102: (1, "b.mkv", 11),
             201: (2, "c.mkv", 12), 202: (2, "d.mkv", 13)}
    s1 = [_ep("11", 1, "/tv/S1", "a.mkv", 10)]
    s2 = [_ep("21", 1, "/tv/S2", "c.mkv", 12),
          _ep("22", 2, "/tv/S2", "d.mkv", 13)]
    plex = _tv_plex({1: s1, 2: s2})
    pid = await _whole_row(fresh_store, ids=[101, 102, 201, 202],
                           folder=SHOW_DIR)
    s2.pop()                                           # season 2: d.mkv missing
    s1.append(_ep("12", 2, "/tv/S1", "b.mkv", 11))
    ctx = _whole_ctx(fresh_store, plex, files)
    await poll_pending_autofixes(ctx)
    plex.scan.assert_awaited_once_with("2", SHOW_DIR)
    assert not await _status(fresh_store, pid)         # season 2 blocks
    assert "Downloaded, waiting for Plex to add it" in _edits(ctx)[-1]
    ctx.bot_data["seerr"].add_issue_comment.assert_not_awaited()
    s2.append(_ep("22", 2, "/tv/S2", "d.mkv", 13))
    s1.pop()                                           # season 1: b.mkv missing
    await poll_pending_autofixes(ctx)
    assert not await _status(fresh_store, pid)         # season 1 blocks
    ctx.bot_data["seerr"].add_issue_comment.assert_not_awaited()
    s1.append(_ep("12", 2, "/tv/S1", "b.mkv", 11))
    await poll_pending_autofixes(ctx)
    assert await _status(fresh_store, pid)
    plex.scan.assert_awaited_once()
    ctx.bot_data["seerr"].add_issue_comment.assert_awaited_once()


async def test_a_whole_season_with_one_file_for_two_episodes_completes_on_that_one_part(
        fresh_store):
    files = {101: (1, "pack.mkv", 50), 102: (1, "pack.mkv", 50)}
    plex = _tv_plex({1: [_ep("11", 1, "/tv/S1", "pack.mkv", 50)]})
    pid = await _whole_row(fresh_store, ids=[101, 102], folder="/tv/S1",
                           season=1)
    await poll_pending_autofixes(_whole_ctx(fresh_store, plex, files))
    assert await _status(fresh_store, pid)


async def test_a_partial_whole_scope_fix_waits_only_for_the_episodes_it_re_searched(
        fresh_store):
    files = {101: (1, "a.mkv", 10), 103: (1, "c.mkv", 12)}
    plex = _tv_plex({1: [_ep("11", 1, "/tv/S1", "a.mkv", 10),
                         _ep("12", 2, "/tv/S1", "keeps-old.mkv", 99),
                         _ep("13", 3, "/tv/S1", "c.mkv", 12)]})
    pid = await _whole_row(fresh_store, ids=[101, 103], folder="/tv/S1",
                           season=1)
    await poll_pending_autofixes(_whole_ctx(fresh_store, plex, files))
    assert await _status(fresh_store, pid)


async def test_a_whole_show_check_reads_the_season_list_once_not_once_per_season(
        fresh_store):
    files = {101: (1, "a.mkv", 10), 201: (2, "c.mkv", 12),
             301: (3, "e.mkv", 14)}
    plex = _tv_plex({1: [_ep("11", 1, "/tv/S1", "a.mkv", 10)],
                     2: [_ep("21", 1, "/tv/S2", "c.mkv", 12)],
                     3: [_ep("31", 1, "/tv/S3", "e.mkv", 14)]})
    await _whole_row(fresh_store, ids=[101, 201, 301], folder=SHOW_DIR)
    await poll_pending_autofixes(_whole_ctx(fresh_store, plex, files))
    # One read of the season list plus one per season: 4, not 6.
    assert plex.get_children.await_count == 4
    assert plex.get_item.await_count == 0


async def test_a_whole_scope_wait_that_runs_out_says_plex_has_not_added_it(
        fresh_store):
    files = {101: (1, "a.mkv", 10)}
    plex = _tv_plex({1: []})
    await _whole_row(fresh_store, ids=[101], folder="/tv/S1", season=1)
    ctx = _whole_ctx(fresh_store, plex, files)
    await poll_pending_autofixes(ctx)
    import sqlite3
    with sqlite3.connect(fresh_store.path) as c:
        c.execute("UPDATE pending_autofixes SET timeout_at = '2000-01-01 00:00:00'")
    await poll_pending_autofixes(ctx)
    assert "Plex hasn't added it yet" in _edits(ctx)[-1]
    assert any("Plex hasn't added it yet" in t for t in _texts(ctx))
    ctx.bot_data["seerr"].add_issue_comment.assert_not_awaited()


# --- reading Sonarr in bulk while waiting ----------------------------------------


def _sonarr_client(handler):
    import httpx
    from sonarr import SonarrClient
    c = SonarrClient("http://sonarr.test", "key")
    c._client = httpx.AsyncClient(base_url="http://sonarr.test/api/v3",
                                  transport=httpx.MockTransport(handler))
    return c


async def test_the_bulk_read_gives_each_episodes_season_and_new_file_in_two_requests():
    import httpx
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/episode"):
            return httpx.Response(200, json=[
                {"id": 1, "seriesId": 8, "seasonNumber": 1, "hasFile": True,
                 "episodeFileId": 11},
                {"id": 2, "seriesId": 8, "seasonNumber": 2, "hasFile": True,
                 "episodeFileId": 12},
                {"id": 3, "seriesId": 8, "seasonNumber": 2, "hasFile": False},
                {"id": 4, "seriesId": 8, "seasonNumber": 2, "hasFile": True,
                 "episodeFileId": 99}])
        return httpx.Response(200, json=[
            {"id": 11, "seriesId": 8, "path": "/tv/Show/S1/a.mkv", "size": 5},
            {"id": 12, "seriesId": 8, "relativePath": "S2/b.mkv", "size": 6}])

    got = await _sonarr_client(handler).episodes_new_files(8, [1, 2, 3, 4, 5])
    assert got == {1: (1, ("a.mkv", 5)), 2: (2, ("b.mkv", 6)),
                   3: (2, None), 4: (2, None), 5: (None, None)}
    assert seen == [("/api/v3/episode", {"seriesId": "8"}),
                    ("/api/v3/episodefile", {"seriesId": "8"})]


async def test_a_sonarr_error_in_the_bulk_read_raises():
    import httpx
    from http_util import APIError

    def handler(request):
        return httpx.Response(500)

    with pytest.raises(APIError):
        await _sonarr_client(handler).episodes_new_files(8, [1, 2])


def _fix(ids, *, series_id=8):
    return SimpleNamespace(
        plex_rating_key="100", media_type="tv", sonarr_series_id=series_id,
        tracked_episode_ids=lambda: ids)


def _bulk_sonarr(result):
    return SimpleNamespace(
        episodes_new_files=AsyncMock(return_value=result),
        episode_new_file=AsyncMock(side_effect=AssertionError("per episode")))


async def test_a_multi_episode_fix_checks_sonarr_in_bulk_not_per_episode():
    from bot.plex_wait import plex_lists_new_files
    plex = _tv_plex({1: [_ep("11", 1, "/tv/S1", "a.mkv", 10),
                         _ep("12", 2, "/tv/S1", "b.mkv", 11)]})
    sonarr = _bulk_sonarr({1: (1, ("a.mkv", 10)), 2: (1, ("b.mkv", 11))})
    assert await plex_lists_new_files(plex, _fix([1, 2]), None, sonarr)
    sonarr.episodes_new_files.assert_awaited_once_with(8, [1, 2])
    sonarr.episode_new_file.assert_not_awaited()


async def test_a_multi_episode_fix_is_not_ready_while_sonarr_has_no_name_for_a_file_or_lists_no_episode():
    from bot.plex_wait import plex_lists_new_files
    plex = _tv_plex({1: [_ep("11", 1, "/tv/S1", "a.mkv", 10)]})
    for missing in ((None, None), (1, None)):
        sonarr = _bulk_sonarr({1: (1, ("a.mkv", 10)), 2: missing})
        assert not await plex_lists_new_files(plex, _fix([1, 2]), None, sonarr)


async def test_a_sonarr_error_in_the_bulk_check_raises():
    from bot.plex_wait import plex_lists_new_files
    sonarr = _bulk_sonarr({})
    sonarr.episodes_new_files.side_effect = TransientAPIError("down")
    with pytest.raises(TransientAPIError):
        await plex_lists_new_files(_tv_plex({}), _fix([1, 2]), None, sonarr)


async def test_a_one_episode_fix_and_a_row_with_no_series_keep_the_per_episode_read():
    from bot.plex_wait import plex_lists_new_files
    plex = _tv_plex({1: [_ep("11", 1, "/tv/S1", "a.mkv", 10),
                         _ep("12", 2, "/tv/S1", "b.mkv", 11)]})
    for ids, series_id in (([1], 8), ([1, 2], None)):
        sonarr = SimpleNamespace(
            episodes_new_files=AsyncMock(side_effect=AssertionError("bulk")),
            episode_new_file=AsyncMock(side_effect=lambda i: (
                1, ("a.mkv", 10) if i == 1 else ("b.mkv", 11))))
        assert await plex_lists_new_files(
            plex, _fix(ids, series_id=series_id), None, sonarr)
        assert sonarr.episode_new_file.await_count == len(ids)
