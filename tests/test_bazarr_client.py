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
        "/api/series": {"data": [{"sonarrSeriesId": 1, "profileId": 1}],
                        "total": 1},
        "/api/movies": {"data": [{"radarrId": 1, "profileId": 1}],
                        "total": 1},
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


async def test_titles_without_a_profile_are_counted_across_pages(monkeypatch):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    pages = {0: [{"profileId": None}, {"profileId": 3}],
             2: [{"profileId": None}, {"profileId": None}],
             4: [{"profileId": 1}]}
    seen = []

    def series(request):
        start = int(request.url.params["start"])
        assert request.url.params["length"] == "2"
        return httpx.Response(200, json={"data": pages[start], "total": 5})

    client = _client({"/api/series": series}, seen)
    assert await client.count_titles_without_profile("series") == (3, 5)
    assert [int(r.url.params["start"]) for r in seen] == [0, 2, 4]
    await client.close()


async def test_a_server_that_ignores_paging_is_not_counted_many_times(monkeypatch):
    import bazarr
    monkeypatch.setattr(bazarr, "_PAGE_SIZE", 2)
    seen = []
    rows = [{"profileId": None}, {"profileId": 3}]
    client = _client({"/api/series": {"data": rows, "total": 2}}, seen)
    assert await client.count_titles_without_profile("series") == (1, 2)
    assert len(seen) == 2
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
        "/api/series": {"data": [{"profileId": None}, {"profileId": 1},
                                 {"profileId": None}], "total": 3},
        "/api/movies": {"data": [{"profileId": None}], "total": 1},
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
