"""Ticket follow-ups: the record written when a Ticket is filed, the hourly
job's reminders for a Ticket with no Auto-fix and its question and
auto-close for one with an Auto-fix (driven with a controllable clock over a
real store and a fake Seerr), the closed-webhook mark, and the panel's
Tickets settings (the on/off box, the two ages and the reminder text)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import webui
from bot import ticket_flow
from bot.callback_prefixes import TK_FIX, TK_OPEN
from bot.ticket_followup_job import run_ticket_followups
from bot.webhook_handlers import handle_seerr_resolved
from const import db_time
from fix_result import FixResult
from seerr import CreatedIssue, IssueListItem
from settings import DEFAULT_FOLLOWUP_REMINDER_TEXT, Settings
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
REPORTER = 42
FILED = datetime(2030, 6, 1, 12, 0, tzinfo=timezone.utc)


def _issue(status=1, description="no sound after 10 minutes"):
    return IssueListItem(
        id=7, issue_type=2, status=status, created_at="", tmdb_id=1,
        media_type="movie", problem_season=None, problem_episode=None,
        created_by="x", description=description)


async def _setup(store, *, user_id=REPORTER, autofix=False, issue=None,
                 enabled=True, chat_id=None):
    await store.add_ticket_followup(
        ticket_id=7, user_id=user_id, chat_id=chat_id or user_id,
        label="Movie (2026)",
        filed_at=db_time(FILED), autofix_ran=autofix,
        pending_id=3 if autofix else None)
    settings = Settings()
    settings.ticket_followups_enabled = enabled
    seerr = SimpleNamespace(
        get_issue=AsyncMock(return_value=issue or _issue()),
        resolve_issue=AsyncMock(), add_issue_comment=AsyncMock())
    app = SimpleNamespace(
        bot=AsyncMock(),
        bot_data={"store": store, "seerr": seerr, "admin_id": ADMIN,
                  "settings_store": SimpleNamespace(settings=settings)})
    return app, seerr


def _sent(app):
    return [c.kwargs for c in app.bot.send_message.await_args_list]


def _day(n, hours=0):
    return FILED + timedelta(days=n, hours=hours)


# --- the record ------------------------------------------------------------

async def test_filing_a_ticket_writes_one_followup_record():
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER),
                   user_data={"issue_type": 2, "media": {
                       "type": "movie", "tmdb_id": 5, "seerr_media_id": 15,
                       "title": "Movie", "year": "2026"},
                       "season": None, "episode": None, "description": "x"})
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    ctx.bot_data["store"].add_ticket_followup = AsyncMock()
    upd = make_update(callback_data="x", user_id=REPORTER)
    await ticket_flow._submit_ticket_inner(upd, ctx, autofix=False)
    store = ctx.bot_data["store"]
    store.add_ticket_followup.assert_awaited_once()
    kw = store.add_ticket_followup.await_args.kwargs
    assert kw["ticket_id"] == 7 and kw["user_id"] == REPORTER
    assert kw["autofix_ran"] is False and kw["pending_id"] is None


async def test_the_record_holds_the_autofix_and_its_poller_row():
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=REPORTER),
                   user_data={"issue_type": 1, "media": {
                       "type": "movie", "tmdb_id": 5, "seerr_media_id": 15,
                       "title": "Movie", "year": "2026"},
                       "season": None, "episode": None, "description": "x"})
    ctx.bot_data["autofix_allow_all"] = True
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    store = ctx.bot_data["store"]
    store.add_ticket_followup = AsyncMock()
    store.log_autofix = AsyncMock(return_value=1)
    store.add_pending_autofix = AsyncMock(return_value=31)
    run = AsyncMock(return_value=FixResult.success(
        "ok", steps_done=["delete", "search"],
        poll_info={"movie_id": 3}))
    upd = make_update(callback_data="x", user_id=REPORTER)
    with patch.object(ticket_flow, "run_arr_action", run):
        await ticket_flow._submit_ticket_inner(upd, ctx, autofix=True)
    kw = store.add_ticket_followup.await_args.kwargs
    assert kw["autofix_ran"] is True and kw["pending_id"] == 31


async def test_a_record_has_the_fields_ticket_05_needs(fresh_store):
    await fresh_store.add_ticket_followup(
        ticket_id=7, user_id=REPORTER, chat_id=5, label="L",
        filed_at=db_time(FILED), autofix_ran=True, pending_id=3)
    row = await fresh_store.get_ticket_followup(7)
    assert (row.autofix_ran, row.pending_id, row.answered, row.closed) == (
        True, 3, False, False)
    assert (row.asked_at, row.admin_delay_at, row.admin_close_at,
            row.auto_closed_at) == (None, None, None, None)
    assert await fresh_store.get_ticket_followup(8) is None


# --- the job ---------------------------------------------------------------

async def test_reminders_at_day_3_and_day_7_once_each_and_never_a_close(
        fresh_store):
    app, seerr = await _setup(fresh_store)
    await run_ticket_followups(app, _day(2, 23))
    assert _sent(app) == []
    await run_ticket_followups(app, _day(3))
    sent = _sent(app)
    assert len(sent) == 1 and sent[0]["chat_id"] == ADMIN
    await run_ticket_followups(app, _day(3, 5))   # same day, next hourly run
    assert len(_sent(app)) == 1
    await run_ticket_followups(app, _day(6, 23))
    assert len(_sent(app)) == 1
    await run_ticket_followups(app, _day(7))
    assert len(_sent(app)) == 2
    await run_ticket_followups(app, _day(30))
    assert len(_sent(app)) == 2
    seerr.resolve_issue.assert_not_awaited()   # never closed
    row = await fresh_store.get_ticket_followup(7)
    assert row.closed is False and row.auto_closed_at is None


async def test_a_ticket_past_both_ages_gets_one_reminder(fresh_store):
    app, _ = await _setup(fresh_store)
    await run_ticket_followups(app, _day(9))
    await run_ticket_followups(app, _day(10))
    assert len(_sent(app)) == 1


async def test_the_reminder_names_title_type_description_and_age(fresh_store):
    app, _ = await _setup(fresh_store)
    await run_ticket_followups(app, _day(3, 2))
    msg = _sent(app)[0]
    text = msg["text"]
    assert "#7" in text and "Movie (2026)" in text
    assert "Audio" in text and "no sound after 10 minutes" in text
    assert "3 days" in text
    buttons = [b.callback_data for r in msg["reply_markup"].inline_keyboard
               for b in r]
    assert buttons == [f"{TK_OPEN}:7", f"{TK_FIX}:7"]


async def test_the_send_time_is_written_before_the_dm(fresh_store):
    app, _ = await _setup(fresh_store)
    seen = {}

    async def send(**kwargs):
        seen["row"] = await fresh_store.get_ticket_followup(7)
        raise RuntimeError("telegram down")

    app.bot.send_message = AsyncMock(side_effect=send)
    await run_ticket_followups(app, _day(3))
    assert seen["row"].admin_delay_at is not None
    await run_ticket_followups(app, _day(3, 1))
    assert app.bot.send_message.await_count == 1   # not retried every hour


async def test_a_ticket_closed_in_seerr_is_marked_closed_and_skipped(
        fresh_store):
    app, seerr = await _setup(fresh_store, issue=_issue(status=2))
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []
    assert (await fresh_store.get_ticket_followup(7)).closed is True
    seerr.get_issue.reset_mock()
    await run_ticket_followups(app, _day(7))
    seerr.get_issue.assert_not_awaited()   # a closed row is not walked again


async def test_a_ticket_closed_by_the_webhook_gets_no_reminder(fresh_store):
    app, _ = await _setup(fresh_store)
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = fresh_store
    ctx.bot_data["settings_store"].settings.tg_notify_issues = False
    await handle_seerr_resolved(
        ctx.application, {"issue": {"issue_id": 7}, "media": {}})
    assert (await fresh_store.get_ticket_followup(7)).closed is True
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []


async def test_the_admins_own_ticket_gets_no_reminder(fresh_store):
    app, seerr = await _setup(fresh_store, user_id=ADMIN)
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(8))
    assert _sent(app) == []


async def test_followups_off_sends_nothing(fresh_store):
    app, seerr = await _setup(fresh_store, enabled=False)
    await run_ticket_followups(app, _day(8))
    assert _sent(app) == []
    seerr.get_issue.assert_not_awaited()


async def test_a_seerr_failure_skips_the_row_and_retries_next_tick(fresh_store):
    app, seerr = await _setup(fresh_store)
    seerr.get_issue.side_effect = RuntimeError("down")
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []
    seerr.get_issue.side_effect = None
    seerr.get_issue.return_value = _issue()
    await run_ticket_followups(app, _day(3, 1))
    assert len(_sent(app)) == 1


async def test_a_ticket_deleted_in_seerr_is_marked_closed(fresh_store):
    from http_util import NotFoundAPIError
    app, seerr = await _setup(fresh_store)
    seerr.get_issue.side_effect = NotFoundAPIError("gone", service="Seerr")
    await run_ticket_followups(app, _day(3))
    assert (await fresh_store.get_ticket_followup(7)).closed is True


async def test_the_reminder_is_recorded_with_the_button_gate(fresh_store):
    app, _ = await _setup(fresh_store)
    app.bot.send_message.return_value = SimpleNamespace(
        message_id=55, chat_id=ADMIN)
    await run_ticket_followups(app, _day(3))
    entries = app.bot_data["btn_msgs"][ADMIN]
    assert [(e["chat_id"], e["message_id"]) for e in entries] == [(ADMIN, 55)]


# --- settings and the panel ------------------------------------------------

def test_defaults_are_on_3_and_7():
    s = Settings()
    assert (s.ticket_followups_enabled, s.followup_delay_days,
            s.autoclose_days) == (True, 3, 7)
    again = Settings.from_dict(s.to_dict())
    assert (again.ticket_followups_enabled, again.followup_delay_days,
            again.autoclose_days) == (True, 3, 7)


def test_saved_values_load_and_junk_falls_back():
    s = Settings.from_dict({"followup_delay_days": 2, "autoclose_days": 5,
                            "ticket_followups_enabled": False})
    assert (s.ticket_followups_enabled, s.followup_delay_days,
            s.autoclose_days) == (False, 2, 5)
    s = Settings.from_dict({"followup_delay_days": 0, "autoclose_days": "x"})
    assert (s.followup_delay_days, s.autoclose_days) == (3, 7)
    s = Settings.from_dict({"followup_delay_days": 9, "autoclose_days": 4})
    assert s.autoclose_days > s.followup_delay_days


SECRET = b"0123456789abcdef0123456789abcdef"
_SESSION = webui._make_session_cookie(SECRET, "admin")
CSRF = webui.generate_csrf_token(SECRET, _SESSION.rsplit(".", 1)[-1])


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.delenv("USHER_WEBHOOK_SECRET", raising=False)
    path = tmp_path / "settings.json"
    store = webui.SettingsStore(path)
    store.settings.admin.username = "admin"
    store.settings.admin.password_hash = "x"
    store.save()
    app = web.Application()
    webui.attach_webui(app, settings_store=store, session_secret=SECRET,
                       data_dir=tmp_path, settings_path=path,
                       db_path=tmp_path / "mappings.sqlite")
    async with TestClient(TestServer(app)) as c:
        c.store = store
        c.path = path
        yield c


async def _post(c, **fields):
    data = {"csrf_token": CSRF, **fields}
    return await c.post("/admin/tickets", data=data,
                        cookies={webui.SESSION_COOKIE: _SESSION,
                                 "usher_csrf": CSRF})


async def test_panel_shows_the_defaults(client):
    r = await client.get("/admin/tickets", cookies={webui.SESSION_COOKIE: _SESSION})
    html = await r.text()
    assert 'name="followup_delay_days" value="3"' in html
    assert 'name="autoclose_days" value="7"' in html
    assert 'name="ticket_followups_enabled" checked' in html


async def test_panel_saves_and_reloads(client):
    r = await _post(client, followup_delay_days="2", autoclose_days="9",
                    ticket_followups_enabled="on")
    assert r.status == 200
    reloaded = webui.SettingsStore(client.path).settings
    assert (reloaded.followup_delay_days, reloaded.autoclose_days,
            reloaded.ticket_followups_enabled) == (2, 9, True)
    r = await _post(client, followup_delay_days="2", autoclose_days="9")
    assert webui.SettingsStore(client.path).settings \
        .ticket_followups_enabled is False


@pytest.mark.parametrize("delay,close", [("5", "5"), ("5", "4"), ("0", "7"),
                                         ("x", "7"), ("3", "")])
async def test_panel_refuses_bad_ages_with_a_message(client, delay, close):
    r = await _post(client, followup_delay_days=delay, autoclose_days=close)
    assert r.status == 400
    text = await r.text()
    assert ("must be greater than the Follow-up delay" in text
            or "must be a whole number of 1 or more" in text)
    s = webui.SettingsStore(client.path).settings
    assert (s.followup_delay_days, s.autoclose_days) == (3, 7)


# --- the reminder text -----------------------------------------------------

def test_the_reminder_text_defaults_and_round_trips():
    s = Settings()
    assert s.followup_reminder_text == DEFAULT_FOLLOWUP_REMINDER_TEXT
    assert "{title}" in DEFAULT_FOLLOWUP_REMINDER_TEXT
    s.followup_reminder_text = "Any news on {title}?"
    again = Settings.from_dict(s.to_dict())
    assert again.followup_reminder_text == "Any news on {title}?"


@pytest.mark.parametrize("saved", [{}, {"followup_reminder_text": ""},
                                   {"followup_reminder_text": " \n\t "},
                                   {"followup_reminder_text": None},
                                   {"followup_reminder_text": 5}])
def test_an_old_file_or_an_empty_text_loads_the_default(saved):
    assert Settings.from_dict(saved).followup_reminder_text == (
        DEFAULT_FOLLOWUP_REMINDER_TEXT)


def test_the_default_reminder_names_the_ticket_title():
    from bot.ticket_followup_job import reporter_reminder_text
    assert reporter_reminder_text(None, "Movie (2026)", for_html=False) == (
        "Just checking in on Movie (2026). Is it still a problem? Reply here, "
        "or close it if it's working now.")


def test_the_previous_default_saved_as_shown_loads_as_the_current_default():
    old = ("Just checking in on this Ticket. Is it still a problem? Reply "
           "here, or close it if it's working now.")
    assert Settings.from_dict({"followup_reminder_text": old}
                              ).followup_reminder_text == (
        DEFAULT_FOLLOWUP_REMINDER_TEXT)


def test_a_customised_text_without_the_placeholder_is_left_alone():
    custom = "Just checking in on this Ticket. Any luck?"
    s = Settings.from_dict({"followup_reminder_text": custom})
    assert s.followup_reminder_text == custom
    from bot.ticket_followup_job import reporter_reminder_text
    assert reporter_reminder_text(custom, "Movie", for_html=False) == custom


def test_a_saved_text_loads_trimmed():
    s = Settings.from_dict({"followup_reminder_text": "  Still there?\n"})
    assert s.followup_reminder_text == "Still there?"


async def test_panel_shows_the_default_text_in_its_own_field(client):
    r = await client.get("/admin/tickets",
                         cookies={webui.SESSION_COOKIE: _SESSION})
    html = await r.text()
    assert re.search(r'<textarea[^>]*name="followup_reminder_text"[^>]*>'
                     + re.escape(DEFAULT_FOLLOWUP_REMINDER_TEXT)
                     + r'</textarea>', html)
    assert "{title}" in html


async def test_panel_saves_the_text_and_it_is_in_the_settings_file(client):
    r = await _post(client, followup_delay_days="3", autoclose_days="7",
                    followup_reminder_text="Any news on {title}?\r\nReply.")
    assert r.status == 200
    saved = webui.SettingsStore(client.path).settings
    assert saved.followup_reminder_text == "Any news on {title}?\nReply."
    # The backup zips this file as it is (webui.backup_download).
    on_disk = json.loads(client.path.read_text(encoding="utf-8"))
    assert on_disk["followup_reminder_text"] == "Any news on {title}?\nReply."


async def test_panel_saving_an_empty_text_stores_the_default(client):
    await _post(client, followup_delay_days="3", autoclose_days="7",
                followup_reminder_text="Custom")
    r = await _post(client, followup_delay_days="3", autoclose_days="7",
                    followup_reminder_text="  ")
    assert r.status == 200
    assert webui.SettingsStore(client.path).settings.followup_reminder_text == (
        DEFAULT_FOLLOWUP_REMINDER_TEXT)


async def test_panel_save_without_the_text_field_keeps_the_saved_text(client):
    await _post(client, followup_delay_days="3", autoclose_days="7",
                followup_reminder_text="Custom")
    await _post(client, followup_delay_days="3", autoclose_days="8")
    assert webui.SettingsStore(client.path).settings.followup_reminder_text == (
        "Custom")


async def test_panel_takes_a_text_of_exactly_the_limit(client):
    exact = "x" * webui.FOLLOWUP_REMINDER_MAX
    r = await _post(client, followup_delay_days="3", autoclose_days="7",
                    followup_reminder_text=exact)
    assert r.status == 200
    assert webui.SettingsStore(client.path).settings.followup_reminder_text == (
        exact)


async def test_panel_refuses_a_text_over_the_limit_and_keeps_what_was_typed(
        client):
    long = "x" * (webui.FOLLOWUP_REMINDER_MAX + 1)
    r = await _post(client, followup_delay_days="3", autoclose_days="7",
                    followup_reminder_text=long)
    assert r.status == 400
    text = await r.text()
    assert f"{webui.FOLLOWUP_REMINDER_MAX} characters or fewer" in text
    assert long in text
    assert webui.SettingsStore(client.path).settings.followup_reminder_text != (
        long)


async def test_panel_note_says_who_gets_the_reminder(client):
    r = await client.get("/admin/tickets",
                         cookies={webui.SESSION_COOKIE: _SESSION})
    html = await r.text()
    assert "whoever owes the next reply" in html
