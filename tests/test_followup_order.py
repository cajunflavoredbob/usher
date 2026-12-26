"""A completed Fix's follow-up (Blocklist on repeat, then the completion DM)
runs in its own task: a stop of the bot waits for it, up to a limit, before
the clients close, and two follow-ups on one title take turns."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from bot import app as app_mod
from bot import autofix_poll
from fix_result import FixResult, ReleaseFingerprint as FP
from seerr import IssueListItem
from tests._handler_harness import make_ctx, make_message
from tests.test_autofix_blocklist_on_repeat import ADMIN, _fix as _pending


@pytest.fixture(autouse=True)
def _clean():
    autofix_poll._inflight.clear()
    yield
    autofix_poll._inflight.clear()
    for task in list(autofix_poll._followups):
        task.cancel()


def _ctx(fixes, mark_failed):
    for f in fixes:
        f.is_complete = AsyncMock(return_value=(True, ""))
    ctx = make_ctx(admin_id=ADMIN)
    ctx.bot_data["settings_store"].settings.autofix_blocklist_on_repeat = True
    ctx.bot_data["seerr"].get_issue.return_value = IssueListItem(
        id=7, issue_type=1, status=1, created_at="2026-05-29T12:00:00Z",
        tmdb_id=12345, media_type="movie", problem_season=None,
        problem_episode=None, created_by="someone")
    radarr = ctx.bot_data["radarr"]
    radarr.read_fingerprint = AsyncMock(return_value=FP(
        release_name="Movie.2020-GRP", group="GRP", quality="WEBDL-1080p"))
    radarr.get_queue_progress = AsyncMock(return_value=None)
    radarr.mark_failed = AsyncMock(side_effect=mark_failed)
    store = ctx.bot_data["store"]
    store.list_pending_autofixes = AsyncMock(return_value=list(fixes))
    store.mark_autofix_status = AsyncMock()
    store.log_autofix.return_value = 77
    ctx.bot.send_message = AsyncMock(return_value=make_message(message_id=900))
    ctx.bot.edit_message_text = AsyncMock()
    return ctx


def _searching():
    return FixResult.success("Blocklisted and searching.",
                             ["blocklist", "delete", "search"],
                             poll_info={"movie_id": 555})


def _texts_to(ctx, chat_id):
    return [c.kwargs["text"] for c in ctx.bot.send_message.call_args_list
            if c.kwargs["chat_id"] == chat_id]


# --- a stop waits for a running follow-up ---


async def test_a_stop_waits_for_a_running_follow_up_before_the_clients_close(
        monkeypatch):
    monkeypatch.setattr(autofix_poll, "FOLLOWUP_INLINE_S", 0.01)
    delete_done = asyncio.Event()

    async def slow_mark_failed(*_a, **_k):
        await delete_done.wait()
        return _searching()

    ctx = _ctx([_pending()], slow_mark_failed)
    await asyncio.wait_for(autofix_poll.poll_pending_autofixes(ctx), 5)
    stop = asyncio.create_task(app_mod._post_stop(ctx.application))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not stop.done()
    delete_done.set()
    await asyncio.wait_for(stop, 5)
    assert any("trying a different release now" in t
               for t in _texts_to(ctx, 100))


async def test_a_stop_ends_a_follow_up_still_running_at_the_limit(monkeypatch):
    monkeypatch.setattr(autofix_poll, "FOLLOWUP_INLINE_S", 0.01)
    monkeypatch.setattr(autofix_poll, "FOLLOWUP_STOP_WAIT_S", 0.05)

    async def never_ends(*_a, **_k):
        await asyncio.Event().wait()

    ctx = _ctx([_pending()], never_ends)
    await asyncio.wait_for(autofix_poll.poll_pending_autofixes(ctx), 5)
    (task,) = autofix_poll._followups
    await asyncio.wait_for(app_mod._post_stop(ctx.application), 5)
    assert task.cancelled()
    assert not autofix_poll._followups


# --- two follow-ups on one title take turns ---


async def test_a_second_repeat_on_the_same_title_is_blocklisted_after_the_first(
        monkeypatch):
    monkeypatch.setattr(autofix_poll, "FOLLOWUP_INLINE_S", 0.01)
    first_done = asyncio.Event()
    calls: list[str] = []

    async def mark_failed(*_a, **_k):
        calls.append("start")
        if len(calls) == 1:
            await first_done.wait()
        calls.append("end")
        return _searching()

    first = _pending()
    second = replace(_pending(), id=2, chat_id=101)
    ctx = _ctx([first, second], mark_failed)
    await asyncio.wait_for(autofix_poll.poll_pending_autofixes(ctx), 5)
    assert calls == ["start"]
    first_done.set()
    await asyncio.wait_for(autofix_poll.wait_for_followups(), 5)
    assert calls == ["start", "end", "start", "end"]
    admin = " ".join(_texts_to(ctx, ADMIN))
    assert "another fix is running" not in admin
    assert admin.count("blocklisted a release on its own") == 2


async def test_one_titles_turns_are_forgotten_once_its_follow_ups_end(
        monkeypatch):
    monkeypatch.setattr(autofix_poll, "FOLLOWUP_INLINE_S", 0.01)

    async def mark_failed(*_a, **_k):
        return _searching()

    ctx = _ctx([_pending(), replace(_pending(), id=2)], mark_failed)
    await asyncio.wait_for(autofix_poll.poll_pending_autofixes(ctx), 5)
    await asyncio.wait_for(autofix_poll.wait_for_followups(), 5)
    assert not autofix_poll._title_turns
