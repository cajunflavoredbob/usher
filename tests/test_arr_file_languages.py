"""RadarrClient.read_languages and SonarrClient.read_languages: the media info
of a file in the code form ("eng/jpn") and the name form ("English / Japanese"),
the original language, and a missing file."""
import httpx
import pytest

from http_util import APIError
from media_languages import FileLanguages
from radarr import RadarrClient
from sonarr import SonarrClient


def _radarr(handler):
    client = RadarrClient("http://radarr.test", "key", timeout=1.0)
    client._client = httpx.AsyncClient(
        base_url="http://radarr.test/api/v3",
        transport=httpx.MockTransport(handler))
    return client


def _sonarr(handler):
    client = SonarrClient("http://sonarr.test", "key", timeout=1.0)
    client._client = httpx.AsyncClient(
        base_url="http://sonarr.test/api/v3",
        transport=httpx.MockTransport(handler))
    return client


def _movie(audio="eng/jpn", subs="eng", original=None):
    movie = {"id": 5, "hasFile": True,
             "movieFile": {"id": 9, "mediaInfo": {
                 "audioLanguages": audio, "subtitles": subs}}}
    if original is not None:
        movie["originalLanguage"] = original
    return movie


async def test_radarr_reads_codes_from_the_movie_files_media_info():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=_movie(
            original={"id": 1, "name": "English"}))

    got = await _radarr(handler).read_languages(5)
    assert seen == ["/api/v3/movie/5"]
    assert got == FileLanguages(audio=["en", "ja"],
                                built_in_subtitles=["en"], original="en")


async def test_radarr_reads_names_from_the_movie_files_media_info():
    def handler(request):
        return httpx.Response(200, json=_movie(
            audio="English / Japanese", subs="Spanish"))

    got = await _radarr(handler).read_languages(5)
    assert got.audio == ["en", "ja"]
    assert got.built_in_subtitles == ["es"]
    assert got.original is None


async def test_radarr_with_no_file_gives_no_languages():
    def handler(request):
        return httpx.Response(200, json={"id": 5, "hasFile": False,
                                         "originalLanguage": {"name": "English"}})

    got = await _radarr(handler).read_languages(5)
    assert got.audio == [] and got.built_in_subtitles == []
    assert got.original == "en"


async def test_radarr_failing_raises_an_api_error():
    def handler(request):
        return httpx.Response(500, json={})

    with pytest.raises(APIError):
        await _radarr(handler).read_languages(5)


def _sonarr_handler(file_record, series=None, series_status=200,
                    has_file=True):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        path = request.url.path
        if path == "/api/v3/episode/11":
            return httpx.Response(200, json={
                "id": 11, "seriesId": 3, "hasFile": has_file,
                "episodeFileId": 90 if has_file else 0})
        if path == "/api/v3/episodefile/90":
            return httpx.Response(200, json=file_record)
        if path == "/api/v3/series/3":
            return httpx.Response(series_status, json=series or {})
        return httpx.Response(404, json={})
    return handler, seen


async def test_sonarr_reads_codes_from_the_episode_files_media_info_and_the_shows_original_language():
    handler, seen = _sonarr_handler(
        {"id": 90, "mediaInfo": {"audioLanguages": "eng/jpn",
                                 "subtitles": "eng/spa"}},
        series={"originalLanguage": {"id": 8, "name": "Japanese"}})
    got = await _sonarr(handler).read_languages(11)
    assert seen == ["/api/v3/episode/11", "/api/v3/episodefile/90",
                    "/api/v3/series/3"]
    assert got == FileLanguages(audio=["en", "ja"],
                                built_in_subtitles=["en", "es"], original="ja")


async def test_sonarr_reads_names_from_the_episode_files_media_info():
    handler, _ = _sonarr_handler(
        {"mediaInfo": {"audioLanguages": "English / French",
                       "subtitles": "English"}})
    got = await _sonarr(handler).read_languages(11)
    assert got.audio == ["en", "fr"] and got.built_in_subtitles == ["en"]


async def test_sonarr_without_the_original_flag_does_not_read_the_series():
    handler, seen = _sonarr_handler({"mediaInfo": {"audioLanguages": "eng"}})
    got = await _sonarr(handler).read_languages(11, with_original=False)
    assert "/api/v3/series/3" not in seen
    assert got.audio == ["en"] and got.original is None


async def test_sonarr_whose_series_read_fails_still_gives_the_file_languages():
    handler, _ = _sonarr_handler({"mediaInfo": {"audioLanguages": "eng"}},
                                 series_status=500)
    got = await _sonarr(handler).read_languages(11)
    assert got.audio == ["en"] and got.original is None


async def test_sonarr_with_no_file_gives_no_languages_and_reads_no_file():
    handler, seen = _sonarr_handler({}, has_file=False)
    got = await _sonarr(handler).read_languages(11)
    assert got == FileLanguages()
    assert seen == ["/api/v3/episode/11"]
