"""The command menu lists Admin (the Admin only), then Requests, Discover,
Tickets (/tickets), Account and Help; the /start and /help guide names
Requests, Discover, Tickets and Account in that order, then Admin last."""
from __future__ import annotations

from unittest.mock import AsyncMock

from tests._handler_harness import make_ctx, make_update

ADMIN_ID = 999
USER_ID = 42
USER_ORDER = ["request", "discover", "tickets", "account", "help"]
ADMIN_ORDER = ["admin"] + USER_ORDER


def test_menu_order_for_everyone_and_admin():
    from bot.app import _ADMIN_BOT_COMMANDS, _BOT_COMMANDS
    assert [c for c, _ in _BOT_COMMANDS] == USER_ORDER
    assert [c for c, _ in _ADMIN_BOT_COMMANDS] == ADMIN_ORDER


def _hub_order(text: str) -> list[str]:
    """The Hub commands in the order the guide names them."""
    found = [(text.index(f"(/{c}"), c) for c in ADMIN_ORDER
             if f"(/{c}" in text]
    return [c for _, c in sorted(found)]


async def test_start_names_requests_tickets_account_then_admin(monkeypatch):
    import bot.app as app_mod
    monkeypatch.setattr(app_mod, "_check_connections", AsyncMock(return_value={}))
    monkeypatch.setattr(app_mod, "format_status", lambda s: "ok")

    admin = make_update(text="/start", user_id=ADMIN_ID)
    await app_mod.cmd_start(admin, make_ctx(admin_id=ADMIN_ID))
    assert _hub_order(admin.effective_message.reply_calls[0]["text"]) == [
        "request", "discover", "tickets", "account", "admin"]

    user = make_update(text="/start", user_id=USER_ID)
    await app_mod.cmd_start(user, make_ctx(admin_id=ADMIN_ID))
    assert _hub_order(user.effective_message.reply_calls[0]["text"]) == USER_ORDER[:4]


async def test_admin_help_in_group_has_no_status_block_and_points_to_a_dm(monkeypatch):
    import bot.app as app_mod
    check = AsyncMock(return_value={})
    monkeypatch.setattr(app_mod, "_check_connections", check)
    monkeypatch.setattr(app_mod, "format_status", lambda s: "STATUSBLOCK")
    for handler in (app_mod.cmd_start, app_mod.cmd_help):
        upd = make_update(text="/help", user_id=ADMIN_ID)
        upd.effective_chat.type = "supergroup"
        await handler(upd, make_ctx(admin_id=ADMIN_ID))
        text = upd.effective_message.reply_calls[0]["text"]
        assert "STATUSBLOCK" not in text and "Connection status:" not in text
        assert "DM me /status" in text
        assert _hub_order(text) == ["request", "discover", "tickets",
                                    "account", "admin"]
    check.assert_not_awaited()
