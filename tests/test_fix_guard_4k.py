"""Interim guard for a title that also has a 4K copy (Seerr's status4k is set
and not unknown), until Usher knows each server: a Reporter is not offered
Auto-fix, the Ticket is filed for the Admin and the Reporter is told the
admin will look at it; the Admin's Fix menu and whole-scope confirm add a
line naming the server the Fix acts on. A title read as having no 4K copy
sees no change."""
from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.callback_prefixes import (TICKET_MEDIA, TK_FIX, TK_FIX_REDOWNLOAD)
from bot.ticket_flow import ticket_description, ticket_pick_media
from bot.tickets import tk_fix, tk_fix_redownload
import seerr
from seerr import (MEDIA_STATUS_AVAILABLE, MEDIA_STATUS_BLOCKLISTED,
                   MEDIA_STATUS_DELETED, MEDIA_STATUS_PENDING,
                   MEDIA_STATUS_UNKNOWN, CreatedIssue, IssueListItem,
                   MediaResult, SeerrClient, has_4k_copy)
from sonarr import FixScope, SonarrEpisode, SonarrSeries
from bot import autofix_poll
from bot.ask_admin import ask_admin, ask_admin_button
from bot.autofix_poll import Repeat, _notify_complete
from fix_result import ReleaseFingerprint as FP
from store import PendingAutofix
from telegram import InlineKeyboardMarkup
from tests._handler_harness import (make_ctx, make_link, make_message,
                                    make_update)

ADMIN = 999
USER = 42
SERVICE_NAME = re.compile(
    r"(?<![A-Za-z_])(Seerr|Overseerr|Jellyseerr|Tautulli|Sonarr|Radarr|"
    r"Bazarr|SABnzbd|[Aa]rrs?)(?![A-Za-z_])")
MOVIE = {"type": "movie", "tmdb_id": 5, "seerr_media_id": 15,
         "title": "Movie", "year": "2026"}
EPISODE = {"type": "tv", "tmdb_id": 10, "tvdb_id": 4, "seerr_media_id": 20,
           "title": "Show", "year": "2026"}


# --- reading status4k ---------------------------------------------------------


@pytest.mark.parametrize("status_4k,expected", [
    (None, False), (MEDIA_STATUS_UNKNOWN, False),
    (MEDIA_STATUS_PENDING, True), (MEDIA_STATUS_AVAILABLE, True),
    (MEDIA_STATUS_BLOCKLISTED, True), (MEDIA_STATUS_DELETED, True)])
def test_has_4k_copy_is_true_for_a_known_status_other_than_unknown(
        status_4k, expected):
    assert has_4k_copy(status_4k) is expected


def _issue_client(monkeypatch, media: dict) -> SeerrClient:
    c = SeerrClient("http://seerr.example:5056", "api-key", timeout=10.0)
    payload = {"id": 42, "issueType": 1, "status": 1,
               "createdAt": "2026-06-16T00:00:00.000Z", "media": media,
               "createdBy": {"displayName": "User2"}, "comments": []}

    async def fake_execute(*args, **kwargs):
        return SimpleNamespace(json=lambda: payload)

    monkeypatch.setattr(seerr, "execute", fake_execute)
    return c


async def test_get_issue_reads_the_4k_status_of_the_ticket_media(monkeypatch):
    c = _issue_client(monkeypatch, {"tmdbId": 1, "mediaType": "movie",
                                    "status": 5, "status4k": 5})
    assert (await c.get_issue(42)).status_4k == 5


async def test_get_issue_leaves_the_4k_status_unset_when_seerr_sends_none(
        monkeypatch):
    c = _issue_client(monkeypatch, {"tmdbId": 1, "mediaType": "movie"})
    assert (await c.get_issue(42)).status_4k is None


# --- the Reporter's offer -----------------------------------------------------


def _reporter_ctx(media, *, season=None, episode=None, issue_type=1,
                  bazarr=False):
    ctx = make_ctx(admin_id=ADMIN, link=make_link(telegram_id=USER), user_data={
        "issue_type": issue_type, "media": dict(media), "season": season,
        "episode": episode, "description": "no sound"})
    ctx.bot_data["allowlist"] = {USER}
    ctx.bot_data["autofix_allow_all"] = False
    ctx.bot_data["bazarr"] = object() if bazarr else None
    ctx.bot_data["settings_store"].settings.daily_autofix_unlimited = True
    ctx.bot_data["store"].recent_fix_event.return_value = None
    ctx.bot_data["seerr"].create_issue = AsyncMock(
        return_value=CreatedIssue(id=7, url="http://seerr.example/issues/7"))
    return ctx


def _buttons(call):
    markup = call.get("reply_markup")
    return ([b.text for row in markup.inline_keyboard for b in row]
            if markup else [])


async def _describe(ctx):
    upd = make_update(text="no sound", user_id=USER)
    await ticket_description(upd, ctx)
    return upd.effective_message.reply_calls


@pytest.mark.parametrize("media,season,episode,issue_type,bazarr", [
    (MOVIE, None, None, 1, False),
    (EPISODE, 1, 2, 2, False),
    (MOVIE, None, None, 3, True)])
async def test_a_title_with_a_4k_copy_is_filed_for_the_admin_with_no_offer(
        media, season, episode, issue_type, bazarr):
    ctx = _reporter_ctx({**media, "status_4k": MEDIA_STATUS_AVAILABLE},
                        season=season, episode=episode,
                        issue_type=issue_type, bazarr=bazarr)
    calls = await _describe(ctx)
    texts = [c["text"] for c in calls]
    assert texts[0] == ("(The admin will look at this one: submitting the "
                        "Ticket without auto-fix.)")
    assert "Reported as ticket #7" in texts[-1]
    assert all("auto-fix" not in b.lower() for c in calls for b in _buttons(c))
    ctx.bot_data["seerr"].create_issue.assert_awaited_once()
    ctx.bot_data["store"].log_autofix.assert_not_called()
    for text in texts:
        assert "4K" not in text
        assert not SERVICE_NAME.search(text)


@pytest.mark.parametrize("status_4k", [None, MEDIA_STATUS_UNKNOWN])
async def test_a_title_without_a_4k_copy_still_gets_the_offer(status_4k):
    plain = await _describe(_reporter_ctx(MOVIE))
    ctx = _reporter_ctx({**MOVIE, "status_4k": status_4k})
    calls = await _describe(ctx)
    assert [(c["text"], _buttons(c)) for c in calls] == [
        (c["text"], _buttons(c)) for c in plain]
    assert "✅ Try auto-fix" in _buttons(calls[-1])
    ctx.bot_data["seerr"].create_issue.assert_not_called()


async def test_a_reporter_off_the_auto_fix_list_is_not_told_about_the_admin():
    ctx = _reporter_ctx({**MOVIE, "status_4k": MEDIA_STATUS_AVAILABLE})
    ctx.bot_data["allowlist"] = set()
    calls = await _describe(ctx)
    assert len(calls) == 1
    assert "Reported as ticket #7" in calls[0]["text"]


async def test_the_picked_title_keeps_its_4k_status_for_the_offer():
    picked = MediaResult("movie", 5, "Movie", "2026", 15,
                         status=MEDIA_STATUS_AVAILABLE,
                         status_4k=MEDIA_STATUS_AVAILABLE)
    ctx = _reporter_ctx(MOVIE)
    ctx.user_data.pop("media")
    ctx.user_data["search_version"] = 3
    ctx.user_data["search_results"] = {
        "version": 3, "by_key": {("movie", 5): picked}}
    await ticket_pick_media(
        make_update(callback_data=f"{TICKET_MEDIA}:3:movie:5", user_id=USER),
        ctx)
    assert ctx.user_data["media"]["status_4k"] == MEDIA_STATUS_AVAILABLE
    calls = await _describe(ctx)
    assert calls[0]["text"].startswith("(The admin will look at this one")


# --- the Admin's Fix menu and confirm ----------------------------------------


def _admin_ctx(*, media_type="movie", status_4k=None, season=None,
               episode=None):
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=5, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=7, media_type=media_type, problem_season=season,
        problem_episode=episode, created_by="someone", specials_marked=False,
        status_4k=status_4k)
    ctx.bot_data["seerr"].get_media_title.return_value = ("Title", "2020")
    ctx.bot_data["seerr"].get_tv_seasons.return_value = ([], 42)
    ctx.bot_data["radarr"].base_url = "http://192.0.2.10:7878"
    ctx.bot_data["sonarr"].base_url = "https://shows.example.com/sonarr"
    ctx.bot_data["sonarr"].describe_episode = AsyncMock(
        return_value='Episode: S01E03 "Third"')
    return ctx


async def _fix_menu(ctx):
    upd = make_update(callback_data=f"{TK_FIX}:5", user_id=ADMIN)
    await tk_fix(upd, ctx)
    return upd.callback_query.edits[-1]["text"]


async def test_the_admin_fix_menu_on_a_movie_with_a_4k_copy_names_the_server():
    text = await _fix_menu(_admin_ctx(status_4k=MEDIA_STATUS_AVAILABLE))
    assert ("⚠️ This title also has a 4K copy. This Fix acts on the copy on "
            "192.0.2.10, the server set up on the panel.") in text


async def test_the_admin_fix_menu_on_an_episode_names_the_show_server():
    text = await _fix_menu(_admin_ctx(
        media_type="tv", status_4k=MEDIA_STATUS_PENDING, season=1, episode=3))
    assert ("This Fix acts on the copy on shows.example.com, the server set "
            "up on the panel.") in text


async def test_the_line_falls_back_to_the_panel_server_without_a_host():
    ctx = _admin_ctx(status_4k=MEDIA_STATUS_AVAILABLE)
    ctx.bot_data["radarr"].base_url = ""
    text = await _fix_menu(ctx)
    assert ("This title also has a 4K copy. This Fix acts on the copy on the "
            "server set up on the panel.") in text


@pytest.mark.parametrize("media_type,season,episode", [
    ("movie", None, None), ("tv", 1, 3)])
async def test_the_admin_fix_menu_without_a_4k_copy_is_unchanged(
        media_type, season, episode):
    plain = await _fix_menu(_admin_ctx(
        media_type=media_type, season=season, episode=episode))
    unknown = await _fix_menu(_admin_ctx(
        media_type=media_type, season=season, episode=episode,
        status_4k=MEDIA_STATUS_UNKNOWN))
    assert unknown == plain
    assert "4K" not in plain


def _whole_season_ctx(status_4k):
    ctx = _admin_ctx(media_type="tv", status_4k=status_4k, season=1)
    eps = [SonarrEpisode(100 + i, 1, 1 + i, "E", True, 900 + i)
           for i in range(3)]
    scope = FixScope(series=SonarrSeries(id=8, title="Show"), season=1,
                     episodes=eps)
    ctx.bot_data["sonarr"].read_scope.return_value = (scope, None)
    return ctx


async def _whole_confirm(ctx):
    upd = make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:5", user_id=ADMIN)
    await tk_fix_redownload(upd, ctx)
    return upd.callback_query.edits[-1]["text"]


async def test_the_whole_season_confirm_with_a_4k_copy_has_the_line():
    text = await _whole_confirm(_whole_season_ctx(MEDIA_STATUS_AVAILABLE))
    assert "This will delete and re-search" in text
    assert ("⚠️ This title also has a 4K copy. This Fix acts on the copy on "
            "shows.example.com, the server set up on the panel.") in text


async def test_the_whole_season_confirm_without_a_4k_copy_is_unchanged():
    plain = await _whole_confirm(_whole_season_ctx(None))
    unknown = await _whole_confirm(_whole_season_ctx(MEDIA_STATUS_UNKNOWN))
    assert unknown == plain
    assert "4K" not in plain


# --- groups and a Ticket that can't be read ----------------------------------


def _in_group(upd):
    upd.effective_chat.type = "supergroup"
    upd.effective_chat.id = -100
    return upd


async def test_the_fix_menu_in_a_group_names_no_host():
    ctx = _admin_ctx(status_4k=MEDIA_STATUS_AVAILABLE)
    upd = _in_group(make_update(callback_data=f"{TK_FIX}:5", user_id=ADMIN))
    await tk_fix(upd, ctx)
    text = upd.callback_query.edits[-1]["text"]
    assert ("⚠️ This title also has a 4K copy. This Fix acts on the copy on "
            "the server set up on the panel.") in text
    assert "192.0.2.10" not in text


async def test_the_whole_season_confirm_in_a_group_names_no_host():
    ctx = _whole_season_ctx(MEDIA_STATUS_AVAILABLE)
    upd = _in_group(make_update(callback_data=f"{TK_FIX_REDOWNLOAD}:5",
                                user_id=ADMIN))
    await tk_fix_redownload(upd, ctx)
    text = upd.callback_query.edits[-1]["text"]
    assert ("This Fix acts on the copy on the server set up on the panel."
            in text)
    assert "shows.example.com" not in text


async def test_the_fix_menu_says_so_when_the_ticket_cant_be_read():
    ctx = _admin_ctx()
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("down")
    text = await _fix_menu(ctx)
    assert "⚠️ Couldn't check whether this title also has a 4K copy." in text


# --- the Admin's one-tap Mark Failed messages ---------------------------------


def _pending(user_id=ADMIN, chat_id=100):
    return PendingAutofix(
        id=1, chat_id=chat_id, user_id=user_id, media_type="movie",
        radarr_movie_id=555, sonarr_series_id=None, sonarr_episode_id=None,
        sonarr_season=None, expected_episode_ids=[], label="Test Movie",
        ticket_id=5, ticket_url="http://seerr.example/issues/5",
        started_at="2026-01-01 00:00:00", timeout_at="2026-01-02 00:00:00")


async def _repeat_dm(ctx, *, user_id=ADMIN, chat_id=100):
    sent = AsyncMock(return_value=make_message(message_id=1))
    autofix_poll_send = autofix_poll.send_result_by_dm
    autofix_poll.send_result_by_dm = sent
    try:
        await _notify_complete(ctx, _pending(user_id, chat_id),
                               repeat=Repeat(release=FP(release_name="A")))
    finally:
        autofix_poll.send_result_by_dm = autofix_poll_send
    return sent.call_args.kwargs


async def test_the_admins_repeat_dm_on_a_title_with_a_4k_copy_has_the_line():
    kwargs = await _repeat_dm(_admin_ctx(status_4k=MEDIA_STATUS_AVAILABLE),
                              chat_id=-100)
    line = ("⚠️ This title also has a 4K copy. This Fix acts on the copy on "
            "{}.")
    assert line.format("192.0.2.10, the server set up on the panel") in (
        kwargs["text"])
    assert line.format("the server set up on the panel") in (
        kwargs["group_text"])
    assert "192.0.2.10" not in kwargs["group_text"]


@pytest.mark.parametrize("status_4k", [None, MEDIA_STATUS_UNKNOWN])
async def test_the_admins_repeat_dm_without_a_4k_copy_is_unchanged(status_4k):
    plain = await _repeat_dm(make_ctx(admin_id=ADMIN))
    kwargs = await _repeat_dm(_admin_ctx(status_4k=status_4k))
    assert kwargs["text"] == plain["text"]
    assert "4K" not in kwargs["text"]


async def test_the_admins_repeat_dm_says_so_when_the_ticket_cant_be_read():
    ctx = _admin_ctx()
    ctx.bot_data["seerr"].get_issue.side_effect = RuntimeError("down")
    kwargs = await _repeat_dm(ctx)
    assert ("⚠️ Couldn't check whether this title also has a 4K copy."
            in kwargs["text"])


async def test_a_reporters_repeat_dm_gets_no_4k_line():
    kwargs = await _repeat_dm(_admin_ctx(status_4k=MEDIA_STATUS_AVAILABLE),
                              user_id=USER)
    assert "4K" not in kwargs["text"]
    assert "4K" not in kwargs["group_text"]


async def _ask_admin_dm(fresh_store, status_4k):
    ctx = _admin_ctx(status_4k=status_4k)
    ctx.bot_data["store"] = fresh_store
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    ctx.bot_data["radarr"].read_fingerprint = AsyncMock(return_value=FP())
    upd = make_update(callback_data="askadm:5", user_id=USER)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[ask_admin_button(5)]])
    await ask_admin(upd, ctx)
    return ctx.bot.send_message.call_args.kwargs["text"]


async def test_the_ask_the_admin_dm_on_a_title_with_a_4k_copy_has_the_line(
        fresh_store):
    text = await _ask_admin_dm(fresh_store, MEDIA_STATUS_AVAILABLE)
    assert ("⚠️ This title also has a 4K copy. This Fix acts on the copy on "
            "192.0.2.10, the server set up on the panel.") in text
    assert text.index("Mark Failed deletes") < text.index("4K copy")


@pytest.mark.parametrize("status_4k", [None, MEDIA_STATUS_UNKNOWN])
async def test_the_ask_the_admin_dm_without_a_4k_copy_has_no_line(
        fresh_store, status_4k):
    text = await _ask_admin_dm(fresh_store, status_4k)
    assert "4K" not in text
    assert "Mark Failed deletes the current file" in text
