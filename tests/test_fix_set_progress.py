"""A Fix over several episodes paints one percent across the whole set:
an episode with its file back is 100%, one in the queue is at its download's
percent, one not grabbed yet is 0%, divided by the size of the set."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import progress_card
from bot.autofix_poll import _paint_progress, poll_pending_autofixes
from fix_result import parse_queue_records
from store import PendingAutofix
from tests._handler_harness import make_ctx

SERIES = 8


@pytest.fixture(autouse=True)
def _clean_state():
    progress_card._set_floor.clear()
    progress_card._sab_down_until = 0.0
    yield
    progress_card._set_floor.clear()
    progress_card._sab_down_until = 0.0


def _fix(ids, **kw) -> PendingAutofix:
    now = datetime.now(timezone.utc)
    base = dict(
        id=1, chat_id=100, user_id=42, media_type="tv", radarr_movie_id=None,
        sonarr_series_id=SERIES, sonarr_episode_id=ids[0], sonarr_season=None,
        expected_episode_ids=list(ids[1:]), label="Show S01", ticket_id=7,
        ticket_url="http://seerr.example/issues/7", message_id=300,
        action_name="Redownload",
        started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        timeout_at=(now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    base.update(kw)
    return PendingAutofix(**base)


def _rec(episode_id, sizeleft, size=1000, did=None, **extra):
    rec = {"episodeId": episode_id, "size": size, "sizeleft": sizeleft,
           "timeleft": "00:05:00", "downloadId": did or f"nzo_{episode_id}"}
    rec.update(extra)
    return rec


def _setup(records, with_file, ids, sab=None):
    """A ctx whose Sonarr holds `records` in its queue and has a file for
    each id in `with_file`; returns (ctx, fix)."""
    ctx = make_ctx()
    sonarr = ctx.bot_data["sonarr"]
    sonarr.get_queue_progress = AsyncMock(
        return_value=parse_queue_records(records))
    sonarr.get_series_episodes = AsyncMock(return_value=[
        SimpleNamespace(id=i, has_file=i in with_file) for i in ids])
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot_data["sabnzbd"] = sab
    return ctx, _fix(ids)


def _text(ctx) -> str:
    return ctx.bot.edit_message_text.call_args.kwargs["text"]


def _percent(text: str) -> int:
    return int(re.search(r"Replacing - (\d+)%", text).group(1))


async def _paint(ctx, fix):
    await _paint_progress(ctx, ctx.bot_data["store"], fix)


# --- the reported shape ---------------------------------------------------------------


async def test_most_episodes_imported_last_two_nearly_done_reads_the_whole_season():
    """22 of 24 imported, the last two at 99% in the queue: the line counts
    22 of 24 and holds the 99 cap; with 14 imported it reads the season's
    percent, not the queue's."""
    ids = list(range(1, 25))
    ctx, fix = _setup([_rec(23, 10), _rec(24, 10)], set(range(1, 23)), ids)
    await _paint(ctx, fix)
    text = _text(ctx)
    assert _percent(text) == 99          # (22*100 + 99 + 99) / 24, never 100 while two are left
    assert "22 of 24 episodes" in text
    # With 14 imported and the rest waiting, it is far from done.
    progress_card._set_floor.clear()
    ctx, fix = _setup([_rec(15, 500), _rec(16, 900)], set(range(1, 15)), ids)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == round((14 * 100 + 50 + 10) / 24)
    assert "14 of 24 episodes" in _text(ctx)


async def test_n_of_m_done_is_at_least_n_over_m():
    ids = list(range(1, 25))
    ctx, fix = _setup([], set(range(1, 15)), ids)       # 14 done, queue empty
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) >= round(14 / 24 * 100)
    assert "14 of 24 episodes" in _text(ctx)


async def test_episode_not_grabbed_yet_counts_zero():
    ids = [1, 2, 3, 4]
    ctx, fix = _setup([_rec(1, 0)], {2}, ids)     # 1 at 100% queued, 2 done
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 50             # (100 + 100 + 0 + 0) / 4


async def test_nothing_grabbed_and_no_file_still_says_searching():
    ctx, fix = _setup([], set(), [1, 2, 3])
    await _paint(ctx, fix)
    assert "Searching for a replacement" in _text(ctx)


# --- never drops -------------------------------------------------------------------------


async def test_percent_never_drops_when_an_episode_leaves_the_queue_before_its_file_shows():
    ids = [1, 2, 3, 4]
    ctx, fix = _setup([_rec(1, 0), _rec(2, 500)], set(), ids)
    await _paint(ctx, fix)
    first = _percent(_text(ctx))                  # (100 + 50) / 4 = 38
    # Episode 1 left the queue but its file is not seen yet.
    ctx.bot_data["sonarr"].get_queue_progress.return_value = (
        parse_queue_records([_rec(2, 500)]))
    fix.last_progress = ""
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == first


async def test_percent_never_drops_as_episodes_import():
    ids = list(range(1, 7))
    seen = []
    ctx, fix = _setup([_rec(i, 800) for i in range(1, 7)], set(), ids)
    sonarr = ctx.bot_data["sonarr"]
    steps = [
        ([_rec(i, 400) for i in range(1, 7)], set()),
        ([_rec(i, 100) for i in range(2, 7)], {1}),
        ([_rec(i, 600) for i in range(4, 7)], {1, 2, 3}),   # fresh slow ones
        ([], {1, 2, 3, 4}),                                  # rest in limbo
    ]
    await _paint(ctx, fix)
    seen.append(_percent(_text(ctx)))
    for records, files in steps:
        sonarr.get_queue_progress.return_value = parse_queue_records(records)
        sonarr.get_series_episodes.return_value = [
            SimpleNamespace(id=i, has_file=i in files) for i in ids]
        fix.last_progress = ""
        await _paint(ctx, fix)
        seen.append(_percent(_text(ctx)))
    assert seen == sorted(seen)


# --- a season pack, singles and records naming no episode ---------------------------------------------------------------


async def test_season_pack_one_download_over_many_episodes_paints_one_percent():
    ids = [1, 2, 3, 4]
    pack = [_rec(i, 1000, size=4000, did="nzo_pack") for i in ids]
    ctx, fix = _setup(pack, set(), ids)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 75
    assert "0 of 4 episodes" in _text(ctx)


async def test_pack_record_naming_its_episodes_in_a_list_counts_for_each():
    ids = [1, 2, 3]
    rec = {"size": 3000, "sizeleft": 1500, "timeleft": "00:05:00",
           "downloadId": "nzo_pack", "episodes": [{"id": i} for i in ids]}
    ctx, fix = _setup([rec], set(), ids)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 50


async def test_pack_mixed_with_singles():
    ids = [1, 2, 3, 4]
    records = [_rec(1, 1000, size=2000, did="pack"),
               _rec(2, 1000, size=2000, did="pack"),
               _rec(3, 0, did="single")]
    ctx, fix = _setup(records, set(), ids)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == round((50 + 50 + 100 + 0) / 4)


async def test_records_naming_no_episode_apply_to_every_unfinished_episode():
    ids = [1, 2, 3, 4]
    loose = {"size": 1000, "sizeleft": 500, "timeleft": "", "downloadId": "p"}
    ctx, fix = _setup([loose], {1}, ids)
    ctx.bot_data["sonarr"].get_queue_progress.return_value = (
        parse_queue_records([loose]))
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == round((100 + 50 * 3) / 4)


# --- SABnzbd ---------------------------------------------------------------------------------


def _sab(statuses):
    sab = AsyncMock()
    sab.get_items_status.return_value = statuses
    return sab


async def test_sab_percent_wins_for_jobs_it_knows_and_arr_percent_for_others():
    ids = [1, 2, 3, 4]
    records = [_rec(1, 1000), _rec(2, 1000), _rec(3, 500)]   # arr: 0, 0, 50
    sab = _sab({"nzo_1": ("downloading", 80, "0:03:00"),
                "nzo_2": ("downloading", 40, "0:09:00")})
    ctx, fix = _setup(records, set(), ids, sab=sab)
    await _paint(ctx, fix)
    text = _text(ctx)
    assert _percent(text) == round((80 + 40 + 50 + 0) / 4)   # nzo_3 unknown
    assert "~0:09:00 left" in text                            # slowest job


async def test_sab_finished_job_counts_as_downloaded():
    ids = [1, 2]
    sab = _sab({"nzo_1": ("postproc", 100, "Extracting"),
                "nzo_2": ("completed", 100, "")})
    ctx, fix = _setup([_rec(1, 900), _rec(2, 900)], set(), ids, sab=sab)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 99      # 100% downloaded, not yet imported


async def test_sab_failed_job_falls_back_to_the_arr_percent():
    sab = _sab({"nzo_1": ("failed", 100, "")})
    ctx, fix = _setup([_rec(1, 500)], set(), [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 25


async def test_sab_not_configured_uses_the_arr_percent():
    ctx, fix = _setup([_rec(1, 500), _rec(2, 500)], set(), [1, 2], sab=None)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 50


async def test_sab_error_uses_the_arr_percent_and_sets_the_sab_cooldown():
    sab = AsyncMock()
    sab.get_items_status.side_effect = RuntimeError("wedged")
    ctx, fix = _setup([_rec(1, 500), _rec(2, 500)], set(), [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 50
    assert progress_card._sab_down_until > 0


# --- Sonarr's file lookup fails ---------------------------------------------------------------


async def test_file_lookup_failure_leaves_the_card_alone():
    ctx, fix = _setup([_rec(1, 0), _rec(2, 0)], set(), [1, 2])
    ctx.bot_data["sonarr"].get_series_episodes.side_effect = RuntimeError("down")
    fix.last_progress = "⬇️ Replacing - 40% · 0 of 2 episodes"
    await _paint(ctx, fix)
    ctx.bot.edit_message_text.assert_not_awaited()


async def test_episodes_sonarr_no_longer_knows_leave_the_set():
    ctx, fix = _setup([], {1}, [1, 2])
    ctx.bot_data["sonarr"].get_series_episodes.return_value = [
        SimpleNamespace(id=1, has_file=True), SimpleNamespace(id=9, has_file=True)]
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 100
    assert "1 of 1 episodes" in _text(ctx)


# --- one member: as before ------------------------------------------------------------


async def test_single_episode_set_keeps_todays_line_and_makes_no_file_lookup():
    ctx, fix = _setup([_rec(1, 500)], set(), [1])
    await _paint(ctx, fix)
    assert "⬇️ Replacing - 50%" in _text(ctx)
    assert "episodes" not in _text(ctx)
    ctx.bot_data["sonarr"].get_series_episodes.assert_not_awaited()


# --- parsing ------------------------------------------------------------------------------------


def test_parse_queue_records_keeps_each_records_percent_per_episode():
    p = parse_queue_records([
        _rec(1, 250, did="a"),
        {"size": 2000, "sizeleft": 1000, "downloadId": "b",
         "episodes": [{"id": 2}, {"id": 3}]},
        {"size": 1000, "sizeleft": 1000},
    ])
    assert p.episode_records == {1: [(75.0, "a")], 2: [(50.0, "b")],
                                 3: [(50.0, "b")]}
    assert p.loose_records == [(0.0, None)]


# --- SABnzbd states when no job is downloading ----------------------------------------


async def test_postprocessing_job_names_its_stage_where_the_time_left_goes():
    ids = list(range(1, 25))
    sab = _sab({"nzo_23": ("postproc", 100, "Extracting"),
                "nzo_24": ("postproc", 100, "Extracting")})
    ctx, fix = _setup([_rec(23, 900), _rec(24, 900)], set(range(1, 23)), ids,
                      sab=sab)
    await _paint(ctx, fix)
    assert _text(ctx).endswith(
        "⬇️ Replacing - 99% · Post-processing (Extracting)… · 22 of 24 episodes")


async def test_postprocessing_without_a_known_stage_says_post_processing():
    sab = _sab({"nzo_1": ("postproc", 100, "Queued")})
    ctx, fix = _setup([_rec(1, 900)], {2}, [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert "· Post-processing… · 1 of 2 episodes" in _text(ctx)
    assert "📦" not in _text(ctx)


async def test_completed_job_says_importing():
    sab = _sab({"nzo_1": ("completed", 100, "")})
    ctx, fix = _setup([_rec(1, 900)], {2}, [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert "· Importing… · 1 of 2 episodes" in _text(ctx)
    assert "📥" not in _text(ctx)


async def test_postprocessing_wins_over_importing():
    sab = _sab({"nzo_1": ("completed", 100, ""),
                "nzo_2": ("postproc", 100, "Moving")})
    ctx, fix = _setup([_rec(1, 900), _rec(2, 900)], set(), [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert "Post-processing (Moving)…" in _text(ctx)
    assert "Importing" not in _text(ctx)


async def test_a_downloading_job_keeps_the_time_left_and_hides_the_state():
    sab = _sab({"nzo_1": ("downloading", 40, "0:09:00"),
                "nzo_2": ("postproc", 100, "Extracting")})
    ctx, fix = _setup([_rec(1, 900), _rec(2, 900)], set(), [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert "~0:09:00 left" in _text(ctx)
    assert "Post-processing" not in _text(ctx)


async def test_every_known_job_failed_says_the_download_failed():
    sab = _sab({"nzo_1": ("failed", 100, ""), "nzo_2": ("failed", 100, "")})
    ctx, fix = _setup([_rec(1, 500), _rec(2, 500)], set(), [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert _text(ctx).endswith(
        "⬇️ Replacing - 50% · Download failed: waiting for another release… "
        "· 0 of 2 episodes")
    assert "⚠️" not in _text(ctx)


async def test_failed_wording_is_held_back_for_a_queued_job_sab_does_not_know():
    sab = _sab({"nzo_1": ("failed", 100, "")})
    ctx, fix = _setup([_rec(1, 500), _rec(2, 500, did="nzo_other")], set(),
                      [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert "Download failed" not in _text(ctx)
    assert "~00:05:00 left" in _text(ctx)


async def test_failed_wording_is_held_back_for_a_record_with_no_download_id():
    sab = _sab({"nzo_1": ("failed", 100, "")})
    idless = {"episodeId": 2, "size": 1000, "sizeleft": 500, "timeleft": ""}
    ctx, fix = _setup([_rec(1, 500), idless], set(), [1, 2], sab=sab)
    await _paint(ctx, fix)
    assert "Download failed" not in _text(ctx)


# --- the floor survives a restart and does not leak -----------------------------------------


async def test_floor_is_seeded_from_the_stored_set_line_after_a_restart():
    ctx, fix = _setup([_rec(1, 900)], set(), [1, 2])      # would read 5%
    fix.last_progress = "⬇️ Replacing - 60% · ~0:05:00 left · 1 of 2 episodes"
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 60


async def test_an_older_format_stored_line_does_not_seed_the_floor():
    ctx, fix = _setup([_rec(1, 900)], set(), [1, 2])
    fix.last_progress = "⬇️ Replacing - 98% · 2 files"
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 5


async def test_a_stored_line_without_a_percent_does_not_seed_the_floor():
    ctx, fix = _setup([_rec(1, 900)], set(), [1, 2])
    fix.last_progress = "📦 Post-processing… · 1 of 2 episodes"
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 5


async def test_an_existing_floor_entry_is_not_overridden_by_the_stored_line():
    ctx, fix = _setup([_rec(1, 900)], set(), [1, 2])
    progress_card._set_floor[fix.id] = 30
    fix.last_progress = "⬇️ Replacing - 60% · 1 of 2 episodes"
    await _paint(ctx, fix)
    assert _percent(_text(ctx)) == 30


def test_prune_keeps_only_the_given_fixes():
    progress_card._set_floor.update({1: 40, 2: 70, 3: 10})
    progress_card.prune_set_floor({1, 3})
    assert progress_card._set_floor == {1: 40, 3: 10}


async def _poll(pending):
    ctx = make_ctx()
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(return_value=pending)
    await poll_pending_autofixes(ctx)


async def test_each_poll_drops_the_floor_of_a_fix_that_is_no_longer_pending():
    progress_card._set_floor.update({1: 40, 2: 70})
    fix = _fix([1, 2], message_id=None)
    fix.is_complete = AsyncMock(return_value=(False, ""))  # type: ignore[method-assign]
    await _poll([fix])
    assert progress_card._set_floor == {1: 40}


async def test_a_poll_with_nothing_pending_clears_every_floor():
    progress_card._set_floor.update({1: 40, 2: 70})
    await _poll([])
    assert progress_card._set_floor == {}
