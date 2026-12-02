"""SonarrClient.get_series_episodes: every episode of a series, in one call."""
import httpx

from sonarr import SonarrClient


def _client(handler):
    client = SonarrClient("http://sonarr.test", "key", timeout=1.0)
    client._client = httpx.AsyncClient(
        base_url="http://sonarr.test/api/v3",
        transport=httpx.MockTransport(handler))
    return client


async def test_all_seasons_are_read_with_one_series_id_and_no_season_filter():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=[
            {"id": 1, "seriesId": 7, "seasonNumber": 1, "episodeNumber": 1,
             "hasFile": True, "episodeFileId": 90},
            {"id": 2, "seriesId": 7, "seasonNumber": 2, "episodeNumber": 1,
             "hasFile": False, "episodeFileId": 0}])

    episodes = await _client(handler).get_series_episodes(7)
    assert seen == [{"seriesId": "7"}]
    assert [(e.id, e.season, e.has_file, e.episode_file_id)
            for e in episodes] == [(1, 1, True, 90), (2, 2, False, None)]


async def test_an_episode_that_names_another_series_is_dropped():
    def handler(request):
        return httpx.Response(200, json=[
            {"id": 1, "seriesId": 7, "hasFile": True, "episodeFileId": 1},
            {"id": 2, "seriesId": 8, "hasFile": True, "episodeFileId": 2}])

    episodes = await _client(handler).get_series_episodes(7)
    assert [e.id for e in episodes] == [1]
