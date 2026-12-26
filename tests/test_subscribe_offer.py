"""The result message of a Request for a show offers Subscribe for new
episodes: when it shows, when it does not, and what the tap does."""
from __future__ import annotations

from bot.follows import follow_add
from bot.request_flow import (_resume_submit_request, _submit_request,
                              remaining_seasons_send, request_submit)
from seerr import (REQUEST_STATUS_APPROVED, REQUEST_STATUS_PENDING,
                   CreatedRequest)

from tests._handler_harness import make_ctx, make_link, make_update

USER_ID = 42
ADMIN_ID = 999
SHOW = 9
SHOW_MEDIA = {"type": "tv", "tmdb_id": SHOW, "title": "Show", "year": "2024"}
MOVIE_MEDIA = {"type": "movie", "tmdb_id": 1, "title": "Movie", "year": "2026"}
PERSON = {"seerr_id": 21, "name": "Person 1", "telegram_id": 1001}


def _cbs(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _ctx(media, *, following=False, status=REQUEST_STATUS_PENDING,
         target=None, admin=False):
    user_data = {"rq_media": media, "rq_search_version": 1,
                 "rq_selected": {1, 2}, "hub_origin": "requests"}
    if admin or target:
        user_data["rq_confirm_for"] = {"gen": 0, "version": 1,
                                       "target": target}
    ctx = make_ctx(admin_id=ADMIN_ID if not admin else USER_ID,
                   link=make_link(telegram_id=USER_ID), user_data=user_data)
    ctx.bot_data["conversations"] = {}
    ctx.bot_data["seerr"].create_request.return_value = CreatedRequest(
        id=5, status=status, seasons=[1, 2])
    ctx.bot_data["store"].is_following.return_value = following
    return ctx


async def _submit(ctx, user_id=USER_ID):
    upd = make_update(callback_data="rqgo:1", user_id=user_id)
    await request_submit(upd, ctx)
    return upd.callback_query.edits[-1]


async def test_a_show_result_offers_subscribe_when_approved_or_waiting():
    for status in (REQUEST_STATUS_APPROVED, REQUEST_STATUS_PENDING):
        edit = await _submit(_ctx(SHOW_MEDIA, status=status))
        assert f"folad:{SHOW}" in _cbs(edit["reply_markup"])
        assert "Subscribe to hear about new episodes" in edit["text"]


async def test_the_offer_keeps_the_way_back_to_the_hub():
    edit = await _submit(_ctx(SHOW_MEDIA))
    assert any(c and c.startswith("hubo:") for c in _cbs(edit["reply_markup"]))
    assert len(_cbs(edit["reply_markup"])) == 2


async def test_a_title_page_request_offers_subscribe_and_keeps_the_way_back():
    ctx = _ctx(SHOW_MEDIA)
    upd = make_update(callback_data="rqgo:1", user_id=USER_ID)
    await _submit_request(upd, ctx, media=SHOW_MEDIA, seasons=[1, 2],
                          confirm=None, reply=True)
    sent = upd.callback_query.message.reply_calls[0]
    cbs = _cbs(sent["reply_markup"])
    assert cbs[0] == f"folad:{SHOW}"
    assert any(c and c.startswith("hubo:") for c in cbs)
    assert "Subscribe to hear about new episodes" in sent["text"]


async def test_a_subscribed_requester_gets_no_offer():
    edit = await _submit(_ctx(SHOW_MEDIA, following=True))
    assert f"folad:{SHOW}" not in _cbs(edit["reply_markup"])
    assert "new episodes" not in edit["text"]


async def test_a_movie_result_has_no_subscribe():
    edit = await _submit(_ctx(MOVIE_MEDIA))
    assert not any((c or "").startswith(("folad", "subad"))
                   for c in _cbs(edit["reply_markup"]))
    assert "new episodes" not in edit["text"]


async def test_request_for_someone_has_no_subscribe():
    ctx = _ctx(SHOW_MEDIA, target=dict(PERSON), admin=True)
    ctx.bot_data["admin_id"] = USER_ID
    edit = await _submit(ctx)
    assert "Person 1" in edit["text"]
    assert f"folad:{SHOW}" not in _cbs(edit["reply_markup"])
    assert "new episodes" not in edit["text"]


async def test_filing_a_request_writes_no_subscription():
    ctx = _ctx(SHOW_MEDIA)
    await _submit(ctx)
    store = ctx.bot_data["store"]
    store.add_follow.assert_not_awaited()
    store.add_subscription.assert_not_awaited()


async def test_tapping_subscribe_swaps_to_unsubscribe_and_keeps_the_rest():
    ctx = _ctx(SHOW_MEDIA)
    edit = await _submit(ctx)
    before = _cbs(edit["reply_markup"])
    upd = make_update(callback_data=f"folad:{SHOW}", user_id=USER_ID)
    upd.callback_query.message.reply_markup = edit["reply_markup"]
    await follow_add(upd, ctx)
    ctx.bot_data["store"].add_follow.assert_awaited()
    after = _cbs(upd.callback_query.markup_edits[-1])
    assert after[0] == f"foldl:{SHOW}"
    assert after[1:] == before[1:]


async def test_remaining_seasons_result_follows_the_same_rules():
    ctx = _ctx(SHOW_MEDIA)
    upd = make_update(callback_data=f"rqrgo:{SHOW}", user_id=USER_ID)
    await remaining_seasons_send(upd, ctx)
    edit = upd.callback_query.edits[-1]
    assert f"folad:{SHOW}" in _cbs(edit["reply_markup"])
    assert "new episodes" in edit["text"]
    ctx = _ctx(SHOW_MEDIA, following=True)
    upd = make_update(callback_data=f"rqrgo:{SHOW}", user_id=USER_ID)
    await remaining_seasons_send(upd, ctx)
    assert upd.callback_query.edits[-1].get("reply_markup") is None


async def test_a_resumed_request_follows_the_same_rules():
    for media, offered in ((SHOW_MEDIA, True), (MOVIE_MEDIA, False)):
        ctx = _ctx(media)
        upd = make_update(text="resumed", user_id=USER_ID)
        await _resume_submit_request(upd, ctx, {
            "media": media, "seasons": [1], "is4k": False})
        sent = upd.effective_message.reply_calls[0]
        markup = sent.get("reply_markup")
        assert (markup is not None
                and f"folad:{SHOW}" in _cbs(markup)) is offered
        assert ("new episodes" in sent["text"]) is offered
    ctx = _ctx(SHOW_MEDIA, following=True)
    upd = make_update(text="resumed", user_id=USER_ID)
    await _resume_submit_request(upd, ctx, {
        "media": SHOW_MEDIA, "seasons": [1], "is4k": False})
    assert upd.effective_message.reply_calls[0].get("reply_markup") is None


async def test_a_failed_subscription_lookup_gives_no_offer():
    ctx = _ctx(SHOW_MEDIA)
    ctx.bot_data["store"].is_following.side_effect = RuntimeError("down")
    edit = await _submit(ctx)
    assert f"folad:{SHOW}" not in _cbs(edit["reply_markup"])
    assert "new episodes" not in edit["text"]
