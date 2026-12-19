"""Wire tests for the Plex server client, against recorded-style payloads:
item by rating key, children of a show and a season, the Library list, and
the scan request with and without a folder."""
from __future__ import annotations

import httpx
import pytest

from http_util import PermanentAPIError, TransientAPIError
from plex_server import PlexServerClient

BASE = "http://192.0.2.10:32400"


def _client(handler) -> PlexServerClient:
    c = PlexServerClient(BASE, "tok-123")
    c._client = httpx.AsyncClient(
        base_url=BASE, transport=httpx.MockTransport(handler),
        headers=dict(c._client.headers))
    return c


EPISODE = {"MediaContainer": {"size": 1, "Metadata": [{
    "ratingKey": "5521", "title": "Pilot", "type": "episode",
    "librarySectionID": 2,
    "Media": [{"Part": [{"file": "/tv/Show (2020)/Season 01/S01E01.mkv"}]},
              {"Part": [{"file": "/tv/Show (2020)/Season 01/S01E01.mp4"},
                        {"size": 3}]}]}]}}


async def test_get_item_returns_section_id_and_every_part_file():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["token"] = request.headers["X-Plex-Token"]
        seen["accept"] = request.headers["Accept"]
        return httpx.Response(200, json=EPISODE)

    c = _client(handler)
    item = await c.get_item(5521)
    assert seen == {"path": "/library/metadata/5521", "token": "tok-123",
                    "accept": "application/json"}
    assert item.rating_key == "5521"
    assert item.type == "episode"
    assert item.section_id == "2"
    assert item.files == ["/tv/Show (2020)/Season 01/S01E01.mkv",
                          "/tv/Show (2020)/Season 01/S01E01.mp4"]
    await c.close()


async def test_get_item_is_none_when_the_server_has_no_such_item():
    c = _client(lambda r: httpx.Response(404))
    assert await c.get_item(1) is None
    await c.close()


async def test_get_item_raises_when_the_token_is_rejected():
    c = _client(lambda r: httpx.Response(401, text="Unauthorized"))
    with pytest.raises(PermanentAPIError) as err:
        await c.get_item(1)
    assert err.value.status_code == 401
    await c.close()


async def test_children_of_a_show_are_its_seasons():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/library/metadata/100/children"
        return httpx.Response(200, json={"MediaContainer": {
            "librarySectionID": 2, "Metadata": [
                {"ratingKey": "101", "title": "Season 1", "type": "season",
                 "index": 1},
                {"ratingKey": "102", "title": "Season 2", "type": "season",
                 "index": 2}]}})

    c = _client(handler)
    seasons = await c.get_children(100)
    assert [(s.rating_key, s.type, s.section_id) for s in seasons] == [
        ("101", "season", "2"), ("102", "season", "2")]
    assert all(s.files == [] for s in seasons)
    await c.close()


async def test_children_of_a_season_are_episodes_with_files():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/library/metadata/101/children"
        return httpx.Response(200, json={"MediaContainer": {
            "librarySectionID": 2, "Metadata": [
                {"ratingKey": "5521", "type": "episode", "title": "Pilot",
                 "Media": [{"Part": [{"file": "/tv/S/S01E01.mkv"}]}]},
                {"ratingKey": "5522", "type": "episode", "title": "Two"},
                "junk"]}})

    c = _client(handler)
    eps = await c.get_children(101)
    assert [(e.rating_key, e.files) for e in eps] == [
        ("5521", ["/tv/S/S01E01.mkv"]), ("5522", [])]
    assert eps[0].section_id == "2"
    await c.close()


async def test_children_of_nothing_is_an_empty_list():
    c = _client(lambda r: httpx.Response(
        200, json={"MediaContainer": {"size": 0}}))
    assert await c.get_children(9) == []
    await c.close()


async def test_scan_without_a_folder_sends_only_the_section_refresh():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["query"] = request.url.query
        return httpx.Response(200)

    c = _client(handler)
    await c.scan(2)
    assert seen == {"method": "GET", "path": "/library/sections/2/refresh",
                    "query": b""}
    await c.close()


async def test_scan_with_a_folder_url_encodes_the_path():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["raw"] = request.url.query.decode()
        seen["path_param"] = request.url.params["path"]
        return httpx.Response(200)

    c = _client(handler)
    folder = "/tv/Show & Co (2020)/Season 01"
    await c.scan("2", folder)
    assert seen["path"] == "/library/sections/2/refresh"
    assert seen["path_param"] == folder
    raw = seen["raw"]
    assert raw.startswith("path=%2Ftv%2FShow")
    assert " " not in raw and "&" not in raw[len("path="):]
    await c.close()


async def test_scan_failure_raises():
    c = _client(lambda r: httpx.Response(404, text="no such section"))
    with pytest.raises(PermanentAPIError):
        await c.scan(99)
    await c.close()


async def test_server_name_and_libraries():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, json={"MediaContainer": {
                "friendlyName": "Home Plex"}})
        assert request.url.path == "/library/sections"
        return httpx.Response(200, json={"MediaContainer": {"Directory": [
            {"key": "1", "title": "Movies", "type": "movie"},
            {"key": "2", "title": "TV Shows", "type": "show"}, "junk"]}})

    c = _client(handler)
    assert await c.get_server_name() == "Home Plex"
    libs = await c.get_libraries()
    assert [(d["key"], d["title"]) for d in libs] == [
        ("1", "Movies"), ("2", "TV Shows")]
    await c.close()


async def test_unreachable_server_raises_a_transient_error():
    def handler(request):
        raise httpx.ConnectError("refused")

    c = _client(handler)
    with pytest.raises(TransientAPIError):
        await c.get_server_name(retries=0)
    await c.close()


async def test_an_answer_that_is_not_a_plex_server_is_refused():
    c = _client(lambda r: httpx.Response(200, json={"hello": "proxy"}))
    with pytest.raises(PermanentAPIError, match="not like a Plex server"):
        await c.get_server_name()
    await c.close()


async def test_a_null_row_section_falls_back_to_the_container_and_keyless_rows_drop():
    c = _client(lambda r: httpx.Response(200, json={"MediaContainer": {
        "librarySectionID": 4, "Metadata": [
            {"ratingKey": "9", "librarySectionID": None},
            {"title": "no key"}]}}))
    items = await c.get_children(1)
    assert [(i.rating_key, i.section_id) for i in items] == [("9", "4")]
    await c.close()


async def test_a_non_json_answer_raises_a_clean_error():
    c = _client(lambda r: httpx.Response(200, text="<html>proxy</html>"))
    with pytest.raises(PermanentAPIError):
        await c.get_libraries()
    await c.close()


async def test_get_item_lists_a_shows_own_folders():
    body = {"MediaContainer": {"Metadata": [{
        "ratingKey": "100", "type": "show", "title": "Show",
        "librarySectionID": 2,
        "Location": [{"id": 1, "path": "/tv/Show (2020)"}, {"id": 2}]}]}}
    c = _client(lambda request: httpx.Response(200, json=body))
    item = await c.get_item(100)
    assert item.locations == ["/tv/Show (2020)"]
    await c.close()
