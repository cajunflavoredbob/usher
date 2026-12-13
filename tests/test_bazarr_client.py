"""Wire-level tests for BazarrClient and the Test's warnings, with httpx's mock
transport. Response shapes follow Bazarr's source (commit bfe4593)."""
import httpx
import pytest

from bazarr import BazarrClient, collect_warnings, failure_text
from http_util import PermanentAPIError, TransientAPIError

BASE = "http://bazarr.test"
KEY = "bz-key-123"


def _client(routes, seen=None):
    """routes maps a path ("/api/system/status") to a JSON body or a callable
    taking the request and returning an httpx.Response. The mock transport is
    wired under the client's own headers, so the header test sees what the
    client really sends."""
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        route = routes.get(request.url.path)
        if route is None:
            return httpx.Response(404, json={"message": "unexpected"})
        if callable(route):
            return route(request)
        return httpx.Response(200, json=route)

    client = BazarrClient(BASE, KEY)
    client._client = httpx.AsyncClient(
        base_url=f"{BASE}/api", headers=client._client.headers,
        transport=httpx.MockTransport(handler))
    return client


def _healthy(**over):
    routes = {
        "/api/system/status": {"data": {"bazarr_version": "1.6.2"}},
        "/api/system/health": {"data": []},
        "/api/system/languages/profiles": [
            {"profileId": 1, "name": "English", "items": [{"language": "en"}]}],
        "/api/providers": {"data": [
            {"name": "opensubtitlescom", "status": "Good", "retry": "-"}]},
        "/api/series": lambda r: _library(
            [{"sonarrSeriesId": 1, "profileId": 1}])(r),
        "/api/movies": lambda r: _library(
            [{"radarrId": 1, "profileId": 1}])(r),
        "/api/system/settings": {
            "general": {"use_plex": True},
            "plex": {"update_movie_library": True,
                     "update_series_library": True}},
    }
    routes.update(over)
    return routes


async def test_the_api_key_goes_in_the_x_api_key_header_and_ping_returns_the_version():
    seen = []
    client = _client(_healthy(), seen)
    assert await client.ping() == "1.6.2"
    await client.close()
    assert seen[0].url.path == "/api/system/status"
    assert seen[0].headers["X-API-KEY"] == KEY
    assert KEY not in str(seen[0].url)


async def test_a_status_body_with_no_data_object_is_an_error():
    client = _client({"/api/system/status": {"oops": 1}})
    with pytest.raises(PermanentAPIError):
        await client.ping()
    await client.close()


async def test_a_rejected_key_raises_a_permanent_401_and_the_test_says_so():
    client = _client({"/api/system/status":
                      lambda r: httpx.Response(401, text="<html>no</html>")})
    with pytest.raises(PermanentAPIError) as e:
        await client.ping()
    assert e.value.status_code == 401
    assert "rejected the API key" in failure_text(e.value)
    await client.close()


def test_a_server_error_reads_as_the_shared_not_responding_line():
    exc = TransientAPIError("boom", status_code=503, service="Bazarr")
    assert "isn't responding" in failure_text(exc)


async def test_a_server_that_ignores_paging_is_not_counted_many_times(monkeypatch):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    rows = [{"profileId": None}, {"profileId": 3}]
    client = _client({"/api/series": {"data": rows, "total": 2}}, seen)
    assert await client.count_titles_without_profile("series") == (1, 2)
    assert len([r for r in seen if "start" in r.url.params]) == 2
    await client.close()


def _library(rows, honours_filter=True, send_total=True):
    """A /series or /movies route over `rows`. It honours length and, when
    asked, profileid=none and the response `total`; otherwise it behaves like
    a Bazarr older than 1.6.1, which hands back the whole list."""
    def route(request):
        params = request.url.params
        picked = rows
        if honours_filter and params.get("profileid") == "none":
            picked = [r for r in rows if r["profileId"] is None]
        start = int(params.get("start", 0))
        length = int(params.get("length", len(picked)))
        body = {"data": picked[start:start + length]}
        if send_total:
            body["total"] = len(picked)
        return httpx.Response(200, json=body)
    return route


def _titles(without, with_profile):
    return ([{"profileId": None}] * without
            + [{"profileId": 1}] * with_profile)


def _bazarr(version, series=(), movies=(), **library):
    """A Bazarr of `version`: it reports it on /system/status and lists the
    given titles. From 1.6.1 (1.6.x, 1.7 and 2.0 in these tests) it honours
    profileid=none; an older one hands back the whole list whatever the
    filter."""
    new = version.lstrip("v")[:3] in ("1.6", "1.7", "2.0") and (
        version.lstrip("v")[:5] != "1.6.0")
    library.setdefault("honours_filter", new)
    return {"/api/system/status": {"data": {"bazarr_version": version}},
            "/api/series": _library(list(series), **library),
            "/api/movies": _library(list(movies), **library)}


def _paths(seen, path):
    return [r for r in seen if r.url.path == path]


async def test_a_new_bazarr_counts_titles_with_two_small_requests():
    seen = []
    client = _client(_bazarr("1.6.2", _titles(3, 4), _titles(0, 6)), seen)
    assert await client.count_titles_without_profile("series") == (3, 7)
    assert await client.count_titles_without_profile("movies") == (0, 6)
    await client.close()
    series = _paths(seen, "/api/series")
    assert sorted((r.url.params.get("profileid") or "", r.url.params["length"])
                  for r in series) == [("", "1"), ("none", "1")]
    assert all("start" not in r.url.params for r in series)
    assert len(_paths(seen, "/api/movies")) == 2


async def test_a_new_bazarr_where_every_title_has_no_profile_is_counted_without_paging():
    seen = []
    client = _client(_bazarr("1.6.2", _titles(3, 0)), seen)
    assert await client.count_titles_without_profile("series") == (3, 3)
    await client.close()
    assert len(_paths(seen, "/api/series")) == 2
    assert all("start" not in r.url.params for r in seen)


@pytest.mark.parametrize("version", ["1.6.1", "v1.6.2", "1.6.3-beta.54",
                                     "1.7.0", "2.0.0"])
async def test_a_version_of_1_6_1_or_later_is_counted_without_paging(version):
    seen = []
    client = _client(_bazarr(version, _titles(1, 2)), seen)
    assert await client.count_titles_without_profile("series") == (1, 3)
    await client.close()
    assert all("start" not in r.url.params for r in seen)


async def test_an_old_bazarr_is_counted_by_paging(monkeypatch):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    client = _client(_bazarr("1.6.0", _titles(2, 3)), seen)
    assert await client.count_titles_without_profile("series") == (2, 5)
    await client.close()
    series = _paths(seen, "/api/series")
    assert [r.url.params["start"] for r in series] == ["0", "2", "4"]
    assert all("profileid" not in r.url.params for r in series)


@pytest.mark.parametrize("version", ["?", "unknown", "", "1.6", "1.x.2"])
async def test_a_version_that_cannot_be_read_is_counted_by_paging(
        monkeypatch, version):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    client = _client(_bazarr(version, _titles(2, 3)), seen)
    assert await client.count_titles_without_profile("series") == (2, 5)
    await client.close()
    assert [r.url.params["start"] for r in _paths(seen, "/api/series")] == [
        "0", "2", "4"]


async def test_a_status_read_that_fails_is_counted_by_paging(monkeypatch):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    routes = _bazarr("1.6.2", _titles(2, 3))
    routes["/api/system/status"] = lambda r: httpx.Response(400, text="bad")
    client = _client(routes, seen)
    assert await client.count_titles_without_profile("series") == (2, 5)
    await client.close()
    assert [r.url.params["start"] for r in _paths(seen, "/api/series")] == [
        "0", "2", "4"]


async def test_series_and_movies_share_one_version_read():
    import asyncio
    seen = []
    client = _client(_bazarr("1.6.2", _titles(1, 1), _titles(2, 2)), seen)
    series, movies = await asyncio.gather(
        client.count_titles_without_profile("series"),
        client.count_titles_without_profile("movies"))
    assert (series, movies) == ((1, 2), (2, 4))
    assert await client.count_titles_without_profile("series") == (1, 2)
    await client.close()
    assert len(_paths(seen, "/api/system/status")) == 1


async def test_a_new_bazarr_that_sends_no_total_is_counted_by_paging(monkeypatch):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    client = _client(_bazarr("1.6.2", _titles(2, 3), send_total=False), seen)
    assert await client.count_titles_without_profile("series") == (2, 5)
    await client.close()
    assert [r.url.params["start"] for r in seen if "start" in r.url.params
            ] == ["0", "2", "4"]


@pytest.mark.parametrize("missing", ["whole", "filtered"])
async def test_a_new_bazarr_that_leaves_out_one_total_is_counted_by_paging(
        monkeypatch, missing):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    routes = _bazarr("1.6.2", _titles(2, 3))
    full = routes["/api/series"]

    def route(request):
        response = full(request)
        filtered = request.url.params.get("profileid") == "none"
        small = request.url.params.get("length") == "1"
        if small and filtered == (missing == "filtered"):
            return httpx.Response(200, json={"data": []})
        return response

    routes["/api/series"] = route
    client = _client(routes, seen)
    assert await client.count_titles_without_profile("series") == (2, 5)
    await client.close()
    assert [r.url.params["start"] for r in seen if "start" in r.url.params
            ] == ["0", "2", "4"]


async def test_a_new_bazarr_with_no_titles_counts_zero_of_zero():
    seen = []
    client = _client(_bazarr("1.6.2"), seen)
    assert await client.count_titles_without_profile("series") == (0, 0)
    await client.close()
    assert len(_paths(seen, "/api/series")) == 2


async def test_counting_an_unknown_kind_is_refused_on_a_new_bazarr():
    client = _client(_bazarr("1.6.2"))
    with pytest.raises(ValueError):
        await client.count_titles_without_profile("shows")
    await client.close()


async def test_listing_titles_without_a_profile_asks_for_the_filter():
    seen = []
    rows = [{"sonarrSeriesId": i, "profileId": None} for i in (5, 6)]
    rows += [{"sonarrSeriesId": 9, "profileId": 1}]
    client = _client({"/api/series": _library(rows)}, seen)
    assert await client.list_titles_without_profile("series") == [5, 6]
    await client.close()
    assert seen[0].url.params["profileid"] == "none"


async def test_listing_still_drops_rows_with_a_profile_from_an_old_bazarr():
    rows = [{"radarrId": 5, "profileId": None},
            {"radarrId": 9, "profileId": 1}]
    client = _client({"/api/movies": _library(rows, honours_filter=False)})
    assert await client.list_titles_without_profile("movies") == [5]
    await client.close()


async def test_plex_switches_are_read_only_from_settings():
    seen = []
    client = _client(_healthy(**{"/api/system/settings": {
        "general": {"use_plex": True},
        "plex": {"update_movie_library": True,
                 "update_series_library": False}}}), seen)
    assert await client.get_plex_refresh() == {
        "use_plex": True, "update_movies": True, "update_series": False}
    assert [r.method for r in seen] == ["GET"]
    await client.close()


# --- the warnings the Test lists --------------------------------------------

async def test_nothing_missing_means_no_warnings():
    client = _client(_healthy())
    assert await collect_warnings(client) == []
    await client.close()


async def test_every_missing_piece_is_a_warning():
    client = _client(_healthy(**{
        "/api/system/health": {"data": [
            {"object": "/tv", "issue": "Path does not exist"}]},
        "/api/system/languages/profiles": [],
        "/api/providers": {"data": [
            {"name": "podnapisi", "status": "TooManyRequests",
             "retry": "in 3 hours"},
            {"name": "opensubtitlescom", "status": "Good", "retry": "-"}]},
        "/api/series": _library([{"profileId": None}, {"profileId": 1},
                                 {"profileId": None}]),
        "/api/movies": _library([{"profileId": None}]),
        "/api/system/settings": {
            "general": {"use_plex": True},
            "plex": {"update_movie_library": False,
                     "update_series_library": False}},
    }))
    text = " | ".join(await collect_warnings(client))
    await client.close()
    assert "Bazarr health: /tv: Path does not exist" in text
    assert "no language profiles" in text
    assert "No language profile on 2 of 3 shows." in text
    assert "No language profile on 1 of 1 movies." in text
    assert "Provider podnapisi is throttled (TooManyRequests, retry in 3 hours)" in text
    assert "opensubtitlescom" not in text
    assert "Plex library refresh is off for movies and shows" in text


async def test_no_providers_on_is_a_warning():
    client = _client(_healthy(**{"/api/providers": {"data": []}}))
    assert any("No subtitle providers" in w
               for w in await collect_warnings(client))
    await client.close()


async def test_plex_off_is_a_warning():
    client = _client(_healthy(**{"/api/system/settings": {
        "general": {"use_plex": False}, "plex": {}}}))
    assert any("Plex connection is off" in w
               for w in await collect_warnings(client))
    await client.close()


async def test_a_read_that_fails_is_a_warning_not_an_error():
    client = _client(_healthy(**{
        "/api/providers": lambda r: httpx.Response(400, text="bad")}))
    assert await collect_warnings(client) == [
        "Could not read Bazarr's providers."]
    await client.close()


async def test_a_read_slower_than_its_deadline_warns_alone_while_the_rest_report():
    import asyncio

    client = _client(_healthy(**{
        "/api/providers": {"data": []},
        "/api/movies": _library([{"profileId": 1}])}))
    real = client.count_titles_without_profile

    async def count(kind):
        if kind == "movies":
            await asyncio.sleep(5)
        return await real(kind)

    client.count_titles_without_profile = count
    warnings = await collect_warnings(client, None, read_deadline_s=0.2)
    await client.close()
    assert warnings == ["Could not read Bazarr's movies list in time.",
                        "No subtitle providers are on in Bazarr."]


async def test_a_read_that_times_out_on_its_own_is_not_called_late():
    client = _client(_healthy())

    async def times_out(*a, **k):
        raise TimeoutError("its own")

    client.get_providers = times_out
    warnings = await collect_warnings(client, None, read_deadline_s=5)
    await client.close()
    assert warnings == ["Could not read Bazarr's providers."]


async def test_every_read_has_its_own_wait_so_one_slow_read_names_only_itself():
    import asyncio
    client = _client(_healthy())

    async def hang(*a, **k):
        await asyncio.sleep(5)

    client.get_health = hang
    client.get_plex_refresh = hang
    warnings = await collect_warnings(client, None, read_deadline_s=0.2)
    await client.close()
    assert warnings == ["Could not read Bazarr's health in time.",
                        "Could not read Bazarr's settings in time."]


# Subtitle reads and the search start

def _episode_row(eid, **over):
    row = {"sonarrEpisodeId": eid, "sonarrSeriesId": 7, "monitored": True,
           "subtitles": [
               {"code2": "en", "forced": False, "hi": False,
                "path": "/tv/a.en.srt", "id": 4},
               {"code2": "es", "forced": False, "hi": True, "path": None},
               {"code2": "fr", "forced": True, "hi": False,
                "path": "/tv/a.fr.forced.srt"}],
           "missing_subtitles": [{"code2": "de", "forced": False,
                                  "hi": False}]}
    row.update(over)
    return row


async def test_episode_subtitles_are_read_with_language_flags_path_and_missing():
    seen = []
    client = _client({"/api/episodes": {"data": [_episode_row(11)]}}, seen)
    rows = await client.get_episode_subtitles([11, 12])
    assert [str(r.url) for r in seen] == [
        "http://bazarr.test/api/episodes?episodeid%5B%5D=11&episodeid%5B%5D=12"]
    assert [(r.item_id, r.profile_id) for r in rows] == [(11, None)]
    assert [(s.code2, s.forced, s.hi, s.path) for s in rows[0].subtitles] == [
        ("en", False, False, "/tv/a.en.srt"),
        ("es", False, True, None),
        ("fr", True, False, "/tv/a.fr.forced.srt")]
    assert [m.code2 for m in rows[0].missing] == ["de"]
    await client.close()


async def test_movie_subtitles_carry_the_profile_id_and_unknown_titles_are_left_out():
    seen = []
    client = _client({"/api/movies": {"data": [
        {"radarrId": 5, "profileId": 2, "subtitles": [], "missing_subtitles": []},
        {"radarrId": 99, "profileId": 1, "subtitles": []}]}}, seen)
    rows = await client.get_movie_subtitles([5, 6])
    assert [(r.item_id, r.profile_id) for r in rows] == [(5, 2)]
    assert "radarrid%5B%5D=5&radarrid%5B%5D=6" in str(seen[0].url)
    await client.close()


async def test_no_ids_means_no_call():
    seen = []
    client = _client({}, seen)
    assert await client.get_episode_subtitles([]) == []
    assert await client.get_movie_subtitles([]) == []
    assert seen == []
    await client.close()


async def test_a_series_profile_is_read_and_null_means_none():
    client = _client({"/api/series": {"data": [
        {"sonarrSeriesId": 7, "profileId": None}], "total": 1}})
    assert await client.get_series_profile(7) == (True, None)
    assert await client.get_series_profile(8) == (False, None)
    client2 = _client({"/api/series": {"data": [
        {"sonarrSeriesId": 7, "profileId": 3}], "total": 1}})
    assert await client2.get_series_profile(7) == (True, 3)
    await client.close()
    await client2.close()


def _search_routes(profile, patch_seen):
    def patch(request):
        patch_seen.append(request)
        return httpx.Response(204)
    return {"/api/series": {"data": [
                {"sonarrSeriesId": 7, "profileId": profile}]},
            "/api/movies": {"data": [
                {"radarrId": 5, "profileId": profile}]},
            "/api/episodes/subtitles": patch,
            "/api/movies/subtitles": patch}


async def test_an_episode_search_sends_the_named_params_as_true_false_strings_and_takes_a_204():
    patches = []
    client = _client(_search_routes(1, patches))
    assert await client.start_episode_search(7, 11, "fr") is None
    assert len(patches) == 1
    assert patches[0].method == "PATCH"
    assert dict(patches[0].url.params) == {
        "seriesid": "7", "episodeid": "11", "language": "fr",
        "forced": "false", "hi": "false"}
    await client.close()


async def test_a_movie_search_sends_the_named_params_and_takes_a_204():
    patches = []
    client = _client(_search_routes(1, patches))
    await client.start_movie_search(5, "es")
    assert dict(patches[0].url.params) == {
        "radarrid": "5", "language": "es", "forced": "false", "hi": "false"}
    await client.close()


async def test_a_series_with_no_profile_is_refused_before_any_search_call():
    from bazarr import TitleNotSearchableError
    patches = []
    client = _client(_search_routes(None, patches))
    with pytest.raises(TitleNotSearchableError):
        await client.start_episode_search(7, 11, "fr")
    with pytest.raises(TitleNotSearchableError):
        await client.start_movie_search(5, "fr")
    assert patches == []
    await client.close()


async def test_a_title_unknown_to_bazarr_is_refused_before_any_search_call():
    from bazarr import TitleNotSearchableError
    patches = []
    client = _client(_search_routes(1, patches))
    with pytest.raises(TitleNotSearchableError):
        await client.start_episode_search(8, 11, "fr")
    assert patches == []
    await client.close()


async def test_a_search_that_fails_raises_instead_of_claiming_it_started():
    routes = _search_routes(1, [])
    routes["/api/episodes/subtitles"] = lambda r: httpx.Response(
        409, json={"message": "path"})
    client = _client(routes)
    with pytest.raises(PermanentAPIError):
        await client.start_episode_search(7, 11, "fr")
    await client.close()


async def test_a_given_profile_id_saves_the_second_read_and_none_is_still_refused():
    from bazarr import TitleNotSearchableError
    patches = []
    routes = _search_routes(None, patches)
    client = _client(routes)
    # The routes would say "no profile"; a caller-supplied id skips the read.
    await client.start_episode_search(7, 11, "fr", profile_id=1)
    await client.start_movie_search(5, "fr", profile_id=1)
    assert len(patches) == 2
    with pytest.raises(TitleNotSearchableError) as caught:
        await client.start_episode_search(7, 11, "fr")
    assert caught.value.reason == TitleNotSearchableError.NO_PROFILE
    with pytest.raises(TitleNotSearchableError) as caught:
        await client.start_episode_search(8, 11, "fr")
    assert caught.value.reason == TitleNotSearchableError.UNKNOWN
    assert len(patches) == 2
    await client.close()


# --- the fix calls of #100: history, blacklist, delete, sync ------------------


def _capture(seen, status=200):
    def route(request):
        seen.append(request)
        return httpx.Response(status)
    return route


async def test_an_episode_blacklist_posts_the_six_named_params():
    seen = []
    client = _client({"/api/episodes/blacklist": _capture(seen)})
    await client.blacklist_episode_subtitle(
        7, 11, "opensubtitlescom", "sub-9", "en", "/tv/a.en.srt")
    assert len(seen) == 1 and seen[0].method == "POST"
    assert dict(seen[0].url.params) == {
        "seriesid": "7", "episodeid": "11", "provider": "opensubtitlescom",
        "subs_id": "sub-9", "language": "en", "subtitles_path": "/tv/a.en.srt"}
    await client.close()


async def test_a_movie_blacklist_posts_radarrid_and_the_four_other_params():
    seen = []
    client = _client({"/api/movies/blacklist": _capture(seen)})
    await client.blacklist_movie_subtitle(
        5, "opensubtitlescom", "sub-9", "en", "/m/a.en.srt")
    assert seen[0].method == "POST"
    assert dict(seen[0].url.params) == {
        "radarrid": "5", "provider": "opensubtitlescom", "subs_id": "sub-9",
        "language": "en", "subtitles_path": "/m/a.en.srt"}
    await client.close()


async def test_the_blacklist_is_not_resent_after_an_answer_that_was_lost():
    from http_util import AmbiguousWriteError
    seen = []

    def route(request):
        seen.append(request)
        raise httpx.ReadTimeout("slow", request=request)
    client = _client({"/api/movies/blacklist": route})
    with pytest.raises(AmbiguousWriteError):
        await client.blacklist_movie_subtitle(5, "p", "s", "en", "/m/a.srt")
    assert len(seen) == 1
    await client.close()


async def test_a_subtitle_delete_names_the_file_and_sends_true_false_strings():
    ep, mv = [], []
    client = _client({"/api/episodes/subtitles": _capture(ep, 204),
                      "/api/movies/subtitles": _capture(mv, 204)})
    await client.delete_episode_subtitle(7, 11, "en", False, True, "/tv/a.srt")
    await client.delete_movie_subtitle(5, "fr", False, False, "/m/a.srt")
    assert ep[0].method == "DELETE" and mv[0].method == "DELETE"
    assert dict(ep[0].url.params) == {
        "seriesid": "7", "episodeid": "11", "language": "en",
        "forced": "false", "hi": "true", "path": "/tv/a.srt"}
    assert dict(mv[0].url.params) == {
        "radarrid": "5", "language": "fr", "forced": "false", "hi": "false",
        "path": "/m/a.srt"}
    await client.close()


async def test_a_subtitle_delete_is_not_resent_after_an_answer_that_was_lost():
    from http_util import AmbiguousWriteError
    seen = []

    def route(request):
        seen.append(request)
        raise httpx.ReadTimeout("slow", request=request)
    client = _client({"/api/movies/subtitles": route})
    with pytest.raises(AmbiguousWriteError):
        await client.delete_movie_subtitle(5, "en", False, False, "/m/a.srt")
    assert len(seen) == 1
    await client.close()


async def test_a_sync_patches_subtitles_with_action_type_id_language_and_the_path():
    seen = []
    client = _client({"/api/subtitles": _capture(seen, 204)})
    await client.start_subtitle_sync("episode", 11, "en", "/tv/a.en.srt")
    await client.start_subtitle_sync("movie", 5, "fr", "/m/a.fr.srt", hi=True)
    assert [r.method for r in seen] == ["PATCH", "PATCH"]
    assert dict(seen[0].url.params) == {
        "action": "sync", "type": "episode", "id": "11", "language": "en",
        "path": "/tv/a.en.srt", "forced": "False", "hi": "False"}
    assert dict(seen[1].url.params) == {
        "action": "sync", "type": "movie", "id": "5", "language": "fr",
        "path": "/m/a.fr.srt", "forced": "False", "hi": "True"}
    await client.close()


async def test_a_sync_for_an_unknown_title_kind_is_refused_before_any_call():
    seen = []
    client = _client({"/api/subtitles": _capture(seen, 204)})
    with pytest.raises(ValueError):
        await client.start_subtitle_sync("season", 1, "en", "/a.srt")
    assert seen == []
    await client.close()


async def test_a_history_read_keeps_only_the_titles_own_rows_and_reads_their_fields():
    seen = []

    def ep(request):
        seen.append(request)
        return httpx.Response(200, json={"total": 3, "data": [
            {"action": 1, "sonarrEpisodeId": 11, "provider": "p1",
             "subs_id": "s1", "subtitles_path": "/tv/a.en.srt",
             "language": {"code2": "en", "forced": False, "hi": True}},
            {"action": 5, "sonarrEpisodeId": 11, "provider": None,
             "subs_id": None, "subtitles_path": "/tv/a.en.srt",
             "language": {"code2": "en", "forced": False, "hi": False}},
            {"action": 1, "sonarrEpisodeId": 12, "provider": "p",
             "subs_id": "x", "subtitles_path": "/tv/b.srt",
             "language": {"code2": "en"}},
            {"action": 1, "sonarrEpisodeId": 11, "language": None}]})
    client = _client({"/api/episodes/history": ep})
    rows = await client.get_episode_history(11)
    assert dict(seen[0].url.params) == {"episodeid": "11"}
    assert [(r.action, r.code2, r.hi, r.provider, r.subs_id,
             r.subtitles_path) for r in rows] == [
        (1, "en", True, "p1", "s1", "/tv/a.en.srt"),
        (5, "en", False, None, None, "/tv/a.en.srt")]
    await client.close()


async def test_a_movie_history_read_filters_on_radarrid():
    seen = []

    def mv(request):
        seen.append(request)
        return httpx.Response(200, json={"total": 1, "data": [
            {"action": 5, "radarrId": 5,
             "language": {"code2": "fr", "forced": False, "hi": False}},
            {"action": 5, "radarrId": 6,
             "language": {"code2": "fr", "forced": False, "hi": False}}]})
    client = _client({"/api/movies/history": mv})
    rows = await client.get_movie_history(5)
    assert dict(seen[0].url.params) == {"radarrid": "5"}
    assert len(rows) == 1
    await client.close()


async def test_a_subtitles_read_carries_each_ones_size_and_row_id():
    client = _client({"/api/movies": {"data": [
        {"radarrId": 5, "profileId": 1, "subtitles": [
            {"code2": "en", "path": "/m/a.srt", "forced": False, "hi": False,
             "file_size": 123, "id": 9}]}]}})
    (row,) = await client.get_movie_subtitles([5])
    info = row.subtitles[0]
    assert (info.path, info.file_size, info.sub_id) == ("/m/a.srt", 123, 9)
    await client.close()


async def test_enabling_languages_posts_only_the_enabled_languages_field():
    seen = []
    client = _client({"/api/system/settings": _capture(seen, 204)})
    await client.set_enabled_languages(["en", "fr"])
    assert [(r.method, r.url.path) for r in seen] == [
        ("POST", "/api/system/settings")]
    body = seen[0].content.decode()
    assert body == "languages-enabled=en&languages-enabled=fr"
    assert dict(seen[0].url.params) == {}
    await client.close()


async def test_an_empty_enabled_list_is_refused_before_any_call():
    seen = []
    client = _client({"/api/system/settings": _capture(seen, 204)})
    with pytest.raises(ValueError):
        await client.set_enabled_languages([])
    assert seen == []
    await client.close()


async def test_a_refused_settings_write_raises_with_the_status():
    client = _client({"/api/system/settings":
                      lambda request: httpx.Response(406, text="bad")})
    with pytest.raises(PermanentAPIError) as exc:
        await client.set_enabled_languages(["en"])
    assert exc.value.status_code == 406
    await client.close()
