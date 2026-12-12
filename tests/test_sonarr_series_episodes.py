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


async def test_episode_file_dates_are_read_for_one_series_as_utc_times():
    from datetime import datetime, timezone
    seen = []

    def handler(request):
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=[
            {"id": 1, "seriesId": 7, "dateAdded": "2026-11-14T12:00:00Z"},
            {"id": 2, "seriesId": 7, "dateAdded": "2026-11-14T12:00:00.1234567Z"},
            {"id": 3, "seriesId": 7, "dateAdded": "2026-11-14T07:00:00-05:00"},
            {"id": 4, "seriesId": 7, "dateAdded": "garbage"},
            {"id": 5, "seriesId": 7},
            {"id": 6, "seriesId": 8, "dateAdded": "2026-11-14T12:00:00Z"}])

    dates = await _client(handler).get_episode_file_dates(7)
    assert seen == [("/api/v3/episodefile", {"seriesId": "7"})]
    noon = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    assert dates[0] == noon and dates[2] == noon
    assert dates[1].microsecond == 123456
    assert dates[3:] == [None, None]  # another series' file was dropped
