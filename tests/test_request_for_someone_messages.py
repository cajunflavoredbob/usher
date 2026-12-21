"""Request for someone, the messages: the Admin's card is worded for the
Admin, the Admin gets no New request DM about their own Request, and the
picked User gets one DM and a Stuck download notice."""
from __future__ import annotations

from unittest.mock import AsyncMock

from bot import for_someone
from bot.progress_card import apply_webhook_event
from bot.request_flow import request_submit
from bot.stuck_downloads import (STUCK_CARD_LINE_ADMIN, check_stuck,
                                 request_card_state)
from bot.webhook_handlers import handle_seerr_media
from seerr import (REQUEST_STATUS_APPROVED, REQUEST_STATUS_PENDING,
                   CreatedRequest)

from tests._handler_harness import make_ctx, make_link, make_update
from tests.test_request_on_behalf import _confirm_ctx
from tests.test_stuck_downloads import (ADMIN, MIN, NOW, _ctx, _season_rec,
                                        _sent, _sonarr)

PICKED = 1001      # Person 1's Telegram id in _confirm_ctx
ADMIN_ID = 999


def _dms(ctx, chat_id):
    return [c.kwargs for c in ctx.bot.send_message.call_args_list
            if c.kwargs.get("chat_id") == chat_id]


def _admin_update():
    return make_update(callback_data="rqgo:1", user_id=ADMIN_ID,
                       chat_id=ADMIN_ID)


async def _submit(ctx, status=REQUEST_STATUS_APPROVED, request_id=5):
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=request_id, status=status)
    ctx.bot_data["settings_store"].settings.tg_notify_requester = True
    await request_submit(_admin_update(), ctx)


# --- the picked User's DM ----------------------------------------------------

async def test_picked_user_gets_one_dm_naming_the_admin_in_plain_words():
    ctx = _confirm_ctx()
    await _submit(ctx)
    (dm,) = _dms(ctx, PICKED)
    assert "The Admin requested" in dm["text"] and "New Movie" in dm["text"]
    assert "being grabbed" in dm["text"]
    assert "Seerr" not in dm["text"] and "Radarr" not in dm["text"]
    card_kwargs = ctx.bot_data["store"].add_progress_card.call_args.kwargs
    assert card_kwargs["chat_id"] == ADMIN_ID


async def test_pending_request_dm_does_not_promise_approval():
    ctx = _confirm_ctx()
    await _submit(ctx, status=REQUEST_STATUS_PENDING)
    (dm,) = _dms(ctx, PICKED)
    assert "waiting for approval" in dm["text"]
    assert "approved" not in dm["text"].lower().replace("for approval", "")
    assert "being grabbed" not in dm["text"]


async def test_picked_user_gets_no_dm_when_requester_updates_are_off():
    ctx = _confirm_ctx()
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=5, status=REQUEST_STATUS_APPROVED)
    ctx.bot_data["settings_store"].settings.tg_notify_requester = False
    await request_submit(_admin_update(), ctx)
    assert _dms(ctx, PICKED) == []


async def test_a_failed_dm_does_not_break_the_admins_request():
    ctx = _confirm_ctx()
    sent = ctx.bot.send_message

    async def refuse_the_picked_user(**kw):
        if kw["chat_id"] == PICKED:
            raise RuntimeError("Forbidden")
        return await sent(**kw)
    ctx.bot.send_message = refuse_the_picked_user
    upd = _admin_update()
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=5, status=REQUEST_STATUS_APPROVED)
    await request_submit(upd, ctx)
    assert "Person 1" in upd.callback_query.edits[-1]["text"]
    ctx.bot_data["store"].add_progress_card.assert_awaited()


async def test_the_admin_picking_themself_gets_no_dm_from_it():
    ctx = _confirm_ctx()
    ctx.user_data["rq_confirm_for"]["target"] = {
        "seerr_id": 21, "name": "Admin", "telegram_id": ADMIN_ID}
    await _submit(ctx)
    assert all("The Admin requested" not in dm["text"]
               for dm in _dms(ctx, ADMIN_ID))


async def test_a_request_without_a_pick_sends_no_picked_user_dm():
    ctx = _confirm_ctx()
    ctx.user_data["rq_confirm_for"]["target"] = None
    await _submit(ctx)
    assert _dms(ctx, PICKED) == []


# --- no New request DM to the Admin ------------------------------------------

def _payload(nt, request_id="12", media_type="movie"):
    return {"notification_type": nt, "subject": "Some Movie (2026)",
            "media": {"media_type": media_type, "tmdbId": 550},
            "request": {"request_id": request_id,
                        "requestedBy_username": "person1"}}


def _webhook_app(requested_by=21, media_type="movie", details=None):
    """`details` maps a request id to RequestListItem overrides (seasons,
    is4k); a request id it lacks is a plain one."""
    from seerr import RequestListItem
    details = details or {}
    app = make_ctx(admin_id=ADMIN_ID).application
    app.bot_data["store"].find_by_seerr_id = AsyncMock(
        return_value=make_link(telegram_id=PICKED, seerr_id=requested_by))
    app.bot_data["seerr"].get_request = AsyncMock(
        side_effect=lambda rid: RequestListItem(
            id=rid, status=1, media_type=media_type, tmdb_id=550,
            requested_by_id=requested_by, **details.get(rid, {})))
    return app


async def _file_for_someone(app, request_id=12):
    seerr = app.bot_data["seerr"]
    seerr.create_request = AsyncMock(return_value=CreatedRequest(
        id=request_id, status=REQUEST_STATUS_APPROVED))
    await for_someone.create_for(app.bot_data, seerr, media_type="movie",
                                 tmdb_id=550, user_id=21)


async def test_admins_own_request_for_someone_gets_no_new_request_dm():
    app = _webhook_app()
    await _file_for_someone(app)
    for nt in ("MEDIA_PENDING", "MEDIA_AUTO_APPROVED"):
        await handle_seerr_media(app, _payload(nt))
    assert app.bot.send_message.call_args_list == []


async def test_a_webhook_that_beats_the_create_answer_is_still_matched():
    app = _webhook_app()
    seerr = app.bot_data["seerr"]

    async def create(**kw):
        await handle_seerr_media(app, _payload("MEDIA_PENDING"))
        return CreatedRequest(id=12, status=REQUEST_STATUS_PENDING)
    seerr.create_request = create
    await for_someone.create_for(app.bot_data, seerr, media_type="movie",
                                 tmdb_id=550, user_id=21)
    assert app.bot.send_message.call_args_list == []
    await handle_seerr_media(app, _payload("MEDIA_AUTO_APPROVED"))
    assert app.bot.send_message.call_args_list == []


async def _in_flight(app, *, early, created_id=12, **filing):
    """File for someone; the webhooks in `early` (request id, payload kwargs)
    arrive before the create answer does."""
    seerr = app.bot_data["seerr"]

    async def create(**kw):
        for rid, extra in early:
            await handle_seerr_media(app, _payload(
                "MEDIA_PENDING", request_id=str(rid), **extra))
        return CreatedRequest(id=created_id, status=REQUEST_STATUS_PENDING)
    seerr.create_request = create
    await for_someone.create_for(app.bot_data, seerr, user_id=21, **filing)


def _admin_dms(app):
    return [c.kwargs["chat_id"] for c in app.bot.send_message.call_args_list]


async def test_another_season_set_arriving_first_does_not_take_the_mark():
    app = _webhook_app(media_type="tv", details={
        12: {"seasons": [1]}, 13: {"seasons": [2]}})
    await _in_flight(app, early=[(13, {"media_type": "tv"})],
                     media_type="tv", tmdb_id=550, seasons=[1])
    assert _admin_dms(app) == [ADMIN_ID]
    await handle_seerr_media(app, _payload("MEDIA_AUTO_APPROVED",
                                           media_type="tv"))
    assert _admin_dms(app) == [ADMIN_ID]


async def test_the_4k_twin_arriving_first_does_not_take_the_mark():
    app = _webhook_app(details={13: {"is4k": True}})
    await _in_flight(app, early=[(13, {})], media_type="movie", tmdb_id=550,
                     is4k=False)
    assert _admin_dms(app) == [ADMIN_ID]
    await handle_seerr_media(app, _payload("MEDIA_AUTO_APPROVED"))
    assert _admin_dms(app) == [ADMIN_ID]


async def test_an_early_webhook_for_the_filed_seasons_is_matched():
    app = _webhook_app(media_type="tv", details={12: {"seasons": [1]}})
    await _in_flight(app, early=[(12, {"media_type": "tv"})],
                     media_type="tv", tmdb_id=550, seasons=[1, 2])
    assert _admin_dms(app) == []


async def test_an_early_webhook_for_all_seasons_is_matched():
    app = _webhook_app(media_type="tv", details={12: {"seasons": [1, 2, 3]}})
    await _in_flight(app, early=[(12, {"media_type": "tv"})],
                     media_type="tv", tmdb_id=550, seasons="all")
    assert _admin_dms(app) == []


async def test_an_early_webhook_whose_request_cannot_be_fetched_is_not_matched():
    app = _webhook_app()
    app.bot_data["seerr"].get_request = AsyncMock(side_effect=RuntimeError)
    await _in_flight(app, early=[(12, {})], media_type="movie", tmdb_id=550)
    assert _admin_dms(app) == [ADMIN_ID]


async def test_a_later_request_for_the_same_title_and_user_still_notifies():
    app = _webhook_app()
    await _file_for_someone(app, request_id=12)
    await handle_seerr_media(app, _payload("MEDIA_PENDING", request_id="13"))
    assert [c.kwargs["chat_id"] for c in app.bot.send_message.call_args_list
            ] == [ADMIN_ID]


async def test_the_users_own_request_still_notifies_the_admin():
    app = _webhook_app()
    await handle_seerr_media(app, _payload("MEDIA_PENDING"))
    assert [c.kwargs["chat_id"] for c in app.bot.send_message.call_args_list
            ] == [ADMIN_ID]


async def test_a_failed_filing_leaves_no_mark():
    app = _webhook_app()
    app.bot_data["seerr"].create_request = AsyncMock(side_effect=RuntimeError)
    try:
        await for_someone.create_for(app.bot_data, app.bot_data["seerr"],
                                     media_type="movie", tmdb_id=550,
                                     user_id=21)
    except RuntimeError:
        pass
    await handle_seerr_media(app, _payload("MEDIA_PENDING"))
    assert [c.kwargs["chat_id"] for c in app.bot.send_message.call_args_list
            ] == [ADMIN_ID]


async def test_the_failed_alarm_for_the_admins_request_still_reaches_the_admin():
    app = _webhook_app()
    await _file_for_someone(app)
    await handle_seerr_media(app, _payload("MEDIA_FAILED"))
    assert ADMIN_ID in [c.kwargs["chat_id"]
                        for c in app.bot.send_message.call_args_list]


# --- the Admin's card --------------------------------------------------------

def _card(chat_id, user_id=PICKED):
    return {"id": 1, "chat_id": chat_id, "message_id": 55, "user_id": user_id,
            "media_type": "movie", "tmdb_id": 550, "label": "Film",
            "is4k": 0, "status": "grabbing", "arr_id": 3,
            "last_progress": "", "bumped": 0,
            "timeout_at": "2099-01-01 00:00:00"}


async def _final_line(chat_id, nt):
    app = make_ctx(admin_id=ADMIN_ID).application
    app.bot_data["store"].find_progress_cards = AsyncMock(
        return_value=[_card(chat_id)])
    app.bot.edit_message_text = AsyncMock()
    await apply_webhook_event(app, nt, "movie", 550,
                              requester_id=PICKED, requester_known=True)
    return app.bot.edit_message_text.call_args.kwargs["text"]


async def test_failed_card_in_the_admins_chat_does_not_say_the_admin_was_told():
    text = await _final_line(ADMIN_ID, "MEDIA_FAILED")
    assert "Download failed." in text and "notified" not in text


async def test_declined_card_in_the_admins_chat_does_not_say_by_the_admin():
    text = await _final_line(ADMIN_ID, "MEDIA_DECLINED")
    assert "Declined" in text and "by the admin" not in text


async def test_declined_card_in_the_users_own_chat_keeps_its_words():
    assert "Declined by the admin" in await _final_line(
        PICKED, "MEDIA_DECLINED")


async def test_failed_card_in_the_users_own_chat_keeps_its_words():
    assert "The admin has been notified" in await _final_line(PICKED, "MEDIA_FAILED")


async def _admin_chat_card(store, user, message_id=300):
    cid = await store.add_progress_card(
        chat_id=ADMIN, message_id=message_id, user_id=user, media_type="tv",
        tmdb_id=123, label="Show - Season 2", is4k=False, status="grabbing",
        timeout_hours=24, seasons=[2])
    await store.update_progress_card(cid, arr_id=10)


async def test_stuck_card_in_the_admins_chat_uses_the_admin_line_and_no_ping(
        fresh_store):
    await _admin_chat_card(fresh_store, PICKED)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    card = next(c for c in await fresh_store.list_progress_cards())
    assert await request_card_state(ctx, card) == (STUCK_CARD_LINE_ADMIN, None)


async def test_the_picked_user_hears_of_a_stuck_download_once_in_plain_words(
        fresh_store):
    await _admin_chat_card(fresh_store, PICKED)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (dm,) = _dms(ctx, PICKED)
    assert "needs the Admin" in dm["text"]
    assert "The Admin has been told." in dm["text"]
    assert len(_dms(ctx, ADMIN)) == 1
    await check_stuck(ctx, NOW + 5 * MIN)
    assert len(_dms(ctx, PICKED)) == 1


async def test_each_picked_user_of_cards_on_one_download_is_told_once(
        fresh_store):
    await _admin_chat_card(fresh_store, PICKED)
    await _admin_chat_card(fresh_store, PICKED + 1, message_id=301)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    await check_stuck(ctx, NOW + 5 * MIN)
    assert len(_dms(ctx, PICKED)) == 1
    assert len(_dms(ctx, PICKED + 1)) == 1
    assert len(_dms(ctx, ADMIN)) == 1


async def test_requester_dm_helper_sends_when_the_settings_store_is_missing():
    bot = AsyncMock()
    assert await for_someone.send_requester_dm(bot, {}, PICKED, "hi") is True
    bot.send_message.assert_awaited_once()


async def test_requester_dm_helper_sends_nothing_when_updates_are_off():
    bot = AsyncMock()
    store = AsyncMock()
    store.settings.tg_notify_requester = False
    sent = await for_someone.send_requester_dm(
        bot, {"settings_store": store}, PICKED, "hi")
    assert sent is False
    bot.send_message.assert_not_awaited()


async def test_requester_dm_helper_never_raises():
    bot = AsyncMock()
    bot.send_message.side_effect = RuntimeError("Forbidden")
    assert await for_someone.send_requester_dm(bot, {}, PICKED, "hi") is False


async def test_a_users_own_stuck_request_sends_no_extra_dm(fresh_store):
    cid = await fresh_store.add_progress_card(
        chat_id=PICKED, message_id=300, user_id=PICKED, media_type="tv",
        tmdb_id=123, label="Show - Season 2", is4k=False, status="grabbing",
        timeout_hours=24, seasons=[2])
    await fresh_store.update_progress_card(cid, arr_id=10)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_season_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    assert _dms(ctx, PICKED) == []
