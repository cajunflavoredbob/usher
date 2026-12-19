"""The What's new button on /help: present only with For users notes, and a tap
sends the latest release's notes as a new message."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import bot.app as app_mod
import bot.whats_new as wn
from bot.callback_prefixes import WHATS_NEW_VIEW
from bot.shared import _GATE_EXEMPT_PREFIXES, global_btn_gate, record_btn
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop
from tests._handler_harness import make_ctx, make_link, make_update

ADMIN = 999
USER = 42
LOG = ("# Changelog\n\n## [Unreleased]\n\n### For users\n\n- Soon.\n\n"
       "## [0.27.0] - 2026-01-01\n\n### Added\n\n- **A**: x\n\n"
       "### For users\n\n- Note 27 <b>.\n\n"
       "## [0.26.0] - 2026-01-01\n\n### For users\n\n- Note 26.\n")


@pytest.fixture(autouse=True)
def _version(monkeypatch):
    monkeypatch.setattr(wn, "USHER_VERSION", "0.27.0")


@pytest.fixture
def changelog(tmp_path, monkeypatch):
    p = tmp_path / "CHANGELOG.md"
    p.write_text(LOG, encoding="utf-8")
    monkeypatch.setattr(wn, "CHANGELOG_PATH", p)
    return p


def _ctx(admin_id=ADMIN, linked=True):
    return make_ctx(admin_id=admin_id,
                    link=make_link(telegram_id=USER) if linked else None)


def _buttons(call):
    markup = call.get("reply_markup")
    if markup is None:
        return []
    return [b.callback_data for row in markup.inline_keyboard for b in row]


async def _help(user_id=USER, ctx=None):
    upd = make_update(text="/help", user_id=user_id)
    await app_mod.cmd_help(upd, ctx or _ctx())
    return upd.effective_message.reply_calls[0]


async def test_help_has_the_button_when_a_release_has_notes(changelog):
    call = await _help()
    assert _buttons(call) == [WHATS_NEW_VIEW]


async def test_help_has_no_button_when_no_release_has_notes(changelog):
    changelog.write_text("# Changelog\n\n## [0.27.0] - 2026-01-01\n\n"
                         "### Added\n\n- **A**: x\n", encoding="utf-8")
    call = await _help()
    assert _buttons(call) == []


async def test_help_still_works_with_the_changelog_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(wn, "CHANGELOG_PATH", tmp_path / "none.md")
    call = await _help()
    assert _buttons(call) == []
    assert "Requests" in call["text"]


async def test_start_has_no_button(changelog):
    upd = make_update(text="/start", user_id=USER)
    await app_mod.cmd_start(upd, _ctx())
    assert _buttons(upd.effective_message.reply_calls[0]) == []


@pytest.mark.parametrize("who,linked", [(USER, True), (USER, False),
                                         (ADMIN, True)])
@pytest.mark.parametrize("chat_id", [100, -500])
async def test_a_tap_sends_the_latest_notes_as_a_new_message(
        changelog, who, linked, chat_id):
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=who,
                      chat_id=chat_id)
    await wn.whats_new_view(upd, _ctx(linked=linked))
    q = upd.callback_query
    assert q.answers == [("", False)]
    assert q.edits == []
    sent = upd.effective_message.reply_calls
    assert len(sent) == 1
    assert sent[0]["text"] == ("<b>🆕 What's new in Usher 0.27.0</b>\n\n"
                               "• Note 27 &lt;b&gt;.")
    assert sent[0]["parse_mode"] == "HTML"


async def test_a_tap_after_the_changelog_went_missing_says_so_and_sends_nothing(
        tmp_path, monkeypatch):
    monkeypatch.setattr(wn, "CHANGELOG_PATH", tmp_path / "none.md")
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=USER)
    await wn.whats_new_view(upd, _ctx())
    q = upd.callback_query
    assert len(q.answers) == 1 and q.answers[0][0]
    assert upd.effective_message.reply_calls == []


async def test_a_tap_when_the_changelog_has_no_notes_sends_nothing(changelog):
    changelog.write_text("# Changelog\n", encoding="utf-8")
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=USER)
    await wn.whats_new_view(upd, _ctx())
    assert len(upd.callback_query.answers) == 1
    assert upd.effective_message.reply_calls == []


def test_the_button_prefix_is_gate_exempt():
    assert WHATS_NEW_VIEW in _GATE_EXEMPT_PREFIXES


async def test_a_dm_tap_on_an_old_help_message_passes_the_gate(changelog):
    ctx = _ctx()
    record_btn(ctx.application, USER,
               SimpleNamespace(message_id=555, chat_id=100))
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=USER,
                      message_id=100)
    q = upd.callback_query
    q.message.chat = SimpleNamespace(id=100, type="private")
    await global_btn_gate(upd, ctx)
    assert q.answers == []


def _group_tap(ctx, tapper):
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=tapper,
                      chat_id=-500)
    q = upd.callback_query
    q.message.chat = SimpleNamespace(id=-500, type="group")
    q.message.reply_to_message = SimpleNamespace(
        from_user=SimpleNamespace(id=USER, is_bot=False))
    return upd


async def test_the_member_help_was_sent_to_passes_the_gate_in_a_group(
        changelog):
    upd = _group_tap(_ctx(), USER)
    await global_btn_gate(upd, _ctx())
    assert upd.callback_query.answers == []


@pytest.mark.parametrize("who,linked", [(USER, True), (USER, False),
                                         (ADMIN, True)])
async def test_help_in_a_group_carries_the_button(changelog, who, linked):
    upd = make_update(text="/help", user_id=who, chat_id=-500)
    upd.effective_chat.type = "group"
    await app_mod.cmd_help(upd, _ctx(linked=linked))
    assert _buttons(upd.effective_message.reply_calls[0]) == [WHATS_NEW_VIEW]


async def test_a_failed_answer_still_sends_the_notes(changelog):
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=USER)

    async def boom(*a, **k):
        raise BadRequest("Query is too old")
    upd.callback_query.answer = boom
    await wn.whats_new_view(upd, _ctx())
    assert len(upd.effective_message.reply_calls) == 1


async def test_the_gate_still_refuses_another_group_member(changelog):
    ctx = _ctx()
    upd = make_update(callback_data=WHATS_NEW_VIEW, user_id=7, chat_id=-500)
    q = upd.callback_query
    q.message.chat = SimpleNamespace(id=-500, type="group")
    q.message.reply_to_message = SimpleNamespace(
        from_user=SimpleNamespace(id=USER, is_bot=False))
    with pytest.raises(ApplicationHandlerStop):
        await global_btn_gate(upd, ctx)
    assert q.answers and "isn't yours" in q.answers[0][0]


def test_the_app_routes_the_button_to_its_handler():
    from pathlib import Path
    from unittest.mock import MagicMock

    from telegram.ext import CallbackQueryHandler
    settings = MagicMock()
    settings.settings.telegram_bot_token = "123:abc"
    settings.settings.admin_telegram_id = ADMIN
    app = app_mod._build_app(settings, b"secret", MagicMock(), MagicMock(),
                             Path("."), Path("settings.json"), ":memory:",
                             8080, "127.0.0.1")
    routes = {h.callback: h.pattern.pattern
              for hs in app.handlers.values() for h in hs
              if isinstance(h, CallbackQueryHandler) and h.pattern}
    assert routes[wn.whats_new_view] == f"^{WHATS_NEW_VIEW}$"
