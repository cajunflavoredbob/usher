"""Tests for the recent-N button-history tracking in bot.shared:
record_btn maintains a bounded list per user; the gate's snapshot-then-decide
flow admits callbacks whose source message matches any live recent entry.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from bot.shared import BTN_HISTORY_MAX, BTN_TTL_SECONDS, global_btn_gate, record_btn


def _make_app(initial: dict | None = None):
    return SimpleNamespace(bot_data=dict(initial or {}))


def _make_message(message_id: int, chat_id: int = 100):
    return SimpleNamespace(message_id=message_id, chat_id=chat_id)


def _make_update(user_id: int, message_id: int, chat_id: int = 100,
                 data: str | None = None, age: timedelta = timedelta(minutes=1),
                 edited_age: timedelta | None = None):
    """Build a stub Update with a callback_query carrying the given message,
    sent `age` ago (and last edited `edited_age` ago, if given), as Telegram
    stamps a callback's message."""
    msg = _make_message(message_id, chat_id)
    now = datetime.now(timezone.utc)
    msg.date = now - age
    msg.edit_date = None if edited_age is None else now - edited_age
    q = SimpleNamespace(
        message=msg,
        from_user=SimpleNamespace(id=user_id),
        data=data,
        answers=[],
        edits=[],
    )

    async def _answer(text="", show_alert=False):
        q.answers.append(text)

    async def _edit_reply_markup(reply_markup=None):
        q.edits.append(reply_markup)

    q.answer = _answer
    q.edit_message_reply_markup = _edit_reply_markup
    return SimpleNamespace(callback_query=q)


class _Ctx:
    def __init__(self, app):
        self.application = app


# --- record_btn ---


def test_record_btn_adds_entry():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    entries = app.bot_data["btn_msgs"][42]
    assert len(entries) == 1
    assert entries[0]["message_id"] == 1001


def test_record_btn_caps_at_history_max():
    app = _make_app()
    for i in range(BTN_HISTORY_MAX + 3):
        record_btn(app, 42, _make_message(1000 + i))
    entries = app.bot_data["btn_msgs"][42]
    assert len(entries) == BTN_HISTORY_MAX
    # Oldest should be evicted; most recent retained.
    assert entries[0]["message_id"] == 1000 + 3
    assert entries[-1]["message_id"] == 1000 + BTN_HISTORY_MAX + 2


def test_record_btn_independent_per_user():
    app = _make_app()
    record_btn(app, 42, _make_message(1))
    record_btn(app, 99, _make_message(2))
    assert app.bot_data["btn_msgs"][42][0]["message_id"] == 1
    assert app.bot_data["btn_msgs"][99][0]["message_id"] == 2


def test_record_btn_skips_none_message():
    app = _make_app()
    record_btn(app, 42, None)
    assert "btn_msgs" not in app.bot_data or app.bot_data["btn_msgs"].get(42) is None


def test_record_btn_ignores_non_message_returns():
    """Inline-message edits return bare True; anything without a message_id
    must be ignored, not crash or pollute the history."""
    app = _make_app()
    record_btn(app, 42, True)
    record_btn(app, 42, SimpleNamespace())
    assert "btn_msgs" not in app.bot_data or app.bot_data["btn_msgs"].get(42) is None


def test_record_btn_refreshes_existing_entry():
    """Re-recording an already-tracked message (a flow step that edits its
    menu in place) moves it to the newest slot instead of duplicating it."""
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    record_btn(app, 42, _make_message(1002))
    record_btn(app, 42, _make_message(1001))
    entries = app.bot_data["btn_msgs"][42]
    assert [e["message_id"] for e in entries] == [1002, 1001]


# --- global_btn_gate ---


async def test_gate_allows_when_no_history():
    """A user with no recorded history (new, or since a restart) may tap a
    message younger than the TTL."""
    app = _make_app()
    upd = _make_update(user_id=42, message_id=1)
    await global_btn_gate(upd, _Ctx(app))  # no raise


async def test_gate_allows_latest_message():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    upd = _make_update(user_id=42, message_id=1001)
    await global_btn_gate(upd, _Ctx(app))  # no raise


async def test_gate_admits_any_of_recent_n():
    """Buttons on each of the last BTN_HISTORY_MAX messages stay live."""
    app = _make_app()
    for i in range(BTN_HISTORY_MAX):
        record_btn(app, 42, _make_message(1000 + i))
    # Tap the OLDEST of the recent entries; should still pass.
    upd = _make_update(user_id=42, message_id=1000)
    await global_btn_gate(upd, _Ctx(app))


async def test_gate_blocks_evicted_message():
    """Once a message falls off the end of the history, its buttons stop working."""
    app = _make_app()
    for i in range(BTN_HISTORY_MAX + 2):
        record_btn(app, 42, _make_message(1000 + i))
    # Tap an evicted ID.
    upd = _make_update(user_id=42, message_id=1000)
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    # Toast text indicates staleness, not expiry.
    assert upd.callback_query.answers
    assert "older one" in upd.callback_query.answers[0].lower()


async def test_gate_blocks_expired_latest():
    """If the latest entry exists but is past the TTL, the gate rejects with
    an expiry toast (not a staleness one)."""
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    # Backdate the entry past TTL.
    entry = app.bot_data["btn_msgs"][42][-1]
    old = datetime.now(timezone.utc) - timedelta(seconds=BTN_TTL_SECONDS + 60)
    entry["sent_at"] = old.isoformat()
    upd = _make_update(user_id=42, message_id=1001)
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    assert upd.callback_query.answers
    assert "expired" in upd.callback_query.answers[0].lower()


def _prune_after_expiry(app):
    """Backdate every entry past the TTL, then run the hourly sweep (by
    recording a button for an unrelated user once the sweep is due)."""
    old = (datetime.now(timezone.utc) - timedelta(seconds=BTN_TTL_SECONDS + 60)).isoformat()
    for entries in app.bot_data["btn_msgs"].values():
        for e in entries:
            e["sent_at"] = old
    app.bot_data["_btn_msgs_pruned_at"] = datetime.now(timezone.utc) - timedelta(hours=2)
    record_btn(app, 7, _make_message(9))


@pytest.mark.parametrize("prefix", ["tkfm", "uninv"])
async def test_stale_menu_stays_refused_after_the_hourly_prune(prefix):
    """The prune empties the history of a user whose buttons all expired;
    the tapped message's own age still refuses the old menu."""
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    record_btn(app, 42, _make_message(1002))
    _prune_after_expiry(app)
    assert 42 not in app.bot_data["btn_msgs"]
    upd = _make_update(42, 1002, data=f"{prefix}:9",
                       age=timedelta(seconds=BTN_TTL_SECONDS + 60))
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    assert upd.callback_query.answers == [
        "This menu has expired. Run the command again."]


@pytest.mark.parametrize("prefix", ["tkfm", "uninv"])
async def test_a_13_hour_old_menu_with_no_history_is_refused(prefix):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    app = _make_app()
    upd = _make_update(42, 1002, data=f"{prefix}:9", age=timedelta(hours=13))
    upd.callback_query.message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("x", callback_data=f"{prefix}:9")],
         [InlineKeyboardButton("History", callback_data="tkopen:9")]])
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    assert upd.callback_query.answers == [
        "This menu has expired. Run the command again."]
    assert [[b.callback_data for b in row]
            for row in upd.callback_query.edits[-1].inline_keyboard] == [["tkopen:9"]]


async def test_a_1_hour_old_menu_with_no_history_is_allowed_after_a_restart():
    app = _make_app()  # a restart empties bot_data
    upd = _make_update(42, 1002, data="tkfm:9", age=timedelta(hours=1))
    await global_btn_gate(upd, _Ctx(app))  # no raise
    assert upd.callback_query.answers == []


async def test_an_old_menu_edited_recently_is_allowed_with_no_history():
    app = _make_app()
    upd = _make_update(42, 1002, data="tkfm:9", age=timedelta(hours=13),
                       edited_age=timedelta(hours=1))
    await global_btn_gate(upd, _Ctx(app))  # no raise


async def test_an_old_menu_edited_long_ago_is_refused_with_no_history():
    app = _make_app()
    upd = _make_update(42, 1002, data="tkfm:9", age=timedelta(hours=13),
                       edited_age=timedelta(hours=7))
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))


async def test_a_message_with_no_date_is_refused_with_no_history():
    app = _make_app()
    upd = _make_update(42, 1002, data="tkfm:9")
    upd.callback_query.message.date = None
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))


async def test_a_naive_message_date_is_read_as_utc():
    app = _make_app()
    upd = _make_update(42, 1002, data="tkfm:9")
    msg = upd.callback_query.message
    msg.date = msg.date.replace(tzinfo=None)
    await global_btn_gate(upd, _Ctx(app))  # no raise


@pytest.mark.parametrize("prefix", ["tkopen", "shext", "rqap", "tpr"])
async def test_exempt_buttons_on_an_old_message_pass_with_no_history(prefix):
    app = _make_app()
    upd = _make_update(42, 1002, data=f"{prefix}:9", age=timedelta(days=3))
    await global_btn_gate(upd, _Ctx(app))  # no raise


async def test_prune_drops_a_user_once_every_entry_expired():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    record_btn(app, 43, _make_message(2001))
    record_btn(app, 43, _make_message(2002))
    expired = (datetime.now(timezone.utc)
               - timedelta(seconds=BTN_TTL_SECONDS + 60)).isoformat()
    app.bot_data["btn_msgs"][42][0]["sent_at"] = expired
    app.bot_data["btn_msgs"][43][0]["sent_at"] = expired
    app.bot_data["_btn_msgs_pruned_at"] = datetime.now(timezone.utc) - timedelta(hours=2)
    record_btn(app, 7, _make_message(9))
    assert 42 not in app.bot_data["btn_msgs"]
    assert [e["message_id"] for e in app.bot_data["btn_msgs"][43]] == [2002]


async def test_prune_still_drops_unparseable_only_history():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    app.bot_data["_btn_msgs_pruned_at"] = datetime.now(timezone.utc) - timedelta(hours=2)
    app.bot_data["btn_msgs"][42][0]["sent_at"] = "not a date"
    record_btn(app, 7, _make_message(9))
    assert 42 not in app.bot_data["btn_msgs"]


async def test_new_user_without_history_is_still_allowed_after_a_prune():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    _prune_after_expiry(app)
    upd = _make_update(user_id=55, message_id=1, data="tkfm:9")
    await global_btn_gate(upd, _Ctx(app))  # no raise


async def test_gate_ignores_other_users():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    # Different user with no record -> gate allows.
    upd = _make_update(user_id=99, message_id=1001)
    await global_btn_gate(upd, _Ctx(app))


async def test_gate_no_callback_query_passes_through():
    """Updates without a callback_query (e.g., text messages) skip the gate."""
    app = _make_app()
    upd = SimpleNamespace(callback_query=None)
    await global_btn_gate(upd, _Ctx(app))  # no raise


# --- exempt prefixes and chat matching ---


async def test_gate_admits_bell_tap_with_recorded_pick_list():
    """Detail cards are never recorded, so the Subscribe button must pass."""
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    upd = _make_update(42, 5555, data="subadd:movie:550")
    await global_btn_gate(upd, _Ctx(app))  # no raise


@pytest.mark.parametrize("prefix", ["rqap", "rqdc", "rqrt", "askadm"])
async def test_gate_admits_admin_request_dm_when_old_and_buried(prefix):
    app = _make_app()
    record_btn(app, 42, _make_message(2000))
    old = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    app.bot_data["btn_msgs"][42][0]["sent_at"] = old
    for i in range(3):
        record_btn(app, 42, _make_message(3000 + i))
    upd = _make_update(42, 2000, data=f"{prefix}:77")
    await global_btn_gate(upd, _Ctx(app))  # no raise


@pytest.mark.parametrize("prefix", ["shext", "shend", "shnow", "shrty",
                                    "shnoy", "shnok", "shnor",
                                    "tkopen", "tkr", "tkf", "tkc"])
async def test_gate_admits_unrecorded_dm_buttons_when_old_and_buried(prefix):
    """Share expiry and Ticket DM buttons are tapped days later, after more
    than BTN_HISTORY_MAX newer recorded messages."""
    app = _make_app()
    for i in range(BTN_HISTORY_MAX + 1):
        record_btn(app, 42, _make_message(3000 + i))
    upd = _make_update(42, 2000, data=f"{prefix}:5")
    await global_btn_gate(upd, _Ctx(app))  # no raise


@pytest.mark.parametrize("prefix", ["tkfm", "tkfd", "tkcd", "tkcc", "resolve"])
async def test_gate_still_blocks_destructive_and_flow_buttons(prefix):
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    upd = _make_update(42, 5555, data=f"{prefix}:9")
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))


async def test_gate_refuses_same_message_id_from_other_chat():
    app = _make_app()
    record_btn(app, 42, _make_message(1001, chat_id=100))
    upd = _make_update(42, 1001, chat_id=200)
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))


async def test_gate_admits_entry_without_chat_id_by_message_id():
    app = _make_app()
    record_btn(app, 42, _make_message(1001))
    del app.bot_data["btn_msgs"][42][0]["chat_id"]
    upd = _make_update(42, 1001, chat_id=200)
    await global_btn_gate(upd, _Ctx(app))  # no raise


# --- a refusal keeps the exempt buttons ---


def _stale_tap_on(app, markup, data):
    """A tap on message 2000 (not the live one) that carries `markup`."""
    record_btn(app, 42, _make_message(1001))
    upd = _make_update(42, 2000, data=data)
    upd.callback_query.message.reply_markup = markup
    return upd


def _callbacks(markup):
    return [[b.callback_data for b in row] for row in markup.inline_keyboard]


async def test_refusal_on_ask_admin_dm_keeps_the_exempt_buttons():
    from bot.ask_admin import mark_failed_button
    from bot.shared import new_ticket_dm_kb
    from telegram import InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[mark_failed_button(7)],
                               *new_ticket_dm_kb(7).inline_keyboard])
    app = _make_app()
    upd = _stale_tap_on(app, kb, "tkfm:7")
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    assert _callbacks(upd.callback_query.edits[-1]) == [
        ["tkr:7", "tkf:7", "tkc:7"], ["tkopen:7"]]


async def test_refusal_on_a_listed_ticket_card_drops_the_gated_back_button():
    from bot.shared import ticket_detail_kb
    from bot.tickets import _with_list_back
    kb = _with_list_back(ticket_detail_kb(7, True), 7, retry=False)
    app = _make_app()
    upd = _stale_tap_on(app, kb, kb.inline_keyboard[-1][0].callback_data)
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    assert _callbacks(upd.callback_query.edits[-1]) == [
        ["tkr:7", "tkf:7", "tkc:7"]]


async def test_refusal_removes_the_keyboard_when_nothing_exempt_remains():
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("x", callback_data="tkfm:7")]])
    app = _make_app()
    upd = _stale_tap_on(app, kb, "tkfm:7")
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _Ctx(app))
    assert upd.callback_query.edits[-1] is None
