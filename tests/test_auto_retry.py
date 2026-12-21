"""Tests for automatic retry of failed Requests: the MEDIA_FAILED webhook
queues a row, the 10-minute job retries due rows on the schedule, and a row
ends quietly when the Request is settled."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from bot.auto_retry import (delay_before_try, enqueue_failed_request,
                            run_auto_retry, wait_words)
from bot.callback_prefixes import RQ_ADMIN_RETRY
from bot.webhook_handlers import handle_seerr_media
from http_util import NotFoundAPIError, PermanentAPIError
from seerr import (REQUEST_STATUS_APPROVED, REQUEST_STATUS_FAILED,
                   RequestListItem)
from settings import Settings
from store import UserStore

from tests._handler_harness import make_ctx

ADMIN_ID = 999
USER_ID = 42
NOW = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
HOUR, DAY = 3600, 24 * 3600


def _app(store, *, on=True, tries=3):
    ctx = make_ctx(admin_id=ADMIN_ID, bot_data_overrides={"store": store})
    cfg = ctx.bot_data["settings_store"].settings
    cfg.auto_retry_failed, cfg.auto_retry_tries = on, tries
    return ctx.application


def _item(status):
    return RequestListItem(id=12, status=status, media_type="movie", tmdb_id=550)


def _seerr(app, status=REQUEST_STATUS_FAILED, retry_error=None):
    seerr = app.bot_data["seerr"]
    seerr.get_request = AsyncMock(return_value=_item(status))
    seerr.retry_request = AsyncMock(side_effect=retry_error)
    return seerr


async def _queue(app, request_id=12, chat_id=USER_ID, now=NOW):
    return await enqueue_failed_request(app, request_id, 550, "movie",
                                        chat_id, 7, now=now)


def _failed_payload():
    return {
        "notification_type": "MEDIA_FAILED",
        "subject": "Some Movie (2026)",
        "media": {"media_type": "movie", "tmdbId": 550},
        "request": {"request_id": "12", "requestedBy_username": "user1plex"},
    }


async def _webhook_app(store, **kw):
    await store.link_with_plex(
        telegram_id=USER_ID, seerr_id=7, seerr_display="U", plex_token="t",
        plex_uuid="u", plex_username="user1plex")
    return _app(store, **kw)


def _texts(app):
    return {c.kwargs["chat_id"]: c.kwargs["text"]
            for c in app.bot.send_message.call_args_list}


# --- the webhook queues a row ------------------------------------------------

async def test_failed_event_adds_one_row_with_the_switch_on(fresh_store):
    app = await _webhook_app(fresh_store)
    await handle_seerr_media(app, _failed_payload())
    await handle_seerr_media(app, _failed_payload())  # a repeat refreshes
    rows = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert [(r.request_id, r.tmdb_id, r.media_type, r.requester_chat_id,
             r.tries) for r in rows] == [(12, 550, "movie", USER_ID, 0)]


async def test_failed_event_adds_nothing_with_the_switch_off(fresh_store):
    app = await _webhook_app(fresh_store, on=False)
    await handle_seerr_media(app, _failed_payload())
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []
    assert "try again" not in _texts(app)[USER_ID]
    assert "Auto-retry" not in _texts(app)[ADMIN_ID]


async def test_a_refresh_keeps_tries_and_the_schedule(fresh_store):
    app = _app(fresh_store)
    await _queue(app)
    await fresh_store.schedule_failed_retry(12, 2, "2026-11-15 12:00:00")
    await enqueue_failed_request(app, 12, 550, "movie", USER_ID, 7, now=NOW)
    (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert (row.tries, row.next_try_at) == (2, "2026-11-15 12:00:00")


async def test_dms_say_when_the_retry_comes(fresh_store):
    app = await _webhook_app(fresh_store)
    await handle_seerr_media(app, _failed_payload())
    texts = _texts(app)
    assert "Usher will try again in about 1 hour." in texts[USER_ID]
    assert "Auto-retry is on" in texts[ADMIN_ID]


async def test_admin_alarm_keeps_its_retry_button(fresh_store):
    app = await _webhook_app(fresh_store)
    await handle_seerr_media(app, _failed_payload())
    call = [c for c in app.bot.send_message.call_args_list
            if c.kwargs["chat_id"] == ADMIN_ID][0]
    buttons = [b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard
               for b in row]
    assert f"{RQ_ADMIN_RETRY}:12" in buttons


async def test_rows_survive_a_restart(tmp_db_path, fresh_token_crypto):
    first = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    await _queue(_app(first))
    again = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    rows = await again.list_due_failed_retries("2999-01-01 00:00:00")
    assert [r.request_id for r in rows] == [12]


# --- the job ------------------------------------------------------------------

async def test_a_row_not_yet_due_is_left_alone(fresh_store):
    app = _app(fresh_store)
    seerr = _seerr(app)
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(minutes=59))
    seerr.get_request.assert_not_called()


async def test_a_due_failed_row_retries_and_follows_the_schedule(fresh_store):
    app = _app(fresh_store, tries=5)
    seerr = _seerr(app)
    await _queue(app)
    when = NOW
    waits = []
    for expected_tries in (1, 2, 3, 4):
        when = when + timedelta(seconds=delay_before_try(expected_tries - 1))
        await run_auto_retry(app, when)
        (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
        assert row.tries == expected_tries
        waits.append((datetime.strptime(row.next_try_at, "%Y-%m-%d %H:%M:%S")
                      .replace(tzinfo=timezone.utc) - when).total_seconds())
    assert seerr.retry_request.await_count == 4
    assert waits == [6 * HOUR, DAY, DAY, DAY]


async def test_a_request_no_longer_failed_ends_the_row_quietly(fresh_store):
    app = _app(fresh_store)
    seerr = _seerr(app, status=REQUEST_STATUS_APPROVED)
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(hours=2))
    seerr.retry_request.assert_not_called()
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []
    app.bot.send_message.assert_not_called()


async def test_a_deleted_request_ends_the_row_quietly(fresh_store):
    app = _app(fresh_store)
    seerr = _seerr(app)
    seerr.get_request.side_effect = NotFoundAPIError("gone", status_code=404)
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(hours=2))
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []
    app.bot.send_message.assert_not_called()


async def test_a_409_ends_the_row_quietly(fresh_store):
    app = _app(fresh_store)
    _seerr(app, retry_error=PermanentAPIError("conflict", status_code=409))
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(hours=2))
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []
    app.bot.send_message.assert_not_called()


async def test_job_give_up_tells_requester_and_admin_once(fresh_store):
    # Webhook never saw the last failure: the job's check says it, once each.
    app = _app(fresh_store, tries=2)
    seerr = _seerr(app)
    await _queue(app)
    when = NOW
    for tries_made in range(3):  # two retries, then the final check
        when = when + timedelta(seconds=delay_before_try(tries_made))
        await run_auto_retry(app, when)
    assert seerr.retry_request.await_count == 2
    texts = _texts(app)
    assert "needs the Admin" in texts[USER_ID]
    assert "no more automatic tries" in texts[ADMIN_ID].lower()
    assert app.bot.send_message.await_count == 2
    admin_call = [c for c in app.bot.send_message.call_args_list
                  if c.kwargs["chat_id"] == ADMIN_ID][0]
    assert f"{RQ_ADMIN_RETRY}:12" in _buttons(admin_call)
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []
    await run_auto_retry(app, when + timedelta(days=3))  # nothing left to say
    assert app.bot.send_message.await_count == 2


async def test_job_give_up_obeys_the_requester_switch(fresh_store):
    app = _app(fresh_store, tries=1)
    _seerr(app)
    cfg = app.bot_data["settings_store"].settings
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(hours=1))
    cfg.tg_notify_requester = False
    await run_auto_retry(app, NOW + timedelta(hours=1) + timedelta(days=1))
    assert list(_texts(app)) == [ADMIN_ID]


async def test_job_give_up_for_the_admins_own_request_is_one_dm_with_retry(
        fresh_store):
    app = _app(fresh_store, tries=1)
    _seerr(app)
    cfg = app.bot_data["settings_store"].settings
    cfg.tg_notify_requester = False  # the Admin's DM does not depend on it
    await _queue(app, chat_id=ADMIN_ID)
    await run_auto_retry(app, NOW + timedelta(hours=1))
    await run_auto_retry(app, NOW + timedelta(hours=1) + timedelta(days=1))
    (call,) = app.bot.send_message.call_args_list
    assert call.kwargs["chat_id"] == ADMIN_ID
    assert "needs the Admin" not in call.kwargs["text"]
    assert "no more automatic tries" in call.kwargs["text"].lower()
    assert f"{RQ_ADMIN_RETRY}:12" in _buttons(call)


# --- the last failure ---------------------------------------------------------

def _buttons(call):
    return [b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard
            for b in row]


async def _fail_after(app, store, tries_made):
    await store.schedule_failed_retry(12, tries_made, "2026-11-15 12:00:00")
    app.bot.send_message.reset_mock()
    await handle_seerr_media(app, _failed_payload())


async def test_last_failure_says_no_more_tries_to_both(fresh_store):
    app = await _webhook_app(fresh_store)
    await handle_seerr_media(app, _failed_payload())
    await _fail_after(app, fresh_store, 3)
    texts = _texts(app)
    for chat in (USER_ID, ADMIN_ID):
        assert "No more automatic tries will be made" in texts[chat]
        assert "try again" not in texts[chat]
        assert "next try" not in texts[chat]
    admin_call = [c for c in app.bot.send_message.call_args_list
                  if c.kwargs["chat_id"] == ADMIN_ID][0]
    assert f"{RQ_ADMIN_RETRY}:12" in _buttons(admin_call)


async def test_last_failure_marks_the_row_told_and_the_job_ends_it_silently(
        fresh_store):
    app = await _webhook_app(fresh_store)
    seerr = _seerr(app)
    await handle_seerr_media(app, _failed_payload())
    await _fail_after(app, fresh_store, 3)
    (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert row.told is True
    app.bot.send_message.reset_mock()
    await run_auto_retry(app, NOW + timedelta(days=30))
    app.bot.send_message.assert_not_called()
    seerr.retry_request.assert_not_called()
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []


async def test_a_told_row_is_never_retried_even_when_the_tries_are_raised(
        fresh_store):
    app = await _webhook_app(fresh_store)
    seerr = _seerr(app)
    await handle_seerr_media(app, _failed_payload())
    await _fail_after(app, fresh_store, 3)
    app.bot_data["settings_store"].settings.auto_retry_tries = 5
    app.bot.send_message.reset_mock()
    await run_auto_retry(app, NOW + timedelta(days=30))
    seerr.retry_request.assert_not_called()
    app.bot.send_message.assert_not_called()
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []


async def test_a_duplicate_failure_after_the_last_one_stays_final(fresh_store):
    app = await _webhook_app(fresh_store)
    await handle_seerr_media(app, _failed_payload())
    await _fail_after(app, fresh_store, 3)
    app.bot.send_message.reset_mock()
    await handle_seerr_media(app, _failed_payload())  # a resent webhook
    for text in _texts(app).values():
        assert "No more automatic tries will be made" in text
        assert "try again" not in text and "next try" not in text
    (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert (row.tries, row.told) == (3, True)


async def test_a_failure_after_the_job_ended_the_row_starts_a_new_schedule(
        fresh_store):
    app = await _webhook_app(fresh_store)
    _seerr(app)
    await handle_seerr_media(app, _failed_payload())
    await _fail_after(app, fresh_store, 3)
    await run_auto_retry(app, NOW + timedelta(days=30))  # row gone
    app.bot.send_message.reset_mock()
    await handle_seerr_media(app, _failed_payload())  # a manual Retry failed
    assert "Usher will try again in about 1 hour" in _texts(app)[USER_ID]
    (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert (row.tries, row.told) == (0, False)


async def test_a_failure_landing_during_the_retry_call_sees_the_raised_count_and_is_final(
        fresh_store):
    # Seerr fires the failure webhook while the job still awaits its retry.
    app = await _webhook_app(fresh_store, tries=1)
    await _queue(app)
    seen = {}

    async def retry(request_id):
        app.bot.send_message.reset_mock()
        await handle_seerr_media(app, _failed_payload())
        seen.update(_texts(app))
    seerr = _seerr(app)
    seerr.retry_request = AsyncMock(side_effect=retry)
    await run_auto_retry(app, NOW + timedelta(hours=1))
    assert "No more automatic tries will be made" in seen[USER_ID]
    assert "try again" not in seen[USER_ID]
    (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert (row.tries, row.told) == (1, True)


async def test_a_409_from_the_retry_deletes_the_row(
        fresh_store):
    app = _app(fresh_store)
    _seerr(app, retry_error=PermanentAPIError("conflict", status_code=409))
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(hours=2))
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []


async def test_an_untold_row_out_of_tries_gives_up_then_is_deleted(fresh_store):
    app = _app(fresh_store, tries=1)
    _seerr(app)
    await _queue(app)
    await fresh_store.schedule_failed_retry(12, 1, "2026-11-14 13:00:00")
    await run_auto_retry(app, NOW + timedelta(hours=2))
    assert set(_texts(app)) == {USER_ID, ADMIN_ID}
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []


# Both paths: who is told when, per switch. Each case is (requester switch,
# admin-failed switch, who is the Requester) -> chats told.
_SWITCH_CASES = [
    (True, True, "user", {USER_ID, ADMIN_ID}),
    (False, True, "user", {ADMIN_ID}),
    (True, False, "user", {USER_ID}),
    (False, False, "user", set()),
    (True, True, "admin", {ADMIN_ID}),
    (False, True, "admin", {ADMIN_ID}),
    (True, False, "admin", {ADMIN_ID}),
    (False, False, "admin", set()),
]


async def _final_by_webhook(app, store, who):
    username = "user1plex"
    if who == "admin":
        await store.link_with_plex(
            telegram_id=ADMIN_ID, seerr_id=8, seerr_display="A",
            plex_token="t", plex_uuid="a", plex_username="adminplex")
        username = "adminplex"
    payload = _failed_payload()
    payload["request"]["requestedBy_username"] = username
    await handle_seerr_media(app, payload)
    await store.schedule_failed_retry(12, 3, "2026-11-15 12:00:00")
    app.bot.send_message.reset_mock()
    await handle_seerr_media(app, payload)


async def _final_by_job(app, store, who):
    _seerr(app)
    app.bot_data["settings_store"].settings.auto_retry_tries = 1
    await _queue(app, chat_id=ADMIN_ID if who == "admin" else USER_ID)
    await store.schedule_failed_retry(12, 1, "2026-11-14 13:00:00")
    app.bot.send_message.reset_mock()
    await run_auto_retry(app, NOW + timedelta(hours=2))


import pytest  # noqa: E402


@pytest.mark.parametrize("path", ["webhook", "job"])
@pytest.mark.parametrize("req_on,admin_on,who,told", _SWITCH_CASES)
async def test_final_messages_obey_both_switches_on_both_paths(
        fresh_store, path, req_on, admin_on, who, told):
    app = await _webhook_app(fresh_store)
    cfg = app.bot_data["settings_store"].settings
    cfg.tg_notify_requester, cfg.tg_notify_admin_failed = req_on, admin_on
    run = _final_by_webhook if path == "webhook" else _final_by_job
    await run(app, fresh_store, who)
    texts = _texts(app)
    assert set(texts) == told
    for text in texts.values():
        assert "No more automatic tries will be made" in text
    if USER_ID in texts:
        # The Requester is sent to the Admin only when the Admin was told.
        assert ("needs the Admin" in texts[USER_ID]) is admin_on
    if who == "admin" and told:
        assert "Auto-retry gave up" in texts[ADMIN_ID]
        assert "needs the Admin" not in texts[ADMIN_ID]
        (call,) = app.bot.send_message.call_args_list
        assert f"{RQ_ADMIN_RETRY}:12" in _buttons(call)
    if who == "user" and admin_on:
        assert "Auto-retry gave up" in texts[ADMIN_ID]


# --- the store ----------------------------------------------------------------

async def test_store_failed_retry_round_trip(fresh_store):
    assert await fresh_store.get_failed_retry(12) is None
    await fresh_store.upsert_failed_retry(12, 550, "movie", USER_ID, 7,
                                          "2026-11-14 13:00:00")
    row = await fresh_store.get_failed_retry(12)
    assert (row.request_id, row.tries, row.told, row.next_try_at) == (
        12, 0, False, "2026-11-14 13:00:00")
    await fresh_store.mark_failed_retry_told(12)
    await fresh_store.upsert_failed_retry(12, 550, "movie", USER_ID, 7,
                                          "2030-01-01 00:00:00")  # a refresh
    row = await fresh_store.get_failed_retry(12)
    assert (row.told, row.next_try_at) == (True, "2026-11-14 13:00:00")


async def test_a_database_from_before_the_told_column_gets_it(
        tmp_db_path, fresh_token_crypto):
    import sqlite3
    with sqlite3.connect(tmp_db_path) as c:
        c.execute(
            "CREATE TABLE failed_retries (request_id INTEGER PRIMARY KEY, "
            "tmdb_id INTEGER NOT NULL DEFAULT 0, media_type TEXT NOT NULL "
            "DEFAULT '', requester_chat_id INTEGER, requester_seerr_id "
            "INTEGER, tries INTEGER NOT NULL DEFAULT 0, next_try_at TEXT "
            "NOT NULL)")
        c.execute("INSERT INTO failed_retries (request_id, tries, next_try_at)"
                  " VALUES (12, 2, '2026-11-14 13:00:00')")
        c.execute("PRAGMA user_version = 6")
    store = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    row = await store.get_failed_retry(12)
    assert (row.tries, row.told) == (2, False)


async def test_a_tries_setting_of_one_ends_at_the_first_retry_failing(
        fresh_store):
    app = await _webhook_app(fresh_store, tries=1)
    await handle_seerr_media(app, _failed_payload())
    assert "Usher will try again" in _texts(app)[USER_ID]
    await _fail_after(app, fresh_store, 1)
    assert "No more automatic tries" in _texts(app)[USER_ID]


async def test_a_setting_lowered_below_the_tries_made_ends_it_too(fresh_store):
    app = await _webhook_app(fresh_store, tries=5)
    await handle_seerr_media(app, _failed_payload())
    await fresh_store.schedule_failed_retry(12, 2, "2026-11-15 12:00:00")
    app.bot_data["settings_store"].settings.auto_retry_tries = 1
    app.bot.send_message.reset_mock()
    await handle_seerr_media(app, _failed_payload())
    assert "No more automatic tries" in _texts(app)[ADMIN_ID]


async def test_last_failure_requester_dm_obeys_the_switch(fresh_store):
    app = await _webhook_app(fresh_store)
    await handle_seerr_media(app, _failed_payload())
    app.bot_data["settings_store"].settings.tg_notify_requester = False
    await _fail_after(app, fresh_store, 3)
    texts = _texts(app)
    assert USER_ID not in texts
    assert "No more automatic tries" in texts[ADMIN_ID]


async def test_last_failure_of_the_admins_own_request_is_one_dm_with_retry(
        fresh_store):
    await fresh_store.link_with_plex(
        telegram_id=ADMIN_ID, seerr_id=8, seerr_display="A", plex_token="t",
        plex_uuid="a", plex_username="adminplex")
    app = _app(fresh_store)
    app.bot_data["settings_store"].settings.tg_notify_requester = False
    payload = _failed_payload()
    payload["request"]["requestedBy_username"] = "adminplex"
    await handle_seerr_media(app, payload)
    await fresh_store.schedule_failed_retry(12, 3, "2026-11-15 12:00:00")
    app.bot.send_message.reset_mock()
    await handle_seerr_media(app, payload)
    (call,) = app.bot.send_message.call_args_list
    assert call.kwargs["chat_id"] == ADMIN_ID
    assert "No more automatic tries will be made" in call.kwargs["text"]
    assert "needs the Admin" not in call.kwargs["text"]
    assert f"{RQ_ADMIN_RETRY}:12" in _buttons(call)


async def test_a_row_with_no_requester_chat_tells_only_the_admin(fresh_store):
    app = _app(fresh_store, tries=1)
    _seerr(app)
    await _queue(app, chat_id=None)
    await run_auto_retry(app, NOW + timedelta(hours=1))
    await run_auto_retry(app, NOW + timedelta(hours=1) + timedelta(days=1))
    assert list(_texts(app)) == [ADMIN_ID]
    assert await fresh_store.list_due_failed_retries("2999-01-01 00:00:00") == []


async def test_the_job_does_nothing_with_the_switch_off(fresh_store):
    app = _app(fresh_store)
    seerr = _seerr(app)
    await _queue(app)
    app.bot_data["settings_store"].settings.auto_retry_failed = False
    await run_auto_retry(app, NOW + timedelta(hours=2))
    seerr.get_request.assert_not_called()


async def test_one_broken_row_does_not_stop_the_others(fresh_store):
    app = _app(fresh_store)
    seerr = _seerr(app)

    async def get(request_id):
        if request_id == 12:
            raise RuntimeError("boom")
        return _item(REQUEST_STATUS_FAILED)
    seerr.get_request = AsyncMock(side_effect=get)
    await _queue(app, request_id=12)
    await _queue(app, request_id=13)
    await run_auto_retry(app, NOW + timedelta(hours=2))
    seerr.retry_request.assert_awaited_once_with(13)


# --- settings and wording -------------------------------------------------------

def test_settings_defaults_and_limits():
    s = Settings.from_dict({})
    assert (s.auto_retry_failed, s.auto_retry_tries) == (True, 3)
    s = Settings.from_dict({"auto_retry_failed": False, "auto_retry_tries": 5})
    assert (s.auto_retry_failed, s.auto_retry_tries) == (False, 5)
    assert Settings.from_dict({"auto_retry_tries": 6}).auto_retry_tries == 3
    assert Settings.from_dict({"auto_retry_tries": 0}).auto_retry_tries == 3


def test_wait_words():
    assert wait_words(HOUR) == "in about 1 hour"
    assert wait_words(6 * HOUR) == "in about 6 hours"
    assert wait_words(20 * 60) == "in about 20 minutes"


def test_panel_shows_both_settings():
    from settings import Settings as S
    import webui
    page = webui._topic_page("retries",
                             S(auto_retry_failed=True, auto_retry_tries=4),
                                webhook_url="http://x/webhook/seerr",
                                csrf_token="t")
    assert 'name="auto_retry_failed" checked' in page
    assert 'name="auto_retry_tries" value="4"' in page


async def test_a_refused_retry_still_counts_as_a_try(fresh_store):
    app = _app(fresh_store)
    _seerr(app, retry_error=PermanentAPIError("boom", status_code=500))
    await _queue(app)
    await run_auto_retry(app, NOW + timedelta(hours=2))
    (row,) = await fresh_store.list_due_failed_retries("2999-01-01 00:00:00")
    assert row.tries == 1
