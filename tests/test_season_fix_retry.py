"""A whole-season Fix whose search failed can be run again: a scope where no
episode has a file searches its missing episodes and deletes nothing, and
one with files left deletes them and searches them with every missing
episode. A search that fails after a delete says the file is gone, and the
Admin's Progress card offers Try again, which keeps that card's text. A
settings save mid-run leaves the client the Fix holds open. A long
whole-season result still fits one message, and its counts match what ran."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram import InlineKeyboardMarkup

from bot.callback_prefixes import TK_FIX_CONFIRM, TK_FIX_REDOWNLOAD
from bot.hub import try_again_button
from bot.tickets import _ProgressCard, apply_fix, tk_fix_confirm, tk_fix_redownload
from fix_result import FixResult
from radarr import RadarrClient
from sonarr import FixScope, SonarrClient, SonarrEpisode, SonarrSeries
from tests._handler_harness import make_ctx, make_update
from tests.test_whole_scope_fix import (ADMIN, CARD, FakeSonarr, _ctx, _ep,
                                        _flat)

_real_sleep = asyncio.sleep


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    async def _no_sleep(_):
        return None
    monkeypatch.setattr("http_util.asyncio.sleep", _no_sleep)


class _DroppingSonarr(FakeSonarr):
    """FakeSonarr that sets hasFile False and episodeFileId 0 on the
    episodes of a file once its DELETE succeeds."""

    def _handle(self, request: httpx.Request) -> httpx.Response:
        response = super()._handle(request)
        if (request.method == "DELETE" and response.status_code == 200
                and request.url.path.startswith("/api/v3/episodefile/")):
            fid = int(request.url.path.rsplit("/", 1)[1])
            for e in self.episodes:
                if e["episodeFileId"] == fid:
                    e["hasFile"] = False
                    e["episodeFileId"] = 0
        return response


def _season_one():
    return [_ep(1, 1, 1, 11), _ep(2, 1, 2, 12), _ep(3, 1, 3, 13)]


# --- 06-6: run again after a failed search -----------------------------------------


@pytest.mark.parametrize("mark_failed", [False, True])
async def test_a_second_run_after_a_failed_search_searches_the_missing_episodes_and_deletes_nothing(
        mark_failed):
    fake = _DroppingSonarr(_season_one(), fail_search=True, grabs={
        1: {"id": 500, "downloadId": "pack"}, 2: {"id": 500, "downloadId": "pack"},
        3: {"id": 500, "downloadId": "pack"}})
    run = fake.client.mark_failed_scope if mark_failed else fake.client.auto_fix_scope
    first = await run(42, 1)
    assert first.status == "partial" and first.search_failed
    deleted, blocklisted = list(fake.deleted), list(fake.blocklisted)
    fake.fail_search = False
    second = await run(42, 1)
    assert second.status == "ok"
    assert fake.searched == [[1, 2, 3]]
    assert fake.deleted == deleted and fake.blocklisted == blocklisted
    assert second.steps_done == ["search"]
    assert "nothing was deleted" in second.message
    assert "3 episodes" in second.message
    assert second.poll_info == {"series_id": 8, "episode_id": 1,
                                "episode_ids": [1, 2, 3]}


async def test_a_second_run_after_a_partly_failed_run_deletes_the_file_left_and_searches_every_episode():
    fake = _DroppingSonarr(_season_one(), fail_search=True, fail_delete={13})
    first = await fake.client.auto_fix_scope(42, 1)
    assert first.search_failed and fake.deleted == [11, 12]
    fake.fail_search, fake.fail_delete = False, set()
    second = await fake.client.auto_fix_scope(42, 1)
    assert fake.deleted == [11, 12, 13]
    assert fake.searched == [[1, 2, 3]]
    assert second.status == "ok"
    assert ("deleted 1 episode file, and triggered re-search for 3 episodes "
            "(2 with no file before this run).") in second.message
    assert second.poll_info["episode_ids"] == [1, 2, 3]


async def test_a_failed_search_counts_the_episodes_with_no_file_it_covered():
    fake = FakeSonarr([_ep(1, 1, 1, 11), _ep(2, 1, 2)], fail_search=True)
    result = await fake.client.auto_fix_scope(42, 1)
    assert ("deleted 1 episode file, but the search for 2 episodes (1 with no "
            "file before this run) didn't start") in result.message


def test_one_reason_past_the_named_ones_is_one_other_error():
    from sonarr import _scope_failure
    failed = [SonarrEpisode(i, 1, i, "E", True, i) for i in range(1, 5)]
    assert _scope_failure(failed, ["a", "b", "c", "d"]).endswith(
        "a; b; c; and 1 other error.")
    assert _scope_failure(failed, ["a", "b", "c", "d", "e"]).endswith(
        "a; b; c; and 2 other errors.")


async def test_a_scope_whose_files_have_no_id_says_there_is_no_file_to_delete():
    fake = FakeSonarr([_ep(5, 2, 2)])
    fake.episodes[0]["hasFile"] = True
    scope, err = await fake.client.read_scope(42, 2)
    assert scope is None and err.status == "failed"
    assert "lists no episode in" not in err.message
    assert err.message == ("The download system lists a file for each episode "
                           "in season 2 but no file to delete, so there is "
                           "nothing to fix.")


async def test_a_scope_with_no_file_to_delete_reads_as_a_search_of_its_missing_episodes():
    fake = FakeSonarr([_ep(5, 2, 2), _ep(7, 2, 3)])
    scope, err = await fake.client.read_scope(42, 2)
    assert err is None
    assert scope.search_only and scope.files == 0
    assert scope.line == "Season 2: 2 missing episodes"
    assert await fake.client.describe_scope(42, 2) == scope.line


async def test_a_scope_with_no_episode_at_all_still_refuses():
    fake = FakeSonarr([_ep(5, 2, 2)])
    scope, err = await fake.client.read_scope(42, 3)
    assert scope is None and err.status == "failed"
    assert fake.searched == []


async def test_a_search_only_run_whose_search_fails_deleted_nothing_and_is_failed():
    fake = FakeSonarr([_ep(5, 2, 2)], fail_search=True)
    result = await fake.client.auto_fix_scope(42, 2)
    assert result.status == "failed"
    assert "Nothing was deleted" in result.message
    assert fake.deleted == []


def _search_only_ctx():
    ctx = _ctx(season=1)
    scope = FixScope(series=SonarrSeries(id=8, title="Show"), season=1,
                     episodes=[], missing=[
                         SonarrEpisode(101 + i, 1, 1 + i, "E", False, None)
                         for i in range(3)])
    ctx.bot_data["sonarr"].read_scope.return_value = (scope, None)
    return ctx


async def test_the_fix_button_on_a_season_with_no_file_confirms_a_search_that_deletes_nothing():
    ctx = _search_only_ctx()
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert "This will search 3 missing episodes. Nothing is deleted." in edit["text"]
    assert _flat(edit["reply_markup"])[0] == (
        "✅ Search 3 missing episodes", f"{TK_FIX_CONFIRM}:42:d:0")
    ctx.bot_data["sonarr"].auto_fix_scope.assert_not_called()


async def test_the_confirm_of_a_search_only_scope_runs_the_fix():
    ctx = _search_only_ctx()
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "searched", ["search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:0", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    ctx.bot_data["sonarr"].auto_fix_scope.assert_awaited_once_with(42, 1)


# --- 06-13: a failed search after a delete ------------------------------------------


def _radarr(*, search_status=500, search_raises=None, has_file=True):
    def handler(request: httpx.Request) -> httpx.Response:
        p, m = request.url.path, request.method
        if p == "/api/v3/movie" and m == "GET":
            return httpx.Response(200, json=[{
                "id": 5, "tmdbId": 42, "title": "Film", "hasFile": has_file,
                "movieFile": {"id": 9} if has_file else None}])
        if p == "/api/v3/history/movie":
            return httpx.Response(200, json=[])
        if p == "/api/v3/moviefile/9" and m == "DELETE":
            return httpx.Response(200, json={})
        if p == "/api/v3/command":
            if search_raises is not None:
                raise search_raises
            return httpx.Response(search_status, json={"message": "no"})
        return httpx.Response(404, json={})
    client = RadarrClient("http://radarr.test", "key")
    client._client = httpx.AsyncClient(base_url="http://radarr.test/api/v3",
                                       transport=httpx.MockTransport(handler))
    return client


async def test_a_movie_search_that_fails_after_the_delete_says_the_file_is_gone():
    result = await _radarr().auto_fix(42)
    assert result.status == "partial" and result.search_failed
    assert result.message.startswith(
        "The file was deleted, but the search for a new one didn't start")
    assert "))" not in result.message and ".)." not in result.message


async def test_a_lost_answer_to_the_search_says_it_may_not_have_started():
    result = await _radarr(search_raises=httpx.ReadTimeout("slow")).auto_fix(42)
    assert result.search_failed
    assert "may not have started" in result.message
    assert "didn't start" not in result.message


async def test_a_failed_search_with_nothing_deleted_is_a_failed_fix():
    result = await _radarr(has_file=False, search_status=400).auto_fix(42)
    assert result.status == "failed"
    assert result.message.endswith("Nothing was changed.")


async def test_an_episode_search_that_fails_after_the_delete_says_the_file_is_gone():
    fake = FakeSonarr(_season_one(), fail_search=True)
    result = await fake.client.auto_fix_episode(42, 1, 2)
    assert result.status == "partial" and result.search_failed
    assert result.message.startswith("The file was deleted, but the search")


async def test_a_season_search_that_fails_after_the_deletes_says_the_files_are_gone():
    fake = FakeSonarr(_season_one(), fail_search=True)
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "partial" and result.search_failed
    assert ("'Show' season 1: deleted 3 episode files, but the search for "
            "3 episodes didn't start") in result.message


def _movie_ctx(result, *, mark_failed=False):
    from tests.test_fix_progress_card import _ctx as card_ctx
    return card_ctx(result, mark_failed=mark_failed)


@pytest.mark.parametrize("data,strategy", [("tkfd:5", "redownload"),
                                           ("tkfm:5", "mark_failed")])
async def test_the_progress_card_of_a_failed_search_offers_try_again_through_redownload(
        data, strategy):
    result = FixResult.partial(
        "The file was deleted, but the search for a new one didn't start (x).",
        ["delete"], poll_info={"movie_id": 555}, search_failed=True)
    ctx = _movie_ctx(result, mark_failed=strategy == "mark_failed")
    upd = make_update(callback_data=data, user_id=999)
    await apply_fix(upd, ctx, strategy=strategy)
    final = ctx.bot.edit_message_text.call_args.kwargs
    assert "The search must be started again: tap Try again." in final["text"]
    assert _flat(final["reply_markup"]) == [("🔁 Try again", f"{TK_FIX_REDOWNLOAD}:5")]
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


async def test_try_again_on_the_progress_card_keeps_the_card_and_works_in_a_new_message():
    result = FixResult.success("Deleted file and triggered re-search.",
                               ["delete", "search"], poll_info={"movie_id": 555})
    ctx = _movie_ctx(result)
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:5", user_id=999)
    q = upd.callback_query
    q.message.reply_markup = InlineKeyboardMarkup([[try_again_button(
        f"{TK_FIX_REDOWNLOAD}:5")]])
    await tk_fix_redownload(upd, ctx)
    assert q.edits == [] and q.markup_edits == []
    assert q.message.reply_calls[0]["text"] == "⏳ Starting Redownload for #5..."
    ctx.bot_data["radarr"].auto_fix.assert_awaited_once()


async def test_the_try_again_line_of_a_whole_season_says_what_it_searches():
    from tests.test_whole_scope_fix import _ctx as scope_ctx
    ctx = scope_ctx(season=1)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.partial(
        "'Show' season 1: deleted 10 episode files, but the search didn't "
        "start (x).", ["delete"], poll_info={"series_id": 8, "episode_id": 100,
                                             "episode_ids": [100]},
        search_failed=True)
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    final = ctx.bot.edit_message_text.call_args.kwargs["text"]
    assert final.endswith(
        "The search must be started again: tap Try again to run Redownload "
        "again: it deletes any file still left and, once one is deleted, "
        "searches those episodes and every missing one; when none is left, "
        "it searches every missing one.")


async def test_a_partial_fix_that_searched_gets_no_try_again():
    result = FixResult.partial("half", ["delete", "search"],
                               poll_info={"movie_id": 555})
    ctx = _movie_ctx(result)
    upd = make_update(callback_data="tkfd:5", user_id=999)
    await apply_fix(upd, ctx, strategy="redownload")
    final = ctx.bot.edit_message_text.call_args.kwargs
    assert final.get("reply_markup") is None
    assert "Try again" not in final["text"]


# --- 06-4: a settings save mid-run ----------------------------------------------


async def test_a_settings_save_during_a_whole_season_fix_keeps_the_client_open_until_it_ends(
        monkeypatch):
    from bot import app as app_mod
    from settings import Settings
    monkeypatch.setattr(app_mod, "CLIENT_CLOSE_GRACE_S", 0.0)
    release = asyncio.Event()
    deletes: list[int] = []
    searched: list = []

    async def handler(request: httpx.Request) -> httpx.Response:
        p, m = request.url.path, request.method
        if p == "/api/v3/series":
            return httpx.Response(200, json=[{"id": 8, "tvdbId": 42, "title": "Show"}])
        if p == "/api/v3/episode":
            return httpx.Response(200, json=_season_one())
        if p.startswith("/api/v3/episodefile/") and m == "DELETE":
            deletes.append(int(p.rsplit("/", 1)[1]))
            if len(deletes) == 2:
                await release.wait()
            return httpx.Response(200, json={})
        if p == "/api/v3/command":
            searched.append(json.loads(request.content)["episodeIds"])
            return httpx.Response(201, json={})
        return httpx.Response(404, json={})

    client = SonarrClient("http://sonarr.test", "key")
    client._client = httpx.AsyncClient(base_url="http://sonarr.test/api/v3",
                                       transport=httpx.MockTransport(handler))
    data = {k: None for k in ("seerr", "radarr", "sonarr", "bazarr", "sabnzbd",
                              "tautulli", "plex_server")}
    holder = SimpleNamespace(bot_data=data)
    holder.bot_data.update(admin_id=1, sonarr=client,
                           settings_store=SimpleNamespace(settings=Settings()))
    fix = asyncio.create_task(client.auto_fix_scope(42, 1))

    async def _second_delete():
        while len(deletes) < 2 and not fix.done():
            await _real_sleep(0)

    try:
        await asyncio.wait_for(_second_delete(), 5)
        assert len(deletes) == 2, "the Fix ended before its second delete"
        app_mod._build_clients_from_settings(holder)
        for _ in range(20):
            await _real_sleep(0)
        assert not client._client.is_closed
    finally:
        release.set()
    result = await asyncio.wait_for(fix, 5)
    assert result.status == "ok"
    assert sorted(deletes) == [11, 12, 13]
    assert searched == [[1, 2, 3]]
    await asyncio.wait_for(
        asyncio.gather(*holder.bot_data["_pending_closes"]), 5)
    assert client._client.is_closed


# --- 06-31: a long whole-season result -------------------------------------------


async def test_a_whole_season_result_with_hundreds_of_failed_episodes_fits_one_message():
    episodes = [_ep(1, 1, 1, 11)] + [_ep(100 + i, 1, 2 + i, 1000 + i)
                                    for i in range(500)]
    fake = FakeSonarr(episodes, fail_delete={1000 + i for i in range(500)})
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "partial"
    assert len(result.message) < 1000
    assert "and 470 more" in result.message
    assert "Couldn't handle S01E02, S01E03" in result.message


async def test_the_progress_card_cuts_an_over_long_text_to_fit_and_still_sends_it():
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=CARD))
    card = _ProgressCard(ctx, 100)
    await card.show("x" * 5000)
    sent = ctx.bot.send_message.call_args.kwargs["text"]
    assert 0 < len(sent) <= 4096
    assert card.message_id == CARD


# --- 06-33: counts match what ran ----------------------------------------------------


async def test_a_failed_search_keeps_the_blocklist_count_and_the_failed_episodes():
    fake = FakeSonarr(_season_one(), fail_search=True, fail_delete={13}, grabs={
        1: {"id": 501, "downloadId": "a"}, 2: {"id": 502, "downloadId": "b"},
        3: {"id": 503, "downloadId": "c"}})
    result = await fake.client.mark_failed_scope(42, 1)
    assert result.message.startswith(
        "'Show' season 1: blocklisted 3 releases, deleted 2 episode files, but "
        "the search for 2 episodes didn't start")
    assert "Couldn't handle S01E03" in result.message


async def test_two_blocklisted_releases_with_no_file_deleted_are_counted():
    fake = FakeSonarr(_season_one(), fail_delete={11, 12, 13}, grabs={
        1: {"id": 501, "downloadId": "a"}, 2: {"id": 502, "downloadId": "b"},
        3: {"id": 501, "downloadId": "a"}})
    result = await fake.client.mark_failed_scope(42, 1)
    assert result.message.startswith(
        "Blocklisted 2 releases but couldn't delete any file.")


async def test_a_grab_that_failed_to_blocklist_is_not_called_unidentified():
    fake = FakeSonarr(_season_one(), fail_blocklist={502}, grabs={
        2: {"id": 502, "downloadId": "b"}})
    result = await fake.client.mark_failed_scope(42, 1)
    assert "couldn't identify a release" not in result.message
    assert "no release found for 2 episode files" in result.message
    assert "Couldn't handle S01E02: couldn't blocklist" in result.message


async def test_files_with_no_release_found_beside_a_blocklisted_one_are_counted():
    fake = FakeSonarr(_season_one(), grabs={1: {"id": 501, "downloadId": "a"}})
    result = await fake.client.mark_failed_scope(42, 1)
    assert result.message.startswith(
        "'Show' season 1: blocklisted 1 release (no release found for 2 "
        "episode files), deleted 3 episode files")


# --- 06-50: sentences join cleanly ---------------------------------------------------


async def test_a_failure_reason_has_no_doubled_brackets_or_stops():
    fake = FakeSonarr(_season_one(), fail_delete={12})
    result = await fake.client.auto_fix_scope(42, 1)
    assert "Couldn't handle S01E02: couldn't delete a file (" in result.message
    assert "))" not in result.message and ".)." not in result.message


async def test_the_enqueue_failure_card_does_not_wrap_the_result_in_brackets():
    from tests.test_fix_progress_card import _card_texts
    ctx = _movie_ctx(None)
    ctx.bot_data["store"].add_pending_autofix = AsyncMock(
        side_effect=RuntimeError("db"))
    upd = make_update(callback_data="tkfd:5", user_id=999)
    await apply_fix(upd, ctx, strategy="redownload")
    last = _card_texts(ctx)[-1]
    assert "Deleted file and triggered re-search.\n\n" in last
    assert "), but" not in last
    assert "Couldn't set up the message for when the download finishes." in last



# --- the Reporter's Auto-fix whose search failed --------------------------------------


async def test_a_reporters_auto_fix_whose_search_failed_says_it_must_be_started_again():
    from tests.test_ticket_autofix_note import _ctx as note_ctx, _notes, _submit
    ctx = note_ctx()
    upd = await _submit(ctx, FixResult.partial(
        "The file was deleted, but no answer came when the search for a new "
        "one was asked for, so it may not have started.", ["delete"],
        poll_info={"movie_id": 1}, search_failed=True))
    text = upd.effective_message.reply_calls[-1]["text"]
    assert "The search must be started again: the admin can do it from the Ticket." in text
    (note,) = _notes(ctx)
    assert "no fresh download was started" not in note
    assert "could not confirm that a fresh download was started" in note
