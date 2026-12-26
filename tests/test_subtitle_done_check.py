"""A Subtitle fix's replace is done only when a subtitle file in the language
is listed and either a file is new or the history shows a new download:
a new file in the language counts whatever its hearing-impaired mark,
each download is counted once, a replace is not done while no separate
subtitle in the language is listed, and the newest history row for the file,
other than a sync, decides whether it can be blacklisted. The history rows
are shaped like Bazarr's own: its history read lists a download once per
blacklist entry with the same provider subtitle id, a hand upload logs action
4 with provider "manual" and no subtitle id, and a delete logs action 0 with
no provider and no subtitle id."""
from __future__ import annotations

import json

import httpx

from bazarr import HistoryEntry
from bot import subtitle_fix as sfx
from fix_kinds import KIND_SUBTITLE_REPLACE
from tests.test_bazarr_client import _client
from tests.test_subtitle_fix import (EN_PATH, EPISODE_TARGET, MOVIE_TARGET,
                                     USER, FakeBazarr, _bd, _expire, _link,
                                     _poll_ctx, _row, _started, hist, sub)

HI_PATH = "/m/a.en.hi.srt"
EP_PATH = "/tv/s01e02.en.srt"
T1 = "12/20/26 21:00:00"
T2 = "12/26/26 07:00:00"


def row(*, action=1, provider="prov", subs_id="s-1", path=EN_PATH, hi=False,
        when=T1):
    return HistoryEntry(action=action, code2="en", hi=hi, provider=provider,
                        subs_id=subs_id, subtitles_path=path, when=when)


# What Bazarr logs for a hand upload and for a delete that removed the file.
UPLOAD = row(action=4, provider="manual", subs_id=None, when=T2)
DELETE = row(action=0, provider=None, subs_id=None, when=T2)


async def _replace_started(store, outcome, *, item_kind="movie", item_id=60):
    """The poll row a replace with `outcome` files, its event logged on the
    movie, or on episode 2 of season 1 for an episode."""
    where = (("movie", 600) if item_kind == "movie"
             else ("tv", 700, 1, 2))
    event = await store.log_autofix(USER, *where, kind=KIND_SUBTITLE_REPLACE)
    return await _row(store, user_id=USER, item_kind=item_kind,
                      item_id=item_id, baseline=outcome.baseline,
                      event_id=event, fix_kind=KIND_SUBTITLE_REPLACE,
                      baseline_marker=outcome.marker)


async def test_a_hearing_impaired_replacement_of_a_plain_subtitle_completes_the_replace(
        fresh_store):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=10, sid=1)])
    old = row(subs_id="old")
    bz.movie_history[60] = [old]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.how == "blacklisted"
    await _replace_started(fresh_store, out)
    bz.movie_subs[60] = (1, [sub("en", path=HI_PATH, hi=True, size=7, sid=2)])
    bz.movie_history[60] = [row(subs_id="new", path=HI_PATH, hi=True,
                                when=T2), old]
    ctx = _poll_ctx(fresh_store, bz)
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
    (dm,) = ctx.bot.send_message.await_args_list
    assert "has new English subtitles" in dm.kwargs["text"]
    assert (await fresh_store.recent_fix_event("movie", 600)).outcome == "complete"


async def test_a_hearing_impaired_download_at_the_replaced_path_finishes_a_plain_replace_when_the_file_has_no_size_or_id(
        fresh_store):
    bz = FakeBazarr()
    bare = sub("en", path=EN_PATH)
    bz.movie_subs[60] = (1, [bare])
    bz.movie_history[60] = [row(subs_id="old")]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    await _replace_started(fresh_store, out)
    bz.movie_history[60] = [row(subs_id="new", hi=True, when=T2),
                            row(subs_id="old")]
    await sfx.poll_subtitle_searches(_poll_ctx(fresh_store, bz))
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_second_episode_of_a_season_pack_ends_none_found_not_complete(
        fresh_store, tmp_db_path):
    await _link(fresh_store, USER)
    bz = FakeBazarr()
    bz.episode_subs[70] = [sub("en", path=EP_PATH, size=5, sid=3)]
    pack = row(subs_id="pack", path=EP_PATH)
    bz.episode_history[70] = [pack]
    out = await sfx.start_replace(_bd(bz), EPISODE_TARGET, "en")
    assert out.how == "blacklisted"
    sid = await _replace_started(fresh_store, out, item_kind="episode",
                                 item_id=70)
    # The blacklist removed the file; the pack's id is now blacklisted for
    # two episodes, so the history lists the one download twice.
    bz.episode_subs[70] = []
    bz.episode_history[70] = [pack, pack]
    ctx = _poll_ctx(fresh_store, bz)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    _expire(tmp_db_path, sid)
    await sfx.poll_subtitle_searches(ctx)
    (dm,) = ctx.bot.send_message.await_args_list
    assert "No new English subtitle was found" in dm.kwargs["text"]
    assert (await fresh_store.recent_fix_event("tv", 700, 1, 2)).outcome == "timeout"


async def test_a_download_listed_twice_does_not_finish_a_replace_while_the_old_file_stays(
        fresh_store):
    bz = FakeBazarr()
    bare = sub("en", path=EN_PATH)
    bz.movie_subs[60] = (1, [bare])
    old = row(subs_id="old")
    bz.movie_history[60] = [old]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    await _replace_started(fresh_store, out)
    bz.movie_history[60] = [old, old]
    ctx = _poll_ctx(fresh_store, bz)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


async def test_a_replace_is_not_done_while_no_separate_subtitle_in_the_language_is_listed(
        fresh_store):
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=10, sid=1)])
    old = row(subs_id="old")
    bz.movie_history[60] = [old]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    await _replace_started(fresh_store, out)
    # A built-in subtitle is no file; the new row's file is not listed.
    bz.movie_subs[60] = (1, [sub("en")])
    bz.movie_history[60] = [row(subs_id="new", when=T2), old]
    ctx = _poll_ctx(fresh_store, bz)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    ctx.bot.send_message.assert_not_awaited()


def test_one_subtitle_downloaded_at_two_times_counts_twice_and_one_row_listed_twice_counts_once():
    assert sfx.download_count([row(when=T2), row(when=T1)], "en") == 2
    assert sfx.download_count([row(when=T1), row(when=T1)], "en") == 1


def test_a_history_row_with_no_provider_or_no_subtitle_id_is_not_a_download():
    assert sfx.download_count(
        [row(provider=None), row(subs_id=None), DELETE, UPLOAD], "en") == 0
    assert sfx.download_count([row()], "en") == 1


async def test_a_hand_uploaded_subtitle_at_the_same_path_is_deleted_not_an_older_download_blacklisted():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=10, sid=1)])
    bz.movie_history[60] = [UPLOAD, row(subs_id="old")]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.how == "replaced"
    assert bz.calls == [("delete", "movie", 60, "en", False, False, EN_PATH),
                        ("search", "movie", 60, "en")]


async def test_a_sync_row_newer_than_the_download_still_lets_the_download_be_blacklisted():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=10, sid=1)])
    bz.movie_history[60] = [row(action=5, provider=None, subs_id=None,
                                when=T2), row(subs_id="old")]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.how == "blacklisted"
    assert bz.calls[0][4] == "old"


async def test_a_replace_row_whose_marker_has_no_full_subtitle_list_keeps_the_plain_slot_rule(
        fresh_store):
    bz = FakeBazarr()
    marker = json.dumps({"hi": False, "ids": [f"{EN_PATH}|10|1"]})
    # The plain subtitle is gone and the hearing-impaired one changed.
    bz.movie_subs[60] = (1, [sub("en", path=HI_PATH, hi=True, size=7, sid=5)])
    bz.movie_history[60] = [hist(hi=True, subs_id="h2", path=HI_PATH)]
    ctx = _poll_ctx(fresh_store, bz)
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, marker=marker)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=11, sid=6)])
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []


async def test_a_history_read_keeps_each_rows_parsed_time():
    def ep(request):
        return httpx.Response(200, json={"total": 1, "data": [
            {"action": 1, "sonarrEpisodeId": 11, "provider": "p1",
             "subs_id": "s1", "subtitles_path": "/tv/a.en.srt",
             "timestamp": "an hour ago", "parsed_timestamp": T2,
             "language": {"code2": "en", "forced": False, "hi": False}}]})
    client = _client({"/api/episodes/history": ep})
    (entry,) = await client.get_episode_history(11)
    assert entry.when == T2
    await client.close()


async def test_a_delete_row_newer_than_the_download_means_no_blacklist():
    bz = FakeBazarr()
    bz.movie_subs[60] = (1, [sub("en", path=EN_PATH, size=10, sid=1)])
    bz.movie_history[60] = [DELETE, row(subs_id="old")]
    out = await sfx.start_replace(_bd(bz), MOVIE_TARGET, "en")
    assert out.how == "replaced"
    assert bz.calls == [("delete", "movie", 60, "en", False, False, EN_PATH),
                        ("search", "movie", 60, "en")]


def test_a_hand_upload_row_is_never_the_download_to_blacklist():
    assert sfx.match_history([UPLOAD], sub("en", path=EN_PATH)) is None


async def test_an_older_replace_row_counts_a_download_listed_twice_at_the_start_twice(
        fresh_store):
    # Started by an older version: its baseline counted each listed row, so a pack
    # listed twice was 2, and a new download at the same path makes 3 rows.
    bz = FakeBazarr()
    bare = sub("en", path=EN_PATH)
    bz.movie_subs[60] = (1, [bare])
    pack = row(subs_id="pack")
    bz.movie_history[60] = [pack, pack]
    marker = json.dumps({"hi": False, "ids": [sfx._identity(bare)]})
    await _started(fresh_store, kind=KIND_SUBTITLE_REPLACE, baseline=2,
                   marker=marker)
    ctx = _poll_ctx(fresh_store, bz)
    await sfx.poll_subtitle_searches(ctx)
    assert len(await fresh_store.list_pending_subtitle_searches()) == 1
    bz.movie_history[60] = [row(subs_id="new", when=T2), pack, pack]
    await sfx.poll_subtitle_searches(ctx)
    assert await fresh_store.list_pending_subtitle_searches() == []
