"""In a private chat, the settings button on a Digest or Coming soon (ntop)
passes the button gate however old its message is, and the keyboard is left
alone (#173)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from bot import callback_prefixes as cp
from bot.shared import BTN_TTL_SECONDS, global_btn_gate, record_btn

USER = 42
OTHER = 77


def _update(data, *, age_s, tapper=USER, chat_type="private"):
    sent = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    msg = SimpleNamespace(
        message_id=900, chat_id=5, date=sent, edit_date=None,
        chat=SimpleNamespace(type=chat_type), reply_to_message=None,
        reply_markup=None)
    q = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=tapper),
                        data=data, answers=[], edits=[])

    async def _answer(text="", show_alert=False):
        q.answers.append(text)

    async def _edit(reply_markup=None):
        q.edits.append(reply_markup)

    q.answer = _answer
    q.edit_message_reply_markup = _edit
    return SimpleNamespace(callback_query=q)


def _ctx(*, recent_menu: bool):
    app = SimpleNamespace(bot_data={})
    if recent_menu:
        record_btn(app, USER, SimpleNamespace(message_id=950, chat_id=5))
    return SimpleNamespace(application=app)


OLD = BTN_TTL_SECONDS + 3600


@pytest.mark.parametrize("recent_menu", [True, False],
                         ids=["after_another_menu", "no_history"])
async def test_settings_button_on_an_old_digest_is_not_refused(recent_menu):
    upd = _update(cp.NOTIFY_OPEN, age_s=OLD)
    await global_btn_gate(upd, _ctx(recent_menu=recent_menu))  # no raise
    assert upd.callback_query.answers == []
    assert upd.callback_query.edits == []


async def test_a_gated_button_on_the_same_old_message_is_still_refused():
    upd = _update(cp.NOTIFY_DIGEST, age_s=OLD)
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _ctx(recent_menu=True))


async def test_settings_button_in_a_group_is_still_owner_only():
    upd = _update(cp.NOTIFY_OPEN, age_s=OLD, tapper=OTHER,
                  chat_type="supergroup")
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, _ctx(recent_menu=False))
    assert upd.callback_query.answers == ["This menu isn't yours."]
