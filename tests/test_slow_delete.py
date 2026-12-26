"""A Fix whose file delete answers slowly (the app copies the file to its
Recycle Bin first) sends the DELETE once and checks the app for the file
until it is gone or the wait limit passes; a lost answer to the blocklist
step is checked against the app's history; a refused delete with nothing
else done is a failed Fix; the result says "deleted" only when a file went.

The fake apps keep a fake clock: the patched sleep moves it on, and a
DELETE that times out moves it on by the client's 10 s read timeout, so a
60 s delete costs no real time."""
from __future__ import annotations

import httpx
import pytest

import http_util
from bot import autofix_poll
from bot.autofix_poll import Repeat, _blocklist_on_repeat
from fix_result import FixResult, ReleaseFingerprint as FP
from radarr import RadarrClient
from seerr import IssueListItem
from sonarr import SonarrClient
from tests._handler_harness import make_ctx, make_message
from unittest.mock import AsyncMock

READ_TIMEOUT_S = 10.0

MOVIE = {"id": 5, "tmdbId": 42, "title": "Film", "hasFile": True,
         "movieFile": {"id": 9}}
GRAB = {"id": 123, "eventType": "grabbed", "downloadId": "A"}
IMPORT = {"id": 200, "eventType": "downloadFolderImported", "downloadId": "A"}
FAILED = {"id": 300, "eventType": "downloadFailed", "downloadId": "A"}


class _Clock:
    def __init__(self):
        self.now = 0.0

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr("http_util.asyncio.sleep", c.sleep)
    return c


class _FakeApp:
    """One fake Radarr or Sonarr. `delete_takes` is how long the file delete
    runs (None: the file never goes); a delete longer than the read timeout
    times out on the client while the app carries on. `delete_status` makes
    the app refuse the DELETE with that status. `blocklist_lost` times out
    the blocklist POST; `blocklist_landed` says whether it took effect."""

    def __init__(self, clock, *, delete_takes=0.0, delete_status=None,
                 has_file=True, blocklist_lost=False, blocklist_landed=True):
        self.clock = clock
        self.delete_takes = delete_takes
        self.delete_status = delete_status
        self.has_file = has_file
        self.blocklist_lost = blocklist_lost
        self.blocklist_landed = blocklist_landed
        self.blocklisted = False
        self.gone_at = None
        self.requests: list[httpx.Request] = []

    def file_there(self) -> bool:
        if not self.has_file:
            return False
        return self.gone_at is None or self.clock.now < self.gone_at

    def deletes(self) -> int:
        return sum(1 for r in self.requests if r.method == "DELETE")

    def searched(self) -> bool:
        return any(r.url.path == "/api/v3/command" for r in self.requests)

    def history(self) -> list:
        return ([FAILED] if self.blocklisted else []) + [IMPORT, GRAB]

    def blocklist(self) -> httpx.Response:
        if self.blocklist_landed:
            self.blocklisted = True
        if self.blocklist_lost:
            self.clock.now += READ_TIMEOUT_S
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={})

    def delete(self) -> httpx.Response:
        if self.delete_status is not None:
            return httpx.Response(self.delete_status,
                                  json={"message": "refused"})
        if self.delete_takes is None:
            self.gone_at = float("inf")
        else:
            self.gone_at = self.clock.now + self.delete_takes
        if self.delete_takes is None or self.delete_takes > READ_TIMEOUT_S:
            self.clock.now += READ_TIMEOUT_S
            raise httpx.ReadTimeout("slow")
        self.clock.now = self.gone_at
        return httpx.Response(200, json={})


def _radarr(app: _FakeApp) -> RadarrClient:
    def handler(request: httpx.Request) -> httpx.Response:
        app.requests.append(request)
        path, method = request.url.path, request.method
        movie = {**MOVIE, "hasFile": app.file_there()}
        if not app.file_there():
            movie["movieFile"] = None
        if path == "/api/v3/movie" and method == "GET":
            return httpx.Response(200, json=[{**MOVIE, "hasFile": app.has_file,
                                              "movieFile": MOVIE["movieFile"]
                                              if app.has_file else None}])
        if path == "/api/v3/movie/5" and method == "GET":
            return httpx.Response(200, json=movie)
        if path == "/api/v3/history/movie" and method == "GET":
            return httpx.Response(200, json=app.history())
        if path == "/api/v3/history/failed/123" and method == "POST":
            return app.blocklist()
        if path == "/api/v3/moviefile/9" and method == "DELETE":
            return app.delete()
        if path == "/api/v3/command" and method == "POST":
            return httpx.Response(201, json={})
        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})

    client = RadarrClient("http://radarr.test", "key")
    client._client = httpx.AsyncClient(
        base_url="http://radarr.test/api/v3",
        transport=httpx.MockTransport(handler))
    return client


def _sonarr(app: _FakeApp, *, files=(33,)) -> SonarrClient:
    """Sonarr with season 1 episodes 70, 71, ... one per file in `files`;
    the fake's delete rules apply to the first file, the others delete at
    once."""
    episodes = [{"id": 70 + i, "seasonNumber": 1, "episodeNumber": 9 + i,
                 "title": "E", "episodeFileId": f} for i, f in enumerate(files)]
    others_gone: set = set()

    def there(ep) -> bool:
        if ep["episodeFileId"] == files[0]:
            return app.file_there()
        return ep["episodeFileId"] not in others_gone

    def handler(request: httpx.Request) -> httpx.Response:
        app.requests.append(request)
        path, method = request.url.path, request.method
        if path == "/api/v3/series":
            return httpx.Response(200, json=[{"id": 8, "tvdbId": 42, "title": "Show"}])
        if path == "/api/v3/episode" and method == "GET":
            return httpx.Response(200, json=[
                {**e, "hasFile": app.has_file} for e in episodes])
        for e in episodes:
            if path == f"/api/v3/episode/{e['id']}" and method == "GET":
                return httpx.Response(200, json={"id": e["id"],
                                                 "hasFile": there(e)})
        if path == "/api/v3/history" and method == "GET":
            return httpx.Response(200, json={"records": app.history()})
        if path == "/api/v3/history/failed/123" and method == "POST":
            return app.blocklist()
        if path == f"/api/v3/episodefile/{files[0]}" and method == "DELETE":
            return app.delete()
        if path.startswith("/api/v3/episodefile/") and method == "DELETE":
            others_gone.add(int(path.rsplit("/", 1)[1]))
            return httpx.Response(200, json={})
        if path.startswith("/api/v3/episodefile/") and method == "GET":
            return httpx.Response(200, json={})
        if path == "/api/v3/command" and method == "POST":
            return httpx.Response(201, json={})
        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})

    client = SonarrClient("http://sonarr.test", "key")
    client._client = httpx.AsyncClient(
        base_url="http://sonarr.test/api/v3",
        transport=httpx.MockTransport(handler))
    return client


# --- a slow delete is waited out, never sent twice ---


@pytest.mark.parametrize("takes", [30.0, 60.0])
async def test_movie_fix_waits_out_a_slow_delete_sends_it_once_and_searches(
        clock, takes):
    app = _FakeApp(clock, delete_takes=takes)
    client = _radarr(app)
    result = await client.auto_fix(tmdb_id=42)
    await client.close()
    assert result.status == "ok"
    assert result.steps_done == ["delete", "search"]
    assert app.deletes() == 1
    assert app.searched()


@pytest.mark.parametrize("takes", [30.0, 60.0])
async def test_movie_mark_failed_waits_out_a_slow_delete_and_searches(
        clock, takes):
    app = _FakeApp(clock, delete_takes=takes)
    client = _radarr(app)
    result = await client.mark_failed(tmdb_id=42)
    await client.close()
    assert result.status == "ok"
    assert result.steps_done == ["blocklist", "delete", "search"]
    assert app.deletes() == 1


@pytest.mark.parametrize("takes", [30.0, 60.0])
async def test_episode_fix_waits_out_a_slow_delete_sends_it_once_and_searches(
        clock, takes):
    app = _FakeApp(clock, delete_takes=takes)
    client = _sonarr(app)
    result = await client.auto_fix_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert result.status == "ok"
    assert result.steps_done == ["delete", "search"]
    assert app.deletes() == 1
    assert app.searched()


async def test_season_fix_waits_out_a_slow_delete_and_searches_every_episode(
        clock):
    import json
    app = _FakeApp(clock, delete_takes=60.0)
    client = _sonarr(app, files=(33, 34))
    result = await client.auto_fix_scope(tvdb_id=42, season=1)
    await client.close()
    assert result.status == "ok"
    assert app.deletes() == 2
    (search,) = [json.loads(r.content) for r in app.requests
                 if r.url.path == "/api/v3/command"]
    assert search["episodeIds"] == [70, 71]


async def test_a_delete_still_running_at_the_limit_starts_no_search_and_is_not_called_deleted(
        clock):
    app = _FakeApp(clock, delete_takes=None)
    client = _radarr(app)
    result = await client.auto_fix(tmdb_id=42)
    await client.close()
    assert result.status == "partial"
    assert "delete" not in result.steps_done
    assert "deleting" in result.steps_done
    assert app.deletes() == 1
    assert not app.searched()
    assert clock.now >= http_util.DELETE_WAIT_S
    assert "still being removed" in result.message
    assert "deleted" not in result.message.lower()


async def test_a_delete_taking_the_whole_wait_limit_is_waited_out(clock):
    app = _FakeApp(clock, delete_takes=http_util.DELETE_WAIT_S)
    client = _radarr(app)
    result = await client.auto_fix(tmdb_id=42)
    await client.close()
    assert result.status == "ok"
    assert app.deletes() == 1


async def test_the_default_wait_limit_is_at_least_60_seconds():
    assert http_util.DELETE_WAIT_S >= 60.0


async def test_an_episode_delete_still_running_at_the_limit_starts_no_search(
        clock):
    app = _FakeApp(clock, delete_takes=None)
    client = _sonarr(app)
    result = await client.auto_fix_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert result.status == "partial"
    assert "deleting" in result.steps_done
    assert app.deletes() == 1
    assert not app.searched()
    assert "still being removed" in result.message


async def test_a_season_file_still_being_deleted_is_not_searched(clock):
    import json
    app = _FakeApp(clock, delete_takes=None)
    client = _sonarr(app, files=(33, 34))
    result = await client.auto_fix_scope(tvdb_id=42, season=1)
    await client.close()
    assert result.status == "partial"
    assert app.deletes() == 2
    (search,) = [json.loads(r.content) for r in app.requests
                 if r.url.path == "/api/v3/command"]
    assert search["episodeIds"] == [71]
    assert "deleting" in result.steps_done
    assert "still being removed" in result.message


# --- a lost answer to the blocklist step is checked ---


async def test_movie_blocklist_whose_answer_was_lost_but_landed_carries_on(
        clock):
    app = _FakeApp(clock, blocklist_lost=True, blocklist_landed=True)
    client = _radarr(app)
    result = await client.mark_failed(tmdb_id=42)
    await client.close()
    assert result.status == "ok"
    assert result.steps_done == ["blocklist", "delete", "search"]
    assert result.message.startswith("Blocklisted current release")


async def test_movie_blocklist_whose_answer_was_lost_and_did_not_land_fails(
        clock):
    app = _FakeApp(clock, blocklist_lost=True, blocklist_landed=False)
    client = _radarr(app)
    result = await client.mark_failed(tmdb_id=42)
    await client.close()
    assert result.status == "failed"
    assert app.deletes() == 0


async def test_episode_blocklist_whose_answer_was_lost_but_landed_carries_on(
        clock):
    app = _FakeApp(clock, blocklist_lost=True, blocklist_landed=True)
    client = _sonarr(app)
    result = await client.mark_failed_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert result.status == "ok"
    assert result.steps_done == ["blocklist", "delete", "search"]


async def test_episode_blocklist_whose_answer_was_lost_and_did_not_land_fails(
        clock):
    app = _FakeApp(clock, blocklist_lost=True, blocklist_landed=False)
    client = _sonarr(app)
    result = await client.mark_failed_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert result.status == "failed"
    assert app.deletes() == 0


async def test_season_blocklist_whose_answer_was_lost_but_landed_carries_on(
        clock):
    app = _FakeApp(clock, blocklist_lost=True, blocklist_landed=True)
    client = _sonarr(app)
    result = await client.mark_failed_scope(tvdb_id=42, season=1)
    await client.close()
    assert result.status == "ok"
    assert "blocklist" in result.steps_done
    assert app.deletes() == 1


# --- a refused delete changes nothing and is a failed Fix ---


async def test_a_refused_movie_delete_is_a_failed_fix_that_changed_nothing(
        clock):
    app = _FakeApp(clock, delete_status=400)
    client = _radarr(app)
    result = await client.auto_fix(tmdb_id=42)
    await client.close()
    assert result.status == "failed"
    assert "Nothing was changed." in result.message
    assert app.deletes() == 1
    assert not app.searched()


async def test_a_refused_episode_delete_is_a_failed_fix_that_changed_nothing(
        clock):
    app = _FakeApp(clock, delete_status=400)
    client = _sonarr(app)
    result = await client.auto_fix_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert result.status == "failed"
    assert "Nothing was changed." in result.message
    assert not app.searched()


async def test_a_refused_delete_after_a_blocklist_stays_partial(clock):
    app = _FakeApp(clock, delete_status=400)
    client = _radarr(app)
    result = await client.mark_failed(tmdb_id=42)
    await client.close()
    assert result.status == "partial"
    assert result.steps_done == ["blocklist"]


async def test_a_reporter_auto_fix_whose_delete_was_refused_gives_the_use_back(
        clock):
    from tests.test_audio_autofix import MOVIE as TICKET_MOVIE, VIDEO, _ctx, _submit
    app = _FakeApp(clock, delete_status=400)
    client = _radarr(app)
    ctx = _ctx(VIDEO, {**TICKET_MOVIE, "tmdb_id": MOVIE["tmdbId"]})
    ctx.bot_data["radarr"].auto_fix = client.auto_fix
    ctx.bot_data["store"].log_autofix.return_value = 31
    upd = await _submit(ctx)
    await client.close()
    ctx.bot_data["store"].release_autofix.assert_awaited_once_with(31)
    shown = " ".join(c["text"] for c in upd.effective_message.reply_calls)
    assert "Nothing was changed." in shown


# --- "deleted" only when a file existed and went ---


async def test_movie_fix_with_no_file_does_not_say_deleted(clock):
    app = _FakeApp(clock, has_file=False)
    client = _radarr(app)
    result = await client.auto_fix(tmdb_id=42)
    await client.close()
    assert result.status == "ok"
    assert "delete" not in result.steps_done
    assert "deleted" not in result.message.lower()
    assert "no file" in result.message.lower()


async def test_movie_mark_failed_with_no_file_does_not_say_deleted(clock):
    app = _FakeApp(clock, has_file=False)
    client = _radarr(app)
    result = await client.mark_failed(tmdb_id=42)
    await client.close()
    assert result.status == "ok"
    assert "deleted" not in result.message.lower()
    assert "no file" in result.message.lower()


async def test_movie_fix_with_a_file_says_deleted(clock):
    app = _FakeApp(clock)
    client = _radarr(app)
    result = await client.auto_fix(tmdb_id=42)
    await client.close()
    assert "Deleted" in result.message
    assert "(if any)" not in result.message


async def test_episode_fix_with_no_file_does_not_say_deleted(clock):
    app = _FakeApp(clock, has_file=False)
    client = _sonarr(app)
    result = await client.auto_fix_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert result.status == "ok"
    assert "deleted" not in result.message.lower()
    assert "no file" in result.message.lower()


async def test_episode_mark_failed_with_no_file_does_not_say_deleted(clock):
    app = _FakeApp(clock, has_file=False)
    client = _sonarr(app)
    result = await client.mark_failed_episode(tvdb_id=42, season=1, episode=9)
    await client.close()
    assert "deleted" not in result.message.lower()
    assert "no file" in result.message.lower()


# --- Blocklist on repeat: a file still being removed is not "downloaded" ---


async def test_blocklist_on_repeat_with_a_delete_still_running_is_deleted_not_followed():
    ctx = make_ctx(admin_id=999)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=7, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=12345, media_type="movie", problem_season=None,
        problem_episode=None, created_by="someone")
    ctx.bot_data["radarr"].mark_failed.return_value = FixResult.partial(
        "Blocklisted release but the file was still being removed after 5 "
        "minutes, so no search was started yet.", ["blocklist", "deleting"],
        poll_info={"movie_id": 555})
    ctx.bot_data["store"].log_autofix.return_value = 77
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    autofix_poll._inflight.clear()
    from tests.test_autofix_rare_paths import _fix
    run = await _blocklist_on_repeat(
        ctx, ctx.bot_data["store"], _fix(), Repeat(release=FP(release_name="x")))
    assert run.file_deleted
    assert run.deleted_not_followed
