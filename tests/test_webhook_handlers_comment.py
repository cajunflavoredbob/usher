"""Tests for bot.webhook_handlers.handle_seerr_comment notification routing.

The handler notifies the *other* party in the conversation: the reporter when
someone else comments, the admin when the reporter (or a third party) comments.
The writer is not notified about their own comment when the comment's text names
them and their Seerr id is the reporter's, the linked admin's, or the admin
key's. The
reporter-followup -> admin path is the v0.11.22 fix (User2's followup wasn't
reaching User1 because commenter == reporter short-circuited the whole handler).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from bot import reminder_marks
from bot.webhook_handlers import handle_seerr_comment
from bot.callback_prefixes import TK_OPEN, TK_REPLY
from tests._handler_harness import make_ctx, make_link


def _app(*, admin_id=999, admin_link=None, reporter_link=None):
    """Build a fake Application for the comment handler. `admin_link` is what
    store.get(admin_id) returns; `reporter_link` is what
    store.find_by_plex_username(reporter) returns."""
    app = make_ctx(admin_id=admin_id).application
    app.bot_data["store"].get = AsyncMock(return_value=admin_link)
    app.bot_data["store"].find_by_plex_username = AsyncMock(return_value=reporter_link)
    return app


def _payload(*, commenter, reporter="user2", status="OPEN", text="any update?"):
    return {
        "notification_type": "ISSUE_COMMENT",
        "issue": {
            "issue_id": 42,
            "reportedBy_username": reporter,
            "issue_status": status,
        },
        "comment": {
            "commentedBy_username": commenter,
            "comment_message": text,
        },
        "media": {},
    }


def _sent_chat_ids(app):
    return [c.kwargs["chat_id"] for c in app.bot.send_message.call_args_list]


# --- the v0.11.22 fix: reporter follows up -> admin gets notified -----------


async def test_reporter_followup_notifies_admin_not_reporter():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)

    # User2 (the reporter) comments on his own Ticket.
    await handle_seerr_comment(app, _payload(commenter="user2", reporter="user2"))

    ids = _sent_chat_ids(app)
    assert ids == [999], "only the admin should be DMed; reporter wrote it"


# --- admin replies -> reporter notified, admin not echoed -------------------


async def test_admin_reply_notifies_reporter_not_admin():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)

    # User1 (admin) comments; commenter == admin's plex username.
    await handle_seerr_comment(app, _payload(commenter="user1plex", reporter="user2"))

    ids = _sent_chat_ids(app)
    assert ids == [111], "only the reporter should be DMed; admin wrote it"


# --- third party comments -> both reporter and admin notified ---------------


async def test_third_party_comment_notifies_both():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)

    await handle_seerr_comment(app, _payload(commenter="someoneelse", reporter="user2"))

    ids = sorted(_sent_chat_ids(app))
    assert ids == [111, 999]


# --- admin is the reporter -> no double DM ----------------------------------


async def test_admin_is_reporter_no_double_dm():
    # Admin filed the Ticket themselves; a third party comments.
    admin = make_link(telegram_id=999, plex_username="user1plex")
    app = _app(admin_id=999, admin_link=admin, reporter_link=admin)

    await handle_seerr_comment(app, _payload(commenter="someoneelse", reporter="user1plex"))

    ids = _sent_chat_ids(app)
    assert ids == [999], "admin/reporter is the same chat -- notify once, not twice"


# --- buttons: Reply only when OPEN, History always --------------------------


def _callbacks(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


async def test_reply_and_history_present_when_open():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)

    await handle_seerr_comment(app, _payload(commenter="user2", status="OPEN"))

    cbs = _callbacks(app.bot.send_message.call_args.kwargs["reply_markup"])
    assert f"{TK_REPLY}:42" in cbs
    assert f"{TK_OPEN}:42" in cbs


async def test_history_present_no_reply_when_resolved():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)

    await handle_seerr_comment(app, _payload(commenter="user2", status="RESOLVED"))

    cbs = _callbacks(app.bot.send_message.call_args.kwargs["reply_markup"])
    assert cbs == [f"{TK_OPEN}:42"]   # History only, no Reply on a resolved ticket


# --- affected season/episode scope line -------------------------------------


async def test_scope_line_from_extra_array():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)
    # get_media_title is mocked to ("Movie Title", "2026") in the harness.
    payload = {
        "notification_type": "ISSUE_COMMENT",
        "issue": {"issue_id": 42, "reportedBy_username": "user2", "issue_status": "OPEN"},
        "comment": {"commentedBy_username": "user2", "comment_message": "still broken"},
        "media": {"media_type": "tv", "tmdbId": 555},
        "extra": [
            {"name": "Affected Season", "value": "1"},
            {"name": "Affected Episode", "value": "5"},
        ],
    }
    await handle_seerr_comment(app, payload)
    text = app.bot.send_message.call_args.kwargs["text"]
    assert "Season 1, Episode 5" in text


async def test_scope_line_falls_back_to_api_when_payload_has_none():
    """Regression: the comment webhook carries no `extra`
    array, so the scope fell through to "All seasons" and contradicted the
    create DM, which correctly said Season 6, Episode 9. The handler must now
    resolve the ticket's real scope instead of guessing."""
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)
    app.bot_data["seerr"].get_issue = AsyncMock(return_value=SimpleNamespace(
        problem_season=6, problem_episode=9,
    ))
    payload = {
        "notification_type": "ISSUE_COMMENT",
        "issue": {"issue_id": 47, "reportedBy_username": "user2", "issue_status": "OPEN"},
        "comment": {"commentedBy_username": "user2", "comment_message": "still s6 ep 10"},
        "media": {"media_type": "tv", "tmdbId": 555},
        # no `extra` array -- exactly what Seerr sends for ISSUE_COMMENT
    }
    await handle_seerr_comment(app, payload)
    text = app.bot.send_message.call_args.kwargs["text"]
    assert "Season 6, Episode 9" in text
    assert "All seasons" not in text


async def test_scope_line_omitted_when_scope_unknowable():
    """No payload scope and no API answer -> no scope line, rather than a
    fabricated "All seasons"."""
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    app = _app(admin_id=999, admin_link=admin, reporter_link=reporter)
    app.bot_data["seerr"].get_issue = AsyncMock(return_value=SimpleNamespace(
        problem_season=None, problem_episode=None,
    ))
    payload = {
        "notification_type": "ISSUE_COMMENT",
        "issue": {"issue_id": 47, "reportedBy_username": "user2", "issue_status": "OPEN"},
        "comment": {"commentedBy_username": "user2", "comment_message": "still broken"},
        "media": {"media_type": "tv", "tmdbId": 555},
    }
    await handle_seerr_comment(app, payload)
    text = app.bot.send_message.call_args.kwargs["text"]
    assert "All seasons" not in text
    assert "Season" not in text


# --- guards -----------------------------------------------------------------


async def test_empty_comment_dropped():
    app = _app()
    await handle_seerr_comment(app, _payload(commenter="user2", text="   "))
    app.bot.send_message.assert_not_called()


async def test_reporter_followup_admin_unlinked_nobody_notified():
    """Reporter comments but no admin_id is configured and reporter wrote it,
    so there's no one to route to."""
    app = _app(admin_id=None, admin_link=None, reporter_link=None)
    await handle_seerr_comment(app, _payload(commenter="user2", reporter="user2"))
    app.bot.send_message.assert_not_called()


# --- the follow-up job's reminder comment is not announced -------------------

REMINDER = "Any news on Movie?\nReply here."


def _reminder_app():
    admin = make_link(telegram_id=999, plex_username="user1plex")
    reporter = make_link(telegram_id=111, plex_username="user2")
    return _app(admin_id=999, admin_link=admin, reporter_link=reporter)


async def test_the_marked_reminder_text_is_not_announced():
    app = _reminder_app()
    reminder_marks.mark(app.bot_data, 42, REMINDER)
    # Seerr hands the text back with other line endings and spaces around it.
    await handle_seerr_comment(app, _payload(
        commenter="user1plex", reporter="user2",
        text="  Any news on Movie?\r\nReply here.\n"))
    app.bot.send_message.assert_not_called()


async def test_the_mark_is_used_once():
    app = _reminder_app()
    reminder_marks.mark(app.bot_data, 42, REMINDER)
    for _ in range(2):
        await handle_seerr_comment(app, _payload(
            commenter="user1plex", reporter="user2", text=REMINDER))
    assert _sent_chat_ids(app) == [111]


async def test_a_mark_on_another_ticket_skips_nothing_here():
    app = _reminder_app()
    reminder_marks.mark(app.bot_data, 43, REMINDER)
    await handle_seerr_comment(app, _payload(
        commenter="user1plex", reporter="user2", text=REMINDER))
    assert _sent_chat_ids(app) == [111]


async def test_a_reporter_reply_in_the_window_is_announced_and_the_reminder_is_still_skipped():
    app = _reminder_app()
    reminder_marks.mark(app.bot_data, 42, REMINDER)
    await handle_seerr_comment(app, _payload(commenter="user2",
                                             reporter="user2"))
    assert _sent_chat_ids(app) == [999]
    await handle_seerr_comment(app, _payload(
        commenter="user1plex", reporter="user2", text=REMINDER))
    assert _sent_chat_ids(app) == [999]


async def test_a_different_admin_comment_in_the_window_is_announced():
    app = _reminder_app()
    reminder_marks.mark(app.bot_data, 42, REMINDER)
    await handle_seerr_comment(app, _payload(
        commenter="user1plex", reporter="user2", text="a real reply"))
    assert _sent_chat_ids(app) == [111]
    # The mark is still there for the reminder's own comment.
    await handle_seerr_comment(app, _payload(
        commenter="user1plex", reporter="user2", text=REMINDER))
    assert _sent_chat_ids(app) == [111]


async def test_the_marked_reminder_is_skipped_without_asking_seerr_who_wrote_it():
    app = _reminder_app()
    app.bot_data["seerr"].get_issue = AsyncMock(
        side_effect=RuntimeError("seerr down"))
    reminder_marks.mark(app.bot_data, 42, REMINDER)
    await handle_seerr_comment(app, _payload(
        commenter="somebody else", reporter="user2", text=REMINDER))
    app.bot.send_message.assert_not_called()
    app.bot_data["seerr"].get_issue.assert_not_awaited()


async def test_a_mark_that_was_never_answered_expires(monkeypatch):
    app = _reminder_app()
    now = [1000.0]
    monkeypatch.setattr(reminder_marks.time, "monotonic", lambda: now[0])
    reminder_marks.mark(app.bot_data, 42, REMINDER)
    now[0] += reminder_marks.MARK_SECONDS + 1
    await handle_seerr_comment(app, _payload(
        commenter="user1plex", reporter="user2", text=REMINDER))
    assert _sent_chat_ids(app) == [111]
