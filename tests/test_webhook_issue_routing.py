"""Ticket DMs are routed by Seerr user id, not by the user-editable display
name in the webhook payload. The id comes from fetching the issue with the
admin key (same approach as the MEDIA path's _resolve_requester)."""
from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from bot import reminder_marks
from bot.webhook_handlers import (
    handle_seerr_comment,
    handle_seerr_reported,
    handle_seerr_resolved,
)
from seerr import IssueListItem
from tests._handler_harness import make_ctx, make_link

ADMIN_TG, REPORTER_TG, VICTIM_TG = 999, 111, 222
ADMIN_SID, REPORTER_SID, VICTIM_SID = 1, 5, 8


def _issue(*, reporter_id=REPORTER_SID, commenter_id=ADMIN_SID, writers=None):
    # By default the one comment, "hello" (see _payload), is the newest.
    if writers is None:
        writers = [(commenter_id, "hello")]
    return IssueListItem(
        id=42, issue_type=1, status=1, created_at="", tmdb_id=1,
        media_type="movie", problem_season=None, problem_episode=None,
        created_by="x", created_by_id=reporter_id,
        last_comment_user_id=commenter_id,
        comment_writers=writers,
    )


def _app(issue, *, admin_sid=ADMIN_SID):
    admin = replace(make_link(telegram_id=ADMIN_TG, plex_username="adminplex"),
                    seerr_id=admin_sid)
    reporter = replace(make_link(telegram_id=REPORTER_TG, plex_username="reporterplex"),
                       seerr_id=REPORTER_SID)
    victim = replace(make_link(telegram_id=VICTIM_TG, plex_username="victimplex"),
                     seerr_id=VICTIM_SID)
    by_sid = {ADMIN_SID: admin, REPORTER_SID: reporter, VICTIM_SID: victim}
    by_name = {"adminplex": admin, "reporterplex": reporter, "victimplex": victim}
    app = make_ctx(admin_id=ADMIN_TG).application
    store = app.bot_data["store"]
    store.get = AsyncMock(return_value=admin)
    store.find_by_seerr_id = AsyncMock(side_effect=lambda i: by_sid.get(i))
    store.find_by_plex_username = AsyncMock(side_effect=lambda n: by_name.get(n))
    seerr = app.bot_data["seerr"]
    if isinstance(issue, Exception):
        seerr.get_issue = AsyncMock(side_effect=issue)
    else:
        seerr.get_issue = AsyncMock(return_value=issue)
    seerr.get_admin_user_id = AsyncMock(return_value=ADMIN_SID)
    return app


def _payload(*, reporter, commenter=None, text="hello"):
    p = {
        "issue": {"issue_id": 42, "reportedBy_username": reporter,
                  "issue_status": "OPEN", "issue_type": "VIDEO"},
        "media": {},
        "message": "broken",
    }
    if commenter is not None:
        p["comment"] = {"commentedBy_username": commenter,
                        "comment_message": text}
    return p


def _sent(app):
    return sorted(c.kwargs["chat_id"] for c in app.bot.send_message.call_args_list)


async def test_comment_reaches_reporter_with_custom_display_name():
    app = _app(_issue())
    await handle_seerr_comment(app, _payload(reporter="Cool Name", commenter="Admin Display"))
    assert _sent(app) == [REPORTER_TG]


async def test_comment_spoofed_reporter_name_does_not_reroute_to_victim():
    # Payload display name claims to be the victim's plex username.
    app = _app(_issue())
    await handle_seerr_comment(app, _payload(reporter="victimplex", commenter="Admin Display"))
    assert VICTIM_TG not in _sent(app)
    assert _sent(app) == [REPORTER_TG]


async def test_comment_spoofed_commenter_name_does_not_hide_dm():
    # A third party (id 8) names themselves like the reporter; the reporter
    # must still be told because the ids differ.
    app = _app(_issue(commenter_id=VICTIM_SID))
    await handle_seerr_comment(app, _payload(reporter="reporterplex", commenter="reporterplex"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_admins_own_comment_never_dms_admin_even_with_other_display_name():
    # Admin comments through the API key (no linked plex name match).
    app = _app(_issue(commenter_id=ADMIN_SID))
    app.bot_data["store"].get = AsyncMock(return_value=None)
    await handle_seerr_comment(app, _payload(reporter="x", commenter="Whatever"))
    assert ADMIN_TG not in _sent(app)
    assert _sent(app) == [REPORTER_TG]


async def test_reporters_own_comment_goes_to_admin_only():
    app = _app(_issue(commenter_id=REPORTER_SID))
    await handle_seerr_comment(app, _payload(reporter="Cool Name", commenter="Cool Name"))
    assert _sent(app) == [ADMIN_TG]


async def test_comment_falls_back_to_username_when_fetch_fails():
    app = _app(RuntimeError("seerr down"))
    await handle_seerr_comment(app, _payload(reporter="reporterplex", commenter="adminplex"))
    assert _sent(app) == [REPORTER_TG]


async def test_resolved_reaches_reporter_with_custom_display_name():
    app = _app(_issue())
    await handle_seerr_resolved(app, _payload(reporter="Cool Name"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_resolved_spoofed_name_does_not_dm_victim():
    app = _app(_issue())
    await handle_seerr_resolved(app, _payload(reporter="victimplex"))
    assert VICTIM_TG not in _sent(app)


async def test_reported_by_admin_with_custom_display_name_is_not_dmed():
    app = _app(_issue(reporter_id=ADMIN_SID))
    await handle_seerr_reported(app, _payload(reporter="Boss Man"))
    assert _sent(app) == []


async def test_reported_by_someone_named_like_admin_is_still_dmed():
    app = _app(_issue(reporter_id=REPORTER_SID))
    await handle_seerr_reported(app, _payload(reporter="adminplex"))
    assert _sent(app) == [ADMIN_TG]


async def test_admin_replying_under_key_id_on_own_ticket_dms_nobody():
    # Admin filed the Ticket as their linked account (id 3) and replied
    # through the API key (id 1): same person, so no self-DM.
    app = _app(_issue(reporter_id=3, commenter_id=ADMIN_SID), admin_sid=3)
    await handle_seerr_comment(app, _payload(reporter="x", commenter="y"))
    assert _sent(app) == []


# --- the writer is found by the comment's text, not the newest comment ------


async def test_reporters_comment_with_admins_comment_newest_notifies_admin_not_reporter():
    app = _app(_issue(commenter_id=ADMIN_SID, writers=[
        (REPORTER_SID, "it still stutters"), (ADMIN_SID, "looking now")]))
    await handle_seerr_comment(app, _payload(
        reporter="Cool Name", commenter="Cool Name", text="it still stutters"))
    assert _sent(app) == [ADMIN_TG]


async def test_admins_comment_with_reporters_comment_newest_notifies_reporter_not_admin():
    app = _app(_issue(commenter_id=REPORTER_SID, writers=[
        (ADMIN_SID, "try again now"), (REPORTER_SID, "thanks")]))
    await handle_seerr_comment(app, _payload(
        reporter="Cool Name", commenter="Boss", text="try again now"))
    assert _sent(app) == [REPORTER_TG]


@pytest.mark.parametrize("newest", [ADMIN_SID, REPORTER_SID, VICTIM_SID])
async def test_third_partys_comment_notifies_both_whatever_is_newest(newest):
    app = _app(_issue(commenter_id=newest, writers=[
        (VICTIM_SID, "me too"), (newest, "looking now")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="me too"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_the_same_text_from_different_people_notifies_both_once_each():
    app = _app(_issue(commenter_id=ADMIN_SID, writers=[
        (REPORTER_SID, "ok"), (ADMIN_SID, "ok")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="ok"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_a_text_no_comment_matches_notifies_both_once_each():
    app = _app(_issue(commenter_id=ADMIN_SID, writers=[
        (REPORTER_SID, "one"), (ADMIN_SID, "two")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="not there"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_a_matching_comment_with_no_user_id_notifies_both():
    app = _app(_issue(commenter_id=ADMIN_SID, writers=[
        (None, "hello"), (ADMIN_SID, "later")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="hello"))
    assert _sent(app) == sorted([ADMIN_TG, REPORTER_TG])


async def test_the_same_text_twice_by_one_person_names_that_person():
    app = _app(_issue(commenter_id=ADMIN_SID, writers=[
        (REPORTER_SID, "ping"), (REPORTER_SID, "ping"), (ADMIN_SID, "x")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="ping"))
    assert _sent(app) == [ADMIN_TG]


async def test_text_matches_across_line_endings_and_edge_spaces():
    app = _app(_issue(commenter_id=ADMIN_SID, writers=[
        (REPORTER_SID, "a\nb"), (ADMIN_SID, "later")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="  a\r\nb \n"))
    assert _sent(app) == [ADMIN_TG]


@pytest.mark.parametrize("writer,other", [(REPORTER_SID, ADMIN_SID),
                                          (ADMIN_SID, REPORTER_SID)])
async def test_an_empty_comment_is_dropped_whoever_wrote_it(writer, other):
    app = _app(_issue(writers=[(writer, ""), (other, "x")]))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="   "))
    assert _sent(app) == []


async def test_comments_without_any_user_id_fall_back_to_the_username_match():
    app = _app(_issue(commenter_id=None, writers=[
        (None, "hello"), (None, "later")]))
    await handle_seerr_comment(app, _payload(
        reporter="reporterplex", commenter="adminplex"))
    assert _sent(app) == [REPORTER_TG]


async def test_an_unknown_writer_is_one_notice_when_admin_is_the_reporter():
    app = _app(_issue(reporter_id=ADMIN_SID, commenter_id=ADMIN_SID, writers=[
        (REPORTER_SID, "ok"), (VICTIM_SID, "ok")]), admin_sid=ADMIN_SID)
    app.bot_data["store"].find_by_seerr_id = AsyncMock(
        return_value=replace(make_link(telegram_id=ADMIN_TG, plex_username="adminplex"),
                             seerr_id=ADMIN_SID))
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="ok"))
    assert _sent(app) == [ADMIN_TG]


@pytest.mark.parametrize("newest", [REPORTER_SID, ADMIN_SID])
async def test_the_reminders_own_comment_is_not_announced_whoever_is_newest(newest):
    app = _app(_issue(commenter_id=newest, writers=[
        (ADMIN_SID, "reminder text"), (newest, "hi")]))
    reminder_marks.mark(app.bot_data, 42, "reminder text")
    await handle_seerr_comment(app, _payload(
        reporter="x", commenter="y", text="reminder text"))
    assert _sent(app) == []
