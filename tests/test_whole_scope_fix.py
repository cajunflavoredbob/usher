"""The Admin's Fix on a whole season or a whole show: the Sonarr workflow over
many files, the confirm step in front of it, one Progress card for the run,
and the paths that must keep refusing a whole season (run_arr_action,
resolve_fix_context, Blocklist on repeat) and the Reporter's Fix preview,
which must stay blank for one."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot import autofix_poll
from bot.autofix_poll import Repeat, _blocklist_on_repeat
from bot.callback_prefixes import (TK_BACK, TK_BACK_LIST, TK_FIX,
                                   TK_FIX_CONFIRM, TK_FIX_MARK_FAILED,
                                   TK_FIX_REDOWNLOAD)
from bot.tickets import (apply_fix, describe_fix_target, resolve_fix_context,
                         run_arr_action, tk_back, tk_fix, tk_fix_confirm,
                         tk_fix_mark_failed, tk_fix_redownload)
from fix_result import FixResult
from fix_result import ReleaseFingerprint as FP
from media_languages import FileLanguages
from seerr import IssueListItem
from sonarr import FixScope, SonarrClient, SonarrEpisode, SonarrSeries
from store import PendingAutofix
from tests._handler_harness import make_ctx, make_message, make_update

ADMIN = 999
CARD = 777
SERIES = {"id": 8, "tvdbId": 42, "title": "Show"}


# --- a Sonarr on a fake transport ------------------------------------------------


AIRED = "2020-01-01T00:00:00Z"


def _ep(eid, season, number, file_id=None, *, monitored=True, aired=AIRED):
    """A Sonarr episode row; `aired` is its airDateUtc (None for none)."""
    return {"id": eid, "seriesId": 8, "seasonNumber": season,
            "episodeNumber": number, "title": f"E{number}",
            "hasFile": file_id is not None, "episodeFileId": file_id or 0,
            "monitored": monitored, "airDateUtc": aired}


class FakeSonarr:
    """Answers the calls a whole-scope Fix makes and records the writes."""

    def __init__(self, episodes, *, grabs=None, fail_delete=(), fail_blocklist=(),
                 fail_search=False):
        self.episodes = episodes
        self.grabs = grabs or {}          # episode id -> grab record
        self.fail_delete = set(fail_delete)      # episode file ids
        self.fail_blocklist = set(fail_blocklist)  # grab record ids
        self.fail_search = fail_search
        self.blocklisted: list[int] = []
        self.deleted: list[int] = []
        self.searched: list[list[int]] = []
        self.client = SonarrClient("http://sonarr.test", "key", timeout=1.0)
        self.client._client = httpx.AsyncClient(
            base_url="http://sonarr.test/api/v3",
            transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3")
        params = dict(request.url.params)
        if request.method == "GET" and path == "/series":
            return httpx.Response(200, json=[SERIES])
        if request.method == "GET" and path == "/episode":
            rows = self.episodes
            if "seasonNumber" in params:
                rows = [e for e in rows
                        if e["seasonNumber"] == int(params["seasonNumber"])]
            return httpx.Response(200, json=rows)
        if request.method == "GET" and path == "/history":
            eid = int(params["episodeId"])
            grab = self.grabs.get(eid)
            if grab is None:
                return httpx.Response(200, json={"records": []})
            did = grab["downloadId"]
            return httpx.Response(200, json={"records": [
                {"eventType": "downloadFolderImported", "downloadId": did},
                {"eventType": "grabbed", "downloadId": did, "id": grab["id"]}]})
        if request.method == "POST" and path.startswith("/history/failed/"):
            gid = int(path.rsplit("/", 1)[1])
            if gid in self.fail_blocklist:
                return httpx.Response(400, json={})
            self.blocklisted.append(gid)
            return httpx.Response(200, json={})
        if request.method == "DELETE" and path.startswith("/episodefile/"):
            fid = int(path.rsplit("/", 1)[1])
            if fid in self.fail_delete:
                return httpx.Response(400, json={})
            self.deleted.append(fid)
            return httpx.Response(200, json={})
        if request.method == "POST" and path == "/command":
            if self.fail_search:
                return httpx.Response(400, json={})
            self.searched.append(json.loads(request.content)["episodeIds"])
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    async def _no_sleep(_):
        return None
    monkeypatch.setattr("http_util.asyncio.sleep", _no_sleep)


SEASON_ONE = [_ep(1, 1, 1, 11), _ep(2, 1, 2, 12), _ep(3, 1, 3, 13)]
SHOW = SEASON_ONE + [_ep(4, 2, 1, 21), _ep(5, 2, 2), _ep(6, 0, 1, 1)]


# --- the workflow: Redownload ------------------------------------------------------


async def test_redownload_a_whole_season_deletes_each_file_and_searches_every_episode_once():
    fake = FakeSonarr(SHOW)
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "ok"
    assert sorted(fake.deleted) == [11, 12, 13]
    assert fake.searched == [[1, 2, 3]]
    assert fake.blocklisted == []
    assert result.steps_done == ["delete", "search"]


async def test_redownload_a_whole_show_covers_every_season_from_one_and_leaves_specials_out():
    fake = FakeSonarr(SHOW)
    result = await fake.client.auto_fix_scope(42, None)
    assert result.status == "ok"
    assert sorted(fake.deleted) == [11, 12, 13, 21]
    assert fake.searched == [[1, 2, 3, 4, 5]]


async def test_a_whole_scope_fix_deletes_the_files_and_searches_the_episodes_with_none_too():
    fake = FakeSonarr(SHOW)
    await fake.client.auto_fix_scope(42, 2)
    assert fake.deleted == [21]
    assert fake.searched == [[4, 5]]


async def test_a_scope_with_no_file_in_it_only_searches_its_episodes():
    fake = FakeSonarr([_ep(5, 2, 2), _ep(7, 2, 3)])
    result = await fake.client.mark_failed_scope(42, 2)
    assert result.status == "ok"
    assert fake.searched == [[5, 7]]
    assert fake.deleted == [] and fake.blocklisted == []


async def test_a_file_shared_by_two_episodes_is_deleted_once_and_both_are_searched():
    fake = FakeSonarr([_ep(1, 1, 1, 11), _ep(2, 1, 2, 11), _ep(3, 1, 3, 13)])
    result = await fake.client.auto_fix_scope(42, 1)
    assert sorted(fake.deleted) == [11, 13]
    assert fake.searched == [[1, 2, 3]]
    assert result.poll_info == {"series_id": 8, "episode_id": 1,
                                "episode_ids": [1, 2, 3]}


async def test_the_run_carries_one_poll_info_with_every_searched_episode_and_no_fingerprint():
    fake = FakeSonarr(SHOW)
    result = await fake.client.auto_fix_scope(42, None)
    assert result.poll_info == {"series_id": 8, "episode_id": 1,
                                "episode_ids": [1, 2, 3, 4, 5]}
    assert not result.before.known
    assert result.should_poll


# --- the workflow: Mark Failed -------------------------------------------------------


async def test_mark_failed_a_season_pack_blocklists_its_grab_once():
    pack = {"id": 500, "downloadId": "pack-1"}
    fake = FakeSonarr(SEASON_ONE, grabs={1: pack, 2: pack, 3: pack})
    result = await fake.client.mark_failed_scope(42, 1)
    assert result.status == "ok"
    assert fake.blocklisted == [500]
    assert sorted(fake.deleted) == [11, 12, 13]
    assert result.steps_done == ["blocklist", "delete", "search"]
    assert "blocklisted 1 release," in result.message


async def test_mark_failed_blocklists_a_pack_once_even_when_each_episode_has_its_own_grab_record():
    fake = FakeSonarr(SEASON_ONE, grabs={
        1: {"id": 501, "downloadId": "pack-1"},
        2: {"id": 502, "downloadId": "pack-1"},
        3: {"id": 503, "downloadId": "pack-1"}})
    await fake.client.mark_failed_scope(42, 1)
    assert fake.blocklisted == [501]


async def test_mark_failed_blocklists_each_distinct_grab_once():
    fake = FakeSonarr(SEASON_ONE, grabs={
        1: {"id": 501, "downloadId": "a"}, 2: {"id": 502, "downloadId": "b"},
        3: {"id": 502, "downloadId": "b"}})
    await fake.client.mark_failed_scope(42, 1)
    assert sorted(fake.blocklisted) == [501, 502]


async def test_mark_failed_with_no_identifiable_release_still_deletes_and_says_so():
    fake = FakeSonarr(SEASON_ONE)
    result = await fake.client.mark_failed_scope(42, 1)
    assert result.status == "ok"
    assert fake.blocklisted == [] and sorted(fake.deleted) == [11, 12, 13]
    assert "nothing was blocklisted" in result.message


# --- partial and failed results -------------------------------------------------------


async def test_a_file_that_fails_to_delete_is_skipped_and_the_rest_carry_on_as_partial():
    fake = FakeSonarr(SEASON_ONE, fail_delete={12})
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "partial"
    assert sorted(fake.deleted) == [11, 13]
    assert fake.searched == [[1, 3]]
    assert "deleted 2 episode files" in result.message
    assert "Couldn't handle S01E02" in result.message
    assert result.poll_info["episode_ids"] == [1, 3]
    assert result.should_poll


async def test_a_grab_that_fails_to_blocklist_leaves_its_files_alone_and_the_rest_carry_on():
    fake = FakeSonarr(SEASON_ONE, fail_blocklist={502}, grabs={
        1: {"id": 501, "downloadId": "a"}, 2: {"id": 502, "downloadId": "b"},
        3: {"id": 502, "downloadId": "b"}})
    result = await fake.client.mark_failed_scope(42, 1)
    assert result.status == "partial"
    assert fake.deleted == [11]
    assert fake.searched == [[1]]
    assert "Couldn't handle S01E02, S01E03" in result.message


async def test_when_nothing_ran_the_result_is_failed_and_no_search_is_sent():
    fake = FakeSonarr(SEASON_ONE, fail_delete={11, 12, 13})
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "failed"
    assert not result.should_poll
    assert fake.searched == []
    assert "S01E01, S01E02, S01E03" in result.message


async def test_a_failed_search_after_the_deletes_is_partial_and_is_not_polled():
    fake = FakeSonarr(SEASON_ONE, fail_search=True)
    result = await fake.client.auto_fix_scope(42, 1)
    assert result.status == "partial"
    assert "the search for 3 episodes didn't start" in result.message
    assert not result.should_poll


# --- the counts the Fix menu and the confirm step show -------------------------------


async def test_the_menu_line_for_a_season_counts_its_files():
    fake = FakeSonarr(SHOW)
    assert await fake.client.describe_scope(42, 1) == "Season 1: 3 episode files"


async def test_the_menu_line_for_a_whole_show_counts_files_and_seasons():
    fake = FakeSonarr(SHOW)
    assert (await fake.client.describe_scope(42, None)
            == "Whole show: 4 episode files across 2 seasons")


async def test_the_counts_use_singular_for_one_file_and_one_season():
    fake = FakeSonarr(SHOW)
    assert await fake.client.describe_scope(42, 2) == "Season 2: 1 episode file"
    scope, _ = await fake.client.read_scope(42, 2)
    assert scope.count_text == "1 episode file across 1 season"


async def test_the_count_is_files_not_episodes_when_a_file_holds_two():
    fake = FakeSonarr([_ep(1, 1, 1, 11), _ep(2, 1, 2, 11)])
    scope, _ = await fake.client.read_scope(42, 1)
    assert scope.files == 1 and len(scope.episodes) == 2


# --- the Admin's Fix: menu, confirm, run ---------------------------------------------


def _ctx(*, season=1, episode=None, status=1, scope_files=10, scope_seasons=1,
         specials=False):
    """A season 0 Ticket here is a whole show (its report read with no
    Specials mark, made after Usher began recording Specials Tickets), or
    with `specials` one the store records as filed on them."""
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=42, issue_type=1, status=status, created_at="2026-05-29T12:00:00Z",
        tmdb_id=7, media_type="tv", problem_season=season,
        problem_episode=episode, created_by="someone", specials_marked=False)
    store = ctx.bot_data["store"]
    store.is_specials_ticket = AsyncMock(return_value=specials)
    store.specials_known_since = AsyncMock(return_value="2026-01-01 00:00:00")
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 42)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2020")
    eps = [SonarrEpisode(100 + i, 1 + i % scope_seasons, 1 + i, "E", True, 900 + i)
           for i in range(scope_files)]
    eps.sort(key=lambda e: (e.season, e.episode))
    scope = FixScope(series=SonarrSeries(id=8, title="Show"),
                     season=0 if specials else (season or None),
                     episodes=eps)
    sonarr = ctx.bot_data["sonarr"]
    sonarr.read_scope.return_value = (scope, None)
    sonarr.describe_scope.return_value = scope.line
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=CARD))
    ctx.bot.delete_message = AsyncMock()
    return ctx


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


def _no_arr_call(ctx):
    sonarr = ctx.bot_data["sonarr"]
    for name in ("auto_fix_scope", "mark_failed_scope", "auto_fix_episode",
                 "mark_failed_episode"):
        getattr(sonarr, name).assert_not_called()
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()
    ctx.bot_data["store"].log_autofix.assert_not_called()


async def test_the_fix_menu_for_a_whole_season_shows_the_file_count_and_the_two_fixes():
    ctx = _ctx(season=2)
    upd = make_update(callback_data=f"{TK_FIX}:42", user_id=ADMIN)
    await tk_fix(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert "Season 2: 10 episode files" in edit["text"]
    assert [cb for _t, cb in _flat(edit["reply_markup"])] == [
        f"{TK_FIX_REDOWNLOAD}:42", f"{TK_FIX_MARK_FAILED}:42", f"{TK_BACK}:42"]


async def test_the_fix_menu_for_a_seerr_whole_show_ticket_with_season_zero_shows_the_show_count():
    ctx = _ctx(season=0, scope_files=34, scope_seasons=3)
    upd = make_update(callback_data=f"{TK_FIX}:42", user_id=ADMIN)
    await tk_fix(upd, ctx)
    text = upd.callback_query.edits[-1]["text"]
    assert "Whole show: 34 episode files across 3 seasons" in text
    ctx.bot_data["sonarr"].describe_scope.assert_awaited_once_with(42, None)


@pytest.mark.parametrize("handler,data,name", [
    (tk_fix_redownload, f"{TK_FIX_REDOWNLOAD}:42", "Redownload"),
    (tk_fix_mark_failed, f"{TK_FIX_MARK_FAILED}:42", "Mark Failed")])
async def test_redownload_and_mark_failed_on_a_whole_season_ask_for_confirm_and_run_nothing(
        handler, data, name):
    ctx = _ctx(season=1, scope_files=10)
    upd = make_update(callback_data=data, user_id=ADMIN)
    await handler(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert ("This will delete and re-search 10 episode files across 1 season."
            in edit["text"])
    letter = "d" if name == "Redownload" else "m"
    buttons = _flat(edit["reply_markup"])
    assert buttons[0][1] == f"{TK_FIX_CONFIRM}:42:{letter}:10"
    assert buttons[1] == ("❌ Cancel", f"{TK_BACK}:42")
    _no_arr_call(ctx)


async def test_mark_failed_on_a_whole_show_confirm_names_files_and_seasons():
    ctx = _ctx(season=0, scope_files=34, scope_seasons=3)
    upd = make_update(callback_data=f"{TK_FIX_MARK_FAILED}:42", user_id=ADMIN)
    await tk_fix_mark_failed(upd, ctx)
    text = upd.callback_query.edits[-1]["text"]
    assert ("This will delete and re-search 34 episode files across 3 seasons."
            in text)
    _no_arr_call(ctx)


async def test_the_confirm_for_one_file_says_one_episode_file_across_one_season():
    ctx = _ctx(season=1, scope_files=1)
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    assert ("delete and re-search 1 episode file across 1 season."
            in upd.callback_query.edits[-1]["text"])


async def test_cancel_goes_back_to_the_ticket_card_and_makes_no_arr_call():
    ctx = _ctx(season=1)
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    cancel = _flat(upd.callback_query.edits[-1]["reply_markup"])[1][1]
    back = make_update(callback_data=cancel, user_id=ADMIN)
    await tk_back(back, ctx)
    assert back.callback_query.edits[-1]["text"].startswith("<b>Ticket #42</b>")
    _no_arr_call(ctx)


async def test_cancel_keeps_the_list_back_when_the_card_was_opened_from_the_list():
    ctx = _ctx(season=1)
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Back", callback_data=f"{TK_BACK_LIST}:42")]])
    await tk_fix_redownload(upd, ctx)
    assert _flat(upd.callback_query.edits[-1]["reply_markup"])[1] == (
        "❌ Cancel", f"{TK_BACK_LIST}:42")


async def test_a_confirm_with_no_file_in_scope_says_so_and_offers_only_the_ticket_back():
    ctx = _ctx(season=1)
    ctx.bot_data["sonarr"].read_scope.return_value = (
        None, FixResult.failed("No episode in season 1 has a file, so there is "
                               "nothing to delete."))
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert "No episode in season 1 has a file" in edit["text"]
    assert _flat(edit["reply_markup"]) == [("⬅️ Ticket", f"{TK_BACK}:42")]
    _no_arr_call(ctx)


async def test_a_single_episode_fix_has_no_confirm_step():
    ctx = _ctx(season=1, episode=3)
    ctx.bot_data["sonarr"].auto_fix_episode.return_value = FixResult.success(
        "ok", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 3, "episode_ids": [3]})
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    ctx.bot_data["sonarr"].auto_fix_episode.assert_awaited_once()
    ctx.bot_data["sonarr"].read_scope.assert_not_called()


async def test_a_non_admin_cannot_use_the_confirm_button():
    ctx = _ctx(season=1)
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=42)
    await tk_fix_confirm(upd, ctx)
    assert upd.callback_query.answers == [("Admin only.", False)]
    _no_arr_call(ctx)


async def test_the_confirm_runs_redownload_on_a_whole_season():
    ctx = _ctx(season=1)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101, 102]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    ctx.bot_data["sonarr"].auto_fix_scope.assert_awaited_once_with(42, 1)
    ctx.bot_data["sonarr"].mark_failed_scope.assert_not_called()


async def test_the_confirm_runs_mark_failed_on_a_whole_show_with_no_season():
    ctx = _ctx(season=0)
    ctx.bot_data["sonarr"].mark_failed_scope.return_value = FixResult.success(
        "done", ["blocklist", "delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101, 102]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:m:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    ctx.bot_data["sonarr"].mark_failed_scope.assert_awaited_once_with(42, None)
    ctx.bot_data["sonarr"].auto_fix_scope.assert_not_called()


async def test_a_whole_scope_run_makes_one_progress_card_and_one_pending_row_expecting_every_episode():
    ctx = _ctx(season=1)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101,
                   "episode_ids": [101, 102, 103]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    ctx.bot.send_message.assert_awaited_once()
    store = ctx.bot_data["store"]
    store.add_pending_autofix.assert_awaited_once()
    kwargs = store.add_pending_autofix.call_args.kwargs
    assert kwargs["sonarr_series_id"] == 8
    assert kwargs["sonarr_episode_id"] == 101
    assert kwargs["expected_episode_ids"] == [101, 102, 103]
    store.set_autofix_message.assert_awaited_once()


async def test_a_whole_scope_run_waits_for_plex_when_plex_is_connected():
    ctx = _ctx(season=1)
    ctx.bot_data["plex_server"] = SimpleNamespace(
        get_item=AsyncMock(return_value=None))
    ctx.bot_data["seerr"].get_issue.return_value.rating_key = "500"
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert (kwargs["plex_wait"], kwargs["plex_rating_key"]) == (True, "500")


async def test_a_whole_scope_run_without_a_plex_connection_does_not_wait():
    ctx = _ctx(season=1)
    ctx.bot_data["plex_server"] = None
    ctx.bot_data["seerr"].get_issue.return_value.rating_key = "500"
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert kwargs["plex_wait"] is False


async def test_a_partial_whole_scope_run_still_gets_one_card_that_says_which_episodes_failed():
    ctx = _ctx(season=1)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.partial(
        "'Show' season 1: deleted 2 episode files, and triggered re-search for "
        "2 episodes. Couldn't handle S01E02.", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101,
                   "episode_ids": [101, 103]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    ctx.bot.send_message.assert_awaited_once()
    final = ctx.bot.edit_message_text.call_args.kwargs["text"]
    assert final.startswith("⚠️ Redownload for #42.")
    assert "Couldn't handle S01E02" in final
    ctx.bot_data["store"].add_pending_autofix.assert_awaited_once()


async def test_a_whole_scope_run_that_ran_nothing_ends_on_the_ticket_card_with_no_row():
    ctx = _ctx(season=1)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.failed(
        "Couldn't handle S01E01.")
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    assert "didn't run: Couldn't handle S01E01." in upd.callback_query.edits[-1]["text"]
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


async def test_try_again_after_a_failed_ticket_read_goes_back_through_the_confirm_step():
    ctx = _ctx(season=1)
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("down")
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Cancel", callback_data=f"{TK_BACK_LIST}:42")]])
    await tk_fix_confirm(upd, ctx)
    assert ("🔁 Try again", f"{TK_FIX_REDOWNLOAD}:42") in _flat(
        upd.callback_query.edits[-1]["reply_markup"])


# --- what keeps refusing a whole season, and the Reporter's Fix preview that stays blank for one


async def test_run_arr_action_refuses_a_whole_season_without_the_admin_argument():
    sonarr = make_ctx().bot_data["sonarr"]
    for action in ("fix", "mark_failed"):
        result = await run_arr_action(
            {"type": "tv", "tmdb_id": 7, "tvdb_id": 42}, 1, None, None, sonarr,
            action=action)
        assert result.status == "failed"
        assert "only works on individual episodes" in result.message
    sonarr.auto_fix_scope.assert_not_called()
    sonarr.mark_failed_scope.assert_not_called()


@pytest.mark.parametrize("season", [None, 0, 2])
async def test_run_arr_action_with_the_admin_argument_runs_the_whole_scope_it_is_given(season):
    sonarr = make_ctx().bot_data["sonarr"]
    sonarr.auto_fix_scope.return_value = FixResult.success("ok", ["search"])
    await run_arr_action({"type": "tv", "tmdb_id": 7, "tvdb_id": 42}, season,
                         None, None, sonarr, action="fix", allow_whole=True)
    sonarr.auto_fix_scope.assert_awaited_once_with(42, season)


async def test_resolve_fix_context_refuses_a_whole_season_unless_the_caller_opts_in():
    ctx = _ctx(season=1)
    seerr = ctx.bot_data["seerr"]
    fix, err = await resolve_fix_context(seerr, 42, action_name="Mark Failed")
    assert fix is None and "only works on individual episodes" in err
    fix, err = await resolve_fix_context(seerr, 42, action_name="Fix",
                                         allow_whole=True)
    assert err is None and fix.whole


async def test_a_ticket_with_an_episode_but_no_season_is_still_refused_even_for_the_admin_fix():
    ctx = _ctx(season=None, episode=3)
    fix, err = await resolve_fix_context(
        ctx.bot_data["seerr"], 42, action_name="Fix", allow_whole=True)
    assert fix is None and "only works on individual episodes" in err


async def test_the_reporters_fix_target_preview_stays_blank_for_a_whole_season():
    sonarr = make_ctx().bot_data["sonarr"]
    media = {"type": "tv", "tmdb_id": 7, "tvdb_id": 42}
    assert await describe_fix_target(media, 1, None, sonarr) == ""
    sonarr.describe_scope.assert_not_called()


async def test_blocklist_on_repeat_still_refuses_a_whole_season_ticket():
    ctx = _ctx(season=1)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot_data["radarr"] = None
    fix = PendingAutofix(
        id=1, chat_id=100, user_id=42, media_type="tv", radarr_movie_id=None,
        sonarr_series_id=8, sonarr_episode_id=101, sonarr_season=None,
        expected_episode_ids=[], label="Show", ticket_id=42,
        ticket_url="http://seerr.example/issues/42",
        started_at="2026-05-29 12:00:00", timeout_at="2026-05-29 13:00:00",
        message_id=300, before_fingerprint=FP(release_name="x"),
        auto_blocklisted=0)
    ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
    autofix_poll._inflight.clear()
    ran = await _blocklist_on_repeat(
        ctx, ctx.bot_data["store"], fix, Repeat(release=FP(release_name="x")))
    assert ran.searching is False
    _no_arr_call(ctx)


async def test_a_confirm_without_a_tvdb_id_says_so_and_runs_nothing():
    ctx = _ctx(season=1)
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], None)
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    assert "Couldn't find TVDb ID for this show." in upd.callback_query.edits[-1]["text"]
    ctx.bot_data["sonarr"].read_scope.assert_not_called()
    _no_arr_call(ctx)


async def test_a_whole_scope_fix_without_sonarr_says_sonarr_is_not_configured():
    ctx = _ctx(season=1)
    ctx.bot_data["sonarr"] = None
    upd = make_update(callback_data=f"{TK_FIX_MARK_FAILED}:42", user_id=ADMIN)
    await tk_fix_mark_failed(upd, ctx)
    assert "Sonarr: not configured." in upd.callback_query.edits[-1]["text"]
    ctx.bot_data["store"].add_pending_autofix.assert_not_called()


# --- a whole-scope Fix is never a Repeat from the language check ----------------------


def _scope_fix(season) -> PendingAutofix:
    """A finished whole-scope Audio Ticket's row, as a run stores it."""
    return PendingAutofix(
        id=1, chat_id=100, user_id=ADMIN, media_type="tv",
        radarr_movie_id=None, sonarr_series_id=8, sonarr_episode_id=101,
        sonarr_season=season, expected_episode_ids=[101, 102], label="Show",
        ticket_id=42, ticket_url="http://seerr.example/issues/42",
        started_at="2026-05-29 12:00:00", timeout_at="2999-05-29 13:00:00",
        message_id=300, before_fingerprint=FP(), auto_blocklisted=0,
        issue_type=2, reporter_telegram_id=None)


@pytest.mark.parametrize("season", [1, 0])
async def test_a_whole_scope_audio_ticket_completion_is_never_a_repeat_from_the_language_check(
        season):
    autofix_poll._inflight.clear()
    fix = _scope_fix(season)
    fix.is_complete = AsyncMock(return_value=(True, ""))  # type: ignore[method-assign]
    ctx = make_ctx(admin_id=ADMIN)
    sonarr = ctx.bot_data["sonarr"]
    sonarr.read_languages = AsyncMock(
        return_value=FileLanguages(audio=["fr"], original="en"))
    sonarr.get_queue_progress = AsyncMock(return_value=None)
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(return_value=[fix])
    store.mark_autofix_status = AsyncMock()
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    ctx.bot.edit_message_text = AsyncMock()
    await autofix_poll.poll_pending_autofixes(ctx)
    sonarr.read_languages.assert_not_awaited()
    store.mark_autofix_repeat.assert_not_awaited()
    assert "🎉" in ctx.bot.edit_message_text.call_args.kwargs["text"]
    autofix_poll._inflight.clear()


@pytest.mark.parametrize("season,stored", [(1, 1), (0, 0)])
async def test_a_whole_scope_run_stores_its_season_on_the_pending_row_with_zero_for_a_whole_show(
        season, stored):
    ctx = _ctx(season=season)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert kwargs["sonarr_season"] == stored


async def test_a_single_episode_run_stores_no_season_on_the_pending_row():
    ctx = _ctx(season=1, episode=3)
    ctx.bot_data["sonarr"].auto_fix_episode.return_value = FixResult.success(
        "ok", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 3, "episode_ids": [3]})
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:42", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert kwargs.get("sonarr_season") is None


# --- the confirm pins the count it showed --------------------------------------------


async def test_a_confirm_whose_file_count_still_matches_runs_the_fix():
    ctx = _ctx(season=1, scope_files=10)
    ctx.bot_data["sonarr"].auto_fix_scope.return_value = FixResult.success(
        "done", ["delete", "search"],
        poll_info={"series_id": 8, "episode_id": 101, "episode_ids": [101]})
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:d:10", user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    ctx.bot_data["sonarr"].auto_fix_scope.assert_awaited_once_with(42, 1)


@pytest.mark.parametrize("letter,files", [("d", 12), ("m", 7)])
async def test_a_confirm_whose_file_count_changed_runs_nothing_and_shows_the_new_count(
        letter, files):
    ctx = _ctx(season=1, scope_files=files)
    upd = make_update(callback_data=f"{TK_FIX_CONFIRM}:42:{letter}:10",
                      user_id=ADMIN)
    await tk_fix_confirm(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert (f"This will delete and re-search {files} episode files across 1 season."
            in edit["text"])
    assert _flat(edit["reply_markup"])[0][1] == f"{TK_FIX_CONFIRM}:42:{letter}:{files}"
    _no_arr_call(ctx)
