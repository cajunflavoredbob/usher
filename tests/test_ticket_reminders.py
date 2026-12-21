"""Ticket reminders go to whoever owes the next reply: the Admin when
the Reporter, anyone else or no one commented last, the Reporter (a comment
on the Ticket as the Admin, and a DM to a linked Reporter) when the Admin
did. Driven with a controllable clock over a real store and a fake Seerr,
like the other follow-up tests. The Reporter side of the comment webhook is in
test_webhook_handlers_comment.py and the settings in test_ticket_followups.py
and test_settings_overview.py."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import reminder_marks
from bot.ticket_followup_job import (reporter_reminder_text,
                                     run_ticket_followups)
from bot.webhook_handlers import handle_seerr_comment
from http_util import AmbiguousWriteError
from settings import DEFAULT_FOLLOWUP_REMINDER_TEXT
from tests.test_ticket_followups import (ADMIN, REPORTER, _day, _issue,
                                         _sent, _setup)

REPORTER_CHAT = 777   # the chat the Ticket was filed in, not the Reporter's own
ADMIN_SEERR = 5
REPORTER_SEERR = 6
THIRD_SEERR = 8
SAVED = "Any news on {title}? Tell me here."


def _issue_by(last, created_by=REPORTER_SEERR, status=1):
    return replace(_issue(status), created_by_id=created_by,
                   last_comment_user_id=last)


async def _setup_last(store, *, last, created_by=REPORTER_SEERR,
                      linked=True, text=SAVED):
    app, seerr = await _setup(store, issue=_issue_by(last, created_by),
                              chat_id=REPORTER_CHAT)
    seerr.get_admin_user_id = AsyncMock(return_value=ADMIN_SEERR)
    if linked:
        await store.link_with_plex(
            telegram_id=REPORTER, seerr_id=REPORTER_SEERR,
            seerr_display="Rep", plex_token="tok", plex_uuid="u",
            plex_username="rep")
    app.bot_data["settings_store"].settings.followup_reminder_text = text
    return app, seerr


def _to(app, chat_id):
    return [m for m in _sent(app) if m["chat_id"] == chat_id]


# --- who gets it ----------------------------------------------------------

@pytest.mark.parametrize("day", [3, 7])
@pytest.mark.parametrize("last", [REPORTER_SEERR, THIRD_SEERR, None])
async def test_a_reporter_or_third_party_or_nobody_last_reminds_the_admin(
        fresh_store, day, last):
    app, seerr = await _setup_last(fresh_store, last=last)
    await run_ticket_followups(app, _day(day))
    assert len(_sent(app)) == 1 and _sent(app)[0]["chat_id"] == ADMIN
    assert "is still open" in _sent(app)[0]["text"]
    seerr.add_issue_comment.assert_not_awaited()


@pytest.mark.parametrize("day", [3, 7])
async def test_the_admin_last_reminds_the_reporter_by_dm_and_one_comment(
        fresh_store, day):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await run_ticket_followups(app, _day(day))
    want = "Any news on Movie (2026)? Tell me here."
    assert [m["text"] for m in _sent(app)] == [want]
    assert _sent(app)[0]["chat_id"] == REPORTER
    seerr.add_issue_comment.assert_awaited_once_with(
        7, want, as_plex_token=None)


async def test_the_admin_account_that_is_the_api_key_counts_as_the_admin(
        fresh_store):
    # No Link for the Admin: only the key's account tells who the Admin is.
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await run_ticket_followups(app, _day(3))
    assert len(_to(app, REPORTER)) == 1


async def test_the_reporter_dm_goes_to_their_private_chat_not_the_filing_chat(
        fresh_store):
    app, _ = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await run_ticket_followups(app, _day(3))
    assert [m["chat_id"] for m in _sent(app)] == [REPORTER]
    assert _to(app, REPORTER_CHAT) == []


async def test_the_reporter_dm_has_reply_close_and_history_buttons(fresh_store):
    app, _ = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await run_ticket_followups(app, _day(3))
    kb = _sent(app)[0]["reply_markup"].inline_keyboard
    assert [b.callback_data for row in kb for b in row] == [
        "tkr:7", "tkrc:7", "tkopen:7"]


async def test_a_ticket_the_admin_account_reported_reminds_the_admin(
        fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR,
                                   created_by=ADMIN_SEERR)
    await run_ticket_followups(app, _day(3))
    assert [m["chat_id"] for m in _sent(app)] == [ADMIN]
    seerr.add_issue_comment.assert_not_awaited()


@pytest.mark.parametrize("what", ["no last commenter", "no admin account",
                                  "reporter unknown"])
async def test_when_it_cannot_be_told_the_admin_is_reminded(fresh_store, what):
    last, created_by = ADMIN_SEERR, REPORTER_SEERR
    if what == "no last commenter":
        last = None
    if what == "reporter unknown":
        created_by = None
    app, seerr = await _setup_last(fresh_store, last=last,
                                   created_by=created_by)
    if what == "no admin account":
        seerr.get_admin_user_id = AsyncMock(side_effect=RuntimeError("down"))
    await run_ticket_followups(app, _day(3))
    assert [m["chat_id"] for m in _sent(app)] == [ADMIN]
    seerr.add_issue_comment.assert_not_awaited()


async def test_the_admins_own_ticket_still_gets_no_reminder(fresh_store):
    app, seerr = await _setup(fresh_store, user_id=ADMIN)
    await run_ticket_followups(app, _day(8))
    assert _sent(app) == []
    seerr.add_issue_comment.assert_not_awaited()


# --- steps and failures -----------------------------------------------------

async def test_each_step_sends_one_reminder_to_whoever_owes_the_reply(
        fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(3, 5))
    assert len(_sent(app)) == 1
    # Now the Reporter has answered: the close-age step goes to the Admin.
    seerr.get_issue.return_value = _issue_by(REPORTER_SEERR)
    await run_ticket_followups(app, _day(7))
    await run_ticket_followups(app, _day(8))
    assert [m["chat_id"] for m in _sent(app)] == [REPORTER, ADMIN]
    assert seerr.add_issue_comment.await_count == 1


@pytest.mark.parametrize("last, goes_to, comments", [
    (ADMIN_SEERR, REPORTER, 1), (REPORTER_SEERR, ADMIN, 0)])
async def test_a_ticket_past_both_ages_gets_one_reminder_of_either_kind(
        fresh_store, last, goes_to, comments):
    app, seerr = await _setup_last(fresh_store, last=last)
    await run_ticket_followups(app, _day(9))
    await run_ticket_followups(app, _day(10))
    assert [m["chat_id"] for m in _sent(app)] == [goes_to]
    assert seerr.add_issue_comment.await_count == comments


async def test_a_failed_comment_is_logged_and_the_dm_still_goes(
        fresh_store, caplog):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    seerr.add_issue_comment.side_effect = RuntimeError("seerr down")
    await run_ticket_followups(app, _day(3))
    assert len(_to(app, REPORTER)) == 1
    assert "reminder comment failed" in caplog.text


async def test_a_failed_dm_is_logged_not_retried_and_the_comment_stays(
        fresh_store, caplog):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    app.bot.send_message.side_effect = RuntimeError("telegram down")
    await run_ticket_followups(app, _day(3))
    await run_ticket_followups(app, _day(3, 1))
    assert app.bot.send_message.await_count == 1
    assert seerr.add_issue_comment.await_count == 1
    assert "reminder DM failed" in caplog.text


async def test_the_step_is_claimed_before_the_comment_is_posted(fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    seen = {}

    async def post(*a, **k):
        seen["row"] = await fresh_store.get_ticket_followup(7)

    seerr.add_issue_comment.side_effect = post
    await run_ticket_followups(app, _day(3))
    assert seen["row"].admin_delay_at is not None


async def test_an_unlinked_reporter_gets_the_comment_and_no_dm(fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR,
                                   linked=False)
    await run_ticket_followups(app, _day(3))
    assert _sent(app) == []
    seerr.add_issue_comment.assert_awaited_once()


async def test_the_reporter_dm_is_recorded_with_the_button_gate(fresh_store):
    app, _ = await _setup_last(fresh_store, last=ADMIN_SEERR)
    app.bot.send_message.return_value = SimpleNamespace(
        message_id=55, chat_id=REPORTER)
    await run_ticket_followups(app, _day(3))
    entries = app.bot_data["btn_msgs"][REPORTER]
    assert [(e["chat_id"], e["message_id"]) for e in entries] == [
        (REPORTER, 55)]


# --- the text -----------------------------------------------------------------

async def test_a_blank_saved_text_sends_the_default(fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR, text="  ")
    await run_ticket_followups(app, _day(3))
    named = DEFAULT_FOLLOWUP_REMINDER_TEXT.replace("{title}", "Movie (2026)")
    assert _sent(app)[0]["text"] == named
    assert seerr.add_issue_comment.await_args.args[1] == named


async def test_the_dm_is_escaped_and_the_comment_is_not(fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR,
                                   text="a <b> & {title}")
    await run_ticket_followups(app, _day(3))
    assert _sent(app)[0]["text"] == "a &lt;b&gt; &amp; Movie (2026)"
    assert _sent(app)[0]["parse_mode"] == "HTML"
    assert seerr.add_issue_comment.await_args.args[1] == (
        "a <b> & Movie (2026)")


async def test_a_text_longer_than_a_telegram_message_is_cut_for_the_dm(
        fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR,
                                   text="word " * 2000)
    await run_ticket_followups(app, _day(3))
    assert len(_sent(app)[0]["text"]) <= 4096
    assert seerr.add_issue_comment.await_args.args[1] == ("word " * 2000).strip()


def test_a_blank_template_is_the_default_text():
    for blank in ("", "   \n", None):
        assert reporter_reminder_text(blank, "Movie", for_html=False) == (
            DEFAULT_FOLLOWUP_REMINDER_TEXT.replace("{title}", "Movie"))


def test_title_becomes_the_label_or_your_ticket():
    assert reporter_reminder_text("About {title}.", "Movie (2026)",
                         for_html=False) == "About Movie (2026)."
    assert reporter_reminder_text("About {title}.", "", for_html=False) == (
        "About your Ticket.")
    assert reporter_reminder_text("{title} and {title}", "X", for_html=False) == "X and X"


@pytest.mark.parametrize("template", [
    "{name} stays", "a { stray", "a } stray", "{0} and {} and {title.x}",
    "{{title}}", "{title"])
def test_other_braces_never_raise_and_stay_as_written(template):
    out = reporter_reminder_text(template, "T", for_html=False)
    assert out == template.replace("{title}", "T")


def test_the_label_is_not_read_as_a_placeholder():
    assert reporter_reminder_text("{title}", "{title} {x}", for_html=False) == (
        "{title} {x}")


def test_html_escapes_the_text_and_the_title_once():
    assert reporter_reminder_text("<i>{title}</i> &", "A & <B>", for_html=True) == (
        "&lt;i&gt;A &amp; &lt;B&gt;&lt;/i&gt; &amp;")
    assert reporter_reminder_text("<i>{title}</i> &", "A & <B>", for_html=False) == (
        "<i>A & <B></i> &")


# --- the webhook skips the reminder's own comment (end to end) ---------------

def _admin_comment_payload(text):
    return {"notification_type": "ISSUE_COMMENT",
            "issue": {"issue_id": 7, "reportedBy_username": "rep",
                      "issue_status": "OPEN"},
            "comment": {"commentedBy_username": "admin",
                        "comment_message": text},
            "media": {}}


async def _link_admin(store):
    await store.link_with_plex(
        telegram_id=ADMIN, seerr_id=ADMIN_SEERR, seerr_display="Adm",
        plex_token="t2", plex_uuid="u2", plex_username="admin")


async def test_the_webhook_arriving_before_the_post_returns_sends_nothing(
        fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await _link_admin(fresh_store)
    seen = []

    async def post(ticket_id, text, as_plex_token=None):
        before = app.bot.send_message.await_count
        await handle_seerr_comment(app, _admin_comment_payload(text))
        seen.append(app.bot.send_message.await_count - before)

    seerr.add_issue_comment.side_effect = post
    await run_ticket_followups(app, _day(3))
    assert seen == [0]
    assert [m["chat_id"] for m in _sent(app)] == [REPORTER]
    # A genuine later Admin comment is announced to the Reporter.
    await handle_seerr_comment(app, _admin_comment_payload("a real reply"))
    assert [m["chat_id"] for m in _sent(app)] == [REPORTER, REPORTER]


async def test_after_a_failed_post_a_different_admin_comment_is_still_announced(
        fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await _link_admin(fresh_store)
    seerr.add_issue_comment.side_effect = RuntimeError("down")
    await run_ticket_followups(app, _day(3))
    await handle_seerr_comment(app, _admin_comment_payload("a real reply"))
    assert [m["chat_id"] for m in _sent(app)] == [REPORTER, REPORTER]


async def test_an_ambiguous_post_then_its_webhook_gives_the_reporter_only_the_dm(
        fresh_store):
    app, seerr = await _setup_last(fresh_store, last=ADMIN_SEERR)
    await _link_admin(fresh_store)
    seerr.add_issue_comment.side_effect = AmbiguousWriteError("seerr")
    await run_ticket_followups(app, _day(3))
    await handle_seerr_comment(app, _admin_comment_payload(
        "Any news on Movie (2026)? Tell me here."))
    assert [m["chat_id"] for m in _sent(app)] == [REPORTER]
