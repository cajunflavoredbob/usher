"""Stuck downloads from a Request or a Ticket's Fix: the pure rule, and the
alarm job with fake app clients and a real temporary store."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from bot.alarms import check_alarms, status_section
from bot import stuck_downloads
from bot.autofix_poll import Repeat, _blocklist_on_repeat, _paint_progress
from bot.stuck_downloads import (STUCK_CARD_LINE, check_stuck, detect_stuck,
                                 is_flagged, stuck_ping)
from bot.tickets import apply_fix
from fix_result import FixResult, ReleaseFingerprint
from seerr import IssueListItem
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from radarr import RadarrClient
from sonarr import SonarrClient

from tests._handler_harness import make_ctx, make_update

ADMIN = 999
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)


def _rec(status="warning", state="importBlocked", did="D1", **kw):
    rec = {"trackedDownloadStatus": status, "trackedDownloadState": state,
           "downloadId": did, "title": "Show.S01.1080p-GRP",
           "statusMessages": [{"title": "Show.S01E01.mkv",
                               "messages": ["Found <matching> series via grab"]}]}
    rec.update(kw)
    return rec


# --- the rule ----------------------------------------------------------------

@pytest.mark.parametrize("status,state,want", [
    ("warning", "importBlocked", True),
    ("error", "importPending", True),
    ("Warning", "ImportBlocked", True),
    ("ok", "importPending", False),
    ("warning", "failedPending", False),
    ("error", "failed", False),
    ("", "", False),
    (None, None, False),
])
def test_flag_needs_warning_or_error_and_an_import_state(status, state, want):
    assert is_flagged(_rec(status=status, state=state)) is want


@pytest.mark.parametrize("status,dl_status,want", [
    ("warning", "completed", True),
    ("error", "Completed", True),
    ("warning", "downloading", False),
    ("warning", "paused", False),
    ("warning", None, False),
    ("ok", "completed", False),
])
def test_a_downloading_state_is_flagged_only_when_the_download_is_finished(
        status, dl_status, want):
    rec = _rec(status=status, state="downloading")
    if dl_status is not None:
        rec = dict(rec, status=dl_status)
    assert is_flagged(rec) is want


def test_non_dict_record_is_not_flagged():
    assert is_flagged("x") is False


KEY = ("sonarr", "D1")


@pytest.mark.parametrize("seen_ago,stuck", [
    (None, False),          # first check: clock starts now
    (14 * MIN, False),
    (15 * MIN, True),
    (400 * MIN, True),      # stored time from before a restart still counts
])
def test_stuck_after_fifteen_minutes_from_first_seen(seen_ago, stuck):
    first = {} if seen_ago is None else {KEY: NOW - seen_ago}
    kept, got = detect_stuck([KEY], first, NOW)
    assert (KEY in got) is stuck
    assert kept[KEY] == (NOW if seen_ago is None else NOW - seen_ago)


def test_a_download_not_flagged_this_check_loses_its_clock():
    kept, got = detect_stuck([], {KEY: NOW - 60 * MIN}, NOW)
    assert kept == {} and got == set()


# --- clients -----------------------------------------------------------------

@pytest.mark.parametrize("cls,url,extra", [
    (SonarrClient, "http://sonarr.test", "includeSeries"),
    (RadarrClient, "http://radarr.test", "includeMovie")])
async def test_clients_read_the_whole_queue(cls, url, extra):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[{"downloadId": "x"}])

    c = cls(url, "k")
    c._client = httpx.AsyncClient(base_url=f"{url}/api/v3",
                                  transport=httpx.MockTransport(handler))
    assert await c.get_all_queue_records() == [{"downloadId": "x"}]
    assert seen[0].url.path == "/api/v3/queue/details"
    assert seen[0].url.params[extra] == "true"
    assert "seriesId" not in seen[0].url.params
    assert "movieId" not in seen[0].url.params
    await c.close()


@pytest.mark.parametrize("cls,url,param,extra", [
    (SonarrClient, "http://sonarr.test", "seriesId", "includeSeries"),
    (RadarrClient, "http://radarr.test", "movieId", "includeMovie")])
async def test_clients_read_raw_queue_records(cls, url, param, extra):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[{"downloadId": "x"}])

    c = cls(url, "k")
    c._client = httpx.AsyncClient(base_url=f"{url}/api/v3",
                                  transport=httpx.MockTransport(handler))
    assert await c.get_queue_records(5) == [{"downloadId": "x"}]
    assert seen[0].url.path == "/api/v3/queue/details"
    assert seen[0].url.params[param] == "5" and seen[0].url.params[extra] == "true"
    await c.close()


# --- the job -----------------------------------------------------------------

def _ctx(store, sonarr=None, radarr=None, **settings):
    sonarr = sonarr or SimpleNamespace(get_queue_records=AsyncMock(return_value=[]))
    radarr = radarr or SimpleNamespace(get_queue_records=AsyncMock(return_value=[]))
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={
        "store": store, "sonarr": sonarr, "radarr": radarr, "plex": None})
    cfg = ctx.bot_data["settings_store"].settings
    cfg.alarm_health = False
    cfg.alarm_disk = False
    cfg.alarm_plex = False
    cfg.alarm_stuck = settings.get("alarm_stuck", True)
    cfg.sonarr_url = "http://sonarr.test/"
    cfg.radarr_url = "http://radarr.test"
    ctx.bot.send_message = AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(message_id=500))
    return ctx


def _sent(ctx):
    return ctx.bot.send_message.await_args_list


async def _tv_fix(store, series=10, episode=101, expected=None, user=42):
    return await store.add_pending_autofix(
        chat_id=user, user_id=user, media_type="tv", label="Show S01E01",
        ticket_id=1, ticket_url="http://seerr/issue/1", sonarr_series_id=series,
        sonarr_episode_id=episode, expected_episode_ids=expected or [])


async def _movie_fix(store, movie=7):
    return await store.add_pending_autofix(
        chat_id=42, user_id=42, media_type="movie", label="Film (2020)",
        ticket_id=2, ticket_url="http://seerr/issue/2", radarr_movie_id=movie)


def _sonarr_rec(episode=101, dl_status=None, **kw):
    rec = _rec(seriesId=10, episodeId=episode,
               series={"titleSlug": "show-slug"}, **kw)
    if dl_status is not None:
        rec = dict(rec, status=dl_status)
    return rec


def _sonarr(records):
    return SimpleNamespace(get_queue_records=AsyncMock(return_value=records))


async def _age(store, minutes):
    """Move every stored first-seen back, as if the checks started earlier."""
    old = (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    with store._conn() as c:
        c.execute("UPDATE stuck_downloads SET first_seen = ?", (old,))


async def test_dm_after_fifteen_minutes_with_details_and_page_button(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == []                     # clock just started
    await _age(fresh_store, 16)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    text = call.kwargs["text"]
    assert call.kwargs["chat_id"] == ADMIN
    assert "Show S01E01" in text and "Show.S01.1080p-GRP" in text
    assert "Show.S01E01.mkv" in text
    assert "&lt;matching&gt;" in text and "<matching>" not in text
    button = call.kwargs["reply_markup"].inline_keyboard[-1][0]
    assert button.url == "http://sonarr.test/series/show-slug"


async def test_under_fifteen_minutes_sends_nothing(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW)
    await _age(fresh_store, 10)
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == []


async def test_first_seen_survives_a_restart(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    # a new job run (a restart) reads the stored time
    await check_stuck(_ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()])), NOW)
    rows = await fresh_store.list_stuck_downloads()
    assert rows[0].first_seen == (NOW - 20 * MIN).strftime("%Y-%m-%d %H:%M:%S")
    assert rows[0].admin_msg_id == 500


async def test_season_pack_across_records_and_ticks_gives_one_dm(fresh_store):
    await _tv_fix(fresh_store, expected=[102, 103])
    recs = [_sonarr_rec(episode=e) for e in (101, 102, 103)]
    ctx = _ctx(fresh_store, sonarr=_sonarr(recs))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    await check_stuck(ctx, NOW + 5 * MIN)
    assert len(_sent(ctx)) == 1


async def test_records_for_other_episodes_or_titles_are_ignored(fresh_store):
    await _tv_fix(fresh_store)
    recs = [_sonarr_rec(episode=999),
            _rec(seriesId=77, episodeId=101, did="D2")]
    ctx = _ctx(fresh_store, sonarr=_sonarr(recs))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == [] and await fresh_store.list_stuck_downloads() == []


async def test_record_listing_the_expected_episode_in_episodes_counts(fresh_store):
    await _tv_fix(fresh_store)
    rec = _rec(seriesId=10, episodeId=None, episodes=[{"id": 101}])
    ctx = _ctx(fresh_store, sonarr=_sonarr([rec]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert len(_sent(ctx)) == 1


async def test_a_finished_download_left_downloading_with_a_warning_becomes_stuck(
        fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr(
        [_sonarr_rec(state="downloading", dl_status="completed")]))
    await check_stuck(ctx, NOW - 20 * MIN)
    assert _sent(ctx) == []
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    text = call.kwargs["text"]
    assert call.kwargs["chat_id"] == ADMIN
    assert "Stuck download" in text and "Show S01E01" in text
    assert "Show.S01.1080p-GRP" in text and "Show.S01E01.mkv" in text
    button = call.kwargs["reply_markup"].inline_keyboard[-1][0]
    assert button.url == "http://sonarr.test/series/show-slug"


async def test_a_warning_on_a_download_still_in_progress_never_alarms(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr(
        [_sonarr_rec(state="downloading", dl_status="downloading")]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == []


async def test_ok_and_failed_pending_records_never_alarm(fresh_store):
    await _tv_fix(fresh_store)
    recs = [_sonarr_rec(status="ok", did="A"),
            _sonarr_rec(state="failedPending", did="B")]
    ctx = _ctx(fresh_store, sonarr=_sonarr(recs))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == []


async def test_movie_fix_uses_radarr_and_links_the_movie_page(fresh_store):
    await _movie_fix(fresh_store)
    rec = _rec(movieId=7, did="M1", movie={"tmdbId": 555})
    radarr = SimpleNamespace(get_queue_records=AsyncMock(return_value=[rec]))
    ctx = _ctx(fresh_store, radarr=radarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    assert "Radarr" in call.kwargs["text"]
    assert call.kwargs["reply_markup"].inline_keyboard[-1][0].url == \
        "http://radarr.test/movie/555"
    radarr.get_queue_records.assert_awaited_with(7)


async def test_only_active_fixes_are_asked_about(fresh_store):
    sonarr = _sonarr([])
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW)
    sonarr.get_queue_records.assert_not_awaited()


async def test_cleared_dm_when_the_record_goes_and_row_removed(fresh_store):
    await _tv_fix(fresh_store)
    sonarr = _sonarr([_sonarr_rec()])
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    sonarr.get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    assert len(_sent(ctx)) == 2
    assert "Cleared" in _sent(ctx)[1].kwargs["text"]
    assert await fresh_store.list_stuck_downloads() == []
    await check_stuck(ctx, NOW + 10 * MIN)
    assert len(_sent(ctx)) == 2


async def test_flag_dropping_before_fifteen_minutes_resets_silently(fresh_store):
    await _tv_fix(fresh_store)
    sonarr = _sonarr([_sonarr_rec()])
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 10 * MIN)
    sonarr.get_queue_records.return_value = [_sonarr_rec(status="ok")]
    await check_stuck(ctx, NOW - 5 * MIN)
    assert await fresh_store.list_stuck_downloads() == []
    sonarr.get_queue_records.return_value = [_sonarr_rec()]
    await check_stuck(ctx, NOW)                  # clock restarted
    assert _sent(ctx) == []


async def test_failed_queue_read_changes_nothing(fresh_store):
    await _tv_fix(fresh_store)
    sonarr = _sonarr([_sonarr_rec()])
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    before = await fresh_store.list_stuck_downloads()
    sonarr.get_queue_records.side_effect = httpx.ConnectError("down")
    await check_stuck(ctx, NOW + 5 * MIN)
    assert len(_sent(ctx)) == 1                  # no cleared DM
    assert await fresh_store.list_stuck_downloads() == before


async def test_failed_dm_is_retried_next_check(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    ctx.bot.send_message = AsyncMock(side_effect=RuntimeError("tg down"))
    await check_stuck(ctx, NOW)
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id is None
    ctx.bot.send_message = AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(message_id=9))
    await check_stuck(ctx, NOW + 5 * MIN)
    assert len(_sent(ctx)) == 1


async def test_ended_fix_stops_the_watch_with_a_note(fresh_store):
    fid = await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    await fresh_store.mark_autofix_status(fid, "timeout")
    await check_stuck(ctx, NOW + 5 * MIN)
    assert "(its Fix ended). It may still be stuck." in _sent(ctx)[1].kwargs["text"]
    assert await fresh_store.list_stuck_downloads() == []


# --- the switch and /status --------------------------------------------------

async def test_alarm_job_runs_the_check_and_status_lists_it(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    ctx.bot_data["sonarr"].get_health = AsyncMock(return_value=[])
    ctx.bot_data["sonarr"].get_disk_space = AsyncMock(return_value=[])
    ctx.bot_data["radarr"].get_health = AsyncMock(return_value=[])
    ctx.bot_data["radarr"].get_disk_space = AsyncMock(return_value=[])
    await check_stuck(ctx, datetime.now(timezone.utc) - 20 * MIN)
    await check_alarms(ctx)                      # the job uses the real clock
    assert any("Stuck download" in c.kwargs["text"] for c in _sent(ctx))
    out = await status_section(ctx)
    assert "Stuck downloads" in out and "Show S01E01" in out


async def test_switch_off_means_no_checks_no_dms_and_no_status_line(fresh_store):
    await _tv_fix(fresh_store)
    sonarr = _sonarr([_sonarr_rec()])
    ctx = _ctx(fresh_store, sonarr=sonarr, alarm_stuck=False)
    await check_alarms(ctx)
    sonarr.get_queue_records.assert_not_awaited()
    assert _sent(ctx) == []


async def test_a_cleared_row_whose_dm_failed_alarms_again_when_flagged_again(fresh_store):
    await _tv_fix(fresh_store)
    sonarr = _sonarr([_sonarr_rec()])
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    sonarr.get_queue_records.return_value = []
    ctx.bot.send_message = AsyncMock(side_effect=RuntimeError("tg down"))
    await check_stuck(ctx, NOW + 5 * MIN)          # cleared DM fails, row kept
    ctx.bot.send_message = AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(message_id=7))
    sonarr.get_queue_records.return_value = [_sonarr_rec()]
    await check_stuck(ctx, NOW + 10 * MIN)
    await _age(fresh_store, 30)
    await check_stuck(ctx, NOW + 40 * MIN)
    assert any("Stuck download" in c.kwargs["text"] for c in _sent(ctx))


# --- minor cases left from the detection review --------------------------------

@pytest.fixture(autouse=True)
def _clear_told():
    from bot import stuck_downloads
    stuck_downloads._told.clear()
    yield
    stuck_downloads._told.clear()


async def test_an_unreadable_first_seen_does_not_crash_and_is_repaired(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    with fresh_store._conn() as c:
        c.execute("UPDATE stuck_downloads SET first_seen = 'garbage'")
    await check_stuck(ctx, NOW)                  # no crash
    (row,) = await fresh_store.list_stuck_downloads()
    assert row.first_seen == NOW.strftime("%Y-%m-%d %H:%M:%S")
    assert _sent(ctx) == []
    await check_stuck(ctx, NOW + 16 * MIN)       # the repaired clock runs
    assert len(_sent(ctx)) == 1


async def test_a_missing_admin_id_sends_nothing_and_does_not_crash(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    del ctx.bot_data["admin_id"]
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == []
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id is None


async def test_a_failed_write_after_the_send_does_not_send_the_dm_twice(
        fresh_store, monkeypatch):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    real = fresh_store.set_stuck_admin_msg
    monkeypatch.setattr(fresh_store, "set_stuck_admin_msg",
                        AsyncMock(side_effect=RuntimeError("db locked")))
    await check_stuck(ctx, NOW)                  # DM out, write fails
    assert len(_sent(ctx)) == 1
    monkeypatch.setattr(fresh_store, "set_stuck_admin_msg", real)
    await check_stuck(ctx, NOW + 5 * MIN)        # only the write is retried
    assert len(_sent(ctx)) == 1
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id == 500


# --- every kind of Fix row is watched ------------------------------------------------

def _movie_ctx(store):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = store
    ctx.bot_data["settings_store"].settings.radarr_url = "http://radarr.test"
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=5, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=12345, media_type="movie", problem_season=None,
        problem_episode=None, created_by="someone")
    ctx.bot.send_message = AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(message_id=500))
    ctx.bot.delete_message = AsyncMock()
    return ctx


async def _flagged_movie_check(ctx):
    rec = _rec(movieId=7, did="M1", movie={"tmdbId": 555})
    ctx.bot_data["radarr"].get_queue_records = AsyncMock(return_value=[rec])
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)


@pytest.mark.parametrize("data,strategy", [("tkfd:5", "redownload"),
                                            ("tkfm:5", "mark_failed")])
async def test_an_admin_redownload_or_mark_failed_row_is_watched(
        fresh_store, data, strategy):
    ctx = _movie_ctx(fresh_store)
    result = FixResult.success("ok", steps_done=["delete", "search"],
                               poll_info={"movie_id": 7})
    radarr = ctx.bot_data["radarr"]
    (radarr.mark_failed if strategy == "mark_failed" else radarr.auto_fix
     ).return_value = result
    await apply_fix(make_update(callback_data=data, user_id=ADMIN), ctx,
                    strategy=strategy)
    (fix,) = await fresh_store.list_pending_autofixes()
    assert fix.radarr_movie_id == 7
    ctx.bot.send_message.reset_mock()
    await _flagged_movie_check(ctx)
    (row,) = await fresh_store.list_stuck_downloads()
    assert (row.app, row.download_id, row.fix_id) == ("radarr", "M1", fix.id)
    (call,) = _sent(ctx)
    assert "Stuck download" in call.kwargs["text"]


async def test_a_blocklist_on_repeat_retry_row_is_watched(fresh_store):
    ctx = _movie_ctx(fresh_store)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot_data["radarr"].mark_failed.return_value = FixResult.success(
        "Blocklisted.", ["blocklist", "delete", "search"],
        poll_info={"movie_id": 7})
    original = await _movie_fix(fresh_store)
    (orig,) = await fresh_store.list_pending_autofixes()
    assert (await _blocklist_on_repeat(
        ctx, fresh_store, orig,
        Repeat(release=ReleaseFingerprint(release_name="A")))).searching is True
    (retry,) = [f for f in await fresh_store.list_pending_autofixes()
                if f.id != original]
    assert retry.auto_blocklisted == 1
    # the poller completes the original before the retry runs alone
    await fresh_store.mark_autofix_status(original, "complete")
    ctx.bot.send_message.reset_mock()
    await _flagged_movie_check(ctx)
    (row,) = await fresh_store.list_stuck_downloads()
    assert (row.download_id, row.fix_id) == ("M1", retry.id)
    assert len(_sent(ctx)) == 1


# --- the Progress card and Ping the Admin -------------------------------------------

REPORTER = 42


async def _stuck_fix(store, user=REPORTER, markup=""):
    """A Fix with a Progress card whose download the Admin was told is stuck."""
    fid = await _tv_fix(store, user=user)
    await store.set_autofix_message(fid, 300, reply_markup=markup)
    ctx = _ctx(store, sonarr=_sonarr([_sonarr_rec()]))
    ctx.bot_data["sonarr"].get_queue_progress = AsyncMock(return_value=None)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.send_message.reset_mock()
    return ctx, fid


async def _card(ctx, store, fid):
    fix = next(f for f in await store.list_pending_autofixes() if f.id == fid)
    await _paint_progress(ctx, store, fix)
    return ctx.bot.edit_message_text.await_args_list


def _buttons(call):
    m = call.kwargs.get("reply_markup")
    return [b for row in m.inline_keyboard for b in row] if m else []


async def test_card_says_it_needs_the_admin_and_offers_a_ping(fresh_store):
    ctx, fid = await _stuck_fix(fresh_store)
    (call,) = await _card(ctx, fresh_store, fid)
    assert STUCK_CARD_LINE in call.kwargs["text"]
    assert "Downloaded, but it needs the Admin to finish adding it" in call.kwargs["text"]
    (btn,) = _buttons(call)
    assert btn.callback_data == "stkp:s:D1"
    assert "Ping the Admin" in btn.text


async def test_card_text_names_no_backend_service(fresh_store):
    ctx, fid = await _stuck_fix(fresh_store)
    (call,) = await _card(ctx, fresh_store, fid)
    shown = call.kwargs["text"] + _buttons(call)[0].text
    for name in ("Sonarr", "Radarr", "Seerr", "SABnzbd", "Tautulli"):
        assert name not in shown


async def test_card_keeps_its_own_keyboard_and_adds_the_ping_below(fresh_store):
    back = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Back", callback_data="hubo:tickets")]])
    ctx, fid = await _stuck_fix(fresh_store,
                                markup=json.dumps(back.to_dict()))
    (call,) = await _card(ctx, fresh_store, fid)
    assert [b.callback_data for b in _buttons(call)] == ["hubo:tickets", "stkp:s:D1"]


async def test_admins_own_fix_card_has_the_line_but_no_ping(fresh_store):
    ctx, fid = await _stuck_fix(fresh_store, user=ADMIN)
    (call,) = await _card(ctx, fresh_store, fid)
    assert "needs your help" in call.kwargs["text"]
    assert _buttons(call) == []


async def test_card_goes_back_to_normal_when_it_is_no_longer_stuck(fresh_store):
    ctx, fid = await _stuck_fix(fresh_store)
    await _card(ctx, fresh_store, fid)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)        # cleared: the row goes
    ctx.bot.edit_message_text.reset_mock()
    fix = next(f for f in await fresh_store.list_pending_autofixes() if f.id == fid)
    fix.last_progress = STUCK_CARD_LINE
    await _paint_progress(ctx, fresh_store, fix)
    (call,) = ctx.bot.edit_message_text.await_args_list
    assert "Searching for a replacement" in call.kwargs["text"]
    assert _buttons(call) == []


async def test_the_cards_final_line_still_applies_and_drops_the_ping(fresh_store):
    ctx, fid = await _stuck_fix(fresh_store)
    fix = next(f for f in await fresh_store.list_pending_autofixes() if f.id == fid)
    await _paint_progress(ctx, fresh_store, fix, final="⏱️ Timed out after 24h")
    (call,) = ctx.bot.edit_message_text.await_args_list
    assert "Timed out" in call.kwargs["text"] and _buttons(call) == []


async def test_a_download_the_admin_was_not_told_about_does_not_change_the_card(fresh_store):
    fid = await _tv_fix(fresh_store)
    await fresh_store.set_autofix_message(fid, 300)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    ctx.bot_data["sonarr"].get_queue_progress = AsyncMock(return_value=None)
    await check_stuck(ctx, NOW - 5 * MIN)        # flagged, under 15 minutes
    ctx.bot.edit_message_text = AsyncMock()
    (call,) = await _card(ctx, fresh_store, fid)
    assert "Searching for a replacement" in call.kwargs["text"]


async def _tap(ctx, user=REPORTER, data="stkp:s:D1", with_button=True):
    upd = make_update(callback_data=data, user_id=user)
    if with_button:
        upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Ping", callback_data=data)]])
    await stuck_ping(upd, ctx)
    return upd.callback_query.answers


async def test_ping_replies_to_the_stuck_dm_with_a_short_reminder(fresh_store):
    ctx, _ = await _stuck_fix(fresh_store)
    answers = await _tap(ctx)
    (call,) = _sent(ctx)
    assert call.kwargs["chat_id"] == ADMIN
    assert call.kwargs["reply_parameters"].message_id == 500
    assert "Show S01E01" in call.kwargs["text"] and "stuck" in call.kwargs["text"]
    assert "Pinged the Admin" in answers[-1][0]


async def test_ping_stands_alone_when_the_stuck_dm_id_is_unknown(fresh_store):
    ctx, _ = await _stuck_fix(fresh_store)
    await fresh_store.set_stuck_admin_msg("sonarr", "D1", -1)
    await _tap(ctx)
    (call,) = _sent(ctx)
    assert "reply_parameters" not in call.kwargs


async def test_a_second_ping_inside_a_day_is_refused_with_when_to_retry(
        fresh_store, monkeypatch):
    ctx, _ = await _stuck_fix(fresh_store)
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW)
    await _tap(ctx)
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW + 300 * MIN)  # +5h
    answers = await _tap(ctx)
    assert len(_sent(ctx)) == 1
    assert "again in about 19 hours" in answers[-1][0]


async def test_the_ping_limit_survives_a_restart_and_ends_after_a_day(
        fresh_store, monkeypatch):
    ctx, _ = await _stuck_fix(fresh_store)
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW)
    await _tap(ctx)
    # a new process: a fresh context over the same store, nothing in memory
    ctx2 = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec()]))
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW + 23 * 60 * MIN)
    await _tap(ctx2)
    assert _sent(ctx2) == []
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW + 25 * 60 * MIN)
    await _tap(ctx2)
    assert len(_sent(ctx2)) == 1


async def test_the_limit_is_per_user_and_per_stuck_download(fresh_store, monkeypatch):
    ctx, _ = await _stuck_fix(fresh_store)
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW)
    await _tap(ctx)
    now, cutoff = "2026-12-01 12:00:00", "2026-11-30 12:00:00"
    # another user's claim on the same download is separate
    assert await fresh_store.claim_stuck_ping("sonarr", "D1", 77, now, cutoff) is None
    # the same user's claim on another download is separate
    assert await fresh_store.claim_stuck_ping("sonarr", "D2", REPORTER, now, cutoff) is None
    # the same user and download is blocked
    assert await fresh_store.claim_stuck_ping(
        "sonarr", "D1", REPORTER, now, cutoff) == now


async def test_a_failed_ping_dm_does_not_use_up_the_day(fresh_store):
    ctx, _ = await _stuck_fix(fresh_store)
    ctx.bot.send_message = AsyncMock(side_effect=RuntimeError("tg down"))
    answers = await _tap(ctx)
    assert "Couldn't reach the Admin" in answers[-1][0]
    ctx.bot.send_message = AsyncMock(
        side_effect=lambda **kw: SimpleNamespace(message_id=600))
    answers = await _tap(ctx)
    assert "Pinged the Admin" in answers[-1][0]


async def test_ping_after_the_download_cleared_says_so(fresh_store):
    ctx, _ = await _stuck_fix(fresh_store)
    await fresh_store.delete_stuck_download("sonarr", "D1")
    answers = await _tap(ctx)
    assert "isn't stuck any more" in answers[-1][0] and _sent(ctx) == []


async def test_only_the_card_holder_can_ping_and_a_forged_tap_does_nothing(fresh_store):
    ctx, _ = await _stuck_fix(fresh_store)
    await _tap(ctx, user=55)                     # someone else's tap
    await _tap(ctx, with_button=False)           # a message without the button
    assert _sent(ctx) == []


async def test_the_admin_tapping_gets_no_ping(fresh_store):
    ctx, _ = await _stuck_fix(fresh_store, user=ADMIN)
    await _tap(ctx, user=ADMIN)
    assert _sent(ctx) == []


def test_the_ping_prefix_is_registered_with_the_gate_and_the_app():
    import inspect
    from bot import app as bot_app
    from bot.callback_prefixes import STUCK_PING
    from bot.shared import _GATE_EXEMPT_PREFIXES
    assert STUCK_PING in _GATE_EXEMPT_PREFIXES
    assert "stuck_ping" in inspect.getsource(bot_app._build_app)


# --- Requests made in Usher ---------------------------------------------------

from bot.progress_card import (LOOKING_LINE, PART_IMPORTED_LINE,
                               PLEX_WAIT_LINE, _poll_one)
from bot.stuck_downloads import (STUCK_CARD_LINE_ADMIN, belongs_to_request,
                                 request_card_state)
from fix_result import QueueProgress


def _card_dict(**over):
    card = {"id": 1, "media_type": "tv", "arr_id": 10, "seasons": [2],
            "status": "grabbing"}
    card.update(over)
    return card


@pytest.mark.parametrize("app,card,rec,want", [
    ("radarr", _card_dict(media_type="movie", arr_id=7, seasons=None),
     {"movieId": 7}, True),
    ("radarr", _card_dict(media_type="movie", arr_id=7, seasons=None),
     {"movieId": 8}, False),
    ("sonarr", _card_dict(), {"seriesId": 10, "seasonNumber": 2}, True),
    ("sonarr", _card_dict(), {"seriesId": 10, "seasonNumber": 1}, False),
    ("sonarr", _card_dict(), {"seriesId": 11, "seasonNumber": 2}, False),
    ("sonarr", _card_dict(), {"seriesId": 10}, False),     # no season info
    ("sonarr", _card_dict(),
     {"seriesId": 10, "episode": {"seasonNumber": 2}}, True),
    ("sonarr", _card_dict(),
     {"seriesId": 10, "episodes": [{"seasonNumber": 1}, {"seasonNumber": 2}]},
     True),
    ("sonarr", _card_dict(seasons=None), {"seriesId": 10}, True),
    ("sonarr", _card_dict(arr_id=None), {"seriesId": 10, "seasonNumber": 2},
     False),
    ("sonarr", _card_dict(media_type="movie"),
     {"seriesId": 10, "seasonNumber": 2}, False),
])
def test_a_record_counts_for_a_request_only_in_its_title_and_seasons(
        app, card, rec, want):
    assert belongs_to_request(app, rec, card) is want


async def _request_card(store, *, user=REPORTER, media="tv", arr=10,
                        seasons=(2,), status="grabbing", arr_id=True):
    cid = await store.add_progress_card(
        chat_id=user, message_id=300, user_id=user, media_type=media,
        tmdb_id=123, label="Show - Season 2" if media == "tv" else "Film",
        is4k=False, status=status, timeout_hours=24,
        seasons=list(seasons) if media == "tv" else None)
    if arr_id:
        await store.update_progress_card(cid, arr_id=arr)
    return cid


def _season_rec(season=2, **kw):
    return _rec(seriesId=10, seasonNumber=season, episodeId=900 + season,
                series={"titleSlug": "show-slug"}, **kw)


async def test_a_stuck_download_for_a_request_card_dms_the_admin_once(fresh_store):
    cid = await _request_card(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec(), _season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    assert _sent(ctx) == []
    await check_stuck(ctx, NOW)
    await check_stuck(ctx, NOW + 5 * MIN)
    (call,) = _sent(ctx)
    assert call.kwargs["chat_id"] == ADMIN
    assert "Stuck download" in call.kwargs["text"]
    assert "Show - Season 2" in call.kwargs["text"]
    (row,) = await fresh_store.list_stuck_downloads()
    assert (row.card_id, row.fix_id, row.admin_msg_id) == (cid, 0, 500)
    assert call.kwargs["reply_markup"].inline_keyboard[-1][0].url == \
        "http://sonarr.test/series/show-slug"


async def test_a_request_finished_download_left_downloading_becomes_stuck(
        fresh_store):
    await _request_card(fresh_store)
    rec = dict(_season_rec(state="downloading"), status="completed")
    ctx = _ctx(fresh_store, sonarr=_sonarr([rec]))
    await check_stuck(ctx, NOW - 20 * MIN)
    assert _sent(ctx) == []
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    assert call.kwargs["chat_id"] == ADMIN
    assert "Stuck download" in call.kwargs["text"]
    assert "Show - Season 2" in call.kwargs["text"]


async def test_a_movie_request_card_is_watched(fresh_store):
    await _request_card(fresh_store, media="movie", arr=7)
    radarr = SimpleNamespace(get_queue_records=AsyncMock(return_value=[
        _rec(movieId=7, did="M1", movie={"tmdbId": 555})]))
    ctx = _ctx(fresh_store, radarr=radarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    assert "Film" in call.kwargs["text"] and "Radarr" in call.kwargs["text"]


async def test_a_record_outside_the_requested_seasons_is_ignored(fresh_store):
    await _request_card(fresh_store, seasons=(2,))
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec(season=1)]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _sent(ctx) == [] and await fresh_store.list_stuck_downloads() == []


async def test_without_a_usher_card_the_queue_is_never_read(fresh_store):
    # A Request made elsewhere has no Progress card row, so nothing asks.
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot_data["sonarr"].get_queue_records.assert_not_awaited()
    assert _sent(ctx) == []


@pytest.mark.parametrize("kwargs", [{"status": "waiting"}, {"arr_id": False}])
async def test_a_card_not_grabbing_or_not_resolved_is_not_looked_at(
        fresh_store, kwargs):
    await _request_card(fresh_store, **kwargs)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot_data["sonarr"].get_queue_records.assert_not_awaited()


async def test_a_request_download_that_clears_sends_one_cleared_dm(fresh_store):
    await _request_card(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot.send_message.reset_mock()
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    (call,) = _sent(ctx)
    assert "Cleared" in call.kwargs["text"] and "Show - Season 2" in call.kwargs["text"]
    assert call.kwargs["reply_parameters"].message_id == 500
    assert await fresh_store.list_stuck_downloads() == []


async def test_a_failed_queue_read_changes_nothing_for_a_request_card(fresh_store):
    await _request_card(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot.send_message.reset_mock()
    ctx.bot_data["sonarr"].get_queue_records.side_effect = httpx.ConnectError("down")
    await check_stuck(ctx, NOW + 5 * MIN)
    assert _sent(ctx) == []
    (row,) = await fresh_store.list_stuck_downloads()
    assert not row.cleared and row.admin_msg_id == 500


async def test_a_card_that_ends_stops_the_watch_with_a_note(fresh_store):
    cid = await _request_card(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot.send_message.reset_mock()
    await fresh_store.delete_progress_card(cid)     # finished or timed out
    await check_stuck(ctx, NOW + 5 * MIN)
    (call,) = _sent(ctx)
    assert "(its Request ended). It may still be stuck." in call.kwargs["text"]
    assert await fresh_store.list_stuck_downloads() == []


async def test_a_fix_and_a_request_on_one_title_give_one_dm_owned_by_the_fix(
        fresh_store):
    fid = await _tv_fix(fresh_store)
    await _request_card(fresh_store, seasons=(1,))
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec(seasonNumber=1)]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert len(_sent(ctx)) == 1
    (row,) = await fresh_store.list_stuck_downloads()
    assert (row.fix_id, row.card_id) == (fid, 0)


async def test_an_old_stuck_table_gets_the_card_column(fresh_store):
    with fresh_store._conn() as c:
        c.execute("DROP TABLE stuck_downloads")
        c.execute("CREATE TABLE stuck_downloads (app TEXT NOT NULL, "
                  "download_id TEXT NOT NULL, arr_item_id INTEGER NOT NULL "
                  "DEFAULT 0, fix_id INTEGER NOT NULL DEFAULT 0, first_seen "
                  "TEXT NOT NULL, stuck_since TEXT NOT NULL DEFAULT '', "
                  "admin_msg_id INTEGER, cleared INTEGER NOT NULL DEFAULT 0, "
                  "label TEXT NOT NULL DEFAULT '', who TEXT NOT NULL DEFAULT '', "
                  "release TEXT NOT NULL DEFAULT '', "
                  "PRIMARY KEY (app, download_id))")
        c.execute("INSERT INTO stuck_downloads (app, download_id, fix_id, "
                  "first_seen) VALUES ('sonarr', 'D1', 4, '2026-12-01 10:00:00')")
    fresh_store._migrate_schema()
    (row,) = await fresh_store.list_stuck_downloads()
    assert (row.fix_id, row.card_id) == (4, 0)


async def test_the_sonarr_queue_read_asks_for_the_episode_too():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[])

    c = SonarrClient("http://sonarr.test", "k")
    c._client = httpx.AsyncClient(base_url="http://sonarr.test/api/v3",
                                  transport=httpx.MockTransport(handler))
    await c.get_queue_records(5)
    assert seen[0].url.params["includeEpisode"] == "true"
    await c.close()


# --- the Request Progress card and Ping the Admin --------------------------------

async def _stuck_request(store, user=REPORTER):
    """A grabbing Request card whose download the Admin was told is stuck."""
    cid = await _request_card(store, user=user)
    ctx = _ctx(store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.send_message.reset_mock()
    return ctx, cid


async def _poll_card(ctx, store, cid, progress, last=""):
    card = next(c for c in await store.list_progress_cards() if c["id"] == cid)
    card["last_progress"] = last
    ctx.bot_data["sonarr"].get_queue_progress = AsyncMock(return_value=progress)
    ctx.bot_data["seerr"] = SimpleNamespace()
    await _poll_one(ctx, store, card)
    return ctx.bot.edit_message_text.await_args_list


_PROGRESS = QueueProgress(percent=100, timeleft="", download_ids=[], count=1)


async def test_request_card_says_it_needs_the_admin_and_offers_a_ping(fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    (call,) = await _poll_card(ctx, fresh_store, cid, _PROGRESS)
    assert STUCK_CARD_LINE in call.kwargs["text"]
    (btn,) = _buttons(call)
    assert btn.callback_data == "stkp:s:D1" and "Ping the Admin" in btn.text
    shown = call.kwargs["text"] + btn.text
    for name in ("Sonarr", "Radarr", "Seerr", "SABnzbd", "Tautulli"):
        assert name not in shown
    (card,) = await fresh_store.list_progress_cards()
    assert card["last_progress"] == STUCK_CARD_LINE


async def test_admins_own_request_card_has_the_line_but_no_ping(fresh_store):
    ctx, cid = await _stuck_request(fresh_store, user=ADMIN)
    (call,) = await _poll_card(ctx, fresh_store, cid, _PROGRESS)
    assert STUCK_CARD_LINE_ADMIN in call.kwargs["text"]
    assert _buttons(call) == []


async def test_request_card_goes_back_to_its_normal_path_when_cleared(fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)               # cleared: the row goes
    (call,) = await _poll_card(ctx, fresh_store, cid, _PROGRESS,
                               last=STUCK_CARD_LINE)
    assert "Downloading - 100%" in call.kwargs["text"]
    assert _buttons(call) == []


async def test_request_card_repaints_when_the_download_leaves_the_queue(fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    _after_exit(ctx, [])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert "Looking for another release" in call.kwargs["text"]
    assert _buttons(call) == []


# --- a stuck download that leaves the queue: imported or removed ---------------

def _import_rec(season=2, did="D1", series=10):
    return {"seriesId": series, "episodeId": 900 + season, "downloadId": did,
            "episode": {"seasonNumber": season}}


def _ep(season, has_file, n=1):
    return SimpleNamespace(season=season, episode=n, has_file=has_file)


def _after_exit(ctx, history, episodes=None):
    """What the history and the series' episodes say once the download is gone
    from the queue."""
    sonarr = ctx.bot_data["sonarr"]
    sonarr.get_history_imports_since = (
        AsyncMock(side_effect=history) if isinstance(history, Exception)
        else AsyncMock(return_value=history))
    sonarr.get_series_episodes = (
        AsyncMock(side_effect=episodes) if isinstance(episodes, Exception)
        else AsyncMock(return_value=episodes or []))
    return sonarr


@pytest.mark.parametrize("user,line", [(REPORTER, STUCK_CARD_LINE),
                                       (ADMIN, STUCK_CARD_LINE_ADMIN)])
async def test_an_imported_season_does_not_say_looking_for_another_release(
        fresh_store, user, line):
    ctx, cid = await _stuck_request(fresh_store, user=user)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    sonarr = _after_exit(ctx, [_import_rec()],
                         [_ep(2, True), _ep(2, True, 2), _ep(1, False)])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=line)
    assert call.kwargs["text"].split("\n")[1] == PLEX_WAIT_LINE
    assert _buttons(call) == []
    assert "Looking for another" not in call.kwargs["text"]
    (card,) = await fresh_store.list_progress_cards()
    assert card["last_progress"] == PLEX_WAIT_LINE
    assert sonarr.get_history_imports_since.await_args.args[0].endswith("Z")


async def test_a_partly_imported_season_says_so_and_not_removed(fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    _after_exit(ctx, [_import_rec()], [_ep(2, True), _ep(2, False, 2)])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == PART_IMPORTED_LINE


async def test_an_import_whose_episodes_cannot_be_read_is_not_called_complete(
        fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    _after_exit(ctx, [_import_rec()], httpx.ConnectError("down"))
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == PART_IMPORTED_LINE


async def test_a_removed_download_still_says_looking_for_another_release(
        fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    _after_exit(ctx, [])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == LOOKING_LINE


@pytest.mark.parametrize("record", [_import_rec(season=1),
                                    _import_rec(series=11),
                                    {"seriesId": 10, "episodeId": 3,
                                     "downloadId": "D1"}])
async def test_an_import_of_another_season_another_title_or_with_no_season_is_not_this_import(
        fresh_store, record):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    _after_exit(ctx, [record], [_ep(2, True)])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == LOOKING_LINE


async def test_an_import_of_another_download_is_not_the_stuck_one(fresh_store):
    # The Stuck download's row is still stored (its cleared DM not yet sent):
    # an upgrade import of the same season from another download is not it.
    ctx, cid = await _stuck_request(fresh_store)
    (row,) = await fresh_store.list_stuck_downloads()
    assert row.download_id == "D1"
    _after_exit(ctx, [_import_rec(did="OTHER")], [_ep(2, True)])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == LOOKING_LINE


async def _stuck_line_painted_then_row_deleted(store):
    """The card painted the Stuck line, then check_stuck saw the download
    leave the queue and deleted its row."""
    ctx, cid = await _stuck_request(store)
    await _poll_card(ctx, store, cid, _PROGRESS)
    ctx.bot.edit_message_text.reset_mock()
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    assert await store.list_stuck_downloads() == []
    return ctx, cid


async def test_an_import_of_another_download_is_not_the_stuck_one_after_its_row_is_gone(
        fresh_store):
    ctx, cid = await _stuck_line_painted_then_row_deleted(fresh_store)
    _after_exit(ctx, [_import_rec(did="OTHER")], [_ep(2, True)])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == LOOKING_LINE


async def test_an_import_of_the_stuck_download_counts_after_its_row_is_gone(
        fresh_store):
    ctx, cid = await _stuck_line_painted_then_row_deleted(fresh_store)
    _after_exit(ctx, [_import_rec(did="OTHER"), _import_rec(did="D1")],
                [_ep(2, True)])
    (call,) = await _poll_card(ctx, fresh_store, cid, None, last=STUCK_CARD_LINE)
    assert call.kwargs["text"].split("\n")[1] == PLEX_WAIT_LINE
    (card,) = await fresh_store.list_progress_cards()
    assert card["stuck_ids"] is None


async def test_the_remembered_stuck_download_goes_when_the_card_is_back_to_a_normal_progress_line(
        fresh_store):
    ctx, cid = await _stuck_request(fresh_store)
    await _poll_card(ctx, fresh_store, cid, _PROGRESS)
    (card,) = await fresh_store.list_progress_cards()
    assert card["stuck_ids"] == ["D1"]
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    await _poll_card(ctx, fresh_store, cid, _PROGRESS, last=STUCK_CARD_LINE)
    (card,) = await fresh_store.list_progress_cards()
    assert card["stuck_ids"] is None


@pytest.mark.parametrize("history", [httpx.ConnectError("down"),
                                     ValueError("bad reply")])
async def test_an_unreadable_history_claims_neither_import_nor_remove(
        fresh_store, history):
    ctx, cid = await _stuck_request(fresh_store)
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    _after_exit(ctx, history)
    assert await _poll_card(ctx, fresh_store, cid, None,
                            last=STUCK_CARD_LINE) == []
    (card,) = await fresh_store.list_progress_cards()
    assert card["last_progress"] == ""        # nothing painted or stored


async def test_an_imported_movie_does_not_say_looking_for_another_release(
        fresh_store):
    cid = await _request_card(fresh_store, media="movie", arr=7)
    radarr = SimpleNamespace(
        get_queue_progress=AsyncMock(return_value=None),
        get_history_imports_since=AsyncMock(return_value=[
            {"movieId": 7, "downloadId": "M1"}]))
    ctx = _ctx(fresh_store, radarr=radarr)
    ctx.bot.edit_message_text = AsyncMock()
    card = next(c for c in await fresh_store.list_progress_cards())
    card["last_progress"] = STUCK_CARD_LINE
    await _poll_one(ctx, fresh_store, card)
    (call,) = ctx.bot.edit_message_text.await_args_list
    assert call.kwargs["text"].split("\n")[1] == PLEX_WAIT_LINE


async def test_a_movie_import_of_another_movie_is_not_this_one(fresh_store):
    await _request_card(fresh_store, media="movie", arr=7)
    radarr = SimpleNamespace(
        get_queue_progress=AsyncMock(return_value=None),
        get_history_imports_since=AsyncMock(return_value=[
            {"movieId": 8, "downloadId": "M1"}]))
    ctx = _ctx(fresh_store, radarr=radarr)
    ctx.bot.edit_message_text = AsyncMock()
    card = next(c for c in await fresh_store.list_progress_cards())
    card["last_progress"] = STUCK_CARD_LINE
    await _poll_one(ctx, fresh_store, card)
    (call,) = ctx.bot.edit_message_text.await_args_list
    assert call.kwargs["text"].split("\n")[1] == LOOKING_LINE


async def test_a_download_the_admin_was_not_told_about_leaves_the_request_card(
        fresh_store):
    cid = await _request_card(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 5 * MIN)                # flagged, under 15 min
    ctx.bot.edit_message_text = AsyncMock()
    (call,) = await _poll_card(ctx, fresh_store, cid, _PROGRESS)
    assert "Downloading - 100%" in call.kwargs["text"] and _buttons(call) == []
    card = next(c for c in await fresh_store.list_progress_cards())
    assert await request_card_state(ctx, card) is None


async def test_the_request_holder_can_ping_once_a_day(fresh_store, monkeypatch):
    ctx, _ = await _stuck_request(fresh_store)
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW)
    answers = await _tap(ctx)
    (call,) = _sent(ctx)
    assert call.kwargs["chat_id"] == ADMIN
    assert call.kwargs["reply_parameters"].message_id == 500
    assert "Show - Season 2" in call.kwargs["text"] and "stuck" in call.kwargs["text"]
    assert "Pinged the Admin" in answers[-1][0]
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW + 300 * MIN)
    answers = await _tap(ctx)
    assert len(_sent(ctx)) == 1
    assert "again in about 19 hours" in answers[-1][0]


async def test_only_the_request_holder_can_ping(fresh_store):
    ctx, _ = await _stuck_request(fresh_store)
    await _tap(ctx, user=55)
    await _tap(ctx, user=ADMIN)
    await _tap(ctx, with_button=False)
    assert _sent(ctx) == []


async def test_a_row_moves_to_the_live_card_when_its_owner_card_ends(
        fresh_store, monkeypatch):
    first = await _request_card(fresh_store, user=REPORTER)
    second = await _request_card(fresh_store, user=55)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (row,) = await fresh_store.list_stuck_downloads()
    assert row.card_id == first
    ctx.bot.send_message.reset_mock()
    await fresh_store.delete_progress_card(first)       # the owner ends
    await check_stuck(ctx, NOW + 5 * MIN)
    assert _sent(ctx) == []                  # same Stuck download: no new DM
    (row,) = await fresh_store.list_stuck_downloads()
    assert (row.card_id, row.fix_id, row.admin_msg_id) == (second, 0, 500)
    assert not row.cleared
    card = next(c for c in await fresh_store.list_progress_cards()
                if c["id"] == second)
    state = await request_card_state(ctx, card)
    assert state is not None and state[0] == STUCK_CARD_LINE
    monkeypatch.setattr(stuck_downloads, "_now", lambda: NOW)
    answers = await _tap(ctx, user=55)
    (call,) = _sent(ctx)
    assert call.kwargs["reply_parameters"].message_id == 500
    assert "Pinged the Admin" in answers[-1][0]
    # Later it clears: told as cleared, not as ended.
    ctx.bot.send_message.reset_mock()
    ctx.bot_data["sonarr"].get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 10 * MIN)
    (call,) = _sent(ctx)
    assert "Cleared" in call.kwargs["text"] and "No longer watched" not in call.kwargs["text"]


# --- Remove, block and search again ------------------------------------------

from bot.stuck_downloads import stuck_remove


@pytest.mark.parametrize("cls,url", [
    (SonarrClient, "http://sonarr.test"),
    (RadarrClient, "http://radarr.test")])
async def test_clients_bulk_delete_with_remove_and_blocklist_on_skip_redownload_off(
        cls, url):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    c = cls(url, "k")
    c._client = httpx.AsyncClient(base_url=f"{url}/api/v3",
                                  transport=httpx.MockTransport(handler))
    await c.remove_queue_records([11, 12, 13])
    (req,) = seen
    assert req.method == "DELETE" and req.url.path == "/api/v3/queue/bulk"
    assert dict(req.url.params) == {"removeFromClient": "true",
                                    "blocklist": "true",
                                    "skipRedownload": "false"}
    assert json.loads(req.content) == {"ids": [11, 12, 13]}
    await c.close()


def _pack_recs(**over):
    return [_rec(seriesId=10, episodeId=e, id=1000 + e,
                 series={"titleSlug": "show-slug", "tmdbId": 321}, **over)
            for e in (101, 102, 103)]


async def _told_pack(store, recs=None):
    """A Fix whose season pack the Admin was told is stuck, and the fake app."""
    await _tv_fix(store, expected=[101, 102, 103])
    sonarr = _sonarr(recs if recs is not None else _pack_recs())
    sonarr.remove_queue_records = AsyncMock()
    ctx = _ctx(store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    ctx.bot.send_message.reset_mock()
    sonarr.get_queue_records.reset_mock()
    return ctx, sonarr, call


async def _remove_tap(ctx, user=ADMIN, data="stkr:s:D1", with_button=True):
    upd = make_update(callback_data=data, user_id=user)
    msg = upd.callback_query.message
    msg.text_html = "⚠️ <b>Stuck download</b> (Sonarr)\nShow S01E01"
    if with_button:
        msg.reply_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("Remove", callback_data=data)],
            [InlineKeyboardButton("Open in the app", url="http://sonarr.test/s")]])
    await stuck_remove(upd, ctx)
    return upd.callback_query


def _cb(edit):
    return [b.callback_data for row in edit["reply_markup"].inline_keyboard
            for b in row]


async def test_the_stuck_dm_offers_remove_above_the_page_link(fresh_store):
    _, _, call = await _told_pack(fresh_store)
    rows = call.kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].callback_data == "stkr:s:D1"
    assert "Remove, block and search again" in rows[0][0].text
    assert rows[1][0].url == "http://sonarr.test/series/show-slug"


async def test_a_download_id_too_long_for_a_button_leaves_it_off(fresh_store):
    await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_sonarr_rec(did="X" * 80)]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    assert [b.url for row in call.kwargs["reply_markup"].inline_keyboard
            for b in row] == ["http://sonarr.test/series/show-slug"]


async def test_the_tap_removes_every_record_of_the_download_in_one_call(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    sonarr.get_queue_records.return_value = _pack_recs() + [
        _rec(seriesId=10, episodeId=104, id=2000, did="OTHER")]
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_awaited_once_with([1101, 1102, 1103])
    (edit,) = q.edits
    assert "Removed it, blocked that release" in edit["text"]
    assert "Stuck download" in edit["text"]
    # the action button is gone, the page link stays
    kb = edit["reply_markup"].inline_keyboard
    assert [b.url for row in kb for b in row] == ["http://sonarr.test/s"]


async def test_a_failed_remove_says_so_and_keeps_the_buttons(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    sonarr.remove_queue_records.side_effect = RuntimeError("boom")
    q = await _remove_tap(ctx)
    (edit,) = q.edits
    assert "Couldn't remove it" in edit["text"]
    assert _cb(edit) == ["stkr:s:D1", None]
    # the Admin can try again
    sonarr.remove_queue_records.side_effect = None
    q = await _remove_tap(ctx)
    assert "Removed it" in q.edits[0]["text"]
    assert "Couldn't remove it" not in q.edits[0]["text"]


async def test_a_failed_queue_read_also_keeps_the_buttons(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    sonarr.get_queue_records.side_effect = RuntimeError("down")
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "Couldn't remove it" in q.edits[0]["text"]
    assert "stkr:s:D1" in _cb(q.edits[0])


async def test_a_running_fix_on_the_title_makes_the_tap_say_so(fresh_store):
    from bot.shared import end_action, media_action_key, try_begin_action
    ctx, sonarr, _ = await _told_pack(fresh_store)
    key = media_action_key({"type": "tv", "tmdb_id": 321})
    assert try_begin_action(ctx, key)             # a Fix holds the title
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already running" in q.edits[0]["text"]
    assert "stkr:s:D1" in _cb(q.edits[0])
    end_action(ctx, key)
    await _remove_tap(ctx)                        # free again: it runs
    sonarr.remove_queue_records.assert_awaited_once()
    assert try_begin_action(ctx, key)             # and the tap let go of it


async def test_the_tap_holds_the_title_guard_while_it_deletes(fresh_store):
    from bot.shared import media_action_key
    ctx, sonarr, _ = await _told_pack(fresh_store)
    key = media_action_key({"type": "tv", "tmdb_id": 321})
    held = []

    async def delete(ids):
        held.append(key in ctx.bot_data["inflight_actions"])

    sonarr.remove_queue_records.side_effect = delete
    await _remove_tap(ctx)
    assert held == [True]


async def test_a_double_tap_runs_once(fresh_store):
    import asyncio
    ctx, sonarr, _ = await _told_pack(fresh_store)
    gate = asyncio.Event()

    async def slow(ids):
        await gate.wait()

    sonarr.remove_queue_records.side_effect = slow
    first = asyncio.create_task(_remove_tap(ctx))
    await asyncio.sleep(0.05)
    second = await _remove_tap(ctx)
    assert second.answers[-1][0] == "Already working on that."
    gate.set()
    await first
    sonarr.remove_queue_records.assert_awaited_once()


async def test_a_tap_after_the_download_cleared_says_so_and_does_nothing(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    sonarr.get_queue_records.return_value = []
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already cleared" in q.edits[0]["text"]
    assert _cb(q.edits[0]) == [None]


async def test_a_tap_when_the_record_is_no_longer_flagged_does_nothing(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    sonarr.get_queue_records.return_value = _pack_recs(
        trackedDownloadStatus="ok", trackedDownloadState="importing")
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already cleared" in q.edits[0]["text"]


async def test_a_tap_after_the_row_is_gone_and_the_queue_is_empty_says_cleared(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    await fresh_store.delete_stuck_download("sonarr", "D1")
    sonarr.get_all_queue_records = AsyncMock(return_value=[])
    q = await _remove_tap(ctx)
    sonarr.get_all_queue_records.assert_awaited_once()
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already cleared" in q.edits[0]["text"]


async def test_a_tap_after_the_row_is_gone_still_removes_a_download_the_queue_holds(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    await fresh_store.delete_stuck_download("sonarr", "D1")     # Fix timed out
    other = _rec(did="D2", seriesId=10, id=999, series={"titleSlug": "show-slug"})
    sonarr.get_all_queue_records = AsyncMock(
        return_value=_pack_recs() + [other])
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_awaited_once_with([1101, 1102, 1103])
    assert "Removed it" in q.edits[0]["text"]


async def test_a_tap_on_a_cleared_row_also_looks_in_the_whole_queue(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    await fresh_store.mark_stuck_cleared("sonarr", "D1")
    sonarr.get_all_queue_records = AsyncMock(return_value=_pack_recs())
    await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_awaited_once()


async def test_a_failed_whole_queue_read_is_an_error_not_cleared(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    await fresh_store.delete_stuck_download("sonarr", "D1")
    sonarr.get_all_queue_records = AsyncMock(side_effect=RuntimeError("down"))
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already cleared" not in q.edits[0]["text"]
    assert "Couldn't remove it" in q.edits[0]["text"]


async def test_only_the_admin_can_use_it(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    q = await _remove_tap(ctx, user=REPORTER)
    assert q.answers[-1][0] == "Admin only."
    sonarr.get_queue_records.assert_not_awaited()
    sonarr.remove_queue_records.assert_not_awaited()
    assert q.edits == []


async def test_a_tap_on_a_message_without_the_button_is_ignored(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    q = await _remove_tap(ctx, with_button=False)
    sonarr.remove_queue_records.assert_not_awaited()
    assert q.edits == []


async def test_a_movie_tap_uses_radarr_and_the_movie_guard(fresh_store):
    from bot.shared import media_action_key, try_begin_action
    await _movie_fix(fresh_store)
    rec = _rec(movieId=7, did="M1", id=77, movie={"tmdbId": 555})
    radarr = SimpleNamespace(get_queue_records=AsyncMock(return_value=[rec]),
                             remove_queue_records=AsyncMock())
    ctx = _ctx(fresh_store, radarr=radarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _sent(ctx)[0].kwargs["reply_markup"].inline_keyboard[0][0] \
        .callback_data == "stkr:r:M1"
    key = media_action_key({"type": "movie", "tmdb_id": 555})
    assert try_begin_action(ctx, key)
    q = await _remove_tap(ctx, data="stkr:r:M1")
    assert "already running" in q.edits[0]["text"]
    ctx.bot_data["inflight_actions"].discard(key)
    await _remove_tap(ctx, data="stkr:r:M1")
    radarr.remove_queue_records.assert_awaited_once_with([77])


def test_the_remove_prefix_is_registered_with_the_gate_and_the_app():
    import inspect
    from bot import app as bot_app
    from bot.callback_prefixes import STUCK_REMOVE
    from bot.shared import _GATE_EXEMPT_PREFIXES
    assert STUCK_REMOVE in _GATE_EXEMPT_PREFIXES
    assert "stuck_remove" in inspect.getsource(bot_app._build_app)


def _finished_downloading_pack():
    return [dict(r, status="completed", trackedDownloadState="downloading")
            for r in _pack_recs()]


async def test_remove_clears_a_finished_download_left_downloading(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store, _finished_downloading_pack())
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_awaited_once_with([1101, 1102, 1103])
    assert "Removed it" in q.edits[0]["text"]


# --- review fixes: a retried DELETE, and the guard key for a Sonarr title ----

def _real_sonarr(handler):
    c = SonarrClient("http://sonarr.test", "k")
    c._client = httpx.AsyncClient(base_url="http://sonarr.test/api/v3",
                                  transport=httpx.MockTransport(handler))
    return c


async def _told_real_pack(store, delete):
    """_told_pack with a real SonarrClient: `delete(state)` answers the DELETE."""
    state = {"queue": _pack_recs(), "deletes": 0}

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json=state["queue"])
        state["deletes"] += 1
        return delete(state)

    await _tv_fix(store, expected=[101, 102, 103])
    client = _real_sonarr(handler)
    ctx = _ctx(store, sonarr=client)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    return ctx, client, state


async def test_a_delete_that_landed_before_a_read_timeout_still_says_removed(
        fresh_store, monkeypatch):
    from unittest.mock import AsyncMock as _AM
    monkeypatch.setattr("http_util.asyncio.sleep", _AM())

    def delete(state):
        if state["deletes"] == 1:
            state["queue"] = []              # the first attempt landed
            raise httpx.ReadTimeout("slow")
        return httpx.Response(404, json={"message": "NotFound"})

    ctx, client, state = await _told_real_pack(fresh_store, delete)
    q = await _remove_tap(ctx)
    assert state["deletes"] == 2
    (edit,) = q.edits
    assert "Removed it, blocked that release" in edit["text"]
    assert "Couldn't remove it" not in edit["text"]
    assert [b.url for row in edit["reply_markup"].inline_keyboard
            for b in row] == ["http://sonarr.test/s"]
    await client.close()


async def test_a_delete_that_failed_with_the_records_still_queued_keeps_the_buttons(
        fresh_store, monkeypatch):
    from unittest.mock import AsyncMock as _AM
    monkeypatch.setattr("http_util.asyncio.sleep", _AM())

    def delete(state):
        return httpx.Response(404, json={"message": "NotFound"})

    ctx, client, state = await _told_real_pack(fresh_store, delete)
    q = await _remove_tap(ctx)
    (edit,) = q.edits
    assert "Couldn't remove it" in edit["text"]
    assert "stkr:s:D1" in _cb(edit)
    await client.close()


async def test_a_fix_running_on_a_title_whose_records_carry_no_tmdb_id_is_seen(
        fresh_store):
    from bot.shared import media_action_key, try_begin_action
    ctx, sonarr, _ = await _told_pack(
        fresh_store, recs=[_rec(seriesId=10, episodeId=e, id=1000 + e,
                                series={"titleSlug": "show-slug"})
                           for e in (101, 102, 103)])
    ctx.bot_data["seerr"] = SimpleNamespace(
        get_issue=AsyncMock(return_value=SimpleNamespace(tmdb_id=321)))
    assert try_begin_action(ctx, media_action_key({"type": "tv", "tmdb_id": 321}))
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already running" in q.edits[0]["text"]
    assert "stkr:s:D1" in _cb(q.edits[0])


async def test_a_request_card_title_without_a_record_tmdb_id_takes_the_card_s(
        fresh_store):
    from bot.shared import media_action_key, try_begin_action
    await _request_card(fresh_store)             # the card stores tmdb 123
    sonarr = _sonarr([_season_rec()])
    sonarr.remove_queue_records = AsyncMock()
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert try_begin_action(ctx, media_action_key({"type": "tv", "tmdb_id": 123}))
    q = await _remove_tap(ctx)
    sonarr.remove_queue_records.assert_not_awaited()
    assert "already running" in q.edits[0]["text"]


# --- Import ------------------------------------------------------------------

from bot.stuck_downloads import propose_match, stuck_import


def _pfile(n=1, episodes="parsed", **over):
    """A preview file of the pack: parsed to its series and episode, or (name
    mismatch, the app tracks the download) to the series only."""
    f = {"path": f"/dl/Show.S01E0{n}.mkv", "quality": {"q": "web"},
         "languages": [{"id": 1}], "releaseGroup": "GRP", "downloadId": "D1",
         "series": {"id": 10}, "episodes": [], "rejections": []}
    if episodes == "parsed":
        f["episodes"] = [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n}]
    elif isinstance(episodes, list):
        f["episodes"] = episodes
    f.update(over)
    return f


def _single_rec(**kw):
    return [_rec(seriesId=10, episodeId=205, id=9,
                 episode={"seasonNumber": 2, "episodeNumber": 5}, **kw)]


@pytest.mark.parametrize("name,recs,preview,button", [
    ("name mismatch, single episode taken from the queue record",
     _single_rec(), [_pfile(episodes="none")], "Import as S02E05"),
    ("season pack, every episode parsed",
     _pack_recs(), [_pfile(1), _pfile(2), _pfile(3)], "Import 3 episodes"),
    ("one parsed episode", _single_rec(), [_pfile(1)], "Import as S01E01"),
])
def test_import_is_offered_when_every_file_resolves(name, recs, preview, button):
    match = propose_match("sonarr", 10, recs, preview)
    assert match is not None and match.button == button


@pytest.mark.parametrize("name,recs,preview", [
    ("a file with no episode in a pack", _pack_recs(),
     [_pfile(1), _pfile(2, episodes="none")]),
    ("a lone file with no episode and no queue episode", [_rec(seriesId=10)],
     [_pfile(episodes="none")]),
    ("sample rejection", _single_rec(),
     [_pfile(rejections=[{"reason": "Sample", "type": "permanent"}])]),
    ("unpack rejection", _single_rec(),
     [_pfile(rejections=[{"reason": "Caught exception while unpacking"}])]),
    ("no usable files", _single_rec(),
     [_pfile(rejections=[{"reason": "No files found are eligible for import"}])]),
    ("another series", _single_rec(), [_pfile(series={"id": 99})]),
    ("a file with no series", _single_rec(), [_pfile(series=None)]),
    ("an episode entry with no id", _pack_recs(),
     [_pfile(episodes=[{"id": 101}, {}])]),
    ("an episode entry with id 0", _pack_recs(),
     [_pfile(episodes=[{"id": 101}, {"id": 0}])]),
    ("two files for one episode", _pack_recs(), [_pfile(1), _pfile(1)]),
    ("an empty preview", _single_rec(), []),
    ("two unparsed files", _pack_recs(),
     [_pfile(1, episodes="none"), _pfile(2, episodes="none")]),
])
def test_import_is_not_offered_otherwise(name, recs, preview):
    assert propose_match("sonarr", 10, recs, preview) is None


def test_a_name_mismatch_rejection_does_not_block_the_match():
    rej = [{"reason": "Unknown Series", "type": "permanent"}]
    match = propose_match("sonarr", 10, _single_rec(),
                          [_pfile(episodes="none", rejections=rej)])
    assert match is not None and match.what == "S02E05"


def test_the_movie_match_needs_one_file_for_that_movie():
    f = {"path": "/dl/film.mkv", "movie": {"id": 7}, "rejections": [],
         "quality": {"q": 1}, "downloadId": "M1"}
    match = propose_match("radarr", 7, [], [f])
    assert match.button == "Import the movie"
    assert match.files == [{"path": "/dl/film.mkv", "movieId": 7,
                            "quality": {"q": 1}, "downloadId": "M1"}]
    assert propose_match("radarr", 7, [], [f, dict(f)]) is None
    assert propose_match("radarr", 7, [], [dict(f, movie={"id": 8})]) is None
    assert propose_match("radarr", 7, [], [dict(f, movie=None)]) is None
    assert propose_match("radarr", 7, [], [{k: v for k, v in f.items()
                                            if k != "movie"}]) is None


async def _told_importable(store, preview, recs=None):
    """A told pack whose app also gives the preview and takes the command."""
    await _tv_fix(store, expected=[101, 102, 103])
    sonarr = _sonarr(recs if recs is not None else _pack_recs())
    sonarr.get_manual_import = AsyncMock(return_value=preview)
    sonarr.manual_import = AsyncMock()
    sonarr.remove_queue_records = AsyncMock()
    ctx = _ctx(store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    ctx.bot.send_message.reset_mock()
    return ctx, sonarr, call


async def _import_tap(ctx, label="Import 3 episodes", user=ADMIN,
                      data="stki:s:D1", with_button=True):
    upd = make_update(callback_data=data, user_id=user)
    msg = upd.callback_query.message
    msg.text_html = "⚠️ <b>Stuck download</b> (Sonarr)\nShow S01E01"
    if with_button:
        msg.reply_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(label, callback_data=data)],
            [InlineKeyboardButton("Remove", callback_data="stkr:s:D1")],
            [InlineKeyboardButton("Open in the app", url="http://sonarr.test/s")]])
    await stuck_import(upd, ctx)
    return upd.callback_query


PACK_PREVIEW = [_pfile(1), _pfile(2), _pfile(3)]


async def test_the_dm_names_the_match_on_an_import_button_above_remove(fresh_store):
    ctx, sonarr, call = await _told_importable(fresh_store, PACK_PREVIEW)
    rows = call.kwargs["reply_markup"].inline_keyboard
    assert (rows[0][0].text, rows[0][0].callback_data) == (
        "Import 3 episodes", "stki:s:D1")
    assert rows[1][0].callback_data == "stkr:s:D1"
    assert rows[2][0].url == "http://sonarr.test/series/show-slug"
    # the preview was read for the downloadId before the DM went out
    sonarr.get_manual_import.assert_awaited_once_with("D1")


async def test_the_dm_has_no_import_button_when_no_match_can_be_proposed(fresh_store):
    ctx, sonarr, call = await _told_importable(
        fresh_store, [_pfile(1), _pfile(2, episodes="none")])
    rows = call.kwargs["reply_markup"].inline_keyboard
    assert [r[0].callback_data for r in rows] == ["stkr:s:D1", None]


async def test_a_failed_preview_read_sends_the_dm_with_link_and_remove_only(
        fresh_store):
    await _tv_fix(fresh_store, expected=[101, 102, 103])
    sonarr = _sonarr(_pack_recs())
    sonarr.get_manual_import = AsyncMock(side_effect=RuntimeError("down"))
    ctx = _ctx(fresh_store, sonarr=sonarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (call,) = _sent(ctx)
    assert [r[0].callback_data for r in call.kwargs["reply_markup"]
            .inline_keyboard] == ["stkr:s:D1", None]


async def test_the_buttons_name_no_backend_service(fresh_store):
    _, _, call = await _told_importable(fresh_store, PACK_PREVIEW)
    texts = [b.text for r in call.kwargs["reply_markup"].inline_keyboard
             for b in r]
    assert not any(w in t for t in texts for w in ("Sonarr", "Radarr"))


async def test_the_tap_sends_the_import_command_with_that_match(fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    q = await _import_tap(ctx)
    sonarr.manual_import.assert_awaited_once()
    (files,) = sonarr.manual_import.await_args.args
    assert files == [
        {"path": f"/dl/Show.S01E0{n}.mkv", "seriesId": 10,
         "episodeIds": [100 + n], "quality": {"q": "web"},
         "languages": [{"id": 1}], "releaseGroup": "GRP", "downloadId": "D1"}
        for n in (1, 2, 3)]
    (edit,) = q.edits
    assert "Sent the import (3 episodes)" in edit["text"]
    assert "Stuck download" in edit["text"]
    assert [b.url for r in edit["reply_markup"].inline_keyboard for b in r] == [
        "http://sonarr.test/s"]
    sonarr.remove_queue_records.assert_not_awaited()


async def test_the_tap_rereads_the_preview_and_stops_when_the_match_changed(
        fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    sonarr.get_manual_import.return_value = [_pfile(1), _pfile(2)]   # 2 now
    q = await _import_tap(ctx)
    assert sonarr.get_manual_import.await_count == 2      # the DM, then the tap
    sonarr.manual_import.assert_not_awaited()
    (edit,) = q.edits
    assert "Nothing was imported" in edit["text"]
    assert _cb(edit) == ["stkr:s:D1", None]          # Import gone, rest stay


async def test_the_tap_stops_when_no_match_holds_any_more(fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    sonarr.get_manual_import.return_value = [
        _pfile(1, rejections=[{"reason": "Sample"}])]
    q = await _import_tap(ctx)
    sonarr.manual_import.assert_not_awaited()
    assert "Nothing was imported" in q.edits[0]["text"]


async def test_a_failed_import_says_so_and_keeps_the_buttons(fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    sonarr.manual_import.side_effect = RuntimeError("boom")
    q = await _import_tap(ctx)
    (edit,) = q.edits
    assert "Couldn't import it" in edit["text"]
    assert _cb(edit) == ["stki:s:D1", "stkr:s:D1", None]
    sonarr.manual_import.side_effect = None            # try again
    q = await _import_tap(ctx)
    assert "Sent the import" in q.edits[0]["text"]
    assert "Couldn't import it" not in q.edits[0]["text"]


async def test_a_failed_preview_read_on_the_tap_keeps_the_buttons(fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    sonarr.get_manual_import.side_effect = RuntimeError("down")
    q = await _import_tap(ctx)
    sonarr.manual_import.assert_not_awaited()
    assert "Couldn't import it" in q.edits[0]["text"]
    assert "stki:s:D1" in _cb(q.edits[0])


async def test_a_running_fix_on_the_title_makes_the_import_tap_say_so(fresh_store):
    from bot.shared import end_action, media_action_key, try_begin_action
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    key = media_action_key({"type": "tv", "tmdb_id": 321})
    assert try_begin_action(ctx, key)
    q = await _import_tap(ctx)
    sonarr.manual_import.assert_not_awaited()
    assert "already running" in q.edits[0]["text"]
    end_action(ctx, key)


async def test_a_double_import_tap_runs_once(fresh_store):
    import asyncio
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    gate = asyncio.Event()

    async def slow(files):
        await gate.wait()

    sonarr.manual_import.side_effect = slow
    first = asyncio.create_task(_import_tap(ctx))
    await asyncio.sleep(0.05)
    second = await _import_tap(ctx)
    assert second.answers[-1][0] == "Already working on that."
    gate.set()
    await first
    sonarr.manual_import.assert_awaited_once()


async def test_an_import_tap_after_the_download_cleared_says_so(fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    sonarr.get_queue_records.return_value = []
    q = await _import_tap(ctx)
    sonarr.manual_import.assert_not_awaited()
    assert "already cleared" in q.edits[0]["text"]
    await fresh_store.delete_stuck_download("sonarr", "D1")        # row gone too
    sonarr.get_all_queue_records = AsyncMock(return_value=[])
    q = await _import_tap(ctx)
    assert "already cleared" in q.edits[0]["text"]
    sonarr.manual_import.assert_not_awaited()


async def test_only_the_admin_can_import_and_a_forged_tap_does_nothing(fresh_store):
    ctx, sonarr, _ = await _told_importable(fresh_store, PACK_PREVIEW)
    q = await _import_tap(ctx, user=REPORTER)
    assert q.answers[-1][0] == "Admin only."
    q = await _import_tap(ctx, with_button=False)
    assert q.edits == []
    sonarr.manual_import.assert_not_awaited()


async def test_a_movie_import_sends_the_movie_match_to_radarr(fresh_store):
    await _movie_fix(fresh_store)
    rec = _rec(movieId=7, did="M1", id=77, movie={"tmdbId": 555})
    radarr = SimpleNamespace(
        get_queue_records=AsyncMock(return_value=[rec]),
        get_manual_import=AsyncMock(return_value=[
            {"path": "/dl/film.mkv", "movie": {"id": 7}, "rejections": [],
             "quality": {"q": 1}, "downloadId": "M1"}]),
        manual_import=AsyncMock())
    ctx = _ctx(fresh_store, radarr=radarr)
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    rows = _sent(ctx)[0].kwargs["reply_markup"].inline_keyboard
    assert (rows[0][0].text, rows[0][0].callback_data) == (
        "Import the movie", "stki:r:M1")
    q = await _import_tap(ctx, label="Import the movie", data="stki:r:M1")
    radarr.manual_import.assert_awaited_once_with(
        [{"path": "/dl/film.mkv", "movieId": 7, "quality": {"q": 1},
          "downloadId": "M1"}])
    assert "Sent the import (the movie)" in q.edits[0]["text"]


@pytest.mark.parametrize("cls,url", [
    (SonarrClient, "http://sonarr.test"), (RadarrClient, "http://radarr.test")])
async def test_clients_read_the_preview_and_send_the_manual_import_command(
        cls, url):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[] if request.method == "GET" else {})

    c = cls(url, "k")
    c._client = httpx.AsyncClient(base_url=f"{url}/api/v3",
                                  transport=httpx.MockTransport(handler))
    assert await c.get_manual_import("D1") == []
    await c.manual_import([{"path": "/a.mkv"}])
    get, post = seen
    assert get.url.path == "/api/v3/manualimport"
    assert dict(get.url.params) == {"downloadId": "D1",
                                    "filterExistingFiles": "false"}
    assert post.method == "POST" and post.url.path == "/api/v3/command"
    assert json.loads(post.content) == {
        "name": "ManualImport", "files": [{"path": "/a.mkv"}],
        "importMode": "auto"}
    await c.close()


def test_the_import_prefix_is_registered_with_the_gate_and_the_app():
    import inspect
    from bot import app as bot_app
    from bot.callback_prefixes import STUCK_IMPORT
    from bot.shared import _GATE_EXEMPT_PREFIXES
    assert STUCK_IMPORT in _GATE_EXEMPT_PREFIXES
    assert "stuck_import" in inspect.getsource(bot_app._build_app)


async def test_import_sends_a_finished_download_left_downloading(fresh_store):
    ctx, sonarr, _ = await _told_importable(
        fresh_store, PACK_PREVIEW, _finished_downloading_pack())
    q = await _import_tap(ctx)
    sonarr.manual_import.assert_awaited_once()
    assert "Sent the import (3 episodes)" in q.edits[0]["text"]


# --- sending: which errors change the keyboard --------------------------------

async def _first_dm(store, ctx):
    await _tv_fix(store, expected=[101, 102, 103])
    ctx.bot_data["sonarr"].get_queue_records.return_value = _pack_recs()
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)


def _markups(ctx):
    return [c.kwargs.get("reply_markup") for c in _sent(ctx)]


async def test_a_rejected_button_falls_back_to_a_plainer_keyboard(fresh_store):
    from telegram.error import BadRequest
    ctx = _ctx(fresh_store)
    results = [BadRequest("Button_url_invalid"),
               SimpleNamespace(message_id=501)]
    ctx.bot.send_message = AsyncMock(side_effect=results)
    await _first_dm(fresh_store, ctx)
    marks = _markups(ctx)
    assert len(marks) == 2
    assert any(b.url for row in marks[0].inline_keyboard for b in row)
    assert not any(b.url for row in marks[1].inline_keyboard for b in row)
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id == 501


async def test_a_flood_wait_retries_the_same_keyboard(fresh_store, monkeypatch):
    from telegram.error import RetryAfter
    sleeps = []

    async def fake_sleep(n):
        sleeps.append(n)

    monkeypatch.setattr(stuck_downloads.asyncio, "sleep", fake_sleep)
    ctx = _ctx(fresh_store)
    ctx.bot.send_message = AsyncMock(side_effect=[
        RetryAfter(3), SimpleNamespace(message_id=502)])
    await _first_dm(fresh_store, ctx)
    marks = _markups(ctx)
    assert len(marks) == 2
    assert marks[0].to_dict() == marks[1].to_dict()
    assert sleeps == [3]
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id == 502


async def test_a_dropped_connection_is_not_resent_in_the_same_check(fresh_store):
    from telegram.error import NetworkError
    ctx = _ctx(fresh_store)
    ctx.bot.send_message = AsyncMock(side_effect=NetworkError("reset"))
    await _first_dm(fresh_store, ctx)
    assert len(_sent(ctx)) == 1
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id is None


async def test_a_timeout_does_not_resend_in_the_same_check(fresh_store):
    from telegram.error import TimedOut
    ctx = _ctx(fresh_store)
    ctx.bot.send_message = AsyncMock(side_effect=TimedOut("slow"))
    await _first_dm(fresh_store, ctx)
    # one attempt, never a plainer-keyboard duplicate
    assert len(_sent(ctx)) == 1
    assert all(m.to_dict() == _markups(ctx)[0].to_dict() for m in _markups(ctx))
    assert (await fresh_store.list_stuck_downloads())[0].admin_msg_id is None


async def test_a_forbidden_error_does_not_try_other_keyboards(fresh_store):
    from telegram.error import Forbidden
    ctx = _ctx(fresh_store)
    ctx.bot.send_message = AsyncMock(side_effect=Forbidden("blocked"))
    await _first_dm(fresh_store, ctx)
    assert len(_sent(ctx)) == 1        # one attempt, not one per keyboard
