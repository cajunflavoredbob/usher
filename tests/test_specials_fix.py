"""A Ticket on the Specials (season 0) stays the Specials up to the Admin's Fix
(#216). A season 0 Ticket with no episode is the Specials or a whole show, so the report flow ends a
whole-Specials report's message with a fixed mark line and tries to record each
Specials Ticket it files in the store. The Fix, Ask the Admin, the playback line, the
Admin's DMs and the Ticket card and list read the mark or that record. A
season 0 Ticket Usher cannot tell apart gets no whole-scope Fix. The Fix runs
on a real Sonarr client over a fake transport and a real temporary store.

The last part pins the ids and scope that the Admin's Redownload and Mark
Failed and the blocklist on a repeat send to Sonarr and Radarr, the title a
picked search result puts in the draft and the action a subtitle picker runs
(findings 09-6 and 10-6 of the full audit)."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import autofix_poll, ticket_flow
from bot.ask_admin import _build_admin_dm
from bot.autofix_poll import Repeat, _blocklist_on_repeat
from bot.callback_prefixes import (TK_BACK, TK_FIX, TK_FIX_CONFIRM,
                                   TK_FIX_MARK_FAILED, TK_FIX_REDOWNLOAD,
                                   TK_FIX_SUB_LANG, TK_FIX_SUB_SYNC)
from bot.playback import playback_lines
from bot.shared import PICK_TYPE, format_media_label, whole_specials
from bot.ticket_flow import _show_search_results, ticket_pick_media
from bot.tickets import (_build_ticket_detail, apply_fix, tickets_hub_list,
                         tk_fix, tk_fix_confirm, tk_fix_mark_failed,
                         tk_fix_redownload, tk_fix_subtitle_language,
                         tk_fix_subtitles)
from bot.webhook_handlers import (handle_seerr_comment, handle_seerr_reported,
                                  handle_seerr_resolved)
from fix_result import FixResult
from fix_result import ReleaseFingerprint as FP
from seerr import SPECIALS_MARK, CreatedIssue, IssueListItem, MediaResult
from tests._handler_harness import make_ctx, make_link, make_update
from tests.test_admin_subtitle_fix import _ctx as _subtitle_ctx
from tests.test_autofix_blocklist_on_repeat import _fix as _repeat_row
from tests.test_seerr_get_issue import _client as _seerr_client
from tests.test_seerr_get_issue import _payload as _seerr_payload
from tests.test_subtitle_fix import hist, sub
from tests.test_webhook_handlers_comment import _payload as _comment_payload
from tests.test_webhook_handlers_reported import _app as _reported_app
from tests.test_webhook_handlers_reported import _payload as _reported_payload
from tests.test_whole_scope_fix import FakeSonarr, _ep

ADMIN = 999
USER = 42

# Two regular seasons and the Specials: episode ids 1-3 hold files 11, 12
# and 21; Specials episodes 6 and 7 hold files 1 and 2, and 9 has no file.
SHOW = [_ep(1, 1, 1, 11), _ep(2, 1, 2, 12), _ep(3, 2, 1, 21),
        _ep(6, 0, 1, 1), _ep(7, 0, 2, 2), _ep(9, 0, 3)]
GRABS = {1: {"id": 501, "downloadId": "s1"}, 2: {"id": 501, "downloadId": "s1"},
         3: {"id": 502, "downloadId": "s2"},
         6: {"id": 601, "downloadId": "sp1"}, 7: {"id": 602, "downloadId": "sp2"}}

REFUSAL = "could be about the Specials or the whole show"


def _when(hours: float) -> str:
    """A Seerr createdAt this many hours from now."""
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")


def _ticket(*, season=0, episode=None, created_at=None, specials_marked=False,
            **kw) -> IssueListItem:
    """A Ticket as get_issue reads it. By default `specials_marked` is False: its report read, with no Specials mark."""
    return IssueListItem(
        id=42, issue_type=1, status=1,
        created_at=created_at or _when(2), tmdb_id=7, media_type="tv",
        problem_season=season, problem_episode=episode, created_by="someone",
        specials_marked=specials_marked, **kw)


def _ctx(store, ticket, fake):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = store
    ctx.bot_data["sonarr"] = fake.client
    ctx.bot_data["seerr"].get_issue.return_value = ticket
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 42)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2020")
    return ctx


async def _tap(handler, ctx, data):
    upd = make_update(callback_data=data, user_id=ADMIN)
    await handler(upd, ctx)
    return upd


def _flat(markup):
    return [(b.text, b.callback_data)
            for row in markup.inline_keyboard for b in row]


def _untouched(fake):
    assert fake.deleted == [] and fake.searched == [] and fake.blocklisted == []


# --- the Sonarr scope -------------------------------------------------------------


async def test_a_specials_scope_reads_only_season_zero_files():
    fake = FakeSonarr(SHOW)
    scope, err = await fake.client.read_scope(42, 0)
    assert err is None
    assert [e.id for e in scope.episodes] == [6, 7]
    assert scope.line == "Specials: 2 episode files"
    assert await fake.client.describe_scope(42, 0) == "Specials: 2 episode files"


async def test_a_specials_scope_with_no_file_only_searches_the_specials():
    fake = FakeSonarr([_ep(1, 1, 1, 11), _ep(9, 0, 3)])
    result = await fake.client.auto_fix_scope(42, 0)
    assert result.status == "ok"
    assert "Specials: no episode had a file" in result.message
    assert fake.searched == [[9]]
    assert fake.deleted == [] and fake.blocklisted == []


# --- the Admin's Fix on a Specials Ticket ------------------------------------------


async def test_the_fix_menu_on_a_specials_ticket_counts_only_the_specials_files(
        fresh_store):
    await fresh_store.add_specials_ticket(42)
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(), fake)
    upd = await _tap(tk_fix, ctx, f"{TK_FIX}:42")
    text = upd.callback_query.edits[-1]["text"]
    assert "Specials: 2 episode files" in text
    assert "Whole show" not in text
    _untouched(fake)


@pytest.mark.parametrize("handler,data,letter", [
    (tk_fix_redownload, f"{TK_FIX_REDOWNLOAD}:42", "d"),
    (tk_fix_mark_failed, f"{TK_FIX_MARK_FAILED}:42", "m")])
async def test_the_confirm_on_a_specials_ticket_names_the_specials_and_deletes_nothing(
        fresh_store, handler, data, letter):
    await fresh_store.add_specials_ticket(42)
    fake = FakeSonarr(SHOW, grabs=GRABS)
    ctx = _ctx(fresh_store, _ticket(), fake)
    upd = await _tap(handler, ctx, data)
    edit = upd.callback_query.edits[-1]
    assert "Show (2020) - Specials" in edit["text"]
    assert "Specials: 2 episode files" in edit["text"]
    assert "re-search 2 episode files across 1 season." in edit["text"]
    assert _flat(edit["reply_markup"])[0][1] == f"{TK_FIX_CONFIRM}:42:{letter}:2"
    _untouched(fake)


async def test_redownload_on_a_specials_ticket_deletes_and_searches_only_the_specials(
        fresh_store):
    await fresh_store.add_specials_ticket(42)
    fake = FakeSonarr(SHOW, grabs=GRABS)
    ctx = _ctx(fresh_store, _ticket(), fake)
    await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:d:2")
    assert sorted(fake.deleted) == [1, 2]
    assert fake.searched == [[6, 7, 9]]
    assert fake.blocklisted == []
    (row,) = await fresh_store.list_pending_autofixes()
    assert (row.sonarr_series_id, row.expected_episode_ids) == (8, [6, 7, 9])
    assert row.sonarr_season == 0
    assert row.label == "Show (2020) - Specials"


async def test_mark_failed_on_a_specials_ticket_blocklists_only_the_specials_grabs(
        fresh_store):
    await fresh_store.add_specials_ticket(42)
    fake = FakeSonarr(SHOW, grabs=GRABS)
    ctx = _ctx(fresh_store, _ticket(), fake)
    await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:m:2")
    assert sorted(fake.blocklisted) == [601, 602]
    assert sorted(fake.deleted) == [1, 2]
    assert fake.searched == [[6, 7, 9]]


async def test_a_fix_on_one_specials_episode_deletes_only_that_episode_file(
        fresh_store):
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(episode=2), fake)
    await _tap(tk_fix_redownload, ctx, f"{TK_FIX_REDOWNLOAD}:42")
    assert fake.deleted == [2]
    assert fake.searched == [[7]]


# --- a season 0 Ticket Usher cannot tell apart ---------------------------------------


@pytest.mark.parametrize("handler,data", [
    (tk_fix_redownload, f"{TK_FIX_REDOWNLOAD}:42"),
    (tk_fix_mark_failed, f"{TK_FIX_MARK_FAILED}:42"),
    (tk_fix_confirm, f"{TK_FIX_CONFIRM}:42:d:3"),
    (tk_fix_confirm, f"{TK_FIX_CONFIRM}:42:m:3")])
async def test_a_season_zero_ticket_made_before_the_specials_record_is_refused(
        fresh_store, handler, data):
    fake = FakeSonarr(SHOW, grabs=GRABS)
    ctx = _ctx(fresh_store, _ticket(created_at="2026-05-29T12:00:00Z"), fake)
    upd = await _tap(handler, ctx, data)
    text = upd.callback_query.edits[-1]["text"]
    assert f"#42 {REFUSAL}, so" in text
    assert "won't run on it. Fix it by hand." in text
    _untouched(fake)
    assert await fresh_store.list_pending_autofixes() == []


async def test_the_fix_menu_on_a_ticket_it_cannot_tell_apart_shows_the_refusal_and_only_back(
        fresh_store):
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(created_at="2026-05-29T12:00:00Z"), fake)
    upd = await _tap(tk_fix, ctx, f"{TK_FIX}:42")
    edit = upd.callback_query.edits[-1]
    assert REFUSAL in edit["text"]
    assert _flat(edit["reply_markup"]) == [("⬅️ Back", f"{TK_BACK}:42")]


async def test_a_season_zero_ticket_made_within_the_clock_margin_is_refused(
        fresh_store):
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(created_at=_when(0.5)), fake)
    upd = await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:d:3")
    assert REFUSAL in upd.callback_query.edits[-1]["text"]
    _untouched(fake)


async def test_a_season_zero_ticket_the_report_flow_filed_without_a_specials_record_is_refused(
        fresh_store):
    await fresh_store.add_ticket_followup(
        ticket_id=42, user_id=USER, chat_id=USER, label="Show",
        filed_at="2026-05-29 12:00:00")
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(), fake)
    upd = await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:d:3")
    assert REFUSAL in upd.callback_query.edits[-1]["text"]
    _untouched(fake)


async def test_the_fix_menu_on_a_seerr_whole_show_ticket_counts_every_season_from_one(
        fresh_store):
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(), fake)
    upd = await _tap(tk_fix, ctx, f"{TK_FIX}:42")
    assert ("Whole show: 3 episode files across 2 seasons"
            in upd.callback_query.edits[-1]["text"])


async def test_a_seerr_whole_show_ticket_made_after_the_record_began_runs_on_every_season_from_one(
        fresh_store):
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(), fake)
    await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:d:3")
    assert sorted(fake.deleted) == [11, 12, 21]
    assert fake.searched == [[1, 2, 3]]


# --- the report flow writes the record ---------------------------------------------


def _report_ctx(store, *, season, episode):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER),
                   user_data={"media": {"type": "tv", "tmdb_id": 7,
                                        "seerr_media_id": 70, "title": "Show",
                                        "year": "2020", "tvdb_id": 42},
                              "issue_type": 1, "description": "no sound",
                              "season": season, "episode": episode})
    ctx.bot_data["store"].add_specials_ticket = store.add_specials_ticket
    ctx.bot_data["store"].add_ticket_followup = AsyncMock()
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=88, url="http://seerr.example/issues/88"))
    return ctx


def _reply(upd) -> str:
    return "\n".join(c.get("text", "") for c in upd.effective_message.reply_calls)


@pytest.mark.parametrize("episode", [None, 2])
async def test_a_specials_report_is_recorded_as_a_specials_ticket(fresh_store, episode):
    ctx = _report_ctx(fresh_store, season=0, episode=episode)
    upd = make_update(callback_data="x", user_id=USER)
    await ticket_flow._submit_ticket_inner(upd, ctx, autofix=False)
    kwargs = ctx.bot_data["seerr"].create_issue.call_args.kwargs
    assert (kwargs["problem_season"], kwargs["problem_episode"]) == (0, episode)
    assert await fresh_store.is_specials_ticket(88)
    assert kwargs["message"] == (f"no sound\n\n{SPECIALS_MARK}" if episode is None
                                 else "no sound")


async def test_the_receipt_of_a_whole_specials_report_names_the_specials(fresh_store):
    ctx = _report_ctx(fresh_store, season=0, episode=None)
    upd = make_update(callback_data="x", user_id=USER)
    await ticket_flow._submit_ticket_inner(upd, ctx, autofix=False)
    assert "Show (2020) - Specials" in _reply(upd)


@pytest.mark.parametrize("episode", [None, 5])
async def test_a_season_report_files_its_season_and_episode_and_is_not_recorded_as_specials(
        fresh_store, episode):
    ctx = _report_ctx(fresh_store, season=3, episode=episode)
    upd = make_update(callback_data="x", user_id=USER)
    await ticket_flow._submit_ticket_inner(upd, ctx, autofix=False)
    kwargs = ctx.bot_data["seerr"].create_issue.call_args.kwargs
    assert (kwargs["problem_season"], kwargs["problem_episode"]) == (3, episode)
    assert not await fresh_store.is_specials_ticket(88)
    assert kwargs["message"] == "no sound"


# --- the store record ----------------------------------------------------------------


async def test_the_specials_record_and_its_start_mark_survive_a_restart(
        tmp_db_path, fresh_token_crypto):
    import sqlite3
    from store import SPECIALS_SINCE_MARK, UserStore
    first = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert await first.specials_known_since()
    await first.add_specials_ticket(42)
    await first.add_specials_ticket(42)
    conn = sqlite3.connect(tmp_db_path)
    try:
        with conn:
            conn.execute("UPDATE poller_marks SET value = '2026-01-01 00:00:00' "
                         "WHERE key = ?", (SPECIALS_SINCE_MARK,))
    finally:
        conn.close()
    again = UserStore(tmp_db_path, crypto=fresh_token_crypto)
    assert await again.specials_known_since() == "2026-01-01 00:00:00"
    assert await again.is_specials_ticket(42)
    assert not await again.is_specials_ticket(41)
    assert not await again.is_specials_ticket(43)


# --- whole_specials ----------------------------------------------------------------


async def test_whole_specials_is_false_for_any_ticket_not_on_the_whole_season_zero(
        fresh_store):
    await fresh_store.add_specials_ticket(42)
    assert await whole_specials(fresh_store, _ticket(season=1)) is False
    assert await whole_specials(fresh_store, _ticket(episode=2)) is False


async def test_whole_specials_is_none_for_an_unmarked_whole_season_zero_ticket_when_the_store_cannot_be_read():
    store = AsyncMock()
    store.is_specials_ticket.side_effect = RuntimeError("locked")
    assert await whole_specials(store, _ticket()) is None


# --- the Specials mark in the Ticket's own Seerr record ---------------------------


@pytest.mark.parametrize("message,text,marked", [
    (f"no sound\n\n{SPECIALS_MARK}", "no sound", True),
    (f"no sound\n{SPECIALS_MARK}  ", "no sound", True),
    ("no sound", "no sound", False),
    (f"{SPECIALS_MARK} no sound", f"{SPECIALS_MARK} no sound", False),
    (f"{SPECIALS_MARK}\nno sound", f"{SPECIALS_MARK}\nno sound", False)])
async def test_get_issue_reads_the_specials_mark_on_the_reports_last_line_only(
        monkeypatch, message, text, marked):
    issue = await _seerr_client(monkeypatch, _seerr_payload(
        [{"message": message, "user": {"id": 3}}])).get_issue(42)
    assert (issue.description, issue.specials_marked) == (text, marked)
    assert issue.comment_writers == [(3, message.strip())]


async def test_get_issue_with_no_report_cannot_tell_the_mark(monkeypatch):
    issue = await _seerr_client(monkeypatch, _seerr_payload([])).get_issue(42)
    assert issue.specials_marked is None


@pytest.mark.parametrize("created_at", [None, "2026-05-29T12:00:00Z", "margin"])
@pytest.mark.parametrize("letter,blocklisted", [("d", []), ("m", [601, 602])])
async def test_a_marked_specials_ticket_with_no_store_record_fixes_only_the_specials(
        fresh_store, created_at, letter, blocklisted):
    """No local record (a lost answer, failed writes or a restore), at any
    age: the mark alone keeps the Fix on the Specials."""
    fake = FakeSonarr(SHOW, grabs=GRABS)
    ctx = _ctx(fresh_store, _ticket(
        specials_marked=True,
        created_at=_when(0.5) if created_at == "margin" else created_at), fake)
    await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:{letter}:2")
    assert sorted(fake.deleted) == [1, 2]
    assert fake.searched == [[6, 7, 9]]
    assert sorted(fake.blocklisted) == blocklisted


async def test_an_unrecorded_whole_season_zero_ticket_whose_report_was_not_read_is_refused(fresh_store):
    fake = FakeSonarr(SHOW)
    ctx = _ctx(fresh_store, _ticket(specials_marked=None), fake)
    upd = await _tap(tk_fix_confirm, ctx, f"{TK_FIX_CONFIRM}:42:d:3")
    assert REFUSAL in upd.callback_query.edits[-1]["text"]
    _untouched(fake)


async def test_a_marked_ticket_is_the_specials_without_the_store():
    store = AsyncMock()
    store.is_specials_ticket.side_effect = RuntimeError("locked")
    assert await whole_specials(store, _ticket(specials_marked=True)) is True
    assert await whole_specials(None, _ticket(specials_marked=True)) is True
    assert await whole_specials(None, _ticket()) is None


async def test_the_mark_never_changes_a_season_or_an_episode_ticket(fresh_store):
    assert await whole_specials(
        fresh_store, _ticket(season=1, specials_marked=True)) is False
    assert await whole_specials(
        fresh_store, _ticket(episode=2, specials_marked=True)) is False


@pytest.mark.parametrize("season,episode,specials,label", [
    (0, None, True, "Show (2020) - Specials"),
    (0, None, False, "Show (2020)"),
    (0, 2, True, "Show (2020) - S00E02"),
    (1, None, True, "Show (2020) - S01")])
def test_the_media_label_names_the_whole_specials_only(season, episode,
                                                       specials, label):
    assert format_media_label("Show", "2020", season=season, episode=episode,
                              specials=specials) == label


# --- the Admin's DMs, Ticket card and list ------------------------------------------


def _admin_dm(app) -> str:
    return "\n".join(c.kwargs["text"]
                     for c in app.bot.send_message.call_args_list
                     if c.kwargs["chat_id"] == ADMIN)


@pytest.mark.parametrize("extra", [[], [{"name": "Affected Season", "value": "0"}]])
async def test_the_new_ticket_dm_of_a_marked_report_says_specials_before_any_local_write(
        extra):
    app = _reported_app(admin_id=ADMIN)
    app.bot_data["store"].is_specials_ticket = AsyncMock(return_value=False)
    app.bot_data["seerr"].get_issue.side_effect = RuntimeError("down")
    payload = _reported_payload(extra=extra)
    payload["message"] = f"no sound\n\n{SPECIALS_MARK}"
    await handle_seerr_reported(app, payload)
    text = _admin_dm(app)
    assert "\nSpecials\n" in text
    assert "no sound" in text
    assert SPECIALS_MARK not in text


async def test_the_new_ticket_dm_of_one_specials_episode_reads_its_season_from_seerr():
    app = _reported_app(admin_id=ADMIN)
    app.bot_data["seerr"].get_issue.return_value = _ticket(episode=2)
    await handle_seerr_reported(app, _reported_payload(
        extra=[{"name": "Affected Episode", "value": "2"}]))
    text = _admin_dm(app)
    assert "Specials, Episode 2" in text
    assert "All seasons" not in text


@pytest.mark.parametrize("ticket,line", [
    ("whole show", "\nAll seasons\n"),
    ("not read", "\nSpecials or all seasons\n"),
    ("down", "\nSpecials or all seasons\n")])
async def test_the_new_ticket_dm_of_an_unmarked_season_zero_ticket(
        fresh_store, ticket, line):
    app = _reported_app(admin_id=ADMIN)
    app.bot_data["store"] = fresh_store
    seerr = app.bot_data["seerr"]
    if ticket == "down":
        seerr.get_issue.side_effect = RuntimeError("down")
    else:
        seerr.get_issue.return_value = _ticket(
            specials_marked=False if ticket == "whole show" else None)
    await handle_seerr_reported(app, _reported_payload(extra=[]))
    assert line in _admin_dm(app)


def _followup_payload(kind):
    media = {"media_type": "tv", "tmdbId": 7}
    if kind == "comment":
        p = _comment_payload(commenter="someoneelse")
        p["media"] = media
        return p
    return {"notification_type": "ISSUE_RESOLVED",
            "issue": {"issue_id": 42, "reportedBy_username": "user2"},
            "media": media}


@pytest.mark.parametrize("how", ["mark", "record"])
@pytest.mark.parametrize("kind,handler", [("comment", handle_seerr_comment),
                                          ("resolved", handle_seerr_resolved)])
async def test_the_comment_and_resolved_dms_of_a_whole_specials_ticket_say_specials(
        fresh_store, how, kind, handler):
    if how == "record":
        await fresh_store.add_specials_ticket(42)
    app = make_ctx(admin_id=ADMIN).application
    app.bot_data["store"] = fresh_store
    app.bot_data["seerr"].get_issue.return_value = _ticket(
        specials_marked=how == "mark")
    await handler(app, _followup_payload(kind))
    text = _admin_dm(app)
    assert "\nSpecials\n" in text
    assert "all seasons" not in text.lower()


async def test_the_ticket_card_of_a_whole_specials_ticket_names_the_specials(
        fresh_store):
    ctx = _ctx(fresh_store, _ticket(specials_marked=True), FakeSonarr(SHOW))
    text, _kb = await _build_ticket_detail(ctx, 42, True, None)
    assert "Show (2020) - Specials" in text


async def test_the_ticket_list_names_a_recorded_specials_ticket(fresh_store):
    await fresh_store.add_specials_ticket(42)
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["store"] = fresh_store
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2020")
    listed = [_ticket(specials_marked=None),
              dataclasses.replace(_ticket(specials_marked=None), id=43)]
    ctx.bot_data["seerr"].list_issues.return_value = (listed, 2)
    upd = make_update(callback_data="tkhl", user_id=ADMIN)
    await tickets_hub_list(upd, ctx)
    lines = upd.callback_query.edits[-1]["text"].splitlines()
    assert "Show (2020) - Specials" in next(x for x in lines if x.startswith("#42"))
    assert "Specials" not in next(x for x in lines if x.startswith("#43"))


# --- the Admin's messages -----------------------------------------------------------


async def test_ask_the_admin_names_one_specials_episode(fresh_store):
    ctx = _ctx(fresh_store, _ticket(episode=2), FakeSonarr(SHOW))
    text, _kb = await _build_admin_dm(ctx, 42, _ticket(episode=2), False)
    assert "Specials, Episode 2" in text
    assert "All seasons" not in text


async def test_ask_the_admin_names_the_whole_specials(fresh_store):
    await fresh_store.add_specials_ticket(42)
    ctx = _ctx(fresh_store, _ticket(), FakeSonarr(SHOW))
    text, _kb = await _build_admin_dm(ctx, 42, _ticket(), True)
    assert "\nSpecials\n" in text
    assert "All seasons" not in text


def _tautulli(rows):
    return AsyncMock(
        get_users=AsyncMock(return_value=[{"user_id": 9, "username": "rep"}]),
        get_history=AsyncMock(return_value=rows),
        get_stream_data=AsyncMock(return_value={}))


ROWS = [{"row_id": 1, "date": 1781568000, "player": "Den", "platform": "X",
         "parent_media_index": 2, "media_index": 1},
        {"row_id": 2, "date": 1781481600, "player": "Attic", "platform": "Y",
         "parent_media_index": 0, "media_index": 3}]


async def test_the_playback_line_of_a_whole_specials_ticket_is_a_specials_play(
        fresh_store):
    await fresh_store.add_specials_ticket(42)
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={"tautulli": _tautulli(ROWS)})
    ctx.bot_data["store"] = fresh_store
    lines = await playback_lines(ctx.bot_data, _ticket(
        rating_key="100", created_by_plex_username="rep"))
    assert any("Attic" in line for line in lines)
    assert not any("Den" in line for line in lines)


async def test_the_playback_line_of_a_seerr_whole_show_ticket_is_the_newest_play(
        fresh_store):
    ctx = make_ctx(admin_id=ADMIN, bot_data_overrides={"tautulli": _tautulli(ROWS)})
    ctx.bot_data["store"] = fresh_store
    lines = await playback_lines(ctx.bot_data, _ticket(
        rating_key="100", created_by_plex_username="rep"))
    assert any("Den" in line for line in lines)


# --- the ids and scope each Fix sends (09-6, 10-6) ----------------------------------
# Season, episode, Sonarr episode id, file id and series id all differ, and
# S05E02 is a decoy for a swapped season and episode.

DECOY = [_ep(25, 2, 5, 205), _ep(26, 2, 6, 206), _ep(52, 5, 2, 502),
         _ep(31, 3, 1, 301)]
DECOY_GRABS = {25: {"id": 725, "downloadId": "g25"},
               52: {"id": 752, "downloadId": "g52"}}


def _issue(*, media_type="tv", tmdb_id=7, season=None, episode=None):
    return IssueListItem(
        id=42, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=tmdb_id, media_type=media_type, problem_season=season,
        problem_episode=episode, created_by="someone")


def _decoy_ctx(season, episode):
    fake = FakeSonarr(DECOY, grabs=DECOY_GRABS)
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["sonarr"] = fake.client
    ctx.bot_data["seerr"].get_issue.return_value = _issue(
        season=season, episode=episode)
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 42)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Show", "2020")
    return ctx, fake


@pytest.mark.parametrize("strategy", ["redownload", "mark_failed"])
async def test_an_episode_fix_deletes_and_searches_that_season_and_episode(strategy):
    ctx, fake = _decoy_ctx(2, 5)
    await apply_fix(make_update(callback_data="tkfd:42", user_id=ADMIN), ctx,
                    strategy=strategy)
    assert fake.deleted == [205]
    assert fake.searched == [[25]]
    assert fake.blocklisted == ([725] if strategy == "mark_failed" else [])
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert (kwargs["sonarr_series_id"], kwargs["sonarr_episode_id"],
            kwargs["expected_episode_ids"]) == (8, 25, [25])


@pytest.mark.parametrize("strategy", ["redownload", "mark_failed"])
async def test_a_whole_season_fix_deletes_and_searches_only_that_season(strategy):
    ctx, fake = _decoy_ctx(2, None)
    await apply_fix(make_update(callback_data="tkfc:42:d:2", user_id=ADMIN),
                    ctx, strategy=strategy, confirmed_files=2)
    assert sorted(fake.deleted) == [205, 206]
    assert fake.searched == [[25, 26]]


async def test_a_season_ticket_with_episode_zero_gets_the_confirm_and_deletes_nothing():
    ctx, fake = _decoy_ctx(2, 0)
    upd = make_update(callback_data="tkfd:42", user_id=ADMIN)
    await apply_fix(upd, ctx, strategy="redownload")
    assert "This will delete and re-search 2 episode files" in (
        upd.callback_query.edits[-1]["text"])
    _untouched(fake)


@pytest.mark.parametrize("strategy,method", [("redownload", "auto_fix"),
                                             ("mark_failed", "mark_failed")])
async def test_a_movie_fix_sends_the_tickets_tmdb_id(strategy, method):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"].get_issue.return_value = _issue(
        media_type="movie", tmdb_id=12345)
    radarr = ctx.bot_data["radarr"]
    getattr(radarr, method).return_value = FixResult.success(
        "ok", ["delete", "search"], poll_info={"movie_id": 555})
    await apply_fix(make_update(callback_data="tkfd:42", user_id=ADMIN), ctx,
                    strategy=strategy)
    getattr(radarr, method).assert_awaited_once_with(12345)
    assert (ctx.bot_data["store"].add_pending_autofix.call_args
            .kwargs["radarr_movie_id"]) == 555


async def test_on_a_tv_repeat_mark_failed_deletes_the_tickets_own_episode():
    ctx, fake = _decoy_ctx(2, 5)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot.send_message = AsyncMock(
        return_value=SimpleNamespace(message_id=900))
    autofix_poll._inflight.clear()
    ran = await _blocklist_on_repeat(
        ctx, ctx.bot_data["store"], _repeat_row(),
        Repeat(release=FP(release_name="Show.S02E05-GRP")))
    assert ran.searching and ran.blocklisted and ran.file_deleted
    assert fake.blocklisted == [725]
    assert fake.deleted == [205]
    assert fake.searched == [[25]]
    kwargs = ctx.bot_data["store"].add_pending_autofix.call_args.kwargs
    assert (kwargs["sonarr_series_id"], kwargs["sonarr_episode_id"],
            kwargs["expected_episode_ids"]) == (8, 25, [25])
    log = ctx.bot_data["store"].log_autofix.call_args
    assert (log.kwargs["season"], log.kwargs["episode"]) == (2, 5)


async def test_a_pick_from_the_search_list_takes_the_title_tapped_not_the_first():
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"].search.return_value = [
        MediaResult(media_type="movie", tmdb_id=500, title="Example Movie",
                    year="2020", seerr_media_id=50),
        MediaResult(media_type="movie", tmdb_id=900, title="Other Movie",
                    year="2021", seerr_media_id=90)]
    await _show_search_results(AsyncMock(), ctx, "example", user_id=ADMIN)
    version = ctx.user_data["search_results"]["version"]
    upd = make_update(callback_data=f"media:{version}:movie:900", user_id=ADMIN)
    assert await ticket_pick_media(upd, ctx) == PICK_TYPE
    media = ctx.user_data["media"]
    assert (media["tmdb_id"], media["seerr_media_id"], media["title"]) == (
        900, 90, "Other Movie")


async def test_the_sync_picker_carries_sync_and_its_pick_syncs_not_replaces(
        fresh_store):
    ctx = await _subtitle_ctx(fresh_store, languages=["de", "fr"])
    bz = ctx.bot_data["bazarr"]
    bz.movie_subs[60] = (1, [sub("fr", path="/m/a.fr.srt")])
    bz.movie_history[60] = [hist()]
    upd = make_update(callback_data=f"{TK_FIX_SUB_SYNC}:5", user_id=ADMIN)
    await tk_fix_subtitles(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert edit["text"].endswith("Which language is out of sync?")
    picks = [d for _, d in _flat(edit["reply_markup"])
             if d.startswith(TK_FIX_SUB_LANG)]
    assert f"{TK_FIX_SUB_LANG}:5:sync:fr" in picks
    assert all(d.split(":")[2] == "sync" for d in picks)
    assert bz.calls == []
    await tk_fix_subtitle_language(make_update(
        callback_data=f"{TK_FIX_SUB_LANG}:5:sync:fr", user_id=ADMIN), ctx)
    assert [c[0] for c in bz.calls] == ["sync"]
