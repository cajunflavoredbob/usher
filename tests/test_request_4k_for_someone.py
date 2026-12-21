"""#169: a 4K offer follows the requester's own Seerr permissions (the picked
User's during Request for someone, the Admin's own again once it ends) and is
made only when a default 4K server is set up in Seerr for the media type."""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx

import seerr as seerr_mod
from bot.request_flow import _show_confirm, request_from_ticket
from bot.shared import RQ_CONFIRM
from bot.title_page import read_viewer
from seerr import (MEDIA_STATUS_AVAILABLE, PERMISSION_ADMIN,
                   PERMISSION_REQUEST_4K, MediaResult, SeerrClient)
from telegram.ext import ConversationHandler

from tests._handler_harness import make_ctx, make_update

ADMIN_ID = 999
PERSON = {"seerr_id": 21, "name": "Person 1", "telegram_id": 1001}


def _movie(status=None, status_4k=None):
    return MediaResult("movie", 550, "Fight Club", "1999", 5, status=status,
                       status_4k=status_4k)


def _admin_ctx(*, person_perms=0, set_up=True, behalf=True, admin_perms=None,
               media=None, **extra):
    """The Admin at the confirm step; `person_perms` is what Seerr says the
    picked User holds, `set_up` what it says about a 4K server."""
    user_data = {
        "rq_media": media or {"type": "movie", "tmdb_id": 550,
                              "title": "Fight Club", "year": "1999"},
        "rq_search_version": 1,
        "rq_perms": PERMISSION_ADMIN if admin_perms is None else admin_perms,
        **extra,
    }
    if behalf:
        user_data["rq_for"] = dict(PERSON)
    ctx = make_ctx(admin_id=ADMIN_ID, user_data=user_data)
    seerr = ctx.bot_data["seerr"]
    seerr.get_user_permissions = AsyncMock(return_value=person_perms)
    seerr.four_k_set_up = AsyncMock(return_value=set_up)
    return ctx


async def _confirm_buttons(ctx):
    upd = make_update(callback_data="x", user_id=ADMIN_ID)
    assert await _show_confirm(upd, ctx) == RQ_CONFIRM
    markup = upd.callback_query.edits[-1]["reply_markup"]
    return [b.text for row in markup.inline_keyboard for b in row]


# --- Request for someone reads the picked User's permissions ----------------

async def test_confirm_for_someone_without_4k_rights_offers_no_4k_to_the_admin():
    ctx = _admin_ctx(person_perms=0)
    assert await _confirm_buttons(ctx) == ["✅ Request", "🛑 Cancel"]
    ctx.bot_data["seerr"].get_user_permissions.assert_awaited_once_with(21)


async def test_confirm_for_someone_with_4k_rights_offers_4k_even_to_a_plain_requester():
    ctx = _admin_ctx(person_perms=PERMISSION_REQUEST_4K, admin_perms=0)
    assert await _confirm_buttons(ctx) == ["✅ Request", "✨ 4K", "🛑 Cancel"]


async def test_confirm_for_someone_offers_no_4k_when_their_permissions_cannot_be_read():
    ctx = _admin_ctx()
    ctx.bot_data["seerr"].get_user_permissions.side_effect = RuntimeError("down")
    assert await _confirm_buttons(ctx) == ["✅ Request", "🛑 Cancel"]


async def test_without_a_pick_the_admins_own_permissions_decide_4k():
    ctx = _admin_ctx(person_perms=0, behalf=False)
    assert await _confirm_buttons(ctx) == ["✅ Request", "✨ 4K", "🛑 Cancel"]
    ctx.bot_data["seerr"].get_user_permissions.assert_not_awaited()


# --- 4K only when a 4K server is set up -------------------------------------

async def test_confirm_offers_no_4k_when_no_4k_server_is_set_up():
    ctx = _admin_ctx(behalf=False, set_up=False)
    assert await _confirm_buttons(ctx) == ["✅ Request", "🛑 Cancel"]
    ctx.bot_data["seerr"].four_k_set_up.assert_awaited_once_with("movie")


async def test_confirm_keeps_offering_4k_when_the_4k_setup_is_unknown():
    ctx = _admin_ctx(behalf=False, set_up=None)
    assert await _confirm_buttons(ctx) == ["✅ Request", "✨ 4K", "🛑 Cancel"]


async def test_confirm_keeps_offering_4k_when_the_4k_setup_read_raises():
    ctx = _admin_ctx(behalf=False)
    ctx.bot_data["seerr"].four_k_set_up.side_effect = RuntimeError("down")
    assert await _confirm_buttons(ctx) == ["✅ Request", "✨ 4K", "🛑 Cancel"]


async def test_confirm_for_a_show_asks_about_the_series_4k_setup():
    ctx = _admin_ctx(behalf=False, set_up=False, media={
        "type": "tv", "tmdb_id": 9, "title": "Show", "year": "2024"},
        rq_selected={1})
    assert await _confirm_buttons(ctx) == ["✅ Request", "🛑 Cancel"]
    ctx.bot_data["seerr"].four_k_set_up.assert_awaited_once_with("tv")


async def test_a_4k_only_confirm_reads_no_permissions_or_4k_setup():
    ctx = _admin_ctx(behalf=False)
    ctx.user_data["rq_media"]["force_4k"] = True
    assert await _confirm_buttons(ctx) == ["✨ Request in 4K", "🛑 Cancel"]
    ctx.bot_data["seerr"].four_k_set_up.assert_not_awaited()


async def _tap_available_movie(ctx):
    ctx.bot_data["conversations"] = {}
    ctx.bot_data["flow_convs"] = []
    ctx.user_data["dv_results"] = [_movie(status=MEDIA_STATUS_AVAILABLE)]
    upd = make_update(callback_data="rqfi:movie:550", user_id=ADMIN_ID)
    state = await request_from_ticket(upd, ctx)
    return state, upd


async def test_an_available_movie_says_already_available_when_no_4k_server_is_set_up():
    ctx = _admin_ctx(behalf=False, set_up=False)
    ctx.bot_data["seerr"].get_my_permissions.return_value = PERMISSION_ADMIN
    state, upd = await _tap_available_movie(ctx)
    assert state == ConversationHandler.END
    assert upd.effective_message.reply_calls[0]["text"] == (
        "Fight Club: Already available in Plex ✅")


async def test_an_available_movie_offers_the_4k_copy_when_a_4k_server_is_set_up():
    ctx = _admin_ctx(behalf=False, set_up=True)
    ctx.bot_data["seerr"].get_my_permissions.return_value = PERMISSION_ADMIN
    state, _ = await _tap_available_movie(ctx)
    assert state == RQ_CONFIRM
    assert ctx.user_data["rq_media"]["force_4k"] is True


async def test_a_title_page_offers_the_admin_no_4k_when_no_4k_server_is_set_up():
    ctx = _admin_ctx(behalf=False, set_up=False)
    ctx.bot_data["seerr"].get_my_permissions.return_value = PERMISSION_ADMIN
    viewer = await read_viewer(ctx, ADMIN_ID, _movie(status=MEDIA_STATUS_AVAILABLE))
    assert viewer.may_request_4k is False
    ctx.bot_data["seerr"].four_k_set_up.return_value = True
    viewer = await read_viewer(ctx, ADMIN_ID, _movie(status=MEDIA_STATUS_AVAILABLE))
    assert viewer.may_request_4k is True


# --- the client reads -------------------------------------------------------

def _client(monkeypatch, handler) -> SeerrClient:
    real = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(seerr_mod.httpx, "AsyncClient", patched)
    return SeerrClient("http://seerr.test", "key")


async def test_four_k_set_up_reads_the_public_settings_once_for_both_media_types(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"movie4kEnabled": True,
                                         "series4kEnabled": False})

    client = _client(monkeypatch, handler)
    try:
        assert await client.four_k_set_up("movie") is True
        assert await client.four_k_set_up("tv") is False
        assert seen == ["/api/v1/settings/public"]
    finally:
        await client.close()


async def test_four_k_set_up_is_unknown_on_a_failed_read_and_the_failure_is_not_cached(monkeypatch):
    answers = [httpx.Response(404), httpx.Response(
        200, json={"movie4kEnabled": False, "series4kEnabled": False})]

    client = _client(monkeypatch, lambda request: answers.pop(0))
    try:
        assert await client.four_k_set_up("movie") is None
        assert await client.four_k_set_up("movie") is False
    finally:
        await client.close()


async def test_four_k_set_up_is_unknown_when_the_flag_is_missing(monkeypatch):
    client = _client(monkeypatch, lambda request: httpx.Response(200, json={}))
    try:
        assert await client.four_k_set_up("movie") is None
    finally:
        await client.close()


async def test_get_user_permissions_reads_that_users_profile(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"id": 21, "permissions": 2048})

    client = _client(monkeypatch, handler)
    try:
        assert await client.get_user_permissions(21) == 2048
        assert seen == ["/api/v1/user/21"]
    finally:
        await client.close()
