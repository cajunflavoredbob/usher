"""Stuck download wording (#177): the holder after a handover, a watch that
ended while the download is still blocked, and a tap's outcome note."""
from __future__ import annotations

from tests.test_stuck_downloads import (
    ADMIN, MIN, NOW, _ctx, _pack_recs, _remove_tap, _request_card, _rec, _sent,
    _sonarr, _told_pack, _tv_fix, check_stuck, make_update, stuck_remove,
    InlineKeyboardButton, InlineKeyboardMarkup, stuck_ping)


def _both_rec():
    """One record that the Admin's Fix and a Request card both count."""
    return _rec(seriesId=10, episodeId=101, seasonNumber=2,
                series={"titleSlug": "show-slug"})


async def _handed_over(store):
    """The Admin's Fix held the row; it ended and a card of user 55 took it."""
    fid = await _tv_fix(store, user=ADMIN)
    card = await _request_card(store, user=55)
    ctx = _ctx(store, sonarr=_sonarr([_both_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    (row,) = await store.list_stuck_downloads()
    assert (row.fix_id, row.who) == (fid, "you")
    await store.mark_autofix_status(fid, "timeout")
    await check_stuck(ctx, NOW + 5 * MIN)
    return ctx, card


async def test_a_handover_gives_the_row_the_new_holders_name_and_label(
        fresh_store):
    ctx, card = await _handed_over(fresh_store)
    (row,) = await fresh_store.list_stuck_downloads()
    assert row.card_id == card and row.who == "user 55"
    assert row.label == "Show - Season 2"


async def test_the_ping_after_a_handover_names_the_new_holder(
        fresh_store, monkeypatch):
    ctx, _ = await _handed_over(fresh_store)
    ctx.bot.send_message.reset_mock()
    upd = make_update(callback_data="stkp:s:D1", user_id=55)
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Ping", callback_data="stkp:s:D1")]])
    await stuck_ping(upd, ctx)
    (call,) = _sent(ctx)
    assert "user 55" in call.kwargs["text"] and "you" not in call.kwargs["text"]
    assert "Show - Season 2" in call.kwargs["text"]


async def test_status_after_a_handover_shows_the_new_holder(fresh_store):
    from bot.stuck_downloads import status_lines
    ctx, _ = await _handed_over(fresh_store)
    (line,) = await status_lines(ctx)
    assert "user 55" in line and "Show - Season 2" in line


async def test_a_timed_out_fix_with_the_download_still_blocked_is_not_cleared(
        fresh_store):
    fid = await _tv_fix(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_both_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    await fresh_store.mark_autofix_status(fid, "timeout")
    await check_stuck(ctx, NOW + 5 * MIN)
    text = _sent(ctx)[1].kwargs["text"]
    assert "Cleared" not in text and "✅" not in text
    assert "No longer watched" in text and "its Fix ended" in text
    assert "may still be stuck" in text


async def test_an_ended_request_card_is_not_cleared_either(fresh_store):
    cid = await _request_card(fresh_store)
    ctx = _ctx(fresh_store, sonarr=_sonarr([_both_rec()]))
    await check_stuck(ctx, NOW - 20 * MIN)
    await check_stuck(ctx, NOW)
    await fresh_store.delete_progress_card(cid)
    await check_stuck(ctx, NOW + 5 * MIN)
    text = _sent(ctx)[1].kwargs["text"]
    assert "Cleared" not in text and "its Request ended" in text
    assert "may still be stuck" in text


async def test_no_cleared_dm_after_the_admin_removed_it_from_the_dm(
        fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    q = await _remove_tap(ctx)
    assert "Removed it" in q.edits[0]["text"]
    sonarr.get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    assert _sent(ctx) == []
    assert await fresh_store.list_stuck_downloads() == []


async def test_a_failed_remove_still_gets_its_cleared_dm_later(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    sonarr.remove_queue_records.side_effect = RuntimeError("boom")
    await _remove_tap(ctx)
    sonarr.get_queue_records.return_value = []
    await check_stuck(ctx, NOW + 5 * MIN)
    assert "Cleared" in _sent(ctx)[0].kwargs["text"]


async def _tap_with_text(ctx, text):
    data = "stkr:s:D1"
    upd = make_update(callback_data=data, user_id=ADMIN)
    msg = upd.callback_query.message
    msg.text_html = text
    msg.reply_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("Remove", callback_data=data)],
        [InlineKeyboardButton("Open in the app", url="http://sonarr.test/s")]])
    await stuck_remove(upd, ctx)
    return upd.callback_query


async def test_a_successful_tap_drops_the_earlier_already_running_note(
        fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    busy = ("⚠️ <b>Stuck download</b> (Sonarr)\nShow S01E01\n\n"
            "⏳ A fix for Show S01E01 is already running. "
            "Try again when it finishes.")
    q = await _tap_with_text(ctx, busy)
    text = q.edits[0]["text"]
    assert "Removed it" in text and "already running" not in text
    assert text.startswith("⚠️ <b>Stuck download</b> (Sonarr)\nShow S01E01\n\n")


async def test_both_notes_stacked_are_dropped_on_success(fresh_store):
    ctx, sonarr, _ = await _told_pack(fresh_store)
    stacked = ("⚠️ <b>Stuck download</b> (Sonarr)\nShow S01E01\n\n"
               "⏳ A fix for Show S01E01 is already running. "
               "Try again when it finishes.\n\n⚠️ Couldn't remove it. boom")
    q = await _tap_with_text(ctx, stacked)
    text = q.edits[0]["text"]
    assert "Removed it" in text
    assert "already running" not in text and "Couldn't" not in text


async def test_a_real_tap_sequence_shows_only_the_outcome(fresh_store):
    from bot.shared import end_action, media_action_key, try_begin_action
    ctx, sonarr, call = await _told_pack(fresh_store)
    key = media_action_key({"type": "tv", "tmdb_id": 321})
    assert try_begin_action(ctx, key)
    first = await _tap_with_text(ctx, call.kwargs["text"])
    end_action(ctx, key)
    assert "already running" in first.edits[0]["text"]
    second = await _tap_with_text(ctx, first.edits[0]["text"])
    assert "Removed it" in second.edits[0]["text"]
    assert "already running" not in second.edits[0]["text"]
