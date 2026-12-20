"""The Subtitle fix (#99): a Subtitles Ticket on one episode or a movie asks
for a subtitle instead of deleting the video. Covers the store rows, starting
a search, the poller, the report flow's choice and language steps, and the
daily limit and per-title lock around it. Fakes stand in for Bazarr, Radarr,
Sonarr and Seerr; the store is a real temporary one wherever a row or the
daily count is asserted."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bazarr import (HistoryEntry, SubtitleInfo, TitleNotSearchableError,
                    TitleSubtitles)
from bot import subtitle_fix as sfx
from bot import ticket_flow
from bot.callback_prefixes import (ASK_ADMIN, TICKET_AUTOFIX_OFFER,
                                   TICKET_SUBFIX_LANG, TICKET_SUBFIX_OFFER)
from bot.shared import (ISSUE_OWNER_KEY, PICK_SUBTITLE_FIX, PICK_SUBTITLE_LANG,
                        try_begin_action, media_action_key)
from fix_kinds import (KIND_AUTO_FIX, KIND_SUBTITLE_REPLACE,
                       KIND_SUBTITLE_SEARCH, KIND_SUBTITLE_SYNC,
                       OUTCOME_COMPLETE, OUTCOME_TIMEOUT)
from http_util import PermanentAPIError, TransientAPIError
from radarr import RadarrMovie
from seerr import CreatedIssue
from sonarr import SonarrEpisode, SonarrSeries
from store import UserStore
from tests._handler_harness import make_ctx, make_link, make_update

USER = 42
ADMIN = 999
MOVIE = {"type": "movie", "tmdb_id": 600, "seerr_media_id": 11,
         "title": "A Movie", "year": "2026"}
SHOW = {"type": "tv", "tmdb_id": 500, "tvdb_id": 5000, "seerr_media_id": 12,
        "title": "A Show", "year": "2025"}


def sub(code, *, forced=False, path=None, hi=False, size=None, sid=None):
    return SubtitleInfo(code2=code, forced=forced, hi=hi, path=path,
                        file_size=size, sub_id=sid)


def hist(action=1, code="en", *, provider="prov", subs_id="s-1",
         path="/m/a.en.srt", forced=False, hi=False):
    return HistoryEntry(action=action, code2=code, forced=forced, hi=hi,
                        provider=provider, subs_id=subs_id,
                        subtitles_path=path)


class FakeBazarr:
    """Movies by Radarr id and episodes by Sonarr episode id."""

    def __init__(self):
        self.movie_subs: dict = {60: (1, [])}       # id -> (profile, subs)
        self.episode_subs: dict = {70: []}
        self.languages = [
            {"code2": "en", "name": "English", "enabled": True},
            {"code2": "fr", "name": "French", "enabled": True},
            {"code2": "de", "name": "German", "enabled": True},
            {"code2": "xx", "name": "Off", "enabled": False}]
        self.movie_searches: list = []
        self.episode_searches: list = []
        self.read_error = None
        self.search_error = None
        # #100: history, the writes in the order they were made, and the
        # error each write raises (by name: blacklist, delete, sync).
        self.movie_history: dict = {60: []}
        self.episode_history: dict = {70: []}
        self.series_profile = (True, 1)
        self.history_error = None
        self.calls: list = []
        self.write_errors: dict = {}

    def _write(self, name, *args):
        self.calls.append((name, *args))
        if name in self.write_errors:
            raise self.write_errors[name]

    async def get_movie_history(self, radarr_id):
        if self.history_error is not None:
            raise self.history_error
        return list(self.movie_history.get(radarr_id, []))

    async def get_episode_history(self, episode_id):
        if self.history_error is not None:
            raise self.history_error
        return list(self.episode_history.get(episode_id, []))

    async def get_series_profile(self, series_id):
        return self.series_profile

    async def blacklist_movie_subtitle(self, radarr_id, provider, subs_id,
                                       language, path):
        self._write("blacklist", "movie", radarr_id, provider, subs_id,
                    language, path)

    async def blacklist_episode_subtitle(self, series_id, episode_id, provider,
                                         subs_id, language, path):
        self._write("blacklist", "episode", series_id, episode_id, provider,
                    subs_id, language, path)

    async def delete_movie_subtitle(self, radarr_id, language, forced, hi,
                                    path):
        self._write("delete", "movie", radarr_id, language, forced, hi, path)

    async def delete_episode_subtitle(self, series_id, episode_id, language,
                                      forced, hi, path):
        self._write("delete", "episode", series_id, episode_id, language,
                    forced, hi, path)

    async def start_subtitle_sync(self, item_kind, item_id, language, path,
                                  forced=False, hi=False):
        self._write("sync", item_kind, item_id, language, path, forced, hi)

    async def get_movie_subtitles(self, ids):
        if self.read_error is not None:
            raise self.read_error
        return [TitleSubtitles(item_id=i, subtitles=list(self.movie_subs[i][1]),
                               profile_id=self.movie_subs[i][0])
                for i in ids if i in self.movie_subs]

    async def get_episode_subtitles(self, ids):
        if self.read_error is not None:
            raise self.read_error
        return [TitleSubtitles(item_id=i, subtitles=list(self.episode_subs[i]))
                for i in ids if i in self.episode_subs]

    async def start_movie_search(self, radarr_id, language, profile_id=None):
        self.calls.append(("search", "movie", radarr_id, language))
        if self.search_error is not None:
            raise self.search_error
        self.movie_searches.append((radarr_id, language, profile_id))

    async def start_episode_search(self, series_id, episode_id, language,
                                   profile_id=None):
        self.calls.append(("search", "episode", episode_id, language))
        if self.search_error is not None:
            raise self.search_error
        self.episode_searches.append((series_id, episode_id, language))

    async def get_languages(self):
        return self.languages


def _arr(ctx, *, movie_file=True, episode_file=True):
    radarr, sonarr = ctx.bot_data["radarr"], ctx.bot_data["sonarr"]
    radarr.get_movie_by_tmdb.return_value = RadarrMovie(
        id=60, title="A Movie", has_file=movie_file,
        movie_file_id=5 if movie_file else None)
    sonarr.get_series_by_tvdb.return_value = SonarrSeries(id=7, title="A Show")
    sonarr.get_episodes = AsyncMock(return_value=[SonarrEpisode(
        id=70, season=1, episode=2, title="e", has_file=episode_file,
        episode_file_id=9 if episode_file else None)])


async def _wire(store, *, media=None, season=None, episode=None, limit=None,
                bazarr=True, languages=(), admin=False, issue_type=3):
    """A handler context on a real store (the Fix rows, daily count and
    Subtitle languages are real; the rest is the harness)."""
    uid = ADMIN if admin else USER
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=uid),
                   user_data={"media": media or MOVIE, "issue_type": issue_type,
                              "description": "no subtitles", "season": season,
                              "episode": episode},
                   bot_data_overrides={"autofix_allow_all": True})
    ctx.bot_data["store"] = store
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=88, url="http://seerr.example/issues/88"))
    s = ctx.bot_data["settings_store"].settings
    s.daily_autofix_unlimited = limit is None
    s.daily_autofix_limit = limit or 0
    ctx.bot_data["bazarr"] = FakeBazarr() if bazarr else None
    _arr(ctx)
    await _link(store, uid)
    for code in languages:
        assert await store.add_subtitle_language(uid, code)
    return ctx


async def _link(store, uid):
    await store.link_with_plex(telegram_id=uid, seerr_id=7,
                               seerr_display="User1", plex_token="plex-abc",
                               plex_uuid="u", plex_username="p")


def _buttons(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


async def _describe(ctx, user=USER):
    update = make_update(text="subtitles missing", user_id=user)
    state = await ticket_flow.ticket_description(update, ctx)
    return state, update, update.effective_message.reply_calls[-1]


async def _tap(ctx, data, user=USER):
    update = make_update(callback_data=data, user_id=user)
    handler = (ticket_flow.ticket_subtitle_language
               if data.startswith(TICKET_SUBFIX_LANG)
               else ticket_flow.ticket_subtitle_fix_offer)
    state = await handler(update, ctx)
    return state, update


def _v(ctx):
    return ticket_flow._current_version(ctx)


def _arr_delete_not_called(ctx):
    assert not ctx.bot_data["radarr"].auto_fix.await_count
    assert not ctx.bot_data["sonarr"].auto_fix_episode.await_count


# --- the store rows ------------------------------------------------------------


async def _row(store, **kw):
    args = dict(chat_id=1, user_id=USER, item_kind="movie", item_id=60,
                language="en", language_name="English", baseline=0,
                label="A Movie", ticket_id=88, ticket_url="http://x/88",
                timeout_minutes=30)
    args.update(kw)
    return await store.add_pending_subtitle_search(**args)


async def test_a_pending_search_is_still_listed_by_a_new_store_on_the_same_database(
        fresh_store: UserStore, tmp_db_path, fresh_token_crypto):
    await _row(fresh_store)
    reopened = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    (row,) = await reopened.list_pending_subtitle_searches()
    assert (row.item_kind, row.item_id, row.language, row.ticket_id) == (
        "movie", 60, "en", 88)


async def test_only_one_of_two_finishes_of_the_same_search_wins(
        fresh_store: UserStore):
    sid = await _row(fresh_store)
    results = await asyncio.gather(
        fresh_store.finish_subtitle_search(sid, OUTCOME_COMPLETE),
        fresh_store.finish_subtitle_search(sid, OUTCOME_TIMEOUT, refund=True))
    assert sorted(results) == [False, True]
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_refunded_finish_stops_the_event_counting_and_a_plain_one_keeps_it(
        fresh_store: UserStore):
    e1 = await fresh_store.log_autofix(USER, "movie", 600,
                                       kind=KIND_SUBTITLE_SEARCH)
    e2 = await fresh_store.log_autofix(USER, "movie", 601,
                                       kind=KIND_SUBTITLE_SEARCH)
    assert await fresh_store.count_autofix_24h(USER) == 2
    await fresh_store.finish_subtitle_search(
        await _row(fresh_store, event_id=e1), OUTCOME_TIMEOUT, refund=True)
    await fresh_store.finish_subtitle_search(
        await _row(fresh_store, event_id=e2), OUTCOME_COMPLETE)
    assert await fresh_store.count_autofix_24h(USER) == 1
    recent = await fresh_store.recent_fix_event("movie", 601)
    assert (recent.kind, recent.outcome) == ("subtitle search", "complete")


async def test_the_prune_deletes_finished_searches_after_a_week_and_keeps_pending_ones(
        fresh_store: UserStore, tmp_db_path):
    done = await _row(fresh_store, ticket_id=1)
    old_pending = await _row(fresh_store, ticket_id=2)
    fresh = await _row(fresh_store, ticket_id=3)
    await fresh_store.finish_subtitle_search(done, OUTCOME_COMPLETE)
    await fresh_store.finish_subtitle_search(fresh, OUTCOME_COMPLETE)
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("UPDATE pending_subtitle_searches SET started_at = "
                  "datetime('now', '-8 days') WHERE id IN (?, ?)",
                  (done, old_pending))
    await fresh_store.prune_autofix_history()
    with sqlite3.connect(tmp_db_path) as c:
        left = {r[0] for r in c.execute(
            "SELECT id FROM pending_subtitle_searches")}
    assert left == {old_pending, fresh}


# --- starting a search ----------------------------------------------------------


def _bd(bazarr=None, **extra):
    radarr = SimpleNamespace(get_movie_by_tmdb=AsyncMock(
        return_value=RadarrMovie(id=60, title="M", has_file=True,
                                 movie_file_id=5)))
    sonarr = SimpleNamespace(
        get_series_by_tvdb=AsyncMock(return_value=SonarrSeries(7, "S")),
        get_episodes=AsyncMock(return_value=[
            SonarrEpisode(70, 1, 2, "e", True, 9)]))
    return {"bazarr": bazarr, "radarr": radarr, "sonarr": sonarr, **extra}


MOVIE_TARGET = sfx.SubtitleTarget("movie", 60)
EPISODE_TARGET = sfx.SubtitleTarget("episode", 70, 7)


async def test_a_movie_search_is_sent_once_with_the_titles_profile():
    bz = FakeBazarr()
    # A forced English subtitle and a French one do not count as English.
    bz.movie_subs[60] = (4, [sub("en", forced=True), sub("fr")])
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.STARTED
    assert out.baseline == 0
    assert bz.movie_searches == [(60, "en", 4)]


async def test_a_language_the_file_already_has_is_refused_and_nothing_is_sent():
    bz = FakeBazarr()
    bz.movie_subs[60] = (4, [sub("en"), sub("fr")])
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en", "English")
    assert out.status == sfx.FAILED
    assert "already has English subtitles" in out.message
    assert bz.movie_searches == []


async def test_an_episode_search_names_the_series_and_the_episode():
    bz = FakeBazarr()
    out = await sfx.start_search(_bd(bz), EPISODE_TARGET, "fr")
    assert out.status == sfx.STARTED
    assert bz.episode_searches == [(7, 70, "fr")]


async def test_a_title_the_subtitle_service_does_not_know_sends_nothing():
    bz = FakeBazarr()
    bz.movie_subs.clear()
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.movie_searches == []


async def test_a_movie_with_no_language_profile_sends_nothing():
    bz = FakeBazarr()
    bz.movie_subs[60] = (None, [])
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.movie_searches == []


async def test_an_episode_the_client_refuses_for_want_of_a_profile_is_a_failure():
    bz = FakeBazarr()
    bz.search_error = TitleNotSearchableError(TitleNotSearchableError.NO_PROFILE)
    out = await sfx.start_search(_bd(bz), EPISODE_TARGET, "en")
    assert out.status == sfx.FAILED


async def test_no_subtitle_client_is_a_failure_that_sends_nothing():
    out = await sfx.start_search(_bd(None), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED


async def test_a_read_that_fails_before_the_send_is_a_failure_not_maybe():
    bz = FakeBazarr()
    bz.read_error = TransientAPIError("down", service="Bazarr")
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.movie_searches == []


async def test_a_send_that_times_out_may_have_landed():
    bz = FakeBazarr()
    bz.search_error = asyncio.TimeoutError()
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.MAYBE


async def test_a_5xx_on_the_send_may_have_landed():
    bz = FakeBazarr()
    bz.search_error = TransientAPIError("boom", service="Bazarr", status_code=502)
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.MAYBE


async def test_a_connect_failure_on_the_send_returns_failed_and_says_nothing_was_started():
    bz = FakeBazarr()
    bz.search_error = TransientAPIError("no route", service="Bazarr")
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED
    assert out.message == sfx._UNREACHABLE


async def test_a_client_closed_mid_send_by_a_reload_may_have_landed():
    bz = FakeBazarr()
    bz.search_error = RuntimeError("client closed")
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.MAYBE


async def test_a_4xx_answer_to_the_send_is_a_definite_failure():
    bz = FakeBazarr()
    bz.search_error = PermanentAPIError("bad", service="Bazarr", status_code=400)
    out = await sfx.start_search(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED


async def test_a_movie_without_a_file_cannot_be_targeted():
    bd = _bd(FakeBazarr())
    bd["radarr"].get_movie_by_tmdb.return_value = RadarrMovie(
        id=60, title="M", has_file=False, movie_file_id=None)
    with pytest.raises(sfx.SubtitleFixError):
        await sfx.resolve_target(bd, MOVIE, None, None)


async def test_an_episode_is_found_by_its_season_and_number():
    target = await sfx.resolve_target(_bd(FakeBazarr()), SHOW, 1, 2)
    assert target == EPISODE_TARGET


async def test_an_episode_of_another_season_is_not_matched_on_its_number():
    bd = _bd(FakeBazarr())
    bd["sonarr"].get_episodes.return_value = [
        SonarrEpisode(71, 2, 2, "e", True, 9)]
    with pytest.raises(sfx.SubtitleFixError):
        await sfx.resolve_target(bd, SHOW, 1, 2)


async def test_season_0_with_an_episode_number_finds_the_specials_episode():
    bd = _bd(FakeBazarr())
    bd["sonarr"].get_episodes.return_value = [
        SonarrEpisode(72, 0, 2, "sp", True, 9)]
    target = await sfx.resolve_target(bd, SHOW, 0, 2)
    assert target == sfx.SubtitleTarget("episode", 72, 7)


async def test_a_sonarr_failure_while_targeting_becomes_a_message_not_a_crash():
    bd = _bd(FakeBazarr())
    bd["sonarr"].get_series_by_tvdb.side_effect = TransientAPIError(
        "x", service="Sonarr")
    with pytest.raises(sfx.SubtitleFixError) as e:
        await sfx.resolve_target(bd, SHOW, 1, 2)
    assert "Sonarr" not in e.value.message


# --- the poller -------------------------------------------------------------------


def _poll_ctx(store, bazarr, *, admin=ADMIN):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(
        message_id=5, chat_id=1)), edit_message_text=AsyncMock())
    seerr = SimpleNamespace(add_issue_comment=AsyncMock())
    radarr = SimpleNamespace(movie_new_file=AsyncMock(
        return_value=("a.mkv", 100)))
    sonarr = SimpleNamespace(episode_new_file=AsyncMock(
        return_value=(1, ("a.mkv", 100))))
    settings = SimpleNamespace(daily_autofix_unlimited=False)
    bd = {"store": store, "bazarr": bazarr, "seerr": seerr, "admin_id": admin,
          "radarr": radarr, "sonarr": sonarr,
          "settings_store": SimpleNamespace(settings=settings)}
    return SimpleNamespace(bot=bot, bot_data=bd,
                           application=SimpleNamespace(bot_data=bd))


async def _started(store, *, user=USER, baseline=0, message_id=None,
                   minutes=30, file_marker="", kind=KIND_SUBTITLE_SEARCH,
                   marker=""):
    event = await store.log_autofix(user, "movie", 600, kind=kind)
    sid = await _row(store, user_id=user, baseline=baseline, event_id=event,
                     timeout_minutes=minutes, file_marker=file_marker,
                     fix_kind=kind, baseline_marker=marker)
    if message_id:
        await store.set_subtitle_search_message(sid, message_id, "")
    return sid, event


def _expire(db_path, sid, minutes=1):
    with sqlite3.connect(db_path) as c:
        c.execute("UPDATE pending_subtitle_searches SET timeout_at = "
                  "datetime('now', ?) WHERE id = ?", (f"-{minutes} minutes", sid))


async def test_a_subtitle_in_the_language_completes_the_search_edits_the_card_comments_and_offers_the_follow_up(
        fresh_store, tmp_db_path):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, message_id=77)
    await sfx.poll_subtitle_searches(ctx)             # not there yet
    ctx.bot.send_message.assert_not_awaited()
    bz.movie_subs[60] = (1, [sub("en")])
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    (edit,) = ctx.bot.edit_message_text.await_args_list
    assert edit.kwargs["message_id"] == 77 and "Found English subtitles" in edit.kwargs["text"]
    (comment,) = ctx.bot_data["seerr"].add_issue_comment.await_args_list
    assert comment.args[0] == 88 and "English subtitles were found" in comment.args[1]
    assert comment.kwargs["as_plex_token"] == "plex-abc"
    (dm,) = ctx.bot.send_message.await_args_list
    assert "Did this resolve the problem?" in dm.kwargs["text"]
    data = [d for _, d in _buttons(dm.kwargs["reply_markup"])]
    assert any(d.endswith(":88:yes") for d in data)
    assert f"{ASK_ADMIN}:88" in data
    assert (await fresh_store.recent_fix_event("movie", 600)).outcome == "complete"
    assert await fresh_store.count_autofix_24h(USER) == 1


async def test_the_completion_messages_never_name_a_service(fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en")])
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, message_id=77)
    await sfx.poll_subtitle_searches(ctx)
    shown = [c.kwargs["text"] for c in ctx.bot.send_message.await_args_list
             + ctx.bot.edit_message_text.await_args_list]
    shown += [c.args[1] for c in ctx.bot_data["seerr"].add_issue_comment.await_args_list]
    for text in shown:
        for name in ("Bazarr", "Radarr", "Sonarr", "Seerr"):
            assert name not in text


async def test_a_subtitle_that_was_already_there_when_the_search_started_does_not_complete_it(
        fresh_store):
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en")])
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, baseline=1)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


async def test_a_forced_subtitle_in_the_language_does_not_complete_the_search(
        fresh_store):
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", forced=True)])
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1


async def test_nothing_by_the_deadline_says_none_was_found_refunds_the_use_and_comments(
        fresh_store, tmp_db_path):
    await _link(fresh_store, USER)
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    sid, _ = await _started(fresh_store, message_id=77)
    await sfx.poll_subtitle_searches(ctx)             # one good read, no subtitle
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    assert await fresh_store.count_autofix_24h(USER) == 0
    recent = await fresh_store.recent_fix_event("movie", 600)
    assert recent.outcome == "timeout"
    (dm,) = ctx.bot.send_message.await_args_list
    text = dm.kwargs["text"]
    assert "No English subtitle was found" in text and "30 minutes" in text
    assert "given back" in text
    (comment,) = ctx.bot_data["seerr"].add_issue_comment.await_args_list
    assert "no English subtitle was found" in comment.args[1]


async def test_a_deadline_with_no_successful_check_says_the_check_could_not_be_made(
        fresh_store, tmp_db_path):
    bz = FakeBazarr()
    bz.read_error = TransientAPIError("down", service="Bazarr")
    ctx = _poll_ctx(fresh_store, bz)
    sid, _ = await _started(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    _expire(tmp_db_path, sid, minutes=5)
    await sfx.poll_subtitle_searches(ctx)
    (dm,) = ctx.bot.send_message.await_args_list
    assert "Couldn't check" in dm.kwargs["text"]
    assert "No English subtitle was found" not in dm.kwargs["text"]
    assert await fresh_store.count_autofix_24h(USER) == 0


async def test_a_failed_read_just_after_the_deadline_waits_one_more_tick(
        fresh_store, tmp_db_path):
    bz = FakeBazarr()
    ctx = _poll_ctx(fresh_store, bz)
    sid, _ = await _started(fresh_store)
    await sfx.poll_subtitle_searches(ctx)             # a good read earlier
    bz.read_error = TransientAPIError("down", service="Bazarr")
    _expire(tmp_db_path, sid, minutes=0)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()
    bz.read_error = None
    bz.movie_subs[60] = (1, [sub("en")])              # it turned up meanwhile
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    (dm,) = ctx.bot.send_message.await_args_list
    assert "Subtitle fix complete" in dm.kwargs["text"]


async def test_a_read_that_still_fails_after_the_grace_says_the_check_could_not_be_made_even_if_an_earlier_read_worked(
        fresh_store, tmp_db_path):
    bz = FakeBazarr()
    ctx = _poll_ctx(fresh_store, bz)
    sid, _ = await _started(fresh_store)
    await sfx.poll_subtitle_searches(ctx)             # a good read earlier
    bz.read_error = TransientAPIError("down", service="Bazarr")
    _expire(tmp_db_path, sid, minutes=5)
    await sfx.poll_subtitle_searches(ctx)
    (dm,) = ctx.bot.send_message.await_args_list
    assert "Couldn't check" in dm.kwargs["text"]
    assert "No English subtitle was found" not in dm.kwargs["text"]
    assert await fresh_store.count_autofix_24h(USER) == 0


async def test_with_no_daily_limit_the_timeout_message_does_not_promise_a_given_back_use(
        fresh_store, tmp_db_path):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    sid, _ = await _started(fresh_store)
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    (dm,) = ctx.bot.send_message.await_args_list
    assert "given back" not in dm.kwargs["text"]


async def test_the_admins_timed_out_search_is_not_marked_refunded_and_offers_no_ask_the_admin(
        fresh_store, tmp_db_path):
    ctx = _poll_ctx(fresh_store, FakeBazarr(), admin=USER)
    sid, event = await _started(fresh_store, user=USER)
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    with sqlite3.connect(tmp_db_path) as c:
        assert c.execute("SELECT refunded, outcome FROM autofix_events "
                         "WHERE id = ?", (event,)).fetchone() == (0, "timeout")
    (dm,) = ctx.bot.send_message.await_args_list
    assert "given back" not in dm.kwargs["text"]
    data = [d for _, d in _buttons(dm.kwargs["reply_markup"])]
    assert not any(d.startswith(ASK_ADMIN + ":") for d in data)


async def test_a_reporters_timed_out_search_offers_ask_the_admin(
        fresh_store, tmp_db_path):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    sid, _ = await _started(fresh_store)
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    (dm,) = ctx.bot.send_message.await_args_list
    data = [d for _, d in _buttons(dm.kwargs["reply_markup"])]
    assert f"{ASK_ADMIN}:88" in data


async def test_a_search_started_by_the_report_flow_that_times_out_gives_the_days_use_back(
        fresh_store, tmp_db_path):
    ctx = await _wire(fresh_store, limit=1)
    await _run_fix(ctx)
    assert await fresh_store.count_autofix_24h(USER) == 1
    (row,) = await fresh_store.list_pending_subtitle_searches()
    _expire(tmp_db_path, row.id)
    poll = _poll_ctx(fresh_store, ctx.bot_data["bazarr"])
    await sfx.poll_subtitle_searches(poll)
    assert await fresh_store.count_autofix_24h(USER) == 0
    assert (await fresh_store.recent_fix_event("movie", 600)).outcome == "timeout"


async def test_an_unreadable_deadline_counts_as_passed(fresh_store, tmp_db_path):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    await _started(fresh_store)
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("UPDATE pending_subtitle_searches SET timeout_at = 'junk'")
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_client_closed_by_a_reload_mid_check_leaves_the_search_for_the_next_tick(
        fresh_store):
    bz = FakeBazarr()
    bz.read_error = RuntimeError("client closed")
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.read_error = None
    ctx.bot_data["bazarr"] = FakeBazarr()    # the reloaded client
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("en")])
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_with_no_subtitle_client_the_search_waits_and_then_times_out(
        fresh_store, tmp_db_path):
    ctx = _poll_ctx(fresh_store, None)
    sid, _ = await _started(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    _expire(tmp_db_path, sid, minutes=5)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_two_ticks_on_one_search_notify_once(fresh_store):
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en")])
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store)
    (row,) = await fresh_store.list_pending_subtitle_searches()
    await asyncio.gather(sfx._tick_one(ctx, row), sfx._tick_one(ctx, row))
    assert ctx.bot.send_message.await_count == 1
    assert ctx.bot_data["seerr"].add_issue_comment.await_count == 1


async def test_a_slow_tick_is_not_run_twice_at_once(fresh_store):
    gate = asyncio.Event()
    bz = FakeBazarr()
    real = bz.get_movie_subtitles
    reads = 0

    async def slow(ids):
        nonlocal reads
        reads += 1
        await gate.wait()
        return await real(ids)

    bz.get_movie_subtitles = slow
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store)
    first = asyncio.create_task(sfx.poll_subtitle_searches(ctx))
    await asyncio.sleep(0.01)
    await sfx.poll_subtitle_searches(ctx)    # skips the row in flight
    gate.set()
    await first
    assert reads == 1


async def test_a_failed_card_edit_or_comment_still_sends_the_dm(fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en")])
    ctx = _poll_ctx(fresh_store, bz)
    ctx.bot.edit_message_text.side_effect = RuntimeError("gone")
    ctx.bot_data["seerr"].add_issue_comment.side_effect = RuntimeError("down")
    await _started(fresh_store, message_id=77)
    await sfx.poll_subtitle_searches(ctx)
    ctx.bot.send_message.assert_awaited_once()


async def _assert_stopped_because_the_file_changed(ctx, store, word="search"):
    """A search or replace gives the use back; a sync (which may have run)
    keeps it."""
    assert await store.list_pending_subtitle_searches() == []
    kept = word == "sync"
    assert await store.count_autofix_24h(USER) == (1 if kept else 0)
    (dm,) = ctx.bot.send_message.await_args_list
    text = dm.kwargs["text"]
    assert f"changed, so I stopped waiting for the {word}" in text
    assert "No English subtitle was found" not in text
    assert ("given back" in text) is not kept
    (comment,) = ctx.bot_data["seerr"].add_issue_comment.await_args_list
    assert "file changed" in comment.args[1]
    assert "was found" not in comment.args[1]
    recent = await store.recent_fix_event("movie", 600)
    assert recent.outcome == "failed"


async def test_a_title_the_service_no_longer_lists_stops_the_search_neutrally_and_gives_the_use_back(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, message_id=77)
    bz.movie_subs.clear()
    await sfx.poll_subtitle_searches(ctx)
    await _assert_stopped_because_the_file_changed(ctx, fresh_store)


async def test_a_file_that_is_gone_stops_the_search_neutrally_and_gives_the_use_back(
        fresh_store):
    await _link(fresh_store, USER)
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    await _started(fresh_store, file_marker="a.mkv|100")
    ctx.bot_data["radarr"].movie_new_file.return_value = None
    await sfx.poll_subtitle_searches(ctx)
    await _assert_stopped_because_the_file_changed(ctx, fresh_store)


async def test_a_replaced_file_stops_the_search_neutrally_and_gives_the_use_back(
        fresh_store):
    await _link(fresh_store, USER)
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    await _started(fresh_store, file_marker="a.mkv|100")
    ctx.bot_data["radarr"].movie_new_file.return_value = ("b.mkv", 100)
    await sfx.poll_subtitle_searches(ctx)
    await _assert_stopped_because_the_file_changed(ctx, fresh_store)


async def test_a_replaced_episode_file_stops_the_search_too(fresh_store):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    await _row(fresh_store, item_kind="episode", item_id=70,
               file_marker="a.mkv|100")
    ctx.bot_data["sonarr"].episode_new_file.return_value = (1, ("b.mkv", 5))
    ctx.bot_data["bazarr"].episode_subs[70] = []
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    (dm,) = ctx.bot.send_message.await_args_list
    assert ("changed, so I stopped waiting for the search"
            in dm.kwargs["text"])


async def test_the_same_file_keeps_the_search_going(fresh_store):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    await _started(fresh_store, file_marker="a.mkv|100")
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


async def test_a_file_check_that_fails_does_not_stop_the_search(fresh_store):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    await _started(fresh_store, file_marker="a.mkv|100")
    ctx.bot_data["radarr"].movie_new_file.side_effect = RuntimeError("down")
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


async def test_the_poller_is_scheduled_every_minute_at_startup(monkeypatch):
    from tests.test_flows_across_chats import _Rig
    rig = _Rig(monkeypatch)
    jobs = rig.app.job_queue.get_jobs_by_name("subtitle_fix_poller")
    assert len(jobs) == 1
    assert jobs[0].trigger.interval.total_seconds() == 60


# --- the follow-up job waits for a search -------------------------------------


async def test_the_ticket_follow_up_waits_while_a_subtitle_search_is_pending(
        fresh_store):
    from bot import ticket_followup_job as job
    from const import db_time
    await fresh_store.add_ticket_followup(
        ticket_id=88, user_id=USER, chat_id=1, label="A Movie",
        filed_at=db_time(datetime.now(timezone.utc) - timedelta(days=30)),
        autofix_ran=True)
    await _row(fresh_store, ticket_id=88)
    seerr = SimpleNamespace(get_issue=AsyncMock())
    settings = SimpleNamespace(followup_delay_days=1, autoclose_days=7,
                               ticket_followups_enabled=True)
    app = SimpleNamespace(bot_data={
        "seerr": seerr, "admin_id": ADMIN,
        "settings_store": SimpleNamespace(settings=settings)},
        bot=SimpleNamespace(send_message=AsyncMock()))
    app.bot_data["store"] = fresh_store
    (row,) = await fresh_store.list_open_ticket_followups()
    await job._followup_after_autofix(app, fresh_store, row,
                                      datetime.now(timezone.utc))
    seerr.get_issue.assert_not_awaited()


# --- the report flow: the choice --------------------------------------------------


async def test_a_subtitles_ticket_on_one_episode_with_bazarr_offers_the_four_choices_and_no_deletion(
        fresh_store):
    ctx = await _wire(fresh_store, media=SHOW, season=1, episode=2)
    state, _, reply = await _describe(ctx)
    assert state == PICK_SUBTITLE_FIX
    labels = [b[0] for b in _buttons(reply["reply_markup"])]
    assert labels == ["🔎 No subtitles", "Wrong subtitles", "Out of sync",
                      "📨 Report to Admin"]
    assert "delete" not in reply["text"].lower()
    assert "touching the video" in reply["text"]


async def test_a_movie_gets_the_same_choice(fresh_store):
    ctx = await _wire(fresh_store)
    state, _, _ = await _describe(ctx)
    assert state == PICK_SUBTITLE_FIX


async def test_without_bazarr_a_subtitles_ticket_keeps_the_delete_offer(
        fresh_store):
    ctx = await _wire(fresh_store, bazarr=False)
    ctx.bot_data["store"] = SimpleNamespace(
        count_autofix_24h=AsyncMock(return_value=0),
        recent_fix_event=AsyncMock(return_value=None))
    state, _, reply = await _describe(ctx)
    assert state == ticket_flow.OFFER_AUTOFIX
    assert "delete the file" in reply["text"]


async def test_a_whole_season_subtitles_ticket_gets_no_offer_even_with_bazarr(
        fresh_store):
    ctx = await _wire(fresh_store, media=SHOW, season=1, episode=None)
    state, _, _ = await _describe(ctx)
    assert state != PICK_SUBTITLE_FIX
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    _arr_delete_not_called(ctx)


async def test_a_video_ticket_keeps_the_delete_offer_even_with_bazarr(fresh_store):
    ctx = await _wire(fresh_store, issue_type=1)
    state, _, _ = await _describe(ctx)
    assert state == ticket_flow.OFFER_AUTOFIX


async def test_a_reporter_outside_the_allowlist_gets_no_subtitle_offer(
        fresh_store):
    ctx = await _wire(fresh_store)
    ctx.bot_data["autofix_allow_all"] = False
    ctx.bot_data["allowlist"] = set()
    state, _, _ = await _describe(ctx)
    assert state != PICK_SUBTITLE_FIX
    assert ctx.bot_data["bazarr"].movie_searches == []


async def test_a_reporter_at_the_daily_limit_gets_no_subtitle_offer_but_the_admin_does(
        fresh_store):
    ctx = await _wire(fresh_store, limit=1)
    await fresh_store.log_autofix(USER, "movie", 1)
    state, update, _ = await _describe(ctx)
    assert state != PICK_SUBTITLE_FIX
    assert "used your 1 auto-fixes today" in \
        update.effective_message.reply_calls[0]["text"]
    admin_ctx = await _wire(fresh_store, limit=1, admin=True)
    await fresh_store.log_autofix(ADMIN, "movie", 1)
    state, _, _ = await _describe(admin_ctx, user=ADMIN)
    assert state == PICK_SUBTITLE_FIX


async def test_a_fix_that_ran_recently_is_named_above_the_subtitle_choice(
        fresh_store):
    ctx = await _wire(fresh_store)
    await fresh_store.log_autofix(5, "movie", 600, kind=KIND_SUBTITLE_SEARCH)
    _, _, reply = await _describe(ctx)
    assert reply["text"].startswith(
        "⚠️ A subtitle search ran on this title less than an hour ago.")
    assert "same file" not in reply["text"]


async def test_the_daily_allowance_is_shown_on_the_subtitle_choice(fresh_store):
    ctx = await _wire(fresh_store, limit=3)
    _, _, reply = await _describe(ctx)
    assert "(Auto-fixes remaining today: 3)" in reply["text"]


async def test_report_to_admin_files_the_ticket_with_no_fix(fresh_store):
    ctx = await _wire(fresh_store, languages=["en"])
    await _describe(ctx)
    await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:no")
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.count_autofix_24h(USER) == 0


async def test_a_tap_from_an_older_report_is_refused(fresh_store):
    ctx = await _wire(fresh_store, languages=["en"])
    await _describe(ctx)
    state, _ = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx) - 1}:none")
    assert state is None
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()


# --- the language ---------------------------------------------------------------


async def test_a_reporter_with_one_subtitle_language_gets_no_picker_and_one_search(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["fr"])
    await _describe(ctx)
    with patch.object(ticket_flow, "run_arr_action", AsyncMock()) as arr:
        state, _ = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    assert state == ticket_flow.ConversationHandler.END
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "fr", 1)]
    arr.assert_not_awaited()
    _arr_delete_not_called(ctx)


async def test_two_languages_open_a_picker_ordered_user_then_file_then_enabled(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["de", "fr"])
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("es"), sub("fr")])
    ctx.bot_data["bazarr"].languages.append(
        {"code2": "es", "name": "Spanish", "enabled": True})
    await _describe(ctx)
    state, update = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    assert state == PICK_SUBTITLE_LANG
    (edit,) = [e for e in update.callback_query.edits if e.get("reply_markup")]
    codes = [d.split(":")[2] for _, d in _buttons(edit["reply_markup"])
             if d.startswith(TICKET_SUBFIX_LANG)]
    # German and French are the User's, Spanish is on the file, English is
    # the one other enabled language.
    assert sorted(codes[:2]) == ["de", "fr"]
    assert codes[2:] == ["es", "en"]
    assert "xx" not in codes
    assert ctx.bot_data["bazarr"].movie_searches == []


async def test_a_language_the_file_already_has_is_not_searched_and_points_to_report_to_admin(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"], limit=5)
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("en", path="/m/a.en.srt")])
    await _describe(ctx)
    state, update = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    assert state == PICK_SUBTITLE_FIX
    edit = update.callback_query.edits[-1]
    assert "already has English subtitles" in edit["text"]
    assert "Wrong subtitles, Out of sync or Report to Admin" in edit["text"]
    buttons = _buttons(edit["reply_markup"])
    assert [t for t, _ in buttons] == [
        "Wrong subtitles", "Out of sync", "📨 Report to Admin"]
    assert [d for _, d in buttons] == [
        f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:{c}" for c in ("wrong", "sync", "no")]
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.count_autofix_24h(USER) == 0
    # The Report to Admin button on that message still works.
    await _tap(ctx, _buttons(edit["reply_markup"])[-1][1])
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


async def test_a_language_the_file_only_has_built_in_offers_report_to_admin_alone(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"], limit=5)
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("en")])
    await _describe(ctx)
    state, update = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    assert state == PICK_SUBTITLE_FIX
    edit = update.callback_query.edits[-1]
    assert "already has English subtitles" in edit["text"]
    assert "built into the video" in edit["text"]
    assert "Wrong subtitles" not in edit["text"]
    assert "Out of sync" not in edit["text"]
    buttons = _buttons(edit["reply_markup"])
    assert [t for t, _ in buttons] == ["📨 Report to Admin"]
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()


async def test_the_wrong_subtitles_button_on_that_refusal_runs_the_replace_in_the_same_draft(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"], limit=5)
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("en", path="/m/a.en.srt")])
    await _describe(ctx)
    _, update = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    wrong = _buttons(update.callback_query.edits[-1]["reply_markup"])[0][1]
    state, _ = await _tap(ctx, wrong)
    assert state == ticket_flow.ConversationHandler.END
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    assert ctx.bot_data["bazarr"].calls[0][0] in ("blacklist", "delete")


async def test_picking_a_language_the_file_already_has_is_refused_the_same_way(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    ctx.bot_data["bazarr"].movie_subs[60] = (1, [sub("de")])
    await _describe(ctx)
    await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    state, update = await _tap(ctx, f"{TICKET_SUBFIX_LANG}:{_v(ctx)}:de")
    assert state == PICK_SUBTITLE_LANG
    assert "already has German subtitles" in update.callback_query.edits[-1]["text"]
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.count_autofix_24h(USER) == 0


async def test_a_reporter_with_no_language_gets_the_picker_too(fresh_store):
    ctx = await _wire(fresh_store)
    await _describe(ctx)
    state, _ = await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    assert state == PICK_SUBTITLE_LANG


async def test_picking_a_language_starts_the_search_for_that_language(
        fresh_store):
    ctx = await _wire(fresh_store)
    await _describe(ctx)
    await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    state, _ = await _tap(ctx, f"{TICKET_SUBFIX_LANG}:{_v(ctx)}:de")
    assert state == ticket_flow.ConversationHandler.END
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "de", 1)]


async def test_a_language_the_picker_did_not_offer_starts_nothing(fresh_store):
    ctx = await _wire(fresh_store)
    await _describe(ctx)
    await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    state, _ = await _tap(ctx, f"{TICKET_SUBFIX_LANG}:{_v(ctx)}:xx")
    assert state is None
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()
    assert ctx.bot_data["bazarr"].movie_searches == []


async def test_when_no_language_can_be_listed_the_report_goes_to_the_admin_without_a_fix(
        fresh_store):
    ctx = await _wire(fresh_store)
    bz = ctx.bot_data["bazarr"]
    bz.languages = []
    bz.movie_subs[60] = (1, [])
    await _describe(ctx)
    await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    assert bz.movie_searches == [] and await fresh_store.count_autofix_24h(USER) == 0


# --- the Fix itself ------------------------------------------------------------------


async def _run_fix(ctx, user=USER, lang="en", choice=None):
    ctx.user_data["subtitle_lang"] = lang
    if choice is not None:
        ctx.user_data["subtitle_choice"] = choice
    update = make_update(callback_data="x", user_id=user)
    await ticket_flow._submit_ticket_inner(update, ctx, autofix=True)
    return update


def _text(update):
    return "\n".join(c.get("text", "") for c in update.effective_message.reply_calls)


async def test_the_fix_starts_one_search_logs_a_subtitle_search_and_takes_a_daily_slot(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    update = await _run_fix(ctx)
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "en", 1)]
    _arr_delete_not_called(ctx)
    assert await fresh_store.count_autofix_24h(USER) == 1
    event = await fresh_store.recent_fix_event("movie", 600)
    assert (event.kind, event.outcome) == ("subtitle search", "pending")
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert (row.item_kind, row.item_id, row.language, row.language_name,
            row.ticket_id, row.user_id) == ("movie", 60, "en", "English", 88, USER)
    text = _text(update)
    assert "searching for English subtitles" in text
    assert "The video is left alone" in text
    note = ctx.bot_data["seerr"].add_issue_comment.await_args_list[0].args[1]
    assert "was started" in note and "not touched" in note
    followup = await fresh_store.get_ticket_followup(88)
    assert followup.autofix_ran


async def test_the_row_remembers_the_file_the_search_started_on(fresh_store):
    ctx = await _wire(fresh_store)
    ctx.bot_data["radarr"].movie_new_file = AsyncMock(
        return_value=("a.mkv", 100))
    await _run_fix(ctx)
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert row.file_marker == "a.mkv|100"


async def test_a_restart_mid_poll_resumes_the_poll_to_completion(
        fresh_store, tmp_db_path, fresh_token_crypto):
    await _link(fresh_store, USER)
    ctx = await _wire(fresh_store, limit=5)
    await _run_fix(ctx)
    bz = ctx.bot_data["bazarr"]
    await sfx.poll_subtitle_searches(_poll_ctx(fresh_store, bz))   # not yet
    reopened = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    poll = _poll_ctx(reopened, bz)
    bz.movie_subs[60] = (1, [sub("en")])
    await sfx.poll_subtitle_searches(poll)
    assert await reopened.list_pending_subtitle_searches() == []
    (dm,) = poll.bot.send_message.await_args_list
    assert "Subtitle fix complete" in dm.kwargs["text"]
    assert (await reopened.recent_fix_event("movie", 600)).outcome == "complete"


async def test_the_confirmation_message_becomes_the_poll_rows_progress_card(
        fresh_store):
    ctx = await _wire(fresh_store)
    await _run_fix(ctx)
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert row.message_id is not None


async def test_the_fix_at_the_daily_limit_is_refused_like_an_auto_fix_and_starts_nothing(
        fresh_store):
    ctx = await _wire(fresh_store, limit=1)
    await fresh_store.log_autofix(USER, "movie", 1)
    update = await _run_fix(ctx)
    assert "Auto-fix skipped: you've used your 1 auto-fixes today" in _text(update)
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.list_pending_subtitle_searches() == []
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


async def test_a_use_taken_by_an_overlapping_fix_after_the_count_still_refuses_the_search(
        fresh_store):
    ctx = await _wire(fresh_store, limit=1)
    await fresh_store.log_autofix(USER, "movie", 1)
    # The count read says there is room (another submit had not logged yet);
    # the reservation itself finds the limit reached.
    ctx.bot_data["store"] = SimpleNamespace(
        **{n: getattr(fresh_store, n) for n in dir(fresh_store)
           if not n.startswith("__")})
    ctx.bot_data["store"].count_autofix_24h = AsyncMock(return_value=0)
    update = await _run_fix(ctx)
    assert "Subtitle fix skipped: you've used your 1 auto-fixes today" in _text(update)
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.count_autofix_24h(USER) == 1


async def test_the_admin_is_not_limited(fresh_store):
    ctx = await _wire(fresh_store, admin=True)
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = False
    ctx.bot_data["settings_store"].settings.daily_autofix_limit = 1
    for n in range(3):
        await fresh_store.log_autofix(ADMIN, "movie", n)
    await _run_fix(ctx, user=ADMIN)
    assert ctx.bot_data["bazarr"].movie_searches == [(60, "en", 1)]


async def test_a_second_fix_on_a_title_whose_first_is_running_is_refused_by_the_lock(
        fresh_store):
    ctx = await _wire(fresh_store)
    assert try_begin_action(ctx, media_action_key(MOVIE))
    update = await _run_fix(ctx)
    assert "another fix for this title is already running" in _text(update)
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.count_autofix_24h(USER) == 0


async def test_the_lock_is_released_after_the_fix(fresh_store):
    ctx = await _wire(fresh_store)
    await _run_fix(ctx)
    assert try_begin_action(ctx, media_action_key(MOVIE))


async def test_a_search_that_could_not_start_gives_the_use_back_and_files_no_poll_row(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    ctx.bot_data["bazarr"].movie_subs.clear()
    update = await _run_fix(ctx)
    assert "Subtitle fix didn't run" in _text(update)
    assert await fresh_store.count_autofix_24h(USER) == 0
    assert await fresh_store.list_pending_subtitle_searches() == []
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


async def test_a_movie_with_no_file_gives_the_use_back_and_starts_nothing(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    _arr(ctx, movie_file=False)
    update = await _run_fix(ctx)
    assert "Subtitle fix didn't run" in _text(update)
    assert await fresh_store.count_autofix_24h(USER) == 0
    assert ctx.bot_data["bazarr"].movie_searches == []
    assert ctx.bot_data["bazarr"].episode_searches == []
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_second_search_for_the_same_title_and_language_is_refused_while_one_is_pending(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    await _run_fix(ctx)
    again = await _wire(fresh_store, limit=5)
    update = await _run_fix(again)
    assert "already running" in _text(update)
    assert again.bot_data["bazarr"].movie_searches == []
    assert await fresh_store.count_autofix_24h(USER) == 1
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    # Another language on the same title is its own search.
    other = await _wire(fresh_store, limit=5)
    await _run_fix(other, lang="fr")
    assert other.bot_data["bazarr"].movie_searches == [(60, "fr", 1)]


async def test_a_search_whose_answer_was_lost_keeps_the_use_and_is_still_watched(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    ctx.bot_data["bazarr"].search_error = asyncio.TimeoutError()
    update = await _run_fix(ctx)
    assert "couldn't confirm" in _text(update)
    assert await fresh_store.count_autofix_24h(USER) == 1
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    note = ctx.bot_data["seerr"].add_issue_comment.await_args_list[0].args[1]
    assert "may have started" in note


async def test_an_episode_fix_searches_that_episode_and_never_calls_the_delete(
        fresh_store):
    ctx = await _wire(fresh_store, media=SHOW, season=1, episode=2)
    await _run_fix(ctx, lang="fr")
    assert ctx.bot_data["bazarr"].episode_searches == [(7, 70, "fr")]
    _arr_delete_not_called(ctx)
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert (row.item_kind, row.item_id) == ("episode", 70)


async def test_a_reporter_removed_from_the_allowlist_before_the_fix_starts_gets_no_search(
        fresh_store):
    ctx = await _wire(fresh_store)
    ctx.bot_data["autofix_allow_all"] = False
    ctx.bot_data["allowlist"] = set()
    update = await _run_fix(ctx)
    assert "no longer turned on for you" in _text(update)
    assert ctx.bot_data["bazarr"].movie_searches == []


async def test_a_subtitle_language_left_in_the_draft_is_ignored_on_a_video_ticket(
        fresh_store):
    ctx = await _wire(fresh_store, issue_type=1)
    ctx.user_data["subtitle_lang"] = "en"
    update = make_update(callback_data="x", user_id=USER)
    with patch.object(ticket_flow, "run_arr_action", AsyncMock(
            return_value=ticket_flow.FixResult.failed("no"))) as arr:
        await ticket_flow._submit_ticket_inner(update, ctx, autofix=True)
    arr.assert_awaited_once()
    assert ctx.bot_data["bazarr"].movie_searches == []


# --- #100: wrong subtitles and out of sync -------------------------------------

EN_PATH = "/m/a.en.srt"


def _with_en(bz, *subs, history=()):
    """A movie that has a separate English subtitle (and the given history)."""
    bz.movie_subs[60] = (1, list(subs) or [sub("en", path=EN_PATH, size=10,
                                                sid=1)])
    bz.movie_history[60] = list(history)


async def test_a_replace_with_a_matching_history_row_blacklists_it_once_then_searches_once():
    bz = FakeBazarr()
    _with_en(bz, history=[hist(provider="opensubtitlescom", subs_id="abc")])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.STARTED and out.how == "blacklisted"
    assert bz.calls == [
        ("blacklist", "movie", 60, "opensubtitlescom", "abc", "en", EN_PATH),
        ("search", "movie", 60, "en")]


async def test_an_episode_replace_blacklists_with_the_series_and_episode_ids():
    bz = FakeBazarr()
    bz.episode_subs[70] = [sub("en", path="/tv/a.en.srt", size=5, sid=2)]
    bz.episode_history[70] = [hist(path="/tv/a.en.srt", subs_id="e1")]
    out = await sfx.start_replace(_bd(bz), EPISODE_TARGET, "en")
    assert out.how == "blacklisted"
    assert bz.calls == [
        ("blacklist", "episode", 7, 70, "prov", "e1", "en", "/tv/a.en.srt"),
        ("search", "episode", 70, "en")]


async def test_a_replace_with_no_matching_history_row_deletes_once_then_searches_once():
    bz = FakeBazarr()
    # A row for another file, a sync row and a row with no provider id do
    # not identify this subtitle.
    _with_en(bz, history=[hist(path="/m/other.en.srt"),
                          hist(action=5, provider=None, subs_id=None),
                          hist(subs_id=None)])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.STARTED and out.how == "replaced"
    assert bz.calls == [
        ("delete", "movie", 60, "en", False, False, EN_PATH),
        ("search", "movie", 60, "en")]


async def test_a_replace_uses_the_newest_matching_history_row():
    bz = FakeBazarr()
    _with_en(bz, history=[hist(subs_id="new"), hist(subs_id="old")])
    await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert bz.calls[0][4] == "new"


async def test_a_replace_works_on_the_plain_subtitle_and_leaves_the_hearing_impaired_one():
    bz = FakeBazarr()
    _with_en(bz, sub("en", path="/m/hi.srt", hi=True, size=1, sid=1),
             sub("en", path=EN_PATH, size=2, sid=2))
    await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert bz.calls[0][-1] == EN_PATH


async def test_a_replace_with_no_subtitle_in_the_language_writes_nothing():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("fr", path="/m/a.fr.srt")])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []


async def test_a_replace_with_only_a_built_in_or_forced_subtitle_writes_nothing():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en"), sub("en", forced=True, path="/m/f.srt")])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []


async def test_a_replace_on_a_title_with_no_profile_writes_nothing_so_nothing_is_lost():
    bz = FakeBazarr()
    _with_en(bz, history=[hist()])
    bz.movie_subs[60] = (None, bz.movie_subs[60][1])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []
    bz.episode_subs[70] = [sub("en", path="/tv/a.srt")]
    bz.series_profile = (True, None)
    out = await sfx.start_replace(_bd(bz), EPISODE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []


async def test_a_history_read_that_fails_before_any_write_is_a_failure():
    bz = FakeBazarr()
    _with_en(bz)
    bz.history_error = TransientAPIError("down", service="Bazarr")
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []


async def test_a_blacklist_the_service_refuses_is_a_failure_and_no_search_is_sent():
    bz = FakeBazarr()
    _with_en(bz, history=[hist()])
    bz.write_errors["blacklist"] = PermanentAPIError(
        "no", service="Bazarr", status_code=404)
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED
    assert [c[0] for c in bz.calls] == ["blacklist"]


async def test_a_blacklist_whose_answer_was_lost_may_have_landed_and_sends_no_search():
    bz = FakeBazarr()
    _with_en(bz, history=[hist()])
    bz.write_errors["blacklist"] = asyncio.TimeoutError()
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.MAYBE and out.how == ""
    assert [c[0] for c in bz.calls] == ["blacklist"]
    assert "may have been removed" in out.message
    assert "may still find one on its own" in out.message


async def test_a_delete_that_gets_a_5xx_may_have_landed():
    bz = FakeBazarr()
    _with_en(bz)
    bz.write_errors["delete"] = TransientAPIError(
        "boom", service="Bazarr", status_code=500)
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.MAYBE
    assert [c[0] for c in bz.calls] == ["delete"]


async def test_a_search_that_fails_after_the_old_subtitle_was_removed_is_maybe_not_failed():
    bz = FakeBazarr()
    _with_en(bz, history=[hist()])
    bz.search_error = PermanentAPIError("bad", service="Bazarr", status_code=400)
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.MAYBE and out.how == "blacklisted"
    assert "old subtitle was removed" in out.message
    assert "couldn't start a search for a new one" in out.message
    assert "may still find one on its own" in out.message


async def test_the_blacklist_gets_a_longer_wait_than_the_other_calls(monkeypatch):
    waits = []
    real = sfx._bz

    async def spy(coro, *, write=False, deadline=None):
        waits.append((coro.cr_code.co_name, deadline))
        return await real(coro, write=write, deadline=deadline)
    monkeypatch.setattr(sfx, "_bz", spy)
    bz = FakeBazarr()
    _with_en(bz, history=[hist()])
    await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    long_waits = [(name, d) for name, d in waits if d is not None]
    # Only the blacklist call gets its own wait, and it is longer than the
    # one the other calls get.
    assert long_waits == [("blacklist_movie_subtitle",
                           sfx.BLACKLIST_DEADLINE_S)]
    assert sfx.BLACKLIST_DEADLINE_S > sfx.CALL_DEADLINE_S
    assert "start_movie_search" in [name for name, _ in waits]


async def test_a_replace_with_no_subtitle_client_is_a_failure():
    out = await sfx.start_replace(_bd(None), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED


async def test_a_sync_is_sent_once_for_the_file_the_service_reported():
    bz = FakeBazarr()
    _with_en(bz, history=[hist(action=5, provider=None, subs_id=None),
                          hist(action=5, code="fr", provider=None, subs_id=None),
                          hist(action=1)])
    out = await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.STARTED
    assert out.baseline == 1       # one finished sync of English already
    assert bz.calls == [("sync", "movie", 60, "en", EN_PATH, False, False)]


async def test_an_episode_sync_names_the_episode_id_and_kind():
    bz = FakeBazarr()
    bz.episode_subs[70] = [sub("fr", path="/tv/a.fr.srt", hi=True)]
    await sfx.start_sync(_bd(bz), EPISODE_TARGET, "fr")
    assert bz.calls == [("sync", "episode", 70, "fr", "/tv/a.fr.srt", False,
                         True)]


async def test_a_sync_with_no_separate_subtitle_sends_nothing():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en")])         # built in only
    out = await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []


async def test_a_sync_whose_answer_was_lost_may_have_landed_and_a_refusal_did_not():
    bz = FakeBazarr()
    _with_en(bz)
    bz.write_errors["sync"] = asyncio.TimeoutError()
    assert (await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")).status == sfx.MAYBE
    bz.write_errors["sync"] = PermanentAPIError(
        "no", service="Bazarr", status_code=409)
    assert (await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")).status == sfx.FAILED


async def test_a_sync_whose_history_cannot_be_read_sends_nothing():
    bz = FakeBazarr()
    _with_en(bz)
    bz.history_error = RuntimeError("client closed")
    out = await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.FAILED and bz.calls == []


def test_a_subtitle_replaced_in_place_with_a_new_size_or_row_id_counts_as_new_and_a_deletion_does_not():
    before = [sub("en", path="/a.srt", size=10, sid=1)]
    marker = sfx.baseline_marker(before, "en")
    assert not sfx.has_new_separate(before, "en", marker)
    assert not sfx.has_new_separate([], "en", marker)
    assert sfx.has_new_separate([sub("en", path="/a.srt", size=11, sid=1)],
                                "en", marker)
    assert sfx.has_new_separate([sub("en", path="/a.srt", size=10, sid=2)],
                                "en", marker)
    assert sfx.has_new_separate([sub("en", path="/b.srt", size=10, sid=1)],
                                "en", marker)
    # Other languages, forced and built-in subtitles never count.
    assert not sfx.has_new_separate(
        [sub("fr", path="/x.srt"), sub("en", forced=True, path="/f.srt"),
         sub("en")], "en", marker)


# The poller for a replace and a sync

async def _replace_row(store, *, size=10, **kw):
    """A pending replace that started with one English subtitle."""
    marker = sfx.baseline_marker(
        [sub("en", path=EN_PATH, size=size, sid=1)], "en")
    return await _started(store, kind=KIND_SUBTITLE_REPLACE, marker=marker,
                          **kw)


async def test_a_replace_is_done_when_the_subtitle_is_replaced_in_place_with_a_new_size(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz)
    ctx = _poll_ctx(fresh_store, bz)
    await _replace_row(fresh_store, message_id=77)
    await sfx.poll_subtitle_searches(ctx)             # unchanged
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=99, sid=1)])
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    (edit,) = ctx.bot.edit_message_text.await_args_list
    assert "English subtitles were replaced" in edit.kwargs["text"]
    (comment,) = ctx.bot_data["seerr"].add_issue_comment.await_args_list
    assert "replaced with a new one" in comment.args[1]
    (dm,) = ctx.bot.send_message.await_args_list
    assert "has new English subtitles" in dm.kwargs["text"]
    assert "Did this resolve the problem?" in dm.kwargs["text"]
    assert (await fresh_store.recent_fix_event("movie", 600)).outcome == "complete"


async def test_a_replace_is_not_done_when_the_old_subtitle_is_only_deleted(
        fresh_store):
    bz = FakeBazarr()
    _with_en(bz)
    ctx = _poll_ctx(fresh_store, bz)
    await _replace_row(fresh_store)
    bz.movie_subs[60] = (1, [])
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


async def test_a_replace_that_finds_nothing_new_times_out_and_gives_the_use_back(
        fresh_store, tmp_db_path):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz)
    ctx = _poll_ctx(fresh_store, bz)
    sid, _ = await _replace_row(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.count_autofix_24h(USER) == 0
    recent = await fresh_store.recent_fix_event("movie", 600)
    assert (recent.kind, recent.outcome) == ("subtitle replace", "timeout")
    (dm,) = ctx.bot.send_message.await_args_list
    assert "No new English subtitle was found" in dm.kwargs["text"]
    assert "given back" in dm.kwargs["text"]


async def test_a_file_that_changed_mid_replace_ends_it_as_a_replacement_stopped_with_the_use_back(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz)
    ctx = _poll_ctx(fresh_store, bz)
    await _replace_row(fresh_store, file_marker="a.mkv|100")
    ctx.bot_data["radarr"].movie_new_file.return_value = ("b.mkv", 1)
    await sfx.poll_subtitle_searches(ctx)
    await _assert_stopped_because_the_file_changed(ctx, fresh_store,
                                                   "replacement")


async def _sync_row(store, *, baseline=0, path=EN_PATH, **kw):
    """A pending sync of the subtitle file at `path`."""
    return await _started(store, kind=KIND_SUBTITLE_SYNC, baseline=baseline,
                          minutes=15, marker=sfx.sync_marker(path), **kw)


async def test_a_sync_is_done_when_a_new_finished_sync_shows_in_the_history(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz, history=[hist(action=5, provider=None, subs_id=None)])
    ctx = _poll_ctx(fresh_store, bz)
    await _sync_row(fresh_store, baseline=1, message_id=77)
    await sfx.poll_subtitle_searches(ctx)             # same count as before
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.movie_history[60] = [hist(action=5, provider=None, subs_id=None),
                            hist(action=5, provider=None, subs_id=None)]
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    (edit,) = ctx.bot.edit_message_text.await_args_list
    assert "English subtitles were synced" in edit.kwargs["text"]
    (dm,) = ctx.bot.send_message.await_args_list
    assert "were synced" in dm.kwargs["text"]
    assert (await fresh_store.recent_fix_event("movie", 600)).kind == "subtitle sync"


async def test_a_sync_of_another_language_or_a_download_does_not_finish_a_sync(
        fresh_store):
    bz = FakeBazarr()
    _with_en(bz, history=[hist(action=5, code="fr", provider=None, subs_id=None),
                          hist(action=1)])
    ctx = _poll_ctx(fresh_store, bz)
    await _sync_row(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1


async def test_a_sync_with_no_new_history_by_the_deadline_says_it_could_not_be_confirmed_and_keeps_the_use(
        fresh_store, tmp_db_path):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz)
    ctx = _poll_ctx(fresh_store, bz)
    sid, _ = await _sync_row(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.count_autofix_24h(USER) == 1
    (dm,) = ctx.bot.send_message.await_args_list
    text = dm.kwargs["text"]
    assert "couldn't confirm" in text and "15 minutes" in text
    assert "given back" not in text
    (comment,) = ctx.bot_data["seerr"].add_issue_comment.await_args_list
    assert "not confirmed within 15 minutes" in comment.args[1]


async def test_a_history_read_that_fails_leaves_a_sync_for_the_next_tick(
        fresh_store):
    bz = FakeBazarr()
    _with_en(bz)
    bz.history_error = RuntimeError("client closed")
    ctx = _poll_ctx(fresh_store, bz)
    await _sync_row(fresh_store)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()
    bz.history_error = None
    bz.movie_history[60] = [hist(action=5, provider=None, subs_id=None)]
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_file_that_is_gone_mid_sync_ends_it_neutrally_and_keeps_the_use_like_a_sync_timeout(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz)
    ctx = _poll_ctx(fresh_store, bz)
    await _sync_row(fresh_store, file_marker="a.mkv|100")
    ctx.bot_data["radarr"].movie_new_file.return_value = None
    await sfx.poll_subtitle_searches(ctx)
    await _assert_stopped_because_the_file_changed(ctx, fresh_store, "sync")


async def test_the_replace_and_sync_messages_never_name_a_service(
        fresh_store, tmp_db_path):
    await _link(fresh_store, USER)
    shown = []
    plain = [sub("en", path=EN_PATH, size=10, sid=1)]
    for kind in (KIND_SUBTITLE_REPLACE, KIND_SUBTITLE_SYNC):
        bz = FakeBazarr()
        _with_en(bz, history=[hist(action=5, provider=None, subs_id=None)])
        ctx = _poll_ctx(fresh_store, bz)
        if kind == KIND_SUBTITLE_REPLACE:
            await _replace_row(fresh_store, message_id=77)
            bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=99, sid=1)])
        else:
            await _sync_row(fresh_store, message_id=77)
        await sfx.poll_subtitle_searches(ctx)
        assert await fresh_store.list_pending_subtitle_searches() == []
        shown += [c.kwargs["text"] for c in ctx.bot.send_message.await_args_list
                  + ctx.bot.edit_message_text.await_args_list]
        shown += [c.args[1] for c in
                  ctx.bot_data["seerr"].add_issue_comment.await_args_list]
        # And the timeout wording of each kind: a row whose marker holds the
        # title as it is now, so nothing new shows and it really times out.
        marker = (sfx.baseline_marker(plain, "en")
                  if kind == KIND_SUBTITLE_REPLACE
                  else sfx.sync_marker(EN_PATH))
        sid2, _ = await _started(fresh_store, kind=kind, message_id=78,
                                 marker=marker)
        _expire(tmp_db_path, sid2)
        bz.movie_history[60] = []
        bz.movie_subs[60] = (1, plain)
        ctx2 = _poll_ctx(fresh_store, bz)
        await sfx.poll_subtitle_searches(ctx2)
        assert await fresh_store.list_pending_subtitle_searches() == []
        recent = await fresh_store.recent_fix_event("movie", 600)
        assert recent.outcome == "timeout"
        timed_out = [c.kwargs["text"] for c in
                     ctx2.bot.send_message.await_args_list]
        assert timed_out and all("minutes" in t for t in timed_out)
        shown += timed_out
        shown += [c.kwargs["text"] for c in ctx2.bot.edit_message_text.await_args_list]
        shown += [c.args[1] for c in
                  ctx2.bot_data["seerr"].add_issue_comment.await_args_list]
    # And what a Reporter reads when a fix starts (or may have), for every
    # choice and way a replace begins, and when there is nothing to fix.
    for choice in sfx.FIX_KIND_FOR_CHOICE:
        for status, how in ((sfx.STARTED, ""), (sfx.STARTED, "blacklisted"),
                            (sfx.STARTED, "replaced"), (sfx.MAYBE, "")):
            lines, note = sfx.started_text(
                choice, sfx.StartOutcome(status, "maybe text", how=how),
                "English")
            shown += [*lines, note]
    shown += [sfx._UNREACHABLE, sfx._NOT_SET_UP, sfx._UNCONFIRMED,
              sfx._REPLACE_UNCONFIRMED, sfx._SEARCH_AFTER_REMOVAL,
              sfx._SEARCH_AFTER_REMOVAL_UNSURE, sfx._SYNC_UNCONFIRMED,
              sfx._NO_SEPARATE_STARTED, sfx.no_separate_text("English", "none"),
              sfx.no_separate_text("English", "builtin")]
    assert len(shown) >= 30
    for text in shown:
        for name in ("Bazarr", "Radarr", "Sonarr", "Seerr"):
            assert name not in text


async def test_a_row_made_before_the_fix_kind_column_reads_as_a_search(
        tmp_db_path, fresh_token_crypto):
    with sqlite3.connect(tmp_db_path) as c:
        c.execute("""CREATE TABLE pending_subtitle_searches (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, item_kind TEXT NOT NULL,
            item_id INTEGER NOT NULL, language TEXT NOT NULL,
            language_name TEXT NOT NULL DEFAULT '',
            baseline INTEGER NOT NULL DEFAULT 0,
            label TEXT NOT NULL DEFAULT '', ticket_id INTEGER NOT NULL,
            ticket_url TEXT NOT NULL DEFAULT '',
            started_at TEXT NOT NULL DEFAULT (datetime('now')),
            timeout_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            event_id INTEGER, message_id INTEGER,
            reply_markup TEXT NOT NULL DEFAULT '',
            file_marker TEXT NOT NULL DEFAULT '')""")
        c.execute("INSERT INTO pending_subtitle_searches (chat_id, user_id, "
                  "item_kind, item_id, language, ticket_id, timeout_at) "
                  "VALUES (1, 2, 'movie', 60, 'en', 88, datetime('now'))")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    (row,) = await store.list_pending_subtitle_searches()
    assert (row.fix_kind, row.baseline_marker) == ("subtitle search", "")


# the report flow: wrong subtitles and out of sync

async def _choose(ctx, choice, user=USER):
    await _describe(ctx, user=user)
    return await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:{choice}", user)


async def test_wrong_subtitles_with_the_users_one_language_files_the_ticket_blacklists_and_searches(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"], limit=5)
    bz = ctx.bot_data["bazarr"]
    _with_en(bz, history=[hist(provider="opensubtitlescom", subs_id="abc")])
    state, update = await _choose(ctx, "wrong")
    assert state == ticket_flow.ConversationHandler.END
    assert bz.calls == [
        ("blacklist", "movie", 60, "opensubtitlescom", "abc", "en", EN_PATH),
        ("search", "movie", 60, "en")]
    _arr_delete_not_called(ctx)
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    event = await fresh_store.recent_fix_event("movie", 600)
    assert (event.kind, event.outcome) == ("subtitle replace", "pending")
    assert await fresh_store.count_autofix_24h(USER) == 1
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert row.fix_kind == "subtitle replace"
    assert json.loads(row.baseline_marker) == {
        "hi": False, "ids": [f"{EN_PATH}|10|1"]}
    text = _text(update)
    assert ("removed the English subtitle and marked it so it won't be "
            "picked again") in text
    assert "blacklist" not in text
    note = ctx.bot_data["seerr"].add_issue_comment.await_args_list[0].args[1]
    assert "blacklist" not in note and "won't be picked again" in note
    assert "The video is left alone" in text


async def test_wrong_subtitles_with_no_history_row_says_removed_and_searching_not_replaced(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"])
    bz = ctx.bot_data["bazarr"]
    _with_en(bz)
    _, update = await _choose(ctx, "wrong")
    assert [c[0] for c in bz.calls] == ["delete", "search"]
    text = _text(update)
    assert ("removed the English subtitle and started a search for a new "
            "one") in text
    assert "replaced" not in text and "blacklisted" not in text
    note = ctx.bot_data["seerr"].add_issue_comment.await_args_list[0].args[1]
    assert ("was removed and a search for a new one was started" in note
            and "replaced" not in note and "blacklist" not in note)


async def test_out_of_sync_files_the_ticket_and_sends_one_sync_for_the_reported_path(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"], limit=5)
    bz = ctx.bot_data["bazarr"]
    _with_en(bz, history=[hist(action=5, provider=None, subs_id=None)])
    state, update = await _choose(ctx, "sync")
    assert state == ticket_flow.ConversationHandler.END
    assert bz.calls == [("sync", "movie", 60, "en", EN_PATH, False, False)]
    event = await fresh_store.recent_fix_event("movie", 600)
    assert event.kind == "subtitle sync"
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert (row.fix_kind, row.baseline) == ("subtitle sync", 1)
    window = (datetime.fromisoformat(row.timeout_at)
              - datetime.fromisoformat(row.started_at))
    assert window == timedelta(minutes=15)
    assert "sync started for the English subtitles" in _text(update)
    assert "15 minutes" in _text(update)


async def test_an_episode_out_of_sync_sends_the_episode_sync(fresh_store):
    ctx = await _wire(fresh_store, media=SHOW, season=1, episode=2,
                      languages=["fr"])
    bz = ctx.bot_data["bazarr"]
    bz.episode_subs[70] = [sub("fr", path="/tv/a.fr.srt")]
    await _choose(ctx, "sync")
    assert bz.calls == [("sync", "episode", 70, "fr", "/tv/a.fr.srt", False,
                         False)]


async def test_a_language_with_no_subtitle_on_the_file_offers_no_subtitles_or_report_to_admin_and_writes_nothing(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"], limit=5)
    bz = ctx.bot_data["bazarr"]
    for choice in ("wrong", "sync"):
        ctx.user_data.pop("subtitle_choice", None)
        state, update = await _choose(ctx, choice)
        assert state == PICK_SUBTITLE_FIX
        edit = update.callback_query.edits[-1]
        assert "no English subtitles to fix" in edit["text"]
        assert [t for t, _ in _buttons(edit["reply_markup"])] == [
            "🔎 No subtitles", "📨 Report to Admin"]
    assert bz.calls == []
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()
    assert await fresh_store.count_autofix_24h(USER) == 0


async def test_a_built_in_only_subtitle_is_refused_with_report_to_admin_only(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["en"])
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("en")])
    state, update = await _choose(ctx, "wrong")
    assert state == PICK_SUBTITLE_FIX
    edit = update.callback_query.edits[-1]
    assert "built into the video" in edit["text"]
    assert [t for t, _ in _buttons(edit["reply_markup"])] == [
        "📨 Report to Admin"]
    assert bz.calls == []


async def test_a_refused_language_can_still_go_to_no_subtitles(fresh_store):
    ctx = await _wire(fresh_store, languages=["fr"])
    bz = ctx.bot_data["bazarr"]
    _, update = await _choose(ctx, "wrong")
    buttons = _buttons(update.callback_query.edits[-1]["reply_markup"])
    state, _ = await _tap(ctx, buttons[0][1])          # No subtitles
    assert state == ticket_flow.ConversationHandler.END
    assert bz.movie_searches == [(60, "fr", 1)]
    assert [c[0] for c in bz.calls] == ["search"]


async def test_report_to_admin_on_a_refused_out_of_sync_files_with_no_fix(
        fresh_store):
    ctx = await _wire(fresh_store, languages=["fr"])
    _, update = await _choose(ctx, "sync")
    buttons = _buttons(update.callback_query.edits[-1]["reply_markup"])
    await _tap(ctx, buttons[1][1])
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    assert ctx.bot_data["bazarr"].calls == []


async def test_the_picker_asks_which_language_is_wrong_and_a_pick_runs_that_fix(
        fresh_store):
    ctx = await _wire(fresh_store)
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("de", path="/m/a.de.srt", size=3, sid=4)])
    bz.movie_history[60] = []
    state, update = await _choose(ctx, "wrong")
    assert state == PICK_SUBTITLE_LANG
    (edit,) = [e for e in update.callback_query.edits if e.get("reply_markup")]
    assert edit["text"] == "Which language has the wrong subtitles?"
    state, _ = await _tap(ctx, f"{TICKET_SUBFIX_LANG}:{_v(ctx)}:de")
    assert state == ticket_flow.ConversationHandler.END
    assert [c[:2] for c in bz.calls] == [("delete", "movie"),
                                          ("search", "movie")]
    assert bz.calls[0][-1] == "/m/a.de.srt"


async def test_the_picker_for_out_of_sync_asks_which_language_is_out_of_sync(
        fresh_store):
    ctx = await _wire(fresh_store)
    _, update = await _choose(ctx, "sync")
    (edit,) = [e for e in update.callback_query.edits if e.get("reply_markup")]
    assert edit["text"] == "Which language is out of sync?"


async def test_picking_a_language_with_no_separate_subtitle_after_wrong_subtitles_is_refused(
        fresh_store):
    ctx = await _wire(fresh_store)
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("de", path="/m/a.de.srt")])
    await _choose(ctx, "wrong")
    state, update = await _tap(ctx, f"{TICKET_SUBFIX_LANG}:{_v(ctx)}:fr")
    assert state == PICK_SUBTITLE_LANG
    assert "no French subtitles to fix" in update.callback_query.edits[-1]["text"]
    assert bz.calls == []
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()


async def test_a_fix_for_a_title_and_language_with_another_pending_is_refused_whatever_its_kind(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    _with_en(ctx.bot_data["bazarr"])
    await _run_fix(ctx, choice="sync")
    for choice in ("wrong", "sync", "none"):
        again = await _wire(fresh_store, limit=5)
        _with_en(again.bot_data["bazarr"])
        update = await _run_fix(again, choice=choice)
        assert "already running" in _text(update)
        assert again.bot_data["bazarr"].calls == []
    assert await fresh_store.count_autofix_24h(USER) == 1
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1


async def test_a_replace_the_service_refuses_gives_the_use_back_and_files_no_row(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    bz = ctx.bot_data["bazarr"]
    _with_en(bz, history=[hist()])
    bz.write_errors["blacklist"] = PermanentAPIError(
        "no", service="Bazarr", status_code=404)
    update = await _run_fix(ctx, choice="wrong")
    assert "Subtitle fix didn't run" in _text(update)
    assert await fresh_store.count_autofix_24h(USER) == 0
    assert await fresh_store.list_pending_subtitle_searches() == []
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


async def test_a_blacklist_whose_answer_was_lost_keeps_the_use_and_is_still_watched(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    bz = ctx.bot_data["bazarr"]
    _with_en(bz, history=[hist()])
    bz.write_errors["blacklist"] = asyncio.TimeoutError()
    update = await _run_fix(ctx, choice="wrong")
    assert "may have been removed" in _text(update)
    assert await fresh_store.count_autofix_24h(USER) == 1
    (row,) = await fresh_store.list_pending_subtitle_searches()
    assert row.fix_kind == "subtitle replace"
    note = ctx.bot_data["seerr"].add_issue_comment.await_args_list[0].args[1]
    assert "may have started" in note


async def test_a_sync_whose_answer_was_lost_keeps_the_use_and_is_still_watched(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    bz = ctx.bot_data["bazarr"]
    _with_en(bz)
    bz.write_errors["sync"] = asyncio.TimeoutError()
    update = await _run_fix(ctx, choice="sync")
    assert "couldn't confirm the sync started" in _text(update)
    assert await fresh_store.count_autofix_24h(USER) == 1
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1


async def test_a_replace_and_a_sync_at_the_daily_limit_write_nothing_to_the_subtitle_service_and_file_no_poll_row_but_the_ticket_is_still_filed(
        fresh_store):
    for choice in ("wrong", "sync"):
        ctx = await _wire(fresh_store, limit=1)
        _with_en(ctx.bot_data["bazarr"])
        await fresh_store.log_autofix(USER, "movie", 1)
        update = await _run_fix(ctx, choice=choice)
        assert "Auto-fix skipped: you've used your 1 auto-fixes today" \
            in _text(update)
        assert ctx.bot_data["bazarr"].calls == []
        ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_replacement_and_a_sync_are_named_in_the_recent_fix_warning(
        fresh_store):
    ctx = await _wire(fresh_store)
    await fresh_store.log_autofix(5, "movie", 600, kind=KIND_SUBTITLE_REPLACE)
    _, _, reply = await _describe(ctx)
    assert reply["text"].startswith(
        "⚠️ A subtitle replacement ran on this title less than an hour ago.")
    assert "same file" not in reply["text"]
    ctx2 = await _wire(fresh_store)
    e = await fresh_store.log_autofix(5, "movie", 600, kind=KIND_SUBTITLE_SYNC)
    await fresh_store.finish_subtitle_search(
        await _row(fresh_store, event_id=e), OUTCOME_TIMEOUT)
    _, _, reply = await _describe(ctx2)
    assert reply["text"].startswith(
        "⚠️ A subtitle sync ran on this title less than an hour ago. "
        "It could not be confirmed.")


async def test_the_submit_message_names_what_each_choice_is_doing(fresh_store):
    for n, (choice, words) in enumerate((("wrong", "replacing the subtitles"),
                                         ("sync", "syncing the subtitles"))):
        ctx = await _wire(fresh_store, languages=["en"] if n == 0 else ())
        _with_en(ctx.bot_data["bazarr"])
        _, update = await _choose(ctx, choice)
        assert any(words in e["text"] for e in update.callback_query.edits)


# --- #100 fix round: robust replace done, sync scope, messages -------------------

def test_a_replace_marker_holds_the_picked_hearing_impaired_flag_and_only_that_slot():
    hi_sub = sub("en", path="/m/hi.srt", hi=True, size=1, sid=2)
    plain = sub("en", path=EN_PATH, size=10, sid=1)
    both = sfx.baseline_marker([hi_sub, plain], "en")
    assert json.loads(both) == {"hi": False, "ids": [f"{EN_PATH}|10|1"]}
    only_hi = sfx.baseline_marker([hi_sub], "en", hi=True)
    assert json.loads(only_hi) == {"hi": True, "ids": ["/m/hi.srt|1|2"]}
    # A changed subtitle of the other flag is not the replaced slot.
    assert not sfx.has_new_separate(
        [plain, sub("en", path="/m/hi.srt", hi=True, size=9, sid=3)], "en",
        both)
    assert sfx.has_new_separate(
        [sub("en", path="/m/hi.srt", hi=True, size=9, sid=3)], "en", only_hi)


async def test_a_replace_remembers_the_picked_flag_and_the_downloads_so_far():
    bz = FakeBazarr()
    _with_en(bz, sub("en", path="/m/hi.srt", hi=True, size=1, sid=2),
             sub("en", path=EN_PATH, size=2, sid=3),
             history=[hist(), hist(subs_id="s-2"), hist(hi=True, subs_id="h"),
                      hist(action=5, provider=None, subs_id=None),
                      hist(code="fr", subs_id="f")])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.baseline == 2          # downloads of the plain English slot
    assert json.loads(out.marker)["hi"] is False


async def test_a_replace_that_comes_back_at_the_same_path_with_no_size_or_id_is_done_by_the_new_download_row(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    bare = sub("en", path=EN_PATH)                  # no size, no row id
    _with_en(bz, bare, history=[hist()])
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, baseline=1,
                   marker=sfx.baseline_marker([bare], "en"))
    await sfx.poll_subtitle_searches(ctx)             # nothing new yet
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.movie_history[60] = [hist(subs_id="s-new"), hist()]
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    recent = await fresh_store.recent_fix_event("movie", 600)
    assert recent.outcome == "complete"


async def test_a_changed_hearing_impaired_subtitle_does_not_finish_a_plain_replace(
        fresh_store):
    bz = FakeBazarr()
    plain = sub("en", path=EN_PATH, size=10, sid=1)
    hi_old = sub("en", path="/m/hi.srt", hi=True, size=1, sid=2)
    marker = sfx.baseline_marker([plain, hi_old], "en")
    # The plain subtitle is gone; the hearing-impaired one changed and was
    # downloaded again.
    _with_en(bz, sub("en", path="/m/hi.srt", hi=True, size=7, sid=5),
             history=[hist(hi=True, subs_id="h2", path="/m/hi.srt")])
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, marker=marker)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


async def test_a_sync_needs_no_language_profile():
    bz = FakeBazarr()
    _with_en(bz)
    bz.movie_subs[60] = (None, bz.movie_subs[60][1])
    out = await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")
    assert out.status == sfx.STARTED
    assert [c[0] for c in bz.calls] == ["sync"]
    bz.episode_subs[70] = [sub("en", path="/tv/a.en.srt")]
    bz.series_profile = (True, None)
    out = await sfx.start_sync(_bd(bz), EPISODE_TARGET, "en")
    assert out.status == sfx.STARTED
    assert [c[0] for c in bz.calls] == ["sync", "sync"]


async def test_a_sync_counts_only_the_finished_syncs_of_the_picked_subtitle_file():
    bz = FakeBazarr()
    _with_en(bz, history=[hist(action=5, provider=None, subs_id=None),
                          hist(action=5, provider=None, subs_id=None,
                               path="/m/other.en.srt")])
    out = await sfx.start_sync(_bd(bz), MOVIE_TARGET, "en")
    assert out.baseline == 1
    assert out.marker == sfx.sync_marker(EN_PATH)


async def test_a_finished_sync_of_a_different_subtitle_file_does_not_finish_a_sync(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz, history=[hist(action=5, provider=None, subs_id=None,
                               path="/m/other.en.srt")])
    ctx = _poll_ctx(fresh_store, bz)
    await _sync_row(fresh_store)
    await sfx.poll_subtitle_searches(ctx)             # an auto-sync elsewhere
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.movie_history[60] = [hist(action=5, provider=None, subs_id=None),
                            *bz.movie_history[60]]
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_search_that_is_refused_after_the_old_subtitle_was_removed_tells_the_reporter_so_and_keeps_watching(
        fresh_store):
    ctx = await _wire(fresh_store, limit=5)
    bz = ctx.bot_data["bazarr"]
    _with_en(bz, history=[hist()])
    bz.search_error = PermanentAPIError("bad", service="Bazarr",
                                        status_code=400)
    update = await _run_fix(ctx, choice="wrong")
    text = _text(update)
    assert "old subtitle was removed" in text
    assert "couldn't start a search for a new one" in text
    assert "may still find one on its own" in text
    assert await fresh_store.count_autofix_24h(USER) == 1
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1


async def test_a_poll_row_that_cannot_be_saved_tells_the_reporter_no_completion_message_will_come(
        fresh_store, monkeypatch):
    ctx = await _wire(fresh_store, limit=5)
    _with_en(ctx.bot_data["bazarr"])
    monkeypatch.setattr(fresh_store, "add_pending_subtitle_search",
                        AsyncMock(side_effect=RuntimeError("disk full")))
    update = await _run_fix(ctx, choice="wrong")
    text = _text(update)
    assert "can't be followed" in text
    assert "No completion message will come" in text
    assert "I'll DM you" not in text


# --- a replace of a hearing-impaired-only slot asks for a plain subtitle -------

def test_a_hearing_impaired_replace_counts_a_new_plain_subtitle_as_new():
    hi_sub = sub("en", path="/m/hi.srt", hi=True, size=1, sid=2)
    marker = sfx.baseline_marker([hi_sub], "en", hi=True)
    assert not sfx.has_new_separate([hi_sub], "en", marker)
    assert sfx.has_new_separate([sub("en", path=EN_PATH, size=5, sid=9)],
                                "en", marker)
    assert not sfx.has_new_separate(
        [sub("en", forced=True, path="/f.srt"), sub("en")], "en", marker)


async def test_a_replace_of_a_hearing_impaired_only_slot_remembers_the_plain_downloads_so_far():
    bz = FakeBazarr()
    _with_en(bz, sub("en", path="/m/hi.srt", hi=True, size=1, sid=2),
             history=[hist(), hist(subs_id="s-2"), hist(hi=True, subs_id="h")])
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert json.loads(out.marker)["hi"] is True
    assert json.loads(out.marker)["plain_downloads"] == 2
    assert out.baseline == 1          # downloads of the hearing-impaired slot


async def test_a_hearing_impaired_replace_is_done_by_a_new_plain_subtitle(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz, sub("en", path=EN_PATH, size=5, sid=9), history=[
        hist(hi=True, subs_id="h")])
    ctx = _poll_ctx(fresh_store, bz)
    marker = sfx.baseline_marker(
        [sub("en", path="/m/hi.srt", hi=True, size=1, sid=2)], "en", hi=True,
        plain_downloads=0)
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, baseline=1,
                   marker=marker)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    assert (await fresh_store.recent_fix_event("movie", 600)).outcome == "complete"


async def test_a_hearing_impaired_replace_is_done_by_a_new_plain_download_row_alone(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    _with_en(bz, sub("en"), history=[hist(subs_id="s-new"),
                           hist(hi=True, subs_id="h")])
    ctx = _poll_ctx(fresh_store, bz)
    marker = sfx.baseline_marker([], "en", hi=True, plain_downloads=0)
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, baseline=1,
                   marker=marker)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_hearing_impaired_replace_ignores_the_plain_downloads_that_were_there_at_the_start(
        fresh_store):
    bz = FakeBazarr()
    _with_en(bz, sub("en"), history=[hist(subs_id="old"),
                           hist(hi=True, subs_id="h")])
    ctx = _poll_ctx(fresh_store, bz)
    marker = sfx.baseline_marker([], "en", hi=True, plain_downloads=1)
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, baseline=1,
                   marker=marker)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1


# --- an episode search reads the series profile as a read -----------------------

async def test_an_episode_search_passes_the_series_profile_it_read():
    bz = FakeBazarr()
    bz.series_profile = (True, 4)
    bz.start_episode_search = AsyncMock()
    out = await sfx.start_search(_bd(bz), EPISODE_TARGET, "fr")
    assert out.status == sfx.STARTED
    bz.start_episode_search.assert_called_once_with(7, 70, "fr", 4)


async def test_a_failed_series_profile_read_is_a_definite_failure_with_no_search_sent():
    bz = FakeBazarr()
    bz.get_series_profile = AsyncMock(
        side_effect=TransientAPIError("down", service="Bazarr", status_code=503))
    out = await sfx.start_search(_bd(bz), EPISODE_TARGET, "fr")
    assert out.status == sfx.FAILED
    assert out.message == sfx._UNREACHABLE
    assert bz.calls == []


async def test_a_series_profile_read_that_times_out_is_a_definite_failure():
    bz = FakeBazarr()
    bz.get_series_profile = AsyncMock(side_effect=asyncio.TimeoutError())
    out = await sfx.start_search(_bd(bz), EPISODE_TARGET, "fr")
    assert out.status == sfx.FAILED and bz.calls == []


@pytest.mark.parametrize("answer", [(False, None), (True, None)])
async def test_an_episode_search_for_a_series_with_no_profile_sends_nothing(answer):
    bz = FakeBazarr()
    bz.series_profile = answer
    out = await sfx.start_search(_bd(bz), EPISODE_TARGET, "fr")
    assert out.status == sfx.FAILED and out.message == sfx._NOT_SET_UP
    assert bz.calls == []


# --- the language check runs after the tap is answered -------------------------


def _slow_check(update, ctx, seen, *, during=None, refusal=None):
    """A stand-in for language_refusal that records what the tap looked like
    while the (slow) check ran: answered, marker held (it is not), message
    edited."""
    q = update.callback_query

    async def check(*a, **k):
        seen.update(answers=len(q.answers),
                    marker="submitting_ticket" in ctx.user_data,
                    edits=[(e["text"], e.get("reply_markup"))
                           for e in q.edits])
        if during is not None:
            await during()
        return refusal
    return patch.object(ticket_flow, "language_refusal", check)


async def _one_language_tap(fresh_store, **kw):
    ctx = await _wire(fresh_store, languages=["fr"], **kw)
    await _describe(ctx)
    update = make_update(
        callback_data=f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none", user_id=USER)
    return ctx, update


async def _picked_tap(fresh_store, **kw):
    ctx = await _wire(fresh_store, **kw)
    await _describe(ctx)
    await _tap(ctx, f"{TICKET_SUBFIX_OFFER}:{_v(ctx)}:none")
    update = make_update(
        callback_data=f"{TICKET_SUBFIX_LANG}:{_v(ctx)}:de", user_id=USER)
    return ctx, update


@pytest.mark.parametrize("path", ["one_language", "picked"])
async def test_the_language_check_runs_after_the_tap_is_answered_with_the_buttons_gone_and_no_marker_held(
        fresh_store, path):
    ctx, update = await (_one_language_tap if path == "one_language"
                         else _picked_tap)(fresh_store)
    handler = (ticket_flow.ticket_subtitle_fix_offer if path == "one_language"
               else ticket_flow.ticket_subtitle_language)
    seen: dict = {}
    with _slow_check(update, ctx, seen):
        state = await handler(update, ctx)
    assert state == ticket_flow.ConversationHandler.END
    assert seen["answers"] == 1 and seen["marker"] is False
    assert seen["edits"] and all(m is None for _, m in seen["edits"])
    assert len(update.callback_query.answers) == 1
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


@pytest.mark.parametrize("path", ["one_language", "picked"])
async def test_a_second_tap_during_the_language_check_files_nothing_more(
        fresh_store, path):
    ctx, update = await (_one_language_tap if path == "one_language"
                         else _picked_tap)(fresh_store)
    handler = (ticket_flow.ticket_subtitle_fix_offer if path == "one_language"
               else ticket_flow.ticket_subtitle_language)
    second: list = []

    async def tap_again():
        if second:
            return
        second.append(None)
        again = make_update(callback_data=update.callback_query.data,
                            user_id=USER)
        second[0] = await handler(again, ctx)
    with _slow_check(update, ctx, {}, during=tap_again):
        first = await handler(update, ctx)
    # The tap that finishes its check second finds the report filed and stops.
    assert second == [ticket_flow.ConversationHandler.END]
    assert first is None
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


@pytest.mark.parametrize("path", ["one_language", "picked"])
async def test_a_newer_report_started_during_the_language_check_files_nothing(
        fresh_store, path):
    ctx, update = await (_one_language_tap if path == "one_language"
                         else _picked_tap)(fresh_store)
    handler = (ticket_flow.ticket_subtitle_fix_offer if path == "one_language"
               else ticket_flow.ticket_subtitle_language)

    async def newer_report():
        ticket_flow._bump_version(ctx)
    with _slow_check(update, ctx, {}, during=newer_report):
        state = await handler(update, ctx)
    assert state is None
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()
    assert ctx.bot_data["bazarr"].movie_searches == []


@pytest.mark.parametrize("path", ["one_language", "picked"])
async def test_a_refused_language_leaves_no_marker(
        fresh_store, path):
    ctx, update = await (_one_language_tap if path == "one_language"
                         else _picked_tap)(fresh_store)
    handler = (ticket_flow.ticket_subtitle_fix_offer if path == "one_language"
               else ticket_flow.ticket_subtitle_language)
    with _slow_check(update, ctx, {},
                     refusal=sfx.Refusal("It already has French.", True)):
        await handler(update, ctx)
    assert "submitting_ticket" not in ctx.user_data
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()


@pytest.mark.parametrize("path", ["one_language", "picked"])
async def test_a_cancel_during_the_language_check_then_a_refusal_files_nothing_and_ends_the_conversation(
        fresh_store, path):
    ctx, update = await (_one_language_tap if path == "one_language"
                         else _picked_tap)(fresh_store)
    handler = (ticket_flow.ticket_subtitle_fix_offer if path == "one_language"
               else ticket_flow.ticket_subtitle_language)
    cancelled: list = []

    async def cancel():
        typed = make_update(text="/cancel", user_id=USER)
        cancelled.append(await ticket_flow.ticket_cancel(typed, ctx))
        cancelled.append(" ".join(
            c["text"] for c in typed.effective_message.reply_calls))
    with _slow_check(update, ctx, {}, during=cancel,
                     refusal=sfx.Refusal("It already has French.", True)):
        state = await handler(update, ctx)
    assert cancelled[0] == ticket_flow.ConversationHandler.END
    assert "Already sending" not in cancelled[1]
    assert state is None
    ctx.bot_data["seerr"].create_issue.assert_not_awaited()
    assert all("It already has French." not in e["text"]
               and "Search context changed" not in e["text"]
               for e in update.callback_query.edits)
    assert "submitting_ticket" not in ctx.user_data


@pytest.mark.parametrize("path", ["one_language", "picked"])
async def test_a_failed_answer_does_not_stop_the_fix(fresh_store, path):
    from telegram.error import BadRequest
    ctx, update = await (_one_language_tap if path == "one_language"
                         else _picked_tap)(fresh_store)
    handler = (ticket_flow.ticket_subtitle_fix_offer if path == "one_language"
               else ticket_flow.ticket_subtitle_language)

    async def late(*a, **k):
        raise BadRequest("Query is too old")
    update.callback_query.answer = late
    state = await handler(update, ctx)
    assert state == ticket_flow.ConversationHandler.END
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()


# --- the Admin reads Admin wording (U12), built-in only languages (U11) ---

async def _run_fix_as(store, user_id):
    bz = FakeBazarr()
    bz.movie_subs[60] = (4, [sub("en")])
    bd = _bd(bz, admin_id=ADMIN)
    return await sfx.run_fix(
        bd, store, user_id=user_id, chat_id=1,
        media={"type": "movie", "tmdb_id": 600}, season=None, episode=None,
        language="en", label="M", ticket_id=5, ticket_url="u",
        choice=sfx.CHOICE_NONE, event_id=None)


async def test_a_refused_fix_tells_the_reporter_their_report_stays_open(fresh_store):
    run = await _run_fix_as(fresh_store, USER)
    assert not run.started
    assert run.message.endswith("Your report stays open for the Admin.")


async def test_a_refused_fix_does_not_tell_the_admin_their_report_stays_open_for_the_admin(
        fresh_store):
    run = await _run_fix_as(fresh_store, ADMIN)
    assert not run.started
    assert "already has English subtitles" in run.message
    assert "for the Admin" not in run.message


def test_the_admin_not_followed_line_does_not_say_to_ask_the_admin():
    assert "Admin" not in sfx.ADMIN_NOT_FOLLOWED_LINE
    assert "ask the Admin" in sfx.NOT_FOLLOWED_LINE


async def test_admin_search_on_a_built_in_only_language_names_it_and_points_nowhere():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en")])
    refusal = await sfx.language_refusal(
        _bd(bz), {"type": "movie", "tmdb_id": 600}, None, None,
        sfx.CHOICE_NONE, "en", admin=True)
    assert "built into the video" in refusal.text
    assert "Use Replace" not in refusal.text and "Sync subtitles" not in refusal.text


async def test_admin_search_on_a_separate_language_still_points_to_replace_or_sync():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", path="/m/a.en.srt")])
    refusal = await sfx.language_refusal(
        _bd(bz), {"type": "movie", "tmdb_id": 600}, None, None,
        sfx.CHOICE_NONE, "en", admin=True)
    assert "Use Replace subtitles or Sync subtitles" in refusal.text


async def test_the_timeout_message_offers_no_leave_it_beside_add_a_comment(
        fresh_store, tmp_db_path):
    ctx = _poll_ctx(fresh_store, FakeBazarr())
    sid, _ = await _started(fresh_store)
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    (dm,) = ctx.bot.send_message.await_args_list
    row = [(b.text, b.callback_data)
           for b in dm.kwargs["reply_markup"].inline_keyboard[0]]
    assert row == [("💬 Add a comment", "resolve:88:no"),
                   ("🙅 No, leave it", "resolve:88:skip")]
