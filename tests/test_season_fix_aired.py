"""A whole-scope Fix treats as missing only the episodes Sonarr would call
missing: monitored, already aired and with no file. An episode with no file
that has not aired yet, has no air date or is not monitored is not searched
or polled, so the run can complete without it."""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from store import PendingAutofix
from tests.test_whole_scope_fix import FakeSonarr, _ep

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
LATER = "2026-06-08T01:00:00Z"
EARLIER = "2026-05-01T01:00:00Z"


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    async def _no_sleep(_):
        return None
    monkeypatch.setattr("http_util.asyncio.sleep", _no_sleep)


class _SeasonSonarr(FakeSonarr):
    """FakeSonarr on a fixed clock that drops an episode's file on its
    DELETE, gives it back on `refill`, and answers GET /episode/<id>."""

    def __init__(self, episodes, **kw):
        super().__init__(episodes, **kw)
        self.client._clock = lambda: NOW

    def refill(self, ids):
        for e in self.episodes:
            if e["id"] in ids:
                e["hasFile"], e["episodeFileId"] = True, 900 + e["id"]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3")
        if request.method == "GET" and path.startswith("/episode/"):
            eid = int(path.rsplit("/", 1)[1])
            row = next((e for e in self.episodes if e["id"] == eid), None)
            if row is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json=row)
        response = super()._handle(request)
        if (request.method == "DELETE" and response.status_code == 200
                and path.startswith("/episodefile/")):
            fid = int(path.rsplit("/", 1)[1])
            for e in self.episodes:
                if e["episodeFileId"] == fid:
                    e["hasFile"], e["episodeFileId"] = False, 0
        return response


def _airing_season():
    """E1-E3 aired with a file; E8 airs after NOW, E9 aired unmonitored, E10
    has no air date, each with no file."""
    return [_ep(1, 1, 1, 11), _ep(2, 1, 2, 12), _ep(3, 1, 3, 13),
            _ep(8, 1, 8, aired=LATER), _ep(9, 1, 9, monitored=False,
                                           aired=EARLIER),
            _ep(10, 1, 10, aired=None)]


def _pending(poll_info) -> PendingAutofix:
    return PendingAutofix(
        id=1, chat_id=100, user_id=999, media_type="tv", radarr_movie_id=None,
        sonarr_series_id=poll_info["series_id"],
        sonarr_episode_id=poll_info["episode_id"], sonarr_season=1,
        expected_episode_ids=poll_info["episode_ids"], label="Show - S01",
        ticket_id=42, ticket_url="http://seerr.example/issues/42",
        started_at="2026-06-01 12:00:00", timeout_at="2026-06-01 18:00:00")


@pytest.mark.parametrize("mark_failed", [False, True])
async def test_a_season_fix_leaves_out_unaired_unmonitored_and_undated_episodes_with_no_file(
        mark_failed):
    fake = _SeasonSonarr(_airing_season())
    run = fake.client.mark_failed_scope if mark_failed else fake.client.auto_fix_scope
    result = await run(42, 1)
    assert result.status == "ok"
    assert fake.deleted == [11, 12, 13]
    assert fake.searched == [[1, 2, 3]]
    assert result.poll_info == {"series_id": 8, "episode_id": 1,
                                "episode_ids": [1, 2, 3]}
    assert "triggered re-search for 3 episodes." in result.message


async def test_a_season_fix_completes_when_its_deleted_episodes_are_back_while_an_unaired_one_has_no_file():
    fake = _SeasonSonarr(_airing_season())
    result = await fake.client.auto_fix_scope(42, 1)
    fix = _pending(result.poll_info)
    assert await fix.is_complete(None, fake.client) == (False, "")
    fake.refill({1, 2, 3})
    assert await fix.is_complete(None, fake.client) == (True, "")


async def test_a_season_whose_episodes_with_no_file_are_unaired_or_unmonitored_is_refused():
    fake = _SeasonSonarr([_ep(8, 1, 8, aired=LATER),
                          _ep(9, 1, 9, monitored=False, aired=EARLIER),
                          _ep(10, 1, 10, aired=None)])
    scope, err = await fake.client.read_scope(42, 1)
    assert scope is None and err.status == "failed"
    assert err.message == (
        "No episode in season 1 has a file to delete, and none with no file "
        "has aired and is wanted yet, so there is nothing to fix.")
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "failed"
    assert fake.searched == [] and fake.deleted == []


async def test_a_search_only_run_searches_and_polls_only_the_aired_monitored_episodes():
    fake = _SeasonSonarr([_ep(1, 1, 1), _ep(2, 1, 2, aired=EARLIER),
                          _ep(8, 1, 8, aired=LATER),
                          _ep(9, 1, 9, monitored=False)])
    scope, err = await fake.client.read_scope(42, 1)
    assert err is None and scope.search_only
    assert [e.id for e in scope.missing] == [1, 2]
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "ok" and result.steps_done == ["search"]
    assert fake.searched == [[1, 2]]
    assert result.poll_info["episode_ids"] == [1, 2]


async def test_an_episode_that_aired_a_minute_before_now_is_missing_and_one_a_minute_after_is_not():
    fake = _SeasonSonarr([_ep(1, 1, 1, aired="2026-06-01T11:59:00Z"),
                          _ep(2, 1, 2, aired="2026-06-01T12:01:00Z")])
    scope, err = await fake.client.read_scope(42, 1)
    assert err is None
    assert [e.id for e in scope.missing] == [1]
